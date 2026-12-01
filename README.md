# web_radio

Minimal HTTP radio control page for VLC streaming to an ESP32.
Debian 13, Apache2, Python standard library and headless VLC.

## Install / update

Run as root, from the Git checkout at /opt/web_radio:

```sh
cd /opt/web_radio
git pull
./install.sh   # dependencies; first installation only
./deploy.sh
```

Open http://<server-ip>/ in your browser. No HTTPS listener is added.
The page is installed at /var/www/html/index.html; the backend runs as
the dedicated web-radio account on 127.0.0.1:8765, with Apache forwarding
/api/ requests. Do not expose this service to the Internet: there is no
user authentication. Anyone on the permitted LAN can control playback.
The API token prevents ordinary cross-site form requests, not access by
other LAN users. Only trusted radio URLs should be entered.

The first run adds Radio Comercial as an example. Use Add, Edit, Delete,
Play and Stop. Select one radio at a time. Switching radios stops the
previous VLC process. Editing or deleting the playing station stops it.
Closing the browser does not stop playback. The PLAYING indicator means
that the VLC process is running, not that the ESP speaker is connected.
Reload the page for a fresh status snapshot. No automatic polling.
Playback stops when the service or VM restarts.

## Configuration and data

- /etc/web_radio.conf: destination IPv4 and UDP port (defaults to
  192.168.1.104:5004). Edit and run systemctl restart web_radio.
- /var/lib/web_radio/radios.json: saved stations; kept across deployments.
- /var/www/html/index.html: public page, copied from the repository.
- /opt/web_radio/radio.py: Python backend.
- /var/backups/web_radio-original-index.html: original page backup.

The backend starts VLC without a shell using the existing RTP L16
44.1 kHz stereo PCM format. Only HTTP/HTTPS station URLs are accepted.
No changes are needed to the ESP firmware.

```sh
systemctl status web_radio
journalctl -u web_radio -f
```

To update the application, git pull and ./deploy.sh. This restarts the
service and stops any active stream. Local settings and saved stations
are preserved.
