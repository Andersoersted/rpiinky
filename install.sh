#!/usr/bin/env bash
set -e

# Ensure the script is running in Bash
if [ -z "$BASH_VERSION" ]; then
    echo "This script must be run using bash."
    exit 1
fi

# Check if the script is run as root
if [ "$(id -u)" -ne 0 ]; then
    echo "Please run this script as root: sudo bash install.sh"
    exit 1
fi

echo "Performing full system update and upgrade..."
apt update && apt upgrade -y

echo "Installing required system packages..."
apt install -y \
    python3 python3-pip python3-venv \
    libjpeg-dev zlib1g-dev \
    fonts-dejavu \
    git curl \
    python3-spidev python3-rpi.gpio \
    build-essential

# Enable I2C and SPI interfaces
echo "Enabling I2C interface..."
sudo raspi-config nonint do_i2c 0
echo "Enabling SPI interface..."
sudo raspi-config nonint do_spi 0

# Set application directory
APP_DIR="/opt/rpiinky"
echo "Creating application directory at $APP_DIR..."
mkdir -p "$APP_DIR"

echo "Copying application files to $APP_DIR..."
# Assumes that your application files (app.py, templates/, static/, etc.) are in the current directory.
cp -r . "$APP_DIR/"

echo "Creating Python virtual environment..."
python3 -m venv "$APP_DIR/venv"

echo "Installing Python dependencies..."
source "$APP_DIR/venv/bin/activate"
pip install --upgrade pip
# Install Flask and other dependencies
pip install --upgrade flask pillow pillow-heif psutil
# Install inky from PyPi
pip install inky
deactivate

echo "Creating systemd service file..."
SERVICE_FILE="/etc/systemd/system/rpiinky.service"
cat <<EOF > "$SERVICE_FILE"
[Unit]
Description=rpiinky Display App
After=network.target

[Service]
User=root
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/app.py
Restart=always
Environment=FLASK_APP=app.py
Environment=FLASK_ENV=production

[Install]
WantedBy=multi-user.target
EOF

echo "Reloading systemd daemon and enabling rpiinky service..."
systemctl daemon-reload
systemctl enable rpiinky.service

# Get IP and domain info for the welcome message
IP_ADDR=`hostname -I | awk '{print $1}'`
DOMAIN=`hostname -d`
if [ -z "$DOMAIN" ]; then
    DOMAIN="N/A"
fi

WELCOME_FILE="$APP_DIR/welcome.txt"
echo "Creating welcome file at $WELCOME_FILE..."
cat <<EOF > "$WELCOME_FILE"
Welcome to rpiinky!

Domain: $DOMAIN
IP Address: $IP_ADDR
EOF

# Ensure SPI0 CS0 is available for Inky
CONFIG_FILE="/boot/firmware/config.txt"
SPI_OVERLAY="dtoverlay=spi0-0cs"

if ! grep -q "^$SPI_OVERLAY" "$CONFIG_FILE"; then
    echo "Adding SPI overlay configuration to $CONFIG_FILE..."
    echo "$SPI_OVERLAY" | sudo tee -a "$CONFIG_FILE" > /dev/null
else
    echo "SPI overlay configuration already present in $CONFIG_FILE."
fi

echo "Installation complete. Rebooting now"
sudo reboot