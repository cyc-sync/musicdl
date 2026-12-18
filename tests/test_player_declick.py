from __future__ import annotations

import json
import math
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np
import sounddevice as sd

from musicdl_tool import coreaudio
from musicdl_tool.player import AudioPlayer, _apply_gain_ramp, _apply_gain_ramp_into


def _write_sine_wav(path: Path, sample_rate: int = 44100, freq: float = 440.0, duration: float = 0.8) -> None:
    n_frames = int(sample_rate * duration)
    t = np.arange(n_frames, dtype=np.float32) / float(sample_rate)
    sig = (0.5 * np.sin(2.0 * math.pi * freq * t)).astype(np.float32)
    stereo = np.stack([sig, sig], axis=1)
    pcm16 = (np.clip(stereo, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())


class _FakeOutputStream:
    instances: list[_FakeOutputStream] = []
    next_underflow_count: int = 0

    def __init__(self, samplerate, channels, dtype, device, blocksize, latency, callback=None):
        self.samplerate = int(samplerate)
        self.channels = int(channels)
        self.dtype = dtype
        self.device = device
        self.blocksize = int(blocksize)
        self.latency = latency
        self.callback = callback
        self.active = False
        self.started = False
        self.stopped = False
        self.aborted = False
        self.closed = False
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self.written_blocks: list[np.ndarray] = []
        self._underflow_remaining = _FakeOutputStream.next_underflow_count
        _FakeOutputStream.next_underflow_count = 0
        _FakeOutputStream.instances.append(self)

    def start(self):
        with self._lock:
            self.started = True
            self.active = True

    def write(self, data: np.ndarray) -> bool:
        with self._lock:
            if not self.active:
                raise RuntimeError("stream not active")
            self.written_blocks.append(np.array(data, dtype=np.float32, copy=True))
            underflowed = False
            if self._underflow_remaining > 0:
                self._underflow_remaining -= 1
                underflowed = True
            self._cond.notify_all()
        time.sleep(0.004)
        return underflowed

    def wait_blocks(self, min_count: int, timeout: float = 4.0) -> list[np.ndarray]:
        deadline = time.monotonic() + timeout
        with self._lock:
            while len(self.written_blocks) < min_count:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)
            return list(self.written_blocks)

    def block_count(self) -> int:
        with self._lock:
            return len(self.written_blocks)

    def blocks_slice(self, start: int = 0, end: int | None = None) -> np.ndarray:
        with self._lock:
            part = self.written_blocks[start:end]
        return np.concatenate(part, axis=0) if part else np.zeros((0, 2), dtype=np.float32)

    def stop(self):
        with self._lock:
            self.stopped = True
            self.active = False
            self._cond.notify_all()

    def abort(self):
        with self._lock:
            self.aborted = True
            self.active = False
            self._cond.notify_all()

    def close(self):
        with self._lock:
            self.closed = True
            self.active = False
            self._cond.notify_all()


def _wait_until(pred, timeout: float = 4.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


class TestApplyGainRamp(unittest.TestCase):
    def test_ramp_up_and_hold(self):
        chunk = np.ones((100, 2), dtype=np.float32)
        out, end_g = _apply_gain_ramp(chunk, 0.0, 1.0, step=0.05)
        self.assertAlmostEqual(end_g, 1.0, places=5)
        self.assertTrue(out[0, 0] > 0.0 and out[0, 0] < 0.1)
        self.assertAlmostEqual(float(out[19, 0]), 1.0, places=5)
        self.assertAlmostEqual(float(out[-1, 0]), 1.0, places=5)

    def test_ramp_down_partial_block(self):
        chunk = np.ones((10, 2), dtype=np.float32)
        out, end_g = _apply_gain_ramp(chunk, 1.0, 0.0, step=0.05)
        self.assertAlmostEqual(end_g, 0.5, places=5)
        self.assertTrue(np.all(np.diff(out[:, 0]) < 0.0))

    def test_steady_state_zero_and_one(self):
        chunk = np.full((32, 2), 0.7, dtype=np.float32)
        out_zero, g0 = _apply_gain_ramp(chunk, 0.0, 0.0, step=0.01)
        self.assertEqual(g0, 0.0)
        self.assertTrue(np.all(out_zero == 0.0))

        out_one, g1 = _apply_gain_ramp(chunk, 1.0, 1.0, step=0.01)
        self.assertEqual(g1, 1.0)
        self.assertTrue(np.allclose(out_one, chunk))

    def test_apply_gain_ramp_into_matches_and_supports_inplace(self):
        src = np.linspace(-0.5, 0.5, 200, dtype=np.float32).reshape(100, 2)
        for sg, tg in ((0.0, 1.0), (1.0, 0.0), (0.5, 0.5), (0.0, 0.0), (1.0, 1.0), (0.2, 0.8)):
            ref, ref_g = _apply_gain_ramp(src, sg, tg, step=0.05)
            dst = np.empty_like(src)
            g = _apply_gain_ramp_into(src, dst, sg, tg, step=0.05)
            self.assertAlmostEqual(g, ref_g, places=5)
            self.assertTrue(np.allclose(dst, ref, atol=1e-6))

            inplace = src.copy()
            g_in = _apply_gain_ramp_into(inplace, inplace, sg, tg, step=0.05)
            self.assertAlmostEqual(g_in, ref_g, places=5)
            self.assertTrue(np.allclose(inplace, ref, atol=1e-6))


class TestPlayerStreamReuseAndDeclick(unittest.TestCase):
    def setUp(self):
        _FakeOutputStream.instances.clear()
        _FakeOutputStream.next_underflow_count = 0
        self._tmpdir = tempfile.TemporaryDirectory()
        self.music_dir = Path(self._tmpdir.name) / "music"
        self.music_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = Path(self._tmpdir.name) / "player_state.json"
        self.track_a = self.music_dir / "a.wav"
        self.track_b = self.music_dir / "b.wav"
        _write_sine_wav(self.track_a, sample_rate=44100, freq=440.0, duration=1.5)
        _write_sine_wav(self.track_b, sample_rate=96000, freq=660.0, duration=1.5)

        self._fake_dev = {
            "index": 0,
            "name": "FakeDAC",
            "max_output_channels": 2,
            "default_samplerate": 48000,
            "is_default": True,
        }
        self._patches = [
            mock.patch.object(sd, "OutputStream", _FakeOutputStream),
            mock.patch("musicdl_tool.player._resolve_device_index", return_value=(0, self._fake_dev)),
            mock.patch("musicdl_tool.player._pick_supported_samplerate", side_effect=lambda _i, _d, r: int(r)),
            mock.patch("musicdl_tool.player._refresh_portaudio"),
            mock.patch.object(coreaudio, "find_coreaudio_device_id", return_value=1),
            mock.patch.object(coreaudio, "get_device_sample_rate", return_value=48000.0),
            mock.patch.object(coreaudio, "set_device_sample_rate", return_value=(True, 48000.0, "unchanged")),
            mock.patch.object(coreaudio, "set_device_hog_mode", return_value=(True, "released")),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        try:
            if hasattr(self, "player"):
                self.player.shutdown()
        finally:
            for p in reversed(self._patches):
                p.stop()
            self._tmpdir.cleanup()

    def _make_player(self, **cfg) -> AudioPlayer:
        base = {
            "device_name": "FakeDAC",
            "resample_enabled": True,
            "target_sample_rate": 96000,
            "auto_switch_rate": False,
            "gapless_enabled": False,
            "exclusive_mode": False,
            "replaygain_mode": "off",
            "eq_enabled": False,
            "eq_gains": [0.0] * 10,
            "eq_preamp_db": 0.0,
            "buffer_ms": 500,
            "volume": 0.8,
            "muted": False,
            "play_mode": "order",
        }
        base.update(cfg)
        self.state_path.write_text(json.dumps(base), encoding="utf-8")
        self.player = AudioPlayer(music_dir=self.music_dir, state_path=self.state_path)
        return self.player

    def test_blocking_stream_used_without_callback_and_tracks_underflow(self):
        _FakeOutputStream.next_underflow_count = 2
        player = self._make_player(resample_enabled=True, target_sample_rate=96000, gapless_enabled=False)
        player.play("a.wav", queue_files=["a.wav"], queue_index=0)
        self.assertTrue(_wait_until(lambda: len(_FakeOutputStream.instances) == 1 and player._feeder_queue is not None))

        stream = _FakeOutputStream.instances[0]
        self.assertIsNone(stream.callback)
        stream.wait_blocks(4)
        state = player.get_state()
        self.assertEqual(state["underruns"]["stream"], 2)
        self.assertEqual(state["underruns"]["queue"], 0)

    def test_persistent_stream_reused_on_track_switch_with_fade(self):
        player = self._make_player(resample_enabled=True, target_sample_rate=96000, gapless_enabled=False)
        player.play("a.wav", queue_files=["a.wav", "b.wav"], queue_index=0)
        self.assertTrue(_wait_until(lambda: len(_FakeOutputStream.instances) == 1 and player._feeder_queue is not None))

        stream = _FakeOutputStream.instances[0]
        # Wait until track A reaches steady state
        self.assertTrue(_wait_until(lambda: stream.block_count() >= 4 and float(np.max(np.abs(stream.blocks_slice(-1)))) > 0.1))
        idx_before_switch = stream.block_count()

        # Switch to track B while stream is open
        gen_before = player._gen
        player.next_track()
        self.assertTrue(_wait_until(lambda: player._feeder_gen > gen_before and player._feeder_queue is not None))

        # Stream MUST be reused (only 1 instance created, never closed or aborted)
        self.assertEqual(len(_FakeOutputStream.instances), 1)
        self.assertFalse(stream.closed)
        self.assertFalse(stream.aborted)
        self.assertTrue(stream.active)

        # Wait for track B to fade in and reach steady state
        self.assertTrue(
            _wait_until(
                lambda: stream.block_count() >= idx_before_switch + 6
                and float(np.max(np.abs(stream.blocks_slice(-1)))) > 0.1
            )
        )
        out_all = stream.blocks_slice(max(0, idx_before_switch - 2))
        max_step = float(np.max(np.abs(np.diff(out_all, axis=0))))
        self.assertLess(max_step, 0.08, f"Abrupt step discontinuity detected: {max_step}")
        # Verify it dipped to zero (fade-out) and came back up (fade-in)
        self.assertLess(float(np.min(np.abs(out_all))), 1e-4)
        self.assertGreater(float(np.max(np.abs(out_all[-256:]))), 0.1)

    def test_stream_reopens_gracefully_when_sample_rate_changes(self):
        player = self._make_player(resample_enabled=False, auto_switch_rate=False, gapless_enabled=False)
        player.play("a.wav", queue_files=["a.wav", "b.wav"], queue_index=0)
        self.assertTrue(_wait_until(lambda: len(_FakeOutputStream.instances) == 1 and player._feeder_queue is not None))

        s1 = _FakeOutputStream.instances[0]
        self.assertEqual(s1.samplerate, 44100)
        s1.wait_blocks(2)

        # Switch to 96kHz track B; writer thread handles silence handshake automatically
        player.next_track()
        self.assertTrue(_wait_until(lambda: len(_FakeOutputStream.instances) == 2 and player._feeder_queue is not None))

        s2 = _FakeOutputStream.instances[1]
        self.assertEqual(s2.samplerate, 96000)
        self.assertTrue(s1.stopped)
        self.assertFalse(s1.aborted)
        self.assertTrue(s1.closed)
        self.assertTrue(s2.active)

    def test_pause_resume_and_stop_fade_smoothly(self):
        player = self._make_player(resample_enabled=True, target_sample_rate=96000, gapless_enabled=False)
        player.play("a.wav", queue_files=["a.wav"], queue_index=0)
        self.assertTrue(_wait_until(lambda: len(_FakeOutputStream.instances) == 1 and player._feeder_queue is not None))

        stream = _FakeOutputStream.instances[0]
        self.assertTrue(_wait_until(lambda: stream.block_count() >= 4 and float(np.max(np.abs(stream.blocks_slice(-1)))) > 0.1))
        idx_before_pause = stream.block_count()

        # Pause -> smooth fade out to silence
        player.pause()
        self.assertTrue(
            _wait_until(
                lambda: stream.block_count() >= idx_before_pause + 3
                and np.allclose(stream.blocks_slice(-1)[-128:], 0.0)
            )
        )
        pause_wave = stream.blocks_slice(max(0, idx_before_pause - 2))
        self.assertLess(float(np.max(np.abs(np.diff(pause_wave, axis=0)))), 0.08)

        idx_before_resume = stream.block_count()
        # Resume -> smooth fade in from silence
        player.resume()
        self.assertTrue(
            _wait_until(
                lambda: stream.block_count() >= idx_before_resume + 3
                and float(np.max(np.abs(stream.blocks_slice(-1)))) > 0.1
            )
        )
        resume_wave = stream.blocks_slice(max(0, idx_before_resume - 2))
        self.assertLess(float(np.max(np.abs(np.diff(resume_wave, axis=0)))), 0.08)

        # Stop -> graceful fade-out + stop() (not abort()) + close()
        player.stop()
        self.assertTrue(stream.stopped)
        self.assertFalse(stream.aborted)
        self.assertTrue(stream.closed)


if __name__ == "__main__":
    unittest.main()
