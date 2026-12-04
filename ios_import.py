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
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          encoding="utf-8", errors="replace", bufsize=1) as proc:
        try:
            for line in proc.stdout:
                line = line.rstrip()
                if line.startswith("Inventory:"):
                    started = time.monotonic()
                match = re.fullmatch(r"COMPARE_BATCH (\d+) (\d+)", line)
                if match:
                    done, total = map(int, match.groups())
                    compare(session, args.android.resolve(), output/"originals", cursor=cursor, final=False)
                    elapsed = max(0.001, time.monotonic() - (started or time.monotonic()))
                    rate = done / elapsed
                    eta = max(0, (total-done)/rate)
                    print(f"PROGRESS {done} {total} {rate:.4f} {eta:.1f}", flush=True)
                    (session / f"compare_ack_{done}").touch()
                else:
                    print(line, flush=True)
            result_code = proc.wait()
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        finally:
            compare(session, args.android.resolve(), output/"originals", cursor=cursor, final=True)
    # Completed results and any retained staging remain on disk.
    if args.mode == "import" and (session / "stop.request").exists():
        print("Stopped. Completed batches retained; no phone files modified.",flush=True)
    if result_code:
        raise SystemExit(result_code)
    print("Finished. No device media modified.",flush=True)

if __name__ == "__main__":
    main()
