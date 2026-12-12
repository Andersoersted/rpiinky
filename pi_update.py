"""Install a hub-selected descendant of this checkout from the official Pi repository."""

import http.client
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

APP = Path(__file__).resolve().parent
ORIGIN = "https://github.com/Andersoersted/rpiinky.git"
FAILURE = APP / ".update-failed"


def git(*args):
    return subprocess.check_output(["git", *args], cwd=APP, text=True, timeout=180).strip()


def revision():
    try:
        return git("rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError):
        return ""


def request_update(target):
    if not re.fullmatch("[0-9a-f]{40}", target) or target == revision():
        return
    subprocess.run(["systemd-run", "--collect", "--no-block", "--unit=rpiinky-upgrade",
                    "/usr/bin/python3", str(APP / "pi_update.py"), target], check=True, timeout=15)


def healthy(target):
    for _ in range(30):
        conn = http.client.HTTPConnection("127.0.0.1", 80, timeout=2)
        try:
            conn.request("GET", "/api/v1/info")
            if json.loads(conn.getresponse().read()).get("revision") == target:
                return True
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        time.sleep(2)
    return False


def service(action):
    subprocess.run(["systemctl", action, "rpiinky.service"], check=True, timeout=120)


def activate(previous, target, env):
    # Keep the working interpreter intact until the new service reports its revision.
    live = APP / "venv"
    backup = APP / ".previous-venv"
    if backup.exists() or backup.is_symlink():
        raise RuntimeError("Previous upgrade incomplete")
    service("stop")
    try:
        live.rename(backup)
        live.symlink_to(env, target_is_directory=True)
        git("merge", "--ff-only", target)
        service("start")
        if not healthy(target):
            raise RuntimeError("Updated display did not become ready")
    except Exception:
        service("stop")
        if revision() == target:
            git("reset", "--keep", previous)
        if live.is_symlink() and live.resolve() == env:
            live.unlink()
        if not live.exists():
            backup.rename(live)
        service("start")
        raise

    if backup.is_symlink():
        old = backup.resolve()
        backup.unlink()
        if old.parent == APP and old.name.startswith(".runtime-"):
            shutil.rmtree(old, ignore_errors=True)
    else:
        shutil.rmtree(backup, ignore_errors=True)


def upgrade(target):
    previous = revision()
    if not previous or not re.fullmatch("[0-9a-f]{40}", target):
        raise ValueError("Invalid release")
    if target == previous:
        return
    if git("branch", "--show-current") != "main" or git("status", "--porcelain", "--untracked-files=no"):
        raise RuntimeError("Local edits or branch change, refusing unattended update")
    git("fetch", "--no-tags", ORIGIN, "refs/heads/main")
    git("merge-base", "--is-ancestor", previous, target)
    git("merge-base", "--is-ancestor", target, "FETCH_HEAD")
    env = Path(tempfile.mkdtemp(prefix=".runtime-", dir=APP))
    try:
        # Prepare dependencies while the old service still handles photos.
        with tempfile.TemporaryDirectory() as work:
            for filename in ("sync_dependencies.py", "requirements.txt"):
                Path(work, filename).write_text(git("show", f"{target}:{filename}") + "\n")
            subprocess.run(["/usr/bin/python3", "-m", "venv", str(env)], check=True)
            subprocess.run([str(env / "bin/python"), str(Path(work, "sync_dependencies.py"))],
                           check=True, timeout=1800)
        activate(previous, target, env)
    finally:
        if (APP / "venv").resolve() != env:
            shutil.rmtree(env, ignore_errors=True)


if __name__ == "__main__":
    try:
        upgrade(sys.argv[1])
        FAILURE.unlink(missing_ok=True)
    except Exception:
        FAILURE.write_text(sys.argv[1])
        raise
