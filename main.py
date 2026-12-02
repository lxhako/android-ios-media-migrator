import csv
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path, PurePosixPath

from PySide6.QtCore import QThread, Signal, Qt
from PySide6.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QTreeWidget, QTreeWidgetItem, QFileDialog,
    QProgressBar, QPlainTextEdit, QCheckBox, QMessageBox, QLineEdit)

ROOT = Path(__file__).resolve().parent
ADB = ROOT / "tools/platform-tools/adb.exe"
EXIF = ROOT / "tools/exiftool/exiftool.exe"
EXT = set(".jpg .jpeg .png .heic .heif .webp .gif .bmp .tiff .tif .dng .avif .mp4 .mov .m4v .3gp .avi .mkv .webm .mts .mpg .mpeg".split())
VIDEO = set(".mp4 .mov .m4v .3gp .avi .mkv .webm .mts .mpg .mpeg".split())
WRITABLE_VIDEO = {".mp4", ".mov", ".m4v", ".3gp"}

def run(args, timeout=180):
    p = subprocess.run([str(x) for x in args], capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(p.stderr.decode("utf-8", "replace") or p.stdout.decode("utf-8", "replace"))
    return p.stdout

def adb(serial, *args, timeout=180):
    return run([ADB, "-s", serial, *args], timeout)

def device():
    lines = run([ADB, "devices", "-l"]).decode().splitlines()
    ready = [line.split()[0] for line in lines[1:] if len(line.split()) >= 2 and line.split()[1] == "device"]
    if len(ready) != 1:
        raise RuntimeError("Connect exactly one authorized Android device.")
    return ready[0]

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
        if any(x.casefold() in {"whatsapp stickers", "whatsapp sticker packs", "whatsapp backup excluded stickers", "whatsapp profile photos", "whatsapp bug report attachments", "cache", "thumbnails"} for x in rel.parts):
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

def metadata(path, mtime):
    data = json.loads(run([EXIF, "-j", "-G1", "-api", "QuickTimeUTC=1", "-DateTimeOriginal", "-CreateDate",
                          "-CreationDate", "-DateCreated", path]).decode("utf-8"))[0]
    for key in ("ExifIFD:DateTimeOriginal", "XMP-exif:DateTimeOriginal", "Keys:CreationDate",
                "QuickTime:CreateDate", "ExifIFD:CreateDate", "XMP-xmp:CreateDate",
                "XMP-photoshop:DateCreated"):
        value = str(data.get(key, ""))
        try:
            d = datetime.strptime(value[:19], "%Y:%m:%d %H:%M:%S")
            if 1900 <= d.year <= datetime.now().year:
                return value, key, True
        except ValueError:
            pass
    d, source = filename_date(path.name)
    if d and source == "filename (day only)":
        original = datetime.fromtimestamp(mtime)
        if original.date() == d.date():
            d = original
            source = "filename day + Android modification time"
    if not d:
        d = datetime.fromtimestamp(mtime)
        source = "Android modification time (estimated)"
    return d.strftime("%Y:%m:%d %H:%M:%S"), source, False

def set_prepared_times(path, value):
    # Use the historical capture/estimated date for the prepared copy only.
    # Preserve an explicit offset when provided; otherwise use Windows local time.
    text = value[:10].replace(":", "-") + value[10:]
    try:
        stamp = datetime.fromisoformat(text).timestamp()
    except ValueError:
        stamp = datetime.strptime(value[:19], "%Y:%m:%d %H:%M:%S").timestamp()
    os.utime(path, (stamp, stamp))
    if os.name == "nt":
        run([EXIF, "-FileCreateDate=" + value, path])

def prepare(path, value):
    ext = path.suffix.lower()
    if ext in WRITABLE_VIDEO:
        args = ["-api", "QuickTimeUTC=1", "-QuickTime:CreateDate=" + value, "-Keys:CreationDate=" + value]
    elif ext in {".jpg", ".jpeg", ".heic", ".heif", ".png", ".webp", ".tif", ".tiff"}:
        args = ["-EXIF:DateTimeOriginal=" + value, "-EXIF:CreateDate=" + value]
    else:
        return "unsupported metadata format"
    run([EXIF, "-overwrite_original", "-P", *args, path])
    actual, source, embedded = metadata(path, path.stat().st_mtime)
    if not embedded or actual[:19] != value[:19]:
        raise RuntimeError("Recovered capture date could not be verified: " + actual)
    return "metadata written and verified (estimated)"

class Worker(QThread):
    result = Signal(object)
    log = Signal(str)
    progress = Signal(int, int)
    failed = Signal(str)

    def __init__(self, job, serial=None, files=None, destination=None, repair=False):
        super().__init__()
        self.job, self.serial, self.files, self.destination, self.repair = job, serial, files, destination, repair

    def run(self):
        try:
            if self.job == "scan":
                serial = device()
                model = adb(serial, "shell", "getprop ro.product.model").decode().strip()
                self.result.emit((serial, model, scan(serial)))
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
        report = root / "media_report.csv"
        seen = {}
        errors = 0
        index = 0
        total = len(self.files)
        with report.open("a", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            if stream.tell() == 0:
                writer.writerow(["android_path","local_path","bytes","sha256","duplicate_of","date","date_source","status"])
            for index, remote in enumerate(self.files, 1):
                if self.isInterruptionRequested():
                    break
                self.log.emit(f"Exporting {index}/{total}: {remote}")
                target = None
                temp = None
                try:
                    stat = adb(self.serial, "shell", "stat -c '%s %Y' " + shlex.quote(remote)).decode().strip().split()
                    size, mtime = map(int, stat)
                    target = safe_path(originals, remote)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    # Never overwrite existing backup files. Verify existing bytes against phone hash.
                    if target.exists():
                        remote_hash = adb(self.serial, "shell", "sha256sum " + shlex.quote(remote), timeout=600).decode().split()[0]
                        if target.stat().st_size != size or sha256(target) != remote_hash:
                            raise RuntimeError("Existing backup differs; use a new export directory")
                    else:
                        temp = target.with_name(target.name + ".partial")
                        if shutil.disk_usage(target.parent).free < size:
                            raise RuntimeError("Insufficient disk space")
                        adb(self.serial, "pull", "-a", remote, str(temp), timeout=3600)
                        if temp.stat().st_size != size:
                            raise RuntimeError("Size mismatch")
                        remote_hash = adb(self.serial, "shell", "sha256sum " + shlex.quote(remote), timeout=600).decode().split()[0]
                        if sha256(temp) != remote_hash:
                            raise RuntimeError("SHA-256 mismatch")
                        temp.replace(target)
                    os.utime(target, (mtime, mtime))
                    digest = sha256(target)
                    duplicate = seen.setdefault(digest, remote)
                    value, source, embedded = metadata(target, mtime)
                    status = "verified original"
                    if self.repair:
                        output = safe_path(ready, remote)
                        output.parent.mkdir(parents=True, exist_ok=True)
                        if shutil.disk_usage(output.parent).free < size:
                            raise RuntimeError("Insufficient disk space for prepared copy")
                        shutil.copy2(target, output)
                        if not embedded:
                            status += "; " + prepare(output, value)
                        set_prepared_times(output, value)
                    writer.writerow([remote, str(target), size, digest, duplicate if duplicate != remote else "", value, source, status])
                except Exception as exc:
                    errors += 1
                    if temp and temp.exists():
                        temp.unlink()
                    writer.writerow([remote, str(target or ""), "", "", "", "", "", "ERROR: " + str(exc)])
                    self.log.emit(f"Error: {remote}: {exc}")
                stream.flush()
                self.progress.emit(index, total)
                if index % 20 == 0 or index == total:
                    self.log.emit(f"Processed {index}/{total}; errors: {errors}")
        self.result.emit(f"{'Stopped' if self.isInterruptionRequested() else 'Finished'}: {index if total else 0}/{total} files; {errors} errors. Report: {report}")

class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Android Media Migrator")
        self.resize(960, 680)
        self.serial = None
        self.groups = {}
        self.worker = None
        layout = QVBoxLayout(self)
        self.status = QLabel("Connect your Samsung via USB and authorize debugging.")
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        self.scan_button = QPushButton("Scan Android")
        self.scan_button.clicked.connect(self.start_scan)
        buttons.addWidget(self.scan_button)
        for label, state in [("Select all", Qt.CheckState.Checked), ("Clear selection", Qt.CheckState.Unchecked)]:
            button = QPushButton(label)
            button.clicked.connect(lambda checked=False, s=state: self.select(s))
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Android folder", "Media files"])
        self.tree.setColumnWidth(0, 700)
        layout.addWidget(self.tree, 1)
        self.repair = QCheckBox("Create separate iPhone-ready copies and recover missing metadata")
        self.repair.setChecked(False)
        layout.addWidget(self.repair)
        destination_row = QHBoxLayout()
        self.destination = QLineEdit(str(ROOT / "exports"))
        destination_row.addWidget(self.destination)
        browse = QPushButton("Browse destination")
        browse.clicked.connect(self.browse_destination)
        destination_row.addWidget(browse)
        layout.addLayout(destination_row)
        self.export_button = QPushButton("Export selected folders")
        self.export_button.clicked.connect(self.start_export)
        self.export_button.setEnabled(False)
        layout.addWidget(self.export_button)
        self.cancel = QPushButton("Stop after current file")
        self.cancel.setEnabled(False)
        self.cancel.clicked.connect(self.stop)
        layout.addWidget(self.cancel)
        self.bar = QProgressBar()
        layout.addWidget(self.bar)
        self.logs = QPlainTextEdit()
        self.logs.setReadOnly(True)
        self.logs.setMaximumHeight(140)
        layout.addWidget(self.logs)

    def select(self, state):
        for i in range(self.tree.topLevelItemCount()):
            self.tree.topLevelItem(i).setCheckState(0, state)

    def launch(self, worker, callback):
        self.worker = worker
        self.scan_button.setEnabled(False)
        self.export_button.setEnabled(False)
        self.cancel.setEnabled(worker.job == "export")
        self.tree.setEnabled(False)
        worker.log.connect(self.logs.appendPlainText)
        worker.progress.connect(self.update_progress)
        worker.result.connect(callback)
        worker.failed.connect(self.error)
        worker.finished.connect(self.idle)
        worker.start()

    def idle(self):
        self.scan_button.setEnabled(True)
        self.export_button.setEnabled(bool(self.groups))
        self.cancel.setEnabled(False)
        self.tree.setEnabled(True)

    def error(self, message):
        self.logs.appendPlainText(message)
        QMessageBox.warning(self, "Error", message)

    def update_progress(self, current, total):
        self.bar.setRange(0, total)
        self.bar.setValue(current)

    def start_scan(self):
        self.bar.setRange(0, 0)
        self.launch(Worker("scan"), self.scanned)

    def scanned(self, result):
        self.serial, model, self.groups = result
        self.tree.clear()
        for folder, files in self.groups.items():
            item = QTreeWidgetItem([folder, str(len(files))])
            item.setCheckState(0, Qt.CheckState.Checked)
            self.tree.addTopLevelItem(item)
        self.status.setText(f"{model} | {sum(map(len, self.groups.values())):,} media files | {len(self.groups)} folders")
        self.bar.setRange(0, 100)
        self.bar.setValue(0)

    def browse_destination(self):
        dest = QFileDialog.getExistingDirectory(self, "Choose export directory", self.destination.text())
        if dest:
            self.destination.setText(dest)

    def start_export(self):
        selected = []
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if item.checkState(0) == Qt.CheckState.Checked:
                selected.extend(self.groups[item.text(0)])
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
        try:
            Path(dest).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.error(str(exc))
            return
        self.logs.appendPlainText(f"Starting export of {len(selected)} files to {dest}")
        self.bar.setRange(0, len(selected))
        self.bar.setValue(0)
        self.launch(Worker("export", self.serial, selected, dest, self.repair.isChecked()), self.export_finished)

    def export_finished(self, message):
        self.logs.appendPlainText(str(message))
        QMessageBox.information(self, "Export result", str(message))

    def stop(self):
        if self.worker:
            self.worker.requestInterruption()

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            self.stop()
            event.ignore()
        else:
            event.accept()

if __name__ == "__main__":
    app = QApplication(sys.argv)
    if not ADB.is_file() or not EXIF.is_file():
        QMessageBox.critical(None, "Missing tools", "Install ADB and ExifTool under tools/ as documented.")
        sys.exit(1)
    window = Window()
    window.show()
    sys.exit(app.exec())
