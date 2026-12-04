"""RAM-first AFC reconciliation. No device writes."""
import hashlib
import io
import os
import shutil
import sqlite3
from pathlib import Path
from collections import defaultdict, Counter
from concurrent.futures import ThreadPoolExecutor
from PIL import Image, ImageOps
from ios_compare import local_files, digest, signature, write_reports, PIXELS

RESERVE=512*1024*1024

def pixels(source, suffix):
    if suffix.lower() not in PIXELS:
        return ""
    try:
        with Image.open(source) as image:
            if getattr(image,"n_frames",1)!=1:
                return ""
            image=ImageOps.exif_transpose(image).convert("RGBA")
            h=hashlib.sha256(f"{image.width}x{image.height}:RGBA:".encode())
            h.update(image.tobytes())
            return h.hexdigest()
    except Exception:
        return ""

class RamCompare:
    def __init__(self,session,android,backup):
        self.session=session.resolve()
        self.backup=backup.resolve()
        self.backup.mkdir(parents=True,exist_ok=True)
        self.cache=sqlite3.connect(self.backup.parent/"local_hash_index.sqlite3")
        self.db=sqlite3.connect(session/"comparison.sqlite3")
        self.cache.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.cache.execute("CREATE TABLE IF NOT EXISTS hashes(path TEXT PRIMARY KEY,size INTEGER,mtime INTEGER,ctime INTEGER,sha TEXT)")
        self.cache.execute("CREATE TABLE IF NOT EXISTS pixel_cache(sha TEXT PRIMARY KEY,pixel TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS results(relative TEXT PRIMARY KEY,size INTEGER,sha TEXT,status TEXT,backup TEXT,pixel TEXT)")
        self.db.commit()
        self.cache.commit()
        self.paths=defaultdict(list)
        count=0
        for root in (android/"originals",android/"iPhone_Ready",self.backup):
            for path in local_files(root):
                self.paths[path.stat().st_size].append(path)
                count+=1
                if count%10000==0:
                    print(f"Indexed {count:,} local paths",flush=True)
        self.pool=ThreadPoolExecutor(max_workers=4)
        self.counts=Counter()
        self.pixel_values={}
        self.new_paths=defaultdict(list)
        print(f"Local index ready: {count:,} paths",flush=True)

    def inspect_candidate(self,path,size):
        try:
            sig=signature(path)
            if sig[0]!=size:
                return None
            value=digest(path)
            if signature(path)==sig:
                return (str(path),sig,value)
        except OSError:
            return None
        return None

    def save(self,relative,source,size,h,mtime):
        target=self.backup/self.session.name/relative
        if not target.resolve().is_relative_to(self.backup):
            raise RuntimeError("Unsafe backup destination")
        target.parent.mkdir(parents=True,exist_ok=True)
        if shutil.disk_usage(target.parent).free<size+RESERVE:
            raise RuntimeError("Insufficient disk space for missing media")
        partial=target.with_name(target.name+".partial")
        if target.exists():
            raise RuntimeError("Backup destination collision")
        with partial.open("xb") as stream:
            if isinstance(source,Path):
                with source.open("rb") as src:
                    shutil.copyfileobj(src,stream,4*1024*1024)
            else:
                stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())
        if partial.stat().st_size!=size or digest(partial)!=h:
            raise RuntimeError("Backup checksum mismatch")
        if hasattr(mtime,"timestamp"):
            os.utime(partial,(mtime.timestamp(),mtime.timestamp()))
        partial.rename(target)
        return str(target)

    def batch(self,items):
        # SQLite and index ownership remain on one coordinator thread.
        candidates=[]
        for relative,size,h,source,mtime in items:
            paths=[]
            for path in self.paths[size]:
                try:
                    sig=signature(path)
                except OSError:
                    continue
                cached=self.cache.execute("SELECT sha FROM hashes WHERE path=? AND size=? AND mtime=? AND ctime=?",(str(path),*sig)).fetchone()
                if cached and cached[0]!=h:
                    continue
                paths.append(path)
            candidates.append(paths)
        def inspect(job):
            item,paths=job
            relative,size,h,source,mtime=item
            inspected=[]
            for path in paths:
                result=self.inspect_candidate(path,size)
                if result:
                    inspected.append(result)
                    if result[2]==h:
                        return result[0],inspected
            return None,inspected
        checked=list(self.pool.map(inspect,zip(items,candidates)))
        matches=[]
        for match, inspected in checked:
            matches.append((match, next((sig for path,sig,value in inspected if path==match),None)))
            for path,sig,value in inspected:
                self.cache.execute("INSERT OR REPLACE INTO hashes VALUES(?,?,?,?,?)",(path,*sig,value))
        def decode_item(source,suffix):
            return pixels(source if isinstance(source,Path) else io.BytesIO(source),suffix)
        pixel_jobs={}
        for relative,size,h,source,mtime in items:
            if h in self.pixel_values or h in pixel_jobs or relative.suffix.lower() not in PIXELS:
                continue
            cached=self.cache.execute("SELECT pixel FROM pixel_cache WHERE sha=?",(h,)).fetchone()
            if cached:
                self.pixel_values[h]=cached[0]
            else:
                pixel_jobs[h]=self.pool.submit(decode_item,source,relative.suffix)
        for h,job in pixel_jobs.items():
            value=job.result()
            self.pixel_values[h]=value
            if value:
                self.cache.execute("INSERT OR REPLACE INTO pixel_cache VALUES(?,?)",(h,value))
            else:
                print(f"WARNING: Pixel comparison unavailable for SHA256 {h}; exact comparison remains active.",flush=True)
        records=[]
        staged=[]
        for item,(match,match_sig) in zip(items,matches):
            relative,size,h,source,mtime=item
            if match and signature(Path(match))!=match_sig:
                raise RuntimeError(f"Existing backup changed during verification: {match}")
            if match:
                status="EXACT_BACKUP_MATCH"
            else:
                # A previous item in the same batch may have just saved this content.
                for path in self.new_paths.get((size,h),[]):
                    checked_path=self.inspect_candidate(path,size)
                    if checked_path and checked_path[2]==h:
                        match=str(path)
                        break
                if match:
                    status="EXACT_BACKUP_MATCH"
                else:
                    match=self.save(relative,source,size,h,mtime)
                    self.paths[size].append(Path(match))
                    self.new_paths[(size,h)].append(Path(match))
                    status="NEW_BACKUP"
            sig=signature(Path(match))
            self.cache.execute("INSERT OR REPLACE INTO hashes VALUES(?,?,?,?,?)",(match,*sig,h))
            records.append((str(relative),size,h,status,match,self.pixel_values.get(h,"")))
            if isinstance(source,Path):
                staged.append(source)
            self.counts[status]+=1
        self.cache.commit()
        self.db.executemany("INSERT INTO results VALUES(?,?,?,?,?,?)",records)
        self.db.commit()
        for path in staged:
            path.unlink()
        for row in records:
            print(f"{row[3]}: {row[0]}",flush=True)
        print(f"Comparison totals: {dict(self.counts)}",flush=True)
        groups=self.db.execute("SELECT count(*) FROM (SELECT sha FROM results WHERE sha<>'' GROUP BY sha HAVING count(*)>1)").fetchone()[0]
        print(f"DUPLICATE_GROUPS {groups}",flush=True)
        return len(records)

    def close(self):
        try:
            write_reports(self.db,self.session)
        finally:
            self.pool.shutdown(wait=True)
            self.db.close()
            self.cache.close()
