import unittest
import json
import tempfile
import threading
import time
from pathlib import Path
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from musicdl_tool.analytics import AnalyticsStore
from musicdl_tool.library_db import LibraryIndex
from musicdl_tool.menubar import MacOSMenuBarController
from musicdl_tool.web import _WebAppState, _make_handler


class TestAnalyticsStore(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.db_path = self.tmpdir / "analytics.db"
        self.store = AnalyticsStore(db_path=self.db_path)

    def tearDown(self):
        self.store.close()

    def test_record_and_report(self):
        self.store.record_play(
            file="track1.flac",
            meta={"artist": "ArtistA", "title": "Song1", "genre": "Rock"},
            listened_sec=180.0,
            completed=True,
            skipped=False,
        )
        self.store.record_play(
            file="track2.flac",
            meta={"artist": "ArtistB", "title": "Song2", "genre": "Pop"},
            listened_sec=200.0,
            completed=True,
            skipped=False,
        )
        self.store.record_play(
            file="track1.flac",
            meta={"artist": "ArtistA", "title": "Song1", "genre": "Rock"},
            listened_sec=30.0,
            completed=False,
            skipped=True,
        )

        report = self.store.get_report(days=365)

        self.assertEqual(report["total_plays"], 3)
        self.assertEqual(report["unique_tracks"], 2)
        self.assertEqual(report["unique_artists"], 2)
        self.assertEqual(report["completion_rate"], round(2 / 3, 3))
        self.assertEqual(len(report["hourly_distribution"]), 24)
        self.assertEqual(report["top_artists"][0]["plays"], 2)
        self.assertIn("days", report)
        self.assertIn("total_hours", report)
        self.assertIn("top_tracks", report)
        self.assertIn("top_genres", report)
        self.assertIn("monthly_counts", report)

    def test_daily_recommendations_deterministic(self):
        music_dir = self.tmpdir / "music"
        music_dir.mkdir()
        manifest_path = self.tmpdir / "tags_manifest.json"
        db_path = self.tmpdir / "library.db"

        manifest = {
            "a.flac": {"artist": "ArtistA", "title": "SongA", "genre": "Rock"},
            "b.flac": {"artist": "ArtistB", "title": "SongB", "genre": "Pop"},
            "c.flac": {"artist": "ArtistC", "title": "SongC", "genre": "Jazz"},
            "d.flac": {"artist": "ArtistD", "title": "SongD", "genre": "Classical"},
        }
        manifest_path.write_text(json.dumps(manifest))

        lib = LibraryIndex(
            music_dir=music_dir,
            db_path=db_path,
            manifest_path=manifest_path,
        )

        recs1 = self.store.get_daily_recommendations(lib, limit=3, seed_date="2026-12-13")
        recs2 = self.store.get_daily_recommendations(lib, limit=3, seed_date="2026-12-13")

        files1 = [r["file"] for r in recs1]
        files2 = [r["file"] for r in recs2]

        self.assertEqual(files1, files2)
        for rec in recs1:
            self.assertIn("recommend_reason", rec)

    def test_personal_radio_excludes_seed(self):
        music_dir = self.tmpdir / "music"
        music_dir.mkdir()
        manifest_path = self.tmpdir / "tags_manifest.json"
        db_path = self.tmpdir / "library.db"

        manifest = {
            "a.flac": {"artist": "ArtistA", "title": "SongA", "genre": "Rock"},
            "b.flac": {"artist": "ArtistB", "title": "SongB", "genre": "Pop"},
            "c.flac": {"artist": "ArtistC", "title": "SongC", "genre": "Jazz"},
            "d.flac": {"artist": "ArtistD", "title": "SongD", "genre": "Classical"},
        }
        manifest_path.write_text(json.dumps(manifest))

        lib = LibraryIndex(
            music_dir=music_dir,
            db_path=db_path,
            manifest_path=manifest_path,
        )

        radio = self.store.get_personal_radio(lib, seed_file="a.flac", limit=3)
        files = [r["file"] for r in radio]
        self.assertNotIn("a.flac", files)


class TestMenuBarController(unittest.TestCase):
    def test_headless_safe_ops(self):
        class DummyPlayer:
            pass

        player = DummyPlayer()
        controller = MacOSMenuBarController(player)

        controller.set_lyric_line("测试歌词")
        controller.on_player_event(
            "track_changed",
            {"status": "playing", "track": {"title": "Song", "artist": "Art"}},
        )
        controller.shutdown()


class TestWebP3Endpoints(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.music_dir = self.tmpdir / "music"
        self.music_dir.mkdir()
        self.manifest_path = self.tmpdir / "tags_manifest.json"
        self.download_db_path = self.tmpdir / "downloads.db"
        self.library_db_path = self.tmpdir / "library.db"
        self.analytics_db_path = self.tmpdir / "analytics.db"

        manifest = {
            "a.flac": {"artist": "ArtistA", "title": "SongA", "genre": "Rock"},
            "b.flac": {"artist": "ArtistB", "title": "SongB", "genre": "Pop"},
            "c.flac": {"artist": "ArtistC", "title": "SongC", "genre": "Jazz"},
        }
        self.manifest_path.write_text(json.dumps(manifest))

        self.state = _WebAppState(
            music_dir=self.music_dir,
            manifest_path=self.manifest_path,
            download_db_path=self.download_db_path,
            library_db_path=self.library_db_path,
            analytics_db_path=self.analytics_db_path,
            enable_media_controller=False,
        )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.state.shutdown()
        self.server.shutdown()
        self.server.server_close()

    def _get(self, path):
        url = f"http://127.0.0.1:{self.port}{path}"
        req = Request(url)
        resp = urlopen(req)
        return resp

    def _post(self, path, pin=None, body=b""):
        url = f"http://127.0.0.1:{self.port}{path}"
        req = Request(url, data=body, method="POST")
        if pin is not None:
            req.add_header("X-Remote-Pin", pin)
        resp = urlopen(req)
        return resp

    def test_analytics_report_endpoint(self):
        resp = self._get("/api/analytics/report?days=30")
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.read())
        self.assertIn("total_plays", data)
        self.assertIn("days", data)

    def test_daily_recommendations_endpoint(self):
        resp = self._get("/api/discover/daily?limit=5")
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.read())
        self.assertIsInstance(data.get("tracks"), list)

    def test_radio_endpoint(self):
        resp = self._get("/api/discover/radio?limit=5")
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.read())
        self.assertIsInstance(data.get("tracks"), list)

    def test_remote_info_endpoint(self):
        resp = self._get("/api/remote/info")
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.read())
        pin = data.get("pin", "")
        self.assertEqual(len(pin), 6)
        self.assertTrue(pin.isdigit())

    def test_remote_html_page(self):
        resp = self._get("/remote")
        self.assertEqual(resp.status, 200)
        content_type = resp.headers.get("Content-Type", "")
        self.assertIn("html", content_type.lower())

    def test_remote_cmd_wrong_pin(self):
        wrong_pin = "000000"
        if self.state.remote_pin == wrong_pin:
            self.skipTest("remote_pin is 000000, cannot test wrong PIN")
        try:
            self._post("/api/remote/cmd", pin=wrong_pin, body=b'{"cmd":"play"}')
            self.fail("Expected HTTP 401 for wrong PIN")
        except HTTPError as e:
            self.assertEqual(e.code, 401)

    def test_remote_cmd_correct_pin(self):
        resp = self._post("/api/remote/cmd", pin=self.state.remote_pin, body=b'{"cmd":"play"}')
        self.assertEqual(resp.status, 200)


if __name__ == "__main__":
    unittest.main()