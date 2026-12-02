"""Read-only ExifTool audit of the prepared media library."""
import csv
import subprocess
from pathlib import Path

TAGS = [
    "FileName", "Directory", "FileType", "MIMEType", "FileSize",
    "ImageWidth", "ImageHeight", "Duration", "FileCreateDate",
    "FileModifyDate", "DateTimeOriginal", "CreateDate", "CreationDate",
    "DateCreated", "MediaCreateDate", "TrackCreateDate",
    "OffsetTimeOriginal", "Warning", "Error",
]

def generate_report(exif, root):
    root = Path(root)
    folder = root / "iPhone_Ready"
    if not folder.is_dir():
        raise FileNotFoundError(folder)
    output = root / "Full_Metadata_Verification.csv"
    temporary = root / "Full_Metadata_Verification.csv.partial"
    diagnostics = root / "Full_Metadata_Verification.log"
    command = [str(exif), "-r", "-csv", "-G1", "-api", "QuickTimeUTC=1",
               *("-" + tag for tag in TAGS), str(folder)]
    try:
        with temporary.open("wb") as stream, diagnostics.open("wb") as log:
            result = subprocess.run(command, stdout=stream, stderr=log)
        with temporary.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if not reader.fieldnames or "SourceFile" not in reader.fieldnames:
                raise RuntimeError(f"No valid CSV generated. See {diagnostics}")
            count = sum(1 for _ in reader)
        if result.returncode:
            raise RuntimeError(f"ExifTool exit {result.returncode}; partial CSV retained at {temporary}. See {diagnostics}")
        if not count:
            raise RuntimeError("No media rows found.")
        temporary.replace(output)
        return output, count
    except Exception:
        raise

if __name__ == "__main__":
    base = Path(__file__).resolve().parent
    output, count = generate_report(base / "tools/exiftool/exiftool.exe",
                                    base / "exports/Samsung_Media")
    print(f"{count:,} rows: {output}")
