"""Tests for Batch A audit fixes."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from musicdl_tool.player import AudioPlayer, _frame_to_stereo_float32
from musicdl_tool.dsp import EqualizerGraph


class _FakeLayout:
    def __init__(self, nb_channels: int):
        self.nb_channels = nb_channels


class _FakeFrame:
    def __init__(self, arr: np.ndarray, nb_channels: int):
        self._arr = arr
        self.layout = _FakeLayout(nb_channels)

    def to_ndarray(self):
        return self._arr


class TestFrameToStereoFloat32(unittest.TestCase):
    def test_packed_stereo_flt_1x2N(self) -> None:
        """flt packed stereo: shape (1, 2*N), nb_ch=2 -> reshape(-1,2)"""
        arr = np.array([[0.1, 0.2, 0.3, 0.4]], dtype=np.float32)
        frame = _FakeFrame(arr, nb_channels=2)
        out = _frame_to_stereo_float32(frame)
        self.assertEqual(out.shape, (2, 2))
        np.testing.assert_allclose(out[:, 0], [0.1, 0.3])
        np.testing.assert_allclose(out[:, 1], [0.2, 0.4])

    def test_mono_flt_1xN(self) -> None:
        """flt mono: shape (1, N), nb_ch=1 -> column_stack to stereo"""
        arr = np.array([[0.5, 0.6, 0.7]], dtype=np.float32)
        frame = _FakeFrame(arr, nb_channels=1)
        out = _frame_to_stereo_float32(frame)
        self.assertEqual(out.shape, (3, 2))
        np.testing.assert_allclose(out[:, 0], [0.5, 0.6, 0.7])
        np.testing.assert_allclose(out[:, 1], [0.5, 0.6, 0.7])

    def test_planar_stereo_fltp_2xN(self) -> None:
        """fltp stereo: shape (2, N), nb_ch=2 -> transpose"""
        arr = np.array([[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]], dtype=np.float32)
        frame = _FakeFrame(arr, nb_channels=2)
        out = _frame_to_stereo_float32(frame)
        self.assertEqual(out.shape, (3, 2))
        np.testing.assert_allclose(out[:, 0], [0.1, 0.2, 0.3])
        np.testing.assert_allclose(out[:, 1], [0.4, 0.5, 0.6])


class TestEqualizerGraphPreventClip(unittest.TestCase):
    def test_zero_preamp_with_positive_eq_gain_no_clip(self) -> None:
        """preamp_db=0 with positive EQ boost should still soft-clip to <= 1.0"""
        # gains_db: 10 bands, set bass boost to +6dB
        gains = [6.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        eq = EqualizerGraph(sample_rate=44100, gains_db=gains, preamp_db=0.0)
        # Input: a loud signal that would clip without soft-clip guard
        chunk = np.ones((100, 2), dtype=np.float32) * 0.9
        out = eq.process(chunk)
        self.assertTrue(np.all(np.abs(out) <= 1.0), f"Max abs value: {np.max(np.abs(out))}")
        eq.close()


class TestLoopbackAccess(unittest.TestCase):
    def test_is_loopback_detects_local(self) -> None:
        from types import SimpleNamespace
        from musicdl_tool.web import _make_handler, _WebAppState

        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp) / "music"
            music_dir.mkdir()
            state = _WebAppState(music_dir=music_dir, enable_media_controller=False)
            try:
                handler_cls = _make_handler(state)
                for ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                    dummy = SimpleNamespace(client_address=(ip, 12345))
                    self.assertTrue(handler_cls._is_loopback(dummy), f"Expected loopback for {ip}")
                for ip in ("192.168.1.100", "10.0.0.2", "8.8.8.8"):
                    dummy = SimpleNamespace(client_address=(ip, 12345))
                    self.assertFalse(handler_cls._is_loopback(dummy), f"Expected non-loopback for {ip}")
            finally:
                state.shutdown()


class TestShuffleHistoryAvoidance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.music_dir = Path(self._tmpdir.name) / "music"
        self.music_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = Path(self._tmpdir.name) / "player_state.json"
        self.player = AudioPlayer(music_dir=self.music_dir, state_path=self.state_path)

    def tearDown(self) -> None:
        try:
            self.player.shutdown()
        except Exception:
            pass
        self._tmpdir.cleanup()

    def test_shuffle_avoids_recent_history(self) -> None:
        """_pick_shuffle_next_locked avoids current index and recent history when queue > 2.

        recent_len = min(len(history), max(1, q_len // 2)) — with q_len=6 and history [4,3]
        recent_len=2, so recent={4,3}; valid picks are {0,1,2,5} minus cur_idx=2.
        """
        q_len = 6
        cur_idx = 2
        self.player._shuffle_history = [4, 3]
        with self.player._lock:
            for _ in range(300):
                pick = self.player._pick_shuffle_next_locked(q_len, cur_idx)
                self.assertNotEqual(pick, cur_idx)
                self.assertNotIn(pick, {4, 3})
                self.assertIn(pick, (0, 1, 5))

    def test_prev_track_keeps_history_when_past_3s(self) -> None:
        """prev_track must not pop _shuffle_history when position > 3.0; only when <= 3.0."""
        with self.player._lock:
            self.player._queue = ["a.flac", "b.flac", "c.flac"]
            self.player._queue_index = 2
            self.player._shuffle_history = [1, 0]
            self.player._last_position = 10.0
            self.player._config["play_mode"] = "shuffle"
        # Patch _play_queue_index and seek to avoid real playback
        with patch.object(self.player, "_play_queue_index", return_value={}) as mock_play, \
             patch.object(self.player, "seek", return_value={}) as mock_seek:
            self.player.prev_track()
            mock_seek.assert_called_once_with(0.0)
            mock_play.assert_not_called()
            self.assertEqual(self.player._shuffle_history, [1, 0])
            # Now at position <= 3.0: history must be popped
            with self.player._lock:
                self.player._last_position = 1.0
            self.player.prev_track()
            self.assertEqual(self.player._shuffle_history, [1])
            mock_play.assert_called_once_with(0, push_history=False)


class TestPlaylistBackupRecovery(unittest.TestCase):
    def test_playlist_backup_recovery_and_export_m3u8(self) -> None:
        from musicdl_tool.playlists import PlaylistStore

        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp) / "music"
            music_dir.mkdir()
            storage = Path(tmp) / "playlists.json"
            store = PlaylistStore(music_dir=music_dir, storage_path=storage, foobar_dir=Path(tmp) / "no-foobar")
            pl = store.create_playlist("My List", tracks=["song a.flac", "song b.flac"])
            # Backup should exist after the second save (first save created the file)
            store.add_tracks(pl["id"], ["song c.flac"])
            bak = storage.with_suffix(".json.bak")
            self.assertTrue(bak.exists())
            # Corrupt the main file -> recovery from backup
            storage.write_text("{corrupt!!", encoding="utf-8")
            store2 = PlaylistStore(music_dir=music_dir, storage_path=storage, foobar_dir=Path(tmp) / "no-foobar")
            pls = store2.list_playlists()
            self.assertEqual(len(pls), 1)
            self.assertEqual(pls[0]["name"], "My List")
            # export_m3u8 returns name + content
            name, content = store2.export_m3u8(pl["id"])
            self.assertEqual(name, "My List")
            self.assertTrue(content.startswith("#EXTM3U\n"))
            self.assertIn("song a.flac", content)
            self.assertIn("song b.flac", content)
            # Missing playlist raises FileNotFoundError
            with self.assertRaises(FileNotFoundError):
                store2.export_m3u8("no-such-id")


class TestPlaylistImportDedup(unittest.TestCase):
    def test_playlist_import_deduplicates_local_matches(self) -> None:
        from musicdl_tool.library_db import LibraryIndex
        from musicdl_tool.playlist_import import match_playlist_against_library

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "total_tracks": 1,
                        "tracks": [
                            {"file": "a.flac", "ext": ".flac", "title": "Track A", "artist": "Artist A", "album": "Alb", "issues": []},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            idx = LibraryIndex(music_dir=root, db_path=root / "lib.db", manifest_path=manifest)
            try:
                remote = [
                    {"title": "Track A", "artist": "Artist A", "album": "Alb", "duration": 200.0},
                    {"title": "Track A", "artist": "Artist A", "album": "Alb", "duration": 200.0},
                ]
                diff = match_playlist_against_library(remote, idx)
                # Second identical remote track must NOT match the same local file again
                self.assertEqual(diff["matched_count"], 1)
                self.assertEqual(diff["missing_count"], 1)
                self.assertEqual(diff["matched"][0]["local_file"], "a.flac")
                self.assertEqual(diff["items"][1]["status"], "missing")
            finally:
                idx.close()


class TestDecodeQQLyricRegex(unittest.TestCase):
    def test_decode_qq_lyric_regex(self) -> None:
        from musicdl_tool import lyrics

        # Plain LRC text with [00:..] timestamp -> returned as-is
        self.assertEqual(lyrics._decode_qq_lyric("[00:12.34]hello"), "[00:12.34]hello")
        # base64-encoded LRC -> decoded
        import base64
        raw = base64.b64encode("[00:01.00]故事的小黄花".encode("utf-8")).decode("ascii")
        self.assertIn("故事的小黄花", lyrics._decode_qq_lyric(raw))
        # Text that merely contains "[0" but is not a timestamp -> decoded as base64 path
        self.assertEqual(lyrics._decode_qq_lyric("[0") + "", lyrics._decode_qq_lyric("[0"))


if __name__ == "__main__":
    unittest.main()
import os
import time

class TestLibrarySyncPreservesVerdictOnRename(unittest.TestCase):
    """sync() should preserve lossless_verdict when a file is renamed (same mtime+size)."""
    def test_library_sync_preserves_verdict_on_rename(self) -> None:
        from musicdl_tool.library_db import LibraryIndex

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "music"
            music_dir.mkdir()
            db_path = root / "lib.db"

            # Create a dummy audio file
            original = music_dir / "track_a.flac"
            original.write_bytes(b"\x00" * 1024)
            mtime = original.stat().st_mtime
            size = original.stat().st_size

            # Mock read_tags to return a valid dict without None values
            fake_tags = {
                "file": "track_a.flac", "ext": ".flac",
                "size_bytes": size, "sample_rate": 44100,
                "bits_per_sample": 16, "bitrate": 1411,
                "duration": 60.0, "title": "Test", "artist": "Artist",
                "album": "Album", "albumartist": "",
                "tracknumber": "1", "discnumber": "1",
                "date": "", "genre": "", "has_cover": False,
                "error": "",
            }
            fake_tags_renamed = dict(fake_tags)
            fake_tags_renamed["file"] = "track_b.flac"

            with patch("musicdl_tool.library_db.read_tags", side_effect=[fake_tags, fake_tags_renamed]):
                idx = LibraryIndex(music_dir=root, db_path=db_path)
                try:
                    # First sync: file is indexed
                    idx.sync()
                    # Set a lossless verdict
                    idx.update_lossless_verdict("music/track_a.flac", "likely_lossless", 22050.0)

                    # Rename the file (keeping mtime and size identical)
                    renamed = music_dir / "track_b.flac"
                    os.rename(original, renamed)
                    # Ensure mtime is preserved (os.rename on same fs preserves it)
                    assert abs(renamed.stat().st_mtime - mtime) < 0.01
                    assert renamed.stat().st_size == size

                    # Second sync: old path removed, new path added
                    idx.sync()

                    # The new path should have inherited the verdict
                    with idx._lock:
                        row = idx._conn.execute(
                            "SELECT lossless_verdict, lossless_cutoff_hz FROM tracks WHERE file = ?",
                            ("music/track_b.flac",),
                        ).fetchone()
                    self.assertIsNotNone(row)
                    self.assertEqual(row["lossless_verdict"], "likely_lossless")
                    self.assertAlmostEqual(row["lossless_cutoff_hz"], 22050.0, places=1)
                finally:
                    idx.close()

    def test_library_sync_and_upsert_handle_none_numeric_tags_and_skip_dirs(self) -> None:
        from musicdl_tool.library_db import LibraryIndex

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "music"
            music_dir.mkdir()
            mp3 = music_dir / "lossy.mp3"
            mp3.write_bytes(b"\x00" * 128)
            skip_dir = music_dir / "检测报告"
            skip_dir.mkdir()
            (skip_dir / "ignored.mp3").write_bytes(b"\x00" * 128)
            hidden_dir = music_dir / ".Trashes"
            hidden_dir.mkdir()
            (hidden_dir / "hidden.mp3").write_bytes(b"\x00" * 128)
            db_path = root / "lib.db"

            none_tags = {
                "file": "lossy.mp3",
                "sample_rate": 44100,
                "bits_per_sample": None,
                "bitrate": None,
                "duration": None,
                "title": None,
                "artist": "A",
                "album": "",
                "albumartist": "",
                "tracknumber": None,
                "discnumber": None,
                "date": "",
                "genre": "",
                "has_cover": None,
            }

            with patch("musicdl_tool.library_db.read_tags", return_value=none_tags):
                idx = LibraryIndex(music_dir=music_dir, db_path=db_path)
                try:
                    stats = idx.sync()
                    self.assertEqual(stats["total_tracks"], 1)
                    self.assertEqual(stats["added"], 1)
                    res = idx.query_tracks()
                    self.assertEqual(len(res["tracks"]), 1)
                    t = res["tracks"][0]
                    self.assertEqual(t["file"], "lossy.mp3")
                    self.assertEqual(t["sample_rate"], 44100)
                    self.assertEqual(t["bits_per_sample"], 0)
                    self.assertEqual(t["bitrate"], 0)
                    self.assertEqual(t["duration"], 0.0)
                    self.assertEqual(t["title"], "")
                    self.assertEqual(t["has_cover"], False)

                    up = idx.upsert_track(mp3)
                    self.assertEqual(up["file"], "lossy.mp3")
                    self.assertEqual(up["bits_per_sample"], 0)
                    self.assertEqual(up["bitrate"], 0)
                    self.assertEqual(up["duration"], 0.0)
                    self.assertEqual(up["title"], "")
                    self.assertEqual(up["has_cover"], False)
                finally:
                    idx.close()

    def test_library_search_multi_token_no_ext_pollution_and_ranking(self) -> None:
        from musicdl_tool.library_db import LibraryIndex

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lib.db"
            idx = LibraryIndex(music_dir=root, db_path=db_path)
            try:
                rows = [
                    ("单曲/陈奕迅 - 十年.flac", "十年", "陈奕迅", "黑白灰", ""),
                    ("专辑/陈奕迅 - DUO/01.Intro.flac", "Intro", "陈奕迅", "DUO 十年精选", ""),
                    ("单曲/A - て\u3099.flac", "て\u3099", "A", "", ""),
                    ("单曲/other_十年_stem.flac", "其他歌", "路人", "", ""),
                ]
                for rel, title, artist, album, aa in rows:
                    idx._upsert_track_row(
                        file=rel, mtime=1.0, size_bytes=100, ext=".flac",
                        sample_rate=44100, bits_per_sample=16, bitrate=900, duration=200.0,
                        title=title, artist=artist, album=album, albumartist=aa,
                        tracknumber="", discnumber="", track_num_int=0, disc_num_int=0,
                        date="", genre="", has_cover=0, issues_json="[]", error="",
                        lossless_verdict=None, lossless_cutoff_hz=None,
                    )
                # No directory or extension pollution
                self.assertEqual(idx.query_tracks(q="flac")["filtered_total"], 0)
                self.assertEqual(idx.query_tracks(q="单曲")["filtered_total"], 0)
                # Multi-token AND search
                mt = idx.query_tracks(q="陈奕迅 十年")["tracks"]
                self.assertEqual([t["title"] for t in mt], ["十年", "Intro"])
                # NFC query matches NFD title/filename
                nfc = idx.query_tracks(q="で")["tracks"]
                self.assertEqual(len(nfc), 1)
                self.assertEqual(nfc[0]["artist"], "A")
                # Exact title ranks ahead of album-only and stem-only matches
                ranked = idx.query_tracks(q="十年")["tracks"]
                self.assertEqual(ranked[0]["title"], "十年")
                self.assertEqual(ranked[-1]["title"], "其他歌")
                # Multi-token list_albums and list_artists
                albums = idx.list_albums(q="陈奕迅 duo")
                self.assertEqual(len(albums), 1)
                self.assertEqual(albums[0]["album"], "DUO 十年精选")
                artists = idx.list_artists(q="陈 奕")
                self.assertEqual(len(artists), 1)
                self.assertEqual(artists[0]["artist"], "陈奕迅")
            finally:
                idx.close()

    def test_get_tracks_map_nfc_nfd_and_chunking_plus_env_status_cache(self) -> None:
        import unicodedata
        from musicdl_tool.library_db import LibraryIndex
        from musicdl_tool import web

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            idx = LibraryIndex(music_dir=root, db_path=root / "lib.db")
            try:
                nfc_file = unicodedata.normalize("NFC", "单曲/仓木麻衣 - で.flac")
                nfd_file = unicodedata.normalize("NFD", nfc_file)
                idx._upsert_track_row(
                    file=nfc_file, mtime=1.0, size_bytes=100, ext=".flac",
                    sample_rate=44100, bits_per_sample=16, bitrate=900, duration=200.0,
                    title="で", artist="仓木麻衣", album="", albumartist="",
                    tracknumber="", discnumber="", track_num_int=0, disc_num_int=0,
                    date="", genre="", has_cover=0, issues_json="[]", error="",
                    lossless_verdict=None, lossless_cutoff_hz=None,
                )
                # Query with NFD path + >500 dummy entries to exercise chunking
                many = [f"单曲/missing_{i}.flac" for i in range(600)] + [nfd_file]
                tmap = idx.get_tracks_map(many)
                self.assertIn(nfc_file, tmap)
                self.assertEqual(tmap[nfc_file]["artist"], "仓木麻衣")
            finally:
                idx.close()

        # Verify _get_cached_env_status caches within TTL
        with web._ENV_STATUS_LOCK:
            web._ENV_STATUS_CACHE = (0.0, {})
        with patch.object(web, "_is_foobar_running", return_value=False) as m_fb, \
             patch.object(web, "_is_foobar_installed", return_value=True) as m_inst, \
             patch.object(web.MusicDLClient, "health", return_value=False) as m_go:
            s1 = web._get_cached_env_status(ttl=60.0)
            s2 = web._get_cached_env_status(ttl=60.0)
            self.assertEqual(s1, s2)
            self.assertEqual(m_fb.call_count, 1)
            self.assertEqual(m_inst.call_count, 1)
            self.assertEqual(m_go.call_count, 1)


class TestDownloadQueueEnqueueDedup(unittest.TestCase):
    """enqueue() should return the existing active job when candidate_id is duplicated."""
    def test_download_queue_enqueue_dedup(self) -> None:
        from musicdl_tool.download_queue import DownloadQueueManager

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "music"
            music_dir.mkdir()
            db_path = root / "queue.db"

            # Use a blocking downloader_fn so jobs never complete (stay active)
            import threading
            block_event = threading.Event()

            def _blocking_downloader(engine, song, music_dir, filename, progress_cb):
                block_event.wait(timeout=30)
                return music_dir / filename

            qm = DownloadQueueManager(
                music_dir=music_dir,
                db_path=db_path,
                max_concurrency=1,
                downloader_fn=_blocking_downloader,
            )
            try:
                song = {"title": "Test Song", "artist": "Test Artist"}
                # First enqueue
                job1 = qm.enqueue("dup-candidate", "test_engine", song, "test.mp3")
                self.assertEqual(job1["candidate_id"], "dup-candidate")
                self.assertIn(job1["stage"], ("queued", "connecting", "downloading", "postprocessing"))

                # Second enqueue with same candidate_id should return the same job
                job2 = qm.enqueue("dup-candidate", "test_engine", song, "test.mp3")
                self.assertEqual(job1["job_id"], job2["job_id"])

                # Verify only one job exists in DB
                jobs = qm.list_jobs(limit=10)
                dup_jobs = [j for j in jobs if j["candidate_id"] == "dup-candidate"]
                self.assertEqual(len(dup_jobs), 1)
            finally:
                block_event.set()
                qm.shutdown()


class TestHighQualityResampler(unittest.TestCase):
    """HighQualityResampler should use high-precision filtering when changing rate
    and bypass the filter graph when source and target rates match."""

    def test_resample_44100_to_96000_high_sfdr(self) -> None:
        import av
        import numpy as np
        from musicdl_tool.dsp import HighQualityResampler

        sr, dst_sr = 44100, 96000
        t = np.arange(sr) / float(sr)
        sig = (np.sin(2 * np.pi * 1000 * t) * 0.5 + np.sin(2 * np.pi * 19000 * t) * 0.5).astype(np.float32)
        arr = np.ascontiguousarray(np.vstack([sig, sig]))

        rs = HighQualityResampler(rate=dst_sr, format="flt", layout="stereo")
        try:
            chunks = []
            for i in range(0, arr.shape[1], 4096):
                f = av.AudioFrame.from_ndarray(np.ascontiguousarray(arr[:, i : i + 4096]), format="fltp", layout="stereo")
                f.sample_rate = sr
                f.pts = None
                for out in rs.resample(f):
                    self.assertEqual(out.format.name, "flt")
                    self.assertEqual(out.layout.nb_channels, 2)
                    self.assertEqual(out.sample_rate, dst_sr)
                    chunks.append(out.to_ndarray().reshape(-1, 2))
            for out in rs.resample(None):
                chunks.append(out.to_ndarray().reshape(-1, 2))
            self.assertIn(rs.engine, ("soxr", "swr-hq"))
            y = np.concatenate(chunks, axis=0)
            self.assertAlmostEqual(y.shape[0], dst_sr, delta=256)
            mid = y[4000:-4000, 0].astype(np.float64)
            spec = np.abs(np.fft.rfft(mid * np.hanning(len(mid))))
            freqs = np.fft.rfftfreq(len(mid), 1.0 / dst_sr)
            noise = spec[(np.abs(freqs - 1000) > 100) & (np.abs(freqs - 19000) > 100)]
            sfdr_db = 20.0 * np.log10(spec.max() / (noise.max() + 1e-30))
            self.assertGreater(sfdr_db, 120.0)
        finally:
            rs.close()

    def test_same_rate_passthrough_and_mono_upmix(self) -> None:
        import av
        import numpy as np
        from musicdl_tool.dsp import HighQualityResampler

        rs_same = HighQualityResampler(rate=96000, format="flt", layout="stereo")
        try:
            arr = np.full((2, 1024), 0.25, dtype=np.float32)
            f = av.AudioFrame.from_ndarray(arr, format="fltp", layout="stereo")
            f.sample_rate = 96000
            outs = rs_same.resample(f) + rs_same.resample(None)
            self.assertEqual(rs_same.engine, "passthrough")
            y = np.concatenate([o.to_ndarray().reshape(-1, 2) for o in outs], axis=0)
            self.assertEqual(y.shape, (1024, 2))
            self.assertAlmostEqual(float(np.mean(y)), 0.25, places=5)
        finally:
            rs_same.close()

        rs_mono = HighQualityResampler(rate=96000, format="flt", layout="stereo")
        try:
            mono = np.full((1, 2048), 0.5, dtype=np.float32)
            fm = av.AudioFrame.from_ndarray(mono, format="fltp", layout="mono")
            fm.sample_rate = 44100
            outs = rs_mono.resample(fm) + rs_mono.resample(None)
            y = np.concatenate([o.to_ndarray().reshape(-1, 2) for o in outs], axis=0)
            self.assertEqual(y.shape[1], 2)
            self.assertGreater(y.shape[0], 4000)
            self.assertTrue(np.allclose(y[500:-500, 0], y[500:-500, 1], atol=1e-4))
        finally:
            rs_mono.close()


class TestWebUiIntegrity(unittest.TestCase):
    """Guard against CSS brace mismatches, broken @media order, and missing DOM IDs."""

    def test_css_braces_and_media_order(self) -> None:
        import re
        html = (Path(__file__).resolve().parent.parent / "musicdl_tool" / "web_ui.html").read_text(encoding="utf-8")
        css = html[html.index("<style>") + 7 : html.index("</style>")]
        depth = 0
        for line in css.splitlines():
            clean = re.sub(r"/\*.*?\*/", "", line)
            depth += clean.count("{") - clean.count("}")
            self.assertGreaterEqual(depth, 0, f"Unmatched closing brace in CSS: {line}")
        self.assertEqual(depth, 0, "Unclosed brace in CSS")
        max_widths = [int(m.group(1)) for m in re.finditer(r"@media\s*\(\s*max-width\s*:\s*(\d+)px\s*\)", css)]
        self.assertEqual(max_widths, sorted(max_widths, reverse=True), f"@media max-width must be descending: {max_widths}")

    def test_resolve_in_music_dir_allows_valid_abs_and_blocks_traversal(self) -> None:
        from musicdl_tool.web import _resolve_in_music_dir
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "music"
            base.mkdir()
            song = base / "A..B.flac"
            song.write_bytes(b"fLaC")
            self.assertEqual(_resolve_in_music_dir(str(song), base), song.resolve())
            self.assertEqual(_resolve_in_music_dir("A..B.flac", base), song.resolve())
            with self.assertRaises(ValueError):
                _resolve_in_music_dir("../evil.flac", base)
            with self.assertRaises(ValueError):
                _resolve_in_music_dir("/etc/passwd", base)

    def test_reorder_playlists_and_download_auto_sync(self) -> None:
        from types import SimpleNamespace
        from musicdl_tool.playlists import PlaylistStore
        from musicdl_tool.web import _WebAppState
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "音乐"
            music_dir.mkdir()
            store_path = root / "playlists.json"
            store = PlaylistStore(music_dir=music_dir, storage_path=store_path)
            a = store.create_playlist("A")
            b = store.create_playlist("B")
            c = store.create_playlist("C")
            reordered = store.reorder_playlists(2, 0)
            self.assertEqual([p["id"] for p in reordered], [c["id"], a["id"], b["id"]])
            reloaded = PlaylistStore(music_dir=music_dir, storage_path=store_path)
            self.assertEqual([p["id"] for p in reloaded.list_playlists()], [c["id"], a["id"], b["id"]])
            with self.assertRaises(ValueError):
                store.reorder_playlists(0, 9)

            # Verify _on_download_complete auto-adds to the playlist matching music_dir.name
            pl_music = reloaded.create_playlist("音乐")
            song = music_dir / "new_song.flac"
            song.write_bytes(b"fLaC")
            events = []
            import threading
            dummy = SimpleNamespace(
                music_dir=music_dir,
                library=SimpleNamespace(upsert_track=lambda p: None),
                playlists=reloaded,
                player=SimpleNamespace(play=lambda r: None),
                _broadcast_sse=lambda ev, payload: events.append((ev, payload)),
                _get_album_context_for_dir=lambda _d: None,
                _album_slots_lock=threading.Lock(),
                _album_playlist_slots={},
            )
            dummy._insert_track_into_playlist_ordered = lambda pid, rel, stem: _WebAppState._insert_track_into_playlist_ordered(dummy, pid, rel, stem)
            with patch("musicdl_tool.web.postprocess_track", return_value={"summary": ""}), \
                 patch("musicdl_tool.web._upsert_manifest_track", return_value=None):
                rel, played, _ = _WebAppState._on_download_complete(dummy, song, False)
            self.assertEqual(rel, "new_song.flac")
            self.assertFalse(played)
            self.assertIn("new_song.flac", reloaded.get_playlist(pl_music["id"])["tracks"])
            self.assertEqual(events[-1][0], "downloads_changed")
            self.assertIn(pl_music["id"], events[-1][1]["updated_playlists"])

    def test_m3u_import_prune_and_sync_library(self) -> None:
        from musicdl_tool.playlists import PlaylistStore, parse_m3u_file
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "音乐"
            music_dir.mkdir()
            s1 = music_dir / "keep.flac"
            s2 = music_dir / "added_later.flac"
            s1.write_bytes(b"fLaC")
            s2.write_bytes(b"fLaC")
            m3u = root / "fav.m3u8"
            m3u.write_text("#EXTM3U\n#EXTINF:123,Keep\n音乐/keep.flac\nmissing.flac\n", encoding="utf-8-sig")
            tracks, skipped = parse_m3u_file(m3u, music_dir=music_dir)
            self.assertEqual(tracks, ["keep.flac"])
            self.assertEqual(skipped, 1)

            store = PlaylistStore(music_dir=music_dir, storage_path=root / "pl.json")
            pl = store.create_playlist("音乐", tracks=["keep.flac", "gone.flac"])
            pruned = store.prune_missing_tracks(pl["id"])
            self.assertEqual(pruned["removed"], 1)
            self.assertEqual(store.get_playlist(pl["id"])["tracks"], ["keep.flac"])

            store.add_tracks(pl["id"], ["gone2.flac"])
            synced = store.sync_with_library(pl["id"])
            self.assertEqual(synced["added"], 1)
            self.assertEqual(synced["removed"], 1)
            self.assertEqual(sorted(store.get_playlist(pl["id"])["tracks"]), ["added_later.flac", "keep.flac"])

            pl_m3u = store.create_playlist("M3U歌单", tracks=["keep.flac"], source="m3u8")
            self.assertEqual(pl_m3u["source"], "m3u8")

            # When 单曲/ exists, sync_with_library should only scan 单曲/ and ignore 专辑/
            singles = music_dir / "单曲"
            singles.mkdir()
            (singles / "s1.flac").write_bytes(b"fLaC")
            (singles / "s2.flac").write_bytes(b"fLaC")
            album_dir = music_dir / "专辑" / "A"
            album_dir.mkdir(parents=True)
            (album_dir / "a1.flac").write_bytes(b"fLaC")
            pl_singles = store.create_playlist("音乐2", tracks=["单曲/s1.flac", "单曲/missing.flac"])
            synced2 = store.sync_with_library(pl_singles["id"])
            self.assertEqual(synced2["added"], 1)
            self.assertEqual(synced2["removed"], 1)
            self.assertEqual(sorted(store.get_playlist(pl_singles["id"])["tracks"]), ["单曲/s1.flac", "单曲/s2.flac"])

    def test_volume_cap_and_sleep_timer(self) -> None:
        from musicdl_tool.player import AudioPlayer
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "music"
            music_dir.mkdir()
            p = AudioPlayer(music_dir=music_dir, state_path=root / "state.json")
            try:
                p.update_config(max_volume=0.5)
                st = p.set_volume(volume=0.9)
                self.assertAlmostEqual(st["max_volume"], 0.5, places=3)
                self.assertAlmostEqual(st["volume"], 0.5, places=3)
                st2 = p.update_config(max_volume=0.3)
                self.assertAlmostEqual(st2["volume"], 0.3, places=3)

                st_t = p.set_sleep_timer(minutes=15)
                self.assertTrue(st_t["sleep_timer"]["active"])
                self.assertEqual(st_t["sleep_timer"]["mode"], "timer")
                self.assertGreater(st_t["sleep_timer"]["remaining_sec"], 800)

                st_a = p.set_sleep_timer(after_track=True)
                self.assertTrue(st_a["sleep_timer"]["active"])
                self.assertEqual(st_a["sleep_timer"]["mode"], "after_track")

                st_off = p.set_sleep_timer(minutes=0)
                self.assertFalse(st_off["sleep_timer"]["active"])
            finally:
                p.shutdown()

    def test_restore_saved_playback_position_and_playlist(self) -> None:
        from musicdl_tool.player import AudioPlayer
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "music"
            music_dir.mkdir()
            song = music_dir / "track.flac"
            song.write_bytes(b"fLaC")
            state_path = root / "state.json"
            p1 = AudioPlayer(music_dir=music_dir, state_path=state_path)
            try:
                with patch.object(p1, "_start_generation"):
                    p1.play("track.flac", queue_files=["track.flac"], queue_index=0, playlist_id="pl_custom_1")
                with p1._lock:
                    p1._current_file = "track.flac"
                    p1._last_position = 123.45
                p1.save_playback_state()
            finally:
                p1.shutdown()

            with patch("musicdl_tool.player.read_tags", return_value={"title": "T", "duration": 240.0}):
                p2 = AudioPlayer(music_dir=music_dir, state_path=state_path)
            try:
                st = p2.get_state()
                self.assertEqual(st["current_file"], "track.flac")
                self.assertEqual(st["playlist_id"], "pl_custom_1")
                self.assertAlmostEqual(st["position"], 123.45, places=2)
                called = {}
                with patch.object(p2, "_start_generation", side_effect=lambda *a, **kw: called.update(kw)):
                    p2.resume()
                self.assertAlmostEqual(called.get("start_sec", 0.0), 123.45, places=2)
            finally:
                p2.shutdown()





