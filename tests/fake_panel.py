"""Local hardware substitute for integration tests. Never included in a release."""

import hashlib
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from display_worker import INDEXED_FORMAT, serve


def probe():
    if log := os.environ.get("INKY_FAKE_LOG"):
        with open(Path(log).with_name("probes"), "a") as out:
            print(os.getpid(), file=out)
    size = os.environ.get("INKY_FAKE_SIZE", "800x480")
    return {"indexed_format": INDEXED_FORMAT if os.environ.get("INKY_FAKE_INDEXED") == "1" else None,
            "model": "Simulated Inky", "controller": "fake", "colour": "six",
            "rotation": 0, "resolution": [int(i) for i in size.split("x")], "inky_version": "2.7.1"}


def show(image):
    mode_file = os.environ.get("INKY_FAKE_MODE_FILE")
    mode = Path(mode_file).read_text().strip() if mode_file else ""
    if mode == "crash":
        sys.exit(1)
    if mode == "timeout":
        time.sleep(600)
    if mode == "fail":
        raise RuntimeError("Simulated display failure")
    time.sleep(float(os.environ.get("INKY_FAKE_DELAY", "0")))
    log = os.environ.get("INKY_FAKE_LOG")
    if log:
        with open(log, "a") as out:
            print(hashlib.sha256(image.tobytes()).hexdigest(), file=out)


if __name__ == "__main__":
    serve(probe, show, sys.stdin.buffer, sys.stdout.buffer)
