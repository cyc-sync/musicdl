from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from musicdl_tool import enrich, lyrics, postprocess
from musicdl_tool.library_db import (
    FAKE_LOSSLESS_VERDICTS,
    TRUE_LOSSLESS_VERDICTS,
    LibraryIndex,
)
from musicdl_tool.web import DEFAULT_HOST, _local_ui_url

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_UI_PATH = PROJECT_ROOT / "musicdl_tool" / "web_ui.html"


class TestLosslessVerdictAlignment(unittest.TestCase):
    def test_smart_playlists_and_quality_summary_match_real_verdicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp) / "music"
            music_dir.mkdir()
            db_path = Path(tmp) / "library.db"
            lib = LibraryIndex(music_dir=music_dir, db_path=db_path)

            samples = [
                ("ok.flac", "likely_lossless", 22050.0),
                ("up.flac", "fake_upsampled", 21000.0),
                ("trans.flac", "fake_lossy_transcode", 16000.0),
                ("susp.flac", "suspicious_cutoff", 20000.0),
            ]
            for name, verdict, cutoff in samples:
                fp = music_dir / name
                fp.write_bytes(b"fake")
                with patch(
                    "musicdl_tool.library_db.read_tags",
                    return_value={
                        "file": name,
                        "title": "Song",
                        "artist": "Artist",
                        "album": "Album",
                        "sample_rate": 44100,
                        "bits_per_sample": 16,
                        "duration": 180.0,
                        "size_bytes": 1000,
                    },
                ):
                    lib.upsert_track(
                        fp, lossless_info={"verdict": verdict, "cutoff_hz": cutoff}
                    )

            summary = lib.get_quality_summary()
            self.assertEqual(summary["counts"]["true_lossless"], 1)
            self.assertEqual(summary["counts"]["suspect_fake"], 3)
            self.assertEqual(len(summary["checked_tracks"]), 4)

            playlists = {p["id"]: p["track_count"] for p in lib.list_smart_playlists()}
            self.assertEqual(playlists["true_lossless"], 1)
            self.assertEqual(playlists["suspect_fake"], 3)

            true_tracks = lib.get_smart_playlist_tracks("true_lossless")
            fake_tracks = lib.get_smart_playlist_tracks("suspect_fake")
            self.assertEqual([t["file"] for t in true_tracks], ["ok.flac"])
            self.assertEqual(
                {t["file"] for t in fake_tracks},
                {"up.flac", "trans.flac", "susp.flac"},
            )
            self.assertIn("likely_lossless", TRUE_LOSSLESS_VERDICTS)
            self.assertIn("fake_upsampled", FAKE_LOSSLESS_VERDICTS)
            self.assertIn("fake_lossy_transcode", FAKE_LOSSLESS_VERDICTS)
            self.assertIn("suspicious_cutoff", FAKE_LOSSLESS_VERDICTS)

    def test_postprocess_summary_handles_real_verdicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "song.flac"
            fp.write_bytes(b"fake")

            with patch(
                "musicdl_tool.postprocess.check_lossless",
                return_value={"verdict": "likely_lossless", "cutoff_hz": 22050.0},
            ):
                res_ok = postprocess.postprocess_track(
                    fp, enrich_missing=False, fetch_lyrics=False
                )
            self.assertIn("真无损", res_ok["summary"])

            with patch(
                "musicdl_tool.postprocess.check_lossless",
                return_value={"verdict": "fake_lossy_transcode", "cutoff_hz": 16000.0},
            ):
                res_fake = postprocess.postprocess_track(
                    fp, enrich_missing=False, fetch_lyrics=False
                )
            self.assertIn("疑似假无损(16.0kHz)", res_fake["summary"])


class TestNetEaseLyricsId(unittest.TestCase):
    def test_search_netease_includes_id(self) -> None:
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "result": {
                "songs": [
                    {
                        "id": 123456,
                        "name": "晴天",
                        "ar": [{"name": "周杰伦"}],
                        "al": {"name": "叶惠美", "picUrl": "http://example.com/p.jpg"},
                        "dt": 269000,
                    }
                ]
            }
        }
        fake_client = MagicMock()
        fake_client.post.return_value = fake_resp

        items = enrich.search_netease("周杰伦 晴天", limit=1, client=fake_client)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], 123456)
        self.assertEqual(items[0]["cover_url"], "https://example.com/p.jpg")

    def test_fetch_netease_lyrics_resolves_song_id(self) -> None:
        search_resp = MagicMock()
        search_resp.status_code = 200
        search_resp.json.return_value = {
            "result": {
                "songs": [
                    {
                        "id": 999888,
                        "name": "晴天",
                        "ar": [{"name": "周杰伦"}],
                        "al": {"name": "叶惠美", "picUrl": ""},
                        "dt": 269000,
                    }
                ]
            }
        }
        lyric_resp = MagicMock()
        lyric_resp.status_code = 200
        lyric_resp.json.return_value = {
            "lrc": {"lyric": "[00:01.00]故事的小黄花"},
            "tlyric": {"lyric": ""},
        }
        lyric_resp.raise_for_status.return_value = None

        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.__exit__.return_value = False
        fake_client.post.return_value = search_resp
        fake_client.get.return_value = lyric_resp

        with patch("musicdl_tool.lyrics.httpx.Client", return_value=fake_client):
            res = lyrics.fetch_netease_lyrics("晴天", "周杰伦")

        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["source"], "netease")
        self.assertIn("故事的小黄花", res["lyrics"])


class TestLanHostAndWebUiFixes(unittest.TestCase):
    def test_default_host_and_local_ui_url(self) -> None:
        self.assertEqual(DEFAULT_HOST, "127.0.0.1")
        self.assertEqual(_local_ui_url("0.0.0.0", 18765), "http://127.0.0.1:18765/")
        self.assertEqual(_local_ui_url("::", 18765), "http://127.0.0.1:18765/")
        self.assertEqual(_local_ui_url("127.0.0.1", 18765), "http://127.0.0.1:18765/")
        self.assertEqual(_local_ui_url("192.168.1.5", 8080), "http://192.168.1.5:8080/")

    def test_web_ui_no_stale_search_query_and_single_cmd_k(self) -> None:
        html = WEB_UI_PATH.read_text(encoding="utf-8")
        self.assertNotIn("getElementById('searchQuery')", html)
        self.assertEqual(html.count("e.key.toLowerCase()==='k'"), 1)
        self.assertIn("upsampled", html)

    def test_iter_decoded_frames_skips_isolated_corrupt_packet(self) -> None:
        import av
        from musicdl_tool.player import _iter_decoded_frames

        class _Pkt:
            def __init__(self, result):
                self._result = result

            def decode(self):
                if isinstance(self._result, Exception):
                    raise self._result
                return self._result

        class _FakeContainer:
            def __init__(self, packets):
                self._packets = packets

            def demux(self, _stream):
                return iter(self._packets)

        # Isolated trailing InvalidDataError after valid frames should end cleanly
        c_ok = _FakeContainer([
            _Pkt(["f1", "f2"]),
            _Pkt(av.error.InvalidDataError(1094995529, "Invalid data")),
        ])
        self.assertEqual(list(_iter_decoded_frames(c_ok, None)), ["f1", "f2"])

        # Completely unreadable stream (0 decoded frames + repeated errors) should raise
        c_bad = _FakeContainer([
            _Pkt(av.error.InvalidDataError(1094995529, "Invalid data"))
            for _ in range(5)
        ])
        with self.assertRaises(av.error.InvalidDataError):
            list(_iter_decoded_frames(c_bad, None, max_consecutive_errors=3))

    def test_download_queue_unmounted_volume_init_and_error(self) -> None:
        import tempfile
        import time
        from musicdl_tool.download_queue import DownloadQueueManager

        with tempfile.TemporaryDirectory() as td:
            mgr = DownloadQueueManager(
                music_dir=Path("/Volumes/__musicdl_nonexistent_vol__/音乐"),
                db_path=Path(td) / "dl.db",
            )
            try:
                job = mgr.enqueue(
                    candidate_id="unmounted-1",
                    engine="go",
                    song={"name": "Test", "artist": "Tester"},
                    filename="Test",
                )
                job_id = job["job_id"]
                deadline = time.monotonic() + 5.0
                cur = None
                while time.monotonic() < deadline:
                    cur = mgr.get_job(job_id)
                    if cur and cur.get("stage") in ("done", "error", "cancelled"):
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(cur)
                self.assertEqual(cur["stage"], "error")
                self.assertIn("未挂载", cur.get("error") or "")
            finally:
                mgr.shutdown()


if __name__ == "__main__":
    unittest.main()
