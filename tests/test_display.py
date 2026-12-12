"""Exercise the hardware worker using real Pimoroni code and simulated GPIO."""
from io import BytesIO
import json
import struct
import sys
import warnings
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

import display_worker as worker


@pytest.fixture
def eeprom(monkeypatch):
    for module in ("gpiod", "gpiod.line", "gpiodevice"):
        monkeypatch.setitem(sys.modules, module, MagicMock())
    monkeypatch.delenv("INKY_DISPLAY", raising=False)
    from inky import eeprom
    return eeprom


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
def test_vendor_framebuffer(eeprom, variant, width, height, colour, monkeypatch):
    board = eeprom.EPDType(width, height, colour, 1, variant)
    monkeypatch.setattr(eeprom, "read_eeprom", lambda **kw: board)
    display = worker.init_display()
    assert worker.panel_info(display)["resolution"] == [width, height]
    assert worker.panel_info(display)["inky_version"] == "2.7.1"
    frame = Image.new("RGB", (width, height), "black")
    frame.paste("white", (0, 0, width // 2, height))
    with patch.object(display, "show") as show:
        worker.refresh(display, frame)
        show.assert_called_once_with()
    pixels = display.buf
    assert pixels.size >= width * height
    assert pixels.min() != pixels.max()


def test_no_guess_when_probe_fails(eeprom, monkeypatch):
    monkeypatch.setattr(eeprom, "read_eeprom", lambda **kw: None)
    with pytest.raises(RuntimeError, match="EEPROM"):
        worker.init_display()
    monkeypatch.setenv("INKY_DISPLAY", "impressions73")
    assert worker.init_display().resolution == (800, 480)
    monkeypatch.setenv("INKY_DISPLAY", "guess")
    with pytest.raises(ValueError):
        worker.init_display()


@pytest.mark.parametrize("stage", ["Busy", "Refresh"])
def test_busy_timeout_is_not_success(eeprom, stage):
    display = MagicMock()
    display.show.side_effect = lambda: warnings.warn(f"{stage} Wait: Timed out after 1.00s")
    with pytest.raises(UserWarning):
        worker.refresh(display, Image.new("RGB", (1, 1)))


def image(size=(800, 480), fmt="JPEG"):
    buf = BytesIO()
    Image.new("RGB", size, "blue").save(buf, fmt)
    return buf.getvalue()


def msg(op, data=b""):
    encoded = json.dumps(dict(op=op, size=len(data))).encode()
    return struct.pack(">I", len(encoded)) + encoded + data


def reply(pipe):
    message = json.loads(pipe.read(struct.unpack(">I", pipe.read(4))[0]))
    return message, pipe.read(message["size"])


def test_wrong_dimensions_non_jpeg_and_native_passthrough():
    data = image()
    src = BytesIO(msg("probe") + msg("show", image((480, 800))) + msg("show", image(fmt="PNG")) +
                  msg("show", data))
    out = BytesIO()
    show = MagicMock()
    worker.serve(lambda: {"resolution": [800, 480]}, show, src, out)
    out.seek(0)
    assert reply(out)[0]["panel"]["resolution"] == [800, 480]
    assert reply(out)[0]["error"] == "invalid_image"
    assert reply(out)[0]["error"] == "invalid_image"
    assert reply(out) == ({"ok": True, "size": 0}, b"")
    show.assert_called_once()
    assert show.call_args.args[0].tobytes() == Image.open(BytesIO(data)).tobytes()


def test_local_upload_fits_original_before_resize():
    frame = Image.new("RGB", (3200, 1200), "blue")
    frame.paste("red", (600, 0, 2600, 1200))
    buf = BytesIO()
    frame.save(buf, "PNG")
    rendered, preview = worker.prepare(buf.getvalue(), (800, 480), "upload", False)
    assert rendered.size == (800, 480)
    assert rendered.getpixel((400,240)) == (255,0,0)
    assert Image.open(BytesIO(preview)).size == (800,480)
    rotated, _ = worker.prepare(image((480,800)), (800,480), "upload", True)
    assert rotated.size == (800,480)


def test_driver_failure_stops_worker():
    out = BytesIO()
    show = MagicMock(side_effect=RuntimeError("busy"))
    worker.serve(lambda: {"resolution": [800, 480]}, show,
                 BytesIO(msg("probe") + msg("show", image()) + msg("clear")), out)
    show.assert_called_once()
    out.seek(0)
    reply(out)
    assert reply(out)[0]["error"] == "display_error"
    assert not out.read()


@pytest.mark.parametrize("data", [struct.pack(">I", 4097), msg("unknown"), msg("show")])
def test_bad_before_probe_rejected(data):
    with pytest.raises((ValueError, KeyError)):
        worker.serve(MagicMock(), MagicMock(), BytesIO(data), BytesIO())


def indexed_frame(index=1, palette=worker.INKS, size=(800, 480), **kwargs):
    frame = Image.new("P", size, index)
    frame.putpalette(palette)
    buf = BytesIO()
    frame.save(buf, format="PNG", bits=4, **kwargs)
    return buf.getvalue()


def test_indexed_display_sends_exact_indices_without_quantizing(eeprom, monkeypatch):
    board = eeprom.EPDType(800, 480, 5, 1, 20)
    monkeypatch.setattr(eeprom, "read_eeprom", lambda **kw: board)
    display = worker.init_display()
    panel = worker.panel_info(display)
    assert panel["indexed_format"] == worker.INDEXED_FORMAT
    assert display._palette_blend(0.5)[:21] == worker.INKS
    frame = Image.new("P", (800, 480))
    frame.putpalette(worker.INKS)
    for i in range(7):
        frame.paste(i, (100*i, 0, 100*(i+1), 480))
    buf = BytesIO()
    frame.save(buf, format="PNG", bits=4)
    incoming = BytesIO(msg("probe") + msg("show", buf.getvalue()))
    out = BytesIO()
    with patch.object(display, "show") as show, patch.object(Image.Image, "quantize", side_effect=AssertionError):
        worker.serve(lambda: panel, lambda img: worker.refresh(display, img), incoming, out)
        show.assert_called_once()
    assert display.buf.tobytes() == frame.tobytes()
    # A Spectra display can have the same size, but has a different palette.
    monkeypatch.setattr(eeprom, "read_eeprom", lambda **kw: eeprom.EPDType(800, 480, 6, 1, 22))
    assert worker.panel_info(worker.init_display())["indexed_format"] is None


def test_indexed_validation_preserves_jpeg_support():
    resolution = (800, 480)
    for bad in (indexed_frame(7), indexed_frame(15), indexed_frame(palette=[0]*21),
                indexed_frame(size=(480, 800)), indexed_frame(transparency=1), image(fmt="PNG")):
        with pytest.raises(ValueError):
            worker.prepare(bad, resolution, "show", False, worker.INDEXED_FORMAT)
    with pytest.raises(OSError):
        worker.prepare(indexed_frame(), resolution, "show", False)
    assert worker.prepare(image(), resolution, "show", False, worker.INDEXED_FORMAT)[0].mode == "RGB"
    assert worker.prepare(indexed_frame(), resolution, "upload", False, worker.INDEXED_FORMAT)[0].mode == "RGB"
