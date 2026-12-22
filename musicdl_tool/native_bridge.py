"""On-demand CLI bridge invoked by the native macOS Swift app.

Runs only for short-lived tasks (online search, download with streaming progress,
lossless verification, library sync, foobar2000 playlist import, or decoding
non-CoreAudio formats like .dsf/.ogg to raw Float32 PCM) and exits immediately
so Python consumes 0 MB during normal listening.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .storage_utils import DEFAULT_MUSIC_DIR


def _emit(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def _cmd_search(args: argparse.Namespace) -> int:
    from .pymusicdl_client import PyMusicDLClient

    sources = [s.strip() for s in (args.sources or "").split(",") if s.strip()] or None
    results: list[dict[str, Any]] = []
    errors: list[str] = []

    try:
        items = PyMusicDLClient().search(args.query, sources=sources)
        for idx, it in enumerate(items):
            results.append({
                "id": f"py_{idx}_{it.get('source', '')}_{it.get('song_id', idx)}",
                "engine": "pymusicdl",
                "title": str(it.get("title") or it.get("song_name") or it.get("name") or ""),
                "artist": str(it.get("artist") or it.get("singers") or ""),
                "album": str(it.get("album") or ""),
                "source": str(it.get("source") or ""),
                "ext": str(it.get("ext") or ""),
                "duration": float(it.get("duration") or 0.0),
                "size_mb": float(it.get("file_size_mb") or it.get("size_mb") or 0.0),
                "raw": it,
            })
    except Exception as exc:
        errors.append(f"pymusicdl: {exc}")

    if args.include_go:
        try:
            from .client import MusicDLClient

            go_client = MusicDLClient()
            if go_client.health():
                for idx, it in enumerate(go_client.search(args.query, sources=sources)):
                    results.append({
                        "id": f"go_{idx}_{it.get('source', '')}_{it.get('id', idx)}",
                        "engine": "go",
                        "title": str(it.get("name") or it.get("title") or ""),
                        "artist": str(it.get("artist") or ""),
                        "album": str(it.get("album") or ""),
                        "source": str(it.get("source") or ""),
                        "ext": str(it.get("ext") or ""),
                        "duration": float(it.get("duration") or 0.0),
                        "size_mb": float(it.get("size_mb") or 0.0),
                        "raw": it,
                    })
        except Exception as exc:
            errors.append(f"go: {exc}")

    _emit({"ok": True, "items": results, "errors": errors})
    return 0


def _cmd_download(args: argparse.Namespace) -> int:
    payload = json.loads(sys.stdin.read())
    engine = payload.get("engine", "pymusicdl")
    song = payload.get("raw") or payload
    dest_dir = Path(args.dest_dir or (DEFAULT_MUSIC_DIR / "单曲"))
    dest_dir.mkdir(parents=True, exist_ok=True)

    last_pct = -1

    def on_progress(*cb_args: Any) -> None:
        nonlocal last_pct
        pct = None
        if len(cb_args) >= 2 and isinstance(cb_args[0], (int, float)) and isinstance(cb_args[1], (int, float)) and cb_args[1] > 0:
            pct = int(min(100, max(0, (cb_args[0] / cb_args[1]) * 100)))
        elif len(cb_args) == 1 and isinstance(cb_args[0], (int, float)):
            v = float(cb_args[0])
            pct = int(v * 100) if v <= 1.0 else int(min(100, max(0, v)))
        if pct is not None and pct != last_pct:
            last_pct = pct
            _emit({"event": "progress", "percent": pct})

    _emit({"event": "progress", "percent": 2})

    if engine == "go":
        from .client import MusicDLClient
        saved = MusicDLClient().download(song, dest_dir, progress_cb=on_progress)
    else:
        from .pymusicdl_client import PyMusicDLClient
        saved = PyMusicDLClient().download(song, dest_dir, progress_cb=on_progress)

    verdict = None
    cutoff_hz = None
    if args.verify_lossless and saved.suffix.lower() in {".flac", ".wav", ".alac", ".ape"}:
        _emit({"event": "verifying"})
        try:
            from .lossless_check import check_lossless
            res = check_lossless(saved)
            verdict = res.get("verdict")
            cutoff_hz = res.get("cutoff_hz")
        except Exception:
            pass

    music_dir = Path(args.music_dir or DEFAULT_MUSIC_DIR)
    try:
        from .library_db import LibraryIndex
        if music_dir.exists():
            db = LibraryIndex(music_dir=music_dir)
            try:
                db.sync()
                if verdict:
                    try:
                        rel = str(saved.relative_to(music_dir)).replace("\\", "/")
                        db.update_lossless_verdict(rel, str(verdict), cutoff_hz)
                    except Exception:
                        pass
            finally:
                db.close()
    except Exception:
        pass

    _emit({
        "event": "done",
        "ok": True,
        "path": str(saved),
        "lossless_verdict": verdict,
        "cutoff_hz": cutoff_hz,
    })
    return 0


def _cmd_sync_library(args: argparse.Namespace) -> int:
    from .library_db import LibraryIndex

    music_dir = Path(args.music_dir or DEFAULT_MUSIC_DIR)
    db = LibraryIndex(music_dir=music_dir)
    try:
        stats = db.sync(force_full=bool(args.force))
    finally:
        db.close()
    _emit({"ok": True, "stats": stats})
    return 0


def _cmd_import_foobar(args: argparse.Namespace) -> int:
    from .playlists import PlaylistStore

    music_dir = Path(args.music_dir or DEFAULT_MUSIC_DIR)
    store = PlaylistStore(music_dir=music_dir)
    res = store.import_from_foobar()
    _emit({"ok": True, "result": res})
    return 0


def _cmd_decode_pcm(args: argparse.Namespace) -> int:
    """Decode non-CoreAudio formats (.dsf/.ogg) to interleaved stereo Float32 PCM on stdout."""
    import av

    target_rate = int(args.sample_rate or 48000)
    seek_sec = max(0.0, float(args.seek or 0.0))

    container = av.open(args.file)
    try:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None:
            return 2
        if seek_sec > 0.0 and stream.time_base:
            try:
                container.seek(int(seek_sec / float(stream.time_base)), stream=stream, any_frame=False)
            except Exception:
                pass
        resampler = av.AudioResampler(format="flt", layout="stereo", rate=target_rate)
        out = sys.stdout.buffer
        for frame in container.decode(stream):
            for rf in resampler.resample(frame):
                arr = rf.to_ndarray()
                out.write(arr.tobytes())
        for rf in resampler.resample(None):
            arr = rf.to_ndarray()
            out.write(arr.tobytes())
        out.flush()
    except BrokenPipeError:
        return 0
    finally:
        container.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="musicdl-native-bridge")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_search = sub.add_parser("search")
    p_search.add_argument("query")
    p_search.add_argument("--sources", default="")
    p_search.add_argument("--include-go", action="store_true")
    p_search.set_defaults(func=_cmd_search)

    p_dl = sub.add_parser("download")
    p_dl.add_argument("--dest-dir", default="")
    p_dl.add_argument("--music-dir", default="")
    p_dl.add_argument("--verify-lossless", action="store_true")
    p_dl.set_defaults(func=_cmd_download)

    p_sync = sub.add_parser("sync-library")
    p_sync.add_argument("--music-dir", default="")
    p_sync.add_argument("--force", action="store_true")
    p_sync.set_defaults(func=_cmd_sync_library)

    p_fb = sub.add_parser("import-foobar")
    p_fb.add_argument("--music-dir", default="")
    p_fb.set_defaults(func=_cmd_import_foobar)

    p_dec = sub.add_parser("decode-pcm")
    p_dec.add_argument("file")
    p_dec.add_argument("--sample-rate", type=int, default=48000)
    p_dec.add_argument("--seek", type=float, default=0.0)
    p_dec.set_defaults(func=_cmd_decode_pcm)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        _emit({"event": "error", "ok": False, "error": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
