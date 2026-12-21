from __future__ import annotations

import re
from fractions import Fraction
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
                rv = raw[0] if isinstance(raw, (list, tuple)) and raw else raw
                int_val = int(rv) if not isinstance(rv, (int, float)) else int(rv)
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
                rv = raw[0] if isinstance(raw, (list, tuple)) and raw else raw
                int_val = int(rv) if not isinstance(rv, (int, float)) else int(rv)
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
            rv = raw[0] if isinstance(raw, (list, tuple)) and raw else raw
            int_val = int(rv) if not isinstance(rv, (int, float)) else int(rv)
            val = max(-24.0, min(12.0, int_val / 256.0))
            return val
        except Exception: pass
    return None

def db_to_linear(db: float) -> float:
    return float(10.0 ** (float(db) / 20.0))

def apply_gain_soft_clip(chunk: np.ndarray, linear_gain: float) -> np.ndarray:
    if chunk.size == 0:
        return np.ascontiguousarray(chunk, dtype=np.float32)
    x = chunk.astype(np.float32) * np.float32(linear_gain)
    x = np.nan_to_num(x, nan=0.0, posinf=0.95, neginf=-0.95)
    peak = np.max(np.abs(x))
    if peak > 0.95:
        mask = np.abs(x) > 0.95
        x[mask] = np.sign(x[mask]) * (0.95 + 0.05 * np.tanh((np.abs(x[mask]) - 0.95) / 0.05))
    return np.ascontiguousarray(x, dtype=np.float32)

def compute_replaygain_ebur128(path: Path | str) -> dict[str, float] | None:
    """Compute ReplayGain using ITU-R BS.1770-4 with K-weighting."""
    import math
    target_sr = 48000
    block_samples = target_sr // 10 * 4  # 400 ms block = 19200 samples
    
    # ITU-R BS.1770-4 K-weighting coefficients at 48kHz
    # Stage 1: high-shelf filter (pre-filter)
    stage1_b = [1.53512485958697, -2.69169618940638, 1.19839281085285]
    stage1_a = [1.0, -1.69065929318241, 0.73248077421585]
    # Stage 2: RLB high-pass filter
    stage2_b = [1.0, -2.0, 1.0]
    stage2_a = [1.0, -1.99004745483398, 0.99007225036621]
    
    def biquad_df2t(input: np.ndarray, b: list[float], a: list[float], state: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
        """Apply biquad filter using Direct Form II Transposed, state carried across frames."""
        b0, b1, b2 = b
        a1, a2 = a[1], a[2]
        if state is None:
            state = np.zeros(2, dtype=np.float64)
        out = np.empty_like(input)
        for i in range(len(input)):
            xi = float(input[i])
            yi = b0 * xi + state[0]
            state[0] = b1 * xi - a1 * yi + state[1]
            state[1] = b2 * xi - a2 * yi
            out[i] = yi
        return out, state
    
    block_powers: list[float] = []
    peak = 0.0
    carry_energy: np.ndarray | None = None  # shape (n_samples,)
    carry_stage1_state = np.zeros(2, dtype=np.float64)
    carry_stage2_state = np.zeros(2, dtype=np.float64)
    total_frames = 0
    try:
        container = av.open(str(path))
    except Exception: return None
    try:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None: return None
        # Use fltp for planar float output, transpose to (N, 2) interleaved
        resampler = av.AudioResampler(format="fltp", layout="stereo", rate=target_sr)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                arr = out.to_ndarray()
                if arr.size == 0:
                    continue
                # arr is (2, N) planar; transpose to (N, 2)
                if arr.ndim == 2 and arr.shape[0] == 2:
                    arr = arr.T
                elif arr.ndim == 1:
                    # packed interleaved (2*N,) -> reshape(-1, 2)
                    arr = arr.reshape(-1, 2)
                local_peak = float(np.max(np.abs(arr)))
                if local_peak > peak: peak = local_peak
                # Apply K-weighting Stage 1 (high shelf) to each channel
                left_k, carry_stage1_state = biquad_df2t(arr[:, 0], stage1_b, stage1_a, carry_stage1_state)
                right_k, carry_stage1_state = biquad_df2t(arr[:, 1], stage1_b, stage1_a, carry_stage1_state)
                # Apply K-weighting Stage 2 (RLB high-pass) to each channel
                left_f, carry_stage2_state = biquad_df2t(left_k, stage2_b, stage2_a, carry_stage2_state)
                right_f, carry_stage2_state = biquad_df2t(right_k, stage2_b, stage2_a, carry_stage2_state)
                # Sum channel energies (NOT mean!)
                energy = left_f ** 2 + right_f ** 2
                total_frames += len(energy)
                if carry_energy is not None:
                    energy = np.concatenate((carry_energy, energy))
                if energy.size >= block_samples:
                    n_blocks = energy.size // block_samples
                    usable = energy[: n_blocks * block_samples].reshape(n_blocks, block_samples)
                    block_means = np.mean(usable, axis=1)
                    for m in block_means:
                        ms = float(m)
                        if ms > 0.0:
                            lufs = -0.691 + 10.0 * math.log10(ms)
                            if lufs > -70.0:
                                block_powers.append(ms)
                    carry_energy = energy[n_blocks * block_samples :]
                else:
                    carry_energy = energy
        # Flush remaining
        for out in resampler.resample(None):
            arr = out.to_ndarray()
            if arr.size == 0:
                continue
            if arr.ndim == 2 and arr.shape[0] == 2:
                arr = arr.T
            elif arr.ndim == 1:
                arr = arr.reshape(-1, 2)
            local_peak = float(np.max(np.abs(arr)))
            if local_peak > peak: peak = local_peak
            left_k, _ = biquad_df2t(arr[:, 0], stage1_b, stage1_a, np.zeros(2))
            right_k, _ = biquad_df2t(arr[:, 1], stage1_b, stage1_a, np.zeros(2))
            left_f, _ = biquad_df2t(left_k, stage2_b, stage2_a, np.zeros(2))
            right_f, _ = biquad_df2t(right_k, stage2_b, stage2_a, np.zeros(2))
            energy = left_f ** 2 + right_f ** 2
            total_frames += len(energy)
            if carry_energy is not None:
                carry_energy = np.concatenate((carry_energy, energy))
            else:
                carry_energy = energy
    finally: container.close()
    if total_frames == 0 or not block_powers: return None
    # Absolute gate: > -70.0 LUFS
    ungated_mean = sum(block_powers) / len(block_powers)
    ungated_lufs = -0.691 + 10.0 * math.log10(ungated_mean)
    # Relative gate: >= ungated - 10.0 LUFS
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
        if out.size > 0 and abs(self._preamp_db) >= 0.05: out = apply_gain_soft_clip(out, db_to_linear(self._preamp_db))
        elif self._graph is not None and out.size > 0: out = apply_gain_soft_clip(out, 1.0)
        return np.ascontiguousarray(out, dtype=np.float32)

    def close(self) -> None:
        self._graph = None
        self._src = None
        self._sink = None


_SOXR_AVAILABLE: bool | None = None
_SWR_HQ_OPTS = (
    "resampler=swr:filter_type=kaiser:kaiser_beta=16:filter_size=128:"
    "phase_shift=10:cutoff=0.97:exact_rational=1:internal_sample_fmt=dblp:"
    "dither_method=none"
)


class HighQualityResampler:
    """Drop-in replacement for ``av.AudioResampler`` using libsoxr (when built
    into FFmpeg) or double-precision 128-tap Kaiser ``libswresample``."""

    def __init__(self, rate: int, format: str = "flt", layout: str = "stereo") -> None:
        self._rate = int(rate)
        self._format = str(format)
        self._layout = str(layout)
        self._key: tuple[str, int, str] | None = None
        self._graph: av.filter.Graph | None = None
        self._src: Any = None
        self._sink: Any = None
        self._pts: int = 0
        self._fallback: av.AudioResampler | None = None
        self._use_fallback: bool = False
        self.engine: str = "idle"

    def _get_fallback(self) -> av.AudioResampler:
        if self._fallback is None:
            self._fallback = av.AudioResampler(
                format=self._format, layout=self._layout, rate=self._rate
            )
        return self._fallback

    def _pull_all(self) -> list[av.AudioFrame]:
        out: list[av.AudioFrame] = []
        sink = self._sink
        if sink is None:
            return out
        while True:
            try:
                f = sink.pull()
                if f is None:
                    break
                out.append(f)
            except (av.BlockingIOError, av.EOFError, EOFError):
                break
        return out

    def _flush_graph(self) -> list[av.AudioFrame]:
        if self._graph is None or self._src is None:
            return []
        try:
            self._src.push(None)
            return self._pull_all()
        except Exception:
            return []
        finally:
            self._graph = None
            self._src = None
            self._sink = None
            self._key = None
            self._pts = 0

    def _build_graph(self, src_fmt: str, src_rate: int, src_layout: str) -> bool:
        global _SOXR_AVAILABLE
        candidates: list[tuple[str, str]] = []
        if _SOXR_AVAILABLE is not False:
            candidates.append(
                ("soxr", f"{self._rate}:resampler=soxr:precision=28:dither_method=none")
            )
        candidates.append(("swr-hq", f"{self._rate}:{_SWR_HQ_OPTS}"))
        for name, opt in candidates:
            try:
                g = av.filter.Graph()
                abuf = g.add_abuffer(
                    format=src_fmt,
                    sample_rate=src_rate,
                    layout=src_layout,
                    time_base=f"1/{src_rate}",
                )
                ares = g.add("aresample", opt)
                afmt = g.add(
                    "aformat",
                    f"sample_fmts={self._format}:channel_layouts={self._layout}:sample_rates={self._rate}",
                )
                sink = g.add("abuffersink")
                abuf.link_to(ares)
                ares.link_to(afmt)
                afmt.link_to(sink)
                g.configure()
                if name == "soxr":
                    _SOXR_AVAILABLE = True
                self._graph = g
                self._src = abuf
                self._sink = sink
                self._key = (src_fmt, src_rate, src_layout)
                self._pts = 0
                self.engine = name
                return True
            except Exception:
                if name == "soxr":
                    _SOXR_AVAILABLE = False
        return False

    def resample(self, frame: av.AudioFrame | None) -> list[av.AudioFrame]:
        if frame is None:
            if self._graph is not None:
                return self._flush_graph()
            if self._fallback is not None:
                return list(self._fallback.resample(None))
            return []
        src_rate = int(frame.sample_rate or self._rate)
        if src_rate == self._rate and self._graph is None:
            self.engine = "passthrough"
            return list(self._get_fallback().resample(frame))
        if self._use_fallback:
            self.engine = "swr-default"
            return list(self._get_fallback().resample(frame))
        src_fmt = frame.format.name
        src_layout = frame.layout.name
        key = (src_fmt, src_rate, src_layout)
        out: list[av.AudioFrame] = []
        if self._key != key or self._graph is None:
            out.extend(self._flush_graph())
            if src_rate == self._rate:
                self.engine = "passthrough"
                out.extend(self._get_fallback().resample(frame))
                return out
            if not self._build_graph(src_fmt, src_rate, src_layout):
                self._use_fallback = True
                self.engine = "swr-default"
                out.extend(self._get_fallback().resample(frame))
                return out
        try:
            frame.pts = self._pts
            frame.time_base = Fraction(1, src_rate)
            self._pts += int(frame.samples)
            self._src.push(frame)
            out.extend(self._pull_all())
            return out
        except Exception:
            self._graph = None
            self._src = None
            self._sink = None
            self._key = None
            self._use_fallback = True
            self.engine = "swr-default"
            frame.pts = None
            out.extend(self._get_fallback().resample(frame))
            return out

    def close(self) -> None:
        self._graph = None
        self._src = None
        self._sink = None
        self._fallback = None
        self._key = None
