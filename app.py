#!/usr/bin/env python3
import os
from io import BytesIO
import time
import json
import logging
import socket
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from threading import Lock


APP_DIR = Path(__file__).resolve().parent

# The original updater pulled code and immediately rebooted. Upgrade those
# installations before importing native modules into the service process.
if __name__ == "__main__" and Path(sys.prefix) == APP_DIR / "venv":
    from sync_dependencies import sync_dependencies

    try:
        sync_dependencies()
    except subprocess.CalledProcessError:
        logging.exception("Dependency update failed. Trying the existing installation.")

import psutil
from flask import Flask, render_template, request, redirect, url_for, jsonify, flash, send_file, Response
from PIL import Image, ImageDraw, ImageFont, ImageOps
from pillow_heif import register_heif_opener

import hub
import pi_update

REVISION = pi_update.revision() if __name__ == "__main__" else ""
register_heif_opener()

# -----------------------------------------------------------------------------
# Utility functions
# -----------------------------------------------------------------------------

def change_orientation(image, orientation):
    """Rotate the image based on the orientation setting."""
    if orientation == 'vertical':
        return image.rotate(90, expand=1)
    return image

def resize_image(image, desired_size, image_settings=()):
    """
    Crop and resize the image to the desired resolution.
    
    :param image: Pillow Image object.
    :param desired_size: Tuple (width, height).
    :param image_settings: List of strings (e.g., ["keep-width"]).
    """
    img_width, img_height = image.size
    desired_width, desired_height = map(int, desired_size)
    if image.size == (desired_width, desired_height):
        return image
    img_ratio = img_width / img_height
    desired_ratio = desired_width / desired_height
    keep_width = "keep-width" in image_settings
    x_offset, y_offset = 0, 0

    if img_ratio > desired_ratio:
        new_width = max(1, int(img_height * desired_ratio))
        if not keep_width:
            x_offset = (img_width - new_width) // 2
        new_height = img_height
    else:
        new_height = max(1, int(img_width / desired_ratio))
        if not keep_width:
            y_offset = (img_height - new_height) // 2
        new_width = img_width

    cropped_image = image.crop((x_offset, y_offset, x_offset + new_width, y_offset + new_height))
    return cropped_image.resize((desired_width, desired_height), Image.Resampling.LANCZOS)

def generate_startup_image(width, height):
    """
    Generate a professional-looking startup image with system info.
    For an 800x480 display, it creates a dark blue background with a large
    welcome title and the IP, domain and hostname info.
    """
    # Background and colors
    background_color = (0, 51, 102)  # Dark blue
    text_color = (255, 255, 255)     # White
    accent_color = (255, 204, 0)     # Gold/yellow accent
    shadow_color = (0, 0, 0)         # Black for shadow
    shadow_offset = 2

    image = Image.new("RGB", (width, height), background_color)
    draw = ImageDraw.Draw(image)

    # Load fonts; try to use DejaVuSans if available
    try:
        font_title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 64)
        font_info  = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 48)
    except Exception:
        font_title = ImageFont.load_default()
        font_info  = ImageFont.load_default()

    # Get system info
    try:
        ip = socket.gethostbyname(socket.gethostname())
    except Exception:
        ip = "N/A"
    domain = socket.getfqdn()
    hostname = socket.gethostname()

    # Prepare texts
    title_text = "Welcome to rpiinky"
    info_text = f"IP: {ip}\nDomain: {domain}\nVisit: http://{hostname}.local"

    # Compute bounding boxes for center alignment
    title_bbox = draw.textbbox((0, 0), title_text, font=font_title)
    title_width = title_bbox[2] - title_bbox[0]
    title_height = title_bbox[3] - title_bbox[1]

    info_bbox = draw.multiline_textbbox((0, 0), info_text, font=font_info, spacing=10)
    info_width = info_bbox[2] - info_bbox[0]
    info_height = info_bbox[3] - info_bbox[1]

    title_x = (width - title_width) / 2
    title_y = height * 0.15
    info_x = (width - info_width) / 2
    info_y = (height - info_height) / 2

    draw.text((title_x + shadow_offset, title_y + shadow_offset), title_text, font=font_title, fill=shadow_color)
    draw.text((title_x, title_y), title_text, font=font_title, fill=accent_color)

    draw.multiline_text((info_x + shadow_offset, info_y + shadow_offset), info_text, font=font_info, fill=shadow_color, spacing=10, align="center")
    draw.multiline_text((info_x, info_y), info_text, font=font_info, fill=text_color, spacing=10, align="center")

    return image

def get_system_metrics():
    """Return a dictionary of system metrics using psutil."""
    cpu_usage = psutil.cpu_percent(interval=1)
    mem = psutil.virtual_memory().percent
    disk = psutil.disk_usage('/').percent
    return {"cpu": cpu_usage, "memory": mem, "disk": disk}

# -----------------------------------------------------------------------------
# Minimal configuration class
# -----------------------------------------------------------------------------

class Config:
    def __init__(self):
        # Path for the current image file; ensure directory exists.
        self.current_image_file = os.path.join(os.getcwd(), "static", "images", "current_image.png")
        os.makedirs(os.path.dirname(self.current_image_file), exist_ok=True)
        self.config = {}
    
    def update_value(self, key, value):
        self.config[key] = value
    
    def get_config(self, key):
        return self.config.get(key, None)
    
    def get_resolution(self):
        return self.config.get("resolution", (800, 480))  # default resolution

# -----------------------------------------------------------------------------
# Display initialization and management
# -----------------------------------------------------------------------------

def os_release():
    from platform import freedesktop_os_release
    try:
        return freedesktop_os_release().get("PRETTY_NAME", "")
    except OSError:
        return ""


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


class DisplayManager:
    def __init__(self, device_config):
        self.device_config = device_config
        self.inky_display = init_display()
        self._refresh_lock = Lock()
        if hasattr(self.inky_display, 'set_border'):
            self.inky_display.set_border(self.inky_display.BLACK)
        device_config.update_value("resolution", (int(self.inky_display.width), int(self.inky_display.height)))

    def display_image(self, image, *, prepared=False):
        if not image:
            raise ValueError("No image provided.")
        size = self.device_config.get_resolution()
        if prepared:
            # InkyDocker already crops, scales and rotates for the framebuffer.
            if image.size != size:
                raise ValueError(f"Expected a prepared image of {size[0]}x{size[1]} pixels")
        else:
            image = ImageOps.exif_transpose(image)
            image = change_orientation(image, self.device_config.get_config("orientation"))
            image = resize_image(image, size)

        with self._refresh_lock:
            self.inky_display.set_image(driver_image(self.inky_display, image))
            self.inky_display.show()
            # Do not advertise a new preview if the panel timed out.
            preview = Path(self.device_config.current_image_file)
            temporary = preview.with_suffix(".tmp")
            image.save(temporary, format="PNG")
            temporary.replace(preview)

    def get_info(self):
        display = self.inky_display
        eeprom = getattr(display, "eeprom", None)
        driver_version = version("inky")
        return {
            "api_version": 1,
            "hostname": socket.gethostname(),
            "version": f"rpiinky (Inky {driver_version})",
            "inky_version": driver_version,
            "revision": REVISION,
            "os": os_release(),
            "model": (eeprom.get_variant() if eeprom else None) or display.__class__.__module__,
            "resolution": self.device_config.get_resolution(),
            "rotation": getattr(display, "rotation", 0),
            "orientation": "portrait" if self.device_config.get_config("orientation") == "vertical" else "landscape",
            "colour": getattr(display, "colour", "N/A"),
            "capabilities": ["preview"],
        }

# -----------------------------------------------------------------------------
# Logging Setup
# -----------------------------------------------------------------------------

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# -----------------------------------------------------------------------------
# Flask Web Application
# -----------------------------------------------------------------------------

device_config = Config()
device_config.update_value("orientation", "horizontal")
if __name__ == "__main__":
    from hub import report_startup
    report_startup("detecting")
try:
    display_manager = DisplayManager(device_config)
except Exception:
    if __name__ == "__main__":
        report_startup("display_error")
    raise

app = Flask(__name__)
app.config['MANAGED'] = False
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32)

@app.before_request
def managed_is_read_only():
    if app.config["MANAGED"] and request.method not in ("GET", "HEAD", "OPTIONS"):
        return jsonify(error="Use InkyDocker to control this display"), 403


@app.route('/')
def index():
    info = display_manager.get_info()
    if app.config["MANAGED"]:
        return render_template("managed.html", info=info, hub_url=hub.hub_url)
    metrics = get_system_metrics()
    # Pass a timestamp for cache-busting the current image preview
    return render_template('index.html', info=info, metrics=metrics, current_image_ts=time.time())

def _show_upload(*, prepared):
    file = request.files.get("file")
    if not file or not file.filename:
        raise ValueError("Select an image file")
    with Image.open(file.stream) as image:
        display_manager.display_image(image.convert("RGB"), prepared=prepared)


@app.route('/send_image', methods=['POST'])
def send_image():
    try:
        _show_upload(prepared=False)
        flash("Image sent to display!")
    except Exception as exc:
        flash(f"Error sending image: {exc}")
    return redirect(url_for('index'))


@app.post("/api/v1/display/image")
def show_prepared_image():
    try:
        _show_upload(prepared=True)
    except (ValueError, Image.UnidentifiedImageError) as exc:
        return jsonify(error=str(exc)), 400
    except Exception:
        logger.exception("Inky refresh failed")
        return jsonify(error="Inky refresh failed"), 502
    return jsonify(status="ok", message="Image displayed")


@app.get("/api/v1/preview")
def preview():
    path = device_config.current_image_file
    if not os.path.isfile(path):
        return jsonify(error="No image displayed yet"), 404
    return send_file(path, mimetype="image/png")


@app.get("/api/v1/info")
@app.route('/display_info', methods=['GET'])
def display_info():
    info = display_manager.get_info()
    if app.config["MANAGED"]:
        path = Path(device_config.current_image_file)
        info.update(orientation=hub.orientation, last_contact=hub.last_contact,
                    preview_time=path.stat().st_mtime if path.exists() else 0)
    return jsonify(info)


@app.post("/api/v1/display/orientation")
def set_display_orientation():
    data = request.get_json(silent=True) or {}
    orientation = data.get("orientation")
    if orientation not in ("landscape", "portrait"):
        return jsonify(error="Invalid orientation"), 400
    device_config.update_value("orientation", "vertical" if orientation == "portrait" else "horizontal")
    return jsonify(status="ok", orientation=orientation)


@app.route('/set_orientation', methods=['POST'])
def set_orientation():
    new_orientation = request.form.get("orientation")
    if new_orientation not in ["horizontal", "vertical"]:
        return "Invalid orientation", 400
    device_config.update_value("orientation", new_orientation)
    return f"Orientation set to {new_orientation}", 200

@app.route('/system_update', methods=['POST'])
def system_update():
    try:
        subprocess.run("apt update && apt upgrade -y && reboot", shell=True, check=True)
        return "System update initiated. Rebooting...", 200
    except Exception as e:
        return str(e), 500

@app.route('/backup', methods=['POST'])
def backup():
    backup_file = "/opt/rpiinky/backup.img.gz"
    try:
        subprocess.run(f"dd if=/dev/mmcblk0 bs=4M conv=sparse status=none | gzip > {backup_file}", shell=True, check=True)
        return send_file(backup_file, as_attachment=True)
    except Exception as e:
        return str(e), 500

@app.route('/update', methods=['POST'])
def update():
    try:
        subprocess.run(["git", "pull", "--ff-only"], cwd=APP_DIR, check=True)
        subprocess.run([sys.executable, str(APP_DIR / "sync_dependencies.py")], check=True)
        subprocess.run(["reboot"], check=True)
        return "Update initiated. Rebooting...", 200
    except Exception as e:
        return str(e), 500

@app.route('/stream')
def stream():
    """SSE endpoint that sends system metrics every 5 seconds."""
    def event_stream():
        while True:
            metrics = get_system_metrics()
            yield f"data: {json.dumps(metrics)}\n\n"
            time.sleep(5)
    return Response(event_stream(), mimetype='text/event-stream')

def show_startup_image():
    width, height = device_config.get_resolution()
    if not width or not height:
        width, height = (800, 480)
    startup_img = generate_startup_image(width, height)
    display_manager.display_image(startup_img)

if __name__ == '__main__':
    from hub import start_registration

    first_boot_flag = os.path.join(os.getcwd(), ".first_boot")
    if not os.path.exists(first_boot_flag):
        logger.info("First boot detected. Displaying startup image.")
        report_startup("first_image")
        try:
            show_startup_image()
        except Exception:
            report_startup("display_error")
            raise
        with open(first_boot_flag, "w") as f:
            f.write("booted")
    def show_hub_frame(data):
        with Image.open(BytesIO(data)) as frame:
            display_manager.display_image(frame.convert("RGB"), prepared=True)

    def managed_info():
        return {**display_manager.get_info(), "metrics": get_system_metrics()}

    app.config["MANAGED"] = bool(start_registration(managed_info, show_hub_frame))
    app.run(host="0.0.0.0", port=80, debug=False)
