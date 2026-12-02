"""Regression tests for the radio and local music library (no network or VLC needed)."""
import io
import os
import socket
import json
import struct
import hashlib
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

import radio


class RadioTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.paths = patch.multiple(radio, STATE_DIR=root,
                                    ESP_IP="192.168.1.104", ESP_PORT=5004,
                                    STATIONS_FILE=root / "radios.json",
                                    MUSIC_DIR=root / "music",
                                    MUSIC_FILE=root / "music.json",
                                    PLAYLISTS_FILE=root / "playlists.json",
                                    RECEIVERS_FILE=root / "receivers.json",
                                    FIRMWARE_DIR=root / "firmware",
                                    FIRMWARE_FILE=root / "firmware.json",
                                    PLAYLIST_FILE=root / "current.m3u8",
                                    RC_SOCKET=root / "vlc.sock")
        self.paths.start()
        self.addCleanup(self.paths.stop)
        self.app = radio.Radio()
        notify_patch = patch.object(radio.Radio, "notify_receiver_stop")
        self.notify = notify_patch.start()
        self.addCleanup(notify_patch.stop)
        ports_patch = patch.object(radio, "rtp_source_ports", return_value={34567})
        self.ports = ports_patch.start()
        self.real_ports = ports_patch
        self.addCleanup(ports_patch.stop)
        self.addCleanup(self.app.stop)

    def upload(self, name="Test song.mp3", payload=b"fake media"):
        self.app.upload(name, len(payload), io.BytesIO(payload))
        return self.app.music[-1]

    @patch("radio.subprocess.Popen")
    def test_stop_control_direction_and_destination(self, popen):
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        self.app.play(self.app.stations[0]["id"])
        destination = self.app.destination()
        self.app.action({"action": "stop"})
        self.notify.assert_called_once_with(destination, {34567})
        self.notify.reset_mock()
        with patch.object(self.app, "wait_sender_release"):
            self.app.play(self.app.stations[0]["id"])
        with self.assertRaises(PermissionError):
            self.app.receiver_stop("192.168.1.105", self.app.started_at, 34567)
        self.assertFalse(self.app.receiver_stop(destination[0], self.app.started_at - 1, 34567))
        self.assertIsNotNone(self.app.process)
        self.assertFalse(self.app.receiver_stop(destination[0], self.app.started_at, 34568))
        self.assertIsNotNone(self.app.process)
        self.assertTrue(self.app.receiver_stop(destination[0], self.app.started_at, 34567))
        self.assertIsNone(self.app.process)
        self.assertFalse(self.app.receiver_stop(destination[0], self.app.started_at, 34567))
        self.notify.assert_not_called()

    @patch("radio.subprocess.Popen")
    def test_play_same_station_rearms_without_stop_notification(self, popen):
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        station = self.app.stations[0]["id"]
        self.app.play(station)
        with patch.object(self.app, "wait_sender_release"):
            self.app.play(station)
        self.assertEqual(popen.call_count, 2)
        self.notify.assert_not_called()

    @patch("radio.subprocess.Popen")
    def test_stop_after_exit_and_receiver_change(self, popen):
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        station = self.app.stations[0]["id"]
        first = self.app.destination()
        self.app.play(station)
        self.app.action({"action": "add_receiver", "name": "Other",
                         "ip": "192.168.1.105", "port": 5004})
        other = self.app.receivers[-1]["id"]
        with patch.object(self.app, "wait_sender_release"):
            self.app.action({"action": "select_receiver", "id": other})
        self.notify.assert_called_once_with(first, {34567})
        self.assertEqual(self.app.process_destination, ("192.168.1.105", 5004))
        self.notify.reset_mock()
        process.poll.return_value = 0
        self.app.reap()
        self.app.action({"action": "stop"})
        self.notify.assert_called_once_with(("192.168.1.105", 5004))

    @patch("radio.subprocess.Popen")
    def test_receiver_stop_http(self, popen):
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        self.app.play(self.app.stations[0]["id"])
        server = radio.ThreadingHTTPServer(("127.0.0.1", 0), radio.Handler)
        server.radio = self.app
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/api/receiver/stop"
        for headers in ({}, {"X-Radio-Control": "1"},
                        {"X-Radio-Control": "1", "X-Radio-Peer": "192.168.1.105", "X-Radio-RTP-Port": "34567"}):
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(url, data=b"", headers=headers), timeout=3)
            self.assertEqual(error.exception.code, 403)
        headers = {"X-Radio-Control": "1", "X-Radio-Peer": radio.ESP_IP}
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(url, data=b"", headers=headers), timeout=3)
        self.assertEqual(error.exception.code, 400)
        headers["X-Radio-RTP-Port"] = "34568"
        with urlopen(Request(url, data=b"", headers=headers), timeout=3) as response:
            self.assertFalse(json.load(response)["stopped"])
        self.assertIsNotNone(self.app.process)
        headers["X-Radio-RTP-Port"] = "34567"
        with urlopen(Request(url, data=b"", headers=headers), timeout=3) as response:
            self.assertTrue(json.load(response)["stopped"])
        self.assertIsNone(self.app.process)
        self.notify.assert_not_called()

    def test_real_rtp_socket_identification(self):
        # Use the real helper and connected loopback UDP sockets.
        self.real_ports.stop()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(("127.0.0.1", 0))
            destination = receiver.getsockname()
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                sender.connect(destination)
                port = sender.getsockname()[1]
                proc = MagicMock(pid=os.getpid())
                self.assertIn(port, radio.rtp_source_ports(proc, destination))
                self.assertNotIn(port, radio.rtp_source_ports(
                    proc, ("127.0.0.2", destination[1])))

    def test_existing_radio_format_and_persistence(self):
        old = self.app.stations[0]
        self.app.action({"action":"add", "name":"Test", "url":"https://example.com/radio"})
        self.assertEqual(radio.Radio().stations[0], old)
        self.assertEqual(len(radio.Radio().stations), 2)
        with self.assertRaises(ValueError):
            self.app.action({"action":"add", "name":"Bad", "url":"file:///etc/passwd"})

    def test_upload_and_reload(self):
        track = self.upload("Música #1.MP3")
        self.assertEqual((radio.MUSIC_DIR / track["file"]).read_bytes(), b"fake media")
        self.assertEqual(radio.Radio().music, [track])
        self.assertEqual(self.app.state()["music"][0]["name"], "Música #1.MP3")
        self.assertNotIn("file", self.app.state()["music"][0])

    def test_invalid_and_partial_upload(self):
        for name in ("../../a.mp3", "a\\b.mp3", "x.m3u", "a\n.mp3"):
            with self.assertRaises(ValueError):
                self.upload(name)
        with self.assertRaises(ValueError):
            self.app.upload("partial.wav", 9, io.BytesIO(b"x"))
        self.assertEqual(list(radio.MUSIC_DIR.iterdir()), [])
        self.assertEqual(self.app.music, [])

    def test_delete_persistent(self):
        track = self.upload()
        self.app.action({"action":"delete_music", "ids":[track["id"]]})
        self.assertFalse((radio.MUSIC_DIR / track["file"]).exists())
        self.assertEqual(radio.Radio().music, [])

    @patch("radio.subprocess.Popen")
    def test_playlist_and_radio_are_exclusive(self, popen):
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        first = self.upload("a.mp3")
        second = self.upload("b.mp4")
        self.app.action({"action":"play", "id":self.app.stations[0]["id"]})
        self.assertTrue(self.app.current)
        with patch.object(self.app, "wait_sender_release"):
            self.app.action({"action":"play_music","ids":[first["id"], second["id"]],
                             "repeat":True,"shuffle":False})
        self.assertIsNone(self.app.current)
        self.assertEqual(self.app.queue, [first["id"], second["id"]])
        self.assertEqual(popen.call_count, 2)
        args = popen.call_args.args[0]
        self.assertIn("--sout-keep", args)
        self.assertIn("--loop", args)
        self.assertIn("--no-sout-video", args)
        self.assertEqual(radio.PLAYLIST_FILE.read_text().splitlines()[1:],
                         [(radio.MUSIC_DIR / x["file"]).as_uri() for x in (first, second)])
        self.app.action({"action":"stop"})
        self.assertFalse(self.app.queue)
        self.assertFalse(radio.PLAYLIST_FILE.exists())

    def test_http_upload_and_token(self):
        server = radio.ThreadingHTTPServer(("127.0.0.1", 0), radio.Handler)
        server.radio = self.app
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/api/state", timeout=3) as response:
            state = json.load(response)
        self.assertEqual(state["music"], [])
        headers = {"Content-Type":"application/octet-stream", "X-Filename":"M%C3%BAsica.mp3"}
        req = Request(base + "/api/upload", data=b"abc", headers=headers)
        with self.assertRaises(HTTPError) as error:
            urlopen(req, timeout=3)
        self.assertEqual(error.exception.code, 403)
        headers["X-Radio-Token"] = state["token"]
        req = Request(base + "/api/upload", data=b"abc", headers=headers)
        with urlopen(req, timeout=3) as response:
            result = json.load(response)
        self.assertEqual(result["music"][0]["name"], "Música.mp3")
        self.assertEqual(result["music"][0]["size"], 3)

    @patch("radio.socket.socket")
    def test_next_uses_private_control_socket(self, socket_factory):
        self.app.queue = ["track"]
        self.app.process = MagicMock()
        self.app.process.poll.return_value = None
        connection = socket_factory.return_value.__enter__.return_value
        connection.recv.return_value = b"next: returned 0 (no error)\r\n"
        self.app.next_track()
        connection.connect.assert_called_once_with(str(radio.RC_SOCKET))
        connection.sendall.assert_called_once_with(b"next\n")

    def test_saved_playlist_lifecycle_and_order(self):
        a, b, c = [self.upload(name) for name in ("a.mp3", "b.mp3", "c.mp4")]
        self.app.action({"action":"create_playlist","name":"Gym","ids":[b["id"],a["id"]]})
        item = self.app.playlists[0]
        self.assertEqual(radio.Radio().playlists, [item])
        self.app.action({"action":"append_playlist","id":item["id"],"ids":[a["id"],c["id"]]})
        updated = self.app.playlists[0]
        self.assertEqual(updated["ids"], [b["id"],a["id"],c["id"]])
        with self.assertRaises(ValueError):
            self.app.action({"action":"edit_playlist","id":item["id"],"name":"Stale",
                             "ids":[], "original":item})
        self.app.action({"action":"edit_playlist","id":item["id"],"name":"Gym Mix",
                         "ids":[c["id"],b["id"]], "original":updated})
        self.assertEqual(radio.Radio().playlists[0]["ids"], [c["id"],b["id"]])
        self.assertEqual(radio.Radio().playlists[0]["name"], "Gym Mix")
        self.app.action({"action":"delete_playlist","id":item["id"]})
        self.assertEqual(radio.Radio().playlists, [])
        self.assertEqual(len(radio.Radio().music), 3)
        self.assertTrue(all((radio.MUSIC_DIR / i["file"]).exists() for i in (a,b,c)))

    def test_music_delete_removes_references_everywhere(self):
        a, b = [self.upload(name) for name in ("a.mp3","b.mp3")]
        self.app.create_playlist("One",[a["id"],b["id"]])
        self.app.create_playlist("Two",[a["id"]])
        self.app.delete_music([a["id"]])
        loaded = radio.Radio()
        self.assertEqual([p["ids"] for p in loaded.playlists], [[b["id"]],[]])
        self.assertEqual(loaded.music, [b])
        self.assertFalse((radio.MUSIC_DIR / a["file"]).exists())
        self.assertTrue((radio.MUSIC_DIR / b["file"]).exists())

    def test_saved_playlist_validation(self):
        a = self.upload()
        self.app.create_playlist("Rock",[a["id"]])
        for name, ids in (("rock",[a["id"]]), (" ",[a["id"]]), ("Empty",[]),
                          ("Unknown",["missing"]), ("Duplicate",[a["id"],a["id"]])):
            with self.assertRaises(ValueError):
                self.app.create_playlist(name,ids)
        self.assertEqual(len(self.app.playlists),1)

    @patch("radio.subprocess.Popen")
    def test_saved_playlist_reuses_existing_vlc_path(self, popen):
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        a, b = [self.upload(name) for name in ("a.mp3","b.mp4")]
        self.app.create_playlist("Mix",[b["id"],a["id"]])
        ident = self.app.playlists[0]["id"]
        result = self.app.action({"action":"play_playlist","id":ident,"repeat":True})
        self.assertEqual(result["playing_playlist"],ident)
        self.assertEqual(result["queue"],[b["id"],a["id"]])
        self.assertIn("--sout-keep",popen.call_args.args[0])
        self.assertIn("--loop",popen.call_args.args[0])
        self.app.delete_playlist(ident)
        self.assertIsNone(self.app.current_playlist)
        self.assertEqual(self.app.queue,[])
        self.assertEqual(len(self.app.music),2)

    def test_receiver_persistence_and_validation(self):
        original = self.app.active_receiver
        self.assertEqual(self.app.destination(), (radio.ESP_IP, radio.ESP_PORT))
        self.app.action({"action":"add_receiver","name":"Gym","ip":"192.168.1.105","port":5004})
        ident = self.app.receivers[-1]["id"]
        self.app.action({"action":"select_receiver","id":ident})
        self.assertEqual(radio.Radio().destination(),("192.168.1.105",5004))
        self.app.action({"action":"edit_receiver","id":ident,"name":"Gym 2","ip":"192.168.1.106","port":5005})
        self.assertEqual(radio.Radio().destination(),("192.168.1.106",5005))
        self.app.action({"action":"delete_receiver","id":ident})
        self.assertEqual(self.app.active_receiver,original)
        with self.assertRaises(ValueError):
            self.app.action({"action":"delete_receiver","id":original})
        for ip, port in (("bad",5004),("224.0.0.1",5004),("192.168.1.1",0),("192.168.1.1",True)):
            with self.assertRaises(ValueError):
                self.app.action({"action":"add_receiver","name":"bad","ip":ip,"port":port})

    @patch("radio.subprocess.Popen")
    def test_switch_live_radio_and_playlist(self, popen):
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        self.app.action({"action":"add_receiver","name":"Gym","ip":"192.168.1.105","port":5004})
        second = self.app.receivers[-1]["id"]
        first = self.app.active_receiver
        station = self.app.stations[0]["id"]
        self.app.play(station)
        with patch.object(self.app,"wait_sender_release"):
            self.app.action({"action":"select_receiver","id":second})
            self.assertEqual(self.app.current,station)
            self.assertTrue(any("dst=192.168.1.105,port=5004" in arg for arg in popen.call_args.args[0]))
            a,b = [self.upload(name) for name in ("a.mp3","b.mp3")]
            self.app.create_playlist("Mix",[a["id"],b["id"]])
            ident = self.app.playlists[0]["id"]
            self.app.play_playlist(ident,True,True)
            queue = list(self.app.queue)
            self.app.action({"action":"select_receiver","id":first})
            self.assertEqual(self.app.current_playlist,ident)
            self.assertEqual(self.app.queue,queue)
            self.assertTrue(self.app.repeat and self.app.shuffle)
            self.assertTrue(any(f"dst={radio.ESP_IP},port={radio.ESP_PORT}" in arg
                                for arg in popen.call_args.args[0]))

    @staticmethod
    def synthetic_firmware():
        data = bytearray(b"\xff" * radio.FIRMWARE_SIZE)
        for offset in (0x1000,0x10000):
            data[offset:offset+2] = b"\xe9\x01"
            data[offset+12:offset+14] = b"\x00\x00"
        for index, entry in enumerate([(1,2,0x9000,0x6000),(1,1,0xf000,0x1000),(0,0,0x10000,0x3f0000)]):
            struct.pack_into("<HBBII",data,0x8000+32*index,0x50aa,*entry)
        return bytes(data)

    @staticmethod
    def synthetic_ota_firmware():
        header = bytearray(24)
        header[0], header[1], header[23] = 0xe9, 1, 1
        segment = bytearray(320)
        struct.pack_into("<I", segment, 0, 0xabcd5432)
        segment[16:16+len(b"test-build")] = b"test-build"
        segment[48:48+len(b"esp_radio_transmitter")] = b"esp_radio_transmitter"
        segment[256:256+len(radio.OTA_MARKER)] = radio.OTA_MARKER
        app = bytes(header) + struct.pack("<II",0x3f400020,len(segment)) + bytes(segment)
        checksum = 0xef
        for value in segment:
            checksum ^= value
        app += b"\0" * (15 - len(app)%16) + bytes([checksum])
        app += hashlib.sha256(app).digest()
        data = bytearray(b"\xff" * radio.FIRMWARE_SIZE)
        data[0x1000:0x1002] = b"\xe9\x01"
        data[0x100c:0x100e] = b"\0\0"
        entries = [(1,2,0x9000,0x6000),(1,1,0xf000,0x1000),(1,0,0x10000,0x2000),
                   (0,0x10,0x20000,0x1f0000),(0,0x11,0x210000,0x1f0000)]
        for index, entry in enumerate(entries):
            struct.pack_into("<HBBII",data,0x8000+32*index,0x50aa,*entry)
        data[radio.OTA_APP_OFFSET:radio.OTA_APP_OFFSET+len(app)] = app
        return bytes(data), app

    def test_ota_firmware_extraction_and_persistence(self):
        full, app = self.synthetic_ota_firmware()
        self.app.upload_firmware("ota-test",full)
        item = self.app.firmware[0]
        self.assertEqual(item["layout"],"ota")
        self.assertEqual(item["app_size"],len(app))
        self.assertEqual(item["app_sha256"],hashlib.sha256(app).hexdigest())
        self.assertEqual(item["app_version"],"test-build")
        self.assertEqual(radio.ota_application(full),app)
        self.assertEqual(radio.Radio().firmware,[item])
        for pos in (0x10000,0x210000,radio.OTA_APP_OFFSET+288,
                    radio.OTA_APP_OFFSET+len(app)-1,radio.OTA_APP_OFFSET+len(app)):
            bad = bytearray(full)
            bad[pos] ^= 1
            with self.assertRaises(ValueError):
                radio.validate_firmware(bytes(bad))

    def test_legacy_firmware_metadata_upgrade(self):
        self.app.upload_firmware("legacy",self.synthetic_firmware())
        records = json.loads(radio.FIRMWARE_FILE.read_text())
        for key in ("layout","app_size","app_sha256"):
            records[0].pop(key)
        radio.atomic_json(radio.FIRMWARE_FILE,records)
        item = radio.Radio().firmware[0]
        self.assertEqual(item["layout"],"legacy")
        self.assertEqual(item["app_size"],0)

    def test_ota_application_download(self):
        server = radio.ThreadingHTTPServer(("127.0.0.1",0),radio.Handler)
        server.radio = self.app
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}/api/firmware/app/download/"
        full, app = self.synthetic_ota_firmware()
        self.app.upload_firmware("ota-test",full)
        ident = self.app.firmware[-1]["id"]
        with urlopen(base+ident,timeout=10) as response:
            self.assertEqual(response.read(),app)
            self.assertIn("esp-radio-ota-test-ota.bin",response.headers["Content-Disposition"])
        self.app.upload_firmware("old",self.synthetic_firmware())
        with self.assertRaises(HTTPError) as err:
            urlopen(base+self.app.firmware[-1]["id"],timeout=3)
        self.assertEqual(err.exception.code,404)

    def test_firmware_storage_and_checks(self):
        data = self.synthetic_firmware()
        self.app.upload_firmware("a8708d6",data)
        item = self.app.firmware[0]
        self.assertEqual(item["sha256"],hashlib.sha256(data).hexdigest())
        self.assertEqual(radio.Radio().firmware,[item])
        self.assertEqual((radio.FIRMWARE_DIR/(item["id"]+".bin")).read_bytes(),data)
        for version, payload in (("../bad",data),("a8708d6",data),("small",b"x"),
                                 ("bad-header",b"\xff"*radio.FIRMWARE_SIZE)):
            with self.assertRaises(ValueError):
                self.app.upload_firmware(version,payload)
        dump = bytearray(data)
        dump[0x9000] = 0
        with self.assertRaises(ValueError):
            self.app.upload_firmware("dump",bytes(dump))
        self.app.action({"action":"delete_firmware","id":item["id"]})
        self.assertEqual(radio.Radio().firmware,[])

    def test_firmware_http_upload_download(self):
        server = radio.ThreadingHTTPServer(("127.0.0.1",0),radio.Handler)
        server.radio = self.app
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        data = self.synthetic_firmware()
        req = Request(base+"/api/firmware/upload",data=data,headers={
            "Content-Type":"application/octet-stream","X-Radio-Token":radio.TOKEN,
            "X-Firmware-Version":"test"})
        with urlopen(req,timeout=10) as response:
            result = json.load(response)
        item = result["firmware"][0]
        with urlopen(base+"/api/firmware/download/"+item["id"],timeout=10) as response:
            self.assertEqual(response.read(),data)
            self.assertIn("esp-radio-test.bin",response.headers["Content-Disposition"])
        with self.assertRaises(HTTPError) as err:
            urlopen(base+"/api/firmware/download/not-an-id",timeout=3)
        self.assertEqual(err.exception.code,404)

    def test_invalid_playlist(self):
        with self.assertRaises(ValueError):
            self.app.play_music([])
        with self.assertRaises(ValueError):
            self.app.play_music(["unknown"])


if __name__ == "__main__":
    unittest.main()
