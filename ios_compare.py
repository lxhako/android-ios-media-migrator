"""Reconcile staged USB files; never modify phone contents."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
import csv
import hashlib
import os
import shutil
import sqlite3
from pathlib import Path
from collections import defaultdict
from PIL import Image, ImageOps

EXT = set(".jpg .jpeg .png .heic .heif .webp .gif .bmp .tif .tiff .dng .mp4 .mov .m4v .avi .3gp .aae".split())
PIXELS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}

def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()

def pixel_digest(path):
    if path.suffix.lower() not in PIXELS:
        return ""
    try:
        with Image.open(path) as image:
            if getattr(image, "n_frames", 1) != 1:
                return ""
            image = ImageOps.exif_transpose(image).convert("RGBA")
            h = hashlib.sha256(f"{image.width}x{image.height}:RGBA:".encode())
            h.update(image.tobytes())
            return h.hexdigest()
    except Exception:
        return ""

def signature(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

def local_files(root):
    if root.is_dir():
        for path in root.rglob("*"):
            if path.is_file() and not path.is_symlink() and path.suffix.lower() in EXT and path.resolve().is_relative_to(root.resolve()):
                yield path.resolve()

def write_reports(db, session):
    rows = db.execute("SELECT relative,size,sha,status,backup,pixel FROM results ORDER BY relative").fetchall()
    reports = [
        ("comparison.csv", ["iphone_path","size","sha256","status","backup_path","pixel_sha256"], rows)
    ]
    for column, filename in ((2,"exact_duplicates.csv"),(5,"pixel_duplicates.csv")):
        groups = defaultdict(list)
        for row in rows:
            if row[column] and row[3] in ("EXACT_BACKUP_MATCH","NEW_BACKUP"):
                groups[row[column]].append(row)
        review = []
        for h, items in groups.items():
            if len(items) > 1:
                for item in items:
                    review.append((h,item[0],item[2],item[4],len(items),"REVIEW_ONLY"))
        reports.append((filename,["group_hash","iphone_path","sha256","backup_path","group_size","action"],review))
    for filename, headers, records in reports:
        target = session / filename
        temp = target.with_suffix(".tmp")
        with temp.open("w",encoding="utf-8-sig",newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(headers)
            writer.writerows(records)
        os.replace(temp,target)
    counts = dict(db.execute("SELECT status,count(*) FROM results GROUP BY status"))
    print(f"Comparison totals: {counts}",flush=True)

def compare(session, android, backup, cursor=None, final=True, upto=None, workers=1):
    session, android, backup = map(Path.resolve,(session,android,backup))
    backup.mkdir(parents=True,exist_ok=True)
    journal = session / "usb_results.csv"
    if not journal.exists():
        return
    cache = sqlite3.connect(backup.parent / "local_hash_index.sqlite3")
    db = sqlite3.connect(session / "comparison.sqlite3")
    try:
        cache.execute("CREATE TABLE IF NOT EXISTS hashes(path TEXT PRIMARY KEY,size INTEGER,mtime INTEGER,ctime INTEGER,sha TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS results(relative TEXT PRIMARY KEY,size INTEGER,sha TEXT,status TEXT,backup TEXT,pixel TEXT)")
        db.commit()
        cache.commit()
        with journal.open(encoding="utf-8-sig",newline="") as stream:
            headers = next(csv.reader([stream.readline()]))
            if cursor is not None and cursor.get("offset"):
                stream.seek(cursor["offset"])
            reader = csv.DictReader(iter(stream.readline, ""), fieldnames=headers)
            previous = cursor.get("rows", 0) if cursor is not None else 0
            records = list(reader if upto is None else islice(reader, max(0, upto-previous)))
            if upto is not None and previous + len(records) != upto:
                raise RuntimeError("USB journal shorter than announced batch")
            pending = [row for row in records if not db.execute("SELECT 1 FROM results WHERE relative=?",(row["relative"],)).fetchone()]
            next_offset = stream.tell()
        if not pending:
            if cursor is not None:
                cursor["offset"] = next_offset
                cursor["rows"] = previous + len(records)
            if final:
                write_reports(db,session)
            return
        sizes = defaultdict(list)
        needed = {int(row["size"]) for row in pending if row["status"]=="SIZE_CHECKED"}
        # Reuse the persistent index across batches, refresh filesystem inventory once per session.
        marker = session / "local_index_ready"
        if not marker.exists():
            print("Indexing existing backup paths...",flush=True)
            cache.execute("CREATE TABLE IF NOT EXISTS paths(path TEXT PRIMARY KEY,size INTEGER)")
            cache.execute("CREATE INDEX IF NOT EXISTS paths_size ON paths(size)")
            cache.execute("DELETE FROM paths")
            count = 0
            for root in (android/"originals",android/"iPhone_Ready",backup):
                for path in local_files(root):
                    cache.execute("INSERT OR REPLACE INTO paths VALUES(?,?)",(str(path),path.stat().st_size))
                    count += 1
                    if count % 5000 == 0:
                        print(f"Indexed {count:,} local paths",flush=True)
            cache.commit()
            marker.touch()
        cache.execute("CREATE INDEX IF NOT EXISTS paths_size ON paths(size)")
        cache.commit()
        for size in needed:
            sizes[size] = [Path(p) for (p,) in cache.execute("SELECT path FROM paths WHERE size=?",(size,))]
        def inspect(row):
            if row["status"] != "SIZE_CHECKED":
                return "", ""
            path = Path(row["path"]).resolve()
            if not path.is_relative_to((session/"staging").resolve()):
                raise RuntimeError("Unsafe staged path")
            h = digest(path)
            if path.stat().st_size != int(row["size"]) or h != row["sha256"]:
                raise RuntimeError("Staged copy changed")
            return h, pixel_digest(path)
        # Limit concurrent image decoding to four workers to bound memory use.
        with ThreadPoolExecutor(max_workers=max(1,min(4,workers))) as pool:
            inspected = list(pool.map(inspect,pending))
        for row, (checked_hash, checked_pixel) in zip(pending,inspected):
            relative = row["relative"]
            size = int(row["size"])
            h = pixel = match = ""
            status = row["status"]
            path = None
            if status == "SIZE_CHECKED":
                path = Path(row["path"]).resolve()
                if not path.is_relative_to((session/"staging").resolve()):
                    raise RuntimeError("Unsafe staged path")
                h = checked_hash
                if path.stat().st_size != size or h != row["sha256"]:
                    raise RuntimeError("Staged copy changed")
                pixel = checked_pixel
                for candidate in sizes[size]:
                    if not candidate.is_file():
                        continue
                    sig = signature(candidate)
                    if sig[0] != size:
                        continue
                    cached = cache.execute("SELECT sha FROM hashes WHERE path=? AND size=? AND mtime=? AND ctime=?",(str(candidate),*sig)).fetchone()
                    candidate_hash = cached[0] if cached else digest(candidate)
                    if signature(candidate) != sig:
                        continue
                    cache.execute("INSERT OR REPLACE INTO hashes VALUES(?,?,?,?,?)",(str(candidate),*sig,candidate_hash))
                    # Re-read a matching backup before discarding staging.
                    if candidate_hash == h and digest(candidate) == h and signature(candidate)==sig:
                        match = str(candidate)
                        break
                if match:
                    status = "EXACT_BACKUP_MATCH"
                else:
                    target = backup / session.name / path.relative_to(session/"staging")
                    if not target.resolve().is_relative_to(backup):
                        raise RuntimeError("Unsafe backup destination")
                    target.parent.mkdir(parents=True,exist_ok=True)
                    if not target.exists():
                        with path.open("rb") as source, target.open("xb") as dest:
                            shutil.copyfileobj(source,dest)
                            dest.flush()
                            os.fsync(dest.fileno())
                        shutil.copystat(path,target)
                    if digest(target) != h:
                        raise RuntimeError("Backup checksum mismatch; staging retained")
                    match = str(target)
                    sig = signature(target)
                    cache.execute("INSERT OR REPLACE INTO hashes VALUES(?,?,?,?,?)",(match,*sig,h))
                    cache.execute("INSERT OR REPLACE INTO paths VALUES(?,?)",(match,size))
                    sizes[size].append(target)
                    status = "NEW_BACKUP"
            cache.commit()
            db.execute("INSERT INTO results VALUES(?,?,?,?,?,?)",(relative,size,h,status,match,pixel))
            db.commit()
            if path is not None:
                path.unlink()
            print(f"{status}: {relative}",flush=True)
        if cursor is not None:
            cursor["offset"] = next_offset
            cursor["rows"] = previous + len(records)
        if final:
            write_reports(db,session)
        else:
            counts = dict(db.execute("SELECT status,count(*) FROM results GROUP BY status"))
            print(f"Comparison totals: {counts}",flush=True)
    finally:
        db.close()
        cache.close()

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("session","android","backup"):
        p.add_argument("--"+name,type=Path,required=True)
    a = p.parse_args()
    compare(a.session,a.android,a.backup)
