# web_radio

**Play Media** — minimal HTTP radio and playlist control for VLC streaming to an ESP32.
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

The first run adds Radio Comercial as an example. Use Add Radio, Edit,
Delete, Play and Stop. The main list contains radios and saved playlists.
Select one media entry at a time. Switching radios stops the
previous VLC process. Editing or deleting the playing station stops it.
Closing the browser does not stop playback. The PLAYING indicator means
that the VLC process is running, not that the ESP speaker is connected.
Reload the page for a fresh status snapshot. No automatic polling.
Playback stops when the service or VM restarts.

## Music library

Upload one or more local audio/video files using Upload Music. Supported
extensions include MP3, AAC, M4A, FLAC, WAV, OGG, Opus, MP4, MKV and other
common VLC media containers. Files are stored as uploaded, not transcoded
on upload; VLC decodes them during playback and transmits only audio.
Codec support depends on the installed VLC build. Only upload trusted media.

Select tracks with checkboxes, then Play Selected, or choose Play All.
The playlist uses library/upload order by default. Shuffle randomizes
the order once at start; Repeat loops that playlist. Expand Playlist order
to see the submitted playback order. Next requests the
next item using VLC's private Unix control socket. Stop stops radio or
music. Radio and music are mutually exclusive. Delete Selected permanently
removes selected music files; if any are in the active playlist, playback
stops first. Use Refresh to update status after the playlist ends.
Playback and the library do not depend on the browser remaining open.

Uploads are sent sequentially and streamed to disk with progress. Limit:
1 GiB per file, with 256 MiB free disk space reserved. File names are
validated and stored under generated IDs, not user-supplied paths.
The library is private to the service, outside Apache's document root.
No new Python modules or system packages are required.

The music playlist uses one VLC process and persistent stream output,
with a private control socket. A brief transition between tracks may
still occur. When changing from one source/session to another, the service
waits for the ESP's two-second RTP source-lock timeout before starting
the next process. Verify transitions on the actual ESP32.

## Saved playlists

Use Search in Music Library to filter filenames (case- and accent-insensitive).
Selections survive changing the search; Select visible affects only matching
files. Clear selection clears every selection. The count also shows selected
files outside the filter. Play All still plays the entire library.

Select the tracks and click Add to Playlist. Create a named playlist or append
to an existing one. The new or updated playlist appears in the main list.
Tracks are appended in library order without duplicates. Edit a playlist to
rename it, reorder tracks with the arrows, remove references, or append files
selected in Music Library. Save applies the changes; Cancel discards them.
Editing an active playlist does not change the running VLC queue; Play again
to use the updated order. Deleting a playing playlist stops it, but never
deletes media. Deleting library files removes their references from all
playlists. Empty playlists remain available for editing, but cannot be played.
Shuffle and Repeat are selected when starting playback, not saved per playlist.

Named playlists store only track IDs in playlists.json, not copies of media.
Existing radios.json, music.json and the original media files are unchanged
by the upgrade. The playlists catalog is created on the first save.

## ESP receivers

Add, edit and delete named receivers from the ESP Receivers section.
Choose one and click Use Receiver. The existing ESP_IP and ESP_PORT in
/etc/web_radio.conf are imported as Default ESP the first time; after that
receivers.json is authoritative and the active receiver is persisted.
Deleting the active receiver selects the first remaining receiver; at least
one receiver must remain. Only one destination plays at a time.
When the destination changes during playback, VLC is restarted with the
same radio or the same ordered music queue and repeat/shuffle settings.
Music starts again at the beginning of that queue (no seeking). A short
pause is normal. The current ESP firmware always listens on UDP 5004;
changing the server-side port does not reconfigure the device.

### Receiver Stop control

With the matching stream-driven ESP firmware, no Play API is necessary:
RTP starts Bluetooth connection attempts. Explicit Play always starts
a fresh VLC process, even for the current station, so a missed Stop
notification cannot prevent the user from re-arming the receiver.
When Stop is clicked (or a
playing item is deleted/edited), VLC is terminated before the server
sends an empty HTTP POST to the actual receiver's port 80, /api/stop.
Changing receivers also stops the old receiver; changing tracks or stations
on the same receiver does not unnecessarily disconnect Bluetooth.

A normal unexpected Bluetooth disconnection during playback sends an
empty POST to /api/receiver/stop on the RTP source IP (port 80). Both
directions require X-Radio-Control: 1. Apache overwrites X-Radio-Peer
with the actual remote address; the backend accepts notifications only
from the current VLC destination. Receiver-originated Stop does not
send a Stop back. Browser state updates on Refresh (no polling).
Both directions also carry X-Radio-RTP-Port (the RTP source UDP port).
The backend checks this port against the current VLC child's connected
UDP socket and exact destination via Linux /proc; the receiver checks
it against its last accepted RTP source. This helps reject delayed
requests after a new playback begins. Requests received before a new
VLC session are also ignored. Very rare UDP port reuse remains possible;
this is not a cryptographic session identifier. An unqualified server
Stop (e.g. after VLC exits) can only stop a receiver with inactive RTP.
If socket identification fails, an unverified receiver Stop is ignored,
but that RTP source remains suppressed locally; a new Play re-arms it.
This control is intended for a trusted LAN, not authentication or
Internet exposure.

Receiver Stop is best effort, bounded by HTTP timeouts; offline/older
firmware does not prevent VLC from stopping. The new firmware also
disconnects after 30 seconds without RTP. Upgrade the server first,
then the ESP application by OTA; existing receivers and media are kept.

## ESP firmware distribution

Upload Firmware accepts a complete 4 MiB flash image for the original ESP32
with either the legacy single-slot partition layout or the new dual-slot
OTA layout. Give it a version identifier (e.g. the firmware Git commit).
Multiple versions coexist, including previously uploaded images.
Download Full Firmware (USB) provides the original bytes and SHA-256.
For the OTA layout, the server also extracts the exact application
binary using the ESP image segment lengths, padded checksum and appended
SHA-256, checks the project and compatibility marker, and verifies that
the rest of the slot is blank. Download Application (OTA) supplies that
binary, with its own SHA-256 and embedded application version in the UI.
No second upload is required. Only the full image is stored on disk.
Legacy images remain USB-only. The version label is supplied by the uploader.
These are structural/integrity checks, not publisher authentication or
proof that the firmware boots. Use only trusted unsigned build outputs,
not flash dumps, ESP32-S3 or signed/encrypted images.

On the workstation with ESP-IDF 5.5 configured, in esp-radio-transmitter:

```sh
idf.py build
idf.py merge-bin -f raw --fill-flash-size 4MB -o esp-radio-full.bin
```

Upload esp-radio-full.bin from the build command's output path (check
the path printed by idf.py). To flash a downloaded full image on a compatible
4 MiB original ESP32, with the ESP-IDF environment active:

```sh
esptool.py --chip esp32 -p /dev/ttyUSB0 write_flash 0x0 esp-radio-VERSION.bin
```

**Full-image flashing erases all previous Wi-Fi/Bluetooth configuration.**
It is intended for new devices or a deliberate clean installation. Reconfigure
Wi-Fi and Bluetooth using the ESP setup pages afterward. To migrate an
existing configured ESP to OTA while preserving NVS, use the ESP project's
`idf.py flash` USB procedure instead of writing a merged full image.
For an ESP already migrated, select Download Application (OTA) and upload
the downloaded `-ota.bin` in Firmware Update on that ESP's own page.
This preserves settings and the previous application slot. Do not upload
a read_flash dump, which may contain secrets. The media server distributes
files; it does not remotely initiate flashing.

## Configuration and data

- /etc/web_radio.conf: initial IPv4 and UDP port (defaults to 192.168.1.104:5004).
- /var/lib/web_radio/receivers.json: saved receivers and active destination.
- /var/lib/web_radio/firmware.json and firmware/: version metadata and full images.
- /var/lib/web_radio/radios.json: saved stations; kept across deployments.
- /var/lib/web_radio/music.json: music catalog; kept across deployments.
- /var/lib/web_radio/playlists.json: named playlists; kept across deployments.
- /var/lib/web_radio/music/: original media files; kept across deployments.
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
