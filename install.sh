#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo: sudo bash install.sh" >&2
    exit 1
fi

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
APP=/opt/hetzner-manager
CONF=/etc/hetzner-manager
SERVICE=hetzner-manager

if ! command -v systemctl >/dev/null; then
    echo "This installer requires systemd (Ubuntu 22.04/24.04)." >&2
    exit 1
fi

if ! command -v python3 >/dev/null || [[ ! -s /etc/ssl/certs/ca-certificates.crt ]]; then
    apt-get update
    apt-get install -y python3 ca-certificates
fi
python3 -c 'import sys; assert sys.version_info >= (3, 10), "Python 3.10+ required"'

# Tests before modifying an existing deployment.
(cd "$HERE" && python3 -B -m unittest discover -s tests -v)

if ! id "$SERVICE" >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$SERVICE"
fi

# Stop gracefully; the bot finishes any in-progress operation first.
if systemctl is-active --quiet "$SERVICE.service"; then
    systemctl stop "$SERVICE.service"
fi

install -d -o root -g root -m 755 "$APP"
install -d -o "$SERVICE" -g "$SERVICE" -m 700 "$CONF"
install -o root -g root -m 644 "$HERE/bot.py" "$HERE/hetzner.py" "$HERE/extras.py" "$APP/"
if [[ ! -s "$CONF/config.json" ]]; then
    echo "Enter Telegram credentials only. Hetzner API is configured inside the bot."
    python3 -B "$APP/bot.py" --setup
else
    echo "Existing configuration preserved."
fi
chown "$SERVICE:$SERVICE" "$CONF/config.json"
chmod 600 "$CONF/config.json"
install -o root -g root -m 644 "$HERE/hetzner-manager.service" "/etc/systemd/system/$SERVICE.service"
systemctl daemon-reload
systemctl enable --now "$SERVICE.service"
sleep 2
if ! systemctl is-active --quiet "$SERVICE.service"; then
    echo "Service did not start. Check: journalctl -u $SERVICE -n 30" >&2
    exit 1
fi
echo "Installed. Send /start to your bot, then open Settings to add your Hetzner Cloud API token."
echo "Status: systemctl status $SERVICE"
