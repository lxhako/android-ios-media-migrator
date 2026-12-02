# Android iOS Media Migrator

Windows desktop exporter for Android photos and videos. No iPhone connection needed.

## Setup
- Python and `pip install -r requirements.txt`
- Extract Android platform-tools into `tools/platform-tools/`.
- Extract ExifTool into `tools/exiftool/`, rename executable to `exiftool.exe` and retain support files.
- Enable USB debugging, connect and authorize your Android phone.
- Run `python main.py`.

## Workflow
Scan Android, select folders and export to a local destination. The application preserves directory structure and Android modification times, verifies each original using SHA-256 on both devices, reports duplicate content and does not delete duplicates. Re-running verifies existing originals rather than replacing them. Hidden directories, app-private Android/data and obb, and common caches/stickers are excluded. WhatsApp images and videos are included by default.

Optional preparation makes a second copy, preserving recognized embedded dates and attempting to add missing dates using filenames or Android modification time. These dates are estimates, not guaranteed capture times. Unsupported formats are reported. Import behavior in Apple Photos is not guaranteed. Test a small folder first. Allow enough disk space for two copies when enabling preparation. Reports contain private paths and are kept with the export. Never commit media or reports.

This first version has not been tested with a physical phone by the author. It does not import directly into iOS or access protected app storage. Stop works between files. Scanning shows counts rather than total byte estimates.
