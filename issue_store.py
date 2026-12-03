"""Archive problematic media without moving or deleting originals."""
import csv
import hashlib
import shutil
import tempfile
from pathlib import Path

def archive_issue(root, remote, original, expected_digest, sha256):
    root = Path(root).resolve()
    original = Path(original)
    if not expected_digest or not original.is_file():
        return ""
    if not original.resolve().is_relative_to((root / "originals").resolve()):
        return ""
    if sha256(original) != expected_digest:
        return ""
    folder = root / "Needs_Review" / "files"
    folder.mkdir(parents=True, exist_ok=True)
    if not folder.resolve().is_relative_to(root):
        raise RuntimeError("Unsafe issue archive directory")
    name = hashlib.sha256(remote.encode("utf-8")).hexdigest()[:24]
    suffix = original.suffix.lower()
    if not suffix.isascii() or not suffix[1:].isalnum() or len(suffix) > 10:
        suffix = ".bin"
    output = folder / (name + "_" + expected_digest[:16] + suffix)
    if not output.resolve().is_relative_to(folder.resolve()):
        raise RuntimeError("Unsafe issue archive path")
    if output.exists():
        if sha256(output) != expected_digest:
            raise RuntimeError("Existing issue archive differs; not overwritten")
        return str(output)
    with tempfile.TemporaryDirectory(prefix="issue_", dir=folder) as temp:
        staged = Path(temp) / "copy"
        shutil.copy2(original, staged)
        if sha256(staged) != expected_digest:
            raise RuntimeError("Issue archive verification failed")
        staged.replace(output)
    return str(output)

def append_issue(root, run_id, remote, original, reason, archived):
    folder = Path(root) / "Needs_Review"
    folder.mkdir(parents=True, exist_ok=True)
    if not folder.resolve().is_relative_to(Path(root).resolve()):
        raise RuntimeError("Unsafe issue manifest directory")
    manifest = folder / ("issues_" + run_id + ".csv")
    if not manifest.resolve().is_relative_to(folder.resolve()):
        raise RuntimeError("Unsafe issue manifest path")
    new = not manifest.exists()
    with manifest.open("a", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        if new:
            writer.writerow(["android_path", "original_path", "reason", "review_copy"])
        writer.writerow([remote, str(original), reason, archived])
