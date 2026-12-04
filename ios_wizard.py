from pathlib import Path
import sys
import time
import re
import os
import ast
from datetime import datetime, timedelta
from PySide6.QtCore import QProcess, QTimer
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QLabel, QPushButton, QPlainTextEdit,
                               QMessageBox, QSpinBox, QProgressBar, QComboBox, QHBoxLayout, QGridLayout, QFrame)
ROOT = Path(__file__).resolve().parent

class SourceSelector(QWidget):
    def __init__(self, android_window, adb, exif):
        super().__init__()
        self.android_window = android_window
        self.adb, self.exif = adb, exif
        self.child = None
        self.process = None
        self.setWindowTitle("Media Migrator 4.0")
        self.resize(960, 760)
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
        title = QLabel("Media Migrator 4.0")
        title.setStyleSheet("font-size: 25px; font-weight: 700;")
        heading.addWidget(title)
        heading.addStretch()
        self.android_button = QPushButton("Android migration")
        self.android_button.clicked.connect(self.open_android)
        heading.addWidget(self.android_button)
        layout.addLayout(heading)
        layout.addWidget(QLabel("iPhone backup and duplicate review | Read-only device access"))
        controls = QFrame(objectName="panel")
        grid = QGridLayout(controls)
        grid.setContentsMargins(16,16,16,16)
        grid.addWidget(QLabel("Transfer engine"),0,0)
        self.engine = QComboBox()
        self.engine.addItems(["Fast AFC USB (4 connections)", "Compatible Windows USB"])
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
        panel = QFrame(objectName="panel")
        stats = QGridLayout(panel)
        stats.setContentsMargins(16,16,16,16)
        self.metrics = {}
        for i,(key,label) in enumerate([("files","Files verified"),("speed","Files / second"),("mb","USB MB / second"),("matches","Existing backups"),("new","New backups"),("eta","Remaining time")]):
            box = QVBoxLayout()
            box.addWidget(QLabel(label))
            value=QLabel("0" if key in ("files","matches","new") else "-")
            value.setStyleSheet("font-size: 23px; font-weight: 600;")
            self.metrics[key]=value
            box.addWidget(value)
            stats.addLayout(box,i//3,i%3)
        self.status = QLabel("Ready to connect")
        stats.addWidget(self.status,2,0,1,3)
        self.progress = QProgressBar()
        self.progress.setRange(0,100)
        self.progress.setValue(0)
        stats.addWidget(self.progress,3,0,1,3)
        self.eta_label = QLabel("Estimated finish: awaiting comparison")
        stats.addWidget(self.eta_label,4,0,1,3)
        self.totals_label = QLabel("Copied: 0 | Compared: 0")
        self.totals_label.setWordWrap(True)
        stats.addWidget(self.totals_label,5,0,1,3)
        layout.addWidget(panel)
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
        self.log.hide()
        layout.addWidget(self.log,1)
        layout.addStretch()
        layout.addWidget(QLabel("Only missing media is saved. Duplicate reports are review-only. Nothing is deleted from the iPhone."))
        self.session=None

    def show_log(self, checked):
        self.log.setVisible(checked)
        self.toggle_log.setText("Hide detailed log" if checked else "Show detailed log")

    def open_reports(self):
        path=self.session or ROOT/"exports/iPhone_Media/Reports"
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
        self.total_files = self.copied_files = self.compared_files = 0
        self.progress.setRange(0, 0)
        self.eta_label.setText("Estimated finish: awaiting inventory and first comparison batch")
        self.totals_label.setText("Copied: 0 | Compared: 0")
        self.last_eta = None
        self.comparison_totals = ""
        self.timer.start()
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.readyReadStandardOutput.connect(self.read_log)
        self.process.finished.connect(self.finished)
        self.process.errorOccurred.connect(self.process_error)
        self.afc_mode = self.engine.currentIndex() == 0
        if self.afc_mode:
            self.process.start(sys.executable, ["-u", str(ROOT / "ios_afc_import.py"), "--mode", mode, "--limit", str(self.limit.value() if mode == "import" else 0)])
        elif mode == "scan":
            # Launch the read-only scanner directly so cancellation stops the actual process.
            from datetime import datetime
            session = ROOT / "exports/iPhone_Media/Reports" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            session.mkdir(parents=True)
            self.session = session
            self.log.appendPlainText(f"Session: {session}")
            self.process.start("powershell.exe", ["-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "ios_usb.ps1"), "-Destination", str(session), "-Mode", "scan"])
        else:
            self.process.start(sys.executable, ["-u", str(ROOT / "ios_import.py"), "--mode", mode, "--limit", str(self.limit.value())])

    def read_log(self):
        if self.process:
            data = bytes(self.process.readAllStandardOutput())
            if data:
                self.last_output = time.monotonic()
                decoded = data.decode("utf-8", "replace")
                self.log.appendPlainText(decoded.rstrip())
                self.log_buffer += decoded
                while "\n" in self.log_buffer:
                    line, self.log_buffer = self.log_buffer.split("\n", 1)
                    self.handle_progress(line.strip())
                    if line.startswith("Session: "):
                        self.session = Path(line[9:].strip())
                        if self.stop_pending:
                            (self.session / "stop.request").touch()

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
        if self.total_files:
            self.totals_label.setText(f"Copied: {self.copied_files:,} | Compared: {self.compared_files:,} / {self.total_files:,} | {self.comparison_totals}")
 
    def heartbeat(self):
        elapsed = int(time.monotonic() - self.started_at)
        silence = int(time.monotonic() - self.last_output)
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
            self.log.appendPlainText(self.process.errorString())
            if self.process.state() == QProcess.ProcessState.NotRunning:
                self.finished(-1)

    def finished(self, code, *args):
        if self.process is None:
            return
        self.read_log()
        self.log.appendPlainText(f"Process finished: {code}")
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
        elif self.mode == "import":
            self.metrics["eta"].setText("Complete")

    def closeEvent(self, event):
        if self.process is not None:
            QMessageBox.information(self, "Operation running", "Allow the active USB operation to finish before closing.")
            event.ignore()
        else:
            event.accept()
