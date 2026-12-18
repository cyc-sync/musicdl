from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import av
import numpy as np
from mutagen import File as MutagenFile

EQ_BANDS: tuple[int, ...] = (31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000)

EQ_PRESETS: dict[str, list[float]] = {
    "flat": [0.0] * 10,
    "bass_boost": [5.5, 4.5, 3.0, 1.5, 0.0, 0.0, 0.0, 0.5, 1.0, 1.0],
    "vocal": [-2.0, -1.5, -1.0, 0.5, 2.5, 3.5, 3.0, 1.5, 0.0, -1.0],
    "treble_boost": [-1.0, -0.5, 0.0, 0.0, 0.0, 1.0, 2.0, 3.5, 4.5, 5.0],
    "acoustic": [3.0, 2.5, 1.5, 0.5, 1.0, 1.0, 2.0, 2.5, 2.0, 1.0],
    "electronic": [4.5, 3.5, 1.5, 0.0, -1.5, -1.0, 0.5, 2.0, 3.5, 4.0],
    "classical": [3.5, 2.5, 1.5, 0.5, -0.5, -0.5, 0.0, 1.5, 2.5, 3.5],
    "loudness": [4.0, 3.0, 1.0, 0.0, -1.0, -1.0, 0.0, 1.5, 3.0, 4.0],
}

VALID_REPLAYGAIN_MODES = ("off", "track", "album")

def _parse_db(raw: Any) -> float | None:
    if raw is None: return None
    if isinstance(raw, (int, float)): val = float(raw)
    else:
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        m = re.search(r"[-+]?\d+(?:\.\d+)?", text)
        if not m: return None
        val = float(m.group())
    return max(-24.0, min(12.0, val))

def _lookup_tag(tags: Any, key: str) -> Any:
    if tags is None: return None
    try:
        for k, v in tags.items():
            if k.lower() == key: return v
    except Exception: return None
    return None

def read_replaygain_db(path: Path | str, mode: str = "track") -> float | None:
    if mode not in ("track", "album"): return None
    try:
        audio = MutagenFile(str(path))
    except Exception: return None
    if audio is None or not audio.tags: return None
    tags = audio.tags
    if mode == "album":
        album_keys = ["replaygain_album_gain", "txxx:replaygain_album_gain", "----:com.apple.itunes:replaygain_album_gain",]
        for key in album_keys:
            raw = _lookup_tag(tags, key)
            if raw is not None:
                val = _parse_db(raw)
                if val is not None: return val
        raw = _lookup_tag(tags, "r128_album_gain")
        if raw is not None:
            try:
                int_val = int(raw) if not isinstance(raw, (int, float)) else int(raw)
                val = max(-24.0, min(12.0, int_val / 256.0))
                return val
            except Exception: pass
        track_keys = ["replaygain_track_gain", "txxx:replaygain_track_gain", "----:com.apple.itunes:replaygain_track_gain",]
        for key in track_keys:
            raw = _lookup_tag(tags, key)
            if raw is not None:
                val = _parse_db(raw)
                if val is not None: return val
        raw = _lookup_tag(tags, "r128_track_gain")
        if raw is not None:
            try:
                int_val = int(raw) if not isinstance(raw, (int, float)) else int(raw)
                val = max(-24.0, min(12.0, int_val / 256.0))
                return val
            except Exception: pass
        return None
    track_keys = ["replaygain_track_gain", "txxx:replaygain_track_gain", "----:com.apple.itunes:replaygain_track_gain",]
    for key in track_keys:
        raw = _lookup_tag(tags, key)
        if raw is not None:
            val = _parse_db(raw)
            if val is not None: return val
    raw = _lookup_tag(tags, "r128_track_gain")
    if raw is not None:
        try:
            int_val = int(raw) if not isinstance(raw, (int, float)) else int(raw)
            val = max(-24.0, min(12.0, int_val / 256.0))
            return val
        except Exception: pass
    return None

def db_to_linear(db: float) -> float:
    return float(10.0 ** (float(db) / 20.0))

def apply_gain_soft_clip(chunk: np.ndarray, linear_gain: float) -> np.ndarray:
    x = chunk.astype(np.float32) * np.float32(linear_gain)
    peak = np.max(np.abs(x))
    if peak > 0.95:
        mask = np.abs(x) > 0.95
        x[mask] = np.sign(x[mask]) * (0.95 + 0.05 * np.tanh((np.abs(x[mask]) - 0.95) / 0.05))
    return np.ascontiguousarray(x, dtype=np.float32)

def compute_replaygain_ebur128(path: Path | str) -> dict[str, float] | None:
    import math
    target_sr = 48000
    block_samples = target_sr // 10 * 4  # 400 ms block
    block_powers: list[float] = []
    peak = 0.0
    carry = np.empty(0, dtype=np.float32)
    total_frames = 0
    try:
        container = av.open(str(path))
    except Exception: return None
    try:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None: return None
        resampler = av.AudioResampler(format="flt", layout="stereo", rate=target_sr)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                arr = out.to_ndarray()
                if arr.ndim == 2:
                    if arr.shape[0] <= 2 and arr.shape[1] > 2:
                        mono_sq = np.mean(arr.astype(np.float32) ** 2, axis=0)
                        local_peak = float(np.max(np.abs(arr))) if arr.size else 0.0
                    else:
                        mono_sq = np.mean(arr.astype(np.float32) ** 2, axis=1)
                        local_peak = float(np.max(np.abs(arr))) if arr.size else 0.0
                else:
                    flat = arr.astype(np.float32).reshape(-1)
                    mono_sq = flat ** 2
                    local_peak = float(np.max(np.abs(flat))) if flat.size else 0.0
                if local_peak > peak: peak = local_peak
                total_frames += int(mono_sq.size)
                if carry.size: mono_sq = np.concatenate((carry, mono_sq))
                if mono_sq.size >= block_samples:
                    n_blocks = mono_sq.size // block_samples
                    usable = mono_sq[: n_blocks * block_samples].reshape(n_blocks, block_samples)
                    means = np.mean(usable, axis=1)
                    for m in means:
                        ms = float(m)
                        if ms > 0.0:
                            lufs = -0.691 + 10.0 * math.log10(ms)
                            if lufs > -70.0: block_powers.append(ms)
                    carry = mono_sq[n_blocks * block_samples :]
                else: carry = mono_sq
        for out in resampler.resample(None):
            arr = out.to_ndarray()
            if arr.size:
                local_peak = float(np.max(np.abs(arr)))
                if local_peak > peak: peak = local_peak
                flat_sq = np.mean(arr.astype(np.float32) ** 2, axis=0 if arr.ndim == 2 and arr.shape[0] <= 2 else -1)
                total_frames += int(flat_sq.size)
                carry = np.concatenate((carry, flat_sq)) if carry.size else flat_sq
        if not block_powers and carry.size > 0:
            ms = float(np.mean(carry))
            if ms > 0.0:
                lufs = -0.691 + 10.0 * math.log10(ms)
                if lufs > -70.0: block_powers.append(ms)
    finally: container.close()
    if total_frames == 0 or not block_powers: return None
    ungated_mean = sum(block_powers) / len(block_powers)
    ungated_lufs = -0.691 + 10.0 * math.log10(ungated_mean)
    rel_gate = ungated_lufs - 10.0
    gated = [p for p in block_powers if (-0.691 + 10.0 * math.log10(p)) >= rel_gate]
    if not gated: return None
    mean_sq = sum(gated) / len(gated)
    integrated_lufs = -0.691 + 10.0 * math.log10(mean_sq)
    track_gain_db = max(-24.0, min(24.0, -18.0 - integrated_lufs))
    return {"track_gain_db": round(track_gain_db, 2), "track_peak": round(float(peak), 6), "integrated_lufs": round(integrated_lufs, 2),}

def write_replaygain_tags(path: Path | str, track_gain_db: float, track_peak: float, album_gain_db: float | None = None, album_peak: float | None = None,) -> bool:
    try:
        audio = MutagenFile(str(path))
    except Exception: return False
    if audio is None: return False
    gain_str = f"{float(track_gain_db):+.2f} dB"
    peak_str = f"{float(track_peak):.6f}"
    a_gain_str = f"{float(album_gain_db):+.2f} dB" if album_gain_db is not None else None
    a_peak_str = f"{float(album_peak):.6f}" if album_peak is not None else None
    try:
        from mutagen.id3 import ID3, TXXX
        from mutagen.mp4 import MP4, MP4FreeForm
        if isinstance(audio, MP4):
            if audio.tags is None: audio.add_tags()
            audio.tags["----:com.apple.iTunes:replaygain_track_gain"] = [MP4FreeForm(gain_str.encode("utf-8"))]
            audio.tags["----:com.apple.iTunes:replaygain_track_peak"] = [MP4FreeForm(peak_str.encode("utf-8"))]
            if a_gain_str is not None: audio.tags["----:com.apple.iTunes:replaygain_album_gain"] = [MP4FreeForm(a_gain_str.encode("utf-8"))]
            if a_peak_str is not None: audio.tags["----:com.apple.iTunes:replaygain_album_peak"] = [MP4FreeForm(a_peak_str.encode("utf-8"))]
            audio.save()
            return True
        tags = getattr(audio, "tags", None)
        if isinstance(tags, ID3) or hasattr(audio, "ID3"):
            if tags is None:
                audio.add_tags()
                tags = audio.tags
            tags.delall("TXXX:replaygain_track_gain")
            tags.delall("TXXX:replaygain_track_peak")
            tags.add(TXXX(encoding=3, desc="replaygain_track_gain", text=[gain_str]))
            tags.add(TXXX(encoding=3, desc="replaygain_track_peak", text=[peak_str]))
            if a_gain_str is not None:
                tags.delall("TXXX:replaygain_album_gain")
                tags.add(TXXX(encoding=3, desc="replaygain_album_gain", text=[a_gain_str]))
            if a_peak_str is not None:
                tags.delall("TXXX:replaygain_album_peak")
                tags.add(TXXX(encoding=3, desc="replaygain_album_peak", text=[a_peak_str]))
            audio.save()
            return True
        if tags is None and hasattr(audio, "add_tags"): audio.add_tags()
        audio["REPLAYGAIN_TRACK_GAIN"] = gain_str
        audio["REPLAYGAIN_TRACK_PEAK"] = peak_str
        if a_gain_str is not None: audio["REPLAYGAIN_ALBUM_GAIN"] = a_gain_str
        if a_peak_str is not None: audio["REPLAYGAIN_ALBUM_PEAK"] = a_peak_str
        audio.save()
        return True
    except Exception: return False

class EqualizerGraph:

    def __init__(self, sample_rate: int, gains_db: list[float] | tuple[float, ...], preamp_db: float = 0.0,) -> None:
        self._sr = int(sample_rate)
        self._pts = 0
        raw = list(gains_db)
        if len(raw) < 10: raw.extend([0.0] * (10 - len(raw)))
        self._gains: list[float] = [max(-12.0, min(12.0, float(g))) for g in raw[:10]]
        self._preamp_db: float = max(-12.0, min(12.0, float(preamp_db)))
        self.is_active: bool = (any(abs(g) >= 0.05 for g in self._gains) or abs(self._preamp_db) >= 0.05)
        self._graph: av.filter.Graph | None = None
        self._src: Any = None
        self._sink: Any = None
        if any(abs(g) >= 0.05 for g in self._gains):
            try:
                g = av.filter.Graph()
                sr = self._sr
                src = g.add_abuffer(format="fltp", sample_rate=sr, layout="stereo", time_base=f"1/{sr}",)
                node = src
                for freq, gain in zip(EQ_BANDS, self._gains):
                    if abs(gain) >= 0.05:
                        eq = g.add("equalizer", f"f={freq}:t=q:w=1.41:g={gain:.2f}",)
                        node.link_to(eq)
                        node = eq
                sink = g.add("abuffersink")
                node.link_to(sink)
                g.configure()
                self._graph = g
                self._src = src
                self._sink = sink
            except Exception:
                self._graph = None
                self._src = None
                self._sink = None

    def process(self, chunk: np.ndarray) -> np.ndarray:
        if chunk.size == 0 or not self.is_active: return chunk
        if chunk.ndim != 2 or chunk.shape[1] != 2: return chunk
        chunk = chunk.astype(np.float32)
        out = chunk
        if self._graph is not None and self._src is not None and self._sink is not None:
            try:
                planar = np.ascontiguousarray(chunk.T, dtype=np.float32)
                frame = av.AudioFrame.from_ndarray(planar, format="fltp", layout="stereo")
                frame.sample_rate = self._sr
                frame.pts = self._pts
                self._pts += planar.shape[1]
                self._src.push(frame)
                pulled: list[np.ndarray] = []
                while True:
                    try:
                        f = self._sink.pull()
                        if f is None: break
                        arr = f.to_ndarray()
                        if arr is None or arr.size == 0: break
                        if arr.ndim == 2 and arr.shape[0] >= 2: pulled.append(arr[:2].T.astype(np.float32))
                        else:
                            flat = arr.reshape(-1, 2)
                            pulled.append(flat.astype(np.float32))
                    except (av.BlockingIOError, av.EOFError, EOFError): break
                    except Exception: break
                if pulled: out = np.concatenate(pulled, axis=0).astype(np.float32)
                else: out = np.zeros((0, 2), dtype=np.float32)
            except Exception: out = chunk
        if abs(self._preamp_db) >= 0.05: out = apply_gain_soft_clip(out, db_to_linear(self._preamp_db))
        return np.ascontiguousarray(out, dtype=np.float32)

    def close(self) -> None:
        self._graph = None
        self._src = None
        self._sink = None
