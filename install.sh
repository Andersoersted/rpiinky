#!/bin/bash
# Install an authenticated, standalone Pi from the hub's verified release.
set -euo pipefail
: "${INKY_HUB_URL:?Set INKY_HUB_URL to the HTTPS URL of your InkyDocker hub}"
: "${INKY_INSTALLER_SHA256:?Copy the installer SHA-256 from the tested release}"
[[ $INKY_INSTALLER_SHA256 =~ ^[0-9a-f]{64}$ ]]
installer=$(mktemp)
trap 'rm -f "$installer"' EXIT
curl -fsS --retry 2 "${INKY_HUB_URL%/}/device/v1/release/install.sh" -o "$installer"
echo "$INKY_INSTALLER_SHA256  $installer" | sha256sum -c -
sudo INKY_HUB_URL="$INKY_HUB_URL" INKY_INSECURE_LAN="${INKY_INSECURE_LAN:-0}" bash "$installer"
