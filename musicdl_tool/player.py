"""CoreAudio lossless player, cover extractor, and WAV transcoder for MusicDL Studio."""

from __future__ import annotations

import base64
import json
import math
import os
import queue
import random
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import av
import numpy as np
import sounddevice as sd
from mutagen import File as MutagenFile
from mutagen.flac import FLAC, Picture
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggvorbis import OggVorbis

from . import coreaudio
from .client import PROJECT_ROOT
from .dsp import (VALID_REPLAYGAIN_MODES, EqualizerGraph, HighQualityResampler, apply_gain_soft_clip, db_to_linear, read_replaygain_db,)
from .storage_utils import atomic_write_json
from .tags import AUDIO_EXTS, read_tags

DEFAULT_PLAYER_STATE_PATH = PROJECT_ROOT / "data" / "player_state.json"
VALID_PLAY_MODES = ("order", "repeat_all", "repeat_one", "shuffle")
SUPPORTED_SAMPLE_RATES = (44100, 48000, 88200, 96000, 176400, 192000)

_EOF_SENTINEL = object()
_DISPATCH_STOP = object()
_FADE_MS = 12.0
_PREBUFFER_CHUNKS = 8
_PCM_QUEUE_MAXSIZE = 256
_OUTPUT_BLOCKSIZE = 2048

def _apply_gain_ramp(chunk: np.ndarray, start_gain: float, target_gain: float, step: float,) -> tuple[np.ndarray, float]:
    n = int(chunk.shape[0]) if chunk.ndim >= 1 else 0
    if n == 0: return chunk, float(start_gain)
    sg = float(start_gain)
    tg = float(target_gain)
    diff = tg - sg
    if abs(diff) <= 1e-6:
        if tg <= 0.0: return np.zeros_like(chunk, dtype=np.float32), 0.0
        if abs(tg - 1.0) <= 1e-6: return np.ascontiguousarray(chunk, dtype=np.float32), 1.0
        return np.ascontiguousarray(chunk * np.float32(tg), dtype=np.float32), tg
    eff_step = max(float(step), 1e-6)
    steps_needed = max(1, int(math.ceil(abs(diff) / eff_step)))
    if steps_needed <= n:
        end_gain = tg
        ramp = np.linspace(sg + math.copysign(eff_step, diff), tg, steps_needed, dtype=np.float32)
        if steps_needed < n:
            out = np.empty_like(chunk, dtype=np.float32)
            out[:steps_needed] = chunk[:steps_needed] * ramp[:, None]
            if tg <= 0.0: out[steps_needed:] = 0.0
            elif abs(tg - 1.0) <= 1e-6: out[steps_needed:] = chunk[steps_needed:]
            else: out[steps_needed:] = chunk[steps_needed:] * np.float32(tg)
            return out, end_gain
        return np.ascontiguousarray(chunk * ramp[:, None], dtype=np.float32), end_gain
    end_gain = sg + math.copysign(eff_step * n, diff)
    if (diff > 0 and end_gain > tg) or (diff < 0 and end_gain < tg): end_gain = tg
    ramp = np.linspace(sg + math.copysign(eff_step, diff), end_gain, n, dtype=np.float32)
    return np.ascontiguousarray(chunk * ramp[:, None], dtype=np.float32), float(end_gain)

def _apply_gain_ramp_into(src: np.ndarray, dst: np.ndarray, start_gain: float, target_gain: float, step: float,) -> float:
    n = int(src.shape[0]) if src.ndim >= 1 else 0
    if n == 0: return float(start_gain)
    sg = float(start_gain)
    tg = float(target_gain)
    diff = tg - sg
    if abs(diff) <= 1e-6:
        if tg <= 0.0:
            dst.fill(0.0)
            return 0.0
        if abs(tg - 1.0) <= 1e-6:
            if src is not dst: np.copyto(dst, src)
            return 1.0
        np.multiply(src, np.float32(tg), out=dst)
        return tg
    eff_step = max(float(step), 1e-6)
    steps_needed = max(1, int(math.ceil(abs(diff) / eff_step)))
    if steps_needed <= n:
        end_gain = tg
        ramp = np.linspace(sg + math.copysign(eff_step, diff), tg, steps_needed, dtype=np.float32)
        np.multiply(src[:steps_needed], ramp[:, None], out=dst[:steps_needed])
        if steps_needed < n:
            if tg <= 0.0: dst[steps_needed:].fill(0.0)
            elif abs(tg - 1.0) <= 1e-6:
                if src is not dst: np.copyto(dst[steps_needed:], src[steps_needed:])
            else: np.multiply(src[steps_needed:], np.float32(tg), out=dst[steps_needed:])
        return float(end_gain)
    end_gain = sg + math.copysign(eff_step * n, diff)
    if (diff > 0 and end_gain > tg) or (diff < 0 and end_gain < tg): end_gain = tg
    ramp = np.linspace(sg + math.copysign(eff_step, diff), end_gain, n, dtype=np.float32)
    np.multiply(src, ramp[:, None], out=dst)
    return float(end_gain)
_DEFAULT_CONFIG: dict[str, Any] = {
    "device_name": None,
    "resample_enabled": False,
    "target_sample_rate": 96000,
    "auto_switch_rate": True,
    "gapless_enabled": True,
    "exclusive_mode": False,
    "replaygain_mode": "off",
    "eq_enabled": False,
    "eq_gains": [0.0] * 10,
    "eq_preamp_db": 0.0,
    "buffer_ms": 474,
    "volume": 0.75,
    "max_volume": 1.0,
    "muted": False,
    "play_mode": "order",
}

@dataclass(slots=True)
class _TrackBoundary:
    rel_path: str
    meta: dict[str, Any]
    queue_index: int
    duration: float
    src_rate: int
    src_bits: int
    bit_perfect: bool
    signal_path: dict[str, Any]
    push_history: bool
    prev_queue_index: int
    replaygain_db: float | None = None

_PA_LOCK = threading.Lock()

def _list_coreaudio_devices_live() -> list[dict[str, Any]] | None:
    if sys.platform != "darwin": return None
    try:
        out = subprocess.check_output(["system_profiler", "SPAudioDataType", "-json"], timeout=3.0, stderr=subprocess.DEVNULL,)
        data = json.loads(out)
        items = data.get("SPAudioDataType", [{}])[0].get("_items", [])
        result: list[dict[str, Any]] = []
        for item in items:
            max_out = int(item.get("coreaudio_device_output") or 0)
            if max_out <= 0: continue
            name = str(item.get("_name") or "").strip()
            if not name: continue
            result.append(
                {
                    "index": None,
                    "name": name,
                    "max_output_channels": max_out,
                    "default_samplerate": int(round(float(item.get("coreaudio_device_srate") or 44100))),
                    "is_default": item.get("coreaudio_default_audio_output_device") == "spaudio_yes",
                }
            )
        return result or None
    except Exception: return None

def _list_portaudio_devices() -> list[dict[str, Any]]:
    with _PA_LOCK:
        devices = sd.query_devices()
        default_out = sd.default.device[1] if sd.default.device is not None else -1
    result: list[dict[str, Any]] = []
    for idx, dev in enumerate(devices):
        max_out = int(dev.get("max_output_channels") or 0)
        if max_out <= 0: continue
        result.append(
            {
                "index": idx,
                "name": str(dev.get("name") or f"Output {idx}"),
                "max_output_channels": max_out,
                "default_samplerate": int(round(float(dev.get("default_samplerate") or 44100))),
                "is_default": idx == default_out,
            }
        )
    return result

def _refresh_portaudio() -> None:
    with _PA_LOCK:
        sd._terminate()
        sd._initialize()

def list_output_devices(live: bool = True) -> list[dict[str, Any]]:
    pa_devs = _list_portaudio_devices()
    if not live: return pa_devs
    live_devs = _list_coreaudio_devices_live()
    if not live_devs: return pa_devs
    pa_by_name = {d["name"]: d["index"] for d in pa_devs}
    for dev in live_devs:
        if dev["name"] in pa_by_name: dev["index"] = pa_by_name[dev["name"]]
    return live_devs

def _resolve_device_index(device_name: str | None, allow_refresh: bool = False,) -> tuple[int | None, dict[str, Any] | None]:
    target_name = (device_name or "").strip() or None
    if target_name is None:
        live_devs = _list_coreaudio_devices_live()
        if live_devs:
            for d in live_devs:
                if d.get("is_default"):
                    target_name = d["name"]
                    break
    pa_devs = _list_portaudio_devices()
    if target_name:
        for dev in pa_devs:
            if dev["name"] == target_name: return dev["index"], dev
        if allow_refresh:
            try:
                _refresh_portaudio()
                pa_devs = _list_portaudio_devices()
            except Exception: pass
            for dev in pa_devs:
                if dev["name"] == target_name: return dev["index"], dev
    if not pa_devs: return None, None
    for dev in pa_devs:
        if dev["is_default"]: return dev["index"], dev
    return pa_devs[0]["index"], pa_devs[0]

def _pick_supported_samplerate(device_index: int | None, device_info: dict[str, Any] | None, desired_rate: int,) -> int:
    candidates = [int(desired_rate)]
    if desired_rate > 192000: candidates = [176400, 96000, 88200, 48000, 44100]
    if device_info and device_info.get("default_samplerate"):
        dr = int(device_info["default_samplerate"])
        if dr not in candidates: candidates.append(dr)
    for fallback in (96000, 48000, 44100):
        if fallback not in candidates: candidates.append(fallback)
    for rate in candidates:
        try:
            with _PA_LOCK:
                sd.check_output_settings(device=device_index, channels=2, dtype="float32", samplerate=rate,)
            return rate
        except Exception: continue
    return int(device_info["default_samplerate"]) if device_info else 44100

def extract_cover(path: Path) -> tuple[bytes, str] | None:
    try:
        audio = MutagenFile(str(path), easy=False)
    except Exception: return None
    if audio is None: return None
    try:
        if isinstance(audio, FLAC):
            if audio.pictures:
                pic = audio.pictures[0]
                return bytes(pic.data), pic.mime or "image/jpeg"
            return None
        if isinstance(audio, MP4):
            tags = audio.tags or {}
            covers = tags.get("covr")
            if covers:
                cover = covers[0]
                mime = "image/png" if getattr(cover, "imageformat", None) == MP4Cover.FORMAT_PNG else "image/jpeg"
                return bytes(cover), mime
            return None
        if isinstance(audio, OggVorbis):
            tags = audio.tags or {}
            b64_pics = tags.get("metadata_block_picture")
            if b64_pics:
                raw = base64.b64decode(b64_pics[0])
                pic = Picture(raw)
                return bytes(pic.data), pic.mime or "image/jpeg"
            return None
        tags = getattr(audio, "tags", None)
        if tags is not None and hasattr(tags, "values"):
            for frame in tags.values():
                if getattr(frame, "FrameID", "") == "APIC":
                    data = getattr(frame, "data", None)
                    if data: return bytes(data), getattr(frame, "mime", None) or "image/jpeg"
    except Exception: return None
    return None

def extract_lyrics(path: Path) -> tuple[str, str] | None:
    lrc_path = path.with_suffix(".lrc")
    if lrc_path.exists() and lrc_path.is_file():
        for enc in ("utf-8-sig", "gb18030", "latin-1"):
            try:
                text = lrc_path.read_text(encoding=enc).strip()
                if text: return text, "lrc"
            except (UnicodeDecodeError, OSError): continue
    try:
        audio = MutagenFile(str(path), easy=False)
    except Exception: return None
    if audio is None: return None
    try:
        if isinstance(audio, (FLAC, OggVorbis)):
            tags = audio.tags or {}
            wanted = {"lyrics", "unsyncedlyrics", "lyric"}
            for key in tags.keys():
                if str(key).lower() in wanted:
                    val = tags.get(key)
                    if isinstance(val, list): text = "\n".join(str(v) for v in val if v is not None).strip()
                    else: text = str(val or "").strip()
                    if text: return text, "embedded"
            return None
        if isinstance(audio, MP4):
            tags = audio.tags or {}
            val = tags.get("\xa9lyr")
            if val:
                text = "\n".join(str(v) for v in val if v is not None).strip() if isinstance(val, list) else str(val).strip()
                if text: return text, "embedded"
            return None
        tags = getattr(audio, "tags", None)
        if tags is not None and hasattr(tags, "values"):
            for frame in tags.values():
                if getattr(frame, "FrameID", "") == "USLT":
                    text = str(getattr(frame, "text", "") or "").strip()
                    if text: return text, "embedded"
    except Exception: return None
    return None

def _build_wav_header(sample_rate: int, channels: int = 2, bits_per_sample: int = 16, data_size: int | None = None) -> bytes:
    byte_rate = sample_rate * channels * (bits_per_sample // 8)
    block_align = channels * (bits_per_sample // 8)
    if data_size is None or data_size < 0 or data_size > 0xFFFFFF00:
        riff_size = 0xFFFFFFFF
        subchunk2_size = 0xFFFFFFFF
    else:
        subchunk2_size = int(data_size)
        riff_size = 36 + subchunk2_size
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        riff_size,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        subchunk2_size,
    )

def _iter_decoded_frames(container: av.container.InputContainer, audio_stream: av.audio.stream.AudioStream, max_consecutive_errors: int = 32,) -> Iterator[av.AudioFrame]:
    decoded_frames = 0
    consecutive_errors = 0
    demux_iter = container.demux(audio_stream)
    while True:
        try:
            packet = next(demux_iter)
        except (StopIteration, av.error.EOFError): break
        except av.FFmpegError:
            if decoded_frames > 0: break
            raise
        try:
            frames = packet.decode()
        except av.error.EOFError: break
        except (av.error.InvalidDataError, av.FFmpegError):
            consecutive_errors += 1
            if consecutive_errors >= max_consecutive_errors:
                if decoded_frames > 0: break
                raise
            continue
        if frames:
            consecutive_errors = 0
            for frame in frames:
                decoded_frames += 1
                yield frame

def transcode_wav_stream(path: Path, target_rate: int | None = None, start_sec: float = 0.0,) -> Iterator[bytes]:
    container = av.open(str(path))
    try:
        audio_stream = next((s for s in container.streams if s.type == "audio"), None)
        if audio_stream is None: raise ValueError("未找到音频流")
        try:
            audio_stream.codec_context.thread_count = 1
        except Exception: pass
        src_rate = int(audio_stream.rate or 44100)
        is_dsf = path.suffix.lower() == ".dsf"
        if target_rate and target_rate > 0: out_rate = int(target_rate)
        elif is_dsf or src_rate > 192000: out_rate = 96000
        else: out_rate = src_rate
        duration_sec = 0.0
        if container.duration: duration_sec = float(container.duration) / float(av.time_base)
        elif audio_stream.duration and audio_stream.time_base: duration_sec = float(audio_stream.duration * audio_stream.time_base)
        remaining = max(0.0, duration_sec - max(0.0, start_sec)) if duration_sec > 0 else 0.0
        est_data_size = int(round(remaining * out_rate * 2 * 2)) if remaining > 0 else None
        yield _build_wav_header(out_rate, channels=2, bits_per_sample=16, data_size=est_data_size)
        resampler = av.AudioResampler(format="s16", layout="stereo", rate=out_rate)
        seek_skip_until = max(0.0, float(start_sec))
        use_skip = False
        if seek_skip_until > 0:
            if not is_dsf:
                try:
                    container.seek(int(seek_skip_until * av.time_base))
                    seek_skip_until = 0.0
                except Exception: use_skip = True
            else: use_skip = True
        for frame in _iter_decoded_frames(container, audio_stream):
            if use_skip and seek_skip_until > 0:
                pts_sec = float(frame.pts * frame.time_base) if (frame.pts is not None and frame.time_base) else 0.0
                frame_dur = (frame.samples / float(frame.sample_rate or src_rate)) if frame.samples else 0.0
                if pts_sec + frame_dur < seek_skip_until: continue
                use_skip = False
            resampled = resampler.resample(frame)
            if not resampled: continue
            for rframe in resampled:
                arr = rframe.to_ndarray()
                yield arr.tobytes()
        flushed = resampler.resample(None)
        if flushed:
            for rframe in flushed: yield rframe.to_ndarray().tobytes()
    finally: container.close()

def _frame_to_stereo_float32(frame: av.AudioFrame) -> np.ndarray:
    arr = frame.to_ndarray()
    nb_ch = getattr(getattr(frame, "layout", None), "nb_channels", None)
    if nb_ch == 1:
        mono = arr.reshape(-1)
        return np.ascontiguousarray(np.column_stack([mono, mono]), dtype=np.float32)
    if arr.ndim == 2:
        if arr.shape[0] == 1: return np.ascontiguousarray(arr[0].reshape(-1, 2), dtype=np.float32)
        if arr.shape[1] == 2: return np.ascontiguousarray(arr, dtype=np.float32)
        if arr.shape[0] == 2: return np.ascontiguousarray(arr.T, dtype=np.float32)
    return np.ascontiguousarray(arr.reshape(-1, 2), dtype=np.float32)

class AudioPlayer:

    def __init__(self, music_dir: Path, state_path: Path = DEFAULT_PLAYER_STATE_PATH,) -> None:
        self.music_dir = Path(music_dir)
        self.state_path = Path(state_path)
        self._lock = threading.Lock()
        self._config: dict[str, Any] = dict(_DEFAULT_CONFIG)
        self._load_config()
        self._gen = 0
        self._status = "stopped"  # stopped | playing | paused
        self._error: str | None = None
        self._current_file: str | None = None
        self._current_meta: dict[str, Any] | None = None
        self._duration = 0.0
        self._source_rate = 0
        self._source_bits = 0
        self._actual_output_rate = 0
        self._active_device_name: str | None = None
        self._bit_perfect = False
        self._active_replaygain_db: float | None = None
        self._signal_path: dict[str, Any] = {}
        self._start_offset = 0.0
        self._played_frames = 0
        self._last_position = 0.0
        self._queue: list[str] = []
        self._queue_index = -1
        self._playlist_id: str | None = None
        self._shuffle_history: list[int] = []
        self._pending_shuffle_next: tuple[int, int] | None = None
        self._consecutive_track_errors = 0
        self._restore_saved_playback()
        self._active_stream: sd.OutputStream | None = None
        self._active_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._stream_lock = threading.Lock()
        self._out_stream: sd.OutputStream | None = None
        self._writer_thread: threading.Thread | None = None
        self._stream_key: tuple[int | None, int, int, str | None] | None = None
        self._stream_closing_ev: threading.Event | None = None
        self._stream_silenced_ev: threading.Event | None = None
        self._hog_acquired_dev: str | None = None
        self._feeder_gen: int = -1
        self._feeder_queue: queue.Queue[Any] | None = None
        self._feeder_eof_event: threading.Event | None = None
        self._feeder_rate: int = 0
        self._stream_underruns = 0
        self._queue_underruns = 0
        self._listeners: list[Callable[[str, dict[str, Any]], None]] = []
        self._sleep_timer: threading.Timer | None = None
        self._sleep_until: float | None = None
        self._sleep_after_track: bool = False
        self._event_queue: queue.Queue[Any] = queue.Queue(maxsize=64)
        self._original_sample_rates: dict[str, int] = {}
        self._event_thread = threading.Thread(target=self._event_dispatcher, daemon=True, name="audio-event-dispatch",)
        self._event_thread.start()

    def add_listener(self, cb: Callable[[str, dict[str, Any]], None]) -> None:
        with self._lock:
            if cb not in self._listeners: self._listeners.append(cb)

    def _emit_event(self, event_type: str, snapshot: dict[str, Any] | None = None) -> None:
        if snapshot is None:
            with self._lock: snapshot = self._snapshot_locked()
        try:
            self._event_queue.put_nowait((event_type, snapshot))
        except queue.Full: pass

    def _event_dispatcher(self) -> None:
        while True:
            item = self._event_queue.get()
            if item is _DISPATCH_STOP: return
            event_type, snapshot = item
            with self._lock: listeners = list(self._listeners)
            for cb in listeners:
                try:
                    cb(event_type, snapshot)
                except Exception: pass
    @staticmethod
    def _build_signal_path(
        resolved: Path,
        src_rate: int,
        src_bits: int,
        actual_rate: int,
        device_name: str | None,
        bit_perfect: bool,
        is_dsf: bool,
        exclusive_mode: bool = False,
        eq_enabled: bool = False,
        replaygain_db: float | None = None,
    ) -> dict[str, Any]:
        return {
            "source_format": resolved.suffix.lstrip(".").upper(),
            "source_sample_rate": int(src_rate or 0),
            "source_bits": int(src_bits or 0),
            "resampled": bool(actual_rate != src_rate or is_dsf),
            "actual_output_rate": int(actual_rate or 0),
            "device_name": device_name,
            "bit_perfect": bool(bit_perfect),
            "exclusive_mode": bool(exclusive_mode),
            "volume_bypassed": bool(exclusive_mode),
            "eq_enabled": bool(eq_enabled),
            "replaygain_db": round(float(replaygain_db), 2) if replaygain_db is not None else None,
        }

    def _pick_shuffle_next_locked(self, q_len: int, cur_idx: int) -> int:
        """Pick a shuffle target, avoiding the current index and recently played indices.
        Caller must already hold ``self._lock``."""
        if q_len <= 1: return 0
        recent_len = min(len(self._shuffle_history), max(1, q_len // 2))
        recent = set(self._shuffle_history[-recent_len:]) if recent_len > 0 else set()
        choices = [i for i in range(q_len) if i != cur_idx and i not in recent]
        if not choices: choices = [i for i in range(q_len) if i != cur_idx]
        return random.choice(choices)

    def _peek_next_queue_item(self) -> tuple[int | None, str | None, bool, int]:
        with self._lock:
            mode = self._config["play_mode"]
            q_len = len(self._queue)
            idx = self._queue_index
            cur_file = self._current_file
            if mode == "repeat_one" and cur_file: return idx, cur_file, False, idx
            if q_len == 0: return None, None, False, idx
            if mode == "shuffle":
                if q_len == 1: next_idx = 0
                elif self._pending_shuffle_next is not None and self._pending_shuffle_next[0] == idx:
                    next_idx = self._pending_shuffle_next[1]
                    if not (0 <= next_idx < q_len):
                        next_idx = self._pick_shuffle_next_locked(q_len, idx)
                        self._pending_shuffle_next = (idx, next_idx)
                else:
                    next_idx = self._pick_shuffle_next_locked(q_len, idx)
                    self._pending_shuffle_next = (idx, next_idx)
                return next_idx, self._queue[next_idx], True, idx
            if mode == "repeat_all":
                next_idx = (idx + 1) % q_len
                return next_idx, self._queue[next_idx], False, idx
            next_idx = idx + 1
            if 0 <= next_idx < q_len: return next_idx, self._queue[next_idx], False, idx
            return None, None, False, idx

    def _load_config(self) -> None:
        if not self.state_path.exists(): return
        migrated = False
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in _DEFAULT_CONFIG:
                    if key in data: self._config[key] = data[key]
                if "auto_switch_rate" not in data:
                    self._config["resample_enabled"] = False
                    self._config["auto_switch_rate"] = True
                    self._config["gapless_enabled"] = True
                    migrated = True
                if self._config["play_mode"] not in VALID_PLAY_MODES: self._config["play_mode"] = "order"
                max_vol = round(min(1.0, max(0.1, float(self._config.get("max_volume", 1.0)))), 4)
                self._config["max_volume"] = max_vol
                self._config["volume"] = float(min(max_vol, max(0.0, float(self._config["volume"]))))
                self._config["muted"] = bool(self._config["muted"])
                self._config["resample_enabled"] = bool(self._config["resample_enabled"])
                self._config["auto_switch_rate"] = bool(self._config.get("auto_switch_rate", True))
                self._config["gapless_enabled"] = bool(self._config.get("gapless_enabled", True))
                self._config["exclusive_mode"] = bool(self._config.get("exclusive_mode", False))
                rg_mode = str(self._config.get("replaygain_mode") or "off").lower()
                self._config["replaygain_mode"] = rg_mode if rg_mode in VALID_REPLAYGAIN_MODES else "off"
                self._config["eq_enabled"] = bool(self._config.get("eq_enabled", False))
                raw_eq = self._config.get("eq_gains")
                if isinstance(raw_eq, list) and len(raw_eq) == 10: self._config["eq_gains"] = [round(max(-12.0, min(12.0, float(x))), 2) for x in raw_eq]
                else: self._config["eq_gains"] = [0.0] * 10
                self._config["eq_preamp_db"] = round(max(-12.0, min(12.0, float(self._config.get("eq_preamp_db") or 0.0))), 2)
                self._config["target_sample_rate"] = int(self._config["target_sample_rate"] or 96000)
                self._config["buffer_ms"] = int(min(2000, max(50, int(self._config["buffer_ms"] or 474))))
        except Exception: pass
        if migrated: self._save_config()

    def _save_config(self) -> None:
        with self._lock: payload = dict(self._config)
        try:
            atomic_write_json(self.state_path, payload, indent=2)
        except OSError: pass

    def save_playback_state(self) -> None:
        """Persist the current queue + current track so it can be restored on next launch."""
        with self._lock:
            payload = {
                "queue": list(self._queue),
                "queue_index": self._queue_index,
                "current_file": self._current_file,
                "playlist_id": self._playlist_id,
                "play_mode": self._config["play_mode"],
                "position": round(max(0.0, self._last_position), 2),
            }
        try:
            atomic_write_json(self.state_path.with_suffix(".playback.json"), payload, indent=2)
        except OSError: pass

    def load_playback_state(self) -> dict[str, Any] | None:
        """Load the persisted queue + current track (if any). Does NOT auto-play."""
        path = self.state_path.with_suffix(".playback.json")
        try:
            if not path.exists(): return None
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict): return None
            queue_files = data.get("queue")
            if not isinstance(queue_files, list) or not queue_files: return None
            return {
                "queue": [str(f) for f in queue_files if f],
                "queue_index": int(data.get("queue_index", -1)),
                "current_file": data.get("current_file"),
                "playlist_id": (str(data.get("playlist_id")).strip() or None) if data.get("playlist_id") else None,
                "play_mode": data.get("play_mode"),
                "position": float(data.get("position") or 0.0),
            }
        except Exception: return None

    def _restore_saved_playback(self) -> None:
        """At startup, load the saved queue/track into the player (without playing)
        so get_state() reflects it immediately — SSE/poll then stay consistent."""
        saved = self.load_playback_state()
        if not saved: return
        saved_pos = max(0.0, float(saved.get("position") or 0.0))
        with self._lock:
            self._queue = list(saved["queue"])
            idx = saved.get("queue_index", -1)
            if not (0 <= idx < len(self._queue)): idx = 0
            self._queue_index = idx
            self._playlist_id = saved.get("playlist_id")
            cur = saved.get("current_file")
            # 只恢复真实存在的文件（支持相对与绝对路径）
            if cur:
                try:
                    raw = Path(cur)
                    resolved = raw if raw.is_absolute() else (self.music_dir / cur)
                    if resolved.is_file(): self._current_file = cur
                except Exception: pass
            pm = saved.get("play_mode")
            if pm in VALID_PLAY_MODES: self._config["play_mode"] = pm
        # 读取当前曲目元数据并恢复播放进度（不自动播放）
        if self._current_file:
            try:
                resolved, _ = self._resolve_file(self._current_file)
                meta = read_tags(resolved)
                meta["file"] = self._current_file
                dur = float(meta.get("duration") or 0.0)
                if dur > 2.0 and saved_pos >= dur - 1.0:
                    saved_pos = 0.0
                elif dur > 0.0:
                    saved_pos = min(saved_pos, dur)
                with self._lock:
                    self._current_meta = meta
                    self._duration = dur
                    self._last_position = saved_pos
                    self._start_offset = saved_pos
            except Exception: pass

    def _resolve_file(self, rel_or_abs: str) -> tuple[Path, str]:
        base = self.music_dir.resolve()
        raw = Path(rel_or_abs)
        if raw.is_absolute():
            resolved = raw.resolve()
            if not resolved.exists() or not resolved.is_file(): raise FileNotFoundError(f"文件不存在: {rel_or_abs}")
            if resolved.is_relative_to(base): return resolved, str(resolved.relative_to(base))
            if resolved.suffix.lower() not in AUDIO_EXTS: raise ValueError(f"不支持的音频文件格式: {resolved.suffix}")
            return resolved, str(resolved)
        resolved = (base / raw).resolve()
        if not resolved.is_relative_to(base): raise ValueError("文件路径超出音乐目录范围")
        if not resolved.exists() or not resolved.is_file(): raise FileNotFoundError(f"文件不存在: {rel_or_abs}")
        rel = str(resolved.relative_to(base))
        return resolved, rel

    def _cancel_active_locked(self) -> tuple[threading.Event, sd.OutputStream | None, threading.Thread | None]:
        self._gen += 1
        old_event = self._stop_event
        old_event.set()
        self._stop_event = threading.Event()
        self._feeder_gen = -1
        self._feeder_queue = None
        self._feeder_eof_event = None
        self._feeder_rate = 0
        old_stream = self._active_stream
        old_thread = self._active_thread
        self._active_thread = None
        return old_event, old_stream, old_thread

    def _cleanup_resources(self, old_stream: sd.OutputStream | None, old_thread: threading.Thread | None, join_timeout: float = 3.0,) -> None:
        del old_stream
        if old_thread is not None and old_thread is not threading.current_thread(): old_thread.join(timeout=join_timeout)

    def _close_output_stream_locked(self) -> None:
        stream = self._out_stream
        writer_thread = self._writer_thread
        closing_ev = self._stream_closing_ev
        silenced_ev = self._stream_silenced_ev
        hog_dev = self._hog_acquired_dev
        self._out_stream = None
        self._writer_thread = None
        self._stream_key = None
        self._stream_closing_ev = None
        self._stream_silenced_ev = None
        self._hog_acquired_dev = None
        if stream is not None:
            if closing_ev is not None: closing_ev.set()
            if silenced_ev is not None: silenced_ev.wait(timeout=0.35)
            if writer_thread is not None and writer_thread is not threading.current_thread():
                writer_thread.join(timeout=0.5)
            try:
                stream.stop()
            except Exception:
                try:
                    stream.abort()
                except Exception: pass
            try:
                stream.close()
            except Exception: pass
            with self._lock:
                if self._active_stream is stream: self._active_stream = None
        if hog_dev is not None:
            try:
                coreaudio.set_device_hog_mode(hog_dev, False)
            except Exception: pass

    def _close_output_stream(self) -> None:
        with self._stream_lock: self._close_output_stream_locked()

    def _ensure_output_stream(self, device_index: int | None, actual_rate: int, buffer_ms: int, exclusive_dev: str | None,) -> bool:
        desired_key = (device_index, actual_rate, buffer_ms, exclusive_dev)
        with self._stream_lock:
            existing = self._out_stream
            writer = self._writer_thread
            if (
                existing is not None
                and self._stream_key == desired_key
                and getattr(existing, "active", True)
                and writer is not None
                and writer.is_alive()
            ):
                return True
            self._close_output_stream_locked()
            hog_acquired_dev: str | None = None
            if exclusive_dev:
                ok_hog, _hog_status = coreaudio.set_device_hog_mode(exclusive_dev, True)
                if ok_hog:
                    hog_acquired_dev = exclusive_dev
                    self._hog_acquired_dev = hog_acquired_dev
            closing_ev = threading.Event()
            silenced_ev = threading.Event()
            fade_frames = max(64, int(round(actual_rate * _FADE_MS / 1000.0)))
            fade_step = 1.0 / float(fade_frames)
            frames = _OUTPUT_BLOCKSIZE
            outdata = np.zeros((frames, 2), dtype=np.float32)
            cb_gen = -1
            cb_queue: queue.Queue[Any] | None = None
            cb_eof_event: threading.Event | None = None
            cb_buf = np.zeros((0, 2), dtype=np.float32)
            cb_pos = 0
            cb_eof = False
            cb_fade_gain = 0.0
            cb_vol: float | None = None
            last_sample = np.zeros(2, dtype=np.float32)
            silent_blocks_after_close = 0

            def _tail_decay(filled: int) -> None:
                nonlocal last_sample
                rem = frames - filled
                if rem <= 0: return
                if np.any(np.abs(last_sample) > 1e-5):
                    decay_n = min(rem, 128)
                    weights = np.linspace(1.0, 0.0, decay_n + 1, dtype=np.float32)[1:]
                    outdata[filled : filled + decay_n] = weights[:, None] * last_sample[None, :]
                    if decay_n < rem: outdata[filled + decay_n :].fill(0.0)
                else: outdata[filled:].fill(0.0)
                last_sample.fill(0.0)

            def _fill_block() -> bool:
                nonlocal cb_gen, cb_queue, cb_eof_event, cb_buf, cb_pos, cb_eof
                nonlocal cb_fade_gain, cb_vol, last_sample, silent_blocks_after_close
                with self._lock:
                    cur_gen = self._gen
                    is_paused = self._status == "paused"
                    is_stopped = self._status == "stopped"
                    target_vol = (0.0 if self._config["muted"] else (1.0 if hog_acquired_dev is not None else float(self._config["volume"])))
                    feeder_gen = self._feeder_gen
                    feeder_queue = self._feeder_queue
                    feeder_eof_event = self._feeder_eof_event
                if cb_vol is None: cb_vol = target_vol
                need_close = closing_ev.is_set()
                need_switch = cb_gen != -1 and cur_gen != cb_gen
                need_fade_out = need_close or is_stopped or is_paused or need_switch
                filled = 0
                if need_fade_out:
                    if cb_fade_gain > 1e-6:
                        while filled < frames and cb_fade_gain > 1e-6:
                            if cb_pos < len(cb_buf):
                                take = min(frames - filled, len(cb_buf) - cb_pos)
                                raw = cb_buf[cb_pos : cb_pos + take]
                                out_slice = outdata[filled : filled + take]
                                cb_fade_gain = _apply_gain_ramp_into(raw, out_slice, cb_fade_gain, 0.0, fade_step)
                                if abs(cb_vol - 1.0) > 1e-6:
                                    np.multiply(out_slice, np.float32(cb_vol), out=out_slice)
                                np.copyto(last_sample, out_slice[-1])
                                cb_pos += take
                                filled += take
                            else:
                                decay_n = min(frames - filled, max(1, int(math.ceil(cb_fade_gain / fade_step))),)
                                weights = np.linspace(1.0, 0.0, decay_n + 1, dtype=np.float32)[1:]
                                outdata[filled : filled + decay_n] = weights[:, None] * last_sample[None, :]
                                filled += decay_n
                                cb_fade_gain = 0.0
                                last_sample.fill(0.0)
                                break
                    if cb_fade_gain > 1e-6:
                        if filled < frames: outdata[filled:].fill(0.0)
                        return False
                    cb_fade_gain = 0.0
                    last_sample.fill(0.0)
                    if need_close:
                        if filled < frames: outdata[filled:].fill(0.0)
                        silent_blocks_after_close += 1
                        return silent_blocks_after_close >= 1
                    if need_switch or is_stopped:
                        cb_buf = np.zeros((0, 2), dtype=np.float32)
                        cb_pos = 0
                        cb_queue = None
                        cb_eof_event = None
                        cb_eof = False
                        cb_gen = -1
                        if not is_stopped and not is_paused and feeder_gen == cur_gen and feeder_queue is not None:
                            cb_gen = feeder_gen
                            cb_queue = feeder_queue
                            cb_eof_event = feeder_eof_event
                            cb_vol = target_vol
                        else:
                            if filled < frames: outdata[filled:].fill(0.0)
                            return False
                    elif is_paused:
                        if filled < frames: outdata[filled:].fill(0.0)
                        return False
                if cb_gen != cur_gen:
                    if feeder_gen == cur_gen and feeder_queue is not None:
                        cb_gen = feeder_gen
                        cb_queue = feeder_queue
                        cb_eof_event = feeder_eof_event
                        cb_buf = np.zeros((0, 2), dtype=np.float32)
                        cb_pos = 0
                        cb_eof = False
                        cb_fade_gain = 0.0
                        cb_vol = target_vol
                    else:
                        if filled < frames: outdata[filled:].fill(0.0)
                        return False
                played_now = 0
                while filled < frames:
                    if cb_pos < len(cb_buf):
                        take = min(frames - filled, len(cb_buf) - cb_pos)
                        raw = cb_buf[cb_pos : cb_pos + take]
                        out_slice = outdata[filled : filled + take]
                        cb_fade_gain = _apply_gain_ramp_into(raw, out_slice, cb_fade_gain, 1.0, fade_step)
                        cb_vol = _apply_gain_ramp_into(out_slice, out_slice, cb_vol, target_vol, fade_step)
                        np.copyto(last_sample, out_slice[-1])
                        cb_pos += take
                        filled += take
                        played_now += take
                        continue
                    if cb_eof:
                        _tail_decay(filled)
                        break
                    if cb_queue is None:
                        _tail_decay(filled)
                        break
                    try:
                        item = cb_queue.get_nowait()
                    except queue.Empty:
                        try:
                            item = cb_queue.get(timeout=0.005)
                        except queue.Empty:
                            with self._lock: self._queue_underruns += 1
                            _tail_decay(filled)
                            cb_fade_gain = 0.0
                            break
                    if isinstance(item, _TrackBoundary):
                        boundary_snap: dict[str, Any] | None = None
                        with self._lock:
                            if cb_gen == self._gen:
                                if item.push_history and item.prev_queue_index >= 0:
                                    self._shuffle_history.append(item.prev_queue_index)
                                    if len(self._shuffle_history) > 200: self._shuffle_history = self._shuffle_history[-200:]
                                self._current_file = item.rel_path
                                self._current_meta = dict(item.meta)
                                self._queue_index = item.queue_index
                                self._duration = item.duration
                                self._source_rate = item.src_rate
                                self._source_bits = item.src_bits
                                self._bit_perfect = item.bit_perfect
                                self._signal_path = dict(item.signal_path)
                                self._start_offset = 0.0
                                self._played_frames = 0
                                self._last_position = 0.0
                                self._pending_shuffle_next = None
                                self._active_replaygain_db = item.replaygain_db
                                boundary_snap = self._snapshot_locked()
                        if boundary_snap is not None: self._emit_event("track_changed", boundary_snap)
                        continue
                    if item is _EOF_SENTINEL:
                        cb_eof = True
                        if cb_eof_event is not None: cb_eof_event.set()
                        _tail_decay(filled)
                        break
                    cb_buf = item
                    cb_pos = 0
                if played_now > 0:
                    with self._lock:
                        if cb_gen == self._gen:
                            self._played_frames += played_now
                            self._last_position = self._start_offset + (self._played_frames / float(actual_rate))
                return False

            stream: sd.OutputStream | None = None
            try:
                stream = sd.OutputStream(
                    samplerate=actual_rate,
                    channels=2,
                    dtype="float32",
                    device=device_index,
                    blocksize=_OUTPUT_BLOCKSIZE,
                    latency=buffer_ms / 1000.0,
                )
                stream.start()
            except Exception:
                if stream is not None:
                    try: stream.close()
                    except Exception: pass
                if hog_acquired_dev is not None:
                    coreaudio.set_device_hog_mode(hog_acquired_dev, False)
                    self._hog_acquired_dev = None
                raise

            def _writer_loop() -> None:
                try:
                    while True:
                        should_exit = _fill_block()
                        underflowed = stream.write(outdata)
                        if underflowed:
                            with self._lock: self._stream_underruns += 1
                        if should_exit:
                            silenced_ev.set()
                            return
                except Exception:
                    pass
                finally:
                    silenced_ev.set()

            writer_thread = threading.Thread(
                target=_writer_loop,
                daemon=True,
                name=f"audio-output-writer-{actual_rate}",
            )
            try:
                writer_thread.start()
            except Exception:
                if stream is not None:
                    try: stream.close()
                    except Exception: pass
                if hog_acquired_dev is not None:
                    coreaudio.set_device_hog_mode(hog_acquired_dev, False)
                    self._hog_acquired_dev = None
                raise
            self._out_stream = stream
            self._writer_thread = writer_thread
            self._stream_key = desired_key
            self._stream_closing_ev = closing_ev
            self._stream_silenced_ev = silenced_ev
            with self._lock: self._active_stream = stream
            return True

    def _start_generation(self, resolved: Path, rel_path: str, start_sec: float = 0.0, auto_play: bool = True) -> None:
        try:
            meta = read_tags(resolved)
        except Exception: meta = {"file": rel_path, "ext": resolved.suffix.lower(), "title": resolved.stem, "artist": "", "album": ""}
        meta["file"] = rel_path
        with self._lock:
            _old_ev, old_stream, old_thread = self._cancel_active_locked()
            gen = self._gen
            stop_ev = self._stop_event
            self._current_file = rel_path
            self._current_meta = meta
            self._duration = float(meta.get("duration") or 0.0)
            self._source_rate = int(meta.get("sample_rate") or 0)
            self._source_bits = int(meta.get("bits_per_sample") or 0)
            self._start_offset = max(0.0, float(start_sec))
            self._played_frames = 0
            self._last_position = self._start_offset
            self._error = None
            self._status = "playing" if auto_play else "paused"
            self._pending_shuffle_next = None
            cfg = dict(self._config)
            snap = self._snapshot_locked()
        self._cleanup_resources(old_stream, old_thread)
        self._emit_event("track_changed", snap)
        t = threading.Thread(target=self._playback_worker, args=(gen, stop_ev, resolved, self._start_offset, cfg), daemon=True, name=f"audio-gen-{gen}",)
        with self._lock:
            if gen != self._gen: return
            self._active_thread = t
        t.start()

    def _playback_worker(self, gen: int, stop_ev: threading.Event, resolved: Path, start_sec: float, cfg: dict[str, Any],) -> None:
        container: av.container.InputContainer | None = None
        resampler: HighQualityResampler | None = None
        eq_graph: EqualizerGraph | None = None
        pcm_queue: queue.Queue[Any] = queue.Queue(maxsize=_PCM_QUEUE_MAXSIZE)
        eof_event = threading.Event()
        decode_done = threading.Event()
        should_close_on_error = False
        should_skip_on_error = False
        error_snap: dict[str, Any] | None = None
        try:
            container = av.open(str(resolved))
            audio_stream = next((s for s in container.streams if s.type == "audio"), None)
            if audio_stream is None: raise ValueError("未找到可用音频流")
            try:
                audio_stream.codec_context.thread_count = 1
            except Exception: pass
            src_rate = int(audio_stream.rate or 44100)
            dur = 0.0
            if container.duration: dur = float(container.duration) / float(av.time_base)
            elif audio_stream.duration and audio_stream.time_base: dur = float(audio_stream.duration * audio_stream.time_base)
            device_index, device_info = _resolve_device_index(cfg.get("device_name"), allow_refresh=False)
            requested_name = (cfg.get("device_name") or "").strip() or None
            if requested_name is None:
                live_devs = _list_coreaudio_devices_live()
                if live_devs: requested_name = next((d["name"] for d in live_devs if d.get("is_default")), None)
            # Check live CoreAudio device validity to catch hot-unplug/replug where PortAudio keeps a stale AudioDeviceID
            live_ca_id = coreaudio.find_coreaudio_device_id(requested_name, fallback_to_default=False) if requested_name else None
            if requested_name and live_ca_id is None:
                self._close_output_stream()
                _refresh_portaudio()
                device_index, device_info = _resolve_device_index(None, allow_refresh=False)
            else:
                needs_refresh = device_index is None or (bool(requested_name) and (device_info is None or device_info.get("name") != requested_name))
                if needs_refresh:
                    self._close_output_stream()
                    device_index, device_info = _resolve_device_index(cfg.get("device_name"), allow_refresh=True)
            if device_index is None: raise RuntimeError("未检测到可用的 CoreAudio 输出设备")
            is_dsf = resolved.suffix.lower() == ".dsf"
            desired_rate = int(cfg["target_sample_rate"]) if cfg.get("resample_enabled") else src_rate
            if cfg.get("auto_switch_rate", True) and not is_dsf and desired_rate <= 192000:
                target_dev_name = device_info["name"] if device_info else cfg.get("device_name")
                dev_id = coreaudio.find_coreaudio_device_id(target_dev_name, fallback_to_default=False)
                cur_hw_rate = coreaudio.get_device_sample_rate(dev_id) if dev_id is not None else None
                if target_dev_name and cur_hw_rate is not None and target_dev_name not in self._original_sample_rates:
                    self._original_sample_rates[target_dev_name] = int(round(cur_hw_rate))
                if cur_hw_rate is None or abs(cur_hw_rate - desired_rate) > 1.0:
                    self._close_output_stream()
                    _ok, _hw_rate, switch_status = coreaudio.set_device_sample_rate(target_dev_name, desired_rate)
                    if switch_status == "switched" or (_hw_rate is not None and cur_hw_rate is not None and abs(_hw_rate - cur_hw_rate) > 1.0):
                        time.sleep(0.05)
                        _refresh_portaudio()
                        new_idx, new_info = _resolve_device_index(target_dev_name, allow_refresh=False)
                        if new_idx is not None: device_index, device_info = new_idx, new_info
            actual_rate = _pick_supported_samplerate(device_index, device_info, desired_rate)
            buffer_ms = int(min(2000, max(50, int(cfg.get("buffer_ms") or 474))))
            active_dev_name = device_info["name"] if device_info else None
            exclusive_dev = active_dev_name if cfg.get("exclusive_mode", False) else None
            eq_graph = (EqualizerGraph(actual_rate, cfg.get("eq_gains") or [0.0] * 10, float(cfg.get("eq_preamp_db") or 0.0),) if cfg.get("eq_enabled", False) else None)
            rg_mode = str(cfg.get("replaygain_mode") or "off")
            rg_db = read_replaygain_db(resolved, rg_mode) if rg_mode != "off" else None
            rg_linear = db_to_linear(rg_db) if rg_db is not None else None
            dsp_active = bool((eq_graph is not None and eq_graph.is_active) or rg_db is not None)
            vol_unity = (not cfg.get("muted")) and (abs(float(cfg.get("volume", 1.0)) - 1.0) <= 1e-6)
            bit_perfect = ((not cfg.get("resample_enabled")) and (actual_rate == src_rate) and (not is_dsf) and (not dsp_active) and (bool(exclusive_dev) or vol_unity))
            resampler = HighQualityResampler(format="flt", layout="stereo", rate=actual_rate)
            orig_seek_sec = max(0.0, float(start_sec))
            seek_target = orig_seek_sec
            use_skip = False
            if seek_target > 0:
                if not is_dsf:
                    try:
                        container.seek(int(seek_target * av.time_base))
                        seek_target = 0.0
                    except Exception: use_skip = True
                else: use_skip = True

            def _put_chunk(chunk: Any) -> bool:
                while not stop_ev.is_set():
                    try:
                        pcm_queue.put(chunk, timeout=0.05)
                        return True
                    except queue.Full: continue
                return False
            decoder_iter = _iter_decoded_frames(container, audio_stream)
            prebuffered = 0
            first_track_eof = False
            decoded_samples_fallback = 0
            while not stop_ev.is_set() and prebuffered < _PREBUFFER_CHUNKS:
                try:
                    frame = next(decoder_iter)
                except StopIteration:
                    first_track_eof = True
                    break
                if use_skip and seek_target > 0:
                    frame_rate = float(frame.sample_rate or src_rate)
                    frame_dur = (frame.samples / frame_rate) if frame.samples else 0.0
                    if frame.pts is not None and frame.time_base:
                        pts_sec = float(frame.pts * frame.time_base)
                    else:
                        pts_sec = decoded_samples_fallback / frame_rate if frame_rate > 0 else 0.0
                    decoded_samples_fallback += int(frame.samples or 0)
                    if pts_sec + frame_dur < seek_target: continue
                    use_skip = False
                frame.pts = None
                resampled = resampler.resample(frame)
                if not resampled: continue
                for rframe in resampled:
                    arr = _frame_to_stereo_float32(rframe)
                    if arr.size > 0:
                        if eq_graph is not None and eq_graph.is_active: arr = eq_graph.process(arr)
                        if rg_linear is not None and arr.size > 0: arr = apply_gain_soft_clip(arr, rg_linear)
                        if arr.size > 0 and _put_chunk(arr): prebuffered += 1
            if stop_ev.is_set(): return
            with self._lock:
                if gen != self._gen: return
            try:
                old_actual_rate = actual_rate
                self._ensure_output_stream(device_index, actual_rate, buffer_ms, exclusive_dev)
            except sd.PortAudioError:
                # Stale PortAudio device cache (-9986 / -9996): refresh and retry on live default device once
                self._close_output_stream()
                _refresh_portaudio()
                device_index, device_info = _resolve_device_index(None, allow_refresh=False)
                if device_index is None:
                    raise
                active_dev_name = device_info["name"] if device_info else None
                exclusive_dev = active_dev_name if cfg.get("exclusive_mode", False) else None
                actual_rate = _pick_supported_samplerate(device_index, device_info, desired_rate)
                if actual_rate != old_actual_rate:
                    if resampler is not None: resampler.close()
                    if eq_graph is not None: eq_graph.close()
                    eq_graph = (EqualizerGraph(actual_rate, cfg.get("eq_gains") or [0.0] * 10, float(cfg.get("eq_preamp_db") or 0.0),) if cfg.get("eq_enabled", False) else None)
                    rg_linear = db_to_linear(rg_db) if rg_db is not None else None
                    dsp_active = bool((eq_graph is not None and eq_graph.is_active) or rg_db is not None)
                    vol_unity = (not cfg.get("muted")) and (abs(float(cfg.get("volume", 1.0)) - 1.0) <= 1e-6)
                    bit_perfect = ((not cfg.get("resample_enabled")) and (actual_rate == src_rate) and (not is_dsf) and (not dsp_active) and (bool(exclusive_dev) or vol_unity))
                    resampler = HighQualityResampler(format="flt", layout="stereo", rate=actual_rate)
                    while not pcm_queue.empty():
                        try: pcm_queue.get_nowait()
                        except queue.Empty: break
                    try: container.close()
                    except Exception: pass
                    container = av.open(str(resolved))
                    audio_stream = next((s for s in container.streams if s.type == "audio"), None)
                    if audio_stream is None: raise RuntimeError("no audio stream")
                    retry_seek = orig_seek_sec
                    if retry_seek > 0:
                        if use_skip:
                            seek_target = retry_seek
                        else:
                            try:
                                container.seek(int(retry_seek * av.time_base))
                                seek_target = 0.0
                            except Exception:
                                seek_target = retry_seek
                                use_skip = True
                    decoder_iter = _iter_decoded_frames(container, audio_stream)
                    prebuffered = 0
                    decoded_samples_fallback = 0
                    while not stop_ev.is_set() and prebuffered < _PREBUFFER_CHUNKS:
                        try: frame = next(decoder_iter)
                        except StopIteration: break
                        if use_skip and seek_target > 0:
                            frame_rate = float(frame.sample_rate or src_rate)
                            frame_dur = (frame.samples / frame_rate) if frame.samples else 0.0
                            if frame.pts is not None and frame.time_base:
                                pts_sec = float(frame.pts * frame.time_base)
                            else:
                                pts_sec = decoded_samples_fallback / frame_rate if frame_rate > 0 else 0.0
                            decoded_samples_fallback += int(frame.samples or 0)
                            if pts_sec + frame_dur < seek_target: continue
                            use_skip = False
                        frame.pts = None
                        resampled = resampler.resample(frame)
                        if not resampled: continue
                        for rframe in resampled:
                            arr = _frame_to_stereo_float32(rframe)
                            if arr.size > 0:
                                if eq_graph is not None and eq_graph.is_active: arr = eq_graph.process(arr)
                                if rg_linear is not None and arr.size > 0: arr = apply_gain_soft_clip(arr, rg_linear)
                                if arr.size > 0 and _put_chunk(arr): prebuffered += 1
                else:
                    bit_perfect = ((not cfg.get("resample_enabled")) and (actual_rate == src_rate) and (not is_dsf) and (not dsp_active) and (bool(exclusive_dev) or vol_unity))
                self._ensure_output_stream(device_index, actual_rate, buffer_ms, exclusive_dev)
            with self._stream_lock: hog_active = self._hog_acquired_dev is not None
            with self._lock:
                if gen != self._gen:
                    should_close_on_error = True
                    return
                if dur > 0: self._duration = dur
                self._source_rate = src_rate
                self._actual_output_rate = actual_rate
                self._active_device_name = active_dev_name
                self._active_replaygain_db = rg_db
                self._bit_perfect = bit_perfect
                self._signal_path = self._build_signal_path(
                    resolved,
                    src_rate,
                    self._source_bits,
                    actual_rate,
                    active_dev_name,
                    bit_perfect,
                    is_dsf,
                    exclusive_mode=hog_active,
                    eq_enabled=bool(eq_graph is not None and eq_graph.is_active),
                    replaygain_db=rg_db,
                )
                self._feeder_gen = gen
                self._feeder_queue = pcm_queue
                self._feeder_eof_event = eof_event
                self._feeder_rate = actual_rate
                self._consecutive_track_errors = 0
                ready_snap = self._snapshot_locked()
            self._emit_event("playback_ready", ready_snap)
            while not stop_ev.is_set():
                if not first_track_eof:
                    for frame in decoder_iter:
                        if stop_ev.is_set(): break
                        if use_skip and seek_target > 0:
                            frame_rate = float(frame.sample_rate or src_rate)
                            frame_dur = (frame.samples / frame_rate) if frame.samples else 0.0
                            if frame.pts is not None and frame.time_base:
                                pts_sec = float(frame.pts * frame.time_base)
                            else:
                                pts_sec = decoded_samples_fallback / frame_rate if frame_rate > 0 else 0.0
                            decoded_samples_fallback += int(frame.samples or 0)
                            if pts_sec + frame_dur < seek_target: continue
                            use_skip = False
                        frame.pts = None
                        resampled = resampler.resample(frame)
                        if not resampled: continue
                        for rframe in resampled:
                            arr = _frame_to_stereo_float32(rframe)
                            if arr.size > 0:
                                if eq_graph is not None and eq_graph.is_active: arr = eq_graph.process(arr)
                                if rg_linear is not None and arr.size > 0: arr = apply_gain_soft_clip(arr, rg_linear)
                                if arr.size > 0 and not _put_chunk(arr): break
                first_track_eof = False
                if stop_ev.is_set(): break
                flushed = resampler.resample(None)
                if flushed:
                    for rframe in flushed:
                        arr = _frame_to_stereo_float32(rframe)
                        if arr.size > 0:
                            if eq_graph is not None and eq_graph.is_active: arr = eq_graph.process(arr)
                            if rg_linear is not None and arr.size > 0: arr = apply_gain_soft_clip(arr, rg_linear)
                            if arr.size > 0 and not _put_chunk(arr): break
                if stop_ev.is_set(): break
                chained = False
                with self._lock: stop_after_track = self._sleep_after_track
                if cfg.get("gapless_enabled", True) and not stop_after_track:
                    next_idx, next_file, push_hist, prev_idx = self._peek_next_queue_item()
                    if next_file is not None and next_idx is not None:
                        next_container: av.container.InputContainer | None = None
                        try:
                            next_resolved, next_rel = self._resolve_file(next_file)
                            next_container = av.open(str(next_resolved))
                            next_stream = next((s for s in next_container.streams if s.type == "audio"), None)
                            if next_stream is not None:
                                try:
                                    next_stream.codec_context.thread_count = 1
                                except Exception: pass
                                next_src_rate = int(next_stream.rate or 44100)
                                next_is_dsf = next_resolved.suffix.lower() == ".dsf"
                                next_desired_rate = (int(cfg["target_sample_rate"]) if cfg.get("resample_enabled") else next_src_rate)
                                can_chain = (
                                    (bool(cfg.get("resample_enabled")) or (next_desired_rate == actual_rate and not next_is_dsf))
                                    and not (is_dsf and not cfg.get("resample_enabled"))
                                )
                                if can_chain:
                                    try:
                                        next_meta = read_tags(next_resolved)
                                    except Exception:
                                        next_meta = {"file": next_rel, "ext": next_resolved.suffix.lower(), "title": next_resolved.stem, "artist": "", "album": "",}
                                    next_meta["file"] = next_rel
                                    next_dur = float(next_meta.get("duration") or 0.0)
                                    if next_container.duration: next_dur = float(next_container.duration) / float(av.time_base)
                                    elif next_stream.duration and next_stream.time_base: next_dur = float(next_stream.duration * next_stream.time_base)
                                    next_bits = int(next_meta.get("bits_per_sample") or 0)
                                    next_rg_db = read_replaygain_db(next_resolved, rg_mode) if rg_mode != "off" else None
                                    next_dsp_active = bool((eq_graph is not None and eq_graph.is_active) or next_rg_db is not None)
                                    next_bp = ((not cfg.get("resample_enabled")) and (actual_rate == next_src_rate) and (not next_is_dsf) and (not next_dsp_active) and (bool(hog_active) or vol_unity))
                                    next_sp = self._build_signal_path(
                                        next_resolved,
                                        next_src_rate,
                                        next_bits,
                                        actual_rate,
                                        active_dev_name,
                                        next_bp,
                                        next_is_dsf,
                                        exclusive_mode=hog_active,
                                        eq_enabled=bool(eq_graph is not None and eq_graph.is_active),
                                        replaygain_db=next_rg_db,
                                    )
                                    boundary = _TrackBoundary(
                                        rel_path=next_rel,
                                        meta=next_meta,
                                        queue_index=next_idx,
                                        duration=next_dur,
                                        src_rate=next_src_rate,
                                        src_bits=next_bits,
                                        bit_perfect=next_bp,
                                        signal_path=next_sp,
                                        push_history=push_hist,
                                        prev_queue_index=prev_idx,
                                        replaygain_db=next_rg_db,
                                    )
                                    if _put_chunk(boundary):
                                        try:
                                            container.close()
                                        except Exception: pass
                                        container = next_container
                                        next_container = None
                                        audio_stream = next_stream
                                        src_rate = next_src_rate
                                        is_dsf = next_is_dsf
                                        rg_db = next_rg_db
                                        rg_linear = db_to_linear(next_rg_db) if next_rg_db is not None else None
                                        if resampler is not None: resampler.close()
                                        resampler = HighQualityResampler(format="flt", layout="stereo", rate=actual_rate)
                                        decoder_iter = _iter_decoded_frames(container, audio_stream)
                                        use_skip = False
                                        seek_target = 0.0
                                        chained = True
                        except Exception: pass
                        finally:
                            if next_container is not None:
                                try:
                                    next_container.close()
                                except Exception: pass
                if not chained:
                    _put_chunk(_EOF_SENTINEL)
                    break
            decode_done.set()
            while not stop_ev.is_set() and not eof_event.is_set():
                time.sleep(0.05)
        except Exception as exc:
            is_device_error = isinstance(exc, sd.PortAudioError) or "CoreAudio" in str(exc)
            with self._lock:
                if gen == self._gen and not stop_ev.is_set():
                    q_len = len(self._queue)
                    mode = self._config["play_mode"]
                    max_skips = min(5, max(0, q_len - 1))
                    if (not is_device_error and q_len > 1 and mode != "repeat_one" and self._consecutive_track_errors < max_skips):
                        self._consecutive_track_errors += 1
                        self._error = str(exc)
                        should_skip_on_error = True
                    else:
                        self._error = str(exc)
                        self._status = "stopped"
                        should_close_on_error = True
                        error_snap = self._snapshot_locked()
        finally:
            if eq_graph is not None:
                eq_graph.close()
                eq_graph = None
            if resampler is not None:
                resampler.close()
                resampler = None
            if container is not None:
                try:
                    container.close()
                except Exception: pass
            if should_close_on_error: self._close_output_stream()
        if error_snap is not None: self._emit_event("state_changed", error_snap)
        if (eof_event.is_set() or should_skip_on_error) and not stop_ev.is_set():
            with self._lock: still_current = gen == self._gen
            if still_current: self._advance_after_eof(gen)

    def _advance_after_eof(self, gen: int) -> None:
        with self._lock:
            if gen != self._gen: return
            if self._sleep_after_track:
                self._sleep_after_track = False
                self._status = "stopped"
                self._last_position = 0.0
                self._played_frames = 0
                snap = self._snapshot_locked()
            else:
                snap = None
            mode = self._config["play_mode"]
            q_len = len(self._queue)
            idx = self._queue_index
            cur_file = self._current_file
        if snap is not None:
            self._close_output_stream()
            self._emit_event("state_changed", snap)
            return
        if mode == "repeat_one" and cur_file:
            try:
                resolved, rel = self._resolve_file(cur_file)
                self._start_generation(resolved, rel, start_sec=0.0, auto_play=True)
            except Exception as exc:
                with self._lock:
                    self._status = "stopped"
                    self._error = str(exc)
            return
        if q_len == 0:
            stopped_here = False
            stop_snap: dict[str, Any] | None = None
            with self._lock:
                if gen == self._gen:
                    self._status = "stopped"
                    self._last_position = 0.0
                    self._played_frames = 0
                    stopped_here = True
                    stop_snap = self._snapshot_locked()
            if stopped_here:
                self._close_output_stream()
                self._emit_event("state_changed", stop_snap)
            return
        next_idx: int | None = None
        if mode == "shuffle":
            if q_len == 1: next_idx = 0
            else:
                with self._lock: next_idx = self._pick_shuffle_next_locked(q_len, idx)
        elif mode == "repeat_all": next_idx = (idx + 1) % q_len
        else:  # order
            if idx + 1 < q_len: next_idx = idx + 1
        if next_idx is None:
            stopped_here = False
            stop_snap: dict[str, Any] | None = None
            with self._lock:
                if gen == self._gen:
                    self._status = "stopped"
                    self._last_position = 0.0
                    self._played_frames = 0
                    stopped_here = True
                    stop_snap = self._snapshot_locked()
            if stopped_here:
                self._close_output_stream()
                self._emit_event("state_changed", stop_snap)
            return
        try:
            self._play_queue_index(next_idx, push_history=(mode == "shuffle"))
        except Exception as exc:
            err_snap: dict[str, Any] | None = None
            with self._lock:
                if gen == self._gen:
                    self._status = "stopped"
                    self._error = str(exc)
                    err_snap = self._snapshot_locked()
            if err_snap is not None:
                self._close_output_stream()
                self._emit_event("state_changed", err_snap)

    def _play_queue_index(self, target_idx: int, push_history: bool = False) -> dict[str, Any]:
        with self._lock:
            if not self._queue:
                self._status = "stopped"
                return self._snapshot_locked()
            target_idx = target_idx % len(self._queue)
            if push_history and 0 <= self._queue_index < len(self._queue):
                self._shuffle_history.append(self._queue_index)
                if len(self._shuffle_history) > 200: self._shuffle_history = self._shuffle_history[-200:]
            self._queue_index = target_idx
            rel_path = self._queue[target_idx]
        resolved, norm_rel = self._resolve_file(rel_path)
        self._start_generation(resolved, norm_rel, start_sec=0.0, auto_play=True)
        return self.get_state()

    def play(self, rel_path: str, queue_files: list[str] | None = None, queue_index: int | None = None, playlist_id: str | None = None,) -> dict[str, Any]:
        resolved, norm_rel = self._resolve_file(rel_path)
        with self._lock:
            self._consecutive_track_errors = 0
            if playlist_id is not None:
                self._playlist_id = str(playlist_id).strip() or None
            if queue_files is not None:
                self._queue = [str(f) for f in queue_files if f]
                self._shuffle_history.clear()
                if queue_index is not None and 0 <= int(queue_index) < len(self._queue): self._queue_index = int(queue_index)
                else:
                    try:
                        self._queue_index = self._queue.index(norm_rel)
                    except ValueError:
                        self._queue.insert(0, norm_rel)
                        self._queue_index = 0
            elif norm_rel in self._queue: self._queue_index = self._queue.index(norm_rel)
            else:
                self._queue = [norm_rel]
                self._queue_index = 0
        self._start_generation(resolved, norm_rel, start_sec=0.0, auto_play=True)
        return self.get_state()

    def pause(self) -> dict[str, Any]:
        with self._lock:
            if self._status == "playing": self._status = "paused"
            snap = self._snapshot_locked()
        self._emit_event("state_changed", snap)
        return snap

    def resume(self) -> dict[str, Any]:
        with self._lock:
            if self._status == "paused" and self._current_file:
                self._status = "playing"
                snap = self._snapshot_locked()
                self._emit_event("state_changed", snap)
                return snap
            cur = self._current_file
            resume_pos = max(0.0, float(self._last_position or 0.0))
        if cur:
            resolved, norm_rel = self._resolve_file(cur)
            self._start_generation(resolved, norm_rel, start_sec=resume_pos, auto_play=True)
        return self.get_state()

    def toggle_pause(self, paused: bool | None = None) -> dict[str, Any]:
        if paused is True: return self.pause()
        if paused is False: return self.resume()
        with self._lock: cur_status = self._status
        if cur_status == "playing": return self.pause()
        return self.resume()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            _ev, old_stream, old_thread = self._cancel_active_locked()
            self._status = "stopped"
            self._played_frames = 0
            self._start_offset = 0.0
            self._last_position = 0.0
            snap = self._snapshot_locked()
        self._cleanup_resources(old_stream, old_thread)
        self._close_output_stream()
        self._emit_event("state_changed", snap)
        return snap

    def seek(self, position_sec: float) -> dict[str, Any]:
        with self._lock:
            cur = self._current_file
            dur = self._duration
            was_paused = self._status == "paused"
            if not cur: return self._snapshot_locked()
        target = max(0.0, float(position_sec))
        if dur > 0: target = min(target, max(0.0, dur - 0.1))
        resolved, norm_rel = self._resolve_file(cur)
        self._start_generation(resolved, norm_rel, start_sec=target, auto_play=not was_paused)
        return self.get_state()

    def next_track(self) -> dict[str, Any]:
        with self._lock:
            q_len = len(self._queue)
            idx = self._queue_index
            mode = self._config["play_mode"]
        if q_len == 0: return self.get_state()
        if mode == "shuffle" and q_len > 1:
            with self._lock: target_idx = self._pick_shuffle_next_locked(q_len, idx)
            return self._play_queue_index(target_idx, push_history=True)
        return self._play_queue_index((idx + 1) % q_len, push_history=False)

    def prev_track(self) -> dict[str, Any]:
        with self._lock:
            q_len = len(self._queue)
            idx = self._queue_index
            pos = self._last_position
            mode = self._config["play_mode"]
            prev_hist: int | None = None
            if pos <= 3.0 and mode == "shuffle" and self._shuffle_history:
                prev_hist = self._shuffle_history.pop()
        if q_len == 0: return self.get_state()
        if pos > 3.0: return self.seek(0.0)
        if prev_hist is not None: return self._play_queue_index(prev_hist, push_history=False)
        return self._play_queue_index((idx - 1) % q_len, push_history=False)

    def set_volume(self, volume: float | None = None, muted: bool | None = None) -> dict[str, Any]:
        with self._lock:
            cap = float(self._config.get("max_volume", 1.0))
            if volume is not None: self._config["volume"] = round(min(cap, max(0.0, float(volume))), 4)
            if muted is not None: self._config["muted"] = bool(muted)
        self._save_config()
        return self.get_state()

    def _cancel_sleep_timer_locked(self) -> None:
        t = self._sleep_timer
        self._sleep_timer = None
        self._sleep_until = None
        self._sleep_after_track = False
        if t is not None:
            try: t.cancel()
            except Exception: pass

    def _on_sleep_timer_fire(self) -> None:
        should_pause = False
        with self._lock:
            self._sleep_timer = None
            self._sleep_until = None
            should_pause = self._status == "playing"
            snap = self._snapshot_locked()
        if should_pause:
            self.pause()
        else:
            self._emit_event("state_changed", snap)

    def set_sleep_timer(self, minutes: float | None = None, after_track: bool = False) -> dict[str, Any]:
        with self._lock:
            self._cancel_sleep_timer_locked()
            if after_track:
                self._sleep_after_track = True
            elif minutes is not None and float(minutes) > 0:
                secs = min(24 * 3600.0, max(1.0, float(minutes) * 60.0))
                self._sleep_until = time.monotonic() + secs
                timer = threading.Timer(secs, self._on_sleep_timer_fire)
                timer.daemon = True
                timer.start()
                self._sleep_timer = timer
            snap = self._snapshot_locked()
        self._emit_event("state_changed", snap)
        return snap

    def set_mode(self, mode: str) -> dict[str, Any]:
        clean = str(mode or "").strip().lower()
        if clean not in VALID_PLAY_MODES: raise ValueError(f"不支持的播放模式: {mode}")
        with self._lock: self._config["play_mode"] = clean
        self._save_config()
        return self.get_state()

    def update_config(
        self,
        device_name: str | None = None,
        resample_enabled: bool | None = None,
        target_sample_rate: int | None = None,
        buffer_ms: int | None = None,
        clear_device: bool = False,
        auto_switch_rate: bool | None = None,
        gapless_enabled: bool | None = None,
        exclusive_mode: bool | None = None,
        replaygain_mode: str | None = None,
        eq_enabled: bool | None = None,
        eq_gains: list[float] | None = None,
        eq_preamp_db: float | None = None,
        max_volume: float | None = None,
    ) -> dict[str, Any]:
        restart_info: tuple[str, float, bool] | None = None
        live_default: str | None = None
        if clear_device and self._config["device_name"] is None:
            live_devs = _list_coreaudio_devices_live()
            live_default = next((d["name"] for d in (live_devs or []) if d.get("is_default")), None)
        with self._lock:
            changed = False
            if clear_device:
                if self._config["device_name"] is not None:
                    self._config["device_name"] = None
                    changed = True
                elif live_default and self._active_device_name and live_default != self._active_device_name: changed = True
            elif device_name is not None:
                val = device_name.strip() or None
                if val != self._config["device_name"]:
                    self._config["device_name"] = val
                    changed = True
            if resample_enabled is not None:
                val_b = bool(resample_enabled)
                if val_b != self._config["resample_enabled"]:
                    self._config["resample_enabled"] = val_b
                    changed = True
            if auto_switch_rate is not None:
                val_as = bool(auto_switch_rate)
                if val_as != self._config.get("auto_switch_rate", True):
                    self._config["auto_switch_rate"] = val_as
                    changed = True
            if gapless_enabled is not None:
                val_gl = bool(gapless_enabled)
                if val_gl != self._config.get("gapless_enabled", True):
                    self._config["gapless_enabled"] = val_gl
                    changed = True
            if exclusive_mode is not None:
                val_ex = bool(exclusive_mode)
                if val_ex != self._config.get("exclusive_mode", False):
                    self._config["exclusive_mode"] = val_ex
                    changed = True
            if replaygain_mode is not None:
                val_rg = str(replaygain_mode).strip().lower()
                if val_rg not in VALID_REPLAYGAIN_MODES: raise ValueError(f"不支持的 ReplayGain 模式: {replaygain_mode}")
                if val_rg != self._config.get("replaygain_mode", "off"):
                    self._config["replaygain_mode"] = val_rg
                    changed = True
            if eq_enabled is not None:
                val_eq = bool(eq_enabled)
                if val_eq != self._config.get("eq_enabled", False):
                    self._config["eq_enabled"] = val_eq
                    changed = True
            if eq_gains is not None:
                if not isinstance(eq_gains, list) or len(eq_gains) != 10: raise ValueError("eq_gains 必须为长度 10 的数组")
                norm_gains = [round(max(-12.0, min(12.0, float(x))), 2) for x in eq_gains]
                if norm_gains != self._config.get("eq_gains"):
                    self._config["eq_gains"] = norm_gains
                    changed = True
            if eq_preamp_db is not None:
                val_pa = round(max(-12.0, min(12.0, float(eq_preamp_db))), 2)
                if val_pa != self._config.get("eq_preamp_db", 0.0):
                    self._config["eq_preamp_db"] = val_pa
                    changed = True
            if target_sample_rate is not None:
                val_r = int(target_sample_rate)
                if val_r not in SUPPORTED_SAMPLE_RATES: raise ValueError(f"不支持的目标采样率: {val_r}")
                if val_r != self._config["target_sample_rate"]:
                    self._config["target_sample_rate"] = val_r
                    changed = True
            if buffer_ms is not None:
                val_buf = int(min(2000, max(50, int(buffer_ms))))
                if val_buf != self._config["buffer_ms"]:
                    self._config["buffer_ms"] = val_buf
                    changed = True
            if max_volume is not None:
                val_cap = round(min(1.0, max(0.1, float(max_volume))), 4)
                self._config["max_volume"] = val_cap
                if float(self._config.get("volume", 0.0)) > val_cap:
                    self._config["volume"] = val_cap
            if changed and self._status in ("playing", "paused") and self._current_file:
                restart_info = (self._current_file, self._last_position, self._status == "playing")
        self._save_config()
        if restart_info is not None:
            cur_file, pos, auto_play = restart_info
            try:
                resolved, norm_rel = self._resolve_file(cur_file)
                self._start_generation(resolved, norm_rel, start_sec=pos, auto_play=auto_play)
            except Exception: pass
        return self.get_state()

    def add_to_queue(self, files: list[str]) -> dict[str, Any]:
        added = 0
        with self._lock:
            existing = set(self._queue)
            for f in files:
                fs = str(f or "").strip()
                if fs and fs not in existing:
                    existing.add(fs)
                    self._queue.append(fs)
                    added += 1
            state = self._snapshot_locked()
        state["added"] = added
        return state

    def play_next(self, files: list[str]) -> dict[str, Any]:
        cleaned = [str(f or "").strip() for f in files if str(f or "").strip()]
        with self._lock:
            insert_at = self._queue_index + 1 if 0 <= self._queue_index < len(self._queue) else 0
            for fs in cleaned:
                try:
                    existing_idx = self._queue.index(fs)
                except ValueError: existing_idx = -1
                if existing_idx == self._queue_index and self._queue_index >= 0: continue
                if existing_idx > self._queue_index:
                    self._queue.pop(existing_idx)
                    if existing_idx < insert_at: insert_at -= 1
                elif 0 <= existing_idx < self._queue_index: continue
                self._queue.insert(insert_at, fs)
                insert_at += 1
            return self._snapshot_locked()

    def remove_from_queue(self, index: int) -> dict[str, Any]:
        next_to_play: str | None = None
        need_stop_stream = False
        with self._lock:
            if not (0 <= index < len(self._queue)): raise ValueError(f"队列索引越界: {index}")
            self._queue.pop(index)
            was_playing = (index == self._queue_index)
            prev_status = self._status
            if index < self._queue_index: self._queue_index -= 1
            elif index == self._queue_index: self._queue_index = -1 if not self._queue else min(self._queue_index, len(self._queue) - 1)
            self._pending_shuffle_next = None
            self._shuffle_history.clear()
            if was_playing:
                if self._queue and prev_status == "playing":
                    next_to_play = self._queue[self._queue_index]
                else:
                    self._current_file = None
                    self._cancel_active_locked()
                    self._status = "stopped"
                    self._last_position = 0.0
                    self._played_frames = 0
                    need_stop_stream = True
            snap = self._snapshot_locked()
        if next_to_play is not None:
            try:
                resolved, norm_rel = self._resolve_file(next_to_play)
                self._start_generation(resolved, norm_rel, start_sec=0.0, auto_play=True)
                return self.get_state()
            except Exception:
                with self._lock:
                    self._current_file = None
                    self._cancel_active_locked()
                    self._status = "stopped"
                    self._last_position = 0.0
                    self._played_frames = 0
                    snap = self._snapshot_locked()
                need_stop_stream = True
        if need_stop_stream:
            self._close_output_stream()
            self._emit_event("state_changed", snap)
        return snap

    def move_queue_item(self, from_index: int, to_index: int) -> dict[str, Any]:
        with self._lock:
            n = len(self._queue)
            if not (0 <= from_index < n and 0 <= to_index < n): raise ValueError(f"队列索引越界: {from_index} -> {to_index}")
            if from_index != to_index:
                item = self._queue.pop(from_index)
                self._queue.insert(to_index, item)
                if self._queue_index == from_index: self._queue_index = to_index
                elif from_index < self._queue_index <= to_index: self._queue_index -= 1
                elif to_index <= self._queue_index < from_index: self._queue_index += 1
                self._shuffle_history.clear()
            return self._snapshot_locked()

    def clear_queue(self) -> dict[str, Any]:
        with self._lock:
            self._queue.clear()
            self._queue_index = -1
            self._shuffle_history.clear()
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict[str, Any]:
        return {
            "status": self._status,
            "error": self._error,
            "current_file": self._current_file,
            "track": dict(self._current_meta) if self._current_meta else None,
            "position": round(max(0.0, self._last_position), 2),
            "duration": round(max(0.0, self._duration), 2),
            "volume": self._config["volume"],
            "max_volume": float(self._config.get("max_volume", 1.0)),
            "muted": self._config["muted"],
            "play_mode": self._config["play_mode"],
            "device_name": self._config["device_name"],
            "active_device_name": self._active_device_name,
            "resample_enabled": self._config["resample_enabled"],
            "auto_switch_rate": bool(self._config.get("auto_switch_rate", True)),
            "gapless_enabled": bool(self._config.get("gapless_enabled", True)),
            "exclusive_mode": bool(self._config.get("exclusive_mode", False)),
            "replaygain_mode": self._config.get("replaygain_mode", "off"),
            "active_replaygain_db": round(self._active_replaygain_db, 2) if self._active_replaygain_db is not None else None,
            "eq_enabled": bool(self._config.get("eq_enabled", False)),
            "eq_gains": list(self._config.get("eq_gains") or [0.0] * 10),
            "eq_preamp_db": float(self._config.get("eq_preamp_db") or 0.0),
            "target_sample_rate": self._config["target_sample_rate"],
            "buffer_ms": self._config["buffer_ms"],
            "source_sample_rate": self._source_rate,
            "source_bits_per_sample": self._source_bits,
            "actual_output_rate": self._actual_output_rate,
            "bit_perfect": bool(self._bit_perfect),
            "signal_path": dict(self._signal_path),
            "queue_index": self._queue_index,
            "queue_length": len(self._queue),
            "queue": list(self._queue),
            "playlist_id": self._playlist_id,
            "underruns": {"stream": self._stream_underruns, "queue": self._queue_underruns},
            "sleep_timer": (
                {"active": True, "mode": "after_track", "remaining_sec": 0}
                if self._sleep_after_track
                else (
                    {"active": True, "mode": "timer", "remaining_sec": max(0, int(round(self._sleep_until - time.monotonic())))}
                    if self._sleep_until is not None and self._sleep_until > time.monotonic()
                    else {"active": False, "mode": None, "remaining_sec": 0}
                )
            ),
        }

    def get_state(self) -> dict[str, Any]:
        with self._lock: return self._snapshot_locked()

    def shutdown(self) -> None:
        with self._lock: self._cancel_sleep_timer_locked()
        # 退出前保存队列 + 当前曲目，供下次启动恢复
        try: self.save_playback_state()
        except Exception: pass
        self.stop()
        # Restore original nominal hardware sample rates on devices we switched
        saved_rates = dict(self._original_sample_rates)
        self._original_sample_rates.clear()
        for dev_name, orig_rate in saved_rates.items():
            try:
                coreaudio.set_device_sample_rate(dev_name, orig_rate, wait_timeout=0.6)
            except Exception:
                pass
        try:
            self._event_queue.put_nowait(_DISPATCH_STOP)
        except queue.Full: pass
        if self._event_thread.is_alive() and self._event_thread is not threading.current_thread(): self._event_thread.join(timeout=1.5)
