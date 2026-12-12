import subprocess
from unittest.mock import Mock

import pytest

import sync_dependencies as sync


def test_upgrade_once_then_restart_offline(tmp_path, monkeypatch):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("inky==2.7.1")
    monkeypatch.setattr(sync, "REQUIREMENTS", requirements)
    monkeypatch.setattr(sync.sys, "prefix", str(tmp_path))
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    sync.sync_dependencies()
    assert run.call_count == 3
    assert run.call_args_list[0].args[0][-4:] == ["install", "--upgrade", "-r", str(requirements)]
    assert run.call_args_list[1].args[0][-1] == "check"
    assert "from inky.auto import auto" in run.call_args_list[2].args[0][-1]
    sync.sync_dependencies()
    assert run.call_count == 3
    requirements.write_text("inky==2.7.1\nPillow==13.0.0")
    run.side_effect = subprocess.CalledProcessError(1, "pip")
    with pytest.raises(subprocess.CalledProcessError):
        sync.sync_dependencies()
    run.side_effect = None
    sync.sync_dependencies()
    assert run.call_count == 7
