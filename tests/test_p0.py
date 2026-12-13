from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from musicdl_tool import coreaudio
from musicdl_tool.download_queue import DownloadQueueManager
from musicdl_tool.macos_media import MacOSMediaController
from musicdl_tool.player import AudioPlayer


def _wait_until(pred, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


class TestCoreAudio(unittest.TestCase):
    def test_find_coreaudio_device_id_returns_int_or_none(self):
        result = coreaudio.find_coreaudio_device_id()
        self.assertTrue(result is None or isinstance(result, int))

    def test_set_device_sample_rate_invalid_target(self):
        ok, _rate, msg = coreaudio.set_device_sample_rate(None, -1)
        self.assertFalse(ok)
        self.assertEqual(msg, "invalid_target_rate")


class TestDownloadQueue(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.music_dir = Path(self._tmpdir.name) / "music"
        self.music_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(self._tmpdir.name) / "queue.db"

    def tearDown(self):
        self._tmpdir.cleanup()

    def _make_downloader(self, write_bytes: bytes = b"\x00" * 1024):
        def downloader_fn(_engine, _song, music_dir, filename, progress_cb):
            dest = Path(music_dir) / f"{filename}.flac"
            progress_cb(50, 100)
            dest.write_bytes(write_bytes)
            progress_cb(100, 100)
            return dest

        return downloader_fn

    def test_enqueue_completes_and_persists(self):
        mgr = DownloadQueueManager(
            music_dir=self.music_dir,
            db_path=self.db_path,
            downloader_fn=self._make_downloader(),
        )
        job = mgr.enqueue(
            candidate_id="c1",
            engine="go",
            song={"name": "Track A", "artist": "Artist A"},
            filename="Track A",
        )
        job_id = job["job_id"]
        self.assertTrue(_wait_until(lambda: (mgr.get_job(job_id) or {}).get("stage") == "done"))
        done = mgr.get_job(job_id)
        self.assertEqual(done["stage"], "done")
        self.assertEqual(done["percent"], 100.0)
        mgr.shutdown()

        mgr2 = DownloadQueueManager(
            music_dir=self.music_dir,
            db_path=self.db_path,
            downloader_fn=self._make_downloader(),
        )
        persisted = mgr2.get_job(job_id)
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted["stage"], "done")
        self.assertEqual(persisted["percent"], 100.0)
        mgr2.shutdown()

    def test_crash_recovery_marks_error_and_retry(self):
        now = time.time()
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS download_jobs (
                job_id TEXT PRIMARY KEY,
                candidate_id TEXT NOT NULL,
                engine TEXT NOT NULL,
                song_json TEXT NOT NULL,
                title TEXT DEFAULT '',
                artist TEXT DEFAULT '',
                album TEXT DEFAULT '',
                source TEXT DEFAULT '',
                quality_label TEXT DEFAULT '',
                filename TEXT NOT NULL,
                play_after INTEGER DEFAULT 0,
                stage TEXT NOT NULL,
                downloaded_bytes INTEGER DEFAULT 0,
                total_bytes INTEGER,
                percent REAL,
                speed_bps REAL DEFAULT 0,
                file TEXT,
                path TEXT,
                played INTEGER DEFAULT 0,
                error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO download_jobs (job_id, candidate_id, engine, song_json, filename, stage, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("stale1", "c_stale", "go", json.dumps({"name": "Stale"}), "Stale", "downloading", now, now),
        )
        conn.commit()
        conn.close()

        mgr = DownloadQueueManager(
            music_dir=self.music_dir,
            db_path=self.db_path,
            downloader_fn=self._make_downloader(),
        )
        job = mgr.get_job("stale1")
        self.assertEqual(job["stage"], "error")
        self.assertIn("服务重启中断", job["error"])

        mgr.retry_job("stale1")
        self.assertTrue(_wait_until(lambda: (mgr.get_job("stale1") or {}).get("stage") == "done"))
        self.assertEqual(mgr.get_job("stale1")["stage"], "done")
        mgr.shutdown()

    def test_cancel_job(self):
        started = threading.Event()
        blocker = threading.Event()

        def blocking_downloader(_engine, _song, music_dir, filename, progress_cb):
            started.set()
            while not blocker.is_set():
                progress_cb(10, 100)
                time.sleep(0.05)
            dest = Path(music_dir) / f"{filename}.flac"
            dest.write_bytes(b"\x00" * 64)
            return dest

        mgr = DownloadQueueManager(
            music_dir=self.music_dir,
            db_path=self.db_path,
            downloader_fn=blocking_downloader,
        )
        job = mgr.enqueue("c_block", "go", {"name": "Slow"}, "Slow")
        job_id = job["job_id"]
        self.assertTrue(started.wait(timeout=3.0))
        mgr.cancel_job(job_id)
        blocker.set()
        self.assertTrue(_wait_until(lambda: (mgr.get_job(job_id) or {}).get("stage") == "cancelled"))
        self.assertEqual(mgr.get_job(job_id)["stage"], "cancelled")
        mgr.shutdown()

    def test_clear_finished_and_counts(self):
        mgr = DownloadQueueManager(
            music_dir=self.music_dir,
            db_path=self.db_path,
            downloader_fn=self._make_downloader(),
        )
        j1 = mgr.enqueue("ca", "go", {"name": "A"}, "A")["job_id"]
        j2 = mgr.enqueue("cb", "go", {"name": "B"}, "B")["job_id"]
        self.assertTrue(_wait_until(lambda: mgr.counts()["active"] == 0))

        counts = mgr.counts()
        self.assertEqual(counts["total"], 2)
        self.assertEqual(counts["done"], 2)
        self.assertEqual(counts["active"], 0)

        deleted = mgr.clear_finished()
        self.assertEqual(deleted, 2)
        self.assertIsNone(mgr.get_job(j1))
        self.assertIsNone(mgr.get_job(j2))
        mgr.shutdown()


class TestAudioPlayerConfigAndEvents(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.music_dir = Path(self._tmpdir.name) / "music"
        self.music_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = Path(self._tmpdir.name) / "player_state.json"
        legacy = {
            "resample_enabled": True,
            "target_sample_rate": 96000,
            "buffer_ms": 500,
            "volume": 0.8,
            "muted": False,
            "play_mode": "order",
        }
        self.state_path.write_text(json.dumps(legacy), encoding="utf-8")
        self.player = AudioPlayer(music_dir=self.music_dir, state_path=self.state_path)

    def tearDown(self):
        try:
            self.player.shutdown()
        except Exception:
            pass
        self._tmpdir.cleanup()

    def test_migration_sets_new_defaults(self):
        state = self.player.get_state()
        self.assertFalse(state["resample_enabled"])
        self.assertTrue(state["auto_switch_rate"])
        self.assertTrue(state["gapless_enabled"])
        self.assertIn("bit_perfect", state)
        self.assertIn("auto_switch_rate", state)
        self.assertIn("gapless_enabled", state)
        self.assertIn("signal_path", state)

    def test_update_config_persists(self):
        self.player.update_config(auto_switch_rate=False, gapless_enabled=False)
        state = self.player.get_state()
        self.assertFalse(state["auto_switch_rate"])
        self.assertFalse(state["gapless_enabled"])

        persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertFalse(persisted["auto_switch_rate"])
        self.assertFalse(persisted["gapless_enabled"])

    def test_peek_next_queue_item_modes(self):
        self.player._queue = ["a.flac", "b.flac", "c.flac"]
        self.player._queue_index = 2
        self.player._current_file = "c.flac"

        self.player.set_mode("order")
        idx, path, _hist, _prev = self.player._peek_next_queue_item()
        self.assertIsNone(idx)
        self.assertIsNone(path)

        self.player.set_mode("repeat_all")
        idx, path, _hist, _prev = self.player._peek_next_queue_item()
        self.assertEqual((idx, path), (0, "a.flac"))

        self.player.set_mode("repeat_one")
        idx, path, _hist, _prev = self.player._peek_next_queue_item()
        self.assertEqual((idx, path), (2, "c.flac"))

        self.player.set_mode("shuffle")
        idx, path, hist, _prev = self.player._peek_next_queue_item()
        self.assertIn(idx, (0, 1))
        self.assertEqual(path, self.player._queue[idx])
        self.assertTrue(hist)

    def test_add_listener_receives_state_changed_on_stop(self):
        events = []
        event_received = threading.Event()

        def listener(event_name, data):
            events.append((event_name, data))
            if event_name == "state_changed":
                event_received.set()

        self.player.add_listener(listener)
        self.player.stop()
        self.assertTrue(event_received.wait(timeout=3.0))
        self.assertTrue(any(name == "state_changed" for name, _ in events))


class TestMacOSMediaController(unittest.TestCase):
    def test_instantiation_and_events_do_not_raise(self):
        class DummyPlayer:
            def resume(self):
                pass

            def pause(self):
                pass

            def toggle_pause(self):
                pass

            def next_track(self):
                pass

            def prev_track(self):
                pass

            def seek(self, _pos):
                pass

        controller = MacOSMediaController(DummyPlayer())
        controller.on_player_event("track_changed", {"status": "stopped", "current_file": None})
        controller.shutdown()


if __name__ == "__main__":
    unittest.main()
