from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import av
import numpy as np

from musicdl_tool import dsp, enrich, watcher, web
from musicdl_tool.client import MusicDLClient
from musicdl_tool.library_db import LibraryIndex


def _write_test_flac(path: Path, sample_rate: int = 44100, seconds: float = 1.0, amp: float = 0.25) -> None:
    container = av.open(str(path), mode="w", format="flac")
    stream = container.add_stream("flac", rate=sample_rate)
    stream.layout = "stereo"
    n_samples = int(sample_rate * seconds)
    t = np.arange(n_samples, dtype=np.float32) / float(sample_rate)
    wave = (amp * np.sin(2.0 * math.pi * 440.0 * t)).astype(np.float32)
    stereo = np.stack([wave, wave], axis=0)
    # Convert to int16 planar or packed depending on encoder default
    frame = av.AudioFrame.from_ndarray(
        (np.clip(stereo, -1.0, 1.0) * 32767.0).astype(np.int16),
        format="s16p",
        layout="stereo",
    )
    frame.sample_rate = sample_rate
    for packet in stream.encode(frame):
        container.mux(packet)
    for packet in stream.encode(None):
        container.mux(packet)
    container.close()


class TestReplayGainWriteRoundTrip(unittest.TestCase):
    def test_compute_and_write_replaygain_flac(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "tone.flac"
            _write_test_flac(fp, sample_rate=44100, seconds=1.0, amp=0.25)

            rg = dsp.compute_replaygain_ebur128(fp)
            self.assertIsNotNone(rg)
            assert rg is not None
            self.assertIn("track_gain_db", rg)
            self.assertIn("track_peak", rg)
            self.assertGreater(rg["track_peak"], 0.1)
            self.assertLessEqual(rg["track_peak"], 1.0)

            ok = dsp.write_replaygain_tags(
                fp,
                track_gain_db=rg["track_gain_db"],
                track_peak=rg["track_peak"],
                album_gain_db=-3.5,
                album_peak=0.95,
            )
            self.assertTrue(ok)

            read_track = dsp.read_replaygain_db(fp, "track")
            read_album = dsp.read_replaygain_db(fp, "album")
            self.assertIsNotNone(read_track)
            self.assertIsNotNone(read_album)
            assert read_track is not None and read_album is not None
            self.assertAlmostEqual(read_track, rg["track_gain_db"], places=2)
            self.assertAlmostEqual(read_album, -3.5, places=2)


class TestLibraryFacetsAndFilters(unittest.TestCase):
    def test_facets_and_query_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp) / "music"
            music_dir.mkdir()
            lib = LibraryIndex(music_dir=music_dir, db_path=Path(tmp) / "lib.db")

            rows = [
                ("a.flac", "Rock", "2024-05-01", 96000, 24, "likely_lossless"),
                ("b.flac", "Jazz", "2022-01-10", 44100, 16, "fake_upsampled"),
                ("c.flac", "Rock", "2024-08-12", 48000, 24, ""),
            ]
            for name, genre, date, sr, bits, verdict in rows:
                fp = music_dir / name
                fp.write_bytes(b"fake")
                with patch(
                    "musicdl_tool.library_db.read_tags",
                    return_value={
                        "file": name,
                        "title": name,
                        "artist": "Artist",
                        "album": "Album",
                        "genre": genre,
                        "date": date,
                        "sample_rate": sr,
                        "bits_per_sample": bits,
                        "duration": 180.0,
                        "size_bytes": 1000,
                    },
                ):
                    lossless = {"verdict": verdict, "cutoff_hz": 20000.0} if verdict else None
                    lib.upsert_track(fp, lossless_info=lossless)

            facets = lib.list_facets()
            self.assertEqual(facets["genres"][0], {"value": "Rock", "count": 2})
            self.assertEqual(facets["years"][0], {"value": "2024", "count": 2})
            self.assertEqual(facets["sample_rates"][0], {"value": 96000, "count": 1})

            self.assertEqual(
                [t["file"] for t in lib.query_tracks(genre="rock")["tracks"]],
                ["a.flac", "c.flac"],
            )
            self.assertEqual(
                [t["file"] for t in lib.query_tracks(year="2022")["tracks"]],
                ["b.flac"],
            )
            self.assertEqual(
                [t["file"] for t in lib.query_tracks(min_sample_rate=48000)["tracks"]],
                ["a.flac", "c.flac"],
            )
            self.assertEqual(
                [t["file"] for t in lib.query_tracks(verdict="true")["tracks"]],
                ["a.flac"],
            )
            self.assertEqual(
                [t["file"] for t in lib.query_tracks(verdict="fake")["tracks"]],
                ["b.flac"],
            )
            self.assertEqual(
                [t["file"] for t in lib.query_tracks(verdict="unchecked")["tracks"]],
                ["c.flac"],
            )


class TestRichMetadata(unittest.TestCase):
    def test_search_netease_returns_track_disc_year(self) -> None:
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "result": {
                "songs": [
                    {
                        "id": 42,
                        "name": "Track",
                        "no": 3,
                        "cd": "2",
                        "ar": [{"name": "Artist"}],
                        "al": {
                            "name": "Album",
                            "picUrl": "https://example.com/a.jpg",
                            "publishTime": 1704067200000,  # 2024-01-01 UTC
                        },
                        "dt": 200000,
                    }
                ]
            }
        }
        fake_client = MagicMock()
        fake_client.post.return_value = fake_resp
        items = enrich.search_netease("Artist Track", limit=1, client=fake_client)
        self.assertEqual(items[0]["tracknumber"], "3")
        self.assertEqual(items[0]["discnumber"], "2")
        self.assertEqual(items[0]["date"], "2024")

    def test_search_itunes_returns_track_disc_year(self) -> None:
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "results": [
                {
                    "trackName": "Track",
                    "artistName": "Artist",
                    "collectionName": "Album",
                    "trackNumber": 5,
                    "discNumber": 1,
                    "releaseDate": "2023-07-15T07:00:00Z",
                    "trackTimeMillis": 210000,
                    "artworkUrl100": "https://example.com/100x100bb.jpg",
                }
            ]
        }
        fake_client = MagicMock()
        fake_client.get.return_value = fake_resp
        items = enrich.search_itunes("Artist Track", limit=1, client=fake_client)
        self.assertEqual(items[0]["tracknumber"], "5")
        self.assertEqual(items[0]["discnumber"], "1")
        self.assertEqual(items[0]["date"], "2023")


class TestHttpRangeResume(unittest.TestCase):
    def _mock_stream_ctx(self, status_code: int, chunks: list[bytes], content_length: int) -> MagicMock:
        resp = MagicMock()
        resp.status_code = status_code
        resp.headers = {
            "content-length": str(content_length),
            "content-type": "audio/flac",
        }
        resp.raise_for_status.return_value = None
        resp.iter_bytes.return_value = iter(chunks)
        stream_ctx = MagicMock()
        stream_ctx.__enter__.return_value = resp
        stream_ctx.__exit__.return_value = False
        return stream_ctx

    def test_client_download_resumes_on_206(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            part = dest / "song.flac.part"
            part.write_bytes(b"A" * 6000)
            captured_headers: dict[str, str] = {}

            def fake_stream(method, url, params=None, headers=None):
                captured_headers.update(headers or {})
                return self._mock_stream_ctx(206, [b"B" * 6000], 6000)

            fake_http = MagicMock()
            fake_http.__enter__.return_value = fake_http
            fake_http.__exit__.return_value = False
            fake_http.stream.side_effect = fake_stream

            fake_audio = MagicMock()
            fake_audio.info = MagicMock()

            cli = MusicDLClient(base_url="http://127.0.0.1:1")
            with patch.object(cli, "ensure_server"), patch(
                "musicdl_tool.client.httpx.Client", return_value=fake_http
            ), patch("musicdl_tool.client.MutagenFile", return_value=fake_audio):
                out = cli.download(
                    {"id": "1", "source": "netease", "name": "song", "artist": "a", "ext": ".flac"},
                    dest_dir=dest,
                    filename="song.flac",
                )
            self.assertEqual(captured_headers.get("Range"), "bytes=6000-")
            self.assertEqual(out.read_bytes(), b"A" * 6000 + b"B" * 6000)

    def test_client_download_overwrites_on_200(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            part = dest / "song.flac.part"
            part.write_bytes(b"OLD" * 2000)

            fake_http = MagicMock()
            fake_http.__enter__.return_value = fake_http
            fake_http.__exit__.return_value = False
            fake_http.stream.return_value = self._mock_stream_ctx(200, [b"N" * 12000], 12000)

            fake_audio = MagicMock()
            fake_audio.info = MagicMock()

            cli = MusicDLClient(base_url="http://127.0.0.1:1")
            with patch.object(cli, "ensure_server"), patch(
                "musicdl_tool.client.httpx.Client", return_value=fake_http
            ), patch("musicdl_tool.client.MutagenFile", return_value=fake_audio):
                out = cli.download(
                    {"id": "1", "source": "netease", "name": "song", "artist": "a", "ext": ".flac"},
                    dest_dir=dest,
                    filename="song.flac",
                )
            self.assertEqual(out.read_bytes(), b"N" * 12000)


class TestDedupFoobarHelper(unittest.TestCase):
    def test_web_reuses_watcher_helper(self) -> None:
        self.assertIs(web._is_foobar_running, watcher._is_foobar_running)


if __name__ == "__main__":
    unittest.main()
