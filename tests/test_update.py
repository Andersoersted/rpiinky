from unittest.mock import Mock, call

import pytest

import pi_update as update


def test_bad_revision_and_local_edits_never_run_an_installer(monkeypatch):
    run = Mock()
    monkeypatch.setattr(update.subprocess, "run", run)
    monkeypatch.setattr(update, "revision", lambda: "a" * 40)
    monkeypatch.setattr(update, "git", Mock(side_effect=["main", "changes"]))
    update.request_update("latest")
    update.request_update("a" * 40)
    with pytest.raises(RuntimeError):
        update.upgrade("b" * 40)
    run.assert_not_called()


@pytest.mark.parametrize("healthy", [True, False])
def test_service_upgrade_and_recovery(tmp_path, monkeypatch, healthy):
    monkeypatch.setattr(update, "APP", tmp_path)
    command = Mock()
    monkeypatch.setattr(update, "service", command)
    git = Mock()
    monkeypatch.setattr(update, "git", git)
    monkeypatch.setattr(update, "revision", lambda: "new")
    monkeypatch.setattr(update, "healthy", lambda target: healthy)
    live = tmp_path / "venv"
    live.mkdir()
    (live / "old").touch()
    new = tmp_path / ".runtime-next"
    new.mkdir()
    (new / "new").touch()
    if healthy:
        update.activate("old", "new", new)
        assert (live / "new").exists()
        git.assert_called_once_with("merge", "--ff-only", "new")
    else:
        with pytest.raises(RuntimeError):
            update.activate("old", "new", new)
        assert (live / "old").exists()
        assert git.call_args == call("reset", "--keep", "old")
    assert command.call_args == call("start")
