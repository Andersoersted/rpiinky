from io import BytesIO
import os
import subprocess
import tarfile
from unittest.mock import Mock, call

import pytest
import pi_update as update


@pytest.fixture
def releases(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "ROOT", tmp_path)
    monkeypatch.setattr(update, "STATE", tmp_path / "state")
    monkeypatch.setattr(update, "CONFIG", tmp_path / "config")
    update.STATE.mkdir()
    update.CONFIG.mkdir()
    monkeypatch.setattr(update, "report", Mock())
    a, b = [tmp_path / "releases" / (c * 64) for c in "ab"]
    a.mkdir(parents=True)
    b.mkdir()
    update.switch(a)
    return a, b


@pytest.mark.parametrize("arch", ["arm64", "armhf"])
def test_userspace_architecture(arch, monkeypatch):
    monkeypatch.setattr(subprocess, "check_output", Mock(return_value=arch + "\n"))
    assert update.architecture() == arch
    subprocess.check_output.assert_called_once_with(["dpkg", "--print-architecture"], text=True)


@pytest.mark.parametrize("healthy", [True, False])
def test_watchdog_switches_back_on_bad_probe(releases, monkeypatch, healthy):
    a, b = releases
    monkeypatch.setattr(update, "run", Mock())
    monkeypatch.setattr(update, "health", Mock(return_value=healthy))
    if healthy:
        update.activate(b)
        update.report.assert_called_once_with("success")
    else:
        with pytest.raises(RuntimeError):
            update.activate(b)
        update.report.assert_called_once_with("error")
    assert (update.ROOT / "current").resolve() == (b if healthy else a)
    assert update.run.call_args == call("systemctl", "start", "rpiinky.service")
    assert not (update.ROOT / "previous").exists()


def test_power_cut_during_switch_restores_offline(releases):
    a, b = releases
    update.atomic(update.ROOT / "previous", a.name.encode())
    update.switch(b)
    update.recover()
    update.recover()
    assert (update.ROOT / "current").resolve() == a
    update.report.assert_called_once_with("error")


def test_signature_and_digest_are_both_required(tmp_path):
    key, pub, data, sig = (tmp_path / f for f in ("key", "pub", "manifest", "signature"))
    data.write_bytes(b'{"protocol":1,"worker":1}')
    update.run("openssl", "genpkey", "-algorithm", "ED25519", "-out", key)
    update.run("openssl", "pkey", "-in", key, "-pubout", "-out", pub)
    update.run("openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", data, "-out", sig)
    rev = update.sha(data)
    assert update.verify(data, sig, pub, rev)["protocol"] == 1
    data.write_bytes(data.read_bytes() + b" ")
    with pytest.raises(ValueError):
        update.verify(data, sig, pub, rev)
    with pytest.raises(subprocess.CalledProcessError):
        update.verify(data, sig, pub, update.sha(data))


def test_archive_rejects_bad_hash_or_paths(tmp_path):
    tar = tmp_path / "invalid.tar.gz"
    with tarfile.open(tar, "w:gz") as archive:
        archive.addfile(tarfile.TarInfo("../escape"), BytesIO())
    with pytest.raises(ValueError, match="digest"):
        update.unpack(tar, tmp_path, "0" * 64)
    with pytest.raises(ValueError, match="member"):
        update.unpack(tar, tmp_path, update.sha(tar))


def test_helper_refuses_http_commands_or_symlinks(releases, monkeypatch):
    monkeypatch.setattr(update, "run", Mock())
    (update.CONFIG / "hub").write_text("http://isolated.local")
    request = update.STATE / "maintenance.request"
    request.write_text("reboot")
    with pytest.raises(ValueError):
        update.maintenance()
    request.symlink_to(update.CONFIG / "hub")
    with pytest.raises(OSError):
        update.maintenance()
    update.run.assert_not_called()
    assert not os.path.lexists(request)
