"""Shared storage, atomic write, removable-volume safety, and Unicode helpers."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

RESOURCE_ROOT = Path(__file__).resolve().parent.parent
PROJECT_ROOT = Path(os.environ.get("MUSICDL_SUPPORT_ROOT") or RESOURCE_ROOT)
DEFAULT_MUSIC_DIR = Path(os.environ.get("MUSICDL_MUSIC_DIR") or "/Volumes/Sandisk TF/音乐").expanduser()


def normalize_track_key(key: str) -> str:
    """Normalize a relative or absolute track path key to POSIX NFC form."""
    if not key:
        return ""
    return unicodedata.normalize("NFC", str(key).replace("\\", "/"))


def is_music_volume_available(music_dir: Path | str) -> bool:
    """Return True if music_dir exists and, when under /Volumes/<vol>, that volume is mounted."""
    p = Path(music_dir)
    parts = p.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
        vol_root = Path("/Volumes") / parts[2]
        if not os.path.ismount(vol_root):
            return False
    try:
        return p.exists() and p.is_dir()
    except OSError:
        return False


def probe_unicode_path(base: Path, rel: str) -> Path | None:
    """Resolve a relative path under base, probing NFC and NFD variants on macOS."""
    if not rel:
        return None
    for form in ("NFC", "NFD"):
        candidate = base / unicodedata.normalize(form, rel)
        try:
            if candidate.exists():
                return candidate
        except OSError:
            continue
    return None


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write bytes to path using a unique temp file + fsync + os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(data)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Atomically write UTF-8 text to path."""
    atomic_write_bytes(path, text.encode(encoding))


def atomic_write_json(path: Path, payload: Any, *, indent: int = 2, ensure_ascii: bool = False) -> None:
    """Atomically serialize JSON to path with unique temp file and fsync."""
    raw = json.dumps(payload, ensure_ascii=ensure_ascii, indent=indent).encode("utf-8")
    atomic_write_bytes(path, raw)


def safe_save_mutagen(audio: Any, file_path: Path, save_fn: Any = None) -> None:
    """Safely save Mutagen tags via a same-directory temp copy + fsync + os.replace.

    Prevents permanent corruption on non-journaled exFAT SD cards when padding runs out
    and Mutagen rewrites the entire file.
    """
    from mutagen import File as MutagenFile

    target = Path(file_path)
    if not target.is_file():
        raise FileNotFoundError(f"Audio file not found: {target}")

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.stem}.",
        suffix=f".tagtmp{target.suffix}",
        dir=str(target.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(target, tmp_path)
        if save_fn is not None:
            tmp_audio = MutagenFile(str(tmp_path), easy=False)
            if tmp_audio is None:
                raise RuntimeError(f"Failed to reopen temp copy for tagging: {target.name}")
            save_fn(tmp_audio)
            tmp_audio.save()
        else:
            # Save directly onto the temp copy using the provided audio object
            audio.save(str(tmp_path))
        with open(tmp_path, "rb") as fp:
            os.fsync(fp.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
