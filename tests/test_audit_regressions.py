"""Regression tests covering critical bugs from the 2026-12-21 full audit."""
from __future__ import annotations

import concurrent.futures
import io
import json
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from musicdl_tool import coreaudio, dsp, web
from musicdl_tool.library_db import LibraryIndex
from musicdl_tool.playlists import PlaylistStore
from musicdl_tool.storage_utils import atomic_write_json, is_music_volume_available, normalize_track_key


def _dispatch(handler_cls, method: str, path: str, body: dict | None = None, headers: dict[str, str] | None = None, client_ip: str = "127.0.0.1"):
    raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    h = handler_cls.__new__(handler_cls)
    h.client_address = (client_ip, 54321)
    h.path = path
    h.command = method
    h.request_version = "HTTP/1.1"
    h.requestline = f"{method} {path} HTTP/1.1"
    hdrs = Message()
    hdrs["Content-Length"] = str(len(raw_body))
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    for k, v in (headers or {}).items():
        if k in hdrs:
            del hdrs[k]
        hdrs[k] = v
    h.headers = hdrs
    h.rfile = io.BytesIO(raw_body)
    h.wfile = io.BytesIO()
    h._headers_buffer = []
    if method == "GET":
        h.do_GET()
    elif method == "HEAD":
        h.do_HEAD()
    else:
        h.do_POST()
    raw = h.wfile.getvalue()
    head, _, payload = raw.partition(b"\r\n\r\n")
    status = int(head.split(b"\r\n", 1)[0].decode("latin1").split(" ", 2)[1])
    return status, head.decode("latin1"), payload


class TestAuditRegressions20261221(unittest.TestCase):
    def test_offline_volume_does_not_wipe_library_or_playlists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            music_dir = root / "music"
            music_dir.mkdir()
            db_path = root / "library.db"
            pl_path = root / "playlists.json"
            lib = LibraryIndex(music_dir=music_dir, db_path=db_path)
            with lib._lock:
                lib._upsert_track_row(
                    file="单曲/test.flac",
                    mtime=1.0,
                    size_bytes=1234,
                    ext=".flac",
                    sample_rate=44100,
                    bits_per_sample=16,
                    bitrate=900,
                    duration=180.0,
                    title="Test",
                    artist="Artist",
                    album="Album",
                    albumartist="Artist",
                    tracknumber="1",
                    discnumber="1",
                    track_num_int=1,
                    disc_num_int=1,
                    date="2024",
                    genre="Pop",
                    has_cover=1,
                    issues_json="[]",
                    error="",
                    lossless_verdict="likely_lossless",
                    lossless_cutoff_hz=22050.0,
                )
            pl = PlaylistStore(music_dir=music_dir, storage_path=pl_path)
            created = pl.create_playlist("Favs", tracks=["单曲/test.flac"])

            # Simulate unmounted SD card
            with patch("musicdl_tool.library_db.is_music_volume_available", return_value=False):
                res = lib.sync()
                self.assertEqual(res.get("skipped"), "volume_offline")
                self.assertEqual(lib.get_status()["total_tracks"], 1)

            with patch("musicdl_tool.playlists.is_music_volume_available", return_value=False):
                with self.assertRaises(FileNotFoundError):
                    pl.prune_missing_tracks(created["id"])
                self.assertEqual(len(pl.get_playlist(created["id"])["tracks"]), 1)

            # Empty directory guard also protects existing DB (>= 5 tracks)
            with lib._lock:
                for idx in range(2, 7):
                    lib._upsert_track_row(
                        file=f"单曲/test_{idx}.flac",
                        mtime=1.0, size_bytes=1234, ext=".flac",
                        sample_rate=44100, bits_per_sample=16, bitrate=900, duration=180.0,
                        title=f"Test {idx}", artist="Artist", album="Album", albumartist="Artist",
                        tracknumber=str(idx), discnumber="1", track_num_int=idx, disc_num_int=1,
                        date="2024", genre="Pop", has_cover=1, issues_json="[]", error="",
                        lossless_verdict="likely_lossless", lossless_cutoff_hz=22050.0,
                    )
            res_empty = lib.sync()
            self.assertEqual(res_empty.get("skipped"), "empty_scan_guard")
            self.assertEqual(lib.get_status()["total_tracks"], 6)

    def test_concurrent_atomic_write_json_never_corrupts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "state.json"

            def _writer(i: int) -> None:
                for j in range(15):
                    atomic_write_json(target, {"worker": i, "seq": j, "pad": "x" * 200})

            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                list(ex.map(_writer, range(8)))

            self.assertGreater(target.stat().st_size, 0)
            data = json.loads(target.read_text(encoding="utf-8"))
            self.assertIn("worker", data)

    def test_web_security_csrf_origin_and_pin_rate_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            music_dir = root / "music"
            music_dir.mkdir()
            state = web._WebAppState(
                music_dir=music_dir,
                manifest_path=root / "m.json",
                download_db_path=root / "dl.db",
                library_db_path=root / "lib.db",
                analytics_db_path=root / "an.db",
                playlists_path=root / "pl.json",
                enable_media_controller=False,
            )
            try:
                cls = web._make_handler(state)
                # Foreign Host header rejected (DNS rebinding guard)
                st, _, _ = _dispatch(cls, "GET", "/api/status", headers={"Host": "evil.example:18765"})
                self.assertEqual(st, 403)
                # Cross-site POST rejected
                st, _, _ = _dispatch(cls, "POST", "/api/ui/state", body={"theme": "light"}, headers={"Origin": "https://evil.example"})
                self.assertEqual(st, 403)
                # Simple text/plain POST rejected
                st, _, _ = _dispatch(cls, "POST", "/api/ui/state", body={"theme": "light"}, headers={"Content-Type": "text/plain"})
                self.assertEqual(st, 415)
                # LAN remote PIN rate limit kicks in after 5 failures
                for _ in range(5):
                    st, _, _ = _dispatch(cls, "POST", "/api/remote/cmd", body={"pin": "000000", "action": "state"}, client_ip="192.168.1.99")
                    self.assertEqual(st, 401)
                st, _, _ = _dispatch(cls, "POST", "/api/remote/cmd", body={"pin": "000000", "action": "state"}, client_ip="192.168.1.99")
                self.assertEqual(st, 429)
            finally:
                state.shutdown()

    def test_dsp_empty_chunk_and_opus_r128_list_tag(self) -> None:
        empty = np.zeros((0, 2), dtype=np.float32)
        out = dsp.apply_gain_soft_clip(empty, 1.5)
        self.assertEqual(out.shape, (0, 2))

        fake_audio = MagicMock()
        fake_audio.tags = {"R128_TRACK_GAIN": ["-512"]}
        with patch("musicdl_tool.dsp.MutagenFile", return_value=fake_audio):
            db = dsp.read_replaygain_db(Path("song.opus"), mode="track")
        self.assertAlmostEqual(db, -2.0, places=3)

    def test_unicode_nfc_normalization(self) -> None:
        nfd = "か\u3099.flac"
        nfc = "が.flac"
        self.assertEqual(normalize_track_key(nfd), nfc)
        self.assertFalse(is_music_volume_available("/Volumes/__NON_EXISTENT_VOLUME_XYZ__/音乐"))


if __name__ == "__main__":
    unittest.main()
