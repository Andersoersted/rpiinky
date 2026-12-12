"""Root-only, signed release installer and service watchdog. No application web routes."""
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import urlsplit

ROOT = Path("/opt/rpiinky")
STATE = Path("/var/lib/rpiinky")
CONFIG = Path("/etc/rpiinky")
UNITS = Path("/etc/systemd/system")
SHA = re.compile("[0-9a-f]{64}")


def run(*args, timeout=120):
    subprocess.run([str(x) for x in args], check=True, timeout=timeout)


def atomic(path, data, mode=0o600, owner=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        os.fchmod(f.fileno(), mode)
        if owner:
            os.fchown(f.fileno(), *owner)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    syncdir(path.parent)


def syncdir(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def architecture():
    # A 32-bit OS can have a 64-bit kernel. Select the userspace ABI.
    arch = subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip()
    if arch not in {"arm64", "armhf"}:
        raise ValueError(f"Unsupported Pi OS architecture {arch}")
    return arch


def fetch(hub, name, path, limit):
    url = urlsplit(hub)
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or url.query or url.fragment or not re.fullmatch(r"[a-zA-Z0-9._-]+", name)):
        raise ValueError("Invalid release origin or filename")
    run("curl", "--fail", "--silent", "--show-error", "--max-time", "180", "--retry", "2",
        "--max-filesize", str(limit), "--output", path, "--", f"{hub}/device/v1/release/{name}", timeout=600)
    if not 0 < path.stat().st_size <= limit:
        raise ValueError("Release download has invalid size")


def verify(manifest, signature, key, revision):
    if not SHA.fullmatch(revision) or sha(manifest) != revision:
        raise ValueError("Release manifest digest mismatch")
    run("openssl", "pkeyutl", "-verify", "-pubin", "-inkey", key, "-rawin", "-in", manifest,
        "-sigfile", signature)
    data = json.loads(manifest.read_bytes())
    if data["protocol"] != 1 or data["worker"] != 1:
        raise ValueError("Unsupported release")
    return data


def unpack(archive, target, digest):
    if sha(archive) != digest:
        raise ValueError("Invalid bundle digest")
    with tarfile.open(archive, "r:gz") as tar:
        seen = set()
        for item in tar:
            if (not item.isfile() or item.name in seen or not re.fullmatch(
                r"bin/rpiinky|wheels/[a-zA-Z0-9._-]+\.whl|display_worker\.py|requirements\.txt|sync_dependencies\.py",
                item.name)):
                raise ValueError("Unexpected release member")
            seen.add(item.name)
            path = target / item.name
            path.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(item) as src, path.open("xb") as out:
                shutil.copyfileobj(src, out)
            path.chmod(0o755 if item.name == "bin/rpiinky" else 0o644)


def stage(hub, revision, key):
    if not SHA.fullmatch(revision):
        raise ValueError("Invalid release ID")
    arch = architecture()
    releases = ROOT / "releases"
    releases.mkdir(exist_ok=True)
    dest = releases / revision
    if (ROOT / "current").resolve() == dest:
        return dest
    if shutil.disk_usage(ROOT).free < 128 * 1024**2:
        raise RuntimeError("Need at least 128 MiB of free space")
    with tempfile.TemporaryDirectory(dir=ROOT) as work:
        manifest = Path(work) / "manifest"
        signature = Path(work) / "signature"
        archive = Path(work) / "bundle"
        fetch(hub, "manifest.json", manifest, 16384)
        fetch(hub, "manifest.sig", signature, 256)
        data = verify(manifest, signature, key, revision)
        fetch(hub, f"rpiinky-{arch}.tar.gz", archive, 32 * 1024**2)
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(mode=0o755)
        unpack(archive, dest, data["archives"][arch])
        if sha(dest / "bin/rpiinky") != data["binaries"][arch]:
            raise ValueError("Wrong binary")
        run(dest / "bin/rpiinky", "--version")
        run("/usr/bin/python3", "-I", dest / "sync_dependencies.py", timeout=600)
        atomic(dest / "release.env", f"INKY_REVISION={revision}\n".encode(), 0o644)
    return dest


def switch(dest):
    if not SHA.fullmatch(dest.name) or dest.parent != ROOT / "releases" or not dest.is_dir():
        raise ValueError("Invalid release directory")
    link = ROOT / ".next"
    link.unlink(missing_ok=True)
    link.symlink_to(dest, target_is_directory=True)
    os.replace(link, ROOT / "current")
    syncdir(ROOT)


def health(revision):
    for _ in range(60):
        conn = http.client.HTTPConnection("127.0.0.1", 80, timeout=2)
        try:
            conn.request("GET", "/health")
            status = json.loads(conn.getresponse().read(4096))
            if status["revision"] == revision and status["worker"] and status["ready"] and status["resolution"]:
                return True
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        time.sleep(2)
    return False


def report(result):
    user = pwd.getpwnam("rpiinky")
    atomic(STATE / "maintenance.result", (result + "\n").encode(), owner=(user.pw_uid, user.pw_gid))


def recover():
    pending = ROOT / "previous"
    if pending.exists():
        switch(ROOT / "releases" / pending.read_text().strip())
        pending.unlink()
        syncdir(ROOT)
        report("error")


def activate(dest):
    previous = (ROOT / "current").resolve()
    if dest == previous:
        report("success")
        return
    run("systemctl", "stop", "rpiinky.service")
    try:
        atomic(ROOT / "previous", previous.name.encode())
        switch(dest)
        run("systemctl", "start", "rpiinky.service")
        if not health(dest.name):
            raise RuntimeError("Worker or panel did not become ready")
        (ROOT / "previous").unlink()
        syncdir(ROOT)
    except Exception:
        run("systemctl", "stop", "rpiinky.service")
        recover()
        run("systemctl", "start", "rpiinky.service")
        raise
    report("success")
    for path in (ROOT / "releases").iterdir():
        if path not in (dest, previous) and SHA.fullmatch(path.name) and path.is_dir():
            shutil.rmtree(path, ignore_errors=True)


def maintenance():
    request = STATE / "maintenance.request"
    try:
        fd = os.open(request, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Invalid request")
            command = stream.read(128).decode("ascii").strip()
        request.unlink()
        hub = (CONFIG / "hub").read_text().strip()
        if not hub.startswith("https://"):
            raise ValueError("Remote maintenance requires HTTPS")
        if command == "reboot":
            report("success")
            run("systemctl", "reboot")
        elif re.fullmatch("update [0-9a-f]{64}", command):
            activate(stage(hub, command.split()[1], CONFIG / "release.pem"))
        else:
            raise ValueError("Invalid maintenance command")
    except Exception:
        request.unlink(missing_ok=True)
        report("error")
        raise


def install():
    hub = os.environ["INKY_HUB_URL"].rstrip("/")
    invitation = os.environ.get("INKY_PAIRING_TOKEN", "")
    if invitation and not re.fullmatch("pair_[a-zA-Z0-9_-]{43}", invitation):
        raise ValueError("Invalid invitation")
    if not re.fullmatch(r"https?://[^\s'\\\"$#]+", hub):
        raise ValueError("Invalid hub URL")
    if hub.startswith("http:") and os.environ.get("INKY_INSECURE_LAN") != "1":
        raise ValueError("HTTP needs explicit isolated LAN opt-in")
    os.umask(0o022)
    ROOT.mkdir(mode=0o755, parents=True, exist_ok=True)
    CONFIG.mkdir(mode=0o700, parents=True, exist_ok=True)
    revision = os.environ["INKY_MANIFEST"]
    with tempfile.TemporaryDirectory() as work:
        key = Path(work) / "release.pem"
        key.write_bytes(base64.b64decode(os.environ["INKY_PUBLIC_KEY"], validate=True))
        if (CONFIG / "release.pem").exists() and (CONFIG / "release.pem").read_bytes() != key.read_bytes():
            raise ValueError("A different release signing key is already installed")
        dest = stage(hub, revision, key)
        atomic(CONFIG / "release.pem", key.read_bytes())
    local = CONFIG / "local-token"
    if not invitation and not local.exists():
        atomic(local, secrets.token_urlsafe(32).encode())
    settings = ["INKY_MODE=" + ("managed" if invitation else "standalone"),
                f"INKY_HUB_URL={hub}", f"INKY_PAIRING_TOKEN={invitation}",
                f"INKY_INSECURE_LAN={int(hub.startswith('http:'))}"]
    if not invitation:
        settings.append(f"INKY_LOCAL_TOKEN={local.read_text().strip()}")
    atomic(CONFIG / "agent.env", ("\n".join(settings) + "\n").encode())
    atomic(CONFIG / "hub", hub.encode())
    atomic(ROOT / "manager.py", Path(__file__).read_bytes())
    switch(dest)
    for name, body in UNITS_TEXT.items():
        atomic(UNITS / name, body.encode(), 0o644)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "rpiinky.service", "rpiinky-maintenance.path")
    if not invitation:
        print("Standalone key stored in /etc/rpiinky/local-token (root only)")


UNITS_TEXT = {
    "rpiinky.service": """[Unit]
Description=Inky display
Wants=network-online.target rpiinky-recover.service
After=network-online.target rpiinky-recover.service

[Service]
User=rpiinky
Group=rpiinky
SupplementaryGroups=gpio spi i2c
StateDirectory=rpiinky
StateDirectoryMode=0700
WorkingDirectory=/opt/rpiinky/current
EnvironmentFile=/etc/rpiinky/agent.env
EnvironmentFile=/opt/rpiinky/current/release.env
Environment=OPENBLAS_NUM_THREADS=1
ExecStart=/opt/rpiinky/current/bin/rpiinky
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
UMask=0077
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
""",
    "rpiinky-recover.service": """[Unit]
Description=Restore last healthy Inky release on interrupted activation
Before=rpiinky.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/python3 -I /opt/rpiinky/manager.py recover
""",
    "rpiinky-maintenance.path": """[Unit]
Description=Watch for authorized Inky maintenance
After=rpiinky.service
[Path]
PathExists=/var/lib/rpiinky/maintenance.request
[Install]
WantedBy=multi-user.target
""",
    "rpiinky-maintenance.service": """[Unit]
Description=Apply signed Inky maintenance
OnFailure=rpiinky-watchdog.service
[Service]
Type=oneshot
TimeoutStartSec=35min
ExecStart=/usr/bin/python3 -I /opt/rpiinky/manager.py maintenance
""",
    "rpiinky-watchdog.service": """[Unit]
Description=Restore Inky after interrupted maintenance
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I /opt/rpiinky/manager.py recover
ExecStart=/usr/bin/systemctl start rpiinky.service
""",
}

if __name__ == "__main__":
    {"install": install, "maintenance": maintenance, "recover": recover}[sys.argv[1]]()
