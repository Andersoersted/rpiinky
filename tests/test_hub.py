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
