from pathlib import Path
import sys
import time
import re
import os
import ast
import csv
import codecs
from datetime import datetime, timedelta
from PySide6.QtCore import QProcess, QTimer, QProcessEnvironment
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QLabel, QPushButton, QPlainTextEdit,
                               QMessageBox, QSpinBox, QProgressBar, QComboBox, QHBoxLayout, QGridLayout, QFrame, QTabWidget)
ROOT = Path(__file__).resolve().parent

class SourceSelector(QWidget):
    def __init__(self, android_window, adb, exif):
        super().__init__()
        self.android_window = android_window
        self.adb, self.exif = adb, exif
        self.child = None
        self.process = None
        self.setWindowTitle("Media Migrator 4.1")
        self.resize(1040, 850)
        self.setStyleSheet("""
            QWidget { background: #101827; color: #e5edf8; font-size: 13px; }
            QFrame#panel { background: #192537; border: 1px solid #2e4059; border-radius: 12px; }
            QLabel { background: transparent; }
            QPushButton { background: #25364e; border: 1px solid #405675; border-radius: 7px; padding: 10px 15px; }
            QPushButton:hover { background: #354c6c; }
            QPushButton#primary { background: #2563eb; border: 1px solid #5488ff; font-weight: bold; }
            QPushButton:disabled { color: #8190a3; background: #192537; }
            QComboBox, QSpinBox { background: #101827; border: 1px solid #405675; border-radius: 6px; padding: 7px; }
            QProgressBar { background: #101827; border: 1px solid #405675; border-radius: 7px; text-align: center; min-height: 23px; }
            QProgressBar::chunk { background: #267cbb; border-radius: 6px; }
            QPlainTextEdit { background: #0c1320; border: 1px solid #2e4059; border-radius: 8px; font-family: Consolas; font-size: 11px; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22,20,22,20)
        layout.setSpacing(12)
        heading = QHBoxLayout()
        title = QLabel("Media Migrator 4.1")
        title.setStyleSheet("font-size: 25px; font-weight: 700;")
        heading.addWidget(title)
        heading.addStretch()
        self.android_button = QPushButton("Android migration")
        self.android_button.clicked.connect(self.open_android)
        heading.addWidget(self.android_button)
        layout.addLayout(heading)
        layout.addWidget(QLabel("iPhone backup and duplicate review | Read-only device access"))
        controls = QFrame()
        controls.setObjectName("panel")
        grid = QGridLayout(controls)
        grid.setContentsMargins(16,16,16,16)
        grid.addWidget(QLabel("Transfer engine"),0,0)
        self.engine = QComboBox()
        self.engine.addItems(["Fast AFC USB (4 connections, RAM-first)", "Compatible Windows USB"])
        grid.addWidget(self.engine,0,1)
        grid.addWidget(QLabel("File limit (0 = full library)"),1,0)
        self.limit = QSpinBox()
        self.limit.setRange(0,1000000)
        self.limit.setValue(500)
        self.limit.setSpecialValueText("All media")
        grid.addWidget(self.limit,1,1)
        self.scan = QPushButton("Scan inventory")
        self.scan.clicked.connect(lambda: self.run("scan"))
        grid.addWidget(self.scan,2,0)
        self.import_button = QPushButton("Start backup comparison")
        self.import_button.setObjectName("primary")
        self.import_button.clicked.connect(self.start_import)
        grid.addWidget(self.import_button,2,1)
        layout.addWidget(controls)
        layout.addWidget(QLabel("Connect an unlocked iPhone, trust this PC and keep original media formats."))
        panel = QFrame()
        panel.setObjectName("panel")
        stats = QGridLayout(panel)
        stats.setContentsMargins(16,16,16,16)
        self.metrics = {}
        for i,(key,label) in enumerate([("files","Files verified"),("speed","Files / second"),("mb","USB MB / second (active)"),("matches","Existing backups"),("new","New backups"),("eta","Remaining time"),("left","Files remaining"),("percent","Progress remaining"),("data","Data verified"),("elapsed","Elapsed time"),("duplicates","Exact duplicate groups"),("errors","Errors / warnings")]):
            box = QVBoxLayout()
            box.addWidget(QLabel(label))
            value=QLabel("0" if key in ("files","matches","new") else "-")
            value.setStyleSheet("font-size: 23px; font-weight: 600;")
            self.metrics[key]=value
            box.addWidget(value)
            stats.addLayout(box,i//3,i%3)
        self.status = QLabel("Ready to connect")
        stats.addWidget(self.status,4,0,1,3)
        self.progress = QProgressBar()
        self.progress.setRange(0,100)
        self.progress.setValue(0)
        stats.addWidget(self.progress,5,0,1,3)
        self.eta_label = QLabel("Estimated finish: awaiting comparison")
        stats.addWidget(self.eta_label,6,0,1,3)
        self.totals_label = QLabel("Copied: 0 | Compared: 0")
        self.totals_label.setWordWrap(True)
        stats.addWidget(self.totals_label,7,0,1,3)
        layout.addWidget(panel)
        self.hardware = QLabel("Hardware: awaiting live measurements")
        self.hardware.setWordWrap(True)
        layout.addWidget(self.hardware)
        self.gpu_process = QProcess(self)
        self.gpu_process.readyReadStandardOutput.connect(self.read_gpu)
        self.gpu_process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.gpu_text = "GPU: unavailable"
        self.gpu_tick = 0
        self.gpu_program = __import__("shutil").which("nvidia-smi")
        try:
            import psutil
            self.psutil = psutil
            psutil.cpu_percent(None)
        except ImportError:
            self.psutil = None
        actions=QHBoxLayout()
        self.stop_scan=QPushButton("Stop safely")
        self.stop_scan.setEnabled(False)
        self.stop_scan.clicked.connect(self.cancel_scan)
        actions.addWidget(self.stop_scan)
        self.reports=QPushButton("Open reports folder")
        self.reports.clicked.connect(self.open_reports)
        actions.addWidget(self.reports)
        self.toggle_log=QPushButton("Show detailed log")
        self.toggle_log.setCheckable(True)
        self.toggle_log.toggled.connect(self.show_log)
        actions.addWidget(self.toggle_log)
        layout.addLayout(actions)
        self.timer=QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.heartbeat)
        self.log=QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(4000)
        self.errors = QPlainTextEdit()
        self.errors.setReadOnly(True)
        self.errors.setMaximumBlockCount(4000)
        self.tabs = QTabWidget()
        self.tabs.addTab(self.log,"Activity log")
        self.tabs.addTab(self.errors,"Errors and warnings")
        layout.addWidget(self.tabs,1)
        self.toggle_log.setChecked(True)
        layout.addWidget(QLabel("Only missing media is saved. Duplicate reports are review-only. Nothing is deleted from the iPhone."))
        self.session=None
        self.log_path=None
        self.error_path=None

    def show_log(self, checked):
        self.tabs.setVisible(checked)
        self.toggle_log.setText("Hide detailed log" if checked else "Show detailed log")

    def open_reports(self):
        path=self.session or (self.log_path.parent if self.log_path else ROOT/"exports/iPhone_Media/Reports")
        path.mkdir(parents=True,exist_ok=True)
        os.startfile(str(path))

    def open_android(self):
        if self.process is not None:
            return
        if not self.adb.is_file() or not self.exif.is_file():
            QMessageBox.warning(self, "Missing tools", "Install ADB and ExifTool for Android mode.")
            return
        self.child = self.android_window()
        self.child.show()
        self.close()

    def start_import(self):
        if self.limit.value() == 0:
            answer = QMessageBox.question(self, "Full comparison", "All exposed supported media will be read over USB. Existing verified copies are not retained twice. Ensure sufficient free space for unmatched files. Continue?")
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.run("import")

    def run(self, mode):
        if self.process is not None:
            return
        try:
            self._run(mode)
        except Exception:
            import traceback
            details = traceback.format_exc()
            self.timer.stop()
            self.log.appendPlainText(details)
            self.errors.appendPlainText(details)
            if self.error_path:
                try:
                    with self.error_path.open('a', encoding='utf-8') as stream:
                        stream.write(details+'\n')
                except OSError:
                    pass
            if self.process is not None and self.process.state() != QProcess.ProcessState.NotRunning:
                self.stop_scan.setEnabled(True)
                self.status.setText('Startup error; process still active. Stop safely before retrying.')
            else:
                if self.process is not None:
                    self.process.deleteLater()
                    self.process = None
                for control in (self.scan, self.engine, self.limit, self.android_button, self.import_button):
                    control.setEnabled(True)
                self.stop_scan.setEnabled(False)
                self.progress.setRange(0,100)
                self.progress.setValue(0)
                self.status.setText('Startup failed')
            self.eta_label.setText('See Errors and warnings for details')
            self.toggle_log.setChecked(True)
            self.tabs.setCurrentWidget(self.errors)
            self.metrics['errors'].setText('1')

    def _run(self, mode):
        self.scan.setEnabled(False)
        self.engine.setEnabled(False)
        self.limit.setEnabled(False)
        self.android_button.setEnabled(False)
        for key,value in self.metrics.items():
            value.setText("0" if key in ("files","matches","new") else "-")
        self.import_button.setEnabled(False)
        self.mode = mode
        self.started_at = self.last_output = time.monotonic()
        self.status.setText("Starting " + mode)
        self.stop_scan.setEnabled(True)
        self.session = None
        self.stop_pending = False
        self.log_buffer = ""
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.log.clear()
        self.errors.clear()
        self.error_count = 0
        self.trace_active = False
        self.total_bytes = self.verified_bytes = self.transferred_bytes = 0
        log_dir = ROOT / "exports/iPhone_Media/Reports" / ("Activity_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
        log_dir.mkdir(parents=True,exist_ok=True)
        self.log_path = log_dir / "activity.log"
        self.error_path = log_dir / "errors.log"
        self.log_path.touch()
        self.error_path.touch()
        self.metrics["errors"].setText("0")
        self.total_files = self.copied_files = self.compared_files = 0
        self.progress.setRange(0, 0)
        self.eta_label.setText("Estimated finish: awaiting inventory and first comparison batch")
        self.totals_label.setText("Copied: 0 | Compared: 0")
        self.last_eta = None
        self.comparison_totals = ""
        self.timer.start()
        self.process = QProcess(self)
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("PYTHONIOENCODING", "utf-8")
        self.process.setProcessEnvironment(environment)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.readyReadStandardOutput.connect(self.read_log)
        self.process.finished.connect(self.finished)
        self.process.errorOccurred.connect(self.process_error)
        self.afc_mode = self.engine.currentIndex() == 0
        self.record_line("Starting " + ("Fast AFC USB (4 connections, RAM-first)" if self.afc_mode else "Windows USB") + " | " + mode)
        if self.afc_mode:
            self.process.start(sys.executable, ["-u", str(ROOT / "ios_afc_import.py"), "--mode", mode, "--limit", str(self.limit.value() if mode == "import" else 0)])
        elif mode == "scan":
            # Launch the read-only scanner directly so cancellation stops the actual process.
            session = ROOT / "exports/iPhone_Media/Reports" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            session.mkdir(parents=True)
            self.session = session
            self.log.appendPlainText(f"Session: {session}")
            self.process.start("powershell.exe", ["-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "ios_usb.ps1"), "-Destination", str(session), "-Mode", "scan"])
        else:
            self.process.start(sys.executable, ["-u", str(ROOT / "ios_import.py"), "--mode", mode, "--limit", str(self.limit.value())])

    def record_line(self, line, force_error=False):
        if not line.startswith("EXACT_BACKUP_MATCH:"):
            self.log.appendPlainText(line)
        if self.log_path:
            with self.log_path.open("a",encoding="utf-8") as stream:
                stream.write(line+"\n")
        if "Traceback (most recent call last)" in line:
            self.trace_active=True
        flagged=force_error or bool(re.search(r"(?i)\b(error|exception|warning|failed|incomplete|unsupported)\b",line)) and not line.startswith("Inventory:")
        if flagged and not self.trace_active:
            self.error_count+=1
        elif "Traceback (most recent call last)" in line:
            self.error_count+=1
        if flagged or self.trace_active:
            self.errors.appendPlainText(line)
            if self.error_path:
                with self.error_path.open("a",encoding="utf-8") as stream:
                    stream.write(line+"\n")
            self.metrics["errors"].setText(str(self.error_count))
        self.handle_progress(line.strip())
        if line.startswith("Session: "):
            self.session=Path(line[9:].strip())
            if self.stop_pending:
                (self.session/"stop.request").touch()

    def read_log(self):
        if self.process:
            data=bytes(self.process.readAllStandardOutput())
            if data:
                self.last_output=time.monotonic()
                self.log_buffer+=self.decoder.decode(data)
                while "\n" in self.log_buffer:
                    line,self.log_buffer=self.log_buffer.split("\n",1)
                    self.record_line(line.rstrip("\r"))

    def handle_progress(self, line):
        match = re.match(r"Inventory: (\d+) media files", line)
        if match:
            self.total_files = int(match.group(1))
            self.progress.setRange(0, max(1,self.total_files))
            self.progress.setValue(self.total_files if self.mode == "scan" else 0)
        match = re.match(r"(\d+)/(\d+) SIZE_CHECKED ", line)
        if match:
            self.copied_files, self.total_files = map(int,match.groups())
        match = re.fullmatch(r"PROGRESS (\d+) (\d+) ([\d.]+) ([\d.]+)",line)
        if match:
            done,total,rate,eta = match.groups()
            self.compared_files, self.total_files = int(done),int(total)
            self.progress.setRange(0,max(1,self.total_files))
            self.progress.setValue(self.compared_files)
            self.last_eta = (float(rate),float(eta),time.monotonic())
            self.metrics["files"].setText(f"{self.compared_files:,} / {self.total_files:,}")
            self.metrics["speed"].setText(f"{float(rate):.2f}")
        if line.startswith("DUPLICATE_GROUPS "):
            self.metrics["duplicates"].setText(line.split()[1])
        if line.startswith("THROUGHPUT "):
            self.metrics["mb"].setText(line.split()[1])
        if line.startswith("Comparison totals:"):
            self.comparison_totals = line
            try:
                totals=ast.literal_eval(line.split(":",1)[1].strip())
                self.metrics["matches"].setText(format(totals.get("EXACT_BACKUP_MATCH",0),","))
                self.metrics["new"].setText(format(totals.get("NEW_BACKUP",0),","))
            except (ValueError,SyntaxError,AttributeError):
                pass
        if line.startswith("DATA_TOTAL "):
            self.total_bytes=int(line.split()[1])
        if line.startswith("VERIFIED_BYTES "):
            self.verified_bytes=int(line.split()[1])
        if line.startswith("TRANSFERRED_BYTES "):
            self.transferred_bytes=int(line.split()[1])
        if self.total_bytes:
            self.metrics["data"].setText(f"{self.verified_bytes/1e9:.2f} / {self.total_bytes/1e9:.2f} GB")
        if self.total_files and self.mode != "scan":
            self.metrics["left"].setText(f"{max(0,self.total_files-self.compared_files):,}")
            self.metrics["percent"].setText(f"{100*(1-self.compared_files/self.total_files):.2f}%")
            self.totals_label.setText(f"Read: {self.copied_files:,} | Compared: {self.compared_files:,} / {self.total_files:,} | {self.comparison_totals}")
 
    def read_gpu(self):
        raw=bytes(self.gpu_process.readAllStandardOutput()).decode("utf-8","replace").strip()
        match=re.search(r"(\d+)\s*,\s*(\d+)\s*,\s*(\d+)",raw)
        if match:
            usage,used,total=match.groups()
            self.gpu_text=f"GPU {usage}% | VRAM {used}/{total} MiB"

    def update_hardware(self):
        if self.psutil:
            ram=self.psutil.virtual_memory()
            disk=self.psutil.disk_usage(str(ROOT))
            cpu=self.psutil.cpu_percent(None)
            self.hardware.setText(f"CPU {cpu:.0f}% | RAM {ram.used/2**30:.1f}/{ram.total/2**30:.1f} GiB | Free disk {disk.free/2**30:.1f} GiB | {self.gpu_text}")
        else:
            self.hardware.setText(self.gpu_text)
        self.gpu_tick+=1
        if self.gpu_program and self.gpu_tick%5==1 and self.gpu_process.state()==QProcess.ProcessState.NotRunning:
            self.gpu_process.start(self.gpu_program,["--query-gpu=utilization.gpu,memory.used,memory.total","--format=csv,noheader,nounits"])

    def heartbeat(self):
        self.update_hardware()
        elapsed = int(time.monotonic() - self.started_at)
        silence = int(time.monotonic() - self.last_output)
        self.metrics["elapsed"].setText(f"{elapsed//3600}h {(elapsed%3600)//60}m {elapsed%60}s")
        warning = " | No recent scanner response; may be waiting on USB" if silence >= 30 else ""
        self.status.setText(f"{self.mode}: {elapsed}s elapsed | Last output: {silence}s ago{warning}")
        if self.last_eta is not None:
            rate, eta, measured = self.last_eta
            # Keep estimate anchored to the last completed comparison batch.
            finish = datetime.now() + timedelta(seconds=max(0,eta-(time.monotonic()-measured)))
            remaining = max(0,int(eta-(time.monotonic()-measured)))
            hours, rem = divmod(remaining,3600)
            minutes, seconds = divmod(rem,60)
            self.metrics["eta"].setText(f"{hours}h {minutes}m {seconds}s")
            if remaining == 0 and self.compared_files < self.total_files:
                self.eta_label.setText(f"{rate:.2f} files/s | Estimate overdue; awaiting next batch")
            else:
                self.eta_label.setText(f"{rate:.2f} files/s | Remaining: {hours}h {minutes}m {seconds}s | Estimated finish: {finish:%d.%m. %H:%M} (last batch estimate)")

    def cancel_scan(self):
        if self.process is not None:
            self.stop_scan.setEnabled(False)
            if self.mode == "scan" and not self.afc_mode:
                self.log.appendPlainText("Stopping read-only inventory. No device files modified.")
                self.process.kill()
            else:
                self.stop_pending = True
                self.log.appendPlainText("Stop requested. Finishing active copy and comparison.")
                if self.session is not None:
                    (self.session / "stop.request").touch()

    def process_error(self, error):
        if self.process:
            self.record_line(self.process.errorString(),force_error=True)
            if self.process.state() == QProcess.ProcessState.NotRunning:
                self.finished(-1)

    def finished(self, code, *args):
        if self.process is None:
            return
        self.read_log()
        self.log_buffer += self.decoder.decode(b"",final=True)
        if self.log_buffer.strip():
            self.record_line(self.log_buffer.strip())
        self.record_line(f"Process finished: {code}",force_error=code not in (0,2))
        if self.session and self.session.is_dir():
            import shutil
            for source in (self.log_path,self.error_path):
                if source and source.is_file():
                    shutil.copy2(source,self.session/source.name)
            report=self.session/"exact_duplicates.csv"
            if report.is_file():
                with report.open(encoding="utf-8-sig",newline="") as stream:
                    groups={row["group_hash"] for row in csv.DictReader(stream)}
                self.metrics["duplicates"].setText(f"{len(groups):,}")
        self.timer.stop()
        self.stop_scan.setEnabled(False)
        self.status.setText(f"Finished (exit code {code})")
        if code == 0:
            self.eta_label.setText("Completed successfully")
        else:
            self.eta_label.setText("Stopped or incomplete; see log")
            if self.progress.maximum() == 0:
                self.progress.setRange(0,100)
                self.progress.setValue(0)
        self.process.deleteLater()
        self.process = None
        self.scan.setEnabled(True)
        self.import_button.setEnabled(True)
        self.engine.setEnabled(True)
        self.limit.setEnabled(True)
        self.android_button.setEnabled(True)
        if code != 0:
            self.toggle_log.setChecked(True)
            if code != 2:
                self.tabs.setCurrentWidget(self.errors)
        elif self.mode == "import":
            self.metrics["eta"].setText("Complete")

    def closeEvent(self, event):
        if self.process is not None:
            QMessageBox.information(self, "Operation running", "Allow the active USB operation to finish before closing.")
            event.ignore()
        else:
            event.accept()
