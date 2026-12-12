# rpiinky

This Raspberry Pi app drives Pimoroni Inky displays. The Pi runs [Pimoroni Inky 2.7.1](https://github.com/pimoroni/inky/releases/tag/v2.7.1) in its own Python environment. The [InkyDocker hub](https://github.com/Andersoersted/inkydocker) sends prepared images.

## Update an existing Pi

On each Pi dashboard, select **Update App & Reboot**. The first update from the original installer applies the new dependencies during startup. Keep the Pi online for that step. Later updates install the versions in [requirements.txt](requirements.txt) and check the native imports before rebooting. Normal restarts can run offline.

Open **Display Information** and verify **Pimoroni Inky 2.7.1**, the detected model and resolution. The same version is available in the `inky_version` field at `/display_info` and `/api/v1/info`. Send a photo and confirm the physical refresh completes. Allow time for the panel to finish.

If an older installation is missing the Python headers for building SPI support, run these commands on the Pi.

```bash
sudo apt-get install -y python3-dev build-essential
cd /opt/rpiinky
sudo venv/bin/python sync_dependencies.py
sudo systemctl restart rpiinky
```

## New installation

For a hub-managed Pi, open **Displays → New Pi Setup** in InkyDocker. The [installer](https://github.com/Andersoersted/inky-node) checks out the tested Pi revision and verifies the driver. It installs the required packages without a full distribution upgrade and handles the reboot after configuration.

If configured, the Pi registers on startup and every five minutes. It imports `inky-node.env` from the boot partition once, stores it at `/etc/inky-node/config.env` with mode 600, and removes the boot copy. Use a hub URL that accepts the pairing token and can reach the Pi on port 80. If a separate web login blocks registration, add the Pi by its LAN address. Keep setup files private.

### Standalone install

Use 64-bit Raspberry Pi OS Bookworm or newer with Python 3.11 or newer. The installer upgrades OS packages, enables SPI and I²C, configures the service in `/opt/rpiinky` and reboots the Pi.

```bash
git clone https://github.com/Andersoersted/rpiinky.git
cd rpiinky
sudo bash install.sh
```

The dashboard listens on port 80. Keep the Pi on a trusted network because its administration routes have no login. Add the Pi by address in InkyDocker. For a known panel with an unreadable EEPROM, use `sudo systemctl edit rpiinky` and specify the controller explicitly. For example, for a 7.3-inch Spectra 6 use the following override.

```ini
[Service]
Environment=INKY_DISPLAY=spectra73
```

Restart the service after changing the override. Options are `auto` (default), `impressions73` (seven-colour), `spectra73`, `spectra13`, `spectra40` and `phat` (black).

## Image handling

Dashboard uploads are oriented and cropped at source resolution before resizing. The hub's `/api/v1/display/image` endpoint expects a JPEG or PNG prepared at the panel's native resolution and rotation. It preserves those pixels and rejects mismatched dimensions. The preview updates only after a successful refresh.

Pillow 13 changed the palette conversion used by older Inky controllers. Those panels receive pre-indexed images with the vendor's palette. Spectra 6 and four-colour controllers use the vendor's RGB path.

## Tests

Run `python -m pytest -q` with the application dependencies and pytest installed. The tests use the published Inky driver with simulated board identities and hardware I/O. A physical panel is required to verify refresh timing and colour appearance.

## Managed displays

For a new display, follow the [InkyDocker setup guide](https://github.com/Andersoersted/inkydocker/blob/main/docs/PI_SETUP.md). A managed Pi contacts the hub every 15 seconds. The local web interface on port 80 shows the current photo, connection, display and system status. Anyone on the LAN can view it. Managed displays reject local control requests and take changes from InkyDocker. No port forwarding or SSH access is needed after setup. The previous manual setup remains available for standalone displays.

The hub offers a tested revision on the chosen schedule. The Pi verifies it belongs to the official main branch, prepares dependencies in a separate environment, then restarts the service. If the new revision fails its health check, it restores the prior checkout and environment. The existing screen stays visible. See `journalctl -u rpiinky -u rpiinky-upgrade` for diagnosis.
