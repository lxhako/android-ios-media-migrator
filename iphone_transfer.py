"""LocalSend v2 sender. Acknowledgement is not proof of Photos import."""
import argparse
import hashlib
import http.client
import ipaddress
import json
import mimetypes
import sqlite3
import ssl
import time
import uuid
import threading
import re
import subprocess
import shutil
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlencode
from datetime import datetime, timezone, timedelta
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".mp4", ".mov", ".m4v"}
INFO = {"alias":"Android Media Migrator","version":"2.0","deviceModel":"Windows","deviceType":"desktop","fingerprint":uuid.uuid4().hex,"port":53317,"protocol":"https","download":False}

def client_identity():
    directory = Path(__file__).parent / "exports" / "Samsung_Media" / ".localsend_identity"
    directory.mkdir(parents=True, exist_ok=True)
    cert_path = directory / "cert.pem"
    key_path = directory / "key.pem"
    if not cert_path.exists() and not key_path.exists():
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "LocalSend User")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(days=1))
                .not_valid_after(now + timedelta(days=3650))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
                .sign(key, hashes.SHA256()))
        with key_path.open("xb") as stream:
            stream.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        with cert_path.open("xb") as stream:
            stream.write(cert.public_bytes(serialization.Encoding.PEM))
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    INFO["fingerprint"] = cert.fingerprint(hashes.SHA256()).hex().upper()
    return cert_path, key_path

def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

class PreUploadConnectionError(RuntimeError):
    """Connection failed before any HTTP request was sent."""

def request(ip, port, endpoint, payload=None, file=None, fingerprint=None, connection=None):
    ctx = TLS_CONTEXT
    # Retrying the handshake is safe: no HTTP request or media bytes sent yet.
    for attempt in range(4):
        conn = connection if connection is not None else http.client.HTTPSConnection(ip, port, timeout=180, context=ctx)
        try:
            if conn.sock is None:
                conn.connect()
            break
        except (OSError, ssl.SSLError) as exc:
            conn.close()
            if isinstance(exc, ssl.SSLCertVerificationError) or attempt == 3:
                raise PreUploadConnectionError(str(exc)) from exc
            print(f"Connection handshake retry {attempt+1}/3", flush=True)
            time.sleep(1.5 * (2 ** attempt))
    try:
        actual = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
        if fingerprint and actual != fingerprint:
            raise RuntimeError("Receiver certificate changed")
        if file is not None:
            with file.open("rb") as stream:
                conn.request("POST", endpoint, body=stream, headers={"Content-Type":"application/octet-stream","Content-Length":str(file.stat().st_size)})
                response = conn.getresponse()
                body = response.read()
        else:
            body = json.dumps(payload or {}).encode()
            conn.request("POST", endpoint, body=body, headers={"Content-Type":"application/json"})
            response = conn.getresponse()
            body = response.read()
        if not 200 <= response.status < 300:
            raise RuntimeError(f"HTTP {response.status}: {body[:300]!r}")
        return json.loads(body) if body else {}, actual
    except BaseException:
        conn.close()
        raise
    finally:
        if connection is None:
            conn.close()

def chronological_files(files, root, exiftool):
    executable = exiftool or shutil.which("exiftool") or str(Path(__file__).parent / "tools/exiftool/exiftool.exe")
    print("Reading capture dates for all photos and videos...", flush=True)
    command = [executable, "-j", "-r", "-DateTimeOriginal", "-CreateDate", "-MediaCreateDate", "-TrackCreateDate", "-CreationDate"]
    for ext in sorted(EXT):
        command.extend(["-ext", ext.lstrip(".")])
    command.append(str(root))
    result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
    if result.returncode not in (0, 1) or not result.stdout.strip():
        raise RuntimeError("ExifTool scan failed: " + result.stderr[-1000:])
    if result.stderr.strip():
        print("ExifTool diagnostics:", result.stderr[-2000:], flush=True)
    records = {str(Path(row["SourceFile"]).resolve()).casefold(): row for row in json.loads(result.stdout)}
    entries = []
    fallback = 0
    for path in files:
        row = records.get(str(path.resolve()).casefold(), {})
        date = None
        source = "mtime fallback"
        for tag in ("DateTimeOriginal", "CreationDate", "CreateDate", "MediaCreateDate", "TrackCreateDate"):
            match = re.match(r"^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})", str(row.get(tag, "")))
            if match:
                try:
                    candidate = datetime(*map(int, match.groups()))
                    if 1900 <= candidate.year <= datetime.now().year:
                        date, source = candidate, tag
                        break
                except ValueError:
                    pass
        if date is None:
            date = datetime.fromtimestamp(path.stat().st_mtime)
            fallback += 1
        entries.append((date, path, source))
    entries.sort(key=lambda x: (x[0], str(x[1]).casefold(), str(x[1])))
    print(f"Chronological queue: {len(entries):,} files; {fallback:,} filesystem-date fallbacks.", flush=True)
    if entries:
        print(f"Date range: {entries[0][0]} to {entries[-1][0]}", flush=True)
    return entries

def yearly_sample(files, root, exiftool, end_year):
    images = [p for p in files if p.suffix.lower() not in {".mp4", ".mov", ".m4v"}]
    if not images:
        return []
    executable = exiftool or shutil.which("exiftool") or str(Path(__file__).parent / "tools/exiftool/exiftool.exe")
    print("Reading capture dates for yearly photo sample...", flush=True)
    command = [executable, "-j", "-r", "-DateTimeOriginal", "-CreateDate"]
    for ext in sorted(EXT - {".mp4", ".mov", ".m4v"}):
        command.extend(["-ext", ext.lstrip(".")])
    command.append(str(root))
    result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
    if result.returncode not in (0, 1) or not result.stdout.strip():
        raise RuntimeError("ExifTool scan failed: " + result.stderr[-1000:])
    if result.stderr.strip():
        print("ExifTool diagnostics:", result.stderr[-1000:], flush=True)
    records = {str(Path(row["SourceFile"]).resolve()).casefold(): row for row in json.loads(result.stdout)}
    groups = defaultdict(list)
    for path in images:
        row = records.get(str(path.resolve()).casefold(), {})
        date = None
        source = "mtime fallback"
        for tag in ("DateTimeOriginal", "CreateDate"):
            match = re.match(r"^(\d{4}):(\d{2}):(\d{2}) (\d{2}):(\d{2}):(\d{2})", str(row.get(tag, "")))
            if match:
                try:
                    date = datetime(*map(int, match.groups()))
                    source = tag
                    break
                except ValueError:
                    pass
        if date is None:
            date = datetime.fromtimestamp(path.stat().st_mtime)
        if 1900 <= date.year <= end_year:
            groups[date.year].append((date, path, source))
    selected = []
    for year, entries in sorted(groups.items()):
        entries.sort(key=lambda x: (x[0], str(x[1])))
        first = entries[0]
        selected.append(first)
        first_hash = digest(first[1])
        for candidate in reversed(entries[1:]):
            if digest(candidate[1]) != first_hash:
                selected.append(candidate)
                break
    selected.sort(key=lambda x: (x[0], str(x[1])))
    print("Yearly sample (oldest first; dates with fallback marked):", flush=True)
    for date, path, source in selected:
        print(f"{date.isoformat(' ')} | {source} | {path.relative_to(root)}", flush=True)
    print(f"Selected {len(selected)} photos from {len(groups)} years.", flush=True)
    return [path for date, path, source in selected]

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=Path(__file__).parent / "exports/Samsung_Media/iPhone_Ready")
    p.add_argument("--ip", required=True)
    p.add_argument("--chronological", action="store_true", help="Full oldest-first sequential import")
    p.add_argument("--target-hours", type=float, default=3.0, help="Advisory time target for chronological import")
    p.add_argument("--yearly-test", action="store_true", help="Select up to two distinct photos per available year")
    p.add_argument("--end-year", type=int, default=2026)
    p.add_argument("--exiftool")
    p.add_argument("--session", default="default", help="Separate transfer history; use a new name only for a fresh import")
    p.add_argument("--port", type=int, default=53317)
    p.add_argument("--batch", type=int, default=100)
    p.add_argument("--limit", type=int, default=10, help="0 means entire selection")
    p.add_argument("--exclude-whatsapp", action="store_true")
    p.add_argument("--exclude-folder", action="append", default=[], help="Exclude any matching directory name")
    p.add_argument("--deduplicate", action="store_true")
    p.add_argument("--pin")
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--yes", action="store_true", help="Skip prompts only with pinned receiver certificate")
    p.add_argument("--receiver-fingerprint")
    args = p.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", args.session):
        p.error("Invalid session name")
    if args.chronological:
        if args.yearly_test or args.session == "default":
            p.error("Chronological mode requires a separate --session and cannot be combined with --yearly-test")
        if args.exclude_whatsapp or args.exclude_folder or args.deduplicate:
            p.error("Chronological full import includes every supported file")
        if args.target_hours <= 0:
            p.error("Target hours must be positive")
        args.workers = 1
        args.limit = 0
    if args.yearly_test:
        if args.session == "default":
            p.error("Yearly test requires a separate --session name")
        if args.exclude_whatsapp or args.exclude_folder:
            p.error("Yearly test includes all folders")
        args.workers = 1
        args.batch = 1
        args.limit = 0
    address = ipaddress.ip_address(args.ip)
    if address.version != 4 or not address.is_private or address.is_loopback or address.is_link_local:
        p.error("Use your iPhone private IPv4 address on your trusted LAN")
    if not 1 <= args.batch <= 500 or args.limit < 0:
        p.error("Invalid batch or limit")
    if not 1 <= args.workers <= 8:
        p.error("Workers must be between 1 and 8")
    if args.yes and not args.receiver_fingerprint:
        p.error("--yes requires --receiver-fingerprint")
    global TLS_CONTEXT
    cert_path, key_path = client_identity()
    TLS_CONTEXT = ssl._create_unverified_context()
    TLS_CONTEXT.load_cert_chain(str(cert_path), str(key_path))
    root = args.root.resolve(strict=True)
    if not root.is_dir():
        p.error("Root must be a directory")
    excluded = {x.casefold() for x in args.exclude_folder}
    if args.exclude_whatsapp:
        excluded.update({"whatsapp","com.whatsapp","com.whatsapp.w4b"})
    files = []
    unsupported = []
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix.lower() not in EXT or not path.stat().st_size:
            if args.chronological:
                unsupported.append(path)
            continue
        if not path.resolve().is_relative_to(root):
            continue
        parts = path.relative_to(root).parts[:-1]
        if any(x.casefold() in excluded for x in parts):
            continue
        if args.exclude_whatsapp and any("whatsapp" in x.casefold() for x in parts):
            continue
        if path.stat().st_size:
            files.append(path)
    files.sort()
    if args.yearly_test:
        files = yearly_sample(files, root, args.exiftool, args.end_year)
    if args.chronological:
        entries = chronological_files(files, root, args.exiftool)
        files = [path for date, path, source in entries]
        import csv
        report = Path(__file__).parent / "exports/Samsung_Media" / f"chronological_{args.session}.csv"
        with report.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.writer(stream)
            writer.writerow(["capture_date", "date_source", "relative_path"])
            for date, path, source in entries:
                writer.writerow([date.isoformat(" "), source, str(path.relative_to(root))])
        skipped = report.with_name(report.stem + "_unsupported.csv")
        with skipped.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.writer(stream)
            writer.writerow(["relative_path", "reason"])
            for path in unsupported:
                writer.writerow([str(path.relative_to(root)), "unsupported extension or empty file"])
        print(f"Queue report: {report}; unsupported/empty: {len(unsupported):,}; report: {skipped}", flush=True)
    print(f"Found {len(files):,} supported files; {sum(x.stat().st_size for x in files)/1024**3:.2f} GiB")
    base = "/api/localsend/v2/"
    client_identity()
    receiver, fp = request(args.ip,args.port,base+"register",INFO,fingerprint=args.receiver_fingerprint.lower() if args.receiver_fingerprint else None)
    advertised = str(receiver.get("fingerprint") or "").lower()
    if advertised and advertised != fp:
        raise RuntimeError("Receiver fingerprint does not match TLS certificate")
    print("Receiver:", receiver.get("alias"), receiver.get("deviceModel"), "certificate:", fp)
    if receiver.get("deviceType") != "mobile":
        raise SystemExit("Expected a mobile receiver")
    if not args.yes and input("Confirm this is your iPhone on your trusted network (yes): ").strip().lower() != "yes":
        return
    db_name = "iphone_transfer.sqlite3" if args.session == "default" else f"iphone_transfer_{args.session}.sqlite3"
    db = sqlite3.connect(Path(__file__).parent / "exports/Samsung_Media" / db_name)
    db.execute("CREATE TABLE IF NOT EXISTS transfers (receiver TEXT, path TEXT, digest TEXT, status TEXT, updated TEXT, PRIMARY KEY(receiver,path,digest))")
    db.commit()
    if args.chronological:
        receivers = db.execute("SELECT DISTINCT receiver FROM transfers").fetchall()
        if any(row[0] != fp for row in receivers):
            db.close()
            raise SystemExit("Receiver certificate differs from saved session. Verify receiver before proceeding; do not start a new session blindly.")
    pending = []
    seen = set()
    for index, path in enumerate(files, 1):
        h = digest(path)
        if index % 1000 == 0:
            print(f"Indexed {index:,}/{len(files):,}", flush=True)
        key = str(path.resolve())
        old = db.execute("SELECT status FROM transfers WHERE receiver=? AND path=? AND digest=?", (fp,key,h)).fetchone()
        if old:
            if (args.yearly_test or args.chronological) and old[0] == "uncertain":
                db.close()
                raise SystemExit("Uncertain previous upload. Check Photos and reconcile the existing session before resuming. Do not start a fresh session.")
            continue
        if args.deduplicate:
            if h in seen or db.execute("SELECT 1 FROM transfers WHERE receiver=? AND digest=? AND status='acknowledged'",(fp,h)).fetchone():
                continue
            seen.add(h)
        pending.append((path,h))
        if args.limit and len(pending) >= args.limit:
            break
    print(f"Selected {len(pending):,} pending files. GIFs and unsupported formats excluded.")
    print("Previously acknowledged uploads are skipped. Manual LocalSend imports are not tracked.")
    if not (args.chronological or args.yearly_test):
        print("Uncertain uploads are skipped in legacy mode.")
    if not pending or (not args.yes and input("Type SEND to begin: ").strip() != "SEND"):
        db.close()
        return
    def mark(path,h,status):
        db.execute("INSERT OR REPLACE INTO transfers VALUES(?,?,?,?,?)",(fp,str(path.resolve()),h,status,datetime.now(timezone.utc).isoformat()))
        db.commit()
    count = 0
    transferred = 0
    started = time.monotonic()
    total_bytes = sum(path.stat().st_size for path,h in pending)
    print(f"Uploading with {args.workers} worker(s)", flush=True)
    upload_connection = None
    stop_requested = threading.Event()
    if args.chronological:
        def keyboard_control():
            import msvcrt
            while not stop_requested.is_set():
                if msvcrt.kbhit():
                    key = msvcrt.getwch().lower()
                    if key == "p":
                        stop_requested.set()
                        print("\nPause requested. Finishing current upload and saving progress.", flush=True)
                        return
                time.sleep(0.1)
        import os
        if os.name == "nt":
            print("Press P to pause safely and exit. Resume by running the same command.", flush=True)
            threading.Thread(target=keyboard_control, daemon=True).start()
    try:
        for i in range(0,len(pending),args.batch):
            if stop_requested.is_set():
                break
            batch = {uuid.uuid4().hex: item for item in pending[i:i+args.batch]}
            metadata = {}
            for fid,(path,h) in batch.items():
                stat = path.stat()
                metadata[fid] = {"id":fid,"fileName":path.name,"size":stat.st_size,"fileType":mimetypes.guess_type(path.name)[0] or {".heic":"image/heic",".heif":"image/heif"}.get(path.suffix.lower(),"application/octet-stream"),"sha256":h,"metadata":{"modified":datetime.fromtimestamp(stat.st_mtime,timezone.utc).isoformat()}}
            endpoint = base+"prepare-upload"
            if args.pin:
                endpoint += "?"+urlencode({"pin":args.pin})
            reply,_ = request(args.ip,args.port,endpoint,{"info":INFO,"files":metadata},fingerprint=fp)
            session = reply.get("sessionId")
            tokens = reply.get("files",{})
            if not session or set(tokens)!=set(batch):
                if session:
                    request(args.ip,args.port,base+"cancel?"+urlencode({"sessionId":session}),fingerprint=fp)
                raise RuntimeError("Batch not fully accepted; stopped without sending this batch")
            try:
                if args.chronological:
                    upload_connection = http.client.HTTPSConnection(args.ip, args.port, timeout=180, context=TLS_CONTEXT)
                    try:
                        for fid, (path, h) in batch.items():
                            if stop_requested.is_set():
                                break
                            if digest(path) != h:
                                raise RuntimeError("Source changed during scan")
                            mark(path, h, "uncertain")
                            try:
                                request(args.ip, args.port, base+"upload?"+urlencode({"sessionId":session,"fileId":fid,"token":tokens[fid]}), file=path, fingerprint=fp, connection=upload_connection)
                            except PreUploadConnectionError:
                                db.execute("DELETE FROM transfers WHERE receiver=? AND path=? AND digest=? AND status='uncertain'", (fp,str(path.resolve()),h))
                                db.commit()
                                raise
                            mark(path, h, "acknowledged")
                            count += 1
                            transferred += path.stat().st_size
                            elapsed = max(time.monotonic()-started, .001)
                            rate = transferred / elapsed
                            fps = count / elapsed
                            eta = max((total_bytes-transferred)/max(rate,1), (len(pending)-count)/max(fps,.001))
                            print(f"{count}/{len(pending)} | {rate/1e6:.2f} MB/s | {fps:.2f} files/s | ETA {eta/60:.1f} min | {path.name}", flush=True)
                            if count % 250 == 0:
                                projected = (elapsed + eta)/3600
                                print(f"Projected transfer duration: {projected:.2f} h (target {args.target_hours:.2f} h; {'above target' if projected > args.target_hours else 'within target'}; estimate varies with file sizes)", flush=True)
                    finally:
                        upload_connection.close()
                    if stop_requested.is_set():
                        try:
                            request(args.ip,args.port,base+"cancel?"+urlencode({"sessionId":session}),fingerprint=fp)
                        except Exception as exc:
                            print(f"Session cancellation not confirmed: {exc}. Check LocalSend before resuming.", flush=True)
                        break
                    continue
                # The main thread alone writes SQLite. Reserve only actively scheduled files.
                def upload(fid, path, h):
                    if digest(path) != h:
                        raise RuntimeError("Source changed during scan")
                    request(args.ip,args.port,base+"upload?"+urlencode({"sessionId":session,"fileId":fid,"token":tokens[fid]}),file=path,fingerprint=fp)
                    return path.stat().st_size
                from concurrent.futures import wait, FIRST_COMPLETED
                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    items = iter(batch.items())
                    active = {}
                    error = None
                    def schedule():
                        try:
                            fid,(path,h) = next(items)
                        except StopIteration:
                            return
                        mark(path,h,"uncertain")
                        active[pool.submit(upload,fid,path,h)] = (path,h)
                    for _ in range(args.workers):
                        schedule()
                    while active:
                        done,_ = wait(active,return_when=FIRST_COMPLETED)
                        for future in done:
                            path,h = active.pop(future)
                            try:
                                size = future.result()
                            except Exception as exc:
                                error = exc
                                if isinstance(exc, PreUploadConnectionError):
                                    db.execute("DELETE FROM transfers WHERE receiver=? AND path=? AND digest=? AND status='uncertain'", (fp,str(path.resolve()),h))
                                    db.commit()
                                    print(f"Not sent; eligible next run: {path.name}: {exc}",flush=True)
                                else:
                                    print(f"Uncertain: {path.name}: {exc}",flush=True)
                                continue
                            mark(path,h,"acknowledged")
                            count += 1
                            transferred += size
                            rate = transferred/max(time.monotonic()-started,.001)/1024**2
                            eta = (total_bytes-transferred)/max(rate*1024**2,1)/60
                            print(f"{count}/{len(pending)} | {rate:.2f} MiB/s | ETA {eta:.1f} min | {path.name}",flush=True)
                        if error is None:
                            while len(active) < args.workers:
                                before = len(active)
                                schedule()
                                if len(active)==before:
                                    break
                    if error is not None:
                        raise error
            except BaseException:
                try:
                    request(args.ip,args.port,base+"cancel?"+urlencode({"sessionId":session}),fingerprint=fp)
                except Exception:
                    pass
                raise
            time.sleep(2 if args.yearly_test else 1)
    finally:
        if stop_requested.is_set():
            print(f"Paused safely at an upload boundary. {len(pending)-count:,} files remain in this run. Use the same session name to resume.", flush=True)
        print(f"Acknowledged {count} files this run. Verify in Apple Photos.")
        db.close()

if __name__ == "__main__":
    main()
