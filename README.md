# rpiinky

The Pi runs a Rust agent and one supervised Python process for the Pimoroni Inky driver. The agent connects out to InkyDocker, serves a read-only status page on port 80, and saves the last confirmed frame and delivery receipt under `/var/lib/rpiinky`. A scheduled repeat with the same digest and display profile can finish without transferring the frame or refreshing the panel.

The 800 × 480 AC073TC1A advertises `ac073tc1a-png-v1` to the hub. Its worker accepts prepared seven-colour PNGs and writes their verified ink indices directly to the Pimoroni framebuffer. Other panels and older hubs use native-size JPEGs. Both formats are available from the preview endpoint after a successful refresh. Standalone uploads still use local image processing.

## Fresh install

Attach the panel with power disconnected. Write Raspberry Pi OS Lite Bookworm or Trixie with Wi-Fi and SSH configured. Choose **32-bit** for the original Zero or Zero W. On a Zero 2 W either OS works. The installer uses `dpkg --print-architecture` to select the signed ARMv6-compatible armhf or ARM64 binary. No compilation runs on the Pi.

Open **Displays → Add Display** in the hub. Use the guided SSH login or **Hub address and manual SSH option → Get setup command**. Give the Pi the hub's reachable HTTPS URL. After the restart, send a photo from the Library. The Pi keeps its current image through offline boots. Keep the local status page on a private network because it shows the photo.

For standalone operation use the standalone command from the dashboard's authenticated `GET /api/v1/devices/setup-info` response, or supply `INKY_HUB_URL` and the trusted `INKY_INSTALLER_SHA256` from the hub release to `bash install.sh`. With no invitation, setup generates a key in `/etc/rpiinky/local-token`. Use that key in the local web page to send or clear an image. The standalone agent makes no hub connection.

## Operation

- Run `sudo journalctl -u inky-firstboot -u rpiinky -u rpiinky-maintenance -n 100 --no-pager` for diagnostics.
- The systemd service runs as `rpiinky`. The root helper verifies signed releases, prepares a separate environment, switches the current symlink and checks the panel probe. A failed activation restores the previous release. State and previews stay separate.
- To override detection, set `INKY_DISPLAY` in `/etc/rpiinky/agent.env` to one of `auto`, `impressions73`, `spectra73`, `spectra13`, `spectra40` or `phat`. Only choose an explicit controller if you know the model.
- `INKY_WORKER_MODE=warm` is the default. `idle` stops the worker after `INKY_WORKER_IDLE_SECS` (default 60). `on-demand` exits after every operation. Apply changes with `sudo systemctl restart rpiinky` while the panel is idle. Power savings need a meter on real hardware.

## Development

Build the display app for both `armhf` (32-bit Pi OS, including ARMv6) and `arm64` (64-bit Pi OS). The separate InkyDocker hub targets x86-64 (`linux/amd64`) only. Its single Docker image distributes both signed Pi packages.

Use Rust with Cargo and a Python virtual environment. From this checkout run

```sh
cargo build --locked
cargo test --workspace --locked
cargo clippy --workspace --locked --all-targets -- -D warnings
python -m pip install -r requirements-dev.txt
python -m pip install --no-deps inky==2.7.1
python -m pytest -q
```

With a disposable local hub on port 18501, AI tagging off and `INKY_ALLOW_HTTP=true`, run `python tests/measure_delivery.py --trace /tmp/inky.log target/debug/rpiinky`. This creates a temporary paired device and synthetic photo and simulates a panel failure. Use a fresh database. See the sibling InkyDocker project's `docs/NODE_PROTOCOL.md` and `build_pi_setup.py` for the protocol and signing workflow.
