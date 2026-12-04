"""Read-only AFC import with bounded batches and existing verified comparison."""
import argparse
import asyncio
import csv
import hashlib
import os
import posixpath
import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from pymobiledevice3.usbmux import list_devices
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService
from ios_compare import EXT
from ios_ram_compare import RamCompare
from concurrent.futures import ThreadPoolExecutor
import psutil

ROOT = Path(__file__).resolve().parent
CHUNK = 4 * 1024 * 1024
BATCH = 256
BYTE_LIMIT = min(1024 * 1024 * 1024, max(64 * 1024 * 1024, psutil.virtual_memory().available // 8))
FILE_RAM_LIMIT = 64 * 1024 * 1024
RESERVE = 512 * 1024 * 1024

def safe_relative(remote):
    parts = PurePosixPath(remote).parts
    if parts[:2] != ("/", "DCIM") or len(parts) < 3:
        raise ValueError(f"Unexpected AFC path: {remote}")
    for part in parts[2:]:
        if (part in (".","..") or any(c in part for c in '<>:"/\\|?*') or
                part.endswith((" ", ".")) or any(ord(c)<32 for c in part) or
                PurePosixPath(part).stem.upper() in {"CON","PRN","AUX","NUL",*(f"COM{i}" for i in range(1,10)),*(f"LPT{i}" for i in range(1,10))}):
            raise ValueError(f"Unsafe Windows filename: {remote}")
    return Path("DCIM", *parts[2:])

async def main(args):
    output = args.output.resolve()
    session = output/"Reports"/("AFC_import_"+datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    session.mkdir(parents=True)
    print(f"Session: {session}",flush=True)
    stop = session/"stop.request"
    devices = [d for d in await list_devices() if d.connection_type == "USB"]
    if len(devices) != 1:
        raise RuntimeError("Connect and trust exactly one USB iPhone.")
    udid = devices[0].serial
    rows = []
    seen = set()
    unknown = []
    async with await create_using_usbmux(udid, connection_type="USB") as lockdown:
        async with AfcService(lockdown) as afc:
            async for folder, dirs, names in afc.walk("/DCIM"):
                for name in sorted(names):
                    if stop.exists():
                        return 2
                    remote = posixpath.join(folder,name)
                    if posixpath.splitext(name)[1].lower() not in EXT:
                        unknown.append(remote)
                        continue
                    relative = safe_relative(remote)
                    key = str(relative).casefold()
                    if key in seen:
                        raise RuntimeError(f"Duplicate Windows path: {remote}")
                    seen.add(key)
                    info = await afc.stat(remote)
                    size = int(info["st_size"])
                    if size < 1:
                        raise RuntimeError(f"Empty or unavailable media: {remote}")
                    rows.append((remote, relative, size, info.get("st_mtime")))
                    if len(rows) % 250 == 0:
                        print(f"Inventory in progress: {len(rows):,} files",flush=True)
                    if args.limit and len(rows) >= args.limit:
                        break
                if args.limit and len(rows) >= args.limit:
                    break
    if not rows:
        raise RuntimeError("No media accessible in AFC /DCIM.")
    with (session/"inventory.csv").open("w",encoding="utf-8-sig",newline="") as stream:
        writer=csv.writer(stream)
        writer.writerow(["remote","relative","size","mtime"])
        writer.writerows(rows)
    with (session/"unsupported.csv").open("w",encoding="utf-8-sig",newline="") as stream:
        writer=csv.writer(stream)
        writer.writerow(["remote"])
        writer.writerows((p,) for p in unknown)
    total=len(rows)
    total_bytes=sum(row[2] for row in rows)
    print(f"Inventory: {total} media files | {total_bytes/1e9:.2f} GB | Unsupported: {len(unknown)}",flush=True)
    print(f"DATA_TOTAL {total_bytes} {len(unknown)}",flush=True)
    if unknown:
        print(f"WARNING: {len(unknown)} unsupported files excluded; see unsupported.csv.",flush=True)
    if stop.exists():
        return 2
    if args.mode=="scan":
        return 3 if unknown else 0
    staging=session/"staging"
    staging.mkdir()
    print(f"RAM buffer: up to two {BYTE_LIMIT/2**20:.0f} MiB batches; files over 64 MiB use disk",flush=True)
    batches=[]
    batch=[]
    size_sum=0
    for row in rows:
        if batch and (len(batch)>=BATCH or size_sum+row[2]>BYTE_LIMIT):
            batches.append(batch)
            batch=[]
            size_sum=0
        batch.append(row)
        size_sum+=row[2]
    if batch:
        batches.append(batch)
    started=time.monotonic()
    copied=0
    compared=0
    transferred=0
    verified_bytes=0
    usb_seconds=0.0

    async def download(afc,row):
        remote,relative,size,mtime=row
        before=await afc.stat(remote)
        if int(before["st_size"])!=size or before.get("st_mtime")!=mtime:
            raise RuntimeError(f"Media changed since inventory: {remote}")
        target=staging/relative
        if not target.resolve().is_relative_to(staging.resolve()):
            raise RuntimeError("Unsafe staging path")
        use_ram=size<=FILE_RAM_LIMIT and psutil.virtual_memory().available>1024*1024*1024
        if use_ram:
            source=bytearray()
            stream=None
        else:
            target.parent.mkdir(parents=True,exist_ok=True)
            if shutil.disk_usage(staging).free<size+RESERVE:
                raise RuntimeError("Insufficient disk space for large media")
            source=target.with_name(target.name+".partial")
            stream=source.open("xb")
        h=hashlib.sha256()
        received=0
        try:
            handle=await afc.fopen(remote,"r")
            try:
                while received<size:
                    data=await afc.fread(handle,min(CHUNK,size-received))
                    if not data:
                        raise RuntimeError(f"Unexpected EOF: {remote}")
                    if stream is None:
                        source.extend(data)
                    else:
                        stream.write(data)
                    received+=len(data)
                    h.update(data)
            finally:
                await afc.fclose(handle)
            if stream is not None:
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            if stream is not None:
                stream.close()
        after=await afc.stat(remote)
        if received!=size or int(after["st_size"])!=size or after.get("st_mtime")!=mtime:
            raise RuntimeError(f"Media changed during read: {remote}")
        if stream is not None:
            if target.exists():
                raise RuntimeError("Staging collision")
            source.rename(target)
            source=target
            from ios_compare import digest
            if await asyncio.to_thread(digest,source)!=h.hexdigest():
                raise RuntimeError("Large staged media checksum mismatch")
        return (relative,size,h.hexdigest(),source,mtime)

    async def worker(afc,queue,results):
        while not queue.empty():
            row=queue.get_nowait()
            results.append(await asyncio.wait_for(download(afc,row),timeout=900))

    from contextlib import AsyncExitStack
    loop=asyncio.get_running_loop()
    coordinator=ThreadPoolExecutor(max_workers=1)
    engine=None
    pending=None
    async def reconcile(items,done,bytes_done):
        nonlocal compared,verified_bytes
        tick=time.monotonic()
        await loop.run_in_executor(coordinator,engine.batch,items)
        compared=done
        verified_bytes=bytes_done
        elapsed=max(.001,time.monotonic()-started)
        rate=done/elapsed
        eta=max((total-done)/rate,(total_bytes-verified_bytes)*elapsed/max(1,verified_bytes))
        print(f"Comparison batch duration: {time.monotonic()-tick:.2f}s",flush=True)
        print(f"VERIFIED_BYTES {verified_bytes}",flush=True)
        print(f"PROGRESS {done} {total} {rate:.4f} {eta:.1f}",flush=True)

    try:
        engine=await loop.run_in_executor(coordinator,RamCompare,session,args.android.resolve(),output/"originals")
        started=time.monotonic()
        async with AsyncExitStack() as stack:
            connections=[]
            for _ in range(4):
                lockdown=await stack.enter_async_context(await create_using_usbmux(udid,connection_type="USB"))
                connections.append(await stack.enter_async_context(AfcService(lockdown)))
            print("AFC active: 4 USB connections, 4 verification workers, RAM-first processing",flush=True)
            for batch in batches:
                if stop.exists():
                    break
                if pending is not None and pending.done():
                    await pending
                queue=asyncio.Queue()
                for row in batch:
                    queue.put_nowait(row)
                results=[]
                tick=time.monotonic()
                failure=None
                try:
                    async with asyncio.TaskGroup() as group:
                        for afc in connections:
                            group.create_task(worker(afc,queue,results))
                except Exception as exc:
                    failure=exc
                usb_seconds+=time.monotonic()-tick
                if pending is not None:
                    await pending
                    pending=None
                if results:
                    copied+=len(results)
                    transferred+=sum(row[1] for row in results)
                    print(f"{copied}/{total} SIZE_CHECKED AFC batch",flush=True)
                    print(f"TRANSFERRED_BYTES {transferred}",flush=True)
                    print(f"THROUGHPUT {transferred/1e6/max(.001,usb_seconds):.2f}",flush=True)
                    pending=asyncio.create_task(reconcile(results,copied,transferred))
                if failure is not None:
                    if pending is not None:
                        await pending
                    raise failure
            if pending is not None:
                await pending
    finally:
        try:
            if pending is not None:
                await pending
        finally:
            try:
                if engine is not None:
                    await loop.run_in_executor(coordinator,engine.close)
            finally:
                coordinator.shutdown(wait=True)
    if stop.exists():
        print("Stopped safely. Completed backups retained.",flush=True)
        return 2
    if copied!=total or compared!=total:
        raise RuntimeError("Incomplete AFC import")
    print("Finished. No device media modified.",flush=True)
    if unknown:
        print("WARNING: Supported media complete; unsupported files were not backed up.",flush=True)
        return 3
    return 0

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode",choices=["scan","import"],default="import")
    parser.add_argument("--limit",type=int,default=500)
    parser.add_argument("--android",type=Path,default=ROOT/"exports/Samsung_Media")
    parser.add_argument("--output",type=Path,default=ROOT/"exports/iPhone_Media")
    args=parser.parse_args()
    if args.limit<0:
        parser.error("Limit must be nonnegative")
    try:
        raise SystemExit(asyncio.run(main(args)))
    except Exception:
        import traceback
        traceback.print_exc()
        raise SystemExit(1)
