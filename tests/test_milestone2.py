from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from musicdl_tool import lyrics, playlist_import, tags
from musicdl_tool.library_db import LibraryIndex

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_UI_PATH = PROJECT_ROOT / "musicdl_tool" / "web_ui.html"


class TestPlaylistLowQualityDiff(unittest.TestCase):
    def test_flags_fake_lossless_and_lossy_matches(self) -> None:
        lib = MagicMock()
        lib.query_tracks.return_value = {
            "tracks": [
                {
                    "file": "fake.flac",
                    "title": "Fake Song",
                    "artist": "Artist A",
                    "ext": ".flac",
                    "lossless_verdict": "fake_upsampled",
                },
                {
                    "file": "lossy.mp3",
                    "title": "Lossy Song",
                    "artist": "Artist B",
                    "ext": ".mp3",
                    "lossless_verdict": "",
                },
                {
                    "file": "good.flac",
                    "title": "Good Song",
                    "artist": "Artist C",
                    "ext": ".flac",
                    "lossless_verdict": "likely_lossless",
                },
            ]
        }
        remote = [
            {"title": "Fake Song", "artist": "Artist A"},
            {"title": "Lossy Song", "artist": "Artist B"},
            {"title": "Good Song", "artist": "Artist C"},
            {"title": "Missing Song", "artist": "Artist D"},
        ]
        res = playlist_import.match_playlist_against_library(remote, lib)
        self.assertEqual(res["matched_count"], 3)
        self.assertEqual(res["missing_count"], 1)
        self.assertEqual(res["low_quality_count"], 2)
        reasons = {x["title"]: x["low_quality_reason"] for x in res["low_quality"]}
        self.assertEqual(reasons["Fake Song"], "fake_lossless")
        self.assertEqual(reasons["Lossy Song"], "lossy")


class TestQQLyricsAndOffset(unittest.TestCase):
    def test_fetch_qq_lyrics_decodes_base64(self) -> None:
        search_resp = MagicMock()
        search_resp.raise_for_status.return_value = None
        search_resp.json.return_value = {
            "data": {
                "song": {
                    "list": [
                        {
                            "songmid": "001ABC",
                            "songname": "晴天",
                            "singer": [{"name": "周杰伦"}],
                        }
                    ]
                }
            }
        }
        lrc_b64 = base64.b64encode("[00:01.00]故事的小黄花".encode("utf-8")).decode("ascii")
        lyric_resp = MagicMock()
        lyric_resp.raise_for_status.return_value = None
        lyric_resp.json.return_value = {"lyric": lrc_b64, "trans": ""}

        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.__exit__.return_value = False
        fake_client.get.side_effect = [search_resp, lyric_resp]

        with patch("musicdl_tool.lyrics.httpx.Client", return_value=fake_client):
            res = lyrics.fetch_qq_lyrics("晴天", "周杰伦")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["source"], "qq")
        self.assertIn("故事的小黄花", res["lyrics"])

    def test_lrc_offset_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "song.flac"
            audio.write_bytes(b"fake")
            lrc = Path(tmp) / "song.lrc"
            lrc.write_text("[00:01.00]Hello\n", encoding="utf-8")

            self.assertEqual(lyrics.parse_lrc_offset(lrc.read_text(encoding="utf-8")), 0)
            self.assertTrue(lyrics.set_lrc_offset(audio, -500))
            updated = lrc.read_text(encoding="utf-8")
            self.assertEqual(lyrics.parse_lrc_offset(updated), -500)
            self.assertTrue(lyrics.set_lrc_offset(audio, 1200))
            self.assertEqual(lyrics.parse_lrc_offset(lrc.read_text(encoding="utf-8")), 1200)


class TestBatchTagsAndRollback(unittest.TestCase):
    def test_batch_update_list_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp) / "music"
            music_dir.mkdir()
            bdir = Path(tmp) / "backups"
            fp = music_dir / "track.flac"
            fp.write_bytes(b"fake")

            state = {"title": "Old Title", "artist": "Old Artist"}

            def fake_read(_p: Path):
                return dict(state)

            def fake_write(_p: Path, updates: dict[str, str]):
                state.update(updates)

            with patch("musicdl_tool.tags.read_tags", side_effect=fake_read), patch(
                "musicdl_tool.tags.write_tags", side_effect=fake_write
            ):
                res = tags.batch_update_tags(
                    [{"file": "track.flac", "updates": {"title": "New Title"}}],
                    music_dir=music_dir,
                    backup_dir=bdir,
                )
                self.assertEqual(res["changed_count"], 1)
                self.assertEqual(state["title"], "New Title")
                self.assertIsNotNone(res["backup_file"])

                backups = tags.list_tag_backups(backup_dir=bdir)
                self.assertEqual(len(backups), 1)
                self.assertEqual(backups[0]["name"], res["backup_file"])
                self.assertEqual(backups[0]["count"], 1)

                rb = tags.rollback_tag_backup(
                    res["backup_file"],
                    music_dir=music_dir,
                    backup_dir=bdir,
                )
                self.assertEqual(rb["restored_count"], 1)
                self.assertEqual(state["title"], "Old Title")


class TestDuplicateDetection(unittest.TestCase):
    def test_ranks_best_quality_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp) / "music"
            music_dir.mkdir()
            lib = LibraryIndex(music_dir=music_dir, db_path=Path(tmp) / "lib.db")

            samples = [
                ("song.mp3", "Same Song", "Artist", 44100, 16, ""),
                ("song_fake.flac", "Same Song", "Artist", 96000, 24, "fake_upsampled"),
                ("song_true.flac", "Same Song", "Artist", 44100, 16, "likely_lossless"),
                ("unique.flac", "Unique", "Other", 44100, 16, "likely_lossless"),
            ]
            for name, title, artist, sr, bits, verdict in samples:
                fp = music_dir / name
                fp.write_bytes(b"fake")
                with patch(
                    "musicdl_tool.library_db.read_tags",
                    return_value={
                        "file": name,
                        "title": title,
                        "artist": artist,
                        "album": "Alb",
                        "sample_rate": sr,
                        "bits_per_sample": bits,
                        "duration": 180.0,
                        "size_bytes": 1000,
                    },
                ):
                    lossless = {"verdict": verdict, "cutoff_hz": 22000.0} if verdict else None
                    lib.upsert_track(fp, lossless_info=lossless)

            dups = lib.find_duplicates()
            self.assertEqual(dups["group_count"], 1)
            self.assertEqual(dups["duplicate_count"], 2)
            ranked = dups["groups"][0]["tracks"]
            self.assertEqual(ranked[0]["file"], "song_true.flac")
            self.assertTrue(ranked[0]["recommended_keep"])
            self.assertEqual(ranked[1]["file"], "song.mp3")
            self.assertFalse(ranked[1]["recommended_keep"])
            self.assertEqual(ranked[2]["file"], "song_fake.flac")
            self.assertFalse(ranked[2]["recommended_keep"])


class TestWebUiMilestone2Controls(unittest.TestCase):
    def test_theme_facet_and_lyric_offset_present(self) -> None:
        html = WEB_UI_PATH.read_text(encoding="utf-8")
        self.assertIn('data-theme="light"', html)
        self.assertIn('id="btnThemeToggle"', html)
        self.assertIn('id="libGenre"', html)
        self.assertIn('id="libYear"', html)
        self.assertIn('id="libMinSr"', html)
        self.assertIn('id="btnLyricOffsetMinus"', html)
        self.assertIn('id="btnLyricOffsetPlus"', html)


if __name__ == "__main__":
    unittest.main()
