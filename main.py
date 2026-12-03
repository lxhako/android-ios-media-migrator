import csv
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
from media_cache import Cache
from issue_store import archive_issue, append_issue
from library_audit import audit, history
from contextlib import ExitStack
from metadata_report import generate_report
from exiftool import ExifToolHelper
from bulk import chunks, remote_stats, remote_hashes, pull_batch, gib, category
from collections import defaultdict
from datetime import datetime
from pathlib import Path, PurePosixPath

from PySide6.QtCore import QThread, Signal, Qt, QTimer, QSize
from PySide6.QtGui import QFont, QPalette, QColor
from appearance import STYLE, icon, stat_card, CATEGORY_ICONS
from PySide6.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QTreeWidget, QTreeWidgetItem, QFileDialog,
    QProgressBar, QPlainTextEdit, QCheckBox, QMessageBox, QLineEdit, QHeaderView, QFrame, QSplitter, QScrollArea, QSizePolicy, QComboBox, QStackedWidget, QDialog)

ROOT = Path(__file__).resolve().parent
ADB = ROOT / "tools/platform-tools/adb.exe"
EXIF = ROOT / "tools/exiftool/exiftool.exe"
EXT = set(".jpg .jpeg .png .heic .heif .webp .gif .bmp .tiff .tif .dng .avif .mp4 .mov .m4v .3gp .avi .mkv .webm .mts .mpg .mpeg".split())
VIDEO = set(".mp4 .mov .m4v .3gp .avi .mkv .webm .mts .mpg .mpeg".split())
WRITABLE_VIDEO = {".mp4", ".mov", ".m4v", ".3gp"}

def run(args, timeout=180):
    args = list(args)
    if str(args[0]) == str(EXIF):
        args[1:1] = ["-charset", "FileName=UTF8"]
    p = subprocess.run([str(x) for x in args], capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"Exit {p.returncode}: " + (p.stderr.decode("utf-8", "replace").strip() or p.stdout.decode("utf-8", "replace").strip() or "No diagnostic output"))
    return p.stdout

def adb(serial, *args, timeout=180):
    return run([ADB, "-s", serial, *args], timeout)

def device():
    lines = run([ADB, "devices", "-l"]).decode().splitlines()
    ready = [line.split()[0] for line in lines[1:] if len(line.split()) >= 2 and line.split()[1] == "device"]
    if len(ready) != 1:
        raise RuntimeError("Connect exactly one authorized Android device.")
    return ready[0]

def read_device_health(serial=None, include_details=False):
    serial = serial or device()
    raw = adb(serial, "shell", "dumpsys battery", timeout=8).decode("utf-8", "replace")
    fields = {}
    for line in raw.splitlines():
        if ":" in line:
            key, value = line.strip().split(":", 1)
            fields[key.lower()] = value.strip()
    from battery_policy import parse_battery
    health = parse_battery(fields)
    health["serial"] = serial
    if include_details:
        from device_info import read_properties
        health.update(read_properties(adb, serial))
        try:
            raw = adb(serial, "shell", "df -k /storage/emulated/0", timeout=10).decode("utf-8", "replace")
            columns = raw.strip().splitlines()[-1].split()
            health["storage_total"] = int(columns[1]) * 1024
            health["storage_free"] = int(columns[3]) * 1024
        except (ValueError, IndexError, RuntimeError, subprocess.TimeoutExpired):
            pass
    return health

class HealthProbe(QThread):
    result = Signal(object)
    failed = Signal(str)

    def __init__(self, serial=None, include_details=False):
        super().__init__()
        self.serial = serial
        self.include_details = include_details

    def run(self):
        try:
            self.result.emit(read_device_health(self.serial, self.include_details))
        except Exception as exc:
            self.failed.emit(str(exc))

def scan(serial):
    # NUL-delimited paths, including spaces and Unicode. Prune private/cache trees.
    cmd = "find /storage/emulated/0 -type d \\( -name '.*' -o -path '/storage/emulated/0/Android/data' -o -path '/storage/emulated/0/Android/obb' \\) -prune -o -type f -print0"
    raw = adb(serial, "shell", cmd, timeout=600)
    groups = defaultdict(list)
    for value in raw.split(b"\0"):
        if not value:
            continue
        p = value.decode("utf-8")
        prefix = "/storage/emulated/0/"
        if not p.startswith(prefix):
            continue
        rel = PurePosixPath(p[len(prefix):])
        if rel.suffix.lower() not in EXT:
            continue
        if any(("whatsapp" in x.casefold() and "sticker" in x.casefold()) or x.casefold() in {"whatsapp stickers", "whatsapp sticker packs", "whatsapp backup excluded stickers", "whatsapp profile photos", "whatsapp bug report attachments", "cache", "thumbnails"} for x in rel.parts):
            continue
        groups[str(rel.parent)].append(p)
    return dict(sorted(groups.items()))

def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def safe_path(root, remote):
    rel = PurePosixPath(remote).relative_to("/storage/emulated/0")
    parts = []
    for part in rel.parts:
        clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", part).rstrip(" .")
        if not clean or clean.split(".")[0].upper() in {"CON","PRN","AUX","NUL", *("COM"+str(i) for i in range(1,10)), *("LPT"+str(i) for i in range(1,10))}:
            clean = "_" + clean
        if clean != part or len(clean) > 160:
            suffix = Path(clean).suffix
            clean = clean[:120] + "_" + hashlib.sha256(part.encode()).hexdigest()[:12] + suffix
        parts.append(clean)
    target = root.joinpath(*parts)
    if not target.resolve().is_relative_to(root.resolve()):
        raise RuntimeError("Unsafe output path")
    return target

def filename_date(name):
    match = re.search(r"(?<!\d)((?:19|20)\d{2})[-_]?(\d{2})[-_]?(\d{2})(?:[T_ -]?(\d{2})[-_:]?(\d{2})[-_:]?(\d{2}))?(?!\d)", name)
    if match:
        try:
            d = datetime(*[int(x or 0) for x in match.groups()])
            if 1990 <= d.year <= datetime.now().year and d <= datetime.now():
                return d, "filename" if match.group(4) else "filename (day only)"
        except ValueError:
            pass
    return None, ""

def metadata(path, mtime, et, source_name=None):
    args = ["-G1", "-api", "QuickTimeUTC=1", "-DateTimeOriginal",
            "-CreateDate", "-CreationDate", "-DateCreated", "-OffsetTimeOriginal", path]
    try:
        data = et.execute_json(*args)[0]
    except Exception:
        data = json.loads(run([EXIF, "-j", *args]).decode("utf-8"))[0]
    if data.get("Error") or data.get("ExifTool:Error"):
        raise RuntimeError(str(data.get("Error") or data.get("ExifTool:Error")))
    for key in ("ExifIFD:DateTimeOriginal", "EXIF:DateTimeOriginal", "XMP-exif:DateTimeOriginal", "XMP:DateTimeOriginal", "Keys:CreationDate",
                "QuickTime:CreateDate", "ExifIFD:CreateDate", "EXIF:CreateDate", "XMP-xmp:CreateDate",
                "XMP-photoshop:DateCreated"):
        value = str(data.get(key, ""))
        try:
            d = datetime.strptime(value[:19], "%Y:%m:%d %H:%M:%S")
            if 1900 <= d.year <= datetime.now().year:
                if key in {"ExifIFD:DateTimeOriginal", "EXIF:DateTimeOriginal"} and len(value) == 19:
                    value += str(data.get("ExifIFD:OffsetTimeOriginal", data.get("EXIF:OffsetTimeOriginal", "")))
                return value, key, True
        except ValueError:
            pass
    # Recognize Unix millisecond names only when consistent with the Android date.
    name = Path(source_name) if source_name is not None else path
    d, source = filename_date(name.name)
    if not d:
        epoch = re.fullmatch(r"(?:ae_)?(\d{13})", name.stem)
        if epoch:
            candidate = int(epoch.group(1)) / 1000
            if abs(candidate - mtime) < 86400:
                d, source = datetime.fromtimestamp(candidate), "filename epoch (estimated)"
    if d and source == "filename (day only)":
        original = datetime.fromtimestamp(mtime)
        if original.date() == d.date():
            d = original
            source = "filename day + Android modification time"
    if not d:
        d = datetime.fromtimestamp(mtime)
        source = "Android modification time (estimated)"
    return d.strftime("%Y:%m:%d %H:%M:%S"), source, False

def set_prepared_times(path, value, et):
    # Use the historical capture/estimated date for the prepared copy only.
    # Preserve an explicit offset when provided; otherwise use Windows local time.
    text = value[:10].replace(":", "-") + value[10:]
    try:
        stamp = datetime.fromisoformat(text).timestamp()
    except ValueError:
        stamp = datetime.strptime(value[:19], "%Y:%m:%d %H:%M:%S").timestamp()
    os.utime(path, (stamp, stamp))
    if os.name == "nt":
        try:
            et.execute("-FileCreateDate=" + value, path)
        except Exception:
            run([EXIF, "-FileCreateDate=" + value, path])

def actual_suffix(path):
    with path.open("rb") as stream:
        head = stream.read(32)
    ext = path.suffix.lower()
    if head[:4] == b"RIFF":
        if head[8:12] == b"WEBP":
            return ".webp"
        if head[8:12] == b"AVI ":
            return ".avi"
        raise RuntimeError("Unrecognized RIFF media subtype")
    if head.startswith(b"\xff\xd8\xff"):
        return ext if ext in {".jpg", ".jpeg"} else ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if ext in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
        raise RuntimeError("Invalid media signature; original retained, prepared copy not created")
    return ext

def prepare(path, value, et):
    ext = path.suffix.lower()
    if ext in WRITABLE_VIDEO:
        args = ["-api", "QuickTimeUTC=1", "-QuickTime:CreateDate=" + value, "-Keys:CreationDate=" + value]
    elif ext in {".jpg", ".jpeg", ".heic", ".heif", ".png", ".webp", ".tif", ".tiff"}:
        args = ["-EXIF:DateTimeOriginal=" + value, "-EXIF:CreateDate=" + value]
    else:
        return "unsupported metadata format"
    try:
        et.execute("-overwrite_original", "-P", *args, path)
    except Exception:
        run([EXIF, "-overwrite_original", "-P", *args, path])
    # Verify the actual written tag, not a filename/filesystem fallback.
    tag = "Keys:CreationDate" if ext in WRITABLE_VIDEO else "ExifIFD:DateTimeOriginal"
    read_args = ["-j", "-G1", "-api", "QuickTimeUTC=1",
                 "-CreationDate", "-DateTimeOriginal", path]
    try:
        data = et.execute_json(*read_args[1:])[0]
    except Exception:
        data = json.loads(run([EXIF, *read_args]).decode("utf-8"))[0]
    actual = str(data.get(tag, ""))
    if actual[:19] != value[:19]:
        # Retry with the standalone invocation used in the successful JPEG pilot.
        run([EXIF, "-overwrite_original", "-P", *args, path])
        data = json.loads(run([EXIF, *read_args]).decode("utf-8"))[0]
        actual = str(data.get(tag, ""))
    if actual[:19] != value[:19]:
        raise RuntimeError(f"Recovered {tag} verification failed: expected {value}, read {actual or 'missing'}")
    return "metadata written and verified (estimated)"

class Worker(QThread):
    result = Signal(object)
    log = Signal(str)
    progress = Signal(int, int)
    metrics = Signal(str)
    failed = Signal(str)

    def __init__(self, job, serial=None, files=None, destination=None, repair=False, workers=4, reuse_hashes=False):
        super().__init__()
        self.job, self.serial, self.files, self.destination, self.repair = job, serial, files, destination, repair
        self.workers = max(1, min(16, int(workers)))
        self.reuse_hashes = reuse_hashes

    def run(self):
        try:
            if self.job == "scan":
                serial = device()
                model = adb(serial, "shell", "getprop ro.product.model").decode().strip()
                groups = scan(serial)
                self.log.emit(f"Found {sum(map(len, groups.values())):,} media files. Measuring storage...")
                stats = {}
                for group in chunks([p for paths in groups.values() for p in paths]):
                    if self.isInterruptionRequested():
                        raise RuntimeError("Scan cancelled")
                    stats.update(remote_stats(adb, serial, group))
                    self.metrics.emit(f"Measured {len(stats):,} files")
                    self.progress.emit(len(stats), sum(map(len, groups.values())))
                empty = {p for p, stat in stats.items() if stat is not None and stat[0] == 0}
                if empty:
                    self.log.emit(f"Excluded {len(empty):,} empty files (no media content).")
                groups = {folder: [p for p in paths if p not in empty] for folder, paths in groups.items()}
                groups = {folder: paths for folder, paths in groups.items() if paths}
                self.result.emit((serial, model, groups, stats))
            elif self.job == "hash":
                root = Path(self.destination)
                root.mkdir(parents=True, exist_ok=True)
                cache = Cache(root / "media_cache.db")
                done = hits = indexed = 0
                try:
                    for batch in chunks(self.files):
                        if self.isInterruptionRequested():
                            break
                        stats = remote_stats(adb, self.serial, batch)
                        missing = [p for p in batch if not cache.get(self.serial, p, stats.get(p))]
                        hits += len(batch) - len(missing)
                        hashes = remote_hashes(adb, self.serial, missing) if missing else {}
                        after = remote_stats(adb, self.serial, missing) if missing else {}
                        for p, digest in hashes.items():
                            if digest and stats.get(p) and stats.get(p) == after.get(p):
                                cache.put(self.serial, p, stats[p], digest)
                                indexed += 1
                        cache.commit()
                        done += len(batch)
                        self.progress.emit(done, len(self.files))
                        self.metrics.emit(f"Hash indexing: {done:,}/{len(self.files):,} | {hits+indexed:,} valid")
                    self.result.emit(f"Hash indexing processed {done:,}/{len(self.files):,}; {hits+indexed:,} indexed; {done-hits-indexed:,} failed.")
                finally:
                    cache.close()
            elif self.job == "audit":
                self.metrics.emit("Auditing local originals and prepared-copy records...")
                self.result.emit(audit(self.destination, self.isInterruptionRequested, self.progress.emit))
            elif self.job == "history":
                self.result.emit(history(self.destination))
            elif self.job == "report":
                self.metrics.emit("Reading metadata from all prepared files...")
                output, count = generate_report(EXIF, Path(self.destination))
                self.result.emit(f"Metadata report: {count:,} files. Saved to {output}")
            elif self.job == "preflight":
                root = Path(self.destination)
                root.mkdir(parents=True, exist_ok=True)
                stats = remote_stats(adb, self.serial, self.files)
                missing = prepared = largest = unknown = 0
                for p in self.files:
                    if self.isInterruptionRequested():
                        raise RuntimeError("Preflight cancelled")
                    stat = stats.get(p)
                    if stat is None:
                        unknown += 1
                        continue
                    size = stat[0]
                    largest = max(largest, size)
                    try:
                        if not safe_path(root / "originals", p).exists():
                            missing += size
                        if self.repair and not safe_path(root / "iPhone_Ready", p).exists():
                            prepared += size
                    except (OSError, ValueError, RuntimeError):
                        unknown += 1
                required = missing + prepared + (2 * largest if self.repair else 0)
                self.result.emit((required, shutil.disk_usage(root).free, unknown))
            else:
                self.export()
        except Exception as exc:
            self.failed.emit(str(exc))

    def export(self):
        root = Path(self.destination)
        originals = root / "originals"
        ready = root / "iPhone_Ready"
        originals.mkdir(parents=True, exist_ok=True)
        if self.repair:
            ready.mkdir(parents=True, exist_ok=True)
        report = root / ("media_report_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".csv")
        seen = {}
        verified = {}
        run_id = report.stem.removeprefix("media_report_")
        review_copies = review_failures = existing_count = downloaded_count = 0
        errors = warnings = done = transferred = 0
        total = len(self.files)
        started = time.monotonic()
        by_folder = defaultdict(list)
        for path in self.files:
            by_folder[str(PurePosixPath(path).parent)].append(path)

        # Each thread owns its own persistent ExifTool process. No shared protocol
        # streams, temporary filenames, report writer or duplicate dictionary.
        local = threading.local()
        helper_lock = threading.Lock()
        helpers = ExitStack()

        def helper():
            if not hasattr(local, "et"):
                with helper_lock:
                    local.et = helpers.enter_context(
                        ExifToolHelper(executable=str(EXIF), common_args=["-charset", "FileName=UTF8"]))
            return local.et

        def process(remote, target, size, mtime, digest, duplicate, output, suffix):
            status = "verified original"
            warning = 0
            et = helper()
            value, source, embedded = metadata(target, mtime, et)
            if self.repair:
                if suffix != target.suffix.lower():
                    status += f"; corrected extension to {suffix}"
                output.parent.mkdir(parents=True, exist_ok=True)
                # Independent working directory per file, preserving the real extension.
                with tempfile.TemporaryDirectory(prefix="prepare_", dir=root) as work:
                    prepared = Path(work) / ("prepared" + suffix)
                    try:
                        shutil.copy2(target, prepared)
                        if not embedded:
                            note = prepare(prepared, value, et)
                            status += "; " + note
                            warning = int(note.startswith("unsupported"))
                        set_prepared_times(prepared, value, et)
                        prepared.replace(output)
                    except Exception as exc:
                        raise RuntimeError("Prepared copy failed: " + str(exc)) from exc
            return [remote, str(target), size, digest, duplicate if duplicate != remote else "",
                    value, source, status, str(output or "")], warning

        # The coordinator alone writes originals and reports, and reserves output
        # names before scheduling work. All tasks finish before staging is removed.
        def save_issue(remote, target, reason):
            nonlocal review_copies, review_failures
            archived = ""
            try:
                archived = archive_issue(root, remote, target, verified.get(remote), sha256)
                review_copies += bool(archived)
            except Exception as exc:
                review_failures += 1
                self.log.emit(f"Review copy unavailable: {remote}: {exc}")
            try:
                append_issue(root, run_id, remote, target, reason, archived)
            except Exception as exc:
                review_failures += 1
                self.log.emit(f"Issue manifest write failed: {remote}: {exc}")

        def record(row, warning=0):
            nonlocal done, errors, warnings
            writer.writerow(row)
            if warning or row[7].startswith("ERROR:"):
                save_issue(row[0], row[1], row[7])
            done += 1
            errors += int(row[7].startswith("ERROR:"))
            warnings += warning
            stream.flush()
            if done % 10 == 0 or done == total or row[7].startswith("ERROR:"):
                elapsed = max(time.monotonic() - started, .001)
                eta = elapsed / done * (total - done)
                self.progress.emit(done, total)
                self.metrics.emit(f"{done:,}/{total:,} | {transferred/1024**2/elapsed:.2f} MiB/s effective copy | {done/elapsed:.1f} files/s | ETA {eta/60:.1f} min | {errors} errors | {warnings} warnings")

        def failure(remote, target, exc):
            self.log.emit(f"Error: {remote}: {exc}")
            record([remote, str(target), "", verified.get(remote, ""), "", "", "", "ERROR: " + str(exc), ""])

        self.log.emit(f"Parallel metadata workers: {self.workers}; full SHA-256 verification enabled.")
        claimed = {}
        cache = Cache(root / "media_cache.db")
        hits = reused = 0
        jobs = {}
        reserved = 0

        def drain(mode="all"):
            nonlocal reserved
            if not jobs:
                return
            if mode == "all":
                finished = list(jobs)
            elif mode == "ready":
                finished = [future for future in jobs if future.done()]
            else:
                finished = wait(jobs, return_when=FIRST_COMPLETED).done
            for future in as_completed(finished):
                remote, target, space, mtime = jobs.pop(future)
                reserved -= space
                try:
                    row, warning = future.result()
                    if row[8]:
                        cache.save_prepared(self.serial, remote, row[3] + ":" + str(mtime), row[8], sha256(Path(row[8])), row[5], row[6], row[7])
                    record(row, warning)
                except Exception as exc:
                    failure(remote, target, exc)
            if finished:
                cache.commit()

        def phase(message):
            elapsed = max(time.monotonic() - started, .001)
            eta = f"{elapsed / done * (total-done) / 60:.1f} min" if done else "calculating"
            self.metrics.emit(f"{done:,}/{total:,} | {message} | {len(jobs)} queued | {done/elapsed:.1f} files/s | ETA {eta} | {errors} errors | {warnings} warnings")

        try:
            with ThreadPoolExecutor(max_workers=self.workers) as pool, report.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["android_path","local_path","bytes","sha256","duplicate_of","date","date_source","status","prepared_path"])
                for folder, paths in by_folder.items():
                    for batch in chunks(paths):
                        if self.isInterruptionRequested():
                            break
                        drain("ready")
                        self.log.emit(f"Processing {folder} ({len(batch)} files)")
                        phase("Checking source file information")
                        stats = remote_stats(adb, self.serial, batch)
                        hashes = {p: cache.get(self.serial, p, stats.get(p)) for p in batch} if self.reuse_hashes else {}
                        hits += sum(bool(v) for v in hashes.values())
                        missing_hashes = [p for p in batch if not hashes.get(p)]
                        if missing_hashes:
                            phase(f"Hashing {len(missing_hashes)} source files")
                        fresh = remote_hashes(adb, self.serial, missing_hashes) if missing_hashes else {}
                        after = remote_stats(adb, self.serial, missing_hashes) if missing_hashes else {}
                        for p, digest in fresh.items():
                            hashes[p] = digest if stats.get(p) == after.get(p) else None
                            cache.put(self.serial, p, stats.get(p), hashes[p])
                        cache.commit()
                        targets = {}
                        for p in batch:
                            try:
                                targets[p] = safe_path(originals, p)
                            except (OSError, ValueError, RuntimeError) as exc:
                                failure(p, "", exc)
                        batch = [p for p in batch if p in targets]
                        missing = [p for p in batch if not targets[p].exists() and stats.get(p) and hashes.get(p)]
                        need = sum(stats[p][0] for p in missing)
                        if shutil.disk_usage(root).free < need + reserved:
                            drain()
                            if shutil.disk_usage(root).free < need:
                                raise RuntimeError("Insufficient disk space for the next batch")
                        with tempfile.TemporaryDirectory(prefix="stage_", dir=root) as staging:
                            phase(f"Receiving {len(missing)} files via USB" if missing else "Reusing existing originals")
                            pulled = pull_batch(adb, self.serial, missing, staging)
                            phase("Verifying originals and preparing media")
                            for remote in batch:
                                if self.isInterruptionRequested():
                                    break
                                drain("ready")
                                target = targets[remote]
                                try:
                                    if not stats.get(remote) or not hashes.get(remote):
                                        raise RuntimeError("Unable to read Android size or SHA-256")
                                    size, mtime = stats[remote]
                                    if size == 0:
                                        raise RuntimeError("Source became empty after inventory; no media content")
                                    digest = hashes[remote]
                                    key = os.path.normcase(str(target.resolve()))
                                    if key in claimed and claimed[key] != remote:
                                        raise RuntimeError("Original path collision")
                                    claimed[key] = remote
                                    target.parent.mkdir(parents=True, exist_ok=True)
                                    if target.exists():
                                        local_digest = sha256(target)
                                        if local_digest != digest and self.reuse_hashes:
                                            fresh_digest = remote_hashes(adb, self.serial, [remote]).get(remote)
                                            fresh_stat = remote_stats(adb, self.serial, [remote]).get(remote)
                                            if fresh_stat == stats[remote] and fresh_digest:
                                                digest = fresh_digest
                                                cache.put(self.serial, remote, fresh_stat, digest)
                                        if target.stat().st_size != size or local_digest != digest:
                                            raise RuntimeError("Existing original differs; use another export directory")
                                    else:
                                        temp = pulled.get(remote)
                                        if temp is None or temp.stat().st_size != size:
                                            raise RuntimeError("Pull failed or size mismatch; retry export")
                                        local_digest = sha256(temp)
                                        if local_digest != digest and self.reuse_hashes:
                                            fresh_digest = remote_hashes(adb, self.serial, [remote]).get(remote)
                                            fresh_stat = remote_stats(adb, self.serial, [remote]).get(remote)
                                            if fresh_stat == stats[remote] and fresh_digest:
                                                digest = fresh_digest
                                                cache.put(self.serial, remote, fresh_stat, digest)
                                        if local_digest != digest:
                                            raise RuntimeError("Pull failed or SHA-256 mismatch; retry export")
                                        temp.replace(target)
                                        transferred += size
                                    verified[remote] = digest
                                    if remote in missing:
                                        downloaded_count += 1
                                    else:
                                        existing_count += 1
                                    os.utime(target, (mtime, mtime))
                                    duplicate = seen.setdefault(digest, remote)
                                    output = None
                                    suffix = target.suffix.lower()
                                    if self.repair:
                                        output = safe_path(ready, remote)
                                        suffix = actual_suffix(target)
                                        if suffix != target.suffix.lower():
                                            output = output.with_name(output.name + suffix)
                                            self.log.emit(f"Corrected format: {remote} -> {output.name}")
                                        key = os.path.normcase(str(output.resolve()))
                                        if key in claimed and claimed[key] != remote:
                                            raise RuntimeError("Prepared path collision")
                                        claimed[key] = remote
                                        if shutil.disk_usage(root).free < reserved + size * 2:
                                            drain()
                                            if shutil.disk_usage(root).free < size * 2:
                                                raise RuntimeError("Insufficient space for prepared copy")
                                        saved = cache.prepared(self.serial, remote, digest + ":" + str(mtime))
                                        if saved and saved[0] == str(output) and output.is_file() and sha256(output) == saved[1]:
                                            reused += 1
                                            record([remote, str(target), size, digest, duplicate if duplicate != remote else "",
                                                    saved[2], saved[3], saved[4], str(output)], int("unsupported metadata format" in saved[4]))
                                            continue
                                        reserved += size * 2
                                    future = pool.submit(process, remote, target, size, mtime, digest,
                                                         duplicate, output, suffix)
                                    jobs[future] = (remote, target, size * 2 if self.repair else 0, mtime)
                                    if len(jobs) >= self.workers * 2:
                                        drain("one")
                                except Exception as exc:
                                    failure(remote, target, exc)
                    if self.isInterruptionRequested():
                        break
                phase("Finishing queued metadata work")
                drain()
        finally:
            # The executor has joined every thread before closing its ExifTool session.
            helpers.close()
            cache.close()
        self.log.emit(f"Hash cache hits: {hits:,}; verified prepared copies reused: {reused:,}")
        self.log.emit(f"Existing originals verified: {existing_count:,}; newly downloaded: {downloaded_count:,}; review copies: {review_copies:,}; review archive failures: {review_failures:,}")
        self.metrics.emit(f"{done:,}/{total:,} | {existing_count:,} existing originals | {downloaded_count:,} new downloads | {reused:,} prepared copies reused | {errors} errors | {warnings} warnings")
        self.progress.emit(done, total)
        self.result.emit(f"{'Stopped' if self.isInterruptionRequested() else 'Finished'}: {done:,}/{total:,}; {done-errors:,} without errors; {errors} errors; {warnings} warnings. Existing originals: {existing_count:,}; new downloads: {downloaded_count:,}; review copies: {review_copies:,}; review archive failures: {review_failures:,}. Report: {report}")


class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Android Media Migrator | Migration Wizard 2.4")
        self.resize(1200, 800)
        self.serial = None
        self.groups = {}
        self.stats = {}
        self.leaves = []
        self.folder_totals = {}
        self.worker = None
        self.pending_export = None
        self.selection_timer = QTimer(self)
        self.selection_timer.setSingleShot(True)
        self.selection_timer.setInterval(80)
        self.selection_timer.timeout.connect(self.selection_summary)
        self.setWindowIcon(icon("phone"))
        self.setMinimumSize(900, 680)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)

        self.busy = False
        self.operation_page = 0
        self.last_export = ""
        self.last_report = ""
        self.scan_valid = False
        self.health_probe = None
        self.health_action = None
        self.health = None
        self.device_details = {}
        self.low_alerted = False
        self.health_dialog = None
        self.health_timer = QTimer(self)
        self.health_timer.setInterval(15000)
        self.health_timer.timeout.connect(self.poll_health)

        def label(text, name="muted"):
            widget = QLabel(text)
            widget.setObjectName(name)
            widget.setWordWrap(True)
            return widget

        def button(text, symbol, slot, name=""):
            widget = QPushButton(icon(symbol), text)
            widget.setIconSize(QSize(20, 20))
            if name:
                widget.setObjectName(name)
            widget.clicked.connect(slot)
            return widget

        self.setMinimumSize(820, 620)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(16)
        header = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(icon("migration", "#83afff", 40).pixmap(40, 40))
        header.addWidget(logo)
        heading = QVBoxLayout()
        heading.addWidget(label("Android Media Migrator", "heading"))
        heading.addWidget(label("Guided migration  /  Local and read-only"))
        header.addLayout(heading, 1)
        header.addWidget(label("SHA-256 protected", "device"))
        layout.addLayout(header)

        body = QHBoxLayout()
        body.setSpacing(22)
        rail = QFrame()
        rail.setObjectName("panel")
        rail.setFixedWidth(212)
        rail_layout = QVBoxLayout(rail)
        rail_layout.setContentsMargins(12, 16, 12, 16)
        rail_layout.setSpacing(10)
        rail_layout.addWidget(label("MIGRATION WORKFLOW"))
        self.steps = [
            ("Connect device", "phone"),
            ("Choose media", "gallery"),
            ("Export settings", "settings"),
            ("Transfer", "migration"),
            ("Verify and finish", "report"),
        ]
        self.step_labels = []
        for number, (name, symbol) in enumerate(self.steps, 1):
            step = QPushButton(icon(symbol), f"{number:02d}   {name}")
            step.setIconSize(QSize(21, 21))
            step.setMinimumHeight(48)
            step.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            step.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.step_labels.append(step)
            rail_layout.addWidget(step)
        rail_layout.addStretch(1)
        rail_layout.addWidget(label("Original Android files remain untouched."))
        body.addWidget(rail)
        self.pages = QStackedWidget()
        body.addWidget(self.pages, 1)
        layout.addLayout(body, 1)

        def page(title, subtitle, symbol):
            widget = QWidget()
            content = QVBoxLayout(widget)
            content.setContentsMargins(4, 4, 4, 4)
            content.setSpacing(14)
            top = QHBoxLayout()
            picture = QLabel()
            picture.setPixmap(icon(symbol, "#83afff", 36).pixmap(36, 36))
            top.addWidget(picture)
            titles = QVBoxLayout()
            titles.addWidget(label(title, "pageTitle"))
            titles.addWidget(label(subtitle))
            top.addLayout(titles, 1)
            content.addLayout(top)
            self.pages.addWidget(widget)
            return content

        connect_layout = page("Connect your Android device", "Start by discovering your media library.", "phone")
        self.status = label("Connect your Samsung via USB and authorize debugging.", "device")
        connect_layout.addWidget(self.status)
        readiness = QHBoxLayout()
        self.device_cards = {}
        for key, title, symbol in [
            ("model", "Device model", "phone"),
            ("android", "Android version", "settings"),
            ("storage", "Phone free storage", "disk"),
            ("temperature", "Battery temperature", "thermometer"),
        ]:
            card, value = stat_card(title, symbol)
            value.setText("Unknown")
            value.setStyleSheet("font-size: 19px;")
            self.device_cards[key] = value
            readiness.addWidget(card, 1)
        connect_layout.addLayout(readiness)
        self.health_status = label("Battery: checking device...")
        connect_layout.addWidget(self.health_status)
        self.battery_bar = QProgressBar()
        self.battery_bar.setRange(0, 100)
        self.battery_bar.setFormat("Battery: %p%")
        self.battery_bar.hide()
        connect_layout.addWidget(self.battery_bar)
        connect_layout.addWidget(label("Recommended starting charge: 50%. Starting at 10% or below is blocked. Scanning is still available."))
        self.health_button = button("Check device health", "shield", self.refresh_device_health)
        connect_layout.addWidget(self.health_button)
        self.connection_help = label("1. Connect the phone with a USB data cable.\n2. Enable USB debugging and accept the authorization prompt.\n3. Keep the phone connected during migration.")
        connect_layout.addWidget(self.connection_help)
        self.scan_button = button("Scan Android device", "scan", self.start_scan, "primary")
        connect_layout.addWidget(self.scan_button)
        connect_layout.addStretch(2)

        media_layout = page("Choose your media", "Select entire categories or expand them to choose individual folders.", "gallery")
        cards = QHBoxLayout()
        self.card_values = {}
        for key, title, symbol in [
            ("photos", "Photos", "image"), ("videos", "Videos", "video"),
            ("size", "Media size", "folder"), ("free", "PC free space", "disk"),
        ]:
            card, value = stat_card(title, symbol)
            self.card_values[key] = value
            cards.addWidget(card, 1)
        media_layout.addLayout(cards)
        library_header = QHBoxLayout()
        library_header.addStretch()
        self.selection_buttons = []
        for title, symbol, state in [
            ("Select all", "check", Qt.CheckState.Checked),
            ("Clear selection", "clear", Qt.CheckState.Unchecked),
        ]:
            control = button(title, symbol, lambda checked=False, s=state: self.select(s))
            library_header.addWidget(control)
            self.selection_buttons.append(control)
        library_header.addWidget(button("Expand all", "expand", lambda: self.tree.expandAll()))
        library_header.addWidget(button("Collapse all", "collapse", lambda: self.tree.collapseAll()))
        media_layout.addLayout(library_header)
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("Search albums or apps...")
        self.search.addAction(icon("search"), QLineEdit.ActionPosition.LeadingPosition)
        self.search.textChanged.connect(self.filter_folders)
        media_layout.addWidget(self.search)

        self.tree = QTreeWidget()
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setIconSize(QSize(20, 20))
        self.tree.setIndentation(22)
        self.tree.setHeaderLabels(["Album / Android folder", "Photos", "Videos", "Total files", "Size"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setMinimumSectionSize(45)
        self.tree.header().setStretchLastSection(False)
        for column in range(1, 5):
            self.tree.header().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.itemChanged.connect(self.schedule_summary)
        self.tree.itemChanged.connect(self.invalidate_export)
        self.tree.setMinimumHeight(220)
        media_layout.addWidget(self.tree, 1)

        settings_page = page("Configure your export", "Choose the destination, performance and verification options.", "settings")
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        settings_widget = QFrame()
        settings_widget.setObjectName("panel")
        settings_layout = QVBoxLayout(settings_widget)
        settings_layout.setContentsMargins(18, 18, 18, 18)
        settings_layout.setSpacing(14)
        settings_layout.addWidget(label("Media preparation", "section"))
        self.repair = QCheckBox("Prepare iPhone copies and recover dates")
        self.repair.setToolTip("Create separate iPhone-ready copies, retaining the original backup.")
        self.repair.setChecked(True)
        self.repair.toggled.connect(self.schedule_summary)
        self.repair.toggled.connect(self.invalidate_export)
        settings_layout.addWidget(self.repair)
        settings_layout.addWidget(label("Parallel metadata workers", "muted"))
        self.worker_count = QComboBox()
        for count in (1, 2, 4, 8, 16):
            self.worker_count.addItem(str(count) + (" (recommended)" if count == 8 else " (experimental)" if count == 16 else ""), count)
        self.worker_count.setCurrentIndex(3)
        self.worker_count.currentIndexChanged.connect(self.schedule_summary)
        self.worker_count.setToolTip("All worker counts retain full SHA-256 and metadata verification.")
        settings_layout.addWidget(self.worker_count)
        self.cached_hashes = QCheckBox("Reuse indexed source hashes")
        self.cached_hashes.setChecked(False)
        self.cached_hashes.setToolTip("Optional: reuse hashes matching device, path, size and mtime. Strict mode rehashes the phone every export.")
        settings_layout.addWidget(self.cached_hashes)
        settings_layout.addWidget(label("Destination", "muted"))
        destination_row = QVBoxLayout()
        self.destination = QLineEdit(str(ROOT / "exports"))
        self.destination.textChanged.connect(self.schedule_summary)
        self.destination.textChanged.connect(self.invalidate_export)
        self.destination.textChanged.connect(self.destination.setToolTip)
        self.destination.setToolTip(self.destination.text())
        destination_row.addWidget(self.destination)
        self.browse = button("Browse", "folder", self.browse_destination)
        destination_row.addWidget(self.browse)
        settings_layout.addLayout(destination_row)
        self.summary = label("Scan Android to calculate storage requirements.", "muted")
        self.summary.setWordWrap(True)
        settings_layout.addWidget(self.summary)
        self.hash_button = button("Preload SHA-256 index", "database", self.start_hash)
        settings_layout.addWidget(self.hash_button)
        settings_layout.addStretch(1)
        scroll.setWidget(settings_widget)
        settings_page.addWidget(scroll, 1)

        transfer_layout = page("Transfer your media", "Review the selection and start the verified export.", "migration")
        self.transfer_summary = label("", "section")
        transfer_layout.addWidget(self.transfer_summary)
        monitor = QHBoxLayout()
        self.monitor_cards = {}
        for key, title, symbol in [("progress", "Files processed", "gallery"), ("rate", "Files per second", "activity"), ("eta", "Estimated remaining", "clock"), ("storage", "PC free space", "disk")]:
            card, value = stat_card(title, symbol)
            value.setText("Waiting")
            value.setStyleSheet("font-size: 19px;")
            self.monitor_cards[key] = value
            monitor.addWidget(card, 1)
        transfer_layout.addLayout(monitor)
        self.export_button = button("Check existing files / transfer missing", "download", self.start_export, "primary")
        self.cancel = button("Stop safely", "stop", self.stop, "danger")
        self.cancel.setToolTip("Stops scheduling new work and saves completed results.")
        actions = QHBoxLayout()
        actions.addWidget(self.export_button, 2)
        transfer_layout.addLayout(actions)
        self.transfer_result = label("No export started in this session.")
        transfer_layout.addWidget(self.transfer_result)
        transfer_layout.addStretch(1)

        finish_layout = page("Verify and finish", "Independently audit prepared files before importing them to your iPhone.", "report")
        self.finish_result = label("No export result yet.", "section")
        finish_layout.addWidget(self.finish_result)
        self.report_button = button("Generate full metadata CSV", "report", self.start_report, "primary")
        self.open_button = button("Open export folder", "folder", self.open_exports)
        self.issues_button = button("Open files needing review", "folder", self.open_issues)
        finish_layout.addWidget(self.report_button)
        finish_layout.addWidget(self.open_button)
        finish_layout.addWidget(self.issues_button)
        self.audit_button = button("Audit library and find exact duplicates", "shield", self.start_audit)
        self.history_button = button("Export history", "clock", self.start_history)
        self.review_button = button("Review flagged media", "report", self.review_flagged)
        self.audit_rows = []
        self.failed_paths = []
        self.retry_button = button("Retry failed files", "migration", self.retry_failed)
        finish_layout.addWidget(self.audit_button)
        finish_layout.addWidget(self.history_button)
        finish_layout.addWidget(self.review_button)
        finish_layout.addWidget(self.retry_button)
        self.audit_summary = label("Library audit has not been run.")
        finish_layout.addWidget(self.audit_summary)
        self.report_result = label("The CSV is saved beside originals and iPhone_Ready.")
        finish_layout.addWidget(self.report_result)
        finish_layout.addWidget(label("Test a few prepared photos and videos in Apple Photos before importing the entire library."))
        finish_layout.addStretch(1)

        activity = QFrame()
        activity.setObjectName("panel")
        activity_layout = QVBoxLayout(activity)
        activity_layout.setContentsMargins(12, 10, 12, 10)
        activity_header = QHBoxLayout()
        activity_header.addWidget(label("Activity", "section"))
        activity_header.addStretch()
        self.log_toggle = button("Show log", "terminal", self.toggle_log)
        activity_header.addWidget(self.cancel)
        activity_header.addWidget(self.log_toggle)
        activity_header.addWidget(button("Copy log", "copy", lambda: QApplication.clipboard().setText(self.logs.toPlainText())))
        activity_layout.addLayout(activity_header)
        self.live = label("Idle")
        activity_layout.addWidget(self.live)
        self.live_health = label("Device battery: not checked")
        activity_layout.addWidget(self.live_health)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        activity_layout.addWidget(self.bar)
        self.logs = QPlainTextEdit()
        self.logs.setReadOnly(True)
        self.logs.setMaximumBlockCount(3000)
        self.logs.setFixedHeight(110)
        self.logs.hide()
        activity_layout.addWidget(self.logs)
        layout.addWidget(activity)
        footer = QHBoxLayout()
        self.back_button = button("Back", "back", self.go_back)
        self.next_button = button("Next", "next", self.go_next, "primary")
        footer.addWidget(self.back_button)
        footer.addStretch()
        self.step_count = label("")
        footer.addWidget(self.step_count)
        footer.addWidget(self.next_button)
        layout.addLayout(footer)
        self.cancel.setEnabled(False)
        self.selection_summary()
        self.show_page(0)
        self.health_timer.start()
        QTimer.singleShot(0, self.poll_health)

    def refresh_device_health(self):
        if self.health_probe is not None:
            return
        self.device_details = {}
        self.poll_health()

    def poll_health(self):
        if self.health_probe is not None:
            return
        if self.busy and self.worker and self.worker.job in {"report", "audit", "history"}:
            return
        self.health_probe = HealthProbe(self.serial if self.scan_valid else None, (not self.device_details.get("model") or not self.device_details.get("android") or not self.device_details.get("storage_total")) and not self.busy and self.health_action is None)
        self.health_probe.result.connect(self.health_received)
        self.health_probe.failed.connect(self.health_failed)
        self.health_probe.finished.connect(self.health_probe_finished)
        self.health_probe.start()

    def health_probe_finished(self):
        probe = self.health_probe
        self.health_probe = None
        if probe:
            probe.deleteLater()
        if self.health_action is not None:
            QTimer.singleShot(0, self.poll_health)

    def health_failed(self, message):
        self.health = None
        self.device_details = {}
        for value in self.device_cards.values():
            value.setText("Unknown")
        self.status.setText("Device connection unavailable")
        self.connection_help.show()
        self.battery_bar.hide()
        self.health_status.setText("Battery unavailable. Connect and authorize your phone.")
        self.live_health.setText("Device battery unavailable")
        if self.health_action is not None:
            self.health_action = None
            self.refresh_navigation()
            QMessageBox.warning(self, "Device check failed", "Cannot verify the battery. Reconnect your phone and retry.\n" + message)

    def health_received(self, health):
        self.health = health
        if self.device_details.get("serial") != health["serial"]:
            self.device_details = {}
        self.device_details.update({k: v for k, v in health.items() if k not in {"level", "power", "temperature", "property_errors"}})
        for error in health.get("property_errors", []):
            self.logs.appendPlainText("Device information: " + error)
        details = self.device_details
        model = details.get("model", "Android device")
        maker = details.get("manufacturer", "")
        self.status.setText(f"{maker.title()} {model} | USB debugging authorized" if maker else f"{model} | USB debugging authorized")
        self.connection_help.hide()
        self.device_cards["model"].setText(model)
        self.device_cards["model"].setToolTip("Manufacturer: " + (maker or "Unknown") + "\nModel: " + model + "\nDevice: " + details.get("device", "Unknown"))
        self.device_cards["android"].setText(details.get("android", "Unknown"))
        self.device_cards["android"].setToolTip("SDK: " + details.get("sdk", "Unknown") + "\nSecurity patch: " + details.get("patch", "Unknown"))
        self.device_cards["storage"].setText(gib(details["storage_free"]) if "storage_free" in details else "Unknown")
        if "storage_total" in details:
            self.device_cards["storage"].setToolTip("Total: " + gib(details["storage_total"]))
        level = health["level"]
        state = health["power"]
        temp = health["temperature"]
        temperature = f" | Battery temperature: {temp:.1f} °C" if temp is not None else ""
        temperature_color = "#9aaac1" if temp is None else "#ff9292" if temp >= 45 else "#e5b967" if temp >= 40 else "#8eddb7"
        self.device_cards["temperature"].setText(f"{temp:.1f} °C" if temp is not None else "Unknown")
        self.device_cards["temperature"].setStyleSheet("font-size: 19px; color: " + temperature_color)
        self.device_cards["temperature"].setToolTip("Informational thresholds: warm at 40°C, high at 45°C. No automatic stop.")
        self.update_storage_monitor()
        message = f"Battery: {level}% | {state}{temperature}"
        from battery_policy import start_policy
        policy = start_policy(level)
        color = "#ff9292" if policy == "block" else "#e5b967" if policy == "warn" else "#8eddb7"
        self.battery_bar.show()
        self.battery_bar.setValue(level)
        self.battery_bar.setStyleSheet("QProgressBar::chunk { background: " + color + "; }")
        self.health_status.setText(message + (" | Charge before starting" if policy == "block" else " | Recommended: at least 50%" if policy == "warn" else " | Ready"))
        self.live_health.setText(message)
        self.health_status.setStyleSheet("color: " + color)
        self.live_health.setStyleSheet("color: " + color)
        action = self.health_action
        if action is not None:
            self.health_action = None
            self.refresh_navigation()
            if policy == "block":
                QMessageBox.warning(self, "Battery too low", f"Battery is {level}%. Charge above 10% before starting. At least 50% is recommended.")
                return
            if policy == "warn":
                answer = QMessageBox.question(self, "Low battery", f"Battery is {level}%. At least 50% is recommended. A power loss can interrupt migration. Continue at your own risk?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                if answer != QMessageBox.StandardButton.Yes:
                    return
            action()
            return
        if level > 10:
            self.low_alerted = False
        if self.busy and self.worker and self.worker.job in {"export", "hash"} and level <= 10 and not self.low_alerted and self.health_dialog is None and not self.worker.isInterruptionRequested():
            self.low_alerted = True
            active = self.worker
            self.logs.appendPlainText(f"Critical battery: {level}%. User decision requested.")
            dialog = QMessageBox(QMessageBox.Icon.Warning, "Critical phone battery", f"Battery has reached {level}%. Stop safely and charge, or continue at your own risk?", parent=self)
            stop_button = dialog.addButton("Stop safely", QMessageBox.ButtonRole.AcceptRole)
            dialog.addButton("Continue", QMessageBox.ButtonRole.RejectRole)
            dialog.setDefaultButton(stop_button)
            self.health_dialog = dialog
            def decided(_):
                if dialog.clickedButton() == stop_button and self.worker is active and self.busy:
                    self.stop()
                self.health_dialog = None
                dialog.deleteLater()
            dialog.finished.connect(decided)
            dialog.open()

    def require_battery(self, action):
        if self.health_action is not None:
            return
        self.health_action = action
        self.refresh_navigation()
        # If a periodic probe is already in flight, its fresh result is used.
        self.poll_health()

    def toggle_log(self):
        visible = self.logs.isHidden()
        self.logs.setVisible(visible)
        self.log_toggle.setText("Hide log" if visible else "Show log")

    def show_page(self, index):
        self.pages.setCurrentIndex(index)
        self.refresh_navigation()

    def refresh_navigation(self):
        index = self.pages.currentIndex()
        for i, (name, symbol) in enumerate(self.steps):
            step = self.step_labels[i]
            step.setText(f"{i+1:02d}   {name}")
            step.setIcon(icon("complete" if i < index else symbol, "#8eddb7" if i < index else "#93b9ff"))
            step.setStyleSheet(
                "text-align: left; padding: 10px; border: 0; border-radius: 8px; font-weight: 600; "
                + ("background: #29466b; color: #ffffff;" if i == index else
                   "background: transparent; color: #8eddb7;" if i < index else "background: transparent; color: #9aaac1;"))
        self.step_count.setText(f"Step {index+1} of {len(self.steps)}")
        selected = any(item.checkState(0) == Qt.CheckState.Checked for item in self.leaves)
        self.back_button.setEnabled(not self.busy and self.health_action is None and index > 0)
        allowed = [self.scan_valid, selected, selected and bool(self.destination.text().strip()), bool(self.last_export), True][index]
        self.next_button.setEnabled(not self.busy and self.health_action is None and allowed)
        self.next_button.setText("Close" if index == 4 else "Next: " + self.steps[index+1][0])
        self.export_button.setEnabled(not self.busy and self.health_action is None and self.scan_valid and selected)
        self.hash_button.setEnabled(not self.busy and self.health_action is None and self.scan_valid and selected)
        self.report_button.setEnabled(not self.busy)
        self.audit_button.setEnabled(not self.busy)
        self.history_button.setEnabled(not self.busy)
        self.review_button.setEnabled(not self.busy and bool(self.audit_rows))
        self.retry_button.setEnabled(not self.busy and bool(self.failed_paths) and self.scan_valid)

    def go_back(self):
        if not self.busy:
            self.show_page(max(0, self.pages.currentIndex()-1))

    def go_next(self):
        if self.busy or not self.next_button.isEnabled():
            return
        index = self.pages.currentIndex()
        if index == 4:
            self.close()
        else:
            self.selection_summary()
            self.show_page(index+1)

    def start_hash(self):
        self.require_battery(self.start_hash_checked)

    def start_hash_checked(self):
        selected = self.selected_paths()
        if not selected:
            QMessageBox.warning(self, "Hash index", "Scan and select folders first.")
            return
        root = Path(self.destination.text()).expanduser().resolve() / "Samsung_Media"
        if root.is_relative_to(ROOT) and not root.is_relative_to(ROOT / "exports"):
            QMessageBox.warning(self, "Privacy", "Choose a directory outside the repository or inside exports.")
            return
        self.bar.setRange(0, len(selected))
        self.launch(Worker("hash", self.serial, selected, str(root)), self.hash_finished)

    def hash_finished(self, message):
        self.logs.appendPlainText(str(message))
        QMessageBox.information(self, "Hash index", str(message))

    def start_audit(self):
        root = Path(self.destination.text()).expanduser().resolve() / "Samsung_Media"
        if not (root / "originals").is_dir():
            QMessageBox.warning(self, "Library audit", "Export originals first.")
            return
        self.bar.setRange(0, 0)
        self.launch(Worker("audit", destination=str(root)), self.audit_finished)

    def start_history(self):
        root = Path(self.destination.text()).expanduser().resolve() / "Samsung_Media"
        self.launch(Worker("history", destination=str(root)), self.history_finished)

    def show_review(self, title, headers, rows):
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(1000, 600)
        layout = QVBoxLayout(dialog)
        note = QLabel(f"{len(rows):,} records. Showing up to 2,000 rows. Full results are available in CSV files.")
        note.setWordWrap(True)
        layout.addWidget(note)
        tree = QTreeWidget()
        tree.setHeaderLabels(headers)
        tree.setAlternatingRowColors(True)
        tree.setUniformRowHeights(True)
        tree.setSortingEnabled(False)
        for row in rows[:2000]:
            tree.addTopLevelItem(QTreeWidgetItem([str(value) for value in row]))
        tree.header().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        tree.header().setStretchLastSection(True)
        for index in range(len(headers)-1):
            tree.setColumnWidth(index, 140)
        layout.addWidget(tree, 1)
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.exec()

    def audit_finished(self, result):
        summary = (f"{result['files']:,} originals audited | {result['groups']:,} exact duplicate groups | "
                   f"{result['duplicates']:,} additional identical copies | {result['review']:,} records flagged for review")
        self.audit_rows = result["audit_rows"]
        self.audit_summary.setText(summary)
        self.logs.appendPlainText(summary)
        self.live.setText("Library audit completed. No files deleted.")
        self.show_review("Exact duplicates (read-only)", ["SHA-256", "Bytes", "Group size", "Role", "Original"], result["duplicate_rows"])

    def review_flagged(self):
        rows = [r for r in self.audit_rows if not r[4].startswith("Common format") or r[6] != "Embedded"]
        self.show_review("Media requiring review", ["Original", "Classification", "Date", "Confidence"], [[r[0], r[4], r[5], r[6]] for r in rows])

    def retry_failed(self):
        paths = set(self.selected_paths())
        failed = [p for p in self.failed_paths if p in paths]
        if not failed:
            QMessageBox.information(self, "Retry", "No failed files in the current selection.")
            return
        self.show_page(3)
        self.start_export(failed)

    def history_finished(self, rows):
        self.show_review("Export history", ["Report", "Rows", "Errors", "Metadata warnings"], rows)

    def start_report(self):
        root = Path(self.destination.text()).expanduser().resolve() / "Samsung_Media"
        if not (root / "iPhone_Ready").is_dir():
            QMessageBox.warning(self, "Metadata report", "Export prepared media first.")
            return
        self.bar.setRange(0, 0)
        self.launch(Worker("report", destination=str(root)), self.report_finished)

    def report_finished(self, message):
        self.last_report = str(message)
        self.report_result.setText(self.last_report)
        self.logs.appendPlainText(str(message))
        self.live.setText("Metadata report completed")
        self.bar.setRange(0, 100)
        self.bar.setValue(100)
        QMessageBox.information(self, "Metadata report", str(message))

    def open_issues(self):
        path = Path(self.destination.text()).expanduser() / "Samsung_Media" / "Needs_Review"
        if path.is_dir():
            os.startfile(str(path.resolve()))
        else:
            QMessageBox.information(self, "Files needing review", "No issue archive exists yet.")

    def open_exports(self):
        path = Path(self.destination.text()).expanduser() / "Samsung_Media"
        if path.is_dir():
            os.startfile(str(path.resolve()))
        else:
            QMessageBox.information(self, "Exports", "No export folder exists at this destination yet.")

    def invalidate_export(self, *args):
        self.audit_rows = []
        self.failed_paths = []
        self.last_export = ""
        self.last_report = ""
        self.transfer_result.setText("Selection or settings changed. Start or resume export.")
        self.finish_result.setText("No export result for current selection.")
        self.report_result.setText("The CSV is saved beside originals and iPhone_Ready.")

    def select(self, state):
        self.invalidate_export()
        self.tree.blockSignals(True)
        try:
            for i in range(self.tree.topLevelItemCount()):
                self.tree.topLevelItem(i).setCheckState(0, state)
        finally:
            self.tree.blockSignals(False)
        self.schedule_summary()

    def schedule_summary(self, *args):
        self.selection_timer.start()

    def launch(self, worker, callback):
        self.worker = worker
        self.busy = True
        self.refresh_navigation()
        self.preflight_data = None
        self.scan_button.setEnabled(False)
        self.export_button.setEnabled(False)
        self.cancel.setEnabled(worker.job not in {"report", "history"})
        self.report_button.setEnabled(False)
        self.hash_button.setEnabled(False)
        self.cached_hashes.setEnabled(False)
        self.repair.setEnabled(False)
        self.worker_count.setEnabled(False)
        self.destination.setEnabled(False)
        self.tree.setEnabled(False)
        self.browse.setEnabled(False)
        for control in self.selection_buttons:
            control.setEnabled(False)
        worker.log.connect(self.logs.appendPlainText)
        worker.progress.connect(self.update_progress)
        worker.metrics.connect(self.update_metrics)
        worker.result.connect(callback)
        worker.failed.connect(self.error)
        worker.finished.connect(self.idle)
        worker.start()

    def idle(self):
        self.busy = False
        if self.health_dialog is not None:
            self.health_dialog.reject()
        self.scan_button.setEnabled(True)
        self.export_button.setEnabled(bool(self.groups))
        self.cancel.setEnabled(False)
        self.report_button.setEnabled(True)
        self.hash_button.setEnabled(True)
        self.cached_hashes.setEnabled(True)
        self.tree.setEnabled(True)
        self.repair.setEnabled(True)
        self.worker_count.setEnabled(True)
        self.destination.setEnabled(True)
        self.browse.setEnabled(True)
        for control in self.selection_buttons:
            control.setEnabled(True)
        if self.bar.maximum() == 0:
            self.bar.setRange(0, 100)
            self.bar.setValue(0)
        self.selection_summary()
        self.refresh_navigation()
        if self.worker.job == "preflight":
            if self.preflight_data is not None and not self.worker.isInterruptionRequested():
                QTimer.singleShot(0, self.confirm_preflight)
            else:
                self.pending_export = None
                self.live.setText("Preflight stopped")

    def error(self, message):
        self.logs.appendPlainText(message)
        QMessageBox.warning(self, "Error", message)

    def update_storage_monitor(self):
        try:
            base = Path(self.destination.text()).expanduser().resolve()
            while not base.exists() and base != base.parent:
                base = base.parent
            self.monitor_cards["storage"].setText(gib(shutil.disk_usage(base).free))
        except OSError:
            self.monitor_cards["storage"].setText("Unknown")

    def update_metrics(self, message):
        self.live.setText(message)
        if self.worker and self.worker.job == "export":
            rate = re.search(r"([0-9.]+) files/s", message)
            eta = re.search(r"ETA ([^|]+)", message)
            if rate:
                self.monitor_cards["rate"].setText(rate.group(1))
            if eta:
                self.monitor_cards["eta"].setText(eta.group(1).strip())

    def update_progress(self, current, total):
        self.bar.setRange(0, total)
        self.bar.setValue(current)
        if self.worker and self.worker.job == "export":
            self.monitor_cards["progress"].setText(f"{current:,}/{total:,}")

    def start_scan(self):
        self.audit_rows = []
        self.failed_paths = []
        self.scan_valid = False
        self.last_export = ""
        self.last_report = ""
        self.transfer_result.setText("No export started in this session.")
        self.finish_result.setText("No export result yet.")
        self.report_result.setText("The CSV is saved beside originals and iPhone_Ready.")
        self.bar.setRange(0, 0)
        self.launch(Worker("scan"), self.scanned)

    def selected_paths(self):
        return [p for item in self.leaves if item.checkState(0) == Qt.CheckState.Checked
                for p in self.groups[item.data(0, Qt.ItemDataRole.UserRole)]]

    def selection_summary(self, *args):
        if not hasattr(self, "summary"):
            return
        count = videos = size = unknown = 0
        for item in self.leaves:
            if item.checkState(0) == Qt.CheckState.Checked:
                n, v, s, u = self.folder_totals[item.data(0, Qt.ItemDataRole.UserRole)]
                count += n
                videos += v
                size += s
                unknown += u
        required = size * (2 if self.repair.isChecked() else 1)
        try:
            base = Path(self.destination.text()).expanduser().resolve()
            while not base.exists() and base != base.parent:
                base = base.parent
            free = shutil.disk_usage(base).free
            available = gib(free)
        except OSError:
            available = "unknown"
        self.card_values["photos"].setText(f"{count-videos:,}")
        self.card_values["videos"].setText(f"{videos:,}")
        self.card_values["size"].setText(gib(size))
        self.card_values["free"].setText(available)
        self.summary.setText(f"Selected: {count:,} files\nFresh export: {gib(required)} + working space\nUnknown sizes: {unknown:,}\nOriginal files are never modified.")
        self.transfer_summary.setText(f"{count:,} files | {gib(size)} media | {self.worker_count.currentData()} workers\nDestination: {self.destination.text()}\nOriginals are verified and preserved.")
        self.refresh_navigation()

    def filter_folders(self, text):
        query = text.casefold().strip()
        for i in range(self.tree.topLevelItemCount()):
            parent = self.tree.topLevelItem(i)
            any_visible = False
            for j in range(parent.childCount()):
                child = parent.child(j)
                visible = not query or query in child.text(0).casefold() or query in parent.text(0).casefold()
                child.setHidden(not visible)
                any_visible |= visible
            parent.setHidden(not any_visible)
            if query and any_visible:
                parent.setExpanded(True)

    def scanned(self, result):
        self.serial, model, self.groups, self.stats = result
        self.scan_valid = bool(self.groups)
        self.tree.blockSignals(True)
        self.leaves = []
        self.folder_totals = {}
        self.tree.clear()
        categories = defaultdict(list)
        for folder, files in self.groups.items():
            categories[category(folder)].append((folder, files))
        def labels(name, files):
            videos = sum(PurePosixPath(p).suffix.lower() in VIDEO for p in files)
            size = sum(self.stats[p][0] for p in files if self.stats.get(p))
            unknown = sum(not self.stats.get(p) for p in files)
            return [name, f"{len(files)-videos:,}", f"{videos:,}", f"{len(files):,}", gib(size) + (" + unknown" if unknown else "")]
        for name, entries in sorted(categories.items()):
            parent = QTreeWidgetItem(labels(name, [p for _, files in entries for p in files]))
            symbol, color = CATEGORY_ICONS.get(name, ("folder", "#9aaac1"))
            parent.setIcon(0, icon(symbol, color))
            font = parent.font(0)
            font.setBold(True)
            parent.setFont(0, font)
            parent.setFlags(parent.flags() | Qt.ItemFlag.ItemIsAutoTristate | Qt.ItemFlag.ItemIsUserCheckable)
            self.tree.addTopLevelItem(parent)
            for folder, files in entries:
                self.folder_totals[folder] = (len(files),
                    sum(PurePosixPath(p).suffix.lower() in VIDEO for p in files),
                    sum(self.stats[p][0] for p in files if self.stats.get(p)),
                    sum(not self.stats.get(p) for p in files))
                child = QTreeWidgetItem(labels(folder, files))
                child.setIcon(0, icon("folder", "#8e9eb6"))
                child.setData(0, Qt.ItemDataRole.UserRole, folder)
                parent.addChild(child)
                child.setCheckState(0, Qt.CheckState.Checked)
                self.leaves.append(child)
            parent.setCheckState(0, Qt.CheckState.Checked)
        self.tree.blockSignals(False)
        self.device_details["model"] = model
        self.device_cards["model"].setText(model)
        self.status.setText(f"{model} | {sum(map(len, self.groups.values())):,} media files | {len(self.groups)} folders")
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.live.setText("Inventory ready")
        self.filter_folders(self.search.text())
        self.selection_summary()

    def browse_destination(self):
        dest = QFileDialog.getExistingDirectory(self, "Choose export directory", self.destination.text())
        if dest:
            self.destination.setText(dest)

    def start_export(self, retry_paths=None):
        selected = retry_paths if isinstance(retry_paths, list) else self.selected_paths()
        if not selected:
            QMessageBox.warning(self, "Selection", "Select at least one folder.")
            return
        base = self.destination.text().strip()
        if not base:
            QMessageBox.warning(self, "Destination", "Choose an export directory.")
            return
        dest = str(Path(base).expanduser().resolve() / "Samsung_Media")
        if Path(dest).resolve().is_relative_to(ROOT) and not Path(dest).resolve().is_relative_to(ROOT / "exports"):
            QMessageBox.warning(self, "Privacy", "Choose a directory outside the repository or inside exports.")
            return
        self.pending_export = (self.serial, selected, dest, self.repair.isChecked())
        self.bar.setRange(0, 0)
        self.live.setText("Checking existing files and available storage...")
        self.launch(Worker("preflight", *self.pending_export), self.preflight_result)

    def preflight_result(self, result):
        # The worker may still be finishing when its result signal arrives.
        self.preflight_data = result

    def confirm_preflight(self):
        required, free, unknown = self.preflight_data
        serial, selected, dest, repair = self.pending_export
        self.pending_export = None
        if required > free:
            QMessageBox.warning(self, "Insufficient space", f"Estimated additional space: {gib(required)}; available: {gib(free)}.")
            return
        if QMessageBox.question(self, "Confirm export", f"Export {len(selected):,} files to:\n{dest}\n\nEstimated additional space: {gib(required)}. Unknown sizes: {unknown}. Existing originals will be verified, not overwritten. Only missing originals are downloaded. Verified prepared copies are reused; problems are archived in Needs_Review. Continue?") != QMessageBox.StandardButton.Yes:
            self.live.setText("Export cancelled")
            return
        self.logs.appendPlainText(f"Starting export of {len(selected)} files to {dest}")
        self.bar.setRange(0, len(selected))
        self.bar.setValue(0)
        self.monitor_cards["progress"].setText(f"0/{len(selected):,}")
        self.monitor_cards["rate"].setText("Waiting")
        self.monitor_cards["eta"].setText("Calculating")
        self.require_battery(lambda: self.launch(Worker("export", serial, selected, dest, repair, self.worker_count.currentData(), self.cached_hashes.isChecked()), self.export_finished))

    def export_finished(self, message):
        self.last_export = str(message)
        self.failed_paths = []
        try:
            report = Path(self.last_export.split("Report: ", 1)[1])
            with report.open(encoding="utf-8-sig", newline="") as stream:
                self.failed_paths = [row["android_path"] for row in csv.DictReader(stream) if row.get("status", "").startswith("ERROR:")]
        except (IndexError, OSError, KeyError, csv.Error):
            pass
        self.monitor_cards["eta"].setText("Finished" if self.last_export.startswith("Finished") else "Stopped")
        self.monitor_cards["rate"].setText("Idle")
        self.update_storage_monitor()
        self.transfer_result.setText(self.last_export)
        self.finish_result.setText(self.last_export)
        self.logs.appendPlainText(str(message))
        QMessageBox.information(self, "Export result", str(message))

    def stop(self):
        if self.worker:
            self.worker.requestInterruption()
            self.live.setText("Stopping safely; finishing active work...")
            self.cancel.setEnabled(False)

    def closeEvent(self, event):
        if self.health_probe is not None or self.health_action is not None:
            event.ignore()
            return
        if self.worker and self.worker.isRunning():
            if self.worker.job != "report":
                self.stop()
            event.ignore()
        else:
            self.health_timer.stop()
            event.accept()

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    palette = app.palette()
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#376fd4"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    app.setPalette(palette)
    if not ADB.is_file() or not EXIF.is_file():
        QMessageBox.critical(None, "Missing tools", "Install ADB and ExifTool under tools/ as documented.")
        sys.exit(1)
    print("Launching Migration Wizard 2.4 from:", Path(__file__).resolve(), flush=True)
    window = Window()
    window.show()
    sys.exit(app.exec())
