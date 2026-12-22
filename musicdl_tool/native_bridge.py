"""On-demand CLI bridge invoked by the native macOS Swift app.

Runs only for short-lived tasks (online search, download, library sync, or
decoding non-CoreAudio formats like .dsf/.ogg to raw Float32 PCM) and exits
immediately so Python consumes 0 MB during normal listening.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .storage_utils import DEFAULT_MUSIC_DIR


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

    print(json.dumps({"ok": True, "items": results, "errors": errors}, ensure_ascii=False))
    return 0


def _cmd_download(args: argparse.Namespace) -> int:
    payload = json.loads(sys.stdin.read())
    engine = payload.get("engine", "pymusicdl")
    song = payload.get("raw") or payload
    dest_dir = Path(args.dest_dir or (DEFAULT_MUSIC_DIR / "单曲"))
    dest_dir.mkdir(parents=True, exist_ok=True)

    if engine == "go":
        from .client import MusicDLClient
        saved = MusicDLClient().download(song, dest_dir)
    else:
        from .pymusicdl_client import PyMusicDLClient
        saved = PyMusicDLClient().download(song, dest_dir)

    music_dir = Path(args.music_dir or DEFAULT_MUSIC_DIR)
    try:
        from .library_db import LibraryDB
        if music_dir.exists():
            LibraryDB().sync_directory(music_dir)
    except Exception:
        pass

    print(json.dumps({"ok": True, "path": str(saved)}, ensure_ascii=False))
    return 0


def _cmd_sync_library(args: argparse.Namespace) -> int:
    from .library_db import LibraryDB

    music_dir = Path(args.music_dir or DEFAULT_MUSIC_DIR)
    stats = LibraryDB().sync_directory(music_dir, force=args.force)
    print(json.dumps({"ok": True, "stats": stats}, ensure_ascii=False))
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
    p_dl.set_defaults(func=_cmd_download)

    p_sync = sub.add_parser("sync-library")
    p_sync.add_argument("--music-dir", default="")
    p_sync.add_argument("--force", action="store_true")
    p_sync.set_defaults(func=_cmd_sync_library)

    p_dec = sub.add_parser("decode-pcm")
    p_dec.add_argument("file")
    p_dec.add_argument("--sample-rate", type=int, default=48000)
    p_dec.add_argument("--seek", type=float, default=0.0)
    p_dec.set_defaults(func=_cmd_decode_pcm)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
