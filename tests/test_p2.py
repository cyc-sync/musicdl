from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from musicdl_tool import coreaudio
from musicdl_tool.dsp import (
    EQ_BANDS,
    EQ_PRESETS,
    EqualizerGraph,
    apply_gain_soft_clip,
    db_to_linear,
    read_replaygain_db,
)
from musicdl_tool.library_db import LibraryIndex
from musicdl_tool.player import AudioPlayer
from musicdl_tool.playlist_import import match_playlist_against_library, parse_playlist_url


class TestCoreAudioHog(unittest.TestCase):
    def test_set_device_hog_mode_acquire_and_release(self):
        fake_ca = MagicMock()
        fake_ca.AudioObjectSetPropertyData.return_value = 0
        fake_cf = MagicMock()
        with patch("musicdl_tool.coreaudio._load_frameworks", return_value=(fake_ca, fake_cf)), patch(
            "musicdl_tool.coreaudio._setup_ca_signatures"
        ), patch("musicdl_tool.coreaudio.find_coreaudio_device_id", return_value=42):
            self.assertEqual(coreaudio.set_device_hog_mode("FakeDAC", True), (True, "acquired"))
            self.assertEqual(coreaudio.set_device_hog_mode("FakeDAC", False), (True, "released"))


class TestDSP(unittest.TestCase):
    def test_presets_length(self):
        self.assertEqual(len(EQ_BANDS), 10)
        for name, gains in EQ_PRESETS.items():
            self.assertEqual(len(gains), 10, f"Preset {name} must have 10 bands")

    def test_equalizer_graph_active_and_process(self):
        eq = EqualizerGraph(48000, [5.0, 0, 0, 0, 0, 3.0, 0, 0, 0, -2.0], preamp_db=-1.0)
        try:
            self.assertTrue(eq.is_active)
            x = np.random.randn(2048, 2).astype(np.float32) * 0.2
            y = eq.process(x)
            self.assertEqual(y.shape, (2048, 2))
            self.assertEqual(y.dtype, np.float32)
            self.assertFalse(np.isnan(y).any())
        finally:
            eq.close()

    def test_soft_clip_bounds(self):
        x = np.array([[3.0, -3.0]], dtype=np.float32)
        y = apply_gain_soft_clip(x, 1.0)
        self.assertLessEqual(float(np.max(np.abs(y))), 1.0)
        self.assertAlmostEqual(db_to_linear(0.0), 1.0, places=5)

    def test_read_replaygain_db_mock(self):
        fake_audio = MagicMock()
        fake_audio.tags = {
            "REPLAYGAIN_TRACK_GAIN": "-6.25 dB",
            "REPLAYGAIN_ALBUM_GAIN": "-5.10 dB",
        }
        with patch("musicdl_tool.dsp.MutagenFile", return_value=fake_audio):
            self.assertAlmostEqual(read_replaygain_db("dummy.flac", "track"), -6.25)
            self.assertAlmostEqual(read_replaygain_db("dummy.flac", "album"), -5.10)


class TestPlayerP2Config(unittest.TestCase):
    def test_config_persistence_and_validation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            music_dir = root / "music"
            music_dir.mkdir()
            state_path = root / "player_state.json"

            p1 = AudioPlayer(music_dir=music_dir, state_path=state_path)
            try:
                gains = [1.0, 2.0, 0.0, -1.0, 0.5, 1.5, 2.5, -0.5, 0.0, 3.0]
                p1.update_config(
                    exclusive_mode=True,
                    replaygain_mode="album",
                    eq_enabled=True,
                    eq_gains=gains,
                    eq_preamp_db=-2.0,
                )
                with self.assertRaises(ValueError):
                    p1.update_config(replaygain_mode="invalid")
            finally:
                p1.shutdown()

            p2 = AudioPlayer(music_dir=music_dir, state_path=state_path)
            try:
                st = p2.get_state()
                self.assertTrue(st["exclusive_mode"])
                self.assertEqual(st["replaygain_mode"], "album")
                self.assertTrue(st["eq_enabled"])
                self.assertEqual(st["eq_gains"], gains)
                self.assertAlmostEqual(st["eq_preamp_db"], -2.0)
            finally:
                p2.shutdown()


class TestSmartPlaylistsAndQuality(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.music_dir = self.root / "music"
        self.music_dir.mkdir()
        self.db_path = self.root / "lib.db"
        self.manifest_path = self.root / "tags_manifest.json"
        manifest = {
            "scanned_at": "2026-12-13T12:00:00Z",
            "total_tracks": 3,
            "flagged_tracks": 1,
            "tracks": [
                {
                    "file": "hi.flac",
                    "ext": ".flac",
                    "sample_rate": 96000,
                    "bits_per_sample": 24,
                    "title": "HiRes Song",
                    "artist": "Alpha",
                    "album": "A1",
                    "tracknumber": "1",
                    "issues": [],
                },
                {
                    "file": "fake.flac",
                    "ext": ".flac",
                    "sample_rate": 44100,
                    "bits_per_sample": 16,
                    "title": "Fake Song",
                    "artist": "Beta",
                    "album": "B1",
                    "tracknumber": "1",
                    "issues": [],
                },
                {
                    "file": "lossy.mp3",
                    "ext": ".mp3",
                    "sample_rate": 44100,
                    "bits_per_sample": 16,
                    "title": "MP3 Song",
                    "artist": "Gamma",
                    "album": "C1",
                    "tracknumber": "",
                    "issues": ["missing_tracknumber"],
                },
            ],
        }
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.db = LibraryIndex(
            music_dir=self.music_dir,
            db_path=self.db_path,
            manifest_path=self.manifest_path,
        )

    def tearDown(self):
        self.db.close()
        self._tmpdir.cleanup()

    def test_smart_playlists_and_quality_summary(self):
        self.db.update_lossless_verdict("hi.flac", "true_lossless", 22050.0)
        self.db.update_lossless_verdict("fake.flac", "suspect_fake", 16000.0)

        smarts = {p["id"]: p["track_count"] for p in self.db.list_smart_playlists()}
        self.assertEqual(smarts["hires"], 1)
        self.assertEqual(smarts["true_lossless"], 1)
        self.assertEqual(smarts["suspect_fake"], 1)
        self.assertEqual(smarts["missing_tags"], 1)
        self.assertEqual(smarts["recent_added"], 3)

        fake_tracks = self.db.get_smart_playlist_tracks("suspect_fake")
        self.assertEqual([t["file"] for t in fake_tracks], ["fake.flac"])

        summary = self.db.get_quality_summary()
        self.assertEqual(summary["counts"]["true_lossless"], 1)
        self.assertEqual(summary["counts"]["suspect_fake"], 1)
        self.assertEqual(summary["counts"]["unchecked_lossless"], 0)
        self.assertEqual(summary["counts"]["lossy"], 1)
        self.assertEqual(summary["checked_tracks"][0]["file"], "fake.flac")


class TestPlaylistImport(unittest.TestCase):
    def test_parse_playlist_url(self):
        self.assertEqual(parse_playlist_url("https://music.163.com/#/playlist?id=123456"), ("netease", "123456"))
        self.assertEqual(parse_playlist_url("https://music.163.com/playlist/987654"), ("netease", "987654"))
        self.assertEqual(parse_playlist_url("55555"), ("netease", "55555"))
        self.assertEqual(parse_playlist_url("https://y.qq.com/n/ryqq/playlist/777888"), ("qq", "777888"))
        self.assertIsNone(parse_playlist_url("https://example.com"))

    def test_match_playlist_against_library(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "total_tracks": 1,
                        "tracks": [
                            {
                                "file": "a.flac",
                                "ext": ".flac",
                                "title": "Track A",
                                "artist": "Artist A",
                                "album": "Alb",
                                "issues": [],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            idx = LibraryIndex(music_dir=root, db_path=root / "lib.db", manifest_path=manifest)
            try:
                remote = [
                    {"title": "Track A (Remastered)", "artist": "Artist A", "album": "Alb", "duration": 200.0},
                    {"title": "Missing Track", "artist": "Artist B", "album": "Alb2", "duration": 180.0},
                ]
                diff = match_playlist_against_library(remote, idx)
                self.assertEqual(diff["total"], 2)
                self.assertEqual(diff["matched_count"], 1)
                self.assertEqual(diff["missing_count"], 1)
                self.assertEqual(diff["matched"][0]["local_file"], "a.flac")
            finally:
                idx.close()


if __name__ == "__main__":
    unittest.main()
