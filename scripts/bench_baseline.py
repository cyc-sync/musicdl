"""Baseline benchmark & size/memory profiler for MusicDL Studio (Phase 0)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = ROOT / "musicdl_tool"


def measure_codebase() -> dict[str, object]:
    py_files: dict[str, dict[str, int]] = {}
    py_bytes = 0
    py_lines = 0
    for p in sorted(PKG_DIR.glob("*.py")):
        data = p.read_bytes()
        lines = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        py_files[p.name] = {"bytes": len(data), "lines": lines}
        py_bytes += len(data)
        py_lines += lines
    html_path = PKG_DIR / "web_ui.html"
    html_bytes = html_path.stat().st_size if html_path.exists() else 0
    html_lines = html_path.read_bytes().count(b"\n") + 1 if html_path.exists() else 0
    return {
        "py_bytes": py_bytes,
        "py_lines": py_lines,
        "html_bytes": html_bytes,
        "html_lines": html_lines,
        "total_bytes": py_bytes + html_bytes,
        "total_lines": py_lines + html_lines,
        "files": py_files,
    }


def _write_test_wav(path: Path, sr: int, duration_s: float, seed: int = 42) -> None:
    rng = np.random.default_rng(seed)
    n = int(sr * duration_s)
    t = np.arange(n, dtype=np.float32) / float(sr)
    # Rich harmonic + broadband signal up to Nyquist so lossless_check sees full spectrum
    sig_l = 0.25 * np.sin(2.0 * np.pi * 440.0 * t) + 0.15 * np.sin(2.0 * np.pi * 1000.0 * t) + 0.05 * rng.standard_normal(n, dtype=np.float32)
    sig_r = 0.25 * np.sin(2.0 * np.pi * 442.0 * t) + 0.15 * np.sin(2.0 * np.pi * 1000.0 * t) + 0.05 * rng.standard_normal(n, dtype=np.float32)
    stereo = np.column_stack([sig_l, sig_r])
    pcm = np.clip(stereo * 32767.0, -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def measure_import_rss_mb(module_name: str) -> float:
    code = (
        f"import resource, {module_name}; "
        "rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss; "
        "print(rss / (1024 * 1024))"
    )
    env = dict(os.environ)
    out = subprocess.check_output([sys.executable, "-c", code], cwd=str(ROOT), env=env, text=True)
    return round(float(out.strip()), 2)


def run_benchmarks() -> dict[str, object]:
    from musicdl_tool.dsp import compute_replaygain_ebur128
    from musicdl_tool.library_db import LibraryIndex
    from musicdl_tool.lossless_check import check_lossless, compare_audio_content

    results: dict[str, object] = {}
    results["codebase"] = measure_codebase()
    results["memory_rss_mb"] = {
        "import_player": measure_import_rss_mb("musicdl_tool.player"),
        "import_web": measure_import_rss_mb("musicdl_tool.web"),
    }

    with tempfile.TemporaryDirectory(prefix="musicdl_bench_") as tmp:
        tmp_dir = Path(tmp)
        wav_rg = tmp_dir / "rg_10s.wav"
        _write_test_wav(wav_rg, sr=48000, duration_s=10.0, seed=1)

        t0 = time.perf_counter()
        rg_res = compute_replaygain_ebur128(wav_rg)
        t_rg = time.perf_counter() - t0
        results["bench_replaygain_10s"] = {"sec": round(t_rg, 4), "output": rg_res}

        wav_ll = tmp_dir / "ll_60s.wav"
        _write_test_wav(wav_ll, sr=44100, duration_s=60.0, seed=2)
        t0 = time.perf_counter()
        ll_res = check_lossless(wav_ll)
        t_ll = time.perf_counter() - t0
        results["bench_lossless_60s"] = {
            "sec": round(t_ll, 4),
            "verdict": ll_res.get("verdict"),
            "cutoff_hz": ll_res.get("cutoff_hz"),
        }

        wav_a = tmp_dir / "cmp_a.wav"
        wav_b = tmp_dir / "cmp_b.wav"
        _write_test_wav(wav_a, sr=44100, duration_s=30.0, seed=3)
        _write_test_wav(wav_b, sr=44100, duration_s=30.0, seed=3)
        t0 = time.perf_counter()
        cmp_res = compare_audio_content(wav_a, wav_b)
        t_cmp = time.perf_counter() - t0
        results["bench_compare_30s"] = {
            "sec": round(t_cmp, 4),
            "similarity": cmp_res.get("similarity"),
            "same_content": cmp_res.get("same_content"),
        }

        lib_dir = tmp_dir / "lib"
        lib_dir.mkdir()
        sample_wav = tmp_dir / "short.wav"
        _write_test_wav(sample_wav, sr=44100, duration_s=0.2, seed=4)
        raw_bytes = sample_wav.read_bytes()
        for i in range(100):
            (lib_dir / f"track_{i:03d}.wav").write_bytes(raw_bytes)
        idx = LibraryIndex(music_dir=lib_dir, db_path=tmp_dir / "lib.db")
        t0 = time.perf_counter()
        s_full = idx.sync(force_full=True)
        t_full = time.perf_counter() - t0
        t0 = time.perf_counter()
        s_inc = idx.sync(force_full=False)
        t_inc = time.perf_counter() - t0
        idx.close()
        results["bench_library_sync_100"] = {
            "full_sec": round(t_full, 4),
            "inc_sec": round(t_inc, 4),
            "total_tracks": s_full.get("total_tracks"),
            "inc_added": s_inc.get("added"),
        }

    return results


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--save", type=Path, help="Save baseline JSON to path")
    parser.add_argument("--compare", type=Path, help="Compare against saved baseline JSON")
    args = parser.parse_args()
    cur = run_benchmarks()
    if args.save:
        args.save.parent.mkdir(parents=True, exist_ok=True)
        args.save.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(cur, ensure_ascii=False, indent=2))
    if args.compare and args.compare.exists():
        base = json.loads(args.compare.read_text(encoding="utf-8"))
        print("\n=== SPEEDUP / DELTA VS BASELINE ===")
        for key in ("bench_replaygain_10s", "bench_lossless_60s", "bench_compare_30s"):
            b_s = base[key]["sec"]
            c_s = cur[key]["sec"]
            ratio = b_s / max(c_s, 1e-6)
            print(f"{key}: {b_s:.4f}s -> {c_s:.4f}s ({ratio:.1f}x)")
        b_full = base["bench_library_sync_100"]["full_sec"]
        c_full = cur["bench_library_sync_100"]["full_sec"]
        b_inc = base["bench_library_sync_100"]["inc_sec"]
        c_inc = cur["bench_library_sync_100"]["inc_sec"]
        print(f"library_sync_full: {b_full:.4f}s -> {c_full:.4f}s ({b_full / max(c_full, 1e-6):.1f}x)")
        print(f"library_sync_inc:  {b_inc:.4f}s -> {c_inc:.4f}s ({b_inc / max(c_inc, 1e-6):.1f}x)")
        for mkey in ("import_player", "import_web"):
            bm = base["memory_rss_mb"][mkey]
            cm = cur["memory_rss_mb"][mkey]
            print(f"rss_{mkey}: {bm:.2f} MB -> {cm:.2f} MB ({cm - bm:+.2f} MB)")
        b_tot = base["codebase"]["total_bytes"]
        c_tot = cur["codebase"]["total_bytes"]
        print(f"codebase_bytes: {b_tot} -> {c_tot} ({(c_tot - b_tot) / b_tot * 100:+.1f}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
