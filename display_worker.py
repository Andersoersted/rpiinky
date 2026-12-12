"""Private Inky panel worker. stdin/stdout contain length-delimited IPC only."""

from importlib.metadata import version
from io import BytesIO
import json
import logging
import os
import struct
import sys
import warnings

from PIL import Image, ImageOps

logger = logging.getLogger("display")
MAX_HEADER = 4096
MAX_UPLOAD = 16 * 1024 * 1024
MAX_JPEG = 8 * 1024 * 1024
INDEXED_FORMAT = "ac073tc1a-png-v1"
# Fixed RGB preview colours in the controller's index order. 7 is CLEAN,
# never a transferable ink. See the hub's photo renderer for the same table.
INKS = [0, 0, 0, 236, 248, 255, 1, 189, 38, 13, 23, 226,
        250, 40, 17, 255, 255, 34, 247, 130, 22]


def init_display():
    from inky import InkyE673, InkyEL133UF1, InkyPHAT, Inky_Impressions_7
    from inky.auto import auto
    from inky.inky_e640 import Inky as InkyE640

    # An unreadable EEPROM does not tell us which controller is attached.
    # Only use a manual driver if explicitly configured by the operator.
    model = os.environ.get("INKY_DISPLAY", "auto").strip().lower()
    drivers = {
        "auto": auto,
        "impressions73": Inky_Impressions_7,
        "spectra73": InkyE673,
        "spectra13": InkyEL133UF1,
        "spectra40": InkyE640,
        "phat": lambda: InkyPHAT("black"),
    }
    if model not in drivers:
        raise ValueError(f"Unknown INKY_DISPLAY. Choose from {', '.join(drivers)}")
    logger.info("Starting Pimoroni Inky %s (INKY_DISPLAY=%s)", version("inky"), model)
    return drivers[model]()


def driver_image(display, image):
    """Use Pillow's public quantizer for Inky 2.7.1's older panel drivers.

    Their internal Image.im.convert call fails with Pillow 13. These panels
    accept pre-indexed images. Spectra and four-colour drivers handle RGB.
    """
    from inky import Inky7Colour, Inky_Impressions_7, InkyWHAT_SSD1683
    from inky.inky import Inky
    from inky.inky_ssd1608 import Inky as InkySSD1608

    if image.mode == "P":
        # Only a validated managed frame can arrive indexed. The driver
        # copies these exact indices without its internal RGB conversion.
        if not isinstance(display, Inky_Impressions_7):
            raise ValueError("Incompatible indexed frame")
        return image
    palette = Image.new("P", (1, 1))
    if isinstance(display, (Inky7Colour, Inky_Impressions_7)):
        # Use the vendor's default saturation and colour order.
        palette.putpalette(display._palette_blend(0.5) + [0, 0, 0] * 248)
    elif isinstance(display, (Inky, InkySSD1608, InkyWHAT_SSD1683)):
        accent = {"red": (255, 0, 0), "yellow": (255, 255, 0)}.get(display.colour, (0, 0, 0))
        palette.putpalette([255, 255, 255, 0, 0, 0, *accent])
    else:
        return image
    return image.quantize(palette=palette, dither=Image.Dither.FLOYDSTEINBERG)


def panel_info(display):
    eeprom = getattr(display, "eeprom", None)
    controller = display.__class__.__module__
    return {
        "model": (eeprom.get_variant() if eeprom else None) or display.__class__.__module__,
        "resolution": [int(display.width), int(display.height)],
        "inky_version": version("inky"),
        "controller": controller,
        "indexed_format": INDEXED_FORMAT if controller == "inky.inky_ac073tc1a"
        and (display.width, display.height) == (800, 480) else None,
        "colour": str(getattr(display, "colour", "")),
        "rotation": int(getattr(display, "rotation", 0)),
    }


def prepare(data, resolution, operation, portrait, indexed_format=None):
    """Managed frames are already rotated. Local uploads need orientation and fit."""
    if operation == "clear":
        image = Image.new("RGB", resolution, "white")
    else:
        if operation == "upload":
            try:
                from pillow_heif import register_heif_opener
            except ImportError:
                pass  # HEIF is optional on smaller boards.
            else:
                register_heif_opener()
        formats = ["JPEG"]
        if indexed_format == INDEXED_FORMAT and resolution == (800, 480):
            formats.append("PNG")
        with Image.open(BytesIO(data), formats=formats if operation == "show" else None) as raw:
            if operation == "show":
                if raw.size != resolution:
                    raise ValueError("Unexpected frame dimensions")
                if raw.format == "PNG":
                    if (raw.mode != "P" or getattr(raw, "is_animated", False)
                            or "transparency" in raw.info or raw.getpalette()[:21] != INKS
                            or raw.getextrema()[1] > 6):
                        raise ValueError("Invalid seven-colour frame")
                    return raw.copy(), b""
                return raw.convert("RGB"), b""
            if raw.width * raw.height > 25_000_000:
                raise ValueError("Upload dimensions exceed the local limit")
            target = resolution[::-1] if portrait else resolution
            raw.draft("RGB", target)
            image = ImageOps.fit(ImageOps.exif_transpose(raw).convert("RGB"), target, Image.Resampling.LANCZOS)
            if portrait:
                image = image.transpose(Image.Transpose.ROTATE_270)
    output = BytesIO()
    image.save(output, "JPEG", quality=95)
    return image, output.getvalue()


def refresh(display, image):
    display.set_image(driver_image(display, image))
    # Some Inky controllers emit a warning on BUSY timeout without raising.
    with warnings.catch_warnings():
        warnings.filterwarnings("error", message=r"(?i)(busy|refresh) wait: timed out.*")
        display.show()


def respond(stream, header, data=b""):
    encoded = json.dumps({**header, "size": len(data)}, separators=(",", ":")).encode()
    if len(encoded) > MAX_HEADER or len(data) > MAX_JPEG:
        raise ValueError("Invalid response size")
    stream.write(struct.pack(">I", len(encoded)))
    stream.write(encoded)
    stream.write(data)
    stream.flush()


def serve(probe, show, incoming, outgoing):
    panel = None
    while True:
        length = incoming.read(4)
        if not length:
            return
        header_size, = struct.unpack(">I", length)
        if not 0 < header_size <= MAX_HEADER:
            raise ValueError("Invalid request header")
        request = json.loads(incoming.read(header_size))
        op = request["op"]
        size = request["size"]
        limit = {"show": MAX_JPEG, "upload": MAX_UPLOAD, "probe": 0, "clear": 0}[op]
        if type(size) is not int or not 0 <= size <= limit:
            raise ValueError("Invalid request size")
        if op == "probe":
            if panel is None:
                panel = probe()
            respond(outgoing, {"ok": True, "panel": panel})
            continue
        if panel is None:
            raise ValueError("Missing probe")
        data = incoming.read(size)
        if len(data) != size:
            raise EOFError("Incomplete image")
        try:
            image, preview = prepare(data, tuple(panel["resolution"]), op, request.get("portrait", False),
                                     panel.get("indexed_format"))
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            respond(outgoing, {"ok": False, "error": "invalid_image"})
            continue
        # The supervisor discards this process and probes again after a driver failure.
        try:
            show(image)
        except Exception:
            logger.exception("Panel refresh failed")
            respond(outgoing, {"ok": False, "error": "display_error"})
            return
        respond(outgoing, {"ok": True}, preview)


def main():
    # Keep any driver diagnostics off the response pipe.
    output = sys.stdout.buffer
    sys.stdout = sys.stderr
    display = init_display()
    if hasattr(display, "set_border"):
        display.set_border(display.BLACK)
    serve(lambda: panel_info(display), lambda image: refresh(display, image), sys.stdin.buffer, output)


if __name__ == "__main__":
    main()
