from __future__ import annotations

from pathlib import Path
from typing import Any

import av
import numpy as np
from mutagen import File as MutagenFile

LOSSY_EXTS = {".mp3", ".ogg", ".opus", ".aac", ".wma"}

def _frame_to_mono_f32(frame: av.AudioFrame) -> np.ndarray:
    arr = frame.to_ndarray()
    n_samp = int(frame.samples)
    n_ch = int(getattr(frame.layout, "nb_channels", 0) or 1)
    if frame.format.is_planar:
        mono = arr.astype(np.float32).mean(axis=0)
    else:
        flat = arr.astype(np.float32).reshape(-1)
        mono = flat.reshape(n_samp, n_ch).mean(axis=1) if (n_ch > 1 and flat.size == n_samp * n_ch) else flat
    if np.issubdtype(arr.dtype, np.integer):
        info = np.iinfo(arr.dtype)
        scale = float(max(abs(info.min), abs(info.max)))
        if scale > 0:
            mono = mono / scale
    return mono

def _decode_window_mono(container: av.container.InputContainer, stream: av.audio.stream.AudioStream, start_s: float, window_s: float) -> np.ndarray:
    sr = stream.rate
    if not sr:
        return np.empty(0, dtype=np.float32)
    time_base = stream.time_base
    if time_base is not None and start_s > 0:
        pts = int(start_s / float(time_base))
        try:
            container.seek(pts, stream=stream, backward=True, any_frame=False)
        except av.error.FFmpegError:
            pass
    target_samples = int(sr * window_s)
    chunks: list[np.ndarray] = []
    collected = 0
    try:
        for frame in container.decode(stream):
            mono = _frame_to_mono_f32(frame)
            chunks.append(mono)
            collected += mono.size
            if collected >= target_samples:
                break
    except av.error.InvalidDataError:
        pass
    if not chunks:
        return np.empty(0, dtype=np.float32)
    return np.concatenate(chunks)[:target_samples]

def _avg_spectrum_db(samples: np.ndarray, sr: int, n_fft: int = 8192) -> tuple[np.ndarray, np.ndarray]:
    if samples.size < n_fft:
        return np.empty(0), np.empty(0)
    window = np.hanning(n_fft).astype(np.float32)
    hop = n_fft // 2
    windows = np.lib.stride_tricks.sliding_window_view(samples, n_fft)[::hop]
    if windows.shape[0] == 0:
        return np.empty(0), np.empty(0)
    spec = np.fft.rfft(windows * window, axis=1)
    psd = np.mean(spec.real.astype(np.float64) ** 2 + spec.imag.astype(np.float64) ** 2, axis=0)
    win_power = float(np.sum(window * window))
    psd_norm = psd / max(win_power * (n_fft / 4.0), 1e-18)
    db = 10.0 * np.log10(np.maximum(psd_norm, 1e-20))
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
    return freqs, db

def check_lossless(path: str | Path, window_s: float = 8.0) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Audio file not found: {p}")
    ext = p.suffix.lower()
    meta = MutagenFile(str(p))
    ainfo = getattr(meta, "info", None) if meta is not None else None
    sample_rate = int(getattr(ainfo, "sample_rate", 0) or 0)
    bits_per_sample = getattr(ainfo, "bits_per_sample", None)
    duration = float(getattr(ainfo, "length", 0.0) or 0.0)
    bitrate = int(getattr(ainfo, "bitrate", 0) or 0)
    result: dict[str, Any] = {
        "file": p.name,
        "path": str(p),
        "ext": ext,
        "size_mb": round(p.stat().st_size / (1024 * 1024), 2),
        "sample_rate": sample_rate,
        "bits_per_sample": bits_per_sample,
        "bitrate": bitrate,
        "duration": round(duration, 2),
        "nyquist_hz": sample_rate // 2 if sample_rate else 0,
        "cutoff_hz": None,
        "drop_db": None,
        "above_cutoff_max_dbfs": None,
        "verdict": "unknown",
        "confidence": "low",
        "windows": 0,
        "reason": "",
    }
    codec = str(getattr(ainfo, "codec", "")).lower()
    if ext in LOSSY_EXTS or codec.startswith(("mp4a", "aac")):
        result["verdict"] = "lossy_format"
        result["reason"] = f"{ext} is inherently a lossy format"
        return result
    try:
        with av.open(str(p)) as container:
            audio_streams = [s for s in container.streams if s.type == "audio"]
            if not audio_streams:
                result["verdict"] = "error"
                result["reason"] = "no audio stream"
                return result
            stream = audio_streams[0]
            if stream.codec_context.name in {"aac", "mp3", "vorbis", "opus"}:
                result.update(verdict="lossy_format", reason="lossy codec")
                return result
            sr = int(stream.rate or sample_rate)
            if sr < 40000 or sr > 384000:
                result["reason"] = "采样率不适用于此频谱检测"
                return result
            window_s = min(window_s, 768000 / sr)
            result["sample_rate"] = sr
            result["nyquist_hz"] = sr // 2
            dur = duration or (float(stream.duration * stream.time_base) if stream.duration and stream.time_base else 0.0)
            result["duration"] = round(dur, 2)
            starts = [(dur - window_s) * f for f in (0.15, 0.5, 0.85)] if dur >= window_s * 3 else [0.0]
            all_samples: list[np.ndarray] = []
            for st in starts:
                seg = _decode_window_mono(container, stream, st, window_s)
                if seg.size >= 8192:
                    all_samples.append(seg)
    except Exception as e:
        result["verdict"] = "error"
        result["reason"] = f"decode failed: {e}"
        return result
    if not all_samples:
        result["verdict"] = "error"
        result["reason"] = "insufficient audio samples decoded"
        return result
    freqs = None
    db_list = []
    for arr in all_samples:
        f, db = _avg_spectrum_db(arr, sr)
        if f.size > 0 and np.isfinite(db).all() and np.median(db[(f > 2000) & (f < 10000)]) > -115:
            freqs = f
            db_list.append(db)
    result["windows"] = len(db_list)
    if freqs is None or not db_list:
        result["reason"] = "静音或有效频带不足"
        return result
    avg_db = 10.0 * np.log10(np.mean(np.power(10.0, np.array(db_list) / 10.0), axis=0))
    band_hz = 200.0
    max_freq = sr / 2.0
    centers: list[float] = []
    levels: list[float] = []
    f_lo = 1000.0
    while f_lo + band_hz <= max_freq:
        mask = (freqs >= f_lo) & (freqs < f_lo + band_hz)
        if np.any(mask):
            centers.append(f_lo + band_hz / 2.0)
            levels.append(float(np.mean(avg_db[mask])))
        f_lo += band_hz
    if len(levels) < 10:
        result["verdict"] = "error"
        result["reason"] = "not enough frequency bands"
        return result
    c_arr = np.array(centers)
    l_arr = np.array(levels)
    ref_mask = (c_arr >= 2000) & (c_arr <= 10000)
    ref_db = float(np.median(l_arr[ref_mask])) if np.any(ref_mask) else float(np.median(l_arr))
    active_thresh = max(ref_db - 65.0, -135.0)
    active_idx = np.where((c_arr >= 12000) & (l_arr > active_thresh))[0]
    if active_idx.size > 0:
        last_idx = int(active_idx[-1])
        cutoff_hz = float(c_arr[last_idx])
    else:
        result["reason"] = "高频能量不足，无法区分录音特征和转码"
        return result
    above_mask = c_arr >= (cutoff_hz + 400.0)
    below_mask = (c_arr >= cutoff_hz - 1000.0) & (c_arr <= cutoff_hz)
    above_max = float(np.max(l_arr[above_mask])) if np.any(above_mask) else float(l_arr[-1])
    below_med = float(np.median(l_arr[below_mask])) if np.any(below_mask) else float(l_arr[max(0, last_idx - 2)]) if active_idx.size > 0 else ref_db
    drop_db = round(below_med - above_max, 1)
    result["cutoff_hz"] = int(round(cutoff_hz))
    result["drop_db"] = drop_db
    result["above_cutoff_max_dbfs"] = round(above_max, 1)
    sharp_cut_hz = None
    sharp_drop = 0.0
    for i in range(3, len(l_arr) - 3):
        if c_arr[i] < 15000 or c_arr[i] > 24500: continue
        before = float(np.median(l_arr[i - 3 : i]))
        after = float(np.median(l_arr[i + 1 : i + 4]))
        d = before - after
        if d > sharp_drop and after < (ref_db - 40.0):
            sharp_drop = d
            sharp_cut_hz = float(c_arr[i])
    # Confidence describes repeatability of spectral evidence, not provenance.
    result["confidence"] = "medium" if len(db_list) > 1 else "low"
    if sr >= 96000 and cutoff_hz <= 25000 and above_max <= -120.0 and drop_db >= 15.0:
        result["verdict"] = "fake_upsampled"
        result["reason"] = f"{sr//1000}kHz file cuts off sharply at {cutoff_hz/1000:.1f} kHz (drop={drop_db} dB, above={above_max:.1f} dBFS) — upsampled from 44.1/48kHz"
    elif sr >= 48000 and cutoff_hz <= 23000 and above_max <= -120.0 and drop_db >= 15.0:
        result["verdict"] = "fake_upsampled"
        result["reason"] = f"{sr//1000}kHz file cuts off sharply at {cutoff_hz/1000:.1f} kHz (drop={drop_db} dB, above={above_max:.1f} dBFS) — upsampled from 44.1kHz"
    elif cutoff_hz <= 20500 and above_max <= -110.0 and drop_db >= 18.0:
        result["verdict"] = "fake_lossy_transcode"
        result["reason"] = f"High-frequency brickwall at {cutoff_hz/1000:.1f} kHz (drop={drop_db} dB, above={above_max:.1f} dBFS) — likely lossy transcode"
    elif sharp_cut_hz is not None and sharp_cut_hz <= 21200 and sharp_drop >= 20.0:
        result["verdict"] = "suspicious_cutoff"
        result["reason"] = f"Sharp {sharp_drop:.1f} dB drop at {sharp_cut_hz/1000:.1f} kHz — check spectrum (possible 320k/lossy source)"
    elif cutoff_hz < min(20500, sr * 0.45):
        result.update(verdict="unknown", reason="频带较窄，但未检测到明显陡降", confidence="low")
    else:
        result["verdict"] = "likely_lossless"
        result["reason"] = f"Frequency content extends to {cutoff_hz/1000:.1f} kHz (Nyquist {sr/2000:.1f} kHz, drop={drop_db} dB)"
    if result["verdict"].startswith(("fake_", "suspicious")):
        edge = sharp_cut_hz if result["verdict"] == "suspicious_cutoff" else cutoff_hz
        before = (freqs > edge - 1000) & (freqs < edge - 200)
        after = (freqs > edge + 400) & (freqs < edge + 1200)
        votes = sum(float(np.median(db[before]) - np.median(db[after])) >= 18
                    for db in db_list) if after.any() else 0
        if votes < 2:
            result.update(verdict="suspicious_cutoff", confidence="low", reason="仅局部出现高频衰减，请人工复核")
        else:
            result.update(confidence="high" if votes == 3 else "medium",
                          reason=f"{votes} 个片段在 {edge / 1000:.1f} kHz 附近出现陡降，可能与音源或母带处理有关")
    return result

def _decode_fingerprint_waveform(path: Path, target_sr: int = 8000, max_seconds: float = 300.0) -> np.ndarray:
    max_samples = int(target_sr * max_seconds)
    resampler = av.AudioResampler(format="flt", layout="mono", rate=target_sr)
    chunks: list[np.ndarray] = []
    collected = 0
    with av.open(str(path)) as container:
        audio_streams = [s for s in container.streams if s.type == "audio"]
        if not audio_streams: raise ValueError(f"No audio stream in {path}")
        stream = audio_streams[0]
        for pkt in container.demux(stream):
            if collected >= max_samples: break
            if pkt.dts is None: continue
            try:
                frames = pkt.decode()
            except av.error.InvalidDataError: continue
            for frame in frames:
                out_frames = resampler.resample(frame)
                for of in out_frames:
                    arr = of.to_ndarray().reshape(-1).astype(np.float32)
                    chunks.append(arr)
                    collected += arr.size
                    if collected >= max_samples: break
                if collected >= max_samples: break
        if collected < max_samples:
            for of in resampler.resample(None):
                arr = of.to_ndarray().reshape(-1).astype(np.float32)
                chunks.append(arr)
                collected += arr.size
                if collected >= max_samples: break
    if not chunks: return np.empty(0, dtype=np.float32)
    return np.concatenate(chunks)[:max_samples]

def _band_fingerprint(samples: np.ndarray, sr: int = 8000, win_s: float = 1.0, hop_s: float = 0.5, n_bands: int = 24) -> np.ndarray:
    n_fft = int(sr * win_s)
    hop = int(sr * hop_s)
    if samples.size < n_fft:
        return np.empty((0, n_bands), dtype=np.float32)
    window = np.hanning(n_fft).astype(np.float32)
    windows = np.lib.stride_tricks.sliding_window_view(samples, n_fft)[::hop]
    if windows.shape[0] == 0:
        return np.empty((0, n_bands), dtype=np.float32)
    spec = np.fft.rfft(windows * window, axis=1)
    pwr = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float32)
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
    edges = np.geomspace(100.0, 3500.0, n_bands + 1)
    weights = np.zeros((n_bands, freqs.size), dtype=np.float32)
    for i in range(n_bands):
        m = (freqs >= edges[i]) & (freqs < edges[i + 1])
        cnt = int(np.sum(m))
        if cnt > 0:
            weights[i, m] = 1.0 / cnt
    mat = np.log10(np.maximum(pwr @ weights.T, 1e-12))
    mat -= np.mean(mat, axis=1, keepdims=True)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    mask = norms > 1e-6
    np.divide(mat, norms, out=mat, where=mask)
    return mat

def compare_audio_content(path_a: str | Path, path_b: str | Path, min_similarity: float = 0.75, max_duration_diff_s: float = 6.0, max_lag_frames: int = 10,) -> dict[str, Any]:
    pa, pb = Path(path_a), Path(path_b)
    if not pa.exists(): raise FileNotFoundError(f"File not found: {pa}")
    if not pb.exists(): raise FileNotFoundError(f"File not found: {pb}")
    meta_a = MutagenFile(str(pa))
    meta_b = MutagenFile(str(pb))
    dur_a = float(getattr(getattr(meta_a, "info", None), "length", 0.0) or 0.0)
    dur_b = float(getattr(getattr(meta_b, "info", None), "length", 0.0) or 0.0)
    wav_a = _decode_fingerprint_waveform(pa)
    wav_b = _decode_fingerprint_waveform(pb)
    if dur_a <= 0: dur_a = wav_a.size / 8000.0
    if dur_b <= 0: dur_b = wav_b.size / 8000.0
    dur_diff = round(abs(dur_a - dur_b), 2)
    fp_a = _band_fingerprint(wav_a)
    fp_b = _band_fingerprint(wav_b)
    if fp_a.shape[0] < 10 or fp_b.shape[0] < 10:
        return {
            "file_a": pa.name,
            "file_b": pb.name,
            "duration_a": round(dur_a, 2),
            "duration_b": round(dur_b, 2),
            "duration_diff_s": dur_diff,
            "best_lag_s": 0.0,
            "similarity": 0.0,
            "same_content": False,
            "reason": "audio too short for fingerprinting",
        }
    best_sim = -1.0
    best_lag = 0
    for lag in range(-max_lag_frames, max_lag_frames + 1):
        if lag >= 0:
            a_slice = fp_a[lag:]
            b_slice = fp_b[: a_slice.shape[0]]
        else:
            b_slice = fp_b[-lag:]
            a_slice = fp_a[: b_slice.shape[0]]
        n = min(a_slice.shape[0], b_slice.shape[0])
        if n < 10: continue
        sim = float(np.mean(np.sum(a_slice[:n] * b_slice[:n], axis=1)))
        if sim > best_sim:
            best_sim = sim
            best_lag = lag
    best_sim = round(max(0.0, best_sim), 4)
    same = bool(best_sim >= min_similarity and dur_diff <= max_duration_diff_s)
    reasons = []
    if best_sim < min_similarity: reasons.append(f"similarity {best_sim:.3f} < {min_similarity}")
    if dur_diff > max_duration_diff_s: reasons.append(f"duration diff {dur_diff:.1f}s > {max_duration_diff_s:.1f}s")
    return {
        "file_a": pa.name,
        "file_b": pb.name,
        "duration_a": round(dur_a, 2),
        "duration_b": round(dur_b, 2),
        "duration_diff_s": dur_diff,
        "best_lag_s": round(best_lag * 0.5, 2),
        "similarity": best_sim,
        "same_content": same,
        "reason": "matched" if same else "; ".join(reasons),
    }
