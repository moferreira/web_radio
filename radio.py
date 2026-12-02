#!/usr/bin/env python3
"""Local web_radio backend. No third-party Python modules."""
import hmac
import http.client
import hashlib
import re
import struct
from functools import reduce
from operator import xor
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import random
import shutil
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, unquote
import uuid

STATE_DIR = Path(os.environ.get("STATE_DIR", "/var/lib/web_radio")).resolve()
STATIONS_FILE = STATE_DIR / "radios.json"
MUSIC_DIR = STATE_DIR / "music"
MUSIC_FILE = STATE_DIR / "music.json"
PLAYLISTS_FILE = STATE_DIR / "playlists.json"
RECEIVERS_FILE = STATE_DIR / "receivers.json"
FIRMWARE_DIR = STATE_DIR / "firmware"
FIRMWARE_FILE = STATE_DIR / "firmware.json"
FIRMWARE_SIZE = 4 * 1024 * 1024
OTA_APP_OFFSET = 0x20000
OTA_SLOT_SIZE = 0x1f0000
OTA_MARKER = b"ESP_RADIO_OTA_LAYOUT_1\x00"
VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
ID_RE = re.compile(r"[0-9a-f]{32}")
PLAYLIST_FILE = STATE_DIR / "current.m3u8"
RC_SOCKET = STATE_DIR / "vlc.sock"
MAX_UPLOAD = 1024 ** 3
DISK_RESERVE = 256 * 1024 ** 2
MEDIA_EXTENSIONS = frozenset(".mp3 .flac .aac .m4a .wav .ogg .oga .opus .wma .aiff .aif .alac .mp2 .ac3 .m4b .mp4 .m4v .mkv .webm .avi .mov .mpeg .mpg .ts .m2ts .wmv .3gp .flv .ogv".split())
ESP_IP = str(ipaddress.IPv4Address(os.environ.get("ESP_IP", "192.168.1.104")))
ESP_PORT = int(os.environ.get("ESP_PORT", "5004"))
if not 1 <= ESP_PORT <= 65535:
    raise ValueError("ESP_PORT must be between 1 and 65535")
API_PORT = 8765
VLC = "/usr/bin/cvlc"
TOKEN = secrets.token_urlsafe(32)


# Match the current VLC child's connected UDP socket, including its
# destination. The source port is an additional stale-request guard.
def rtp_source_ports(process, destination):
    pid = process.pid
    if type(pid) is not int or pid <= 0:
        return set()
    proc = Path("/proc") / str(pid)
    try:
        inodes = set()
        for fd in (proc / "fd").iterdir():
            try:
                target = os.readlink(fd)
            except FileNotFoundError:
                continue
            if target.startswith("socket:[") and target.endswith("]"):
                inodes.add(target[8:-1])
        result = set()
        ip, port = destination
        for name in ("udp", "udp6"):
            try:
                rows = (proc / "net" / name).read_text().splitlines()[1:]
            except FileNotFoundError:
                continue
            for line in rows:
                fields = line.split()
                if len(fields) < 10 or fields[9] not in inodes:
                    continue
                remote, remote_port = fields[2].rsplit(":", 1)
                if int(remote_port, 16) != port:
                    continue
                # Linux prints native-endian 32-bit words in /proc/net.
                raw = b"".join(struct.pack("=I", int(remote[i:i+8], 16))
                               for i in range(0, len(remote), 8))
                address = ipaddress.ip_address(raw)
                if isinstance(address, ipaddress.IPv6Address):
                    address = address.ipv4_mapped
                if address is not None and str(address) == ip:
                    result.add(int(fields[1].rsplit(":", 1)[1], 16))
        return result
    except (OSError, ValueError, struct.error) as exc:
        print(f"Cannot identify VLC RTP socket: {exc}", flush=True)
        return set()


def validate_station(name, url):
    if not isinstance(name, str) or not isinstance(url, str):
        raise ValueError("Name and URL must be strings.")
    name, url = name.strip(), url.strip()
    if not name or len(name) > 120:
        raise ValueError("Enter a radio name (1-120 characters).")
    if len(url) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise ValueError("Enter a valid stream URL.")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ValueError("Use an HTTP or HTTPS stream URL without embedded credentials.")
    # Accessing port also rejects malformed port numbers.
    if parts.port is not None and not 1 <= parts.port <= 65535:
        raise ValueError("Invalid URL port.")
    return name, url


def validate_music_name(name):
    if (not isinstance(name, str) or not name.strip() or len(name.encode("utf-8")) > 240
            or name in (".", "..") or "/" in name or "\\" in name
            or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise ValueError("Invalid media filename.")
    suffix = Path(name).suffix.lower()
    if suffix not in MEDIA_EXTENSIONS:
        raise ValueError("Unsupported media filename extension.")
    return name, suffix


def atomic_json(path, data):
    temp = path.with_suffix(".tmp")
    try:
        with temp.open("w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def validate_receiver(name, ip, port):
    if (not isinstance(name, str) or not name.strip() or len(name.strip()) > 120
            or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise ValueError("Enter a receiver name (1-120 characters).")
    if not isinstance(ip, str):
        raise ValueError("Enter an IPv4 address.")
    address = ipaddress.IPv4Address(ip.strip())
    if (address.is_unspecified or address.is_loopback or address.is_multicast
            or address.is_reserved or address.is_link_local
            or address == ipaddress.IPv4Address("255.255.255.255")):
        raise ValueError("Enter a unicast IPv4 address for an ESP receiver.")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("UDP port must be between 1 and 65535.")
    return name.strip(), str(address), port


def image_header(data, offset):
    if (offset + 24 > len(data) or data[offset] != 0xe9
            or not 1 <= data[offset+1] <= 16):
        raise ValueError("Missing ESP32 bootloader or application image.")
    if data[offset+12:offset+14] != b"\x00\x00":
        raise ValueError("Expected the original ESP32 chip target.")


def ota_application(data):
    """Extract the exact unsigned ESP-IDF app image, without flash padding."""
    slot = memoryview(data)[OTA_APP_OFFSET:OTA_APP_OFFSET+OTA_SLOT_SIZE]
    image_header(slot, 0)
    if (struct.unpack_from("<I", slot, 32)[0] != 0xabcd5432
            or bytes(slot[80:112]).split(b"\0", 1)[0] != b"esp_radio_transmitter"
            or bytes(slot[288:288+len(OTA_MARKER)]) != OTA_MARKER):
        raise ValueError("Expected an OTA-capable ESP Radio Transmitter application.")
    # All normal project builds append the ESP image SHA-256. Do not
    # infer an app length by stripping 0xff: a valid hash may end in 0xff.
    if slot[23] != 1:
        raise ValueError("The OTA application must contain its ESP image hash.")
    pos, checksum = 24, 0xef
    for index in range(slot[1]):
        if pos + 8 > len(slot):
            raise ValueError("Truncated application segment header.")
        _, length = struct.unpack_from("<II", slot, pos)
        pos += 8
        if length % 4 or length > len(slot) - pos:
            raise ValueError("Invalid application segment length.")
        if index == 0 and length < 256 + len(OTA_MARKER):
            raise ValueError("Missing application compatibility descriptor.")
        checksum = reduce(xor, slot[pos:pos+length], checksum)
        pos += length
    # The checksum is the last byte of a padded 16-byte boundary.
    end = (pos + 16) & ~15
    if end + 32 > len(slot) or slot[end-1] != checksum:
        raise ValueError("Application checksum mismatch.")
    if hashlib.sha256(slot[:end]).digest() != bytes(slot[end:end+32]):
        raise ValueError("Application image SHA-256 mismatch.")
    if bytes(slot[end+32:]) != b"\xff" * (len(slot)-end-32):
        raise ValueError("Unexpected data after application image; use unsigned build outputs.")
    return bytes(slot[:end+32])


def validate_firmware(data):
    # This project uses 4 MiB original ESP32 images at address 0x0.
    # Accept legacy full images, but offer OTA only for the new layout.
    if len(data) != FIRMWARE_SIZE:
        raise ValueError("Use a complete 4 MiB merged ESP32 flash image.")
    if data[:0x1000] != b"\xff" * 0x1000:
        raise ValueError("Expected an image starting at flash address 0x0.")
    image_header(data, 0x1000)
    common = [(1, 2, 0x9000, 0x6000), (1, 1, 0xf000, 0x1000)]
    legacy = common + [(0, 0, 0x10000, 0x3f0000)]
    ota = common + [(1, 0, 0x10000, 0x2000),
                    (0, 0x10, OTA_APP_OFFSET, OTA_SLOT_SIZE),
                    (0, 0x11, 0x210000, OTA_SLOT_SIZE)]
    entries = []
    for index in range(6):
        magic, kind, subtype, offset, size = struct.unpack_from("<HBBII", data, 0x8000 + 32*index)
        if magic != 0x50aa:
            if magic not in (0xffff, 0xebeb):
                raise ValueError("Invalid partition table.")
            break
        entries.append((kind, subtype, offset, size))
    if entries not in (legacy, ota):
        raise ValueError("Partition layout does not match ESP Radio Transmitter.")
    if data[0x9000:0x10000] != b"\xff" * 0x7000:
        raise ValueError("NVS/PHY partitions must be blank. Merge build outputs, not a device flash dump.")
    if entries == legacy:
        image_header(data, 0x10000)
        return {"layout": "legacy", "app_size": 0, "app_sha256": None}
    if (data[0x10000:OTA_APP_OFFSET] != b"\xff" * (OTA_APP_OFFSET-0x10000)
            or data[0x210000:] != b"\xff" * OTA_SLOT_SIZE):
        raise ValueError("OTA metadata and the second app slot must be blank. Merge build outputs.")
    app = ota_application(data)
    version = app[48:80].split(b"\0", 1)[0].decode("utf-8", errors="replace")
    return {"layout": "ota", "app_size": len(app),
            "app_sha256": hashlib.sha256(app).hexdigest(),
            "app_version": version}


class Radio:
    def __init__(self):
        self.stations = []
        self.process = None
        self.current = None
        self.current_playlist = None
        self.queue = []
        self.repeat = False
        self.shuffle = False
        self.stopped_at = 0.0
        self.started_at = 0.0
        self.process_destination = None
        self.lock = threading.RLock()
        self.upload_lock = threading.Lock()
        self.load_receivers()
        self.load_firmware()
        MUSIC_DIR.mkdir(mode=0o700, exist_ok=True)
        for temp in MUSIC_DIR.glob(".upload-*.tmp"):
            temp.unlink(missing_ok=True)
        self.music = []
        if MUSIC_FILE.exists():
            records = json.loads(MUSIC_FILE.read_text(encoding="utf-8"))
            if not isinstance(records, list):
                raise ValueError("Invalid music.json")
            seen = set()
            for item in records:
                if not isinstance(item, dict):
                    raise ValueError("Invalid media record")
                name, suffix = validate_music_name(item["name"])
                ident = item["id"]
                if (not isinstance(ident, str) or len(ident) != 32
                        or any(c not in "0123456789abcdef" for c in ident)
                        or ident in seen or item["file"] != ident + suffix):
                    raise ValueError("Invalid media ID or stored filename")
                seen.add(ident)
                path = MUSIC_DIR / item["file"]
                if path.is_file() and not path.is_symlink():
                    self.music.append(item)
                else:
                    print(f"Missing media: {name}", flush=True)
        if STATIONS_FILE.exists():
            self.stations = json.loads(STATIONS_FILE.read_text(encoding="utf-8"))
            if not isinstance(self.stations, list):
                raise ValueError("Invalid radios.json")
            seen = set()
            for item in self.stations:
                if not isinstance(item, dict):
                    raise ValueError("Invalid station")
                validate_station(item["name"], item["url"])
                if not isinstance(item["id"], str) or item["id"] in seen:
                    raise ValueError("Invalid or duplicate station ID")
                seen.add(item["id"])
        else:
            self.save([{"id": uuid.uuid4().hex, "name": "Radio Comercial",
                        "url": "https://stream-icy.bauermedia.pt/comercial.aac"}])

        self.playlists = []
        if PLAYLISTS_FILE.exists():
            records = json.loads(PLAYLISTS_FILE.read_text(encoding="utf-8"))
            if not isinstance(records, list):
                raise ValueError("Invalid playlists.json")
            seen_ids, seen_names = set(), set()
            valid_tracks = {item["id"] for item in self.music}
            for item in records:
                if not isinstance(item, dict):
                    raise ValueError("Invalid playlist")
                ident, name, ids = item["id"], item["name"], item["ids"]
                name = self.playlist_name(name)
                if (not isinstance(ident, str) or len(ident) != 32
                        or any(c not in "0123456789abcdef" for c in ident)
                        or ident in seen_ids or name.casefold() in seen_names
                        or not isinstance(ids, list)
                        or not all(isinstance(i, str) for i in ids)
                        or len(set(ids)) != len(ids)):
                    raise ValueError("Invalid or duplicate playlist")
                seen_ids.add(ident)
                seen_names.add(name.casefold())
                kept = [i for i in ids if i in valid_tracks]
                if len(kept) != len(ids):
                    print(f"Playlist {name}: unavailable media references omitted", flush=True)
                self.playlists.append({"id": ident, "name": name, "ids": kept})

    def load_receivers(self):
        if RECEIVERS_FILE.exists():
            data = json.loads(RECEIVERS_FILE.read_text(encoding="utf-8"))
            records, active = data["receivers"], data["active"]
            if not isinstance(records, list) or not records:
                raise ValueError("Invalid receivers.json")
            seen = set()
            self.receivers = []
            for item in records:
                ident = item["id"]
                if not isinstance(ident, str) or not ID_RE.fullmatch(ident) or ident in seen:
                    raise ValueError("Invalid receiver ID")
                seen.add(ident)
                name, ip, port = validate_receiver(item["name"], item["ip"], item["port"])
                self.receivers.append({"id": ident, "name": name, "ip": ip, "port": port})
            if active not in seen:
                raise ValueError("Invalid active receiver")
            self.active_receiver = active
        else:
            name, ip, port = validate_receiver("Default ESP", ESP_IP, ESP_PORT)
            ident = uuid.uuid4().hex
            self.save_receivers([{"id": ident, "name": name, "ip": ip, "port": port}], ident)

    def save_receivers(self, records, active):
        atomic_json(RECEIVERS_FILE, {"receivers": records, "active": active})
        self.receivers, self.active_receiver = records, active

    def find_receiver(self, ident):
        for item in self.receivers:
            if item["id"] == ident:
                return item
        raise ValueError("Select an existing receiver.")

    def destination(self):
        item = self.find_receiver(self.active_receiver)
        return item["ip"], item["port"]

    def restart_for_destination(self, old_destination):
        if self.destination() == old_destination:
            return
        self.reap()
        if self.process is None:
            return
        station, playlist = self.current, self.current_playlist
        queue, shuffle, repeat = list(self.queue), self.shuffle, self.repeat
        self.stop()
        if station is not None:
            self.play(station)
        elif queue:
            # Preserve the already chosen order, including a shuffled order.
            self.play_music(queue, False, repeat)
            self.shuffle = shuffle
            self.current_playlist = playlist

    def receiver_action(self, data):
        action, ident = data.get("action"), data.get("id")
        old = self.destination()
        if action in ("add_receiver", "edit_receiver"):
            name, ip, port = validate_receiver(data.get("name"), data.get("ip"), data.get("port"))
            if action == "add_receiver":
                records = self.receivers + [{"id": uuid.uuid4().hex, "name": name, "ip": ip, "port": port}]
            else:
                self.find_receiver(ident)
                records = [{"id": ident, "name": name, "ip": ip, "port": port}
                           if item["id"] == ident else item for item in self.receivers]
            self.save_receivers(records, self.active_receiver)
        elif action == "select_receiver":
            self.find_receiver(ident)
            self.save_receivers(self.receivers, ident)
        elif action == "delete_receiver":
            self.find_receiver(ident)
            if len(self.receivers) == 1:
                raise ValueError("Keep at least one receiver.")
            records = [item for item in self.receivers if item["id"] != ident]
            active = records[0]["id"] if ident == self.active_receiver else self.active_receiver
            self.save_receivers(records, active)
        else:
            raise ValueError("Unknown receiver action.")
        self.restart_for_destination(old)

    def load_firmware(self):
        FIRMWARE_DIR.mkdir(mode=0o700, exist_ok=True)
        for temp in FIRMWARE_DIR.glob(".upload-*.tmp"):
            temp.unlink(missing_ok=True)
        self.firmware = []
        if not FIRMWARE_FILE.exists():
            return
        records = json.loads(FIRMWARE_FILE.read_text(encoding="utf-8"))
        if not isinstance(records, list):
            raise ValueError("Invalid firmware.json")
        ids, versions = set(), set()
        for item in records:
            ident, version = item["id"], item["version"]
            if (not isinstance(ident, str) or not ID_RE.fullmatch(ident) or ident in ids
                    or not isinstance(version, str) or not VERSION_RE.fullmatch(version)
                    or version.casefold() in versions
                    or item["size"] != FIRMWARE_SIZE
                    or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])):
                raise ValueError("Invalid firmware record")
            ids.add(ident)
            versions.add(version.casefold())
            path = FIRMWARE_DIR / (ident + ".bin")
            if path.is_file() and not path.is_symlink() and path.stat().st_size == FIRMWARE_SIZE:
                # Records from the pre-OTA server are all legacy images.
                layout = item.get("layout", "legacy")
                if layout not in ("legacy", "ota"):
                    raise ValueError("Invalid firmware layout")
                if layout == "ota":
                    if (type(item.get("app_size")) is not int
                            or not 0 < item["app_size"] <= OTA_SLOT_SIZE
                            or not isinstance(item.get("app_sha256"), str)
                            or not re.fullmatch(r"[0-9a-f]{64}", item["app_sha256"])):
                        raise ValueError("Invalid OTA application metadata")
                else:
                    item = {**item, "layout": "legacy", "app_size": 0, "app_sha256": None}
                self.firmware.append(item)

    def upload_firmware(self, version, data):
        if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
            raise ValueError("Version: use 1-64 letters, digits, dots, underscores or hyphens.")
        metadata = validate_firmware(data)
        if any(item["version"].casefold() == version.casefold() for item in self.firmware):
            raise ValueError("That firmware version already exists.")
        if shutil.disk_usage(FIRMWARE_DIR).free < FIRMWARE_SIZE + DISK_RESERVE:
            raise ValueError("Not enough disk space (256 MiB reserve).")
        ident = uuid.uuid4().hex
        target = FIRMWARE_DIR / (ident + ".bin")
        temp = FIRMWARE_DIR / (".upload-" + ident + ".tmp")
        item = {"id": ident, "version": version, "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "uploaded": datetime.now(timezone.utc).isoformat(timespec="seconds"), **metadata}
        records = self.firmware + [item]
        try:
            with temp.open("xb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, target)
            try:
                atomic_json(FIRMWARE_FILE, records)
            except Exception:
                target.unlink(missing_ok=True)
                raise
            self.firmware = records
        finally:
            temp.unlink(missing_ok=True)

    def find_firmware(self, ident):
        for item in self.firmware:
            if item["id"] == ident:
                return item
        raise ValueError("Select an existing firmware version.")

    def delete_firmware(self, ident):
        self.find_firmware(ident)
        records = [item for item in self.firmware if item["id"] != ident]
        atomic_json(FIRMWARE_FILE, records)
        self.firmware = records
        (FIRMWARE_DIR / (ident + ".bin")).unlink(missing_ok=True)

    @staticmethod
    def playlist_name(name):
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise ValueError("Enter a playlist name (1-120 characters).")
        name = name.strip()
        if any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise ValueError("Invalid playlist name.")
        return name

    def playlist_ids(self, ids, allow_empty=False):
        if (not isinstance(ids, list) or (not ids and not allow_empty)
                or not all(isinstance(i, str) for i in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("Select distinct music files.")
        valid = {item["id"] for item in self.music}
        if any(i not in valid for i in ids):
            raise ValueError("A music file no longer exists. Refresh and retry.")
        return list(ids)

    def find_playlist(self, ident):
        for item in self.playlists:
            if item["id"] == ident:
                return item
        raise ValueError("Select an existing playlist.")

    def save_playlists(self, records):
        atomic_json(PLAYLISTS_FILE, records)
        self.playlists = records

    def check_playlist_name(self, name, ident=None):
        name = self.playlist_name(name)
        if any(p["id"] != ident and p["name"].casefold() == name.casefold()
               for p in self.playlists):
            raise ValueError("A playlist with that name already exists.")
        return name

    def create_playlist(self, name, ids):
        name = self.check_playlist_name(name)
        ids = self.playlist_ids(ids)
        self.save_playlists(self.playlists + [
            {"id": uuid.uuid4().hex, "name": name, "ids": ids}
        ])

    def edit_playlist(self, ident, name, ids, original):
        item = self.find_playlist(ident)
        # Prevent a stale browser from overwriting a more recent edit.
        if original != item:
            raise ValueError("Playlist changed. Refresh and open it again.")
        name = self.check_playlist_name(name, ident)
        ids = self.playlist_ids(ids, allow_empty=True)
        self.save_playlists([
            {"id": ident, "name": name, "ids": ids} if p["id"] == ident else p
            for p in self.playlists
        ])

    def append_playlist(self, ident, ids):
        item = self.find_playlist(ident)
        ids = self.playlist_ids(ids)
        merged = list(dict.fromkeys(item["ids"] + ids))
        self.save_playlists([
            {**p, "ids": merged} if p["id"] == ident else p
            for p in self.playlists
        ])

    def delete_playlist(self, ident):
        self.find_playlist(ident)
        self.save_playlists([p for p in self.playlists if p["id"] != ident])
        if self.current_playlist == ident:
            self.stop()

    def play_playlist(self, ident, shuffle=False, repeat=False):
        item = self.find_playlist(ident)
        self.play_music(item["ids"], shuffle, repeat)
        self.current_playlist = ident

    def save(self, stations):
        atomic_json(STATIONS_FILE, stations)
        self.stations = stations

    def save_music(self, records):
        atomic_json(MUSIC_FILE, records)
        self.music = records

    def find_music(self, ident):
        for item in self.music:
            if item["id"] == ident:
                return item
        raise ValueError("Select an existing music file.")

    def upload(self, name, length, source):
        name, suffix = validate_music_name(name)
        if not 0 < length <= MAX_UPLOAD:
            raise ValueError("File must be between 1 byte and 1 GiB.")
        if not self.upload_lock.acquire(blocking=False):
            raise ValueError("Another upload is in progress. Try again.")
        ident = uuid.uuid4().hex
        stored = ident + suffix
        temp = MUSIC_DIR / (".upload-" + ident + ".tmp")
        target = MUSIC_DIR / stored
        try:
            if shutil.disk_usage(MUSIC_DIR).free < length + DISK_RESERVE:
                raise ValueError("Not enough disk space (256 MiB reserve).")
            with temp.open("xb") as file:
                remaining = length
                while remaining:
                    chunk = source.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("Incomplete upload.")
                    file.write(chunk)
                    remaining -= len(chunk)
                file.flush()
                os.fsync(file.fileno())
            with self.lock:
                os.replace(temp, target)
                try:
                    self.save_music(self.music + [{"id": ident, "name": name,
                                                   "file": stored, "size": length}])
                except Exception:
                    target.unlink(missing_ok=True)
                    raise
                return self.state()
        finally:
            try:
                temp.unlink(missing_ok=True)
            finally:
                self.upload_lock.release()

    def find(self, station_id):
        for station in self.stations:
            if station["id"] == station_id:
                return station
        raise ValueError("Select an existing radio.")

    def reap(self):
        if self.process is not None and self.process.poll() is not None:
            print(f"VLC exited: {self.process.returncode}", flush=True)
            self.process = None
            self.process_destination = None
            self.started_at = 0.0
            self.current = None
            self.current_playlist = None
            self.queue = []
            self.repeat = self.shuffle = False
            self.stopped_at = time.monotonic()
            RC_SOCKET.unlink(missing_ok=True)
            PLAYLIST_FILE.unlink(missing_ok=True)

    @staticmethod
    def notify_receiver_stop(destination, source_ports=()):
        # Best effort. An unqualified STOP is only accepted by the new
        # ESP when RTP is already inactive. No persistent connection.
        for port in sorted(source_ports) or [0]:
            conn = http.client.HTTPConnection(destination[0], 80, timeout=1.5)
            try:
                headers = {"X-Radio-Control": "1", "Connection": "close"}
                if port:
                    headers["X-Radio-RTP-Port"] = str(port)
                conn.request("POST", "/api/stop", body=b"", headers=headers)
                response = conn.getresponse()
                if response.status != 200:
                    print(f"Receiver Stop {destination[0]}: HTTP {response.status}", flush=True)
            except (OSError, http.client.HTTPException) as exc:
                print(f"Receiver Stop {destination[0]}: {exc}", flush=True)
            finally:
                conn.close()

    def receiver_stop(self, peer, received_at, source_port):
        """Called under lock; do not echo Stop back to the receiver."""
        self.reap()
        if self.process is None or self.process_destination is None:
            return False
        if peer != self.process_destination[0]:
            raise PermissionError("Not the active receiver.")
        # Requests received before a newly started VLC process cannot stop it.
        if received_at < self.started_at:
            return False
        if source_port not in rtp_source_ports(self.process, self.process_destination):
            print(f"Ignored stale or unverified receiver Stop from {peer}, "
                  f"RTP port {source_port}", flush=True)
            return False
        self.stop(notify=False)
        print(f"Playback stopped by receiver {peer}", flush=True)
        return True

    def stop(self, notify=True):
        destination = self.process_destination
        source_ports = set()
        if self.process is not None:
            if self.process.poll() is None:
                if notify and destination is not None:
                    source_ports = rtp_source_ports(self.process, destination)
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            self.process = None
            self.stopped_at = time.monotonic()
        self.process_destination = None
        self.started_at = 0.0
        self.current = None
        self.current_playlist = None
        self.queue = []
        self.repeat = self.shuffle = False
        RC_SOCKET.unlink(missing_ok=True)
        PLAYLIST_FILE.unlink(missing_ok=True)
        # Terminate VLC first, then ask its actual receiver to disconnect.
        if notify and destination is not None:
            self.notify_receiver_stop(destination, source_ports)

    def wait_sender_release(self):
        # The ESP locks a sender's IP, source port and SSRC for two seconds.
        delay = 2.1 - (time.monotonic() - self.stopped_at)
        if self.stopped_at and delay > 0:
            time.sleep(delay)

    def play(self, station_id):
        station = self.find(station_id)
        self.reap()
        # Explicit Play always creates a fresh RTP session, including
        # replaying the same station after a missed receiver notification.
        # A same-receiver station change is not a user Stop; keep Bluetooth
        # connected across the existing 2.1 s RTP source-release interval.
        self.stop(notify=False)
        self.wait_sender_release()
        ip, port = self.destination()
        sout = ("#transcode{acodec=s16b,samplerate=44100,channels=2}"
                f":rtp{{dst={ip},port={port}}}")
        # Argument list, not a shell. Only HTTP(S) URLs can be saved.
        self.process = subprocess.Popen(
            [VLC, "--no-video", "--no-one-instance", "--play-and-exit",
             "--sout", sout, station["url"]],
            stdin=subprocess.DEVNULL,
            cwd=STATE_DIR,
        )
        self.process_destination = (ip, port)
        self.started_at = time.monotonic()
        self.current = station_id
        print(f"VLC started for station {station_id}, pid={self.process.pid}", flush=True)

    def play_music(self, ids, shuffle=False, repeat=False):
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise ValueError("Select music files.")
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate playlist entries.")
        if not isinstance(shuffle, bool) or not isinstance(repeat, bool):
            raise ValueError("Invalid playlist options.")
        tracks = [self.find_music(ident) for ident in ids]
        for item in tracks:
            path = MUSIC_DIR / item["file"]
            if not path.is_file() or path.is_symlink():
                raise ValueError("A music file is missing.")
        if shuffle:
            random.shuffle(tracks)
        self.stop(notify=False)
        self.wait_sender_release()
        # Keep one VLC process and one stream output for the whole playlist.
        # Only server-generated absolute file URIs are written to the M3U.
        PLAYLIST_FILE.write_text(
            "#EXTM3U\n" + "".join((MUSIC_DIR / item["file"]).as_uri() + "\n"
                                  for item in tracks), encoding="utf-8")
        ip, port = self.destination()
        sout = ("#transcode{vcodec=none,acodec=s16b,samplerate=44100,channels=2}"
                f":gather:rtp{{dst={ip},port={port}}}")
        try:
            self.process = subprocess.Popen(
                [VLC, "--no-video", "--no-sout-video", "--no-sout-spu",
                 "--no-one-instance", "--play-and-exit", "--sout-keep",
                 "--no-random", "--no-repeat", "--loop" if repeat else "--no-loop",
                 "--extraintf=oldrc", "--rc-fake-tty", f"--rc-unix={RC_SOCKET}",
                 "--sout", sout, str(PLAYLIST_FILE)],
                stdin=subprocess.DEVNULL, cwd=STATE_DIR,
            )
        except OSError:
            PLAYLIST_FILE.unlink(missing_ok=True)
            raise
        self.process_destination = (ip, port)
        self.started_at = time.monotonic()
        self.queue = [item["id"] for item in tracks]
        self.shuffle, self.repeat = shuffle, repeat
        print(f"VLC playlist started: {len(tracks)} tracks, pid={self.process.pid}", flush=True)

    def next_track(self):
        self.reap()
        if not self.queue or self.process is None:
            raise ValueError("No music playlist is running.")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(2)
                conn.connect(str(RC_SOCKET))
                conn.sendall(b"next\n")
                reply = b""
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and len(reply) < 8192:
                    conn.settimeout(max(0.01, deadline - time.monotonic()))
                    chunk = conn.recv(1024)
                    if not chunk:
                        break
                    reply += chunk
                    if b"next: returned 0" in reply:
                        return
                    if b"next: returned" in reply or b"Unknown command" in reply:
                        break
        except OSError as exc:
            raise ValueError("VLC control not ready or no longer running. Refresh and retry.") from exc
        # The final track may have ended while VLC processed Next.
        self.reap()
        if self.process is not None:
            raise ValueError("VLC did not confirm the Next command.")

    def delete_music(self, ids):
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise ValueError("Select music files.")
        ids = set(ids)
        tracks = [self.find_music(ident) for ident in ids]
        if ids.intersection(self.queue):
            self.stop()
        # Remove playlist references before removing catalog entries or files.
        updated = [{**p, "ids": [i for i in p["ids"] if i not in ids]}
                   for p in self.playlists]
        if updated != self.playlists:
            self.save_playlists(updated)
        self.save_music([item for item in self.music if item["id"] not in ids])
        for item in tracks:
            (MUSIC_DIR / item["file"]).unlink(missing_ok=True)

    def state(self):
        self.reap()
        ip, port = self.destination()
        return {"stations": self.stations, "playing": self.current,
                "receivers": self.receivers, "active_receiver": self.active_receiver,
                "firmware": self.firmware, "firmware_size": FIRMWARE_SIZE,
                "playlists": self.playlists, "playing_playlist": self.current_playlist,
                "music": [{k: item[k] for k in ("id", "name", "size")} for item in self.music],
                "queue": self.queue, "repeat": self.repeat, "shuffle": self.shuffle,
                "max_upload": MAX_UPLOAD,
                "destination": f"{ip}:{port}", "token": TOKEN}

    def action(self, data):
        action = data.get("action")
        station_id = data.get("id")
        if action in ("add", "edit"):
            name, url = validate_station(data.get("name"), data.get("url"))
            if action == "add":
                self.save(self.stations + [{"id": uuid.uuid4().hex, "name": name, "url": url}])
            else:
                self.find(station_id)
                self.save([{"id": station_id, "name": name, "url": url}
                           if item["id"] == station_id else item for item in self.stations])
                # An edited active station must be explicitly played again.
                if self.current == station_id:
                    self.stop()
        elif action == "delete":
            self.find(station_id)
            self.save([item for item in self.stations if item["id"] != station_id])
            if self.current == station_id:
                self.stop()
        elif action == "play":
            self.play(station_id)
        elif action in ("add_receiver", "edit_receiver", "select_receiver", "delete_receiver"):
            self.receiver_action(data)
        elif action == "delete_firmware":
            self.delete_firmware(station_id)
        elif action == "create_playlist":
            self.create_playlist(data.get("name"), data.get("ids"))
        elif action == "edit_playlist":
            self.edit_playlist(station_id, data.get("name"), data.get("ids"), data.get("original"))
        elif action == "append_playlist":
            self.append_playlist(station_id, data.get("ids"))
        elif action == "delete_playlist":
            self.delete_playlist(station_id)
        elif action == "play_playlist":
            self.play_playlist(station_id, data.get("shuffle", False), data.get("repeat", False))
        elif action == "play_music":
            self.play_music(data.get("ids"), data.get("shuffle", False), data.get("repeat", False))
        elif action == "delete_music":
            self.delete_music(data.get("ids"))
        elif action == "next":
            self.next_track()
        elif action == "stop":
            destination = self.process_destination
            self.stop()
            # VLC may have exited before the user presses Stop. Still
            # disconnect the selected receiver if it has our RTP source.
            if destination is None:
                self.notify_receiver_stop(self.destination())
        else:
            raise ValueError("Unknown action.")
        return self.state()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def reply(self, status, data):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        app_prefix = "/api/firmware/app/download/"
        if self.path.startswith(app_prefix):
            return self.download_firmware(self.path[len(app_prefix):], application=True)
        prefix = "/api/firmware/download/"
        if self.path.startswith(prefix):
            return self.download_firmware(self.path[len(prefix):])
        if self.path != "/api/state":
            return self.reply(404, {"error": "Not found."})
        with self.server.radio.lock:
            result = self.server.radio.state()
        self.reply(200, result)

    def download_firmware(self, ident, application=False):
        if not ID_RE.fullmatch(ident):
            return self.reply(404, {"error": "Not found."})
        try:
            with self.server.radio.lock:
                item = self.server.radio.find_firmware(ident)
                data = (FIRMWARE_DIR / (ident + ".bin")).read_bytes()
                if len(data) != FIRMWARE_SIZE or hashlib.sha256(data).hexdigest() != item["sha256"]:
                    return self.reply(500, {"error": "Stored firmware failed integrity check."})
                if application:
                    if item.get("layout") != "ota":
                        return self.reply(404, {"error": "This version has no OTA application."})
                    data = data[OTA_APP_OFFSET:OTA_APP_OFFSET+item["app_size"]]
                    if hashlib.sha256(data).hexdigest() != item["app_sha256"]:
                        return self.reply(500, {"error": "Stored application failed integrity check."})
        except (ValueError, FileNotFoundError):
            return self.reply(404, {"error": "Firmware not found."})
        except OSError:
            return self.reply(500, {"error": "Cannot read firmware."})
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        suffix = "-ota" if application else ""
        self.send_header("Content-Disposition", f'attachment; filename="esp-radio-{item["version"]}{suffix}.bin"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def receiver_stop_request(self):
        # Apache overwrites X-Radio-Peer with the actual TCP peer. The
        # backend is loopback-only. A custom header blocks ordinary
        # cross-origin browser forms; this remains a trusted-LAN protocol.
        received_at = time.monotonic()
        if self.headers.get("X-Radio-Control") != "1":
            return self.reply(403, {"error": "Receiver control header required."})
        if self.headers.get("Content-Length", "0") != "0" or self.headers.get("Transfer-Encoding"):
            return self.reply(400, {"error": "Expected an empty request."})
        try:
            peer = str(ipaddress.IPv4Address(self.headers.get("X-Radio-Peer", "")))
        except ValueError:
            return self.reply(403, {"error": "Missing receiver address."})
        source_port = self.headers.get("X-Radio-RTP-Port", "")
        if not re.fullmatch(r"[0-9]{1,5}", source_port) or not 1 <= int(source_port) <= 65535:
            return self.reply(400, {"error": "Invalid RTP source port."})
        try:
            with self.server.radio.lock:
                stopped = self.server.radio.receiver_stop(peer, received_at, int(source_port))
        except PermissionError:
            return self.reply(403, {"error": "Not the active receiver."})
        except OSError as exc:
            print(f"Receiver Stop failed: {exc}", flush=True)
            return self.reply(500, {"error": "Stop failed."})
        self.reply(200, {"stopped": stopped})

    def do_POST(self):
        if self.path == "/api/receiver/stop":
            return self.receiver_stop_request()
        if self.path not in ("/api/action", "/api/upload", "/api/firmware/upload"):
            return self.reply(404, {"error": "Not found."})
        token = self.headers.get("X-Radio-Token", "")
        if not hmac.compare_digest(token.encode("utf-8"), TOKEN.encode("ascii")):
            return self.reply(403, {"error": "Session expired. Refresh the page."})
        if self.path == "/api/upload":
            return self.do_upload()
        if self.path == "/api/firmware/upload":
            return self.do_firmware_upload()
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "Expected JSON."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1024 * 1024:
                return self.reply(400, {"error": "Invalid request size."})
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete request.")
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError("Invalid request.")
            with self.server.radio.lock:
                result = self.server.radio.action(data)
        except (ValueError, UnicodeError) as exc:
            return self.reply(400, {"error": str(exc)})
        except OSError as exc:
            print(f"Operation failed: {exc}", flush=True)
            return self.reply(500, {"error": "Operation failed. Check the service log."})
        self.reply(200, result)

    def do_firmware_upload(self):
        if self.headers.get_content_type() != "application/octet-stream":
            return self.reply(415, {"error": "Expected a binary flash image."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length != FIRMWARE_SIZE:
                return self.reply(400, {"error": "Use a complete 4 MiB merged flash image."})
            self.request.settimeout(60)
            data = self.rfile.read(length)
            version = self.headers.get("X-Firmware-Version", "")
            with self.server.radio.lock:
                self.server.radio.upload_firmware(version, data)
                result = self.server.radio.state()
        except (ValueError, UnicodeError) as exc:
            return self.reply(400, {"error": str(exc)})
        except OSError as exc:
            print(f"Firmware upload failed: {exc}", flush=True)
            return self.reply(500, {"error": "Firmware upload failed."})
        self.reply(200, result)

    def do_upload(self):
        if self.headers.get_content_type() != "application/octet-stream":
            return self.reply(415, {"error": "Expected a binary media file."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_UPLOAD:
                return self.reply(413, {"error": "Maximum file size is 1 GiB."})
            name = unquote(self.headers.get("X-Filename", ""), errors="strict")
            self.request.settimeout(60)
            result = self.server.radio.upload(name, length, self.rfile)
        except (ValueError, UnicodeError) as exc:
            return self.reply(400, {"error": str(exc)})
        except OSError as exc:
            print(f"Upload failed: {exc}", flush=True)
            return self.reply(500, {"error": "Upload failed. Check disk space and service log."})
        self.reply(200, result)


def main():
    radio = Radio()
    server = ThreadingHTTPServer(("127.0.0.1", API_PORT), Handler)
    server.radio = radio
    server.timeout = 1

    def shutdown(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    ip, port = radio.destination()
    print(f"web_radio ready, ESP destination {ip}:{port}", flush=True)
    try:
        while True:
            with radio.lock:
                radio.reap()
            server.handle_request()
    finally:
        with radio.lock:
            radio.stop()
        server.server_close()


if __name__ == "__main__":
    main()
