"""Rehearse release setup without installing anything on the development host."""
from unittest.mock import patch
import pytest
import sync_dependencies as sync


def test_offline_locked_setup(tmp_path, monkeypatch):
    monkeypatch.setattr(sync.sys, "version_info", (3, 13))
    with patch.object(sync.subprocess, "run") as call:
        sync.sync_dependencies(tmp_path)
    venv, pip, imports = [c.args[0] for c in call.call_args_list]
    assert "--system-site-packages" in venv
    assert {"--no-index", "--only-binary=:all:", "--require-hashes", "--no-deps"} <= set(pip)
    assert "gpiodevice" in imports[-1] and "inky.auto" in imports[-1]
    assert "2.7.1" in imports[-1]


def test_unsupported_python_rejected_before_provisioning(tmp_path, monkeypatch):
    monkeypatch.setattr(sync.sys, "version_info", (3, 9))
    with pytest.raises(RuntimeError, match="Raspberry Pi OS"):
        sync.sync_dependencies(tmp_path)
    assert not list(tmp_path.iterdir())
