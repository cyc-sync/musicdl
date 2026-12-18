"""Lightweight local Web player & management console for musicdl_tool."""

from __future__ import annotations

import json
import mimetypes
import os
import queue
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from collections import OrderedDict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .analytics import AnalyticsStore
from .client import MusicDLClient, PROJECT_ROOT, _sanitize_filename
from .download_queue import DownloadQueueManager
from .dsp import EQ_BANDS, EQ_PRESETS, compute_replaygain_ebur128, write_replaygain_tags
from .fake_lossless import DEFAULT_MUSIC_DIR
from .library_db import LibraryIndex
from .lossless_check import check_lossless
from .lyrics import get_lyrics as fetch_track_lyrics, set_lrc_offset
from .macos_media import MacOSMediaController
from .player import (AudioPlayer, extract_cover, extract_lyrics, list_output_devices, transcode_wav_stream,)
from .playlist_import import fetch_online_playlist, match_playlist_against_library
from .playlists import PlaylistStore, normalize_track_path, scan_folder_audio_files
from .postprocess import postprocess_track
from .source_health import LOSSLESS_EXTS as _SH_LOSSLESS_EXTS, SourceHealthTracker
from .watcher import _is_foobar_running
from .pymusicdl_client import PyMusicDLClient
from .tags import (ALLOWED_TAG_KEYS, AUDIO_EXTS, batch_update_tags, detect_issues, list_tag_backups, read_tags, rollback_tag_backup, scan_library, write_tags,)

_AUDIO_MIME_MAP = {
    ".flac": "audio/flac",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".alac": "audio/mp4",
    ".ape": "application/octet-stream",
    ".dsf": "audio/wav",
}

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 18765
DEFAULT_MANIFEST_PATH = PROJECT_ROOT / "data" / "tags_manifest.json"
UI_HTML_PATH = Path(__file__).with_name("web_ui.html")
UI_STATE_PATH = PROJECT_ROOT / "data" / "ui_state.json"

def _load_ui_state() -> dict[str, Any]:
    try:
        if UI_STATE_PATH.exists():
            return json.loads(UI_STATE_PATH.read_text(encoding="utf-8"))
    except Exception: pass
    return {}

_MAX_CACHE_SIZE = 200
_SEARCH_CACHE: OrderedDict[str, dict[str, Any]] = OrderedDict()
_SEARCH_CACHE_LOCK = threading.Lock()
_MANIFEST_LOCK = threading.Lock()
_EXT_META_CACHE: dict[tuple[str, float, int], dict[str, Any]] = {}
_EXT_META_LOCK = threading.Lock()

def _detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return str(s.getsockname()[0])
    except Exception: return "127.0.0.1"

_REMOTE_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>MusicDL Remote</title>
<style>
  *{box-sizing:border-box}body{margin:0;background:#0e1015;color:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;padding:20px}
  .card{width:100%;max-width:360px;background:#171a24;border:1px solid rgba(255,255,255,.1);border-radius:18px;padding:22px;text-align:center}
  h1{font-size:1rem;margin:0 0 14px;color:#a5b4fc}
  .title{font-size:1.1rem;font-weight:700;margin:10px 0 4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .sub{font-size:.84rem;color:#9ca3af;margin-bottom:18px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .controls{display:flex;align-items:center;justify-content:center;gap:14px;margin-bottom:16px}
  button{background:#262b3b;color:#fff;border:1px solid rgba(255,255,255,.12);border-radius:999px;padding:12px 18px;font-size:1rem;cursor:pointer}
  button.primary{background:#6366f1;border-color:#6366f1;padding:14px 24px}
  input[type=range]{width:100%}
  input[type=text]{width:100%;padding:10px 12px;border-radius:10px;border:1px solid rgba(255,255,255,.15);background:#0e1015;color:#fff;text-align:center;font-size:1.2rem;letter-spacing:4px;margin-bottom:10px}
  .err{color:#f87171;font-size:.8rem;min-height:18px;margin-top:6px}
</style>
</head>
<body>
<div class="card" id="pinBox">
  <h1>MusicDL 手机遥控器</h1>
  <input id="pinInput" type="text" inputmode="numeric" maxlength="6" placeholder="输入 6 位 PIN">
  <button class="primary" style="width:100%" onclick="savePin()">连接</button>
  <div class="err" id="pinErr"></div>
</div>
<div class="card" id="ctrlBox" style="display:none">
  <h1>MusicDL Remote</h1>
  <div class="title" id="rTitle">未在播放</div>
  <div class="sub" id="rSub">--</div>
  <div class="controls">
    <button onclick="sendCmd('prev')">⏮</button>
    <button class="primary" id="rPlayBtn" onclick="sendCmd('play_pause')">▶</button>
    <button onclick="sendCmd('next')">⏭</button>
  </div>
  <div style="text-align:left;font-size:.75rem;color:#9ca3af;margin-bottom:4px">音量</div>
  <input id="rVol" type="range" min="0" max="1" step="0.02" onchange="sendCmd('volume',parseFloat(this.value))">
  <div class="err" id="ctrlErr"></div>
</div>
<script>
let pin = sessionStorage.getItem('musicdl_remote_pin') || '';
function savePin(){
  pin = document.getElementById('pinInput').value.trim();
  if(!pin) return;
  sessionStorage.setItem('musicdl_remote_pin', pin);
  sendCmd('state');
}
async function sendCmd(action, value){
  try{
    const r = await fetch('/api/remote/cmd',{
      method:'POST',
      headers:{'Content-Type':'application/json','X-Remote-Pin':pin},
      body:JSON.stringify({action, value})
    });
    if(r.status===401){
      document.getElementById('pinBox').style.display='block';
      document.getElementById('ctrlBox').style.display='none';
      document.getElementById('pinErr').textContent='PIN 码不正确';
      return;
    }
    const d = await r.json();
    document.getElementById('pinBox').style.display='none';
    document.getElementById('ctrlBox').style.display='block';
    document.getElementById('ctrlErr').textContent='';
    const st = d.state || {};
    const t = st.track || {};
    document.getElementById('rTitle').textContent = t.title || st.current_file || '未在播放';
    document.getElementById('rSub').textContent = t.artist || (st.status==='playing'?'播放中':'已暂停');
    document.getElementById('rPlayBtn').textContent = st.status==='playing'?'⏸':'▶';
    if(st.volume!=null) document.getElementById('rVol').value = st.volume;
  }catch(e){
    document.getElementById('ctrlErr').textContent='连接失败';
  }
}
if(pin) sendCmd('state');
setInterval(()=>{ if(document.getElementById('ctrlBox').style.display==='block') sendCmd('state'); }, 2500);
</script>
</body>
</html>"""

def _cache_put(entry: dict[str, Any]) -> str:
    cid = uuid.uuid4().hex[:16]
    with _SEARCH_CACHE_LOCK:
        _SEARCH_CACHE[cid] = entry
        while len(_SEARCH_CACHE) > _MAX_CACHE_SIZE:
            _SEARCH_CACHE.popitem(last=False)
    return cid

def _cache_get(cid: str) -> dict[str, Any] | None:
    with _SEARCH_CACHE_LOCK: return _SEARCH_CACHE.get(cid)

def _resolve_in_music_dir(rel_or_abs_path: str, music_dir: Path) -> Path:
    if not rel_or_abs_path or not isinstance(rel_or_abs_path, str): raise ValueError("缺少有效的文件路径")
    base = music_dir.resolve()
    raw = Path(rel_or_abs_path)
    if raw.is_absolute():
        resolved = raw.resolve()
        if not resolved.exists() or not resolved.is_file(): raise FileNotFoundError(f"文件不存在: {rel_or_abs_path}")
        try:
            in_base = resolved.is_relative_to(base)
        except AttributeError: in_base = str(base) in str(resolved)
        if not in_base and resolved.suffix.lower() not in AUDIO_EXTS: raise ValueError(f"不支持的音频文件格式: {resolved.suffix}")
        return resolved
    resolved = (base / raw).resolve()
    try:
        if not resolved.is_relative_to(base): raise ValueError("文件路径超出音乐目录范围")
    except AttributeError:
        if str(base) not in str(resolved): raise ValueError("文件路径超出音乐目录范围")
    if not resolved.exists() or not resolved.is_file(): raise FileNotFoundError(f"文件不存在: {rel_or_abs_path}")
    return resolved

def _pick_folder_macos(prompt: str = "选择要导入为歌单的音乐文件夹") -> str | None:
    safe_prompt = prompt.replace('"', '\"')
    script = f'POSIX path of (choose folder with prompt "{safe_prompt}")'
    proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, check=False,)
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        if "-128" in stderr or "User canceled" in stderr: return None
        raise RuntimeError(stderr or "无法打开文件夹选择器")
    chosen = (proc.stdout or "").strip().rstrip("/")
    return chosen or None

def _pick_audio_files_macos(prompt: str = "选择要添加的音频文件（可单选或多选）") -> list[str] | None:
    safe_prompt = prompt.replace('"', '\"')
    script = (
        f'set chosenFiles to choose file with prompt "{safe_prompt}" with multiple selections allowed\n'
        'set outPaths to ""\n'
        'repeat with f in chosenFiles\n'
        '  set outPaths to outPaths & (POSIX path of f) & linefeed\n'
        'end repeat\n'
        'return outPaths'
    )
    proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, check=False,)
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        if "-128" in stderr or "User canceled" in stderr: return None
        raise RuntimeError(stderr or "无法打开文件选择器")
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    audio_paths = [p for p in lines if Path(p).suffix.lower() in AUDIO_EXTS]
    return audio_paths

def _read_external_track_meta(abs_path: Path) -> dict[str, Any]:
    try:
        st = abs_path.stat()
        cache_key = (str(abs_path), st.st_mtime, st.st_size)
    except OSError: cache_key = None
    if cache_key is not None:
        with _EXT_META_LOCK:
            cached = _EXT_META_CACHE.get(cache_key)
            if cached is not None: return dict(cached)
    try:
        item = read_tags(abs_path)
        item["issues"] = detect_issues(item)
    except Exception:
        item = {
            "ext": abs_path.suffix.lower(),
            "title": abs_path.stem,
            "artist": "",
            "album": "",
            "sample_rate": 0,
            "bits_per_sample": 0,
            "bitrate": 0,
            "duration": 0,
            "issues": [],
        }
    item["file"] = str(abs_path)
    if cache_key is not None:
        with _EXT_META_LOCK:
            if len(_EXT_META_CACHE) > 4000: _EXT_META_CACHE.clear()
            _EXT_META_CACHE[cache_key] = dict(item)
    return item

def _is_foobar_installed() -> bool:
    return Path("/Applications/foobar2000.app").exists()

def _load_manifest(manifest_path: Path) -> dict[str, Any] | None:
    with _MANIFEST_LOCK:
        if not manifest_path.exists(): return None
        try:
            return json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError): return None

def _save_manifest(manifest_path: Path, data: dict[str, Any]) -> None:
    with _MANIFEST_LOCK:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = manifest_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, manifest_path)

def _ensure_manifest(music_dir: Path, manifest_path: Path, force_rescan: bool = False) -> dict[str, Any]:
    if not force_rescan:
        cached = _load_manifest(manifest_path)
        if cached is not None: return cached
    if not music_dir.exists():
        return {"music_dir": str(music_dir), "scanned_at": None, "total_tracks": 0, "flagged_tracks": 0, "ext_counts": {}, "issue_counts": {}, "tracks": [],}
    with _MANIFEST_LOCK: return scan_library(music_dir, manifest_path)

def _to_safe_candidate(cid: str, engine: str, song: dict[str, Any], score: float) -> dict[str, Any]:
    info = song.get("inspect") if isinstance(song.get("inspect"), dict) else {}
    ext = song.get("ext") or info.get("format") or ""
    if ext and not str(ext).startswith("."): ext = f".{str(ext).lower()}"
    quality_tier = int(song.get("quality_tier") or 0)
    if not quality_tier and str(ext).lower() in {".flac", ".wav", ".alac", ".ape", ".dsf"}: quality_tier = 3
    elif not quality_tier and str(ext).lower() in {".ogg", ".m4a", ".aac", ".opus"}: quality_tier = 2
    bitrate_raw = song.get("bitrate_kbps") or song.get("bitrate") or info.get("bitrate") or 0
    try:
        bitrate_kbps = float(bitrate_raw) if bitrate_raw not in (None, "") else 0.0
    except (TypeError, ValueError): bitrate_kbps = 0.0
    size_raw = song.get("size_mb") or 0
    try:
        size_mb = float(size_raw) if size_raw not in (None, "") else 0.0
    except (TypeError, ValueError): size_mb = 0.0
    duration_raw = song.get("duration") or 0
    try:
        duration = float(duration_raw) if duration_raw not in (None, "") else 0.0
    except (TypeError, ValueError): duration = 0.0
    return {
        "candidate_id": cid,
        "engine": engine,
        "source": str(song.get("source") or ""),
        "name": str(song.get("name") or ""),
        "artist": str(song.get("artist") or ""),
        "album": str(song.get("album") or ""),
        "duration": duration,
        "ext": str(ext).lower(),
        "size_mb": round(size_mb, 2),
        "bitrate_kbps": round(bitrate_kbps, 1),
        "quality_tier": quality_tier,
        "preview_only": bool(song.get("preview_only", False)),
        "cover": str(song.get("cover") or ""),
        "match_score": round(float(score), 2),
    }

def _recompute_manifest_counts(manifest: dict[str, Any]) -> None:
    tracks = manifest.get("tracks") or []
    ext_counts: dict[str, int] = {}
    issue_counts: dict[str, int] = {}
    flagged = 0
    for item in tracks:
        ext = str(item.get("ext") or "").lower()
        if ext: ext_counts[ext] = ext_counts.get(ext, 0) + 1
        issues = item.get("issues") or []
        if issues:
            flagged += 1
            for iss in issues: issue_counts[iss] = issue_counts.get(iss, 0) + 1
    manifest["total_tracks"] = len(tracks)
    manifest["flagged_tracks"] = flagged
    manifest["ext_counts"] = ext_counts
    manifest["issue_counts"] = issue_counts

class _WebAppState:
    def __init__(
        self,
        music_dir: Path,
        manifest_path: Path = DEFAULT_MANIFEST_PATH,
        download_db_path: Path | None = None,
        library_db_path: Path | None = None,
        analytics_db_path: Path | None = None,
        enable_media_controller: bool = True,
    ) -> None:
        self.music_dir = music_dir
        self.manifest_path = manifest_path
        self.server_port = DEFAULT_PORT
        self.remote_pin = f"{secrets.randbelow(1000000):06d}"
        self._shutdown_event = threading.Event()
        self._sse_lock = threading.Lock()
        self._sse_queues: list[queue.Queue[str]] = []
        self.menubar: Any = None
        self.library = LibraryIndex(music_dir=music_dir, db_path=library_db_path, manifest_path=manifest_path,)
        self.analytics = AnalyticsStore(db_path=analytics_db_path)
        self.source_health = SourceHealthTracker()
        self.player = AudioPlayer(music_dir=music_dir)
        self.playlists = PlaylistStore(music_dir=music_dir)
        self.downloads = DownloadQueueManager(music_dir=music_dir, db_path=download_db_path, on_complete=self._on_download_complete,)
        self._last_recent_file: str | None = None
        self._active_play_file: str | None = None
        self._active_play_meta: dict[str, Any] = {}
        self._active_play_started: float = 0.0
        self._active_play_dur: float = 0.0
        self._quality_lock = threading.Lock()
        self._quality_batch: dict[str, Any] = {"running": False, "done": 0, "total": 0, "current": "", "error": None,}
        self.player.add_listener(self._on_player_event)
        self.media_controller: MacOSMediaController | None = None
        if enable_media_controller:
            self.media_controller = MacOSMediaController(self.player)
            self.player.add_listener(self.media_controller.on_player_event)

    def _broadcast_sse(self, event_type: str, payload: dict[str, Any]) -> None:
        msg = json.dumps({"event": event_type, "state": payload}, ensure_ascii=False)
        with self._sse_lock:
            dead: list[queue.Queue[str]] = []
            for q in self._sse_queues:
                try:
                    q.put_nowait(msg)
                except queue.Full: dead.append(q)
            for q in dead:
                try:
                    self._sse_queues.remove(q)
                except ValueError: pass

    def _flush_active_play(self) -> None:
        if not self._active_play_file or self._active_play_started <= 0: return
        listened = max(0.0, time.time() - self._active_play_started)
        if listened >= 5.0:
            dur = max(0.0, self._active_play_dur)
            completed = (dur > 0 and listened >= max(30.0, dur * 0.75)) or listened >= 180.0
            skipped = (not completed) and (listened < min(20.0, dur * 0.25 if dur > 0 else 20.0))
            try:
                self.analytics.record_play(self._active_play_file, meta=self._active_play_meta, listened_sec=round(listened, 1), completed=completed, skipped=skipped,)
            except Exception: pass
        self._active_play_file = None
        self._active_play_meta = {}
        self._active_play_started = 0.0
        self._active_play_dur = 0.0

    def _on_player_event(self, event_type: str, snapshot: dict[str, Any]) -> None:
        cur = snapshot.get("current_file")
        status = snapshot.get("status")
        if event_type == "track_changed":
            if cur and cur != self._active_play_file:
                self._flush_active_play()
                self._active_play_file = str(cur)
                self._active_play_meta = dict(snapshot.get("track") or {})
                self._active_play_started = time.time()
                self._active_play_dur = float(snapshot.get("duration") or 0.0)
            if cur and cur != self._last_recent_file:
                self._last_recent_file = str(cur)
                try:
                    self.playlists.record_recent(str(cur))
                except Exception: pass
        elif event_type == "playback_ready":
            if cur == self._active_play_file: self._active_play_dur = float(snapshot.get("duration") or self._active_play_dur)
        elif event_type == "state_changed" and status == "stopped": self._flush_active_play()
        self._broadcast_sse(event_type, snapshot)

    def _on_download_complete(self, saved_path: Path, play_after: bool) -> tuple[str, bool, str]:
        summary = ""
        try:
            pp = postprocess_track(saved_path, library=self.library, check_quality=False)
            summary = str(pp.get("summary") or "")
        except Exception:
            try:
                self.library.upsert_track(saved_path)
            except Exception: pass
        try:
            _upsert_manifest_track(self, saved_path)
        except Exception: pass
        try:
            rel = str(saved_path.resolve().relative_to(self.music_dir.resolve()))
        except ValueError: rel = saved_path.name
        self._broadcast_sse("downloads_changed", {"ts": time.time(), "file": rel})
        played = False
        if play_after:
            self.player.play(rel)
            try:
                self.playlists.record_recent(rel)
            except Exception: pass
            played = True
        return rel, played, summary

    def shutdown(self) -> None:
        self._shutdown_event.set()
        self._flush_active_play()
        if self.menubar is not None:
            try:
                self.menubar.shutdown()
            except Exception: pass
        if self.media_controller is not None:
            try:
                self.media_controller.shutdown()
            except Exception: pass
        try:
            self.downloads.shutdown()
        except Exception: pass
        try:
            self.analytics.close()
        except Exception: pass
        try:
            self.library.close()
        except Exception: pass
        self.player.shutdown()

def _enrich_tracks(files: list[str], state: _WebAppState) -> list[dict[str, Any]]:
    by_file = state.library.get_tracks_map(files)
    result: list[dict[str, Any]] = []
    for rel in files:
        raw_p = Path(rel)
        if raw_p.is_absolute():
            if raw_p.exists() and raw_p.is_file(): result.append(_read_external_track_meta(raw_p.resolve()))
            else:
                result.append(
                    {
                        "file": rel,
                        "ext": raw_p.suffix.lower(),
                        "title": raw_p.stem,
                        "artist": "",
                        "album": "",
                        "sample_rate": 0,
                        "bits_per_sample": 0,
                        "bitrate": 0,
                        "duration": 0,
                        "issues": [],
                    }
                )
            continue
        meta = by_file.get(rel) or by_file.get(rel.rsplit("/", 1)[-1])
        if meta:
            item = dict(meta)
            item["file"] = rel
            result.append(item)
        else:
            p = state.music_dir / rel
            if p.exists() and p.is_file():
                ext_meta = _read_external_track_meta(p.resolve())
                ext_meta["file"] = rel
                result.append(ext_meta)
            else:
                result.append(
                    {
                        "file": rel,
                        "ext": p.suffix.lower(),
                        "title": p.stem,
                        "artist": "",
                        "album": "",
                        "sample_rate": 0,
                        "bits_per_sample": 0,
                        "bitrate": 0,
                        "duration": 0,
                        "issues": [],
                    }
                )
    return result

def _upsert_manifest_track(state: _WebAppState, resolved: Path, file_key: str | None = None,) -> dict[str, Any]:
    updated_item = read_tags(resolved)
    rel_name = str(resolved.resolve().relative_to(state.music_dir.resolve()))
    updated_item["file"] = rel_name
    updated_item["issues"] = detect_issues(updated_item)
    manifest = _load_manifest(state.manifest_path)
    if manifest is not None and isinstance(manifest.get("tracks"), list):
        match_keys = {rel_name, resolved.name}
        if file_key: match_keys.add(file_key)
        replaced = False
        for idx, existing in enumerate(manifest["tracks"]):
            if existing.get("file") in match_keys:
                manifest["tracks"][idx] = updated_item
                replaced = True
                break
        if not replaced: manifest["tracks"].append(updated_item)
        _recompute_manifest_counts(manifest)
        _save_manifest(state.manifest_path, manifest)
    return updated_item

def _make_handler(state: _WebAppState) -> type[BaseHTTPRequestHandler]:
    class MusicDLWebHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError): return

        def _send_bytes(self, raw: bytes, content_type: str, status: int = HTTPStatus.OK, cache_control: str = "no-store",) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", cache_control)
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError): return

        def _send_audio_file(self, resolved: Path) -> None:
            ext = resolved.suffix.lower()
            mime = _AUDIO_MIME_MAP.get(ext) or mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
            file_size = resolved.stat().st_size
            range_header = self.headers.get("Range")
            start = 0
            end = file_size - 1
            status = HTTPStatus.OK
            if range_header and file_size > 0:
                m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
                if m:
                    s_raw, e_raw = m.group(1), m.group(2)
                    if s_raw == "" and e_raw != "":
                        suffix_len = int(e_raw)
                        start = max(0, file_size - suffix_len)
                    else:
                        start = int(s_raw) if s_raw else 0
                        end = int(e_raw) if e_raw else file_size - 1
                    end = min(end, file_size - 1)
                    if start >= file_size or start > end:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.end_headers()
                        return
                    status = HTTPStatus.PARTIAL_CONTENT
            content_length = (end - start + 1) if file_size > 0 else 0
            try:
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(content_length))
                self.send_header("Cache-Control", "no-store")
                if status == HTTPStatus.PARTIAL_CONTENT: self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.end_headers()
                if content_length == 0: return
                with resolved.open("rb") as f:
                    f.seek(start)
                    remaining = content_length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk: break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError): return

        def _send_wav_stream(self, resolved: Path, target_rate: int | None, start_sec: float) -> None:
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                for chunk in transcode_wav_stream(resolved, target_rate=target_rate, start_sec=start_sec):
                    if chunk: self.wfile.write(chunk)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError): return
            except Exception: return

        def _send_html(self, path: Path) -> None:
            if not path.exists(): return self._send_json({"error": "UI 模板文件不存在"}, status=HTTPStatus.NOT_FOUND)
            raw = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length_str = self.headers.get("Content-Length", "0")
            try:
                length = int(length_str)
            except ValueError: raise ValueError("无效的 Content-Length")
            if length > 2 * 1024 * 1024: raise ValueError("请求体过大")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            if not raw: return {}
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict): raise ValueError("请求体必须为 JSON 对象")
            return data

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path == "/" or path == "/index.html":
                    self._send_html(UI_HTML_PATH)
                    return
                if path == "/remote":
                    raw = _REMOTE_HTML.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if path == "/api/events":
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    sub_q: queue.Queue[str] = queue.Queue(maxsize=32)
                    with state._sse_lock: state._sse_queues.append(sub_q)
                    try:
                        init_msg = json.dumps({"event": "state", "state": state.player.get_state()}, ensure_ascii=False)
                        self.wfile.write(f"data: {init_msg}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        last_ping = time.monotonic()
                        while not state._shutdown_event.is_set():
                            try:
                                msg = sub_q.get(timeout=0.5)
                                self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                                self.wfile.flush()
                            except queue.Empty:
                                if time.monotonic() - last_ping >= 15.0:
                                    self.wfile.write(b": ping\n\n")
                                    self.wfile.flush()
                                    last_ping = time.monotonic()
                    except (BrokenPipeError, ConnectionResetError, OSError): pass
                    finally:
                        with state._sse_lock:
                            try:
                                state._sse_queues.remove(sub_q)
                            except ValueError: pass
                    return
                if path == "/api/analytics/report":
                    try:
                        days = max(1, min(3650, int(qs.get("days", ["365"])[0] or 365)))
                    except ValueError: days = 365
                    return self._send_json(state.analytics.get_report(days=days))
                if path == "/api/discover/daily":
                    try:
                        limit = max(1, min(100, int(qs.get("limit", ["20"])[0] or 20)))
                    except ValueError: limit = 20
                    tracks = state.analytics.get_daily_recommendations(state.library, limit=limit)
                    return self._send_json({"tracks": tracks})
                if path == "/api/discover/radio":
                    seed = (qs.get("seed", [""])[0] or "").strip() or None
                    try:
                        limit = max(1, min(100, int(qs.get("limit", ["25"])[0] or 25)))
                    except ValueError: limit = 25
                    tracks = state.analytics.get_personal_radio(state.library, seed_file=seed, limit=limit)
                    return self._send_json({"tracks": tracks})
                if path == "/api/remote/info":
                    lan_ip = _detect_lan_ip()
                    self._send_json({"lan_ip": lan_ip, "port": state.server_port, "url": f"http://{lan_ip}:{state.server_port}/remote", "pin": state.remote_pin,})
                    return
                if path == "/api/status":
                    manifest = _load_manifest(state.manifest_path)
                    go_healthy = False
                    try:
                        go_healthy = MusicDLClient(timeout=1.5).health()
                    except Exception: go_healthy = False
                    lib_status = state.library.get_status()
                    self._send_json(
                        {
                            "music_dir": str(state.music_dir),
                            "music_dir_exists": state.music_dir.exists(),
                            "foobar_installed": _is_foobar_installed(),
                            "foobar_running": _is_foobar_running(),
                            "go_server_healthy": go_healthy,
                            "manifest_exists": lib_status["has_data"],
                            "total_tracks": lib_status["total_tracks"],
                            "flagged_tracks": lib_status["flagged_tracks"],
                            "scanned_at": lib_status["scanned_at"],
                        }
                    )
                    return
                if path == "/api/library":
                    q = (qs.get("q", [""])[0] or "").strip()
                    issue_only_raw = (qs.get("issue_only", ["0"])[0] or "0").lower()
                    issue_only = issue_only_raw in ("1", "true", "yes")
                    ext_filter = (qs.get("ext", [""])[0] or "").strip().lower()
                    issue_filter = (qs.get("issue", [""])[0] or "").strip()
                    genre_filter = (qs.get("genre", [""])[0] or "").strip()
                    year_filter = (qs.get("year", [""])[0] or "").strip()
                    verdict_filter = (qs.get("verdict", [""])[0] or "").strip()
                    try:
                        min_sr = max(int(qs.get("min_sr", ["0"])[0]), 0)
                    except ValueError: min_sr = 0
                    rescan_raw = (qs.get("rescan", ["0"])[0] or "0").lower()
                    force_rescan = rescan_raw in ("1", "true", "yes")
                    try:
                        limit = min(max(int(qs.get("limit", ["100"])[0]), 1), 2000)
                    except ValueError: limit = 100
                    try:
                        offset = max(int(qs.get("offset", ["0"])[0]), 0)
                    except ValueError: offset = 0
                    if force_rescan or not state.library.get_status()["has_data"]:
                        if state.music_dir.exists(): state.library.sync(force_full=force_rescan)
                    payload = state.library.query_tracks(
                        q=q,
                        issue_only=issue_only,
                        ext=ext_filter,
                        issue=issue_filter,
                        genre=genre_filter,
                        year=year_filter,
                        min_sample_rate=min_sr,
                        verdict=verdict_filter,
                        limit=limit,
                        offset=offset,
                    )
                    return self._send_json(payload)
                if path == "/api/library/facets":
                    if not state.library.get_status()["has_data"] and state.music_dir.exists(): state.library.sync(force_full=False)
                    return self._send_json(state.library.list_facets())
                if path == "/api/library/duplicates":
                    if not state.library.get_status()["has_data"] and state.music_dir.exists(): state.library.sync(force_full=False)
                    return self._send_json(state.library.find_duplicates())
                if path == "/api/tags/backups":
                    try:
                        limit = min(max(int(qs.get("limit", ["50"])[0]), 1), 200)
                    except ValueError: limit = 50
                    return self._send_json({"backups": list_tag_backups(limit=limit)})
                if path == "/api/sources/health": return self._send_json({"sources": state.source_health.summary()})
                if path == "/api/ui/state": return self._send_json(_load_ui_state())
                if path == "/api/library/albums":
                    q = (qs.get("q", [""])[0] or "").strip()
                    sort_by = (qs.get("sort", ["name"])[0] or "name").strip()
                    albums = state.library.list_albums(q=q, sort=sort_by)
                    return self._send_json({"albums": albums, "total": len(albums)})
                if path == "/api/library/album":
                    album_name = (qs.get("name", [""])[0] or "").strip()
                    artist_name = (qs.get("artist", [""])[0] or "").strip() or None
                    tracks = state.library.get_album_tracks(album_name, artist=artist_name)
                    return self._send_json({"album": album_name, "artist": artist_name, "tracks": tracks})
                if path == "/api/library/artists":
                    q = (qs.get("q", [""])[0] or "").strip()
                    artists = state.library.list_artists(q=q)
                    return self._send_json({"artists": artists, "total": len(artists)})
                if path == "/api/library/artist":
                    artist_name = (qs.get("name", [""])[0] or "").strip()
                    detail = state.library.get_artist_detail(artist_name)
                    return self._send_json(detail)
                if path == "/api/download/status":
                    job_id = (qs.get("job_id", [""])[0] or "").strip()
                    job = state.downloads.get_job(job_id)
                    if job is None: return self._send_json({"error": "下载任务不存在或已过期"}, status=HTTPStatus.NOT_FOUND)
                    return self._send_json(job)
                if path == "/api/downloads":
                    try:
                        limit = min(max(int(qs.get("limit", ["100"])[0] or 100), 1), 500)
                    except (TypeError, ValueError): limit = 100
                    return self._send_json({"jobs": state.downloads.list_jobs(limit=limit), "counts": state.downloads.counts(),})
                if path == "/api/player/state": return self._send_json(state.player.get_state())
                if path == "/api/player/saved": return self._send_json(state.player.load_playback_state() or {})
                if path == "/api/player/eq-presets": return self._send_json({"bands": list(EQ_BANDS), "presets": EQ_PRESETS})
                if path == "/api/playlists/smart": return self._send_json({"playlists": state.library.list_smart_playlists()})
                if path == "/api/playlists/smart/get":
                    sid = (qs.get("id", [""])[0] or "").strip()
                    tracks = state.library.get_smart_playlist_tracks(sid)
                    defs = {d[0]: (d[1], d[2]) for d in state.library._smart_playlist_defs()}
                    if sid not in defs: return self._send_json({"error": "智能歌单不存在"}, status=HTTPStatus.NOT_FOUND)
                    name, desc = defs[sid]
                    return self._send_json({"id": sid, "name": name, "description": desc, "track_count": len(tracks), "tracks": tracks,})
                if path == "/api/quality/summary":
                    summary = state.library.get_quality_summary()
                    with state._quality_lock: summary["batch"] = dict(state._quality_batch)
                    return self._send_json(summary)
                if path == "/api/quality/batch/status":
                    with state._quality_lock: self._send_json(dict(state._quality_batch))
                    return
                if path == "/api/player/devices":
                    devices = list_output_devices()
                    return self._send_json({"devices": devices})
                if path == "/api/playlists": return self._send_json({"playlists": state.playlists.list_playlists()})
                if path == "/api/playlists/get":
                    pid = (qs.get("id", [""])[0] or "").strip()
                    pl = state.playlists.get_playlist(pid)
                    if pl is None: return self._send_json({"error": "歌单不存在"}, status=HTTPStatus.NOT_FOUND)
                    tracks = _enrich_tracks(pl["tracks"], state)
                    self._send_json({"id": pl["id"], "name": pl["name"], "source": pl["source"], "updated_at": pl["updated_at"], "track_count": len(tracks), "tracks": tracks,})
                    return
                if path == "/api/cover":
                    file_key = (qs.get("file", [""])[0] or "").strip()
                    resolved = _resolve_in_music_dir(file_key, state.music_dir)
                    cover = extract_cover(resolved)
                    if cover is None: return self._send_json({"error": "无封面"}, status=HTTPStatus.NOT_FOUND)
                    data, mime = cover
                    self._send_bytes(data, mime, cache_control="public, max-age=3600")
                    return
                if path == "/api/lyrics":
                    file_key = (qs.get("file", [""])[0] or "").strip()
                    fetch_raw = (qs.get("fetch", ["1"])[0] or "1").lower()
                    force_raw = (qs.get("force", ["0"])[0] or "0").lower()
                    resolved = _resolve_in_music_dir(file_key, state.music_dir)
                    res = fetch_track_lyrics(resolved, fetch_online=fetch_raw in ("1", "true", "yes"), force=force_raw in ("1", "true", "yes"), save_lrc=True,)
                    return self._send_json(res)
                if path == "/api/favorites":
                    files = state.playlists.list_favorites()
                    return self._send_json({"files": files, "tracks": _enrich_tracks(files, state)})
                if path == "/api/recent":
                    files = state.playlists.list_recent()
                    return self._send_json({"files": files, "tracks": _enrich_tracks(files, state)})
                if path == "/api/audio":
                    file_key = (qs.get("file", [""])[0] or "").strip()
                    resolved = _resolve_in_music_dir(file_key, state.music_dir)
                    resample_raw = (qs.get("resample", ["0"])[0] or "0").lower()
                    want_resample = resample_raw in ("1", "true", "yes")
                    rate_raw = (qs.get("rate", [""])[0] or "").strip()
                    start_raw = (qs.get("start", ["0"])[0] or "0").strip()
                    try:
                        start_sec = max(0.0, float(start_raw))
                    except ValueError: start_sec = 0.0
                    target_rate: int | None = None
                    if rate_raw:
                        try:
                            target_rate = int(rate_raw)
                        except ValueError: target_rate = None
                    if resolved.suffix.lower() == ".dsf" or want_resample: self._send_wav_stream(resolved, target_rate=target_rate, start_sec=start_sec)
                    else: self._send_audio_file(resolved)
                    return
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc: self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
            except ValueError as exc: return self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except json.JSONDecodeError: return self._send_json({"error": "无效的 JSON"}, status=HTTPStatus.BAD_REQUEST)
            try:
                if path == "/api/search":
                    query = str(body.get("query") or "").strip()
                    if not query: return self._send_json({"error": "请输入搜索关键词"}, status=HTTPStatus.BAD_REQUEST)
                    engine = str(body.get("engine") or "pymusicdl").strip().lower()
                    if engine not in ("pymusicdl", "go"): engine = "pymusicdl"
                    raw_sources = body.get("sources")
                    sources = ([str(s).strip() for s in raw_sources if str(s).strip()] if isinstance(raw_sources, list) and raw_sources else None)
                    try:
                        limit = min(max(int(body.get("limit") or 15), 1), 50)
                    except (TypeError, ValueError): limit = 15
                    scored: list[tuple[int, float, dict[str, Any]]] = []
                    t_search0 = time.monotonic()
                    if engine == "pymusicdl":
                        client = PyMusicDLClient(sources=sources, search_size_per_source=5)
                        results = client.search(query, sources=sources)
                        for song in results:
                            score = float(client.score_match(song, query))
                            tier = int(song.get("quality_tier") or 0)
                            scored.append((tier, score, song))
                    else:
                        go_client = MusicDLClient()
                        go_client.ensure_server()
                        results = go_client.search(query, sources=sources)
                        for song in results:
                            score = float(go_client.score_match(song, query))
                            scored.append((0, score, song))
                    search_lat_ms = (time.monotonic() - t_search0) * 1000.0
                    per_src_lossless: dict[str, bool] = {}
                    for _t, _s, song in scored:
                        s_name = str(song.get("source") or "").strip().lower()
                        if not s_name: continue
                        ext_s = str(song.get("ext") or "").lower()
                        if ext_s and not ext_s.startswith("."): ext_s = "." + ext_s
                        qual_s = str(song.get("quality") or "").lower()
                        is_ll = ext_s in _SH_LOSSLESS_EXTS or "flac" in qual_s or "lossless" in qual_s or "sq" in qual_s
                        per_src_lossless[s_name] = per_src_lossless.get(s_name, False) or is_ll
                    for s_name, has_ll in per_src_lossless.items(): state.source_health.record(s_name, ok=True, latency_ms=search_lat_ms, lossless=has_ll)
                    if sources:
                        for s_raw in sources:
                            s_norm = str(s_raw or "").strip().lower()
                            if s_norm and s_norm not in per_src_lossless: state.source_health.record(s_norm, ok=False, latency_ms=search_lat_ms, error="no_results")
                    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
                    candidates = []
                    for _tier, score, song in scored[:limit]:
                        cid = _cache_put({"engine": engine, "song": song})
                        candidates.append(_to_safe_candidate(cid, engine, song, score))
                    return self._send_json({"query": query, "engine": engine, "count": len(candidates), "candidates": candidates,})
                if path == "/api/download":
                    cid = str(body.get("candidate_id") or "").strip()
                    cached = _cache_get(cid)
                    if not cached: return self._send_json({"error": "候选结果已过期，请重新搜索"}, status=HTTPStatus.NOT_FOUND,)
                    if not state.music_dir.exists(): return self._send_json({"error": f"音乐目录未挂载或不存在: {state.music_dir}"}, status=HTTPStatus.BAD_REQUEST,)
                    song = cached["song"]
                    engine = cached["engine"]
                    custom_filename = body.get("filename")
                    if custom_filename and isinstance(custom_filename, str): filename = _sanitize_filename(custom_filename.strip())
                    else:
                        artist = str(song.get("artist") or "").strip()
                        name = str(song.get("name") or "").strip()
                        base_name = f"{artist} - {name}" if artist and name else (name or artist or "track")
                        filename = _sanitize_filename(base_name)
                    do_play = bool(body.get("play_after", False) or body.get("play_in_foobar", False))
                    meta = {
                        "title": str(song.get("name") or song.get("title") or "").strip(),
                        "artist": str(song.get("artist") or "").strip(),
                        "album": str(song.get("album") or "").strip(),
                        "source": str(song.get("source") or "").strip(),
                        "quality_label": str(song.get("quality") or song.get("ext") or "").strip(),
                    }
                    job = state.downloads.enqueue(candidate_id=cid, engine=engine, song=song, filename=filename, play_after=do_play, meta=meta,)
                    state._broadcast_sse("downloads_changed", {"ts": time.time()})
                    return self._send_json({"ok": True, "job_id": job["job_id"], "job": job})
                if path == "/api/downloads/retry":
                    job_id = str(body.get("job_id") or "").strip()
                    if not job_id: return self._send_json({"error": "缺少 job_id"}, status=HTTPStatus.BAD_REQUEST)
                    try:
                        job = state.downloads.retry_job(job_id)
                    except ValueError as exc: return self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    if job is None: return self._send_json({"error": "下载任务不存在"}, status=HTTPStatus.NOT_FOUND)
                    state._broadcast_sse("downloads_changed", {"ts": time.time()})
                    return self._send_json({"ok": True, "job": job})
                if path == "/api/downloads/cancel":
                    job_id = str(body.get("job_id") or "").strip()
                    if not job_id: return self._send_json({"error": "缺少 job_id"}, status=HTTPStatus.BAD_REQUEST)
                    job = state.downloads.cancel_job(job_id)
                    if job is None: return self._send_json({"error": "下载任务不存在"}, status=HTTPStatus.NOT_FOUND)
                    state._broadcast_sse("downloads_changed", {"ts": time.time()})
                    return self._send_json({"ok": True, "job": job})
                if path == "/api/downloads/clear":
                    deleted = state.downloads.clear_finished()
                    state._broadcast_sse("downloads_changed", {"ts": time.time()})
                    return self._send_json({"ok": True, "deleted": deleted, "counts": state.downloads.counts()})
                if path == "/api/play":
                    file_key = str(body.get("file") or "")
                    target = str(body.get("target") or "builtin").strip().lower()
                    resolved = _resolve_in_music_dir(file_key, state.music_dir)
                    if target == "foobar":
                        subprocess.run(["open", "-a", "foobar2000", str(resolved)], check=True)
                        return self._send_json({"ok": True, "file": resolved.name, "target": "foobar"})
                    try:
                        rel = str(resolved.relative_to(state.music_dir.resolve()))
                    except ValueError: rel = str(resolved)
                    st = state.player.play(rel)
                    try:
                        state.playlists.record_recent(rel)
                    except Exception: pass
                    return self._send_json({"ok": True, "file": resolved.name, "target": "builtin", "state": st})
                if path == "/api/player/play":
                    file_key = str(body.get("file") or "")
                    playlist_id = str(body.get("playlist_id") or "").strip()
                    queue_files = body.get("queue")
                    queue_index = body.get("queue_index")
                    if playlist_id and not isinstance(queue_files, list):
                        pl = state.playlists.get_playlist(playlist_id)
                        if pl is not None: queue_files = pl["tracks"]
                    if not isinstance(queue_files, list): queue_files = None
                    if not file_key and queue_files:
                        idx = int(queue_index or 0)
                        idx = max(0, min(idx, len(queue_files) - 1))
                        file_key = str(queue_files[idx])
                        queue_index = idx
                    st = state.player.play(file_key, queue_files=queue_files, queue_index=int(queue_index) if queue_index is not None else None,)
                    if st.get("current_file"):
                        try:
                            state.playlists.record_recent(str(st["current_file"]))
                        except Exception: pass
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/player/pause":
                    paused = body.get("paused")
                    st = state.player.toggle_pause(paused if isinstance(paused, bool) else None)
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/player/stop":
                    st = state.player.stop()
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/app/show":
                    if state.menubar is not None:
                        try: state.menubar.show_window()
                        except Exception: pass
                    return self._send_json({"ok": True})
                if path == "/api/ui/state":
                    # 持久化界面状态（搜索词、候选结果等）到服务端文件，
                    # 不依赖 WKWebView 的异步 localStorage 落盘
                    try:
                        UI_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
                        tmp = UI_STATE_PATH.with_suffix(".json.tmp")
                        tmp.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
                        os.replace(tmp, UI_STATE_PATH)
                    except OSError: pass
                    return self._send_json({"ok": True})
                if path == "/api/player/seek":
                    pos = float(body.get("position") or 0.0)
                    st = state.player.seek(pos)
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/player/next":
                    st = state.player.next_track()
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/player/prev":
                    st = state.player.prev_track()
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/player/volume":
                    vol = body.get("volume")
                    muted = body.get("muted")
                    st = state.player.set_volume(volume=float(vol) if vol is not None else None, muted=bool(muted) if muted is not None else None,)
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/player/mode":
                    mode = str(body.get("mode") or "order")
                    st = state.player.set_mode(mode)
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/player/config":
                    has_device = "device_name" in body
                    raw_dev = body.get("device_name")
                    st = state.player.update_config(
                        device_name=str(raw_dev) if (has_device and raw_dev) else None,
                        clear_device=(has_device and (raw_dev is None or str(raw_dev).strip() == "")),
                        resample_enabled=bool(body["resample_enabled"]) if "resample_enabled" in body else None,
                        auto_switch_rate=bool(body["auto_switch_rate"]) if "auto_switch_rate" in body else None,
                        gapless_enabled=bool(body["gapless_enabled"]) if "gapless_enabled" in body else None,
                        exclusive_mode=bool(body["exclusive_mode"]) if "exclusive_mode" in body else None,
                        replaygain_mode=str(body["replaygain_mode"]) if "replaygain_mode" in body else None,
                        eq_enabled=bool(body["eq_enabled"]) if "eq_enabled" in body else None,
                        eq_gains=body["eq_gains"] if "eq_gains" in body else None,
                        eq_preamp_db=float(body["eq_preamp_db"]) if "eq_preamp_db" in body else None,
                        target_sample_rate=int(body["target_sample_rate"]) if "target_sample_rate" in body else None,
                        buffer_ms=int(body["buffer_ms"]) if "buffer_ms" in body else None,
                    )
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/player/queue/add":
                    files = body.get("files")
                    if not isinstance(files, list) or not files: return self._send_json({"error": "files 必须为非空数组"}, status=HTTPStatus.BAD_REQUEST)
                    st = state.player.add_to_queue([str(f) for f in files if f])
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/player/queue/next":
                    files = body.get("files")
                    if not isinstance(files, list) or not files: return self._send_json({"error": "files 必须为非空数组"}, status=HTTPStatus.BAD_REQUEST)
                    st = state.player.play_next([str(f) for f in files if f])
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/player/queue/remove":
                    raw_idx = body.get("index")
                    try:
                        idx = int(raw_idx)
                    except (TypeError, ValueError): return self._send_json({"error": "index 必须为整数"}, status=HTTPStatus.BAD_REQUEST)
                    st = state.player.remove_from_queue(idx)
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/player/queue/move":
                    try:
                        fi, ti = int(body.get("from_index")), int(body.get("to_index"))
                    except (TypeError, ValueError): return self._send_json({"error": "from_index/to_index 必须为整数"}, status=HTTPStatus.BAD_REQUEST)
                    return self._send_json({"ok": True, "state": state.player.move_queue_item(fi, ti)})
                if path == "/api/player/queue/clear":
                    st = state.player.clear_queue()
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/favorites/toggle":
                    file_key = str(body.get("file") or "").strip()
                    if not file_key: return self._send_json({"error": "缺少文件路径"}, status=HTTPStatus.BAD_REQUEST)
                    favorited, files = state.playlists.toggle_favorite(file_key)
                    return self._send_json({"ok": True, "favorited": favorited, "files": files})
                if path == "/api/recent/record":
                    file_key = str(body.get("file") or "").strip()
                    if not file_key: return self._send_json({"error": "缺少文件路径"}, status=HTTPStatus.BAD_REQUEST)
                    state.playlists.record_recent(file_key)
                    return self._send_json({"ok": True})
                if path == "/api/recent/clear":
                    state.playlists.clear_recent()
                    return self._send_json({"ok": True})
                if path == "/api/playlists/create":
                    name = str(body.get("name") or "")
                    tracks = body.get("tracks") if isinstance(body.get("tracks"), list) else None
                    pl = state.playlists.create_playlist(name, tracks=tracks)
                    return self._send_json({"ok": True, "playlist": pl})
                if path == "/api/playlists/rename":
                    pid = str(body.get("id") or "")
                    name = str(body.get("name") or "")
                    pl = state.playlists.rename_playlist(pid, name)
                    return self._send_json({"ok": True, "playlist": pl})
                if path == "/api/playlists/delete":
                    pid = str(body.get("id") or "")
                    state.playlists.delete_playlist(pid)
                    return self._send_json({"ok": True})
                if path == "/api/playlists/add-tracks":
                    pid = str(body.get("id") or "")
                    files = body.get("files")
                    if not isinstance(files, list) or not files: return self._send_json({"error": "files 必须为非空数组"}, status=HTTPStatus.BAD_REQUEST)
                    res = state.playlists.add_tracks(pid, [str(f) for f in files if f])
                    return self._send_json({"ok": True, "playlist": res})
                if path == "/api/playlists/remove-tracks":
                    pid = str(body.get("id") or "")
                    files = body.get("files") if isinstance(body.get("files"), list) else None
                    indices = body.get("indices") if isinstance(body.get("indices"), list) else None
                    res = state.playlists.remove_tracks(pid, files=files, indices=indices)
                    return self._send_json({"ok": True, "playlist": res})
                if path == "/api/playlists/reorder":
                    pid = str(body.get("id") or "")
                    try:
                        fi, ti = int(body.get("from_index")), int(body.get("to_index"))
                    except (TypeError, ValueError): return self._send_json({"error": "from_index/to_index 必须为整数"}, status=HTTPStatus.BAD_REQUEST)
                    return self._send_json({"ok": True, "playlist": state.playlists.reorder_tracks(pid, fi, ti)})
                if path == "/api/fs/pick-folder":
                    chosen = _pick_folder_macos()
                    if not chosen: return self._send_json({"ok": True, "cancelled": True})
                    files = scan_folder_audio_files(chosen, music_dir=state.music_dir, recursive=True)
                    self._send_json({"ok": True, "cancelled": False, "path": chosen, "name": Path(chosen).name, "audio_count": len(files), "files": files,})
                    return
                if path == "/api/fs/pick-files":
                    chosen_files = _pick_audio_files_macos()
                    if chosen_files is None: return self._send_json({"ok": True, "cancelled": True, "files": []})
                    normalized = [normalize_track_path(p, state.music_dir) for p in chosen_files]
                    return self._send_json({"ok": True, "cancelled": False, "files": normalized})
                if path == "/api/playlists/import-folder":
                    folder_raw = str(body.get("folder") or "").strip()
                    if not folder_raw: return self._send_json({"error": "请提供文件夹路径"}, status=HTTPStatus.BAD_REQUEST)
                    recursive = bool(body.get("recursive", True))
                    files = scan_folder_audio_files(folder_raw, music_dir=state.music_dir, recursive=recursive)
                    if not files: return self._send_json({"error": "该文件夹下未找到支持的音频文件"}, status=HTTPStatus.BAD_REQUEST)
                    pid = str(body.get("playlist_id") or "").strip()
                    if pid:
                        res = state.playlists.add_tracks(pid, files)
                        return self._send_json({"ok": True, "playlist": res, "added": res["added"], "total_found": len(files)})
                    pl_name = str(body.get("name") or "").strip() or Path(folder_raw).expanduser().resolve().name
                    pl = state.playlists.create_playlist(pl_name, tracks=files)
                    return self._send_json({"ok": True, "playlist": pl, "added": len(files), "total_found": len(files)})
                if path == "/api/playlists/import-foobar":
                    res = state.playlists.import_from_foobar()
                    return self._send_json({"ok": True, **res})
                if path == "/api/playlists/import-online":
                    url = str(body.get("url") or "").strip()
                    if not url: return self._send_json({"error": "请输入歌单链接或 ID"}, status=HTTPStatus.BAD_REQUEST)
                    try:
                        remote = fetch_online_playlist(url)
                    except (ValueError, NotImplementedError) as exc: return self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    diff = match_playlist_against_library(remote.get("tracks") or [], state.library)
                    return self._send_json({"ok": True, "playlist": remote, "diff": diff})
                if path == "/api/playlists/import-online/apply":
                    name = str(body.get("name") or "导入的歌单").strip() or "导入的歌单"
                    local_files = body.get("local_files") if isinstance(body.get("local_files"), list) else []
                    missing_tracks = body.get("missing_tracks") if isinstance(body.get("missing_tracks"), list) else []
                    download_missing = bool(body.get("download_missing", False))
                    created_pl = None
                    if local_files: created_pl = state.playlists.create_playlist(name, tracks=[str(f) for f in local_files if f])
                    queued_count = 0
                    if download_missing and missing_tracks:
                        items_copy = list(missing_tracks)
                        queued_count = len(items_copy)

                        def _queue_missing() -> None:
                            for t in items_copy:
                                try:
                                    title = str(t.get("title") or "").strip()
                                    artist = str(t.get("artist") or "").strip()
                                    query = f"{artist} {title}".strip()
                                    if not query: continue
                                    client = PyMusicDLClient(search_size_per_source=3)
                                    results = client.search(query)
                                    if not results: continue
                                    results.sort(key=lambda s: (int(s.get("quality_tier") or 0), float(client.score_match(s, query))), reverse=True,)
                                    best = results[0]
                                    base_name = f"{artist} - {title}" if artist and title else (title or artist)
                                    filename = _sanitize_filename(base_name)
                                    state.downloads.enqueue(
                                        candidate_id=f"imp_{uuid.uuid4().hex[:10]}",
                                        engine="pymusicdl",
                                        song=best,
                                        filename=filename,
                                        play_after=False,
                                        meta={
                                            "title": title,
                                            "artist": artist,
                                            "album": str(t.get("album") or ""),
                                            "source": str(best.get("source") or ""),
                                            "quality_label": str(best.get("quality") or best.get("ext") or ""),
                                        },
                                    )
                                except Exception: continue
                        threading.Thread(target=_queue_missing, daemon=True, name="playlist-import-dl").start()
                    return self._send_json({"ok": True, "playlist": created_pl, "queued_missing": queued_count})
                if path == "/api/quality/check":
                    is_batch = bool(body.get("batch", False))
                    if not is_batch:
                        file_key = str(body.get("file") or "").strip()
                        resolved = _resolve_in_music_dir(file_key, state.music_dir)
                        res = check_lossless(resolved)
                        verdict = str(res.get("verdict") or "")
                        cutoff = res.get("cutoff_hz")
                        try:
                            rel = str(resolved.relative_to(state.music_dir.resolve()))
                        except ValueError: rel = resolved.name
                        state.library.update_lossless_verdict(rel, verdict, cutoff)
                        return self._send_json({"ok": True, "file": rel, "result": res})
                    limit = max(1, min(200, int(body.get("limit") or 30)))
                    with state._quality_lock:
                        if state._quality_batch["running"]: return self._send_json({"ok": True, "batch": dict(state._quality_batch)})
                        unchecked = state.library.get_quality_summary()["unchecked_files"][:limit]
                        state._quality_batch = {"running": bool(unchecked), "done": 0, "total": len(unchecked), "current": "", "error": None,}
                        snap = dict(state._quality_batch)
                    if unchecked:
                        def _run_batch() -> None:
                            for idx, rel in enumerate(unchecked, start=1):
                                with state._quality_lock: state._quality_batch["current"] = rel
                                try:
                                    resolved = _resolve_in_music_dir(rel, state.music_dir)
                                    res = check_lossless(resolved)
                                    state.library.update_lossless_verdict(rel, str(res.get("verdict") or ""), res.get("cutoff_hz"),)
                                except Exception as exc:
                                    with state._quality_lock: state._quality_batch["error"] = str(exc)
                                with state._quality_lock:
                                    state._quality_batch["done"] = idx
                                    q_snap = dict(state._quality_batch)
                                state._broadcast_sse("quality_changed", q_snap)
                            with state._quality_lock:
                                state._quality_batch["running"] = False
                                state._quality_batch["current"] = ""
                                q_done = dict(state._quality_batch)
                            state._broadcast_sse("quality_changed", q_done)
                        threading.Thread(target=_run_batch, daemon=True, name="quality-batch").start()
                    return self._send_json({"ok": True, "batch": snap})
                if path == "/api/reveal":
                    resolved = _resolve_in_music_dir(str(body.get("file") or ""), state.music_dir)
                    subprocess.run(["open", "-R", str(resolved)], check=True)
                    return self._send_json({"ok": True, "file": resolved.name})
                if path == "/api/remote/cmd":
                    req_pin = (self.headers.get("X-Remote-Pin") or str(body.get("pin") or "")).strip()
                    if not req_pin or req_pin != state.remote_pin: return self._send_json({"error": "PIN 校验失败"}, status=HTTPStatus.UNAUTHORIZED)
                    action = str(body.get("action") or "state").strip().lower()
                    if action == "play_pause": st = state.player.toggle_pause()
                    elif action == "next": st = state.player.next_track()
                    elif action == "prev": st = state.player.prev_track()
                    elif action == "volume":
                        val = float(body.get("value") if body.get("value") is not None else 0.75)
                        st = state.player.set_volume(volume=val)
                    else: st = state.player.get_state()
                    return self._send_json({"ok": True, "state": st})
                if path == "/api/menubar/lyric":
                    text = str(body.get("text") or "")
                    if state.menubar is not None:
                        try:
                            state.menubar.set_lyric_line(text)
                        except Exception: pass
                    return self._send_json({"ok": True})
                if path == "/api/foobar/open":
                    subprocess.run(["open", "-a", "foobar2000"], check=False)
                    return self._send_json({"ok": True})
                if path == "/api/library/sync":
                    force = bool(body.get("force", False))
                    if not state.music_dir.exists(): return self._send_json({"error": f"音乐目录不存在: {state.music_dir}"}, status=HTTPStatus.BAD_REQUEST)
                    stats = state.library.sync(force_full=force)
                    return self._send_json({"ok": True, **stats})
                if path == "/api/library/replaygain":
                    file_key = str(body.get("file") or "")
                    resolved = _resolve_in_music_dir(file_key, state.music_dir)
                    rg = compute_replaygain_ebur128(resolved)
                    if rg is None: return self._send_json({"error": "无法计算响度（文件为空或静音）"}, status=HTTPStatus.BAD_REQUEST)
                    ok = write_replaygain_tags(resolved, rg["track_gain_db"], rg["track_peak"])
                    if not ok: return self._send_json({"error": "该格式暂不支持写入 ReplayGain 标签"}, status=HTTPStatus.BAD_REQUEST)
                    return self._send_json({"ok": True, "file": file_key, "replaygain": rg})
                if path == "/api/tags/update":
                    file_key = str(body.get("file") or "")
                    resolved = _resolve_in_music_dir(file_key, state.music_dir)
                    raw_updates = body.get("updates")
                    if not isinstance(raw_updates, dict): return self._send_json({"error": "updates 必须为对象"}, status=HTTPStatus.BAD_REQUEST)
                    filtered = {k: str(v).strip() for k, v in raw_updates.items() if k in ALLOWED_TAG_KEYS and v is not None}
                    if not filtered: return self._send_json({"error": "没有可更新的标签字段"}, status=HTTPStatus.BAD_REQUEST)
                    write_tags(resolved, filtered)
                    try:
                        in_music_dir = resolved.is_relative_to(state.music_dir.resolve())
                    except AttributeError: in_music_dir = str(state.music_dir.resolve()) in str(resolved)
                    if in_music_dir:
                        updated_item = state.library.upsert_track(resolved)
                        try:
                            _upsert_manifest_track(state, resolved, file_key)
                        except Exception: pass
                    else:
                        with _EXT_META_LOCK:
                            for k in [k for k in _EXT_META_CACHE if k[0] == str(resolved)]: _EXT_META_CACHE.pop(k, None)
                        updated_item = _read_external_track_meta(resolved)
                    return self._send_json({"ok": True, "track": updated_item})
                if path == "/api/tags/batch":
                    items = body.get("items")
                    if not isinstance(items, list) or not items: return self._send_json({"error": "items 必须为非空数组"}, status=HTTPStatus.BAD_REQUEST)
                    res = batch_update_tags(items, state.music_dir)
                    for rel_f in res.get("changed_files") or []:
                        try:
                            state.library.upsert_track(_resolve_in_music_dir(rel_f, state.music_dir))
                        except Exception: pass
                    return self._send_json({"ok": True, **res})
                if path == "/api/tags/rollback":
                    backup_name = str(body.get("backup") or "").strip()
                    if not backup_name: return self._send_json({"error": "缺少 backup 参数"}, status=HTTPStatus.BAD_REQUEST)
                    res = rollback_tag_backup(backup_name, state.music_dir)
                    for rel_f in res.get("restored_files") or []:
                        try:
                            state.library.upsert_track(_resolve_in_music_dir(rel_f, state.music_dir))
                        except Exception: pass
                    return self._send_json({"ok": True, **res})
                if path == "/api/lyrics/offset":
                    file_key = str(body.get("file") or "")
                    resolved = _resolve_in_music_dir(file_key, state.music_dir)
                    try:
                        offset_ms = int(body.get("offset_ms", 0))
                    except (TypeError, ValueError): return self._send_json({"error": "offset_ms 必须为整数"}, status=HTTPStatus.BAD_REQUEST)
                    offset_ms = max(-60000, min(60000, offset_ms))
                    ok = set_lrc_offset(resolved, offset_ms)
                    if not ok: return self._send_json({"error": "未找到可写入偏移的歌词文件"}, status=HTTPStatus.BAD_REQUEST)
                    return self._send_json({"ok": True, "file": file_key, "offset_ms": offset_ms})
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except ValueError as exc: self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except FileNotFoundError as exc: self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc: self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
    return MusicDLWebHandler

def _local_ui_url(host: str, port: int) -> str:
    ui_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    return f"http://{ui_host}:{port}/"

def run_web_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, music_dir: str | Path = DEFAULT_MUSIC_DIR, open_browser: bool = True,) -> int:
    use_macos_runloop = False
    if sys.platform == "darwin":
        try:
            from AppKit import NSApplication, NSApplicationActivationPolicyAccessory  # type: ignore
            from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop  # type: ignore
            app = NSApplication.sharedApplication()
            app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
            use_macos_runloop = True
        except Exception: use_macos_runloop = False
    state = _WebAppState(music_dir=Path(music_dir))
    server = ThreadingHTTPServer((host, port), _make_handler(state))
    state.server_port = int(server.server_address[1])
    url = _local_ui_url(host, state.server_port)
    print(f"MusicDL Studio 已启动: {url}")
    print(f"音乐目录: {state.music_dir}")
    print("按 Ctrl+C 停止服务。")
    if open_browser:
        def _open() -> None:
            time.sleep(0.4)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()
    if use_macos_runloop:
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True, name="musicdl-web-http",)
        srv_thread.start()
        run_loop = NSRunLoop.currentRunLoop()
        try:
            while srv_thread.is_alive():
                run_loop.runMode_beforeDate_(NSDefaultRunLoopMode, NSDate.dateWithTimeIntervalSinceNow_(0.1),)
        except KeyboardInterrupt: print("\n正在停止 MusicDL Studio...")
        finally:
            server.shutdown()
            state.shutdown()
            server.server_close()
        return 0
    try:
        server.serve_forever()
    except KeyboardInterrupt: print("\n正在停止 MusicDL Studio...")
    finally:
        state.shutdown()
        server.server_close()
    return 0
