from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from musicdl_tool import lyrics, postprocess
from musicdl_tool.download_queue import DownloadQueueManager
from musicdl_tool.library_db import LibraryIndex


def _wait_until(pred, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


class TestLibraryIndex(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.music_dir = self.root / "music"
        self.music_dir.mkdir()
        self.db_path = self.root / "library.db"
        self.manifest_path = self.root / "tags_manifest.json"

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_manifest_import_and_query(self):
        manifest = {
            "scanned_at": "2026-12-13T12:00:00+00:00",
            "total_tracks": 3,
            "flagged_tracks": 1,
            "tracks": [
                {
                    "file": "a2.flac",
                    "ext": ".flac",
                    "size_bytes": 1000,
                    "sample_rate": 48000,
                    "bits_per_sample": 24,
                    "bitrate": 1500000,
                    "duration": 200.0,
                    "title": "Song Two",
                    "artist": "Artist A",
                    "album": "Album One",
                    "albumartist": "Artist A",
                    "tracknumber": "2",
                    "discnumber": "1",
                    "date": "2024",
                    "genre": "Pop",
                    "has_cover": True,
                    "error": "",
                    "issues": [],
                },
                {
                    "file": "a1.flac",
                    "ext": ".flac",
                    "size_bytes": 900,
                    "sample_rate": 48000,
                    "bits_per_sample": 24,
                    "bitrate": 1400000,
                    "duration": 180.0,
                    "title": "Song One",
                    "artist": "Artist A",
                    "album": "Album One",
                    "albumartist": "Artist A",
                    "tracknumber": "1",
                    "discnumber": "1",
                    "date": "2024",
                    "genre": "Pop",
                    "has_cover": True,
                    "error": "",
                    "issues": [],
                },
                {
                    "file": "b1.mp3",
                    "ext": ".mp3",
                    "size_bytes": 500,
                    "sample_rate": 44100,
                    "bits_per_sample": 16,
                    "bitrate": 320000,
                    "duration": 150.0,
                    "title": "Song Three",
                    "artist": "Artist B",
                    "album": "Album Two",
                    "albumartist": "Artist B",
                    "tracknumber": "",
                    "discnumber": "",
                    "date": "2023",
                    "genre": "Rock",
                    "has_cover": False,
                    "error": "",
                    "issues": ["missing_tracknumber"],
                },
            ],
        }
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        idx = LibraryIndex(
            music_dir=self.music_dir,
            db_path=self.db_path,
            manifest_path=self.manifest_path,
        )
        try:
            st = idx.get_status()
            self.assertEqual(st["total_tracks"], 3)
            self.assertEqual(st["flagged_tracks"], 1)
            self.assertTrue(st["has_data"])

            flagged = idx.query_tracks(issue_only=True)
            self.assertEqual(flagged["filtered_total"], 1)
            self.assertEqual(flagged["tracks"][0]["file"], "b1.mp3")

            albums = idx.list_albums(sort="tracks")
            self.assertEqual(len(albums), 2)
            self.assertEqual(albums[0]["album"], "Album One")
            self.assertEqual(albums[0]["track_count"], 2)

            album_tracks = idx.get_album_tracks("Album One")
            self.assertEqual([t["file"] for t in album_tracks], ["a1.flac", "a2.flac"])

            artists = idx.list_artists()
            self.assertEqual(artists[0]["artist"], "Artist A")
            detail = idx.get_artist_detail("Artist A")
            self.assertEqual(len(detail["tracks"]), 2)
            self.assertEqual(len(detail["albums"]), 1)
        finally:
            idx.close()

    def test_incremental_sync_and_upsert(self):
        track = self.music_dir / "new.flac"
        track.write_bytes(b"fake-flac-data")

        fake_tags = {
            "ext": ".flac",
            "size_bytes": 14,
            "sample_rate": 48000,
            "bits_per_sample": 24,
            "bitrate": 1600000,
            "duration": 120.0,
            "title": "New Song",
            "artist": "Singer",
            "album": "Single",
            "albumartist": "",
            "tracknumber": "1",
            "discnumber": "1",
            "date": "2026",
            "genre": "",
            "has_cover": True,
            "error": "",
        }
        idx = LibraryIndex(music_dir=self.music_dir, db_path=self.db_path)
        try:
            with patch("musicdl_tool.library_db.read_tags", return_value=fake_tags), patch(
                "musicdl_tool.library_db.detect_issues", return_value=[]
            ):
                res1 = idx.sync()
                self.assertEqual(res1["added"], 1)
                self.assertEqual(res1["total_tracks"], 1)

                res2 = idx.sync()
                self.assertEqual(res2["added"], 0)
                self.assertEqual(res2["updated"], 0)

                updated = idx.upsert_track(
                    track,
                    lossless_info={"verdict": "true_lossless", "cutoff_hz": 22050.0},
                )
                self.assertEqual(updated["lossless_verdict"], "true_lossless")
                self.assertEqual(updated["lossless_cutoff_hz"], 22050.0)

                track.unlink()
                res3 = idx.sync()
                self.assertEqual(res3["removed"], 1)
                self.assertEqual(res3["total_tracks"], 0)
        finally:
            idx.close()


class TestLyrics(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        with lyrics._MISS_LOCK:
            lyrics._MISS_CACHE.clear()

    def tearDown(self):
        with lyrics._MISS_LOCK:
            lyrics._MISS_CACHE.clear()
        self._tmpdir.cleanup()

    def test_local_lrc_priority(self):
        flac = self.root / "demo.flac"
        flac.write_bytes(b"")
        lrc = self.root / "demo.lrc"
        lrc.write_text("[00:01.00]本地歌词", encoding="utf-8")

        with patch("musicdl_tool.lyrics.fetch_netease_lyrics") as m_ne, patch(
            "musicdl_tool.lyrics.fetch_lrclib"
        ) as m_lr:
            res = lyrics.get_lyrics(flac, fetch_online=True, force=False, save_lrc=True)
            self.assertEqual(res["source"], "lrc")
            self.assertIn("本地歌词", res["lyrics"])
            m_ne.assert_not_called()
            m_lr.assert_not_called()

    def test_online_fetch_saves_sidecar(self):
        flac = self.root / "cn.flac"
        flac.write_bytes(b"")
        fake_res = {
            "lyrics": "[00:01.00]你好世界",
            "translated": "[00:01.00]Hello World",
            "source": "netease",
        }
        with patch(
            "musicdl_tool.lyrics.read_tags",
            return_value={"title": "你好", "artist": "歌手", "album": "", "duration": 180.0},
        ), patch("musicdl_tool.lyrics.fetch_netease_lyrics", return_value=fake_res):
            res = lyrics.get_lyrics(flac, fetch_online=True, force=False, save_lrc=True)
            self.assertEqual(res["source"], "netease")
            self.assertEqual(res["translated"], "[00:01.00]Hello World")
            self.assertTrue(flac.with_suffix(".lrc").exists())

    def test_miss_cache(self):
        flac = self.root / "miss.flac"
        flac.write_bytes(b"")
        with patch(
            "musicdl_tool.lyrics.read_tags",
            return_value={"title": "NoLyrics", "artist": "Nobody", "album": "", "duration": 100.0},
        ), patch("musicdl_tool.lyrics.fetch_lrclib", return_value=None) as m_lr, patch(
            "musicdl_tool.lyrics.fetch_netease_lyrics", return_value=None
        ) as m_ne, patch(
            "musicdl_tool.lyrics.fetch_qq_lyrics", return_value=None
        ) as m_qq:
            r1 = lyrics.get_lyrics(flac, fetch_online=True, force=False, save_lrc=True)
            r2 = lyrics.get_lyrics(flac, fetch_online=True, force=False, save_lrc=True)
            self.assertIsNone(r1["lyrics"])
            self.assertIsNone(r2["lyrics"])
            self.assertEqual(m_lr.call_count, 1)
            self.assertEqual(m_ne.call_count, 1)
            self.assertEqual(m_qq.call_count, 1)


class TestPostprocess(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_postprocess_resilient_and_no_overwrite(self):
        flac = self.root / "song.flac"
        flac.write_bytes(b"fake")

        fake_tags = {
            "title": "Song",
            "artist": "KeepMe",
            "album": "",
            "date": "",
            "tracknumber": "",
            "has_cover": True,
        }
        fake_cands = [
            {
                "title": "Song",
                "artist": "ShouldNotOverwrite",
                "album": "Filled Album",
                "date": "2025",
                "tracknumber": "3",
            }
        ]
        with patch(
            "musicdl_tool.postprocess.check_lossless",
            return_value={"verdict": "true_lossless", "cutoff_hz": 22050.0},
        ), patch("musicdl_tool.postprocess.read_tags", return_value=fake_tags), patch(
            "musicdl_tool.postprocess.search_netease", return_value=fake_cands
        ), patch("musicdl_tool.postprocess.write_tags") as m_write, patch(
            "musicdl_tool.postprocess.get_lyrics",
            return_value={"lyrics": "[00:00.00]Hi", "translated": None, "source": "lrclib"},
        ):
            res = postprocess.postprocess_track(flac)
            self.assertEqual(res["lossless"]["verdict"], "true_lossless")
            self.assertTrue(res["lyrics_saved"])
            m_write.assert_called_once()
            updates = m_write.call_args[0][1]
            self.assertNotIn("artist", updates)
            self.assertEqual(updates["album"], "Filled Album")
            self.assertIn("真无损", res["summary"])
            self.assertIn("已存歌词", res["summary"])

    def test_postprocess_survives_lossless_exception(self):
        flac = self.root / "broken.flac"
        flac.write_bytes(b"fake")
        with patch(
            "musicdl_tool.postprocess.check_lossless", side_effect=RuntimeError("boom")
        ), patch(
            "musicdl_tool.postprocess.read_tags",
            return_value={"title": "X", "artist": "Y", "album": "Z", "date": "2020", "tracknumber": "1", "has_cover": True},
        ), patch(
            "musicdl_tool.postprocess.get_lyrics",
            return_value={"lyrics": None, "translated": None, "source": None},
        ):
            res = postprocess.postprocess_track(flac)
            self.assertIsNone(res["lossless"])
            self.assertEqual(res["summary"], "完成")


class TestDownloadQueuePostprocess(unittest.TestCase):
    def test_on_complete_persists_postprocess_summary(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            music_dir = root / "music"
            music_dir.mkdir()
            db_path = root / "dl.db"

            def fake_dl(_engine, _song, mdir, filename, progress_cb):
                dest = Path(mdir) / f"{filename}.flac"
                dest.write_bytes(b"data")
                progress_cb(4, 4)
                return dest

            def on_complete(saved_path, _play_after):
                return saved_path.name, False, "真无损 · 已存歌词"

            mgr = DownloadQueueManager(
                music_dir=music_dir,
                db_path=db_path,
                on_complete=on_complete,
                downloader_fn=fake_dl,
            )
            try:
                job = mgr.enqueue("c1", "go", {"name": "Song"}, "Song")
                jid = job["job_id"]
                self.assertTrue(_wait_until(lambda: (mgr.get_job(jid) or {}).get("stage") == "done"))
                done = mgr.get_job(jid)
                self.assertEqual(done["postprocess_summary"], "真无损 · 已存歌词")
            finally:
                mgr.shutdown()


if __name__ == "__main__":
    unittest.main()
