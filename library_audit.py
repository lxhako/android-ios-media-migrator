"""Read-only review of verified backups and export reports."""
import csv
import hashlib
from collections import defaultdict
from pathlib import Path
from datetime import datetime

COMMON = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".gif", ".tif", ".tiff", ".mp4", ".mov", ".m4v"}
REVIEW = {".webp", ".avif", ".bmp", ".dng", ".3gp", ".avi", ".mkv", ".webm", ".mts", ".mpg", ".mpeg"}

def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def confidence(source):
    source = source.lower()
    if "estimated" in source or "modification" in source:
        return "Estimated"
    if "day only" in source:
        return "Date only"
    if source.startswith("filename"):
        return "Filename"
    if ":" in source:
        return "Embedded"
    return "Unknown"

def history(root):
    root = Path(root)
    rows = []
    for path in sorted(root.glob("media_report_*.csv"), reverse=True):
        count = errors = warnings = 0
        try:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    count += 1
                    status = row.get("status", "")
                    errors += status.startswith("ERROR:")
                    warnings += "unsupported metadata format" in status
            rows.append((path.name, count, errors, warnings))
        except (OSError, UnicodeError, csv.Error):
            rows.append((path.name, 0, 0, 0))
    return rows

def latest_rows(root):
    result = {}
    for path in sorted(Path(root).glob("media_report_*.csv")):
        try:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    if row.get("android_path"):
                        result[row["android_path"]] = row
        except (OSError, UnicodeError, csv.Error):
            continue
    return result

def audit(root, cancelled=lambda: False, progress=lambda a,b: None):
    root = Path(root).resolve()
    originals = root / "originals"
    ready = root / "iPhone_Ready"
    records = latest_rows(root)
    groups = defaultdict(list)
    result = []
    paths = sorted(p for p in originals.rglob("*") if p.is_file())
    by_original = {}
    for row in records.values():
        if row.get("local_path"):
            by_original[str(Path(row["local_path"]).resolve())] = row
    for i, path in enumerate(paths, 1):
        if cancelled():
            raise InterruptedError("Audit stopped; no new reports published.")
        try:
            size = path.stat().st_size
            sha = digest(path)
            groups[(size, sha)].append(path)
            row = by_original.get(str(path.resolve()), {})
            prepared = row.get("prepared_path", "")
            candidate = Path(prepared).resolve() if prepared else ready / path.relative_to(originals)
            exists = candidate.is_relative_to(ready) and candidate.is_file()
            if not exists:
                candidate = ready / path.relative_to(originals)
                if candidate.is_file():
                    exists = True
                else:
                    for alt in sorted(candidate.parent.glob(candidate.name + ".*")):
                        if alt.is_file() and alt.suffix.lower() in COMMON | REVIEW:
                            candidate = alt
                            exists = True
                            break
            status = row.get("status", "")
            if not exists:
                classification = "Missing prepared copy"
            elif status.startswith("ERROR:"):
                classification = "Review export error"
            elif candidate.suffix.lower() in COMMON:
                classification = "Common format; import test required"
            else:
                classification = "Review format or codec"
            if "unsupported metadata format" in status:
                classification = "Review metadata support"
            if row.get("sha256") and row["sha256"] != sha:
                classification = "Original hash mismatch"
            result.append([str(path), str(candidate) if exists else "", size, sha,
                           classification, row.get("date", ""), confidence(row.get("date_source", "")),
                           row.get("date_source", ""), status])
        except OSError as exc:
            result.append([str(path), "", "", "", "Read error", "", "Unknown", "", str(exc)])
        if i % 25 == 0 or i == len(paths):
            progress(i, len(paths))
    duplicates = []
    for (size, sha), members in groups.items():
        if len(members) > 1:
            for index, path in enumerate(members):
                duplicates.append([sha, size, len(members), "Reference" if index == 0 else "Duplicate", str(path)])
    def publish(name, header, rows):
        output = root / name
        temp = output.with_suffix(".csv.partial")
        with temp.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(header)
            writer.writerows(rows)
        temp.replace(output)
    publish("Library_Audit.csv", ["original","prepared","bytes","sha256","compatibility","date","confidence","date_source","export_status"], result)
    publish("Exact_Duplicates.csv", ["sha256","bytes","group_size","role","original"], duplicates)
    return {"files":len(result), "groups":sum(len(v)>1 for v in groups.values()), "duplicates":sum(len(v)-1 for v in groups.values()), "review":sum(not r[4].startswith("Common format") for r in result), "duplicate_rows":duplicates, "audit_rows":result}
