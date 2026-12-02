"""Read-only Android inventory and transfer primitives."""
import re
import shlex
import tempfile
from pathlib import Path, PurePosixPath


def chunks(items, count=48, budget=6500):
    batch, length = [], 0
    for item in items:
        cost = len(str(item).encode("utf-8")) + 16
        if batch and (len(batch) >= count or length + cost > budget):
            yield batch
            batch, length = [], 0
        batch.append(item)
        length += cost
    if batch:
        yield batch


def remote_stats(adb, serial, paths):
    def read(batch):
        cmd = "stat -c '%s %Y' " + " ".join(map(shlex.quote, batch))
        lines = adb(serial, "shell", cmd, timeout=180).decode().splitlines()
        if len(lines) != len(batch):
            raise ValueError("Unexpected stat count")
        return {p: tuple(map(int, line.split())) for p, line in zip(batch, lines)}
    result = {}
    for batch in chunks(paths):
        try:
            result.update(read(batch))
        except Exception:
            for path in batch:
                try:
                    result.update(read([path]))
                except Exception:
                    result[path] = None
    return result


def remote_hashes(adb, serial, paths):
    def read(batch):
        # Print only digests, in argument order, to avoid filename parsing.
        cmd = "sha256sum " + " ".join(map(shlex.quote, batch))
        lines = adb(serial, "shell", cmd, timeout=1200).decode().splitlines()
        hashes = [line[:64].lower() for line in lines]
        if len(hashes) != len(batch) or any(not re.fullmatch(r"[a-f0-9]{64}", h) for h in hashes):
            raise ValueError("Unexpected SHA-256 output")
        return dict(zip(batch, hashes))
    try:
        return read(paths)
    except Exception:
        result = {}
        for path in paths:
            try:
                result.update(read([path]))
            except Exception:
                result[path] = None
        return result


def pull_batch(adb, serial, paths, staging):
    """Fast multi-file pull, with individual fallback for Windows-incompatible names."""
    result = {}
    if not paths:
        return result
    staging = Path(staging)
    names = [PurePosixPath(p).name for p in paths]
    safe = all(
        not re.search(r'[<>:"/\\|?*\x00-\x1f]', n)
        and not n.endswith((" ", "."))
        and len(n) < 150
        and not re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", n.split(".")[0])
        for n in names
    ) and len(set(n.casefold() for n in names)) == len(names)
    if safe:
        folder = staging / "batch"
        folder.mkdir()
        try:
            adb(serial, "pull", "-a", *paths, str(folder), timeout=3600)
        except Exception:
            pass
        for path, name in zip(paths, names):
            local = folder / name
            if local.is_file():
                result[path] = local
    for index, path in enumerate(paths):
        if path in result:
            continue
        local = staging / ("single_" + str(index))
        try:
            adb(serial, "pull", "-a", path, str(local), timeout=3600)
            if local.is_file():
                result[path] = local
        except Exception:
            pass
    return result


def gib(size):
    return f"{size / 1024**3:,.2f} GiB"


def category(folder):
    lower = folder.casefold()
    if "whatsapp" in lower:
        return "WhatsApp"
    if "snapchat" in lower:
        return "Snapchat"
    if "tumblr" in lower:
        return "Tumblr"
    if "instagram" in lower:
        return "Instagram"
    if "screenshot" in lower or "screen recording" in lower:
        return "Screenshots and recordings"
    if lower == "dcim/camera" or "expert raw" in lower:
        return "Camera"
    if lower.startswith("download"):
        return "Downloads"
    return "Other albums"
