"""Read-only AFC benchmark. No phone writes, no persistent media copies."""
import argparse
import asyncio
import csv
import hashlib
import posixpath
import time
from datetime import datetime
from pathlib import Path
from pymobiledevice3.usbmux import list_devices
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService

EXT = set(".jpg .jpeg .png .heic .heif .webp .gif .bmp .tif .tiff .dng .mp4 .mov .m4v .avi .3gp .aae".split())
ROOT = Path(__file__).resolve().parent
CHUNK = 4 * 1024 * 1024

async def inventory(udid, limit):
    paths = []
    async with await create_using_usbmux(udid, connection_type="USB") as lockdown:
        async with AfcService(lockdown) as afc:
            async for folder, dirs, names in afc.walk("/DCIM"):
                for name in sorted(names):
                    if posixpath.splitext(name)[1].lower() in EXT:
                        paths.append(posixpath.join(folder,name))
                        if len(paths) >= limit:
                            return paths
    return paths

async def run_trial(udid, paths, workers, session):
    queue = asyncio.Queue()
    for path in paths:
        queue.put_nowait(path)
    results = {}
    transferred = 0
    started = time.monotonic()
    async def worker():
        nonlocal transferred
        async with await create_using_usbmux(udid, connection_type="USB") as lockdown:
            async with AfcService(lockdown) as afc:
                while not queue.empty():
                    path = queue.get_nowait()
                    before = await afc.stat(path)
                    size = int(before["st_size"])
                    if size <= 0:
                        raise RuntimeError(f"Empty or unavailable media: {path}")
                    handle = await afc.fopen(path, "r")
                    h = hashlib.sha256()
                    received = 0
                    try:
                        while received < size:
                            data = await afc.fread(handle, min(CHUNK, size-received))
                            if not data:
                                raise RuntimeError(f"Unexpected EOF: {path}")
                            received += len(data)
                            h.update(data)
                    finally:
                        await afc.fclose(handle)
                    after = await afc.stat(path)
                    if received != size or any(before.get(k) != after.get(k) for k in ("st_size","st_mtime")):
                        raise RuntimeError(f"File changed or incomplete: {path}")
                    results[path] = (size,h.hexdigest())
                    transferred += received
                    if len(results) % 25 == 0 or len(results) == len(paths):
                        elapsed = max(.001,time.monotonic()-started)
                        speed = len(results)/elapsed
                        print(f"{workers} workers: {len(results)}/{len(paths)} | {speed:.2f} files/s | {transferred/1e6/elapsed:.2f} MB/s | estimated full 37326 files: {37326/speed/60:.1f} min",flush=True)
    async with asyncio.TaskGroup() as group:
        for _ in range(workers):
            group.create_task(worker())
    elapsed = time.monotonic()-started
    if len(results) != len(paths):
        raise RuntimeError("Incomplete trial")
    with (session/f"workers_{workers}.csv").open("w",encoding="utf-8-sig",newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["path","size","sha256"])
        for path,(size,h) in sorted(results.items()):
            writer.writerow([path,size,h])
    print(f"RESULT workers={workers} files={len(results)} seconds={elapsed:.2f} files_per_second={len(results)/elapsed:.3f} MB_per_second={transferred/1e6/elapsed:.3f}",flush=True)
    return results, elapsed, transferred

async def main(args):
    devices = [d for d in await list_devices() if d.connection_type == "USB"]
    if len(devices) != 1:
        raise RuntimeError(f"Expected exactly one trusted USB iPhone; found {len(devices)}")
    udid = devices[0].serial
    session = ROOT/"exports/iPhone_Media/Reports"/("AFC_"+datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    session.mkdir(parents=True)
    print(f"Session: {session}",flush=True)
    print("Enumerating AFC /DCIM (read-only)...",flush=True)
    paths = await asyncio.wait_for(inventory(udid,args.limit),timeout=300)
    if not paths:
        raise RuntimeError("No media exposed through AFC /DCIM. Use existing Shell engine.")
    print(f"Sample: {len(paths)} files. Each trial reads the same paths; no media is saved.",flush=True)
    baseline = None
    summary = []
    for workers in args.workers:
        try:
            result, elapsed, transferred = await asyncio.wait_for(run_trial(udid,paths,workers,session),timeout=args.timeout)
            if baseline is None:
                baseline = result
            elif result != baseline:
                raise RuntimeError("Content or sample changed across trials")
            summary.append((workers,len(result),elapsed,len(result)/elapsed,transferred/1e6/elapsed))
        except Exception as exc:
            print(f"FAILED workers={workers}: {exc!r}",flush=True)
            if baseline is None:
                raise
            break
    with (session/"benchmark.csv").open("w",encoding="utf-8-sig",newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["workers","files","seconds","files_per_second","MB_per_second"])
        writer.writerows(summary)
    best = max(summary,key=lambda row:row[3])
    print(f"BEST: {best[0]} workers, {best[3]:.2f} files/s; read-only projection {37326/best[3]/60:.1f} min",flush=True)
    print("Benchmark only: no backup comparison or phone deletion performed.",flush=True)
    print(f"Reports: {session}",flush=True)

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--limit",type=int,default=500)
    p.add_argument("--workers",type=int,nargs="+",default=[1,2,4],choices=[1,2,4])
    p.add_argument("--timeout",type=int,default=600)
    a = p.parse_args()
    if not 1 <= a.limit <= 5000 or a.timeout <= 0:
        p.error("Limit must be 1..5000 and timeout positive")
    asyncio.run(main(a))
