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
    """Extract the first signed float from a tag value and clamp to [-24.0, +12.0]."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    else:
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        m = re.search(r"[-+]?\d+(?:\.\d+)?", text)
        if not m:
            return None
        val = float(m.group())
    return max(-24.0, min(12.0, val))


def _lookup_tag(tags: Any, key: str) -> Any:
    """Case-insensitive lookup of *key* across mutagen tag containers."""
    if tags is None:
        return None
    try:
        for k, v in tags.items():
            if k.lower() == key:
                return v
    except Exception:
        return None
    return None


def read_replaygain_db(path: Path | str, mode: str = "track") -> float | None:
    """Read ReplayGain tags from an audio file.

    Returns the gain in dB clamped to [-24.0, +12.0], or None if unavailable.
    """
    if mode not in ("track", "album"):
        return None

    try:
        audio = MutagenFile(str(path))
    except Exception:
        return None

    if audio is None or not audio.tags:
        return None

    tags = audio.tags

    if mode == "album":
        album_keys = [
            "replaygain_album_gain",
            "txxx:replaygain_album_gain",
            "----:com.apple.itunes:replaygain_album_gain",
        ]
        for key in album_keys:
            raw = _lookup_tag(tags, key)
            if raw is not None:
                val = _parse_db(raw)
                if val is not None:
                    return val

        raw = _lookup_tag(tags, "r128_album_gain")
        if raw is not None:
            try:
                int_val = int(raw) if not isinstance(raw, (int, float)) else int(raw)
                val = max(-24.0, min(12.0, int_val / 256.0))
                return val
            except Exception:
                pass

        # Fallback to track keys
        track_keys = [
            "replaygain_track_gain",
            "txxx:replaygain_track_gain",
            "----:com.apple.itunes:replaygain_track_gain",
        ]
        for key in track_keys:
            raw = _lookup_tag(tags, key)
            if raw is not None:
                val = _parse_db(raw)
                if val is not None:
                    return val

        raw = _lookup_tag(tags, "r128_track_gain")
        if raw is not None:
            try:
                int_val = int(raw) if not isinstance(raw, (int, float)) else int(raw)
                val = max(-24.0, min(12.0, int_val / 256.0))
                return val
            except Exception:
                pass

        return None

    # mode == "track"
    track_keys = [
        "replaygain_track_gain",
        "txxx:replaygain_track_gain",
        "----:com.apple.itunes:replaygain_track_gain",
    ]
    for key in track_keys:
        raw = _lookup_tag(tags, key)
        if raw is not None:
            val = _parse_db(raw)
            if val is not None:
                return val

    raw = _lookup_tag(tags, "r128_track_gain")
    if raw is not None:
        try:
            int_val = int(raw) if not isinstance(raw, (int, float)) else int(raw)
            val = max(-24.0, min(12.0, int_val / 256.0))
            return val
        except Exception:
            pass

    return None


def db_to_linear(db: float) -> float:
    """Convert a dB gain value to a linear amplitude multiplier."""
    return float(10.0 ** (float(db) / 20.0))


def apply_gain_soft_clip(chunk: np.ndarray, linear_gain: float) -> np.ndarray:
    """Apply linear gain to a stereo float32 (N, 2) array with soft clipping.

    Samples whose absolute value exceeds 0.95 after gain are smoothly
    limited so the output stays strictly within [-1.0, 1.0].
    """
    x = chunk.astype(np.float32) * np.float32(linear_gain)

    peak = np.max(np.abs(x))
    if peak > 0.95:
        mask = np.abs(x) > 0.95
        x[mask] = np.sign(x[mask]) * (
            0.95 + 0.05 * np.tanh((np.abs(x[mask]) - 0.95) / 0.05)
        )

    return np.ascontiguousarray(x, dtype=np.float32)


class EqualizerGraph:
    """10-band parametric EQ backed by FFmpeg's native ``equalizer`` filter."""

    def __init__(
        self,
        sample_rate: int,
        gains_db: list[float] | tuple[float, ...],
        preamp_db: float = 0.0,
    ) -> None:
        self._sr = int(sample_rate)
        self._pts = 0

        # Normalize gains to exactly 10 values, clamped to [-12, 12]
        raw = list(gains_db)
        if len(raw) < 10:
            raw.extend([0.0] * (10 - len(raw)))
        self._gains: list[float] = [
            max(-12.0, min(12.0, float(g))) for g in raw[:10]
        ]

        self._preamp_db: float = max(-12.0, min(12.0, float(preamp_db)))

        # Determine whether the EQ is active
        self.is_active: bool = (
            any(abs(g) >= 0.05 for g in self._gains)
            or abs(self._preamp_db) >= 0.05
        )

        # Build filter graph only if at least one band is non-trivial
        self._graph: av.filter.Graph | None = None
        self._src: Any = None
        self._sink: Any = None

        if any(abs(g) >= 0.05 for g in self._gains):
            try:
                g = av.filter.Graph()
                sr = self._sr
                src = g.add_abuffer(
                    format="fltp",
                    sample_rate=sr,
                    layout="stereo",
                    time_base=f"1/{sr}",
                )
                node = src
                for freq, gain in zip(EQ_BANDS, self._gains):
                    if abs(gain) >= 0.05:
                        eq = g.add(
                            "equalizer",
                            f"f={freq}:t=q:w=1.41:g={gain:.2f}",
                        )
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
        """Process a stereo float32 (N, 2) chunk through the EQ graph."""
        if chunk.size == 0 or not self.is_active:
            return chunk

        # Ensure correct shape and dtype
        if chunk.ndim != 2 or chunk.shape[1] != 2:
            return chunk
        chunk = chunk.astype(np.float32)

        out = chunk

        # Push through filter graph if available
        if self._graph is not None and self._src is not None and self._sink is not None:
            try:
                # Convert to planar (2, N) contiguous float32
                planar = np.ascontiguousarray(chunk.T, dtype=np.float32)

                frame = av.AudioFrame.from_ndarray(
                    planar, format="fltp", layout="stereo"
                )
                frame.sample_rate = self._sr
                frame.pts = self._pts
                self._pts += planar.shape[1]

                self._src.push(frame)

                pulled: list[np.ndarray] = []
                while True:
                    try:
                        f = self._sink.pull()
                        if f is None:
                            break
                        arr = f.to_ndarray()
                        if arr is None or arr.size == 0:
                            break
                        if arr.ndim == 2 and arr.shape[0] >= 2:
                            pulled.append(arr[:2].T.astype(np.float32))
                        else:
                            flat = arr.reshape(-1, 2)
                            pulled.append(flat.astype(np.float32))
                    except (av.BlockingIOError, av.EOFError, EOFError):
                        break
                    except Exception:
                        break

                if pulled:
                    out = np.concatenate(pulled, axis=0).astype(np.float32)
                else:
                    out = np.zeros((0, 2), dtype=np.float32)
            except Exception:
                # Fallback: return original chunk so audio never crashes
                out = chunk

        # Apply preamp gain with soft clipping
        if abs(self._preamp_db) >= 0.05:
            out = apply_gain_soft_clip(out, db_to_linear(self._preamp_db))

        return np.ascontiguousarray(out, dtype=np.float32)

    def close(self) -> None:
        """Release filter graph references."""
        self._graph = None
        self._src = None
        self._sink = None