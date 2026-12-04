"""Read-only iPhone comparison. Never deletes phone content."""
import csv
import hashlib
import shutil
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
import time
import re
from ios_compare import compare

ROOT = Path(__file__).resolve().parent
EXT = set(".jpg .jpeg .png .heic .heif .webp .gif .bmp .tif .tiff .dng .mp4 .mov .m4v .avi .3gp .aae".split())

def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()

def files(root):
    if root.is_dir():
        for path in root.rglob("*"):
            if path.is_file() and not path.is_symlink() and path.suffix.lower() in EXT and path.resolve().is_relative_to(root.resolve()):
                yield path

def reconcile(session, android, destination):
    index = {}
    sizes = defaultdict(list)
    for folder in (android / "originals", android / "iPhone_Ready", destination):
        for path in files(folder):
            sizes[path.stat().st_size].append(path)
    groups = defaultdict(list)
    output = session / "comparison.csv"
    with (session / "usb_results.csv").open(encoding="utf-8-sig", newline="") as stream, output.open("w", encoding="utf-8-sig", newline="") as result:
        writer = csv.writer(result)
        writer.writerow(["iphone_path","size","sha256","status","backup_path"])
        for row in csv.DictReader(stream):
            if row["status"] != "SIZE_CHECKED":
                writer.writerow([row["relative"],row["size"],"",row["status"],""])
                continue
            path = Path(row["path"]).resolve()
            if not path.is_relative_to((session / "staging").resolve()):
                raise RuntimeError("Unexpected staged path")
            size = int(row["size"])
            h = digest(path)
            if path.stat().st_size != size or h != row["sha256"]:
                raise RuntimeError("Staged copy changed")
            groups[h].append(row["relative"])
            match = None
            for candidate in sizes[size]:
                if candidate not in index:
                    index[candidate] = digest(candidate)
                if index[candidate] == h:
                    match = candidate
                    break
            if match:
                status = "EXACT_BACKUP_MATCH"
            else:
                relative = path.relative_to(session / "staging")
                match = destination / session.name / relative
                if not match.resolve().is_relative_to(destination.resolve()):
                    raise RuntimeError("Unsafe backup destination")
                match.parent.mkdir(parents=True, exist_ok=True)
                if match.exists():
                    raise RuntimeError("Backup destination already exists")
                shutil.copy2(path, match)
                if digest(match) != h:
                    raise RuntimeError("Backup checksum mismatch; staging retained")
                sizes[size].append(match)
                index[match] = h
                status = "NEW_BACKUP"
            writer.writerow([row["relative"],size,h,status,str(match)])
            result.flush()
            # The verified backup exists. Remove only the temporary PC copy.
            path.unlink()
            print(f"{status}: {row['relative']}", flush=True)
    with (session / "exact_duplicates.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["sha256","iphone_path","group_size","action"])
        for h, paths in groups.items():
            unique = list(dict.fromkeys(paths))
            if len(unique) > 1:
                for path in unique:
                    writer.writerow([h,path,len(unique),"REVIEW_ONLY"])
    print(f"Reports: {session}", flush=True)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["scan","import"], default="scan")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--android", type=Path, default=ROOT / "exports/Samsung_Media")
    parser.add_argument("--output", type=Path, default=ROOT / "exports/iPhone_Media")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("USB mode requires Windows")
    if args.limit < 0:
        parser.error("Limit must be nonnegative")
    output = args.output.resolve()
    session = output / "Reports" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    session.mkdir(parents=True)
    command = ["powershell.exe","-NoProfile","-STA","-ExecutionPolicy","Bypass","-File",str(ROOT / "ios_usb.ps1"),"-Destination",str(session),"-Mode",args.mode,"-Limit",str(args.limit)]
    if args.mode == "import":
        command.extend(["-Batch","64","-CoordinatorPID",str(os.getpid())])
    print(f"Session: {session}",flush=True)
    if args.mode == "scan":
        raise SystemExit(subprocess.run(command).returncode)
    cursor = {}
    started = None
    workers = min(4, max(1, os.cpu_count() or 1))
    print(f"Performance mode: USB producer + comparison worker + {workers} image verification threads", flush=True)

    def verify_batch(done, total, start_time):
        tick = time.monotonic()
        compare(session, args.android.resolve(), output/"originals", cursor=cursor,
                final=False, upto=done, workers=workers)
        elapsed = max(0.001, time.monotonic() - start_time)
        rate = done / elapsed
        eta = max(0, (total-done)/rate)
        print(f"Comparison batch duration: {time.monotonic()-tick:.2f}s", flush=True)
        print(f"PROGRESS {done} {total} {rate:.4f} {eta:.1f}", flush=True)
        (session / f"compare_ack_{done}").touch()

    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          encoding="utf-8", errors="replace", bufsize=1) as proc:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = None
            try:
                for line in proc.stdout:
                    line = line.rstrip()
                    if line.startswith("Inventory:"):
                        started = time.monotonic()
                    if future is not None and future.done():
                        future.result()
                    match = re.fullmatch(r"COMPARE_BATCH (\d+) (\d+)", line)
                    if match:
                        if future is not None:
                            future.result()
                        done, total = map(int, match.groups())
                        future = pool.submit(verify_batch, done, total, started or time.monotonic())
                        def stop_on_failure(job):
                            if job.exception() is not None and proc.poll() is None:
                                proc.kill()
                        future.add_done_callback(stop_on_failure)
                    else:
                        print(line, flush=True)
                result_code = proc.wait()
                if future is not None:
                    future.result()
            except BaseException:
                proc.kill()
                proc.wait()
                raise
            finally:
                if future is not None:
                    try:
                        future.result()
                    except Exception:
                        print("Comparison failed; staging retained.", flush=True)
                        raise
                compare(session, args.android.resolve(), output/"originals", cursor=cursor,
                        final=True, workers=workers)
    # Completed results and any retained staging remain on disk.
    if args.mode == "import" and (session / "stop.request").exists():
        print("Stopped. Completed batches retained; no phone files modified.",flush=True)
    if result_code:
        raise SystemExit(result_code)
    print("Finished. No device media modified.",flush=True)

if __name__ == "__main__":
    main()
