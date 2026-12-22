"""Playlist storage and foobar2000 .fplite importer for MusicDL Studio."""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .storage_utils import PROJECT_ROOT
from .storage_utils import atomic_write_json, is_music_volume_available
from .tags import AUDIO_EXTS, SKIP_DIRS

DEFAULT_PLAYLISTS_PATH = PROJECT_ROOT / "data" / "playlists.json"
DEFAULT_FOOBAR_PLAYLISTS_DIR = Path.home() / "Library" / "foobar2000-v2" / "playlists-v2.0"

def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")

def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _track_exists_on_disk(entry: str, music_dir: Path | None) -> bool:
    raw = str(entry or "").strip()
    if not raw:
        return False
    p = Path(raw)
    candidates = [p] if p.is_absolute() else ([Path(music_dir) / p] if music_dir is not None else [p])
    for cand in candidates:
        if cand.exists():
            return True
        s = str(cand)
        for form in ("NFC", "NFD"):
            alt = Path(unicodedata.normalize(form, s))
            if alt.exists():
                return True
    return False


def parse_m3u_file(m3u_path: Path | str, music_dir: Path | None = None) -> tuple[list[str], int]:
    """Parse a local .m3u / .m3u8 file and return ``(resolved_tracks, skipped_missing)``."""
    src = Path(m3u_path).expanduser().resolve()
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"歌单文件不存在: {m3u_path}")
    try:
        text = src.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        text = src.read_text(encoding="gb18030", errors="replace")
    parent = src.parent
    base = Path(music_dir).resolve() if music_dir is not None else None
    tracks: list[str] = []
    seen: set[str] = set()
    skipped = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("file://"):
            line = unquote(line[7:])
        cand_path = Path(line).expanduser()
        found: Path | None = None
        probes = [cand_path] if cand_path.is_absolute() else [parent / cand_path]
        if not cand_path.is_absolute() and base is not None:
            probes.append(base / cand_path)
        for probe in probes:
            if probe.exists() and probe.is_file():
                found = probe
                break
            ps = str(probe)
            for form in ("NFC", "NFD"):
                alt = Path(unicodedata.normalize(form, ps))
                if alt.exists() and alt.is_file():
                    found = alt
                    break
            if found is not None:
                break
        if found is None or found.suffix.lower() not in AUDIO_EXTS:
            skipped += 1
            continue
        norm = normalize_track_path(found, base)
        if norm not in seen:
            seen.add(norm)
            tracks.append(norm)
    return tracks, skipped

def normalize_track_path(path: Path | str, music_dir: Path | None = None) -> str:
    resolved = Path(path).expanduser().resolve()
    if music_dir is not None:
        try:
            base = Path(music_dir).resolve()
            if resolved.is_relative_to(base): return str(resolved.relative_to(base))
        except (OSError, ValueError): pass
    return str(resolved)

def scan_folder_audio_files(folder: Path | str, music_dir: Path | None = None, recursive: bool = True,) -> list[str]:
    root_dir = Path(folder).expanduser().resolve()
    if not root_dir.exists() or not root_dir.is_dir(): raise FileNotFoundError(f"文件夹不存在: {folder}")
    found: list[Path] = []
    if recursive:
        for cur_root, dirs, files in os.walk(root_dir):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
            for fname in sorted(files, key=lambda s: s.lower()):
                if fname.startswith(".") or fname.startswith("._"): continue
                p = Path(cur_root) / fname
                if p.suffix.lower() in AUDIO_EXTS and p.is_file(): found.append(p)
    else:
        for p in sorted(root_dir.iterdir(), key=lambda x: x.name.lower()):
            if p.name.startswith(".") or p.name.startswith("._"): continue
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS: found.append(p)
    return [normalize_track_path(p, music_dir) for p in found]

def _extract_fplite_track_key(line: str) -> str | None:
    s = line.strip()
    if not s: return None
    m = re.search(r"mac-volume://[^/]+/(.+)", s)
    if m:
        raw_path = unquote(m.group(1)).strip()
        return raw_path
    if s.startswith("file://"):
        raw_path = unquote(s[len("file://") :]).strip()
        return raw_path
    if "/" in s or "\\" in s: return unquote(s.replace("\\", "/")).strip()
    return None

class PlaylistStore:

    def __init__(self, music_dir: Path, storage_path: Path = DEFAULT_PLAYLISTS_PATH, foobar_dir: Path = DEFAULT_FOOBAR_PLAYLISTS_DIR,) -> None:
        self.music_dir = Path(music_dir)
        self.storage_path = Path(storage_path)
        self.foobar_dir = Path(foobar_dir)
        self._lock = threading.Lock()
        self._playlists: list[dict[str, Any]] = []
        self._favorites: list[str] = []
        self._recent: list[str] = []
        if self.storage_path.exists(): self._load()
        elif self.foobar_dir.exists() and self.music_dir.exists():
            try:
                self.import_from_foobar(self.foobar_dir)
            except Exception: self._playlists = []

    def _load(self) -> None:
        with self._lock:
            if not self.storage_path.exists():
                self._playlists = []
                self._favorites = []
                self._recent = []
                return
            try:
                data = json.loads(self.storage_path.read_text(encoding="utf-8"))
                pls = data.get("playlists") if isinstance(data, dict) else data
                self._playlists = pls if isinstance(pls, list) else []
                if isinstance(data, dict):
                    favs = data.get("favorites")
                    rec = data.get("recent")
                    self._favorites = [str(f) for f in favs if f] if isinstance(favs, list) else []
                    self._recent = [str(f) for f in rec if f] if isinstance(rec, list) else []
                else:
                    self._favorites = []
                    self._recent = []
            except (OSError, json.JSONDecodeError):
                bak = self.storage_path.with_suffix(".json.bak")
                recovered = False
                if bak.exists():
                    try:
                        data = json.loads(bak.read_text(encoding="utf-8"))
                        pls = data.get("playlists") if isinstance(data, dict) else data
                        self._playlists = pls if isinstance(pls, list) else []
                        if isinstance(data, dict):
                            favs = data.get("favorites")
                            rec = data.get("recent")
                            self._favorites = [str(f) for f in favs if f] if isinstance(favs, list) else []
                            self._recent = [str(f) for f in rec if f] if isinstance(rec, list) else []
                        else:
                            self._favorites = []
                            self._recent = []
                        recovered = True
                    except (OSError, json.JSONDecodeError): pass
                if not recovered:
                    self._playlists = []
                    self._favorites = []
                    self._recent = []

    def _save_locked(self) -> None:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "playlists": self._playlists, "favorites": self._favorites, "recent": self._recent}
        if self.storage_path.exists():
            try: shutil.copy2(self.storage_path, self.storage_path.with_suffix(".json.bak"))
            except OSError: pass
        atomic_write_json(self.storage_path, payload)

    def _build_music_lookup(self) -> tuple[dict[str, str], dict[str, str]]:
        by_rel: dict[str, str] = {}
        by_name: dict[str, str] = {}
        if not self.music_dir.exists(): return by_rel, by_name
        base = self.music_dir.resolve()
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
            for fname in files:
                if fname.startswith("._") or fname.startswith("."): continue
                p = Path(root) / fname
                if p.suffix.lower() not in AUDIO_EXTS: continue
                rel = str(p.relative_to(base))
                by_rel[_nfc(rel)] = rel
                name_key = _nfc(fname)
                if name_key not in by_name: by_name[name_key] = rel
        return by_rel, by_name

    def _match_track(self, raw_path: str, by_rel: dict[str, str], by_name: dict[str, str],) -> str | None:
        cleaned = raw_path.strip().replace("\\", "/")
        if not cleaned: return None
        music_dir_str = str(self.music_dir.resolve()).rstrip("/") + "/"
        if cleaned.startswith(music_dir_str):
            rel_cand = _nfc(cleaned[len(music_dir_str) :])
            if rel_cand in by_rel: return by_rel[rel_cand]
        music_folder_name = self.music_dir.name
        prefix = f"{music_folder_name}/"
        if cleaned.startswith(prefix):
            rel_cand = _nfc(cleaned[len(prefix) :])
            if rel_cand in by_rel: return by_rel[rel_cand]
        nfc_full = _nfc(cleaned)
        if nfc_full in by_rel: return by_rel[nfc_full]
        marker = f"/{music_folder_name}/"
        if marker in cleaned:
            tail = _nfc(cleaned.split(marker, 1)[1])
            if tail in by_rel: return by_rel[tail]
        fname = _nfc(cleaned.rsplit("/", 1)[-1])
        return by_name.get(fname)

    def import_from_foobar(self, foobar_dir: Path | str | None = None) -> dict[str, Any]:
        fb_dir = Path(foobar_dir) if foobar_dir else self.foobar_dir
        index_path = fb_dir / "index.txt"
        if not index_path.exists(): raise FileNotFoundError(f"未找到 foobar2000 播放列表索引: {index_path}")
        by_rel, by_name = self._build_music_lookup()
        lines = index_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        imported_items: list[dict[str, Any]] = []
        now = _now_iso()
        with self._lock:
            existing_by_id = {str(p.get("id")): p for p in self._playlists}
            for line in lines:
                line = line.strip()
                if not line or ":" not in line: continue
                guid, name = line.split(":", 1)
                guid = guid.strip()
                name = name.strip() or f"Playlist {guid[:8]}"
                fplite_path = fb_dir / f"playlist-{guid}.fplite"
                if not fplite_path.exists(): continue
                raw_text = fplite_path.read_text(encoding="utf-8-sig", errors="ignore")
                matched_tracks: list[str] = []
                unmatched = 0
                seen: set[str] = set()
                for raw_line in raw_text.splitlines():
                    key = _extract_fplite_track_key(raw_line)
                    if not key: continue
                    rel = self._match_track(key, by_rel, by_name)
                    if rel:
                        if rel not in seen:
                            seen.add(rel)
                            matched_tracks.append(rel)
                    else: unmatched += 1
                if not matched_tracks: continue
                pid = f"fb_{guid}"
                pl_obj: dict[str, Any] = {"id": pid, "name": name, "source": "foobar2000", "tracks": matched_tracks, "updated_at": now,}
                if pid in existing_by_id:
                    idx = self._playlists.index(existing_by_id[pid])
                    self._playlists[idx] = pl_obj
                else: self._playlists.append(pl_obj)
                existing_by_id[pid] = pl_obj
                imported_items.append({"id": pid, "name": name, "track_count": len(matched_tracks), "unmatched": unmatched,})
            self._save_locked()
        return {"imported": len(imported_items), "playlists": imported_items}

    def list_playlists(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "id": str(p.get("id") or ""),
                    "name": str(p.get("name") or ""),
                    "track_count": len(p.get("tracks") or []),
                    "source": str(p.get("source") or "local"),
                    "updated_at": p.get("updated_at"),
                }
                for p in self._playlists
            ]

    def get_playlist(self, playlist_id: str) -> dict[str, Any] | None:
        with self._lock:
            for p in self._playlists:
                if str(p.get("id")) == str(playlist_id):
                    return {
                        "id": str(p.get("id")),
                        "name": str(p.get("name") or ""),
                        "source": str(p.get("source") or "local"),
                        "tracks": list(p.get("tracks") or []),
                        "updated_at": p.get("updated_at"),
                    }
            return None

    def export_m3u8(self, playlist_id: str) -> tuple[str, str]:
        """Return (name, m3u8_content) for the given playlist; raises FileNotFoundError if absent."""
        with self._lock:
            for p in self._playlists:
                if str(p.get("id")) == str(playlist_id):
                    name = str(p.get("name") or "")
                    tracks = list(p.get("tracks") or [])
                    return name, "#EXTM3U\n" + "\n".join(str(t) for t in tracks) + ("\n" if tracks else "")
        raise FileNotFoundError(f"歌单不存在: {playlist_id}")

    def create_playlist(self, name: str, tracks: list[str] | None = None, source: str = "local") -> dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name: raise ValueError("歌单名称不能为空")
        dedup: list[str] = []
        seen: set[str] = set()
        for f in tracks or []:
            fs = str(f or "").strip()
            if fs and fs not in seen:
                seen.add(fs)
                dedup.append(fs)
        pl_obj = {"id": f"pl_{uuid.uuid4().hex[:12]}", "name": clean_name, "source": str(source or "local").strip() or "local", "tracks": dedup, "updated_at": _now_iso(),}
        with self._lock:
            self._playlists.append(pl_obj)
            self._save_locked()
        return {"id": pl_obj["id"], "name": pl_obj["name"], "source": pl_obj["source"], "track_count": len(dedup), "tracks": list(dedup), "updated_at": pl_obj["updated_at"],}

    def rename_playlist(self, playlist_id: str, name: str) -> dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name: raise ValueError("歌单名称不能为空")
        with self._lock:
            for p in self._playlists:
                if str(p.get("id")) == str(playlist_id):
                    p["name"] = clean_name
                    p["updated_at"] = _now_iso()
                    self._save_locked()
                    return {"id": p["id"], "name": p["name"], "source": p.get("source", "local"), "track_count": len(p.get("tracks") or []), "updated_at": p["updated_at"],}
        raise FileNotFoundError(f"歌单不存在: {playlist_id}")

    def delete_playlist(self, playlist_id: str) -> bool:
        with self._lock:
            for idx, p in enumerate(self._playlists):
                if str(p.get("id")) == str(playlist_id):
                    self._playlists.pop(idx)
                    self._save_locked()
                    return True
        raise FileNotFoundError(f"歌单不存在: {playlist_id}")

    def add_tracks(self, playlist_id: str, files: list[str]) -> dict[str, Any]:
        with self._lock:
            for p in self._playlists:
                if str(p.get("id")) == str(playlist_id):
                    tracks: list[str] = list(p.get("tracks") or [])
                    seen = set(tracks)
                    added = 0
                    for f in files:
                        fs = str(f or "").strip()
                        if fs and fs not in seen:
                            seen.add(fs)
                            tracks.append(fs)
                            added += 1
                    p["tracks"] = tracks
                    p["updated_at"] = _now_iso()
                    self._save_locked()
                    return {"id": p["id"], "name": p["name"], "added": added, "track_count": len(tracks), "updated_at": p["updated_at"],}
        raise FileNotFoundError(f"歌单不存在: {playlist_id}")

    def set_tracks(self, playlist_id: str, files: list[str]) -> dict[str, Any]:
        dedup: list[str] = []
        seen: set[str] = set()
        for f in files:
            fs = str(f or "").strip()
            if fs and fs not in seen:
                seen.add(fs)
                dedup.append(fs)
        with self._lock:
            for p in self._playlists:
                if str(p.get("id")) == str(playlist_id):
                    p["tracks"] = dedup
                    p["updated_at"] = _now_iso()
                    self._save_locked()
                    return {"id": p["id"], "name": p["name"], "track_count": len(dedup), "updated_at": p["updated_at"]}
        raise FileNotFoundError(f"歌单不存在: {playlist_id}")

    def remove_tracks(self, playlist_id: str, files: list[str] | None = None, indices: list[int] | None = None,) -> dict[str, Any]:
        file_set = {str(f) for f in (files or []) if f}
        idx_set = {int(i) for i in (indices or []) if isinstance(i, int) or str(i).isdigit()}
        with self._lock:
            for p in self._playlists:
                if str(p.get("id")) == str(playlist_id):
                    old_tracks: list[str] = list(p.get("tracks") or [])
                    new_tracks = [t for i, t in enumerate(old_tracks) if i not in idx_set and t not in file_set]
                    removed = len(old_tracks) - len(new_tracks)
                    p["tracks"] = new_tracks
                    p["updated_at"] = _now_iso()
                    self._save_locked()
                    return {"id": p["id"], "name": p["name"], "removed": removed, "track_count": len(new_tracks), "updated_at": p["updated_at"],}
        raise FileNotFoundError(f"歌单不存在: {playlist_id}")

    def reorder_tracks(self, playlist_id: str, from_index: int, to_index: int) -> dict[str, Any]:
        with self._lock:
            for p in self._playlists:
                if str(p.get("id")) == str(playlist_id):
                    tracks = list(p.get("tracks") or [])
                    if not (0 <= from_index < len(tracks) and 0 <= to_index < len(tracks)): raise ValueError(f"歌单索引越界: {from_index} -> {to_index}")
                    if from_index != to_index:
                        tracks.insert(to_index, tracks.pop(from_index))
                        p["tracks"] = tracks
                        p["updated_at"] = _now_iso()
                        self._save_locked()
                    return {"id": p["id"], "name": p["name"], "track_count": len(tracks), "updated_at": p["updated_at"]}
        raise FileNotFoundError(f"歌单不存在: {playlist_id}")

    def reorder_playlists(self, from_index: int, to_index: int) -> list[dict[str, Any]]:
        with self._lock:
            n = len(self._playlists)
            if not (0 <= from_index < n and 0 <= to_index < n):
                raise ValueError(f"歌单列表索引越界: {from_index} -> {to_index}")
            if from_index != to_index:
                self._playlists.insert(to_index, self._playlists.pop(from_index))
                self._save_locked()
            return [
                {
                    "id": str(p.get("id") or ""),
                    "name": str(p.get("name") or ""),
                    "track_count": len(p.get("tracks") or []),
                    "source": str(p.get("source") or "local"),
                    "updated_at": p.get("updated_at"),
                }
                for p in self._playlists
            ]

    def prune_missing_tracks(self, playlist_id: str) -> dict[str, Any]:
        if not is_music_volume_available(self.music_dir):
            raise FileNotFoundError(f"曲库目录未挂载: {self.music_dir}")
        with self._lock:
            for p in self._playlists:
                if str(p.get("id")) == str(playlist_id):
                    old_tracks: list[str] = list(p.get("tracks") or [])
                    kept = [t for t in old_tracks if _track_exists_on_disk(t, self.music_dir)]
                    removed = len(old_tracks) - len(kept)
                    if removed > 0:
                        p["tracks"] = kept
                        p["updated_at"] = _now_iso()
                        self._save_locked()
                    return {"id": p["id"], "name": p["name"], "removed": removed, "track_count": len(kept)}
        raise FileNotFoundError(f"歌单不存在: {playlist_id}")

    def sync_with_library(self, playlist_id: str) -> dict[str, Any]:
        """Prune missing tracks and append audio files from ``music_dir/单曲`` (or ``music_dir`` if absent) not yet present."""
        if not is_music_volume_available(self.music_dir):
            raise FileNotFoundError(f"曲库目录未挂载: {self.music_dir}")
        singles_dir = self.music_dir / "单曲"
        scan_root = singles_dir if singles_dir.is_dir() else self.music_dir
        disk_files = scan_folder_audio_files(scan_root, music_dir=self.music_dir, recursive=True)
        with self._lock:
            for p in self._playlists:
                if str(p.get("id")) == str(playlist_id):
                    old_tracks: list[str] = list(p.get("tracks") or [])
                    kept = [t for t in old_tracks if _track_exists_on_disk(t, self.music_dir)]
                    removed = len(old_tracks) - len(kept)
                    seen_nfc = {_nfc(t) for t in kept}
                    added = 0
                    for f in disk_files:
                        nf = _nfc(f)
                        if nf not in seen_nfc:
                            seen_nfc.add(nf)
                            kept.append(f)
                            added += 1
                    if removed > 0 or added > 0:
                        p["tracks"] = kept
                        p["updated_at"] = _now_iso()
                        self._save_locked()
                    return {"id": p["id"], "name": p["name"], "added": added, "removed": removed, "track_count": len(kept)}
        raise FileNotFoundError(f"歌单不存在: {playlist_id}")

    def list_favorites(self) -> list[str]:
        with self._lock: return list(self._favorites)

    def toggle_favorite(self, file: str) -> tuple[bool, list[str]]:
        fs = str(file or "").strip()
        if not fs: raise ValueError("缺少文件路径")
        nfs = _nfc(fs)
        with self._lock:
            match = next((x for x in self._favorites if _nfc(x) == nfs), None)
            if match is not None:
                self._favorites.remove(match)
                favorited = False
            else:
                self._favorites.insert(0, fs)
                favorited = True
            self._save_locked()
            return favorited, list(self._favorites)

    def list_recent(self) -> list[str]:
        with self._lock: return list(self._recent)

    def record_recent(self, file: str, max_items: int = 100) -> list[str]:
        fs = str(file or "").strip()
        if not fs: return self.list_recent()
        nfs = _nfc(fs)
        with self._lock:
            self._recent = [x for x in self._recent if _nfc(x) != nfs]
            self._recent.insert(0, fs)
            if len(self._recent) > max_items: self._recent = self._recent[:max_items]
            self._save_locked()
            return list(self._recent)

    def clear_recent(self) -> None:
        with self._lock:
            self._recent.clear()
            self._save_locked()
