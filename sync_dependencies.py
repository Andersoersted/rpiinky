"""Install the tested Pi dependencies in the application's virtual environment."""

import hashlib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import subprocess
import sys


REQUIREMENTS = Path(__file__).with_name("requirements.txt")


def sync_dependencies(*, force=False):
    if sys.prefix == sys.base_prefix:
        raise RuntimeError("Run with the rpiinky virtual environment's Python")
    if sys.version_info < (3, 11):
        raise RuntimeError("rpiinky requires Python 3.11 or newer (Raspberry Pi OS Bookworm or newer)")

    # Older installs use a Git-only updater. On first startup after a pull,
    # apply the new requirements once. Normal service restarts work offline.
    stamp = Path(sys.prefix) / ".rpiinky-requirements"
    digest = hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()
    try:
        if not force and stamp.read_text() == f"{digest} {version('inky')}":
            return
    except (FileNotFoundError, PackageNotFoundError):
        pass

    pip = [sys.executable, "-m", "pip", "--disable-pip-version-check"]
    subprocess.run([*pip, "install", "--upgrade", "-r", str(REQUIREMENTS)], check=True)
    subprocess.run([*pip, "check"], check=True)
    # Check the Linux native extensions before declaring the update successful.
    subprocess.run(
        [sys.executable, "-c", "import gpiod, spidev, smbus2, pillow_heif; from inky.auto import auto"],
        check=True,
    )
    installed = version("inky")
    stamp.write_text(f"{digest} {installed}")
    print(f"Installed Pimoroni Inky {installed}", flush=True)


if __name__ == "__main__":
    sync_dependencies(force=True)
