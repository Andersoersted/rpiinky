import json
from unittest.mock import Mock

import hub


def test_boot_config_is_private_and_consumed_once(tmp_path, monkeypatch):
    cfg = tmp_path / "conf" / "config.env"
    boot = tmp_path / "inky-node.env"
    monkeypatch.setattr(hub, "CONFIG", cfg)
    monkeypatch.setattr(hub, "BOOT", [boot])
    assert hub.read_config() == {}
    boot.write_text("# Inky\nINKY_FRIENDLY_NAME=Dining room = east\nINKY_PAIRING_TOKEN=demo\n")
    data = hub.read_config()
    assert data == {"INKY_FRIENDLY_NAME": "Dining room = east", "INKY_PAIRING_TOKEN": "demo"}
    assert cfg.stat().st_mode & 0o777 == 0o600
    assert not boot.exists()
    assert hub.read_config() == data


def test_announce_uses_the_pi_interface_and_only_sends_token_to_configured_origin(monkeypatch):
    client = Mock()
    monkeypatch.setattr(hub.http.client, "HTTPSConnection", client)
    conn = client.return_value
    conn.sock.getsockname.return_value = ("10.0.0.5", 30000)
    conn.getresponse.return_value.status = 302
    config = {"INKY_HUB_URL": "https://hub.local:8443/inky/", "INKY_PAIRING_TOKEN": "dummy",
              "INKY_FRIENDLY_NAME": "Kitchen", "INKY_AUTO_ADOPT": "false"}
    assert hub.announce(config, {"inky_version": "2.7.1"}) == 302
    client.assert_called_once_with("hub.local", 8443, timeout=10)
    assert conn.request.call_count == 1
    assert conn.request.call_args.args == ("POST", "/inky/api/v1/devices/announce")
    args = conn.request.call_args.kwargs
    assert args["headers"]["X-Pairing-Token"] == "dummy"
    body = json.loads(args["body"])
    assert body["address"] == "10.0.0.5" and body["port"] == 80
    assert body["friendly_name"] == "Kitchen" and not body["auto_adopt"]
    assert body["inky_version"] == "2.7.1"
    conn.close.assert_called_once()


def test_one_time_exchange_and_reconnection_does_not_repeat_frames(tmp_path, monkeypatch):
    import base64
    import hashlib
    import pi_update

    path = tmp_path / "config.env"
    path.write_text("INKY_PAIRING_TOKEN=pair_once\n")
    monkeypatch.setattr(hub, "CONFIG", path)
    monkeypatch.setattr(hub, "BOOT", [])
    monkeypatch.setattr(pi_update, "APP", tmp_path)
    monkeypatch.setattr(pi_update, "FAILURE", tmp_path / "failure")
    frame = {"frame": {"id": "frame1", "jpeg": base64.b64encode(b"photo").decode()}}
    exchange = Mock(side_effect=[(401, {}), (200, frame), (200, frame)])
    monkeypatch.setattr(hub, "_exchange", exchange)
    show = Mock()
    hub.check_in(hub.read_config(), {}, show)
    stored = hub.read_config()["INKY_PAIRING_TOKEN"]
    assert stored.startswith("dev_") and path.stat().st_mode & 0o777 == 0o600
    assert exchange.call_args_list[0].args[2]["device_hash"] == hashlib.sha256(stored.encode()).hexdigest()
    assert exchange.call_args_list[1].args[1] == stored
    hub.check_in(hub.read_config(), {}, show)
    assert exchange.call_args.args[2]["shown"] == "frame1"
    show.assert_called_once_with(b"photo")


def test_failed_show_is_retried_and_never_acknowledged(tmp_path, monkeypatch):
    import pi_update
    import pytest
    monkeypatch.setattr(pi_update, "APP", tmp_path)
    monkeypatch.setattr(hub, "_key", lambda: "dev_1")
    monkeypatch.setattr(hub, "_exchange", Mock(return_value=(200, {"frame": {"id": "x", "jpeg": "eA=="}})))
    with pytest.raises(RuntimeError):
        hub.check_in({"INKY_PAIRING_TOKEN": "dev_1"}, {}, Mock(side_effect=RuntimeError()))
    assert not (tmp_path / ".last-frame").exists()


def test_reinstall_proves_old_key_and_new_invitation(tmp_path, monkeypatch):
    import pi_update
    monkeypatch.setattr(pi_update, "APP", tmp_path)
    monkeypatch.setattr(hub, "CONFIG", tmp_path / "config.env")
    hub.CONFIG.write_text("INKY_PAIRING_TOKEN=pair_new\n")
    monkeypatch.setattr(hub, "_key", lambda: "dev_original")
    exchange = Mock(side_effect=[(409, {}), (200, {})])
    monkeypatch.setattr(hub, "_exchange", exchange)
    hub.check_in({"INKY_PAIRING_TOKEN": "pair_new"}, {}, Mock())
    assert exchange.call_args.args[1] == "dev_original"
    assert exchange.call_args.args[2]["resume"] == "pair_new"
    assert "dev_original" in hub.CONFIG.read_text()
