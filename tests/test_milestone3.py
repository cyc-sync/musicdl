from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from musicdl_tool.source_health import SourceHealthTracker
from musicdl_tool.web import _WebAppState, _make_handler

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_UI_PATH = PROJECT_ROOT / "musicdl_tool" / "web_ui.html"


class TestSourceHealthTracker(unittest.TestCase):
    def test_record_summary_rank_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "source_health.json"
            tracker = SourceHealthTracker(db_path=p)

            tracker.record("netease", ok=True, latency_ms=200.0, lossless=True)
            tracker.record("netease", ok=True, latency_ms=300.0, lossless=True)
            tracker.record("kugou", ok=False, latency_ms=2500.0, error="timeout")

            items = tracker.summary()
            self.assertEqual(len(items), 2)
            self.assertEqual(items[0]["source"], "netease")
            self.assertEqual(items[0]["success_rate"], 1.0)
            self.assertEqual(items[0]["lossless_rate"], 1.0)
            self.assertGreater(items[0]["score"], items[1]["score"])
            self.assertEqual(items[1]["last_error"], "timeout")

            ranked = tracker.rank_sources(["unknown", "kugou", "netease"])
            self.assertEqual(ranked, ["netease", "kugou", "unknown"])

            reloaded = SourceHealthTracker(db_path=p)
            self.assertEqual(reloaded.summary()[0]["source"], "netease")


class TestWebSourcesHealthEndpoint(unittest.TestCase):
    def test_get_sources_health(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp) / "music"
            music_dir.mkdir()
            state = _WebAppState(
                music_dir=music_dir,
                manifest_path=Path(tmp) / "missing_manifest.json",
                library_db_path=Path(tmp) / "lib.db",
                download_db_path=Path(tmp) / "dl.db",
                analytics_db_path=Path(tmp) / "an.db",
                enable_media_controller=False,
            )
            state.source_health = SourceHealthTracker(db_path=Path(tmp) / "sh.json")
            state.source_health.record("qq", ok=True, latency_ms=150.0, lossless=True)

            server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/sources/health") as resp:
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["sources"][0]["source"], "qq")
            finally:
                server.shutdown()
                server.server_close()
                state.shutdown()


class TestWebUiMilestone3Controls(unittest.TestCase):
    def test_sse_cmdk_modals_and_dnd_present(self) -> None:
        html = WEB_UI_PATH.read_text(encoding="utf-8")
        self.assertIn("downloads_changed", html)
        self.assertIn("quality_changed", html)
        self.assertIn("在线搜索「", html)
        self.assertIn('id="btnCheckDuplicates"', html)
        self.assertIn('id="btnTagBackups"', html)
        self.assertIn('draggable="true"', html)
        self.assertIn("drag-over", html)
        self.assertIn("/api/playlists/add-tracks", html)


if __name__ == "__main__":
    unittest.main()
