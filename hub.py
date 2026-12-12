"""Optional InkyDocker registration. A standalone Pi never contacts a hub."""

import base64
import hashlib
import secrets
import subprocess
import http.client
import json
import logging
from pathlib import Path
import tempfile
from threading import Thread
import time
from urllib.parse import urlsplit


CONFIG = Path("/etc/inky-node/config.env")
BOOT = (Path("/boot/firmware/inky-node.env"), Path("/boot/inky-node.env"))
log = logging.getLogger(__name__)
last_contact = 0
hub_url = ""
orientation = "landscape"


def read_config():
    # Keep bootfs data out of the shell and the service environment.
    for source in BOOT:
        if source.is_file():
            CONFIG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=CONFIG.parent, delete=False) as tmp:
                tmp.write(source.read_bytes())
            Path(tmp.name).replace(CONFIG)
            source.unlink()
            break
    if not CONFIG.exists():
        return {}
    values = {}
    for line in CONFIG.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.startswith("INKY_"):
            values[key] = value.strip()
    return values


def announce(config, info):
    url = urlsplit(config["INKY_HUB_URL"])
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.query or url.fragment:
        raise ValueError("Invalid hub URL")
    client = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = client(url.hostname, url.port, timeout=10)
    try:
        # Announce the interface that actually routes to the hub. A reverse proxy's
        # address is not necessarily the Pi's address. Never forward a token on redirect.
        conn.connect()
        address = conn.sock.getsockname()[0]
        body = {
            **info,
            "port": 80,
            "address": f"[{address}]" if ":" in address else address,
            "friendly_name": config.get("INKY_FRIENDLY_NAME"),
            "auto_adopt": config.get("INKY_AUTO_ADOPT", "true").lower() == "true",
        }
        machine_id = Path("/etc/machine-id")
        if machine_id.is_file():
            body["node_id"] = hashlib.sha256(b"rpiinky:" + machine_id.read_bytes()).hexdigest()[:32]
        conn.request(
            "POST", url.path.rstrip("/") + "/api/v1/devices/announce",
            body=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-Pairing-Token": config["INKY_PAIRING_TOKEN"]},
        )
        return conn.getresponse().status
    finally:
        conn.close()


def _key():
    """Create the permanent credential locally before exchanging the one-use key."""
    file = CONFIG.parent / "device.key"
    if not file.exists():
        with tempfile.NamedTemporaryFile(dir=file.parent, delete=False, mode="w") as tmp:
            tmp.write("dev_" + secrets.token_urlsafe(32))
        Path(tmp.name).replace(file)
    return file.read_text().strip()


def _exchange(config, token, body):
    url = urlsplit(config["INKY_HUB_URL"])
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.query or url.fragment:
        raise ValueError("Invalid hub URL")
    client = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = client(url.hostname, url.port, timeout=15)
    try:
        conn.connect()
        address = conn.sock.getsockname()[0]
        conn.request("POST", url.path.rstrip("/") + "/api/v1/pi/check-in",
                     body=json.dumps({**body, "address": address}).encode(),
                     headers={"Content-Type": "application/json", "X-Inky-Key": token})
        result = conn.getresponse()
        return result.status, json.loads(result.read(12_000_000)) if result.status == 200 else {}
    finally:
        conn.close()


def check_in(config, info, show):
    import pi_update

    token = config["INKY_PAIRING_TOKEN"]
    frame_file = pi_update.APP / ".last-frame"
    last = frame_file.read_text().strip() if frame_file.exists() else ""
    payload = {**info, "phase": "ready", "shown": last}
    key = _key()
    if token.startswith("pair_"):
        payload["device_hash"] = hashlib.sha256(key.encode()).hexdigest()
    if pi_update.FAILURE.exists():
        payload["failed_revision"] = pi_update.FAILURE.read_text().strip()
    status, reply = _exchange(config, token, payload)
    # A connection loss after a successful exchange must not strand the Pi.
    if status in (401, 409) and token.startswith("pair_"):
        if status == 409:
            # A reinstall must prove possession of both the old key and the new invitation.
            payload["resume"] = token
        status, reply = _exchange(config, key, payload)
    if status != 200:
        raise ValueError(f"Hub returned HTTP {status}")
    if token.startswith("pair_"):
        content = CONFIG.read_text().replace(f"INKY_PAIRING_TOKEN={token}", f"INKY_PAIRING_TOKEN={key}")
        with tempfile.NamedTemporaryFile(dir=CONFIG.parent, delete=False, mode="w") as tmp:
            tmp.write(content)
        Path(tmp.name).replace(CONFIG)
        config["INKY_PAIRING_TOKEN"] = key
    global last_contact
    last_contact = time.time()
    if reply.get("orientation") in ("portrait", "landscape"):
        global orientation
        orientation = reply["orientation"]
    frame = reply.get("frame")
    if frame and frame["id"] != last:
        show(base64.b64decode(frame["jpeg"], validate=True))
        frame_file.write_text(frame["id"])
    elif reply.get("reboot") and config["INKY_HUB_URL"].startswith("https://"):
        subprocess.run(["systemctl", "reboot"], check=True)
    elif reply.get("update"):
        pi_update.FAILURE.unlink(missing_ok=True)
        pi_update.request_update(reply["update"])


def report_startup(phase):
    try:
        config = read_config()
        if config.get("INKY_PAIRING_TOKEN", "").startswith("pair_"):
            _exchange(config, config["INKY_PAIRING_TOKEN"], {"phase": phase})
    except (ValueError, OSError, http.client.HTTPException):
        log.warning("Cannot send setup progress")


def start_registration(get_info, show):
    try:
        config = read_config()
    except (OSError, UnicodeError):
        log.warning("Cannot read InkyDocker configuration")
        return
    if not config.get("INKY_HUB_URL") or not config.get("INKY_PAIRING_TOKEN"):
        return

    global hub_url
    hub_url = config["INKY_HUB_URL"]
    managed = config["INKY_PAIRING_TOKEN"].startswith(("pair_", "dev_"))

    def heartbeat():
        while True:
            try:
                if managed:
                    check_in(config, get_info(), show)
                    status = 200
                else:
                    status = announce(config, get_info())
                if status not in (200, 201, 202):
                    log.warning("InkyDocker registration returned HTTP %s", status)
            except Exception as exc:
                log.warning("InkyDocker registration failed (%s)", type(exc).__name__)
            time.sleep(15 if managed else 300)

    Thread(target=heartbeat, daemon=True, name="inky-hub").start()
    return managed
