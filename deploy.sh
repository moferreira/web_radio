#!/bin/bash
# Deploy or update web_radio on a headless Debian 13 server.
set -euo pipefail
trap 'printf "ERROR: Deployment failed at line %s.\n" "$LINENO" >&2' ERR

if [[ $EUID -ne 0 ]]; then
    echo "ERROR: Run this script as root." >&2
    exit 1
fi
cd /opt/web_radio
if ! getent passwd web-radio >/dev/null || [[ ! -x /usr/bin/cvlc ]]; then
    echo "ERROR: Run ./install.sh first." >&2
    exit 1
fi

# Check Python syntax without leaving bytecode in the checkout.
python3 -c 'from pathlib import Path; compile(Path("radio.py").read_text(), "radio.py", "exec")'
python3 -B -m unittest -q test_radio.py

# Preserve local configuration and existing station data during upgrades.
if [[ ! -e /etc/web_radio.conf ]]; then
    install -o root -g root -m 0644 web_radio.conf /etc/web_radio.conf
fi
install -d -o web-radio -g web-radio -m 0750 /var/lib/web_radio
install -d -o web-radio -g web-radio -m 0700 /var/lib/web_radio/music
install -d -o web-radio -g web-radio -m 0700 /var/lib/web_radio/firmware
install -d -m 0755 /var/www/html

# Keep one backup of the original Apache default page, outside the web root.
if [[ -f /var/www/html/index.html && ! -e /var/backups/web_radio-original-index.html ]]; then
    install -D -m 0644 /var/www/html/index.html /var/backups/web_radio-original-index.html
fi

install -o root -g root -m 0644 web_radio.service /etc/systemd/system/web_radio.service
install -o root -g root -m 0644 web_radio.apache.conf /etc/apache2/conf-available/web_radio.conf
a2enmod proxy proxy_http env headers
a2enconf web_radio
apache2ctl configtest

systemctl daemon-reload
systemctl enable web_radio.service
systemctl restart web_radio.service

# Wait for the backend to actually respond before replacing the default page.
python3 - <<'PY'
import json
import time
import urllib.request
for _ in range(30):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8765/api/state", timeout=1) as response:
            state = json.load(response)
            print("Radio destination:", state["destination"])
            break
    except (OSError, ValueError, KeyError):
        time.sleep(0.5)
else:
    raise SystemExit("ERROR: Backend not ready. Check journalctl -u web_radio.")
PY

install -o root -g root -m 0644 index.html /var/www/html/index.html
systemctl enable --now apache2
systemctl reload apache2
echo "Play Media installed. Open http://<server-ip>/"
