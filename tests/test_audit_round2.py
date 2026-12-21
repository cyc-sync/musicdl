"""Regression tests covering all 13 findings from the 2026-12-21 round-2 audit."""
from __future__ import annotations

import io
import json
import math
import tempfile
import threading
import time
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch

import av
import numpy as np

from musicdl_tool import client as dl_client
from musicdl_tool import dsp, enrich, fake_lossless, tags, web
from musicdl_tool.download_queue import DownloadQueueManager
from musicdl_tool.player import AudioPlayer


def _dispatch(
    handler_cls,
    method: str,
    path: str,
    body: dict | None = None,
    raw_body: bytes | None = None,
    headers: dict[str, str] | None = None,
    client_ip: str = "127.0.0.1",
):
    if raw_body is None:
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


def _write_stereo_flac(path: Path, sample_rate: int = 48000, seconds: float = 2.0, freq: float = 1000.0, amp: float = 0.25) -> None:
    container = av.open(str(path), mode="w")
    stream = container.add_stream("flac", rate=sample_rate)
    stream.layout = "stereo"
    n_total = int(sample_rate * seconds)
    t = np.arange(n_total, dtype=np.float64) / float(sample_rate)
    sig = (amp * np.sin(2.0 * math.pi * freq * t)).astype(np.float32)
    chunk = 4096
    for i in range(0, n_total, chunk):
        seg = sig[i : i + chunk]
        if seg.size == 0:
            continue
        interleaved = np.column_stack((seg, seg)).reshape(1, -1)
        frame = av.AudioFrame.from_ndarray(interleaved, format="flt", layout="stereo")
        frame.sample_rate = sample_rate
        for packet in stream.encode(frame):
            container.mux(packet)
    for packet in stream.encode(None):
        container.mux(packet)
    container.close()


class TestAuditRound2Security(unittest.TestCase):
    def test_remote_cover_pin_rate_limit_non_ascii_and_csrf(self) -> None:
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
                # Non-ASCII PIN must return 401 (not 500) and count toward rate limit
                st, _, _ = _dispatch(cls, "POST", "/api/remote/cmd", body={"pin": "éééé", "action": "state"}, client_ip="192.168.2.10")
                self.assertEqual(st, 401)
                # /api/remote/cover shares the same PIN rate limiter
                for _ in range(4):
                    st, _, _ = _dispatch(cls, "GET", "/api/remote/cover?file=a.flac&pin=000000", client_ip="192.168.2.10")
                    self.assertEqual(st, 401)
                st, _, _ = _dispatch(cls, "GET", "/api/remote/cover?file=a.flac&pin=000000", client_ip="192.168.2.10")
                self.assertEqual(st, 429)
                # Missing Content-Type with non-empty POST body must be rejected (415)
                st, _, _ = _dispatch(cls, "POST", "/api/ui/state", raw_body=b'{"theme":"light"}', headers={})
                self.assertEqual(st, 415)
                # Origin: null on POST must be rejected (403)
                st, _, _ = _dispatch(cls, "POST", "/api/ui/state", body={"theme": "light"}, headers={"Origin": "null"})
                self.assertEqual(st, 403)
                # Built-in /remote HTML should use X-Remote-Pin header instead of query ?pin=
                self.assertIn("X-Remote-Pin", web._REMOTE_HTML)
                self.assertNotIn("&pin=' + encodeURIComponent(pin)", web._REMOTE_HTML)
            finally:
                state.shutdown()


class TestAuditRound2BackupsAndPaths(unittest.TestCase):
    def test_fake_lossless_same_ext_creates_backup_and_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            music_dir = root / "music"
            backup_dir = root / "backup"
            music_dir.mkdir()
            old_flac = music_dir / "track.flac"
            old_flac.write_bytes(b"OLD_FLAC_DATA")
            new_flac = root / "staged.flac"
            new_flac.write_bytes(b"NEW_FLAC_DATA")

            plan_path = root / "plan.json"
            plan_path.write_text(
                json.dumps(
                    {
                        "entries": [
                            {
                                "file": "track.flac",
                                "approved": True,
                                "best": {"source": "netease", "engine": "pymusicdl", "download_url": "http://example/a.flac", "quality_tier": 3},
                            },
                            {
                                "file": "../escape.flac",
                                "approved": True,
                                "best": {"source": "netease", "engine": "pymusicdl", "download_url": "http://example/b.flac", "quality_tier": 3},
                            },
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            def _fake_download(best, dest_dir, filename):
                out = Path(dest_dir) / "track.flac"
                out.write_bytes(b"NEW_FLAC_DATA")
                return out

            with (
                patch.object(fake_lossless.PyMusicDLClient, "download", side_effect=_fake_download),
                patch.object(fake_lossless, "check_lossless", return_value={"verdict": "likely_lossless", "reason": "ok"}),
                patch.object(fake_lossless, "compare_audio_content", return_value={"same_content": True, "duration_diff_s": 0.0, "similarity": 1.0, "reason": "ok"}),
                patch.object(fake_lossless, "read_tags", return_value={}),
                patch.object(fake_lossless, "write_tags", return_value=None),
            ):
                res = fake_lossless.execute_replacements(
                    plan_path=plan_path,
                    music_dir=music_dir,
                    backup_dir=backup_dir,
                    dry_run=False,
                    only_approved=True,
                )

            self.assertEqual(old_flac.read_bytes(), b"NEW_FLAC_DATA")
            self.assertTrue((backup_dir / "track.flac").exists())
            self.assertEqual((backup_dir / "track.flac").read_bytes(), b"OLD_FLAC_DATA")
            statuses = {r["file"]: r["status"] for r in res["results"]}
            self.assertEqual(statuses.get("track.flac"), "replaced")
            self.assertIn("invalid", statuses.get("../escape.flac", "") or "invalid")

    def test_tags_and_enrich_write_backup_before_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            music_dir = root / "music"
            backup_dir = root / "backups"
            music_dir.mkdir()
            f1 = music_dir / "a.flac"
            f2 = music_dir / "b.flac"
            f1.write_bytes(b"a")
            f2.write_bytes(b"b")

            backup_existed_before_write: list[bool] = []

            def _mock_write_tags(path, updates):
                backup_existed_before_write.append(any(backup_dir.glob("*.json")))
                if Path(path).name == "b.flac":
                    raise RuntimeError("simulated disk error")

            with (
                patch.object(tags, "read_tags", return_value={"title": "Old"}),
                patch.object(tags, "write_tags", side_effect=_mock_write_tags),
            ):
                res = tags.batch_update_tags(
                    [{"file": "a.flac", "updates": {"title": "NewA"}}, {"file": "b.flac", "updates": {"title": "NewB"}}],
                    music_dir=music_dir,
                    backup_dir=backup_dir,
                )
            self.assertEqual(backup_existed_before_write, [True, True])
            self.assertEqual(res["changed_count"], 1)
            self.assertEqual(res["error_count"], 1)
            self.assertIsNotNone(res["backup_file"])

            # Verify enrich.apply_enrich_plan also writes backup before mutating
            enrich_backup_dir = root / "enrich_backups"
            plan_path = root / "enrich_plan.json"
            plan_path.write_text(
                json.dumps({"items": [{"file": "a.flac", "confidence": "high", "album": "NewAlb"}]}),
                encoding="utf-8",
            )
            enrich_seen: list[bool] = []

            def _mock_enrich_write(path, updates):
                enrich_seen.append(any(enrich_backup_dir.glob("enrich_backup_*.json")))
                raise RuntimeError("boom")

            with (
                patch.object(enrich, "BACKUP_DIR", enrich_backup_dir),
                patch.object(enrich, "read_tags", return_value={"album": "", "has_cover": True}),
                patch.object(enrich, "write_tags", side_effect=_mock_enrich_write),
            ):
                er = enrich.apply_enrich_plan(plan_path, music_dir=music_dir, dry_run=False, min_confidence="high")
            self.assertEqual(enrich_seen, [True])
            self.assertEqual(er["error_count"], 1)


class TestAuditRound2DSPAndClients(unittest.TestCase):
    def test_replaygain_stereo_1khz_calibration_and_nan_clip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "sine1k.flac"
            _write_stereo_flac(fp, sample_rate=48000, seconds=2.0, freq=1000.0, amp=0.25)
            rg = dsp.compute_replaygain_ebur128(fp)
            self.assertIsNotNone(rg)
            assert rg is not None
            # Exact ITU-R BS.1770-4 for L=R=0.25*sin(2*pi*1000*t):
            # L^2+R^2 = 0.0625, K-weighting |H(1kHz)| = +0.6977 dB -> -0.691 + 10*log10(0.0625) + 0.6977 = -12.0345 LUFS
            self.assertAlmostEqual(rg["integrated_lufs"], -12.0345, delta=0.15)
            self.assertAlmostEqual(rg["track_gain_db"], -5.97, delta=0.15)

        bad = np.array([[float("nan"), float("inf")], [float("-inf"), 0.5]], dtype=np.float32)
        out = dsp.apply_gain_soft_clip(bad, 1.0)
        self.assertTrue(np.all(np.isfinite(out)))

    def test_client_port_ipv6_parsing(self) -> None:
        self.assertEqual(dl_client.MusicDLClient("http://[::1]:8080/music")._port(), 8080)
        self.assertEqual(dl_client.MusicDLClient("http://127.0.0.1:9090")._port(), 9090)

    def test_download_queue_shutdown_and_cancel_during_postprocess(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            music_dir = root / "music"
            music_dir.mkdir()
            entered = threading.Event()
            release = threading.Event()

            def _dl(engine, song, dest_dir, filename, progress_cb):
                p = Path(dest_dir) / f"{filename}.flac"
                p.write_bytes(b"data")
                return p

            mgr: DownloadQueueManager

            def _on_complete(saved_path, play_after):
                entered.set()
                release.wait(timeout=3.0)
                return ("a.flac", False, "ok")

            mgr = DownloadQueueManager(
                music_dir=music_dir,
                db_path=root / "q.db",
                max_concurrency=1,
                on_complete=_on_complete,
                downloader_fn=_dl,
            )
            job = mgr.enqueue("c1", "pymusicdl", {"id": "1"}, filename="a", play_after=False)
            self.assertTrue(entered.wait(timeout=3.0))
            mgr.cancel_job(job["job_id"])
            release.set()
            deadline = time.time() + 3.0
            while time.time() < deadline:
                cur = mgr.get_job(job["job_id"])
                if cur and cur["stage"] == "cancelled":
                    break
                time.sleep(0.05)
            final = mgr.get_job(job["job_id"])
            self.assertIsNotNone(final)
            assert final is not None
            self.assertEqual(final["stage"], "cancelled")
            mgr.shutdown()
            # Late update after shutdown must not crash
            mgr._update_job(job["job_id"], force_db=True, stage="error", error="late")

    def test_player_remove_current_empty_queue_stops(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            music_dir = root / "music"
            music_dir.mkdir()
            state_path = root / "player_state.json"
            player = AudioPlayer(music_dir=music_dir, state_path=state_path)
            events: list[str] = []
            player.add_listener(lambda et, _st: events.append(et))
            try:
                with player._lock:
                    player._queue = ["only.flac"]
                    player._queue_index = 0
                    player._current_file = "only.flac"
                    player._status = "playing"
                snap = player.remove_from_queue(0)
                self.assertEqual(snap["status"], "stopped")
                self.assertEqual(snap["queue"], [])
                self.assertIsNone(snap["current_file"])
            finally:
                player.shutdown()


class TestAuditRound2WebUI(unittest.TestCase):
    def test_web_ui_lyric_offset_and_qq_label(self) -> None:
        html = (Path(__file__).resolve().parent.parent / "musicdl_tool" / "web_ui.html").read_text(encoding="utf-8")
        self.assertIn("qq:'QQ 音乐'", html)
        self.assertIn("const targetOffset=lyricOffsetMs", html)
        self.assertIn("offset_ms:targetOffset", html)


if __name__ == "__main__":
    unittest.main()
