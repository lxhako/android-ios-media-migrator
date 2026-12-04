from pathlib import Path
import sys
import time
from PySide6.QtCore import QProcess, QTimer
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QLabel, QPushButton, QPlainTextEdit,
                               QMessageBox, QSpinBox)
ROOT = Path(__file__).resolve().parent

class SourceSelector(QWidget):
    def __init__(self, android_window, adb, exif):
        super().__init__()
        self.android_window = android_window
        self.adb, self.exif = adb, exif
        self.child = None
        self.process = None
        self.setWindowTitle("Media Migrator 3.1 - Source selection")
        self.resize(820, 650)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Select source device"))
        android = QPushButton("Android - existing migration wizard")
        android.clicked.connect(self.open_android)
        layout.addWidget(android)
        layout.addWidget(QLabel("iOS - USB import (experimental, read-only on phone)"))
        layout.addWidget(QLabel("Connect one unlocked iPhone, trust the PC and choose Keep Originals in Photos settings."))
        self.scan = QPushButton("Scan iPhone media inventory")
        self.scan.clicked.connect(lambda: self.run("scan"))
        layout.addWidget(self.scan)
        layout.addWidget(QLabel("Pilot file limit (0 = all; requires full staging space)"))
        self.limit = QSpinBox()
        self.limit.setRange(0, 1000000)
        self.limit.setValue(20)
        layout.addWidget(self.limit)
        self.import_button = QPushButton("Import and compare against existing backups")
        self.import_button.clicked.connect(self.start_import)
        layout.addWidget(self.import_button)
        self.status = QLabel("Idle")
        layout.addWidget(self.status)
        self.stop_scan = QPushButton("Stop inventory scan")
        self.stop_scan.setEnabled(False)
        self.stop_scan.clicked.connect(self.cancel_scan)
        layout.addWidget(self.stop_scan)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.heartbeat)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(4000)
        layout.addWidget(self.log)
        layout.addWidget(QLabel("Exact duplicate reports only. Direct iPhone deletion is disabled."))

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
            answer = QMessageBox.question(self, "Full staging", "All exposed files will be read over USB and staged on disk before comparison. Ensure sufficient free space. Continue?")
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.run("import")

    def run(self, mode):
        if self.process is not None:
            return
        self.scan.setEnabled(False)
        self.import_button.setEnabled(False)
        self.mode = mode
        self.started_at = self.last_output = time.monotonic()
        self.status.setText("Starting " + mode)
        self.stop_scan.setEnabled(mode == "scan")
        self.timer.start()
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.readyReadStandardOutput.connect(self.read_log)
        self.process.finished.connect(self.finished)
        self.process.errorOccurred.connect(self.process_error)
        if mode == "scan":
            # Launch the read-only scanner directly so cancellation stops the actual process.
            from datetime import datetime
            session = ROOT / "exports/iPhone_Media/Reports" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            session.mkdir(parents=True)
            self.log.appendPlainText(f"Session: {session}")
            self.process.start("powershell.exe", ["-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "ios_usb.ps1"), "-Destination", str(session), "-Mode", "scan"])
        else:
            self.process.start(sys.executable, ["-u", str(ROOT / "ios_import.py"), "--mode", mode, "--limit", str(self.limit.value())])

    def read_log(self):
        if self.process:
            data = bytes(self.process.readAllStandardOutput())
            if data:
                self.last_output = time.monotonic()
                self.log.appendPlainText(data.decode("utf-8", "replace").rstrip())

    def heartbeat(self):
        elapsed = int(time.monotonic() - self.started_at)
        silence = int(time.monotonic() - self.last_output)
        warning = " | No recent scanner response; may be waiting on USB" if silence >= 30 else ""
        self.status.setText(f"{self.mode}: {elapsed}s elapsed | Last output: {silence}s ago{warning}")

    def cancel_scan(self):
        if self.process is not None and self.mode == "scan":
            self.log.appendPlainText("Stopping read-only inventory. No device files modified.")
            self.stop_scan.setEnabled(False)
            self.process.kill()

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
        self.process.deleteLater()
        self.process = None
        self.scan.setEnabled(True)
        self.import_button.setEnabled(True)

    def closeEvent(self, event):
        if self.process is not None:
            QMessageBox.information(self, "Operation running", "Allow the active USB operation to finish before closing.")
            event.ignore()
        else:
            event.accept()
