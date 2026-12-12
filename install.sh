#!/usr/bin/env bash
set -euo pipefail

# Ensure the script is running in Bash
if [ -z "${BASH_VERSION:-}" ]; then
    echo "This script must be run using bash."
    exit 1
fi

# Check if the script is run as root
if [ "$(id -u)" -ne 0 ]; then
    echo "Please run this script as root: sudo bash install.sh"
    exit 1
fi

cd "$(dirname "$0")"
export DEBIAN_FRONTEND=noninteractive
apt-get update
if [ "${INKY_PROVISION:-0}" != 1 ]; then
    apt-get upgrade -y
fi

echo "Installing required system packages..."
apt-get install -y \
    python3 python3-dev python3-pip python3-venv \
    libjpeg-dev zlib1g-dev \
    fonts-dejavu \
    git curl \
    build-essential

# Managed nodes take Debian security patches without a distribution upgrade or forced reboot.
if [ "${INKY_MANAGED:-0}" = 1 ]; then
    apt-get install -y unattended-upgrades
    cat > /etc/apt/apt.conf.d/20inky-security <<'APT'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT
    systemctl enable --now apt-daily.timer apt-daily-upgrade.timer
fi

# Enable I2C and SPI interfaces
echo "Enabling I2C interface..."
raspi-config nonint do_i2c 0
echo "Enabling SPI interface..."
raspi-config nonint do_spi 0

# Set application directory
APP_DIR="/opt/rpiinky"
echo "Creating application directory at $APP_DIR..."
mkdir -p "$APP_DIR"

echo "Copying application files to $APP_DIR..."
if [ "$(pwd -P)" != "$APP_DIR" ]; then
    cp -r . "$APP_DIR/"
fi

echo "Creating Python virtual environment..."
python3 -m venv "$APP_DIR/venv"

echo "Installing Python dependencies..."
"$APP_DIR/venv/bin/python" -m pip install --upgrade pip
"$APP_DIR/venv/bin/python" "$APP_DIR/sync_dependencies.py"

echo "Creating systemd service file..."
SERVICE_FILE="/etc/systemd/system/rpiinky.service"
cat <<EOF > "$SERVICE_FILE"
[Unit]
Description=rpiinky Display App
Wants=network-online.target
After=network-online.target

[Service]
User=root
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/app.py
Restart=always
RestartSec=10
Environment=FLASK_APP=app.py
Environment=FLASK_ENV=production

[Install]
WantedBy=multi-user.target
EOF

echo "Reloading systemd daemon and enabling rpiinky service..."
systemctl daemon-reload
systemctl enable rpiinky.service

# Get IP and domain info for the welcome message
IP_ADDR=$(hostname -I | awk '{print $1}')
DOMAIN=$(hostname -d || true)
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
    echo "$SPI_OVERLAY" | tee -a "$CONFIG_FILE" > /dev/null
else
    echo "SPI overlay configuration already present in $CONFIG_FILE."
fi

echo "Installation complete."
if [ "${INKY_PROVISION:-0}" != 1 ]; then
    reboot
fi
