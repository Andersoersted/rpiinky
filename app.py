#!/usr/bin/env python3
import os
import time
import json
import logging
import socket
import subprocess
import psutil
from flask import Flask, render_template, request, redirect, url_for, jsonify, flash, send_file, Response
from PIL import Image, ImageDraw, ImageFont

# -----------------------------------------------------------------------------
# Utility functions
# -----------------------------------------------------------------------------

def change_orientation(image, orientation):
    """Rotate the image based on the orientation setting."""
    if orientation == 'horizontal':
        return image.rotate(0, expand=1)
    elif orientation == 'vertical':
        return image.rotate(90, expand=1)
    return image

def resize_image(image, desired_size, image_settings=[]):
    """
    Crop and resize the image to the desired resolution.
    
    :param image: Pillow Image object.
    :param desired_size: Tuple (width, height).
    :param image_settings: List of strings (e.g., ["keep-width"]).
    """
    img_width, img_height = image.size
    desired_width, desired_height = map(int, desired_size)
    img_ratio = img_width / img_height
    desired_ratio = desired_width / desired_height
    keep_width = "keep-width" in image_settings
    x_offset, y_offset = 0, 0

    if img_ratio > desired_ratio:
        new_width = int(img_height * desired_ratio)
        if not keep_width:
            x_offset = (img_width - new_width) // 2
        new_height = img_height
    else:
        new_height = int(img_width / desired_ratio)
        if not keep_width:
            y_offset = (img_height - new_height) // 2
        new_width = img_width

    cropped_image = image.crop((x_offset, y_offset, x_offset + new_width, y_offset + new_height))
    return cropped_image.resize((desired_width, desired_height), Image.LANCZOS)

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

def init_display():
    logger.info("Attempting to auto-detect the Inky display...")
    try:
        from inky.auto import auto
        display = auto()
        logger.info("Auto-detected display: %s", display.__class__.__name__)
        return display
    except RuntimeError as e:
        logger.warning("Auto-detection failed: %s. Falling back to manual initialization.", e)
        try:
            from inky.impression import InkyImpression
            display = InkyImpression("black")
            logger.info("Manually initialized display using InkyImpression: %s", display.__class__.__name__)
            return display
        except ModuleNotFoundError as e2:
            logger.warning("InkyImpression not found: %s. Falling back to InkyPHAT manual initialization.", e2)
            from inky.phat import InkyPHAT
            display = InkyPHAT("black")
            logger.info("Manually initialized display using InkyPHAT: %s", display.__class__.__name__)
            return display

class DisplayManager:
    def __init__(self, device_config):
        self.device_config = device_config
        self.inky_display = init_display()
        if hasattr(self.inky_display, 'set_border'):
            self.inky_display.set_border(self.inky_display.BLACK)
        device_config.update_value("resolution", (int(self.inky_display.width), int(self.inky_display.height)))
    
    def display_image(self, image):
        if not image:
            raise ValueError("No image provided.")
        image.save(self.device_config.current_image_file)
        orientation = self.device_config.get_config("orientation")
        if orientation:
            image = change_orientation(image, orientation)
        image = resize_image(image, self.device_config.get_resolution())
        self.inky_display.set_image(image)
        self.inky_display.show()
    
    def get_info(self):
        return {
            "model": self.inky_display.__class__.__name__,
            "resolution": self.device_config.get_resolution(),
            "rotation": self.inky_display.rotation,
            "colour": self.inky_display.colour if hasattr(self.inky_display, "colour") else "N/A"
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
display_manager = DisplayManager(device_config)

app = Flask(__name__)
app.secret_key = "super-secret-key"  # Replace with a secure key for production

@app.route('/')
def index():
    info = display_manager.get_info()
    metrics = get_system_metrics()
    # Pass a timestamp for cache-busting the current image preview
    return render_template('index.html', info=info, metrics=metrics, current_image_ts=time.time())

@app.route('/send_image', methods=['POST'])
def send_image():
    if 'file' not in request.files:
        flash("No file part")
        return redirect(url_for('index'))
    file = request.files['file']
    if file.filename == '':
        flash("No file selected")
        return redirect(url_for('index'))
    
    upload_folder = 'uploads'
    os.makedirs(upload_folder, exist_ok=True)
    filepath = os.path.join(upload_folder, file.filename)
    file.save(filepath)
    
    try:
        img = Image.open(filepath)
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        display_manager.display_image(img)
        flash("Image sent to display!")
    except Exception as e:
        flash("Error sending image: " + str(e))
    
    return redirect(url_for('index'))

@app.route('/display_info', methods=['GET'])
def display_info():
    return jsonify(display_manager.get_info())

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
        subprocess.run("cd /opt/rpiinky && git pull && reboot", shell=True, check=True)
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
    first_boot_flag = os.path.join(os.getcwd(), ".first_boot")
    if not os.path.exists(first_boot_flag):
        logger.info("First boot detected. Displaying startup image.")
        show_startup_image()
        with open(first_boot_flag, "w") as f:
            f.write("booted")
    app.run(host='0.0.0.0', port=80, debug=True)