"""Install the exact driver wheels from an already verified local release."""
from pathlib import Path
import subprocess
import sys


def sync_dependencies(root):
    root = Path(root)
    if sys.version_info[:2] not in {(3, 11), (3, 13)}:
        raise RuntimeError("Use Raspberry Pi OS Bookworm or Trixie with its system Python")
    subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", str(root / "venv")], check=True)
    python = str(root / "venv/bin/python")
    subprocess.run([
        python, "-I", "-m", "pip", "--isolated", "install", "--no-index", "--only-binary=:all:",
        "--no-deps", "--ignore-installed", "--require-hashes", "--find-links", str(root / "wheels"),
        "-r", str(root / "requirements.txt"),
    ], check=True, timeout=360)
    subprocess.run([python, "-I", "-c",
        "import gpiod, gpiodevice, smbus2, spidev, numpy; from gpiod.line import Bias, Direction, Edge, Value; "
        "from inky.auto import auto; from PIL import Image, ImageOps; "
        "from importlib.metadata import version; assert version('inky') == '2.7.1'"], check=True, timeout=90)


if __name__ == "__main__":
    sync_dependencies(Path(__file__).resolve().parent)
