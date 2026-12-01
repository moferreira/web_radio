"""Regression tests for the radio and local music library (no network or VLC needed)."""
import io
import json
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
                                    STATIONS_FILE=root / "radios.json",
                                    MUSIC_DIR=root / "music",
                                    MUSIC_FILE=root / "music.json",
                                    PLAYLIST_FILE=root / "current.m3u8",
                                    RC_SOCKET=root / "vlc.sock")
        self.paths.start()
        self.addCleanup(self.paths.stop)
        self.app = radio.Radio()
        self.addCleanup(self.app.stop)

    def upload(self, name="Test song.mp3", payload=b"fake media"):
        self.app.upload(name, len(payload), io.BytesIO(payload))
        return self.app.music[-1]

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

    def test_invalid_playlist(self):
        with self.assertRaises(ValueError):
            self.app.play_music([])
        with self.assertRaises(ValueError):
            self.app.play_music(["unknown"])


if __name__ == "__main__":
    unittest.main()
