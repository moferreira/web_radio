#!/usr/bin/env python3
"""Local web_radio backend. No third-party Python modules."""
import hmac
import ipaddress
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit
import uuid

STATE_DIR = Path(os.environ.get("STATE_DIR", "/var/lib/web_radio"))
STATIONS_FILE = STATE_DIR / "radios.json"
ESP_IP = str(ipaddress.IPv4Address(os.environ.get("ESP_IP", "192.168.1.104")))
ESP_PORT = int(os.environ.get("ESP_PORT", "5004"))
if not 1 <= ESP_PORT <= 65535:
    raise ValueError("ESP_PORT must be between 1 and 65535")
API_PORT = 8765
VLC = "/usr/bin/cvlc"
TOKEN = secrets.token_urlsafe(32)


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


class Radio:
    def __init__(self):
        self.stations = []
        self.process = None
        self.current = None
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

    def save(self, stations):
        temp = STATIONS_FILE.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8") as file:
            json.dump(stations, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, STATIONS_FILE)
        self.stations = stations

    def find(self, station_id):
        for station in self.stations:
            if station["id"] == station_id:
                return station
        raise ValueError("Select an existing radio.")

    def reap(self):
        if self.process is not None and self.process.poll() is not None:
            print(f"VLC exited: {self.process.returncode}", flush=True)
            self.process = None
            self.current = None

    def stop(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            self.process = None
        self.current = None

    def play(self, station_id):
        station = self.find(station_id)
        self.reap()
        if self.current == station_id and self.process is not None:
            return
        self.stop()
        sout = ("#transcode{acodec=s16b,samplerate=44100,channels=2}"
                f":rtp{{dst={ESP_IP},port={ESP_PORT}}}")
        # Argument list, not a shell. Only HTTP(S) URLs can be saved.
        self.process = subprocess.Popen(
            [VLC, "--no-video", "--no-one-instance", "--play-and-exit",
             "--sout", sout, station["url"]],
            stdin=subprocess.DEVNULL,
            cwd=STATE_DIR,
        )
        self.current = station_id
        print(f"VLC started for station {station_id}, pid={self.process.pid}", flush=True)

    def state(self):
        self.reap()
        return {"stations": self.stations, "playing": self.current,
                "destination": f"{ESP_IP}:{ESP_PORT}", "token": TOKEN}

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
        elif action == "stop":
            self.stop()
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
        if self.path != "/api/state":
            return self.reply(404, {"error": "Not found."})
        self.reply(200, self.server.radio.state())

    def do_POST(self):
        if self.path != "/api/action":
            return self.reply(404, {"error": "Not found."})
        token = self.headers.get("X-Radio-Token", "")
        if not hmac.compare_digest(token.encode("utf-8"), TOKEN.encode("ascii")):
            return self.reply(403, {"error": "Session expired. Refresh the page."})
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "Expected JSON."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                return self.reply(400, {"error": "Invalid request size."})
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("Invalid request.")
            result = self.server.radio.action(data)
        except (ValueError, UnicodeError) as exc:
            return self.reply(400, {"error": str(exc)})
        except OSError as exc:
            print(f"Operation failed: {exc}", flush=True)
            return self.reply(500, {"error": "Operation failed. Check the service log."})
        self.reply(200, result)


def main():
    radio = Radio()
    server = HTTPServer(("127.0.0.1", API_PORT), Handler)
    server.radio = radio
    server.timeout = 1

    def shutdown(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    print(f"web_radio ready, ESP destination {ESP_IP}:{ESP_PORT}", flush=True)
    try:
        while True:
            radio.reap()
            server.handle_request()
    finally:
        radio.stop()
        server.server_close()


if __name__ == "__main__":
    main()
