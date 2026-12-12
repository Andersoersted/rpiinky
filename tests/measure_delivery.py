"""Loopback qualification of a disposable Docker hub and a real agent with simulated hardware.

Start the hub with AUTO_TAG_ON_UPLOAD=false. Pass its localhost URL, then
the command used to run a freshly built agent. For local TLS set SSL_CERT_FILE.
"""
from datetime import datetime, timezone
from io import BytesIO
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlparse

import httpx
from PIL import Image


def wait(fn, timeout=12):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        result = fn()
        if result:
            return result
        time.sleep(0.02)
    raise RuntimeError(f"Timed out checking {fn.__name__}")


def measure(client, hub, args, folder, trace):
    prepared = client.post("/api/v1/pi/setup", json={"name":"Test panel", "hub_url":hub, "method":"command"})
    prepared.raise_for_status()
    invitation = prepared.json()
    key = re.search("pair_[a-zA-Z0-9_-]{43}", invitation["command"])[0]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    panel = f"127.0.0.1:{port}"
    paints, mode = folder / "refreshes", folder / "mode"
    mode.touch()
    env = {k:v for k,v in os.environ.items() if not k.startswith("INKY_")}
    env.update(INKY_PYTHON=sys.executable, INKY_BIND=panel, INKY_MODE="managed", INKY_STATE_DIR=str(folder),
               INKY_WORKER=str(Path(__file__).with_name("fake_panel.py").resolve()),
               INKY_FAKE_LOG=str(paints), INKY_FAKE_MODE_FILE=str(mode), INKY_HUB_URL=hub,
               INKY_PAIRING_TOKEN=key, INKY_WORKER_MODE=args.worker,
               INKY_FAKE_INDEXED="1" if args.indexed else "0",
               INKY_REVISION=hashlib.sha256(client.get("/device/v1/release/manifest.json").content).hexdigest())
    proc = subprocess.Popen(args.command, env=env, stderr=trace)
    route = asset = None
    try:
        def ready():
            if proc.poll() is not None:
                raise RuntimeError(f"Agent exited with code {proc.returncode}")
            info = client.get("/api/v1/pi/setup/" + invitation["id"]).json()
            return info["device"] if info["phase"] == "ready" else None
        device = wait(ready, 30)
        route = f"/api/v1/devices/{device['id']}"
        def history():
            return client.get(route + "/history").json()["history"]

        def confirmed(identity, status):
            def done():
                rows = history()
                if not rows or rows[0]["delivery_id"] != identity or not rows[0]["completed_at"]:
                    return
                assert rows[0]["status"] == status, rows[0]
                return rows[0]
            return wait(done)

        sample = BytesIO()
        Image.new("RGB", (1024, 768), (25, 102, 127)).save(sample, "JPEG")
        result = client.post("/api/v1/content/upload", files={"file":("test.jpg",sample.getvalue(),"image/jpeg")})
        result.raise_for_status()
        item = result.json()["items"][0]
        asset = f"/api/v1/content/{item['id']}"
        timings = []
        for i in range(args.count):
            response = client.post(asset + "/send", json={"device_id":device["id"]})
            response.raise_for_status()
            row = confirmed(response.json()["history"]["delivery_id"], "success")
            timings.append(1000 * (datetime.fromisoformat(row["completed_at"]) -
                                   datetime.fromisoformat(row["sent_at"])).total_seconds())
        assert len(paints.read_text().splitlines()) == args.count
        preview = client.get(route + "/preview").content
        assert preview == httpx.get(f"http://{panel}/api/v1/preview").content
        with Image.open(BytesIO(preview)) as image:
            assert image.size == (800, 480)
            assert image.format == ("PNG" if args.indexed else "JPEG")
            if args.indexed:
                assert image.mode == "P" and image.getextrema()[1] <= 6
                assert set(paints.read_text().splitlines()) == {hashlib.sha256(image.tobytes()).hexdigest()}
        assert client.get(asset + "/preview", params={"device_id": device["id"]}).content == preview
        # A scheduled repeat advances history without touching the panel.
        job = client.post("/api/v1/schedules", json={"rule_type":"once","device_id":device["id"],
                          "next_run_at":datetime.now(timezone.utc).isoformat(),"content_id":item["id"]})
        job.raise_for_status()
        wait(lambda: history()[0]["status"] == "unchanged")
        mode.write_text("fail")
        failed = client.post(route + "/actions/test")
        failed.raise_for_status()
        wait(lambda: history()[0]["status"] == "error")
        assert client.get(route + "/preview").content == preview
        assert len(paints.read_text().splitlines()) == args.count
        print(json.dumps({"count":args.count, "worker":args.worker, "transport":urlparse(hub).scheme,
                          "indexed":args.indexed, "unchanged":1, "failed_preview_preserved":True,
                          "hub_queue_to_confirm_p95_ms":round(statistics.quantiles(timings,n=100,method="inclusive")[94],1),
                          "max_ms":round(max(timings),1)}))
    finally:
        proc.terminate()
        proc.wait(timeout=8)
        client.delete(route or "/api/v1/pi/setup/" + invitation["id"])
        if asset:
            client.delete(asset)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hub", default="http://127.0.0.1:18501")
    parser.add_argument("--device-hub", help="Separate loopback proxy for device routes")
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--indexed", action="store_true", help="Simulate an AC073TC1A with indexed frame support")
    parser.add_argument("--worker", default="warm", choices=["warm","idle","on-demand"])
    parser.add_argument("--trace", type=Path, required=True)
    parser.add_argument("command", nargs="+")
    options = parser.parse_args()
    device_hub = options.device_hub or options.hub
    if options.count < 2 or any(urlparse(url).hostname not in ("localhost", "127.0.0.1", "::1")
                                for url in (options.hub, device_hub)):
        parser.error("Use a disposable loopback hub and at least two samples")
    auth = None
    if os.getenv("INKY_DASHBOARD_USER"):
        auth = (os.environ["INKY_DASHBOARD_USER"], os.environ["INKY_DASHBOARD_PASSWORD"])
    with (tempfile.TemporaryDirectory() as work, options.trace.open("w") as stream,
          httpx.Client(base_url=options.hub, auth=auth, timeout=10) as http):
        measure(http, device_hub, options, Path(work), stream)
