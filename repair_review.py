"""Repair review copies offline. Never overwrite the original or prepared library."""
import argparse
import csv
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from datetime import datetime
from PIL import Image, ImageSequence
from exiftool import ExifToolHelper
from main import EXIF, actual_suffix, metadata, prepare, set_prepared_times, run, sha256

def ff(tool, *args):
    command = [tool, *map(str, args)]
    result = subprocess.run(command, capture_output=True, timeout=3600)
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", "replace")[-2000:])
    return result.stdout

def streams(tool, path):
    info = json.loads(ff(tool, "-v", "error", "-show_streams", "-of", "json", path))
    return [(s.get("codec_type"), s.get("codec_name"), s.get("width"), s.get("height"),
             s.get("channels"), s.get("sample_rate")) for s in info["streams"]]

def gif_signature(path):
    with Image.open(path) as image:
        loop = image.info.get("loop")
        frames = []
        for frame in ImageSequence.Iterator(image):
            frames.append((frame.info.get("duration"), hashlib.sha256(frame.convert("RGBA").tobytes()).hexdigest()))
        return loop, frames

def image_signature(path):
    with Image.open(path) as image:
        return image.size, hashlib.sha256(image.convert("RGBA").tobytes()).hexdigest()

def repair_one(row, root, output_root, et, ffmpeg, ffprobe):
    original = Path(row["original_path"]).resolve()
    archived = Path(row["review_copy"]).resolve()
    if not original.is_relative_to((root / "originals").resolve()) or not archived.is_relative_to((root / "Needs_Review" / "files").resolve()):
        raise RuntimeError("Unsafe source path")
    digest = sha256(original)
    if sha256(archived) != digest:
        raise RuntimeError("Review copy differs from original")
    suffix = actual_suffix(original)
    output = output_root / original.relative_to(root / "originals")
    if suffix != original.suffix.lower():
        output = output.with_name(output.name + suffix)
    if not output.resolve().is_relative_to(output_root.resolve()):
        raise RuntimeError("Unsafe repair destination")
    if output.exists():
        raise RuntimeError("Repair candidate already exists; not overwritten")
    with tempfile.TemporaryDirectory(prefix="repair_", dir=root) as work:
        source = Path(work) / ("source" + suffix)
        candidate = Path(work) / ("candidate" + suffix)
        shutil.copy2(archived, source)
        value, date_source, embedded = metadata(source, original.stat().st_mtime, et, original.name)
        if suffix in {".mp4", ".mov", ".m4v", ".3gp"}:
            before = streams(ffprobe, source)
            if not any(s[0] == "video" for s in before):
                raise RuntimeError("No video stream")
            ff(ffmpeg, "-nostdin", "-v", "error", "-xerror", "-i", source,
               "-map", "0", "-map_metadata", "0", "-map_chapters", "0", "-c", "copy", candidate)
            prepare(candidate, value, et)
            if streams(ffprobe, candidate) != before:
                raise RuntimeError("Stream properties changed")
            ff(ffmpeg, "-nostdin", "-v", "error", "-xerror", "-i", candidate,
               "-map", "0:v", "-map", "0:a?", "-f", "null", "-")
            status = "Remuxed without re-encoding; streams checked; decoded successfully"
        elif suffix == ".gif":
            before = gif_signature(source)
            shutil.copy2(source, candidate)
            run([EXIF, "-overwrite_original", "-XMP-exif:DateTimeOriginal=" + value,
                 "-XMP-xmp:CreateDate=" + value, candidate])
            data = json.loads(run([EXIF, "-j", "-G1", "-XMP-exif:DateTimeOriginal",
                                   "-XMP-xmp:CreateDate", candidate]).decode("utf-8"))[0]
            if str(data.get("XMP-exif:DateTimeOriginal", ""))[:19] != value[:19]:
                raise RuntimeError("GIF XMP date verification failed")
            if gif_signature(candidate) != before:
                raise RuntimeError("GIF animation changed")
            status = "GIF animation verified; XMP date written; Apple Photos import test required"
        else:
            before = image_signature(source)
            shutil.copy2(source, candidate)
            if not embedded:
                note = prepare(candidate, value, et)
                if note.startswith("unsupported"):
                    raise RuntimeError(note)
            if image_signature(candidate) != before:
                raise RuntimeError("Decoded image changed")
            status = "Image pixels verified; metadata prepared using ASCII staging"
        set_prepared_times(candidate, value, et)
        output.parent.mkdir(parents=True, exist_ok=True)
        if output.exists():
            raise RuntimeError("Repair destination already exists")
        candidate.rename(output)
    return str(output), value, date_source, status

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent / "exports/Samsung_Media")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--limit", type=int, default=0, help="Test only this many manifest entries")
    args = parser.parse_args()
    root = args.root.resolve()
    manifest = args.manifest or max((root / "Needs_Review").glob("issues_*.csv"), key=lambda p:p.name)
    ffmpeg = shutil.which(args.ffmpeg)
    ffprobe = shutil.which(args.ffprobe)
    if not ffmpeg or not ffprobe:
        raise SystemExit("Install FFmpeg and ffprobe or supply their full paths.")
    if not EXIF.is_file():
        raise SystemExit("ExifTool is missing.")
    with manifest.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if args.limit > 0:
        rows = rows[:args.limit]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    output_root = root / "Repaired_Review" / stamp
    output_root.mkdir(parents=True, exist_ok=False)
    report = output_root / "Repair_Report.csv"
    passed = failed = 0
    with ExifToolHelper(executable=str(EXIF), common_args=[]) as et, report.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["android_path", "original_path", "candidate", "date", "date_source", "status"])
        for index, row in enumerate(rows, 1):
            try:
                output, date, source, status = repair_one(row, root, output_root, et, ffmpeg, ffprobe)
                passed += 1
            except Exception as exc:
                output = date = source = ""
                status = "ERROR: " + str(exc)
                failed += 1
            writer.writerow([row["android_path"], row["original_path"], output, date, source, status])
            stream.flush()
            print(f"{index}/{len(rows)} | Passed: {passed} | Needs review: {failed}", flush=True)
    print(f"Report: {report}")
    print("Originals and existing iPhone_Ready files were not overwritten.")

if __name__ == "__main__":
    main()
