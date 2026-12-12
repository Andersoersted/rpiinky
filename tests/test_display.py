"""Use the published driver for panel detection, image quantization and frame size."""

from importlib.metadata import version
from io import BytesIO
from pathlib import Path
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image


@pytest.fixture
def node(tmp_path, monkeypatch):
    # GPIO is Linux-only. The vendor driver and Pillow are real, even on a Mac.
    for module in ("gpiod", "gpiod.line", "gpiodevice"):
        monkeypatch.setitem(sys.modules, module, MagicMock())
    from inky import eeprom

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("INKY_DISPLAY", raising=False)
    monkeypatch.setattr(eeprom, "read_eeprom", lambda **kw: eeprom.EPDType(800, 480, 6, 1, 22))
    import app

    config = app.Config()
    config.update_value("orientation", "horizontal")
    monkeypatch.setattr(app, "device_config", config)
    monkeypatch.setattr(app, "display_manager", app.DisplayManager(config))
    monkeypatch.setattr(app.display_manager.inky_display, "show", MagicMock())
    yield app


@pytest.mark.parametrize("variant,width,height,colour", [
    (1, 212, 104, 2), (4, 212, 104, 1), (5, 212, 104, 3),
    (2, 400, 300, 3), (3, 400, 300, 1), (6, 400, 300, 2),
    (7, 400, 300, 2), (8, 400, 300, 2),
    (10, 250, 122, 1), (11, 250, 122, 2), (12, 250, 122, 3),
    (14, 600, 448, 5), (15, 640, 400, 5), (16, 640, 400, 5),
    (17, 400, 300, 2), (18, 400, 300, 1), (19, 400, 300, 3),
    (20, 800, 480, 5), (21, 1600, 1200, 6), (22, 800, 480, 6),
    (23, 250, 122, 7), (24, 400, 300, 7), (25, 600, 400, 6),
    (26, 800, 480, 6), (27, 1600, 1200, 6), (28, 400, 300, 7),
])
def test_vendor_framebuffer(node, variant, width, height, colour, monkeypatch):
    from inky import eeprom

    board = eeprom.EPDType(width, height, colour, 1, variant)
    monkeypatch.setattr(eeprom, "read_eeprom", lambda **kw: board)
    manager = node.DisplayManager(node.Config())
    frame = Image.new("RGB", (width, height), "black")
    frame.paste("white", (0, 0, width // 2, height))
    with patch.object(manager.inky_display, "show") as show:
        manager.display_image(frame, prepared=True)
        show.assert_called_once_with()
    assert manager.get_info()["resolution"] == (width, height)
    pixels = manager.inky_display.buf
    assert pixels.size >= width * height
    assert pixels.min() != pixels.max()


def test_driver_info_and_detection_failure(node, monkeypatch):
    from inky import eeprom

    client = node.app.test_client()
    for path in ("/display_info", "/api/v1/info"):
        info = client.get(path).get_json()
        assert info["inky_version"] == version("inky") == "2.7.1"
        assert "Spectra 6" in info["model"]
    monkeypatch.setattr(node, "get_system_metrics", lambda: {})
    assert b"Pimoroni Inky</strong> 2.7.1" in client.get("/").data
    monkeypatch.setattr(eeprom, "read_eeprom", lambda **kw: None)
    with pytest.raises(RuntimeError, match="EEPROM"):
        node.init_display()
    monkeypatch.setenv("INKY_DISPLAY", "impressions73")
    assert node.init_display().resolution == (800, 480)


def upload(image):
    file = BytesIO()
    image.save(file, "PNG")
    file.seek(0)
    return {"file": (file, "frame.png")}


def test_prepared_frame_is_not_rotated_or_resized_and_failed_refresh_keeps_preview(node):
    client = node.app.test_client()
    client.post("/api/v1/display/orientation", json={"orientation": "portrait"})
    frame = Image.new("RGB", (800, 480), "blue")
    frame.putpixel((1, 2), (255, 0, 0))
    with patch.object(node, "resize_image", side_effect=AssertionError("unexpected second resize")):
        result = client.post("/api/v1/display/image", data=upload(frame))
    assert result.status_code == 200
    preview = client.get("/api/v1/preview")
    with Image.open(BytesIO(preview.data)) as rendered:
        assert rendered.tobytes() == frame.tobytes()
    display = node.display_manager.inky_display
    assert client.post("/api/v1/display/image", data=upload(frame.transpose(Image.Transpose.ROTATE_90))).status_code == 400
    display.show.assert_called_once()
    display.show.side_effect = RuntimeError("timeout")
    assert client.post("/api/v1/display/image", data=upload(Image.new("RGB", frame.size))).status_code == 502
    assert client.get("/api/v1/preview").data == preview.data


def test_local_upload_crops_the_original_before_resizing(node):
    client = node.app.test_client()
    frame = Image.new("RGB", (3200, 1200), "blue")
    frame.paste("red", (600, 0, 2600, 1200))
    assert client.post("/send_image", data=upload(frame)).status_code == 302
    with Image.open(node.device_config.current_image_file) as preview:
        assert preview.size == (800, 480)
        assert preview.getextrema() == ((255, 255), (0, 0), (0, 0))


def test_update_verifies_packages_before_reboot(node, monkeypatch):
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if command[0] == sys.executable:
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(subprocess, "run", run)
    assert node.app.test_client().post("/update").status_code == 500
    assert commands == [
        ["git", "pull", "--ff-only"],
        [sys.executable, str(Path(node.__file__).parent / "sync_dependencies.py")],
    ]


def test_managed_dashboard_retains_status_and_preview_but_no_local_controls(node, monkeypatch):
    monkeypatch.setitem(node.app.config, "MANAGED", True)
    monkeypatch.setattr(node.hub, "hub_url", "https://hub.local")
    client = node.app.test_client()
    page = client.get("/").get_data(as_text=True)
    assert "Open InkyDocker" in page and "https://hub.local" in page
    assert "Administration" not in page
    assert "preview_time" in client.get("/api/v1/info").json
    for path in ("/update", "/system_update", "/backup", "/send_image", "/api/v1/display/image"):
        assert client.post(path).status_code == 403
