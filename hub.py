"""Optional InkyDocker registration. A standalone Pi never contacts a hub."""

import hashlib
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


def start_registration(get_info):
    try:
        config = read_config()
    except (OSError, UnicodeError):
        log.warning("Cannot read InkyDocker configuration")
        return
    if not config.get("INKY_HUB_URL") or not config.get("INKY_PAIRING_TOKEN"):
        return

    def heartbeat():
        while True:
            try:
                status = announce(config, get_info())
                if status not in (200, 201, 202):
                    log.warning("InkyDocker registration returned HTTP %s", status)
            except (OSError, ValueError, http.client.HTTPException) as exc:
                log.warning("InkyDocker registration failed (%s)", type(exc).__name__)
            time.sleep(300)

    Thread(target=heartbeat, daemon=True, name="inky-hub").start()
