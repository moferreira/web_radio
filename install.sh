#!/bin/bash
# Install runtime dependencies for web_radio on a headless Debian 13 server.
set -euo pipefail

trap 'printf "ERROR: Installation failed at line %s.\n" "$LINENO" >&2' ERR

if [[ $EUID -ne 0 ]]; then
    echo "ERROR: Run this script as root." >&2
    exit 1
fi

source /etc/os-release
if [[ "${ID:-}" != "debian" || "${VERSION_ID:-}" != "13" ]]; then
    echo "ERROR: Debian 13 is required." >&2
    exit 1
fi

export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y --no-install-recommends \
    apache2 \
    python3 \
    vlc-bin \
    vlc-plugin-base \
    ca-certificates

# VLC refuses to run as root. The future Python service and its VLC child
# will run under this dedicated account.
if ! getent passwd web-radio >/dev/null; then
    useradd --system --user-group --home-dir /var/lib/web_radio \
        --shell /usr/sbin/nologin web-radio
fi

# Persistent station data and VLC configuration, outside the Git checkout.
install -d -o web-radio -g "$(id -gn web-radio)" -m 0750 /var/lib/web_radio

# Apache will proxy HTTP requests to a local Python backend.
a2enmod proxy proxy_http
apache2ctl configtest
systemctl enable --now apache2
systemctl reload apache2

# Check the installed headless player with its intended runtime identity.
runuser -u web-radio -- /usr/bin/cvlc --version >/dev/null
python3 --version

echo "Dependencies installed successfully."
echo "Apache HTTP is ready on port 80. The radio application is not installed yet."
