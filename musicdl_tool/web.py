"""Lightweight local Web player & management console for musicdl_tool."""

from __future__ import annotations

import concurrent.futures
import contextlib
import hmac
import importlib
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
import unicodedata
import uuid
import webbrowser
from collections import OrderedDict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from .analytics import AnalyticsStore
from .download_queue import DownloadQueueManager
from .dsp import EQ_BANDS, EQ_PRESETS
from .library_db import LibraryIndex
from .player import AudioPlayer, extract_cover, list_output_devices, transcode_wav_stream
from .playlists import PlaylistStore, normalize_track_path, parse_m3u_file, scan_folder_audio_files
from .source_health import LOSSLESS_EXTS as _SH_LOSSLESS_EXTS, SourceHealthTracker
from .storage_utils import DEFAULT_MUSIC_DIR, PROJECT_ROOT, atomic_write_json, normalize_track_key
from .tags import (ALLOWED_TAG_KEYS, AUDIO_EXTS, batch_update_tags, detect_issues, list_tag_backups, read_tags, rollback_tag_backup, scan_library, write_tags,)
from .watcher import _is_foobar_running

_LAZY_IMPORTS: dict[str, tuple[str, str | None]] = {
    "httpx": ("httpx", None),
    "MacOSMediaController": (".macos_media", "MacOSMediaController"),
    "MusicDLClient": (".client", "MusicDLClient"),
    "_sanitize_filename": (".client", "_sanitize_filename"),
    "PyMusicDLClient": (".pymusicdl_client", "PyMusicDLClient"),
    "_norm_album": (".pymusicdl_client", "_norm_album"),
    "download_cover": (".enrich", "download_cover"),
    "check_lossless": (".lossless_check", "check_lossless"),
    "fetch_track_lyrics": (".lyrics", "get_lyrics"),
    "set_lrc_offset": (".lyrics", "set_lrc_offset"),
    "fetch_online_album": (".playlist_import", "fetch_online_album"),
    "fetch_online_playlist": (".playlist_import", "fetch_online_playlist"),
    "match_playlist_against_library": (".playlist_import", "match_playlist_against_library"),
    "search_netease_albums": (".playlist_import", "search_netease_albums"),
    "postprocess_track": (".postprocess", "postprocess_track"),
    "compute_replaygain_ebur128": (".dsp", "compute_replaygain_ebur128"),
    "write_replaygain_tags": (".dsp", "write_replaygain_tags"),
}


def _lazy(name: str) -> Any:
    g = globals()
    if name in g:
        return g[name]
    mod_name, attr = _LAZY_IMPORTS[name]
    mod = importlib.import_module(mod_name, __package__ if mod_name.startswith(".") else None)
    val = mod if attr is None else getattr(mod, attr)
    g[name] = val
    return val


def __getattr__(name: str) -> Any:
    if name in _LAZY_IMPORTS:
        return _lazy(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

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

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
DEFAULT_MANIFEST_PATH = PROJECT_ROOT / "data" / "tags_manifest.json"
UI_HTML_PATH = Path(__file__).with_name("web_ui.html")
UI_STATE_PATH = PROJECT_ROOT / "data" / "ui_state.json"

_UI_STATE_LOCK = threading.Lock()

def _load_ui_state() -> dict[str, Any]:
    try:
        if UI_STATE_PATH.exists():
            data = json.loads(UI_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}

def _patch_ui_state(patch: dict[str, Any]) -> dict[str, Any]:
    """Merge fields into data/ui_state.json atomically so partial updates never corrupt or clobber."""
    with _UI_STATE_LOCK:
        merged = _load_ui_state()
        if not isinstance(merged, dict):
            merged = {}
        merged.update(patch or {})
        try:
            atomic_write_json(UI_STATE_PATH, merged, indent=2)
        except OSError:
            pass
        return merged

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
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover">
<title>MusicDL Remote</title>
<style>
  *{box-sizing:border-box}
  body{margin:0;background:radial-gradient(circle at 50% 0%,#1f2540 0%,#0b0d14 68%);color:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;padding:20px}
  .card{width:100%;max-width:380px;background:rgba(23,26,36,.88);backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);border:1px solid rgba(255,255,255,.12);border-radius:22px;padding:24px;text-align:center;box-shadow:0 20px 60px rgba(0,0,0,.45)}
  h1{font-size:.92rem;margin:0 0 14px;color:#a5b4fc;letter-spacing:.04em}
  .art-wrap{width:180px;height:180px;margin:0 auto 16px;border-radius:16px;overflow:hidden;background:#111420;border:1px solid rgba(255,255,255,.08);display:flex;align-items:center;justify-content:center;color:#4b5563;font-size:3rem;box-shadow:0 12px 30px rgba(0,0,0,.35)}
  .art-wrap img{width:100%;height:100%;object-fit:cover;display:block}
  .title{font-size:1.15rem;font-weight:700;margin:4px 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .sub{font-size:.84rem;color:#9ca3af;margin-bottom:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .seek-wrap{margin:0 0 16px}
  .time-row{display:flex;justify-content:space-between;font-size:.72rem;color:#9ca3af;font-variant-numeric:tabular-nums;margin-top:4px}
  .controls{display:flex;align-items:center;justify-content:center;gap:14px;margin-bottom:16px}
  button{background:#262b3b;color:#fff;border:1px solid rgba(255,255,255,.12);border-radius:999px;padding:12px 18px;font-size:1rem;cursor:pointer;-webkit-tap-highlight-color:transparent}
  button:active{transform:scale(.96)}
  button.primary{background:#6366f1;border-color:#6366f1;padding:14px 26px;font-size:1.1rem}
  button.sm{padding:6px 12px;font-size:.76rem;color:#cbd5e1}
  input[type=range]{width:100%;accent-color:#6366f1}
  input[type=text]{width:100%;padding:10px 12px;border-radius:10px;border:1px solid rgba(255,255,255,.15);background:#0e1015;color:#fff;text-align:center;font-size:1.2rem;letter-spacing:4px;margin-bottom:10px}
  .vol-row{display:flex;justify-content:space-between;font-size:.74rem;color:#9ca3af;margin-bottom:4px}
  .err{color:#f87171;font-size:.8rem;min-height:18px;margin-top:8px}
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
  <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px">
    <span style="font-size:.8rem;color:#a5b4fc;font-weight:600">MusicDL Remote</span>
    <button class="sm" id="rModeBtn" onclick="cycleMode()">顺序</button>
  </div>
  <div class="art-wrap" id="rArt">♪</div>
  <div class="title" id="rTitle">未在播放</div>
  <div class="sub" id="rSub">--</div>
  <div class="seek-wrap">
    <input id="rSeek" type="range" min="0" max="100" step="1" value="0" oninput="seeking=true" onchange="doSeek(parseFloat(this.value))">
    <div class="time-row"><span id="rPos">0:00</span><span id="rDur">0:00</span></div>
  </div>
  <div class="controls">
    <button onclick="sendCmd('prev')">⏮</button>
    <button class="primary" id="rPlayBtn" onclick="sendCmd('play_pause')">▶</button>
    <button onclick="sendCmd('next')">⏭</button>
  </div>
  <div class="vol-row"><span>音量</span><span id="rVolTxt">--</span></div>
  <input id="rVol" type="range" min="0" max="1" step="0.01" onchange="sendCmd('volume',parseFloat(this.value))">
  <div class="err" id="ctrlErr"></div>
</div>
<script>
const MODE_LABELS = {order:'顺序', repeat_all:'列表循环', repeat_one:'单曲循环', shuffle:'随机'};
const MODE_ORDER = ['order','repeat_all','repeat_one','shuffle'];
let pin = sessionStorage.getItem('musicdl_remote_pin') || '';
let curMode = 'order', curFile = '', seeking = false;
function fmtT(s){ s = Math.max(0, Math.floor(s||0)); return Math.floor(s/60)+':'+String(s%60).padStart(2,'0'); }
function savePin(){
  pin = document.getElementById('pinInput').value.trim();
  if(!pin) return;
  sessionStorage.setItem('musicdl_remote_pin', pin);
  sendCmd('state');
}
function doSeek(sec){ seeking = false; sendCmd('seek', sec); }
function cycleMode(){
  const next = MODE_ORDER[(MODE_ORDER.indexOf(curMode)+1)%MODE_ORDER.length];
  sendCmd('mode', next);
}
async function sendCmd(action, value){
  try{
    const r = await fetch('/api/remote/cmd',{
      method:'POST',
      headers:{'Content-Type':'application/json','X-Remote-Pin':pin},
      body:JSON.stringify({action, value})
    });
    if(r.status===401||r.status===429){
      document.getElementById('pinBox').style.display='block';
      document.getElementById('ctrlBox').style.display='none';
      document.getElementById('pinErr').textContent=r.status===429?'尝试次数过多，请稍后重试':'PIN 码不正确';
      return;
    }
    const d = await r.json();
    document.getElementById('pinBox').style.display='none';
    document.getElementById('ctrlBox').style.display='block';
    document.getElementById('ctrlErr').textContent='';
    const st = d.state || {};
    const t = st.track || {};
    document.getElementById('rTitle').textContent = t.title || st.current_file || '未在播放';
    document.getElementById('rSub').textContent = [t.artist, t.album].filter(Boolean).join(' · ') || (st.status==='playing'?'播放中':'已暂停');
    document.getElementById('rPlayBtn').textContent = st.status==='playing'?'⏸':'▶';
    curMode = st.play_mode || 'order';
    document.getElementById('rModeBtn').textContent = MODE_LABELS[curMode] || '顺序';
    if(st.max_volume!=null) document.getElementById('rVol').max = st.max_volume;
    if(st.volume!=null){ document.getElementById('rVol').value = st.volume; document.getElementById('rVolTxt').textContent = Math.round(st.volume*100)+'%'; }
    const dur = Number(st.duration||0), pos = Number(st.position||0);
    if(!seeking){
      const sk = document.getElementById('rSeek');
      sk.max = dur > 0 ? dur : 100;
      sk.value = Math.min(pos, sk.max);
      document.getElementById('rPos').textContent = fmtT(pos);
      document.getElementById('rDur').textContent = fmtT(dur);
    }
    const f = st.current_file || '';
    if(f !== curFile){
      curFile = f;
      const art = document.getElementById('rArt');
      if(f){
        fetch('/api/remote/cover?file=' + encodeURIComponent(f), {headers: {'X-Remote-Pin': pin}})
          .then(r => {
            if(!r.ok) throw new Error('cover fetch failed');
            return r.blob();
          })
          .then(blob => {
            if(curFile !== f) return;
            const url = URL.createObjectURL(blob);
            const img = new Image();
            img.onload = ()=>{ art.innerHTML=''; art.appendChild(img); URL.revokeObjectURL(url); };
            img.onerror = ()=>{ art.textContent='♪'; URL.revokeObjectURL(url); };
            img.src = url;
          })
          .catch(()=>{ art.textContent='♪'; });
      } else { art.textContent='♪'; }
    }
  }catch(e){
    document.getElementById('ctrlErr').textContent='连接失败';
  }
}
if(pin) sendCmd('state');
setInterval(()=>{ if(document.getElementById('ctrlBox').style.display==='block') sendCmd('state'); }, 2000);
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

def _is_within_dir(resolved: Path, base: Path) -> bool:
    try:
        return resolved.is_relative_to(base)
    except AttributeError:
        return os.path.commonpath([str(resolved), str(base)]) == str(base)


def _resolve_in_music_dir(rel_or_abs_path: str, music_dir: Path) -> Path:
    if not rel_or_abs_path or not isinstance(rel_or_abs_path, str):
        raise ValueError("缺少有效的文件路径")
    base = music_dir.resolve()
    raw = Path(rel_or_abs_path)
    if ".." in raw.parts:
        raise ValueError("非法路径格式")
    resolved = raw.resolve() if raw.is_absolute() else (base / raw).resolve()
    if not raw.is_absolute() and not _is_within_dir(resolved, base):
        raise ValueError("安全限制：文件路径超出音乐目录范围")
    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError(f"文件不存在: {rel_or_abs_path}")
    if raw.is_absolute() and not _is_within_dir(resolved, base):
        raise ValueError("安全限制：文件路径超出音乐目录范围")
    if resolved.suffix.lower() not in AUDIO_EXTS:
        raise ValueError(f"不支持的音频文件格式: {resolved.suffix}")
    return resolved


def _resolve_authorized_track(rel_or_abs_path: str, state: _WebAppState) -> Path:
    """Resolve an audio file inside music_dir OR explicitly registered in PlaylistStore."""
    try:
        return _resolve_in_music_dir(rel_or_abs_path, state.music_dir)
    except ValueError:
        raw = Path(rel_or_abs_path)
        if not raw.is_absolute() or ".." in raw.parts:
            raise
        resolved = raw.resolve()
        if not resolved.exists() or not resolved.is_file():
            raise FileNotFoundError(f"文件不存在: {rel_or_abs_path}")
        if resolved.suffix.lower() not in AUDIO_EXTS:
            raise ValueError(f"不支持的音频文件格式: {resolved.suffix}")
        target_nfc = normalize_track_key(str(resolved))
        allowed = False
        try:
            candidates = (
                [t for p in state.playlists.list_playlists() for t in (p.get("tracks") or [])]
                + list(state.playlists.list_favorites())
                + list(state.playlists.list_recent())
            )
            cur_f = state.player.get_state().get("current_file")
            if cur_f:
                candidates.append(cur_f)
            allowed = any(normalize_track_key(str(t)) == target_nfc for t in candidates)
        except Exception:
            pass
        if not allowed:
            raise ValueError("安全限制：文件路径超出音乐目录范围")
        return resolved


def _run_osascript(script_lines: list[str], prompt: str, err_msg: str) -> str | None:
    cmd = ["osascript", "-e", "on run argv"]
    for ln in script_lines:
        cmd.extend(["-e", ln])
    cmd.extend(["-e", "end run", "--", prompt])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=120)
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        if "-128" in stderr or "User canceled" in stderr:
            return None
        raise RuntimeError(stderr or err_msg)
    return proc.stdout or ""


def _pick_folder_macos(prompt: str = "选择要导入为歌单的音乐文件夹") -> str | None:
    out = _run_osascript(["POSIX path of (choose folder with prompt (item 1 of argv))"], prompt, "无法打开文件夹选择器")
    return out.strip().rstrip("/") or None if out is not None else None


def _pick_audio_files_macos(prompt: str = "选择要添加的音频文件（可单选或多选）") -> list[str] | None:
    out = _run_osascript(
        [
            "set chosenFiles to choose file with prompt (item 1 of argv) with multiple selections allowed",
            'set outPaths to ""',
            "repeat with f in chosenFiles",
            "  set outPaths to outPaths & (POSIX path of f) & linefeed",
            "end repeat",
            "return outPaths",
        ],
        prompt,
        "无法打开文件选择器",
    )
    if out is None:
        return None
    return [ln.strip() for ln in out.splitlines() if ln.strip() and Path(ln.strip()).suffix.lower() in AUDIO_EXTS]


def _pick_m3u_file_macos(prompt: str = "选择要导入的 M3U / M3U8 歌单文件") -> str | None:
    try:
        out = _run_osascript(
            ['POSIX path of (choose file with prompt (item 1 of argv) of type {"m3u", "m3u8", "public.m3u-playlist"})'],
            prompt,
            "无法打开文件选择器",
        )
    except RuntimeError:
        out = _run_osascript(["POSIX path of (choose file with prompt (item 1 of argv))"], prompt, "无法打开文件选择器")
    return out.strip() or None if out is not None else None


def _fallback_track_meta(file_key: str, p: Path) -> dict[str, Any]:
    return {
        "file": file_key, "ext": p.suffix.lower(), "title": p.stem,
        "artist": "", "album": "", "sample_rate": 0, "bits_per_sample": 0,
        "bitrate": 0, "duration": 0, "issues": [],
    }


def _read_external_track_meta(abs_path: Path) -> dict[str, Any]:
    try:
        st = abs_path.stat()
        cache_key = (str(abs_path), st.st_mtime, st.st_size)
    except OSError:
        cache_key = None
    if cache_key is not None:
        with _EXT_META_LOCK:
            cached = _EXT_META_CACHE.get(cache_key)
            if cached is not None:
                return dict(cached)
    try:
        item = read_tags(abs_path)
        item["issues"] = detect_issues(item)
        item["file"] = str(abs_path)
    except Exception:
        item = _fallback_track_meta(str(abs_path), abs_path)
    if cache_key is not None:
        with _EXT_META_LOCK:
            if len(_EXT_META_CACHE) > 4000:
                _EXT_META_CACHE.clear()
            _EXT_META_CACHE[cache_key] = dict(item)
    return item

def _is_foobar_installed() -> bool:
    return Path("/Applications/foobar2000.app").exists()

_ENV_STATUS_LOCK = threading.Lock()
_ENV_STATUS_CACHE: tuple[float, dict[str, bool]] = (0.0, {})

def _get_cached_env_status(ttl: float = 8.0) -> dict[str, bool]:
    global _ENV_STATUS_CACHE
    now = time.monotonic()
    with _ENV_STATUS_LOCK:
        ts, cached = _ENV_STATUS_CACHE
        if cached and (now - ts) < ttl:
            return dict(cached)
    try:
        if "MusicDLClient" in globals():
            go_healthy = _lazy("MusicDLClient")(timeout=1.5).health()
        else:
            with socket.create_connection(("127.0.0.1", 8080), timeout=0.25):
                pass
            go_healthy = _lazy("MusicDLClient")(timeout=1.5).health()
    except Exception:
        go_healthy = False
    fresh = {
        "foobar_installed": _is_foobar_installed(),
        "foobar_running": _is_foobar_running(),
        "go_server_healthy": go_healthy,
    }
    with _ENV_STATUS_LOCK:
        _ENV_STATUS_CACHE = (time.monotonic(), fresh)
    return dict(fresh)

def _load_manifest(manifest_path: Path) -> dict[str, Any] | None:
    with _MANIFEST_LOCK:
        if not manifest_path.exists(): return None
        try:
            return json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError): return None

def _save_manifest(manifest_path: Path, data: dict[str, Any]) -> None:
    with _MANIFEST_LOCK:
        atomic_write_json(manifest_path, data, indent=2)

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

def _format_album_folder_name(artist: str, album: str) -> str:
    a = str(artist or "").strip()
    alb = str(album or "").strip()
    sanitize = _lazy("_sanitize_filename")
    if a and alb:
        return sanitize(f"{a} - {alb}")
    return sanitize(alb or a or "未知专辑")

_PARENS_SUFFIX_RE = re.compile(r"[\(\[（【][^\)\]）】]*[\)\]）】]")
_TRACK_PREFIX_RE = re.compile(r"^(\d{1,3})\s*-\s*")

def _ensure_fresh_library_for_matching(state: _WebAppState) -> None:
    if not state.music_dir.exists():
        return
    try:
        st = state.library.get_status()
        if not st.get("has_data") or state.library.has_stale_paths():
            state.library.sync(force_full=False)
    except Exception:
        pass

def _is_album_match(cand_album: str, expected_album: str) -> bool:
    norm_album = _lazy("_norm_album")
    ta = norm_album(expected_album)
    ca = norm_album(cand_album)
    if not ta or not ca:
        return False
    if ca == ta:
        return True
    return len(ta) >= 2 and len(ca) >= 2 and (ta in ca or ca in ta)

def _is_title_artist_match(song: dict[str, Any], title: str, artist: str) -> bool:
    norm_album = _lazy("_norm_album")
    tt = norm_album(title)
    cn = norm_album(song.get("name", ""))
    if tt and cn:
        if not (cn == tt or (len(tt) >= 2 and (tt in cn or cn in tt))):
            return False
    elif tt:
        return False
    ta = norm_album(artist)
    ca = norm_album(song.get("artist", ""))
    if ta and ca:
        if not (ca == ta or (len(ta) >= 2 and (ta in ca or ca in ta))):
            return False
    return True

def _pick_best_album_candidate(
    client: Any,
    *,
    title: str,
    artist: str,
    expected_duration: float | None,
    sources: list[str] | None,
    expected_album: str | None = None,
) -> dict[str, Any] | None:
    pool: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _add_results(results: list[dict[str, Any]] | None) -> None:
        for s in results or []:
            if "download_url" in s and not s.get("download_url"):
                continue
            key = (str(s.get("source") or ""), str(s.get("id") or s.get("download_url") or id(s)))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            pool.append(s)

    def _rank(query: str) -> list[tuple[bool, bool, bool, int, float, float, dict[str, Any]]]:
        ranked: list[tuple[bool, bool, bool, int, float, float, dict[str, Any]]] = []
        for s in pool:
            score = float(client.score_match(
                s,
                query,
                title=title or None,
                artist=artist or None,
                expected_duration=expected_duration,
                expected_album=expected_album or None,
            ))
            non_preview = not bool(s.get("preview_only", False))
            ta_ok = _is_title_artist_match(s, title, artist)
            alb_match = bool(expected_album) and ta_ok and _is_album_match(str(s.get("album") or ""), expected_album or "")
            strong_match = ta_ok and score >= 35.0
            tier = int(s.get("quality_tier") or 0)
            size_mb = float(s.get("size_mb") or 0.0)
            ranked.append((non_preview, alb_match, strong_match, tier, round(score, 1), size_mb, s))
        ranked.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4], x[5]), reverse=True)
        return ranked

    primary_query = f"{artist} {title}".strip()
    if not primary_query:
        return None
    _add_results(client.search(primary_query, sources=sources))
    ranked = _rank(primary_query)
    if ranked and ranked[0][0] and (ranked[0][1] if expected_album else ranked[0][2]):
        return ranked[0][6]

    clean_title = _PARENS_SUFFIX_RE.sub("", title).strip() or title
    clean_album = _PARENS_SUFFIX_RE.sub("", expected_album or "").strip() if expected_album else ""
    if clean_album:
        album_query = f"{artist} {clean_title} {clean_album}".strip()
        if album_query and album_query != primary_query:
            _add_results(client.search(album_query, sources=sources))
            ranked = _rank(primary_query)
            if ranked and ranked[0][0] and ranked[0][1]:
                return ranked[0][6]

    # Fallback: strip parenthetical qualifiers such as (live) / （Live）
    if clean_title and clean_title != title:
        fallback_query = f"{artist} {clean_title}".strip()
        _add_results(client.search(fallback_query, sources=sources))
        ranked = _rank(fallback_query)
    return ranked[0][6] if ranked else None

class _WebAppState:
    def __init__(
        self,
        music_dir: Path,
        manifest_path: Path = DEFAULT_MANIFEST_PATH,
        download_db_path: Path | None = None,
        library_db_path: Path | None = None,
        analytics_db_path: Path | None = None,
        playlists_path: Path | None = None,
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
        self.playlists = PlaylistStore(music_dir=music_dir, storage_path=playlists_path) if playlists_path is not None else PlaylistStore(music_dir=music_dir)
        self.downloads = DownloadQueueManager(music_dir=music_dir, db_path=download_db_path, on_complete=self._on_download_complete,)
        self._last_recent_file: str | None = None
        self._active_play_file: str | None = None
        self._active_play_meta: dict[str, Any] = {}
        self._active_play_started: float = 0.0
        self._active_play_accum: float = 0.0
        self._active_play_dur: float = 0.0
        self._play_stats_lock = threading.Lock()
        self._pin_rate_lock = threading.Lock()
        self._pin_failures: dict[str, list[float]] = {}
        self._quality_lock = threading.Lock()
        self._quality_batch: dict[str, Any] = {"running": False, "done": 0, "total": 0, "current": "", "error": None,}
        self._quality_cancel = threading.Event()
        self._album_slots_lock = threading.Lock()
        self._album_playlist_slots: dict[str, list[dict[str, Any]]] = {}
        self._album_context_lock = threading.Lock()
        self._album_context: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.player.add_listener(self._on_player_event)
        self.media_controller: Any = None
        if enable_media_controller:
            self.media_controller = _lazy("MacOSMediaController")(self.player)
            self.player.add_listener(self.media_controller.on_player_event)

    def _broadcast_sse(self, event_type: str, payload: dict[str, Any]) -> None:
        msg = json.dumps({"event": event_type, "state": payload}, ensure_ascii=False)
        with self._sse_lock:
            for q in list(self._sse_queues):
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    # Drop the oldest buffered message so slow clients stay connected instead of becoming zombies
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait(msg)
                    except queue.Full:
                        pass

    def _flush_active_play(self) -> None:
        record_args: tuple[str, dict[str, Any], float, bool, bool] | None = None
        with self._play_stats_lock:
            if not self._active_play_file:
                return
            listened = self._active_play_accum
            if self._active_play_started > 0:
                listened += max(0.0, time.monotonic() - self._active_play_started)
            if listened >= 5.0:
                dur = max(0.0, self._active_play_dur)
                completed = (dur > 0 and listened >= max(30.0, dur * 0.75)) or listened >= 180.0
                skipped = (not completed) and (listened < min(20.0, dur * 0.25 if dur > 0 else 20.0))
                record_args = (self._active_play_file, dict(self._active_play_meta), round(listened, 1), completed, skipped)
            self._active_play_file = None
            self._active_play_meta = {}
            self._active_play_started = 0.0
            self._active_play_accum = 0.0
            self._active_play_dur = 0.0
        if record_args is not None:
            file_k, meta_d, listened_s, completed_b, skipped_b = record_args
            try:
                self.analytics.record_play(file_k, meta=meta_d, listened_sec=listened_s, completed=completed_b, skipped=skipped_b)
            except Exception:
                pass

    def _on_player_event(self, event_type: str, snapshot: dict[str, Any]) -> None:
        cur = snapshot.get("current_file")
        status = snapshot.get("status")
        record_recent_file: str | None = None
        need_flush = False
        if event_type == "track_changed":
            with self._play_stats_lock:
                if cur and cur != self._active_play_file:
                    need_flush = bool(self._active_play_file and (self._active_play_started > 0 or self._active_play_accum > 0))
            if need_flush:
                self._flush_active_play()
            with self._play_stats_lock:
                if cur and cur != self._active_play_file:
                    self._active_play_file = str(cur)
                    self._active_play_meta = dict(snapshot.get("track") or {})
                    self._active_play_accum = 0.0
                    self._active_play_started = time.monotonic() if status == "playing" else 0.0
                    self._active_play_dur = float(snapshot.get("duration") or 0.0)
                elif cur == self._active_play_file:
                    if status == "playing" and self._active_play_started <= 0:
                        self._active_play_started = time.monotonic()
                    elif status != "playing" and self._active_play_started > 0:
                        self._active_play_accum += max(0.0, time.monotonic() - self._active_play_started)
                        self._active_play_started = 0.0
                if cur and cur != self._last_recent_file:
                    self._last_recent_file = str(cur)
                    record_recent_file = str(cur)
            if record_recent_file:
                try:
                    self.playlists.record_recent(record_recent_file)
                except Exception:
                    pass
        elif event_type == "playback_ready":
            with self._play_stats_lock:
                if cur == self._active_play_file:
                    self._active_play_dur = float(snapshot.get("duration") or self._active_play_dur)
                    if status == "playing" and self._active_play_started <= 0:
                        self._active_play_started = time.monotonic()
        elif event_type == "state_changed":
            if status == "stopped":
                self._flush_active_play()
            elif status == "paused":
                with self._play_stats_lock:
                    if self._active_play_file and self._active_play_started > 0:
                        self._active_play_accum += max(0.0, time.monotonic() - self._active_play_started)
                        self._active_play_started = 0.0
            elif status == "playing":
                with self._play_stats_lock:
                    if self._active_play_file and self._active_play_started <= 0:
                        self._active_play_started = time.monotonic()
        self._broadcast_sse(event_type, snapshot)

    def _insert_track_into_playlist_ordered(self, pl_id: str, rel: str, stem: str) -> bool:
        stem_nfc = unicodedata.normalize("NFC", stem)
        rel_nfc = unicodedata.normalize("NFC", rel)
        with self._album_slots_lock:
            slots = self._album_playlist_slots.get(pl_id)
            if slots is not None:
                matched_idx = -1
                for idx, slot in enumerate(slots):
                    if slot.get("stem") == stem_nfc:
                        slot["file"] = rel
                        matched_idx = idx
                        break
                if matched_idx >= 0:
                    slot_files = [str(s["file"]) for s in slots if s.get("file")]
                    if all(s.get("file") for s in slots):
                        self._album_playlist_slots.pop(pl_id, None)
                    pl = self.playlists.get_playlist(pl_id)
                    if pl is not None:
                        tracks = list(pl.get("tracks") or [])
                        if any(unicodedata.normalize("NFC", t) == rel_nfc for t in tracks):
                            return False
                        slot_order = {unicodedata.normalize("NFC", str(s.get("file") or "")): i for i, s in enumerate(slots) if s.get("file")}
                        insert_at = len(tracks)
                        for i, existing in enumerate(tracks):
                            ex_pos = slot_order.get(unicodedata.normalize("NFC", existing))
                            if ex_pos is not None and ex_pos > matched_idx:
                                insert_at = i
                                break
                        tracks.insert(insert_at, rel)
                        self.playlists.set_tracks(pl_id, tracks)
                        return True
                    self.playlists.set_tracks(pl_id, slot_files)
                    return True
            m_new = _TRACK_PREFIX_RE.match(stem_nfc)
            if m_new:
                new_num = int(m_new.group(1))
                pl = self.playlists.get_playlist(pl_id)
                if pl is not None:
                    tracks = list(pl.get("tracks") or [])
                    if any(unicodedata.normalize("NFC", t) == rel_nfc for t in tracks):
                        return False
                    insert_at = len(tracks)
                    for i, existing in enumerate(tracks):
                        ex_stem = unicodedata.normalize("NFC", Path(existing).stem)
                        m_ex = _TRACK_PREFIX_RE.match(ex_stem)
                        if m_ex and int(m_ex.group(1)) > new_num:
                            insert_at = i
                            break
                    tracks.insert(insert_at, rel)
                    self.playlists.set_tracks(pl_id, tracks)
                    return True
        res = self.playlists.add_tracks(pl_id, [rel])
        return res.get("added", 0) > 0

    _MAX_ALBUM_CONTEXT = 16

    def _register_album_context(
        self,
        resolved_dir: Path,
        *,
        album_name: str = "",
        album_artist: str = "",
        album_year: str = "",
        cover_url: str = "",
    ) -> None:
        key = str(resolved_dir.resolve())
        with self._album_context_lock:
            prev = self._album_context.get(key)
            same_cover = prev is not None and prev.get("cover_url") == cover_url
            self._album_context[key] = {
                "album_name": album_name,
                "album_artist": album_artist,
                "album_year": album_year,
                "cover_url": cover_url,
                "cover_bytes": prev.get("cover_bytes") if same_cover else None,
                "cover_failed": prev.get("cover_failed", False) if same_cover else False,
            }
            self._album_context.move_to_end(key)
            while len(self._album_context) > self._MAX_ALBUM_CONTEXT:
                self._album_context.popitem(last=False)

    def _get_album_context_for_dir(self, dir_path: Path) -> dict[str, Any] | None:
        key = str(dir_path.resolve())
        with self._album_context_lock:
            ctx = self._album_context.get(key)
            if ctx is None:
                return None
            self._album_context.move_to_end(key)
            cover_url = str(ctx.get("cover_url") or "").strip()
            cover_bytes = ctx.get("cover_bytes")
            cover_failed = bool(ctx.get("cover_failed"))
            snapshot = dict(ctx)
        if cover_url and cover_bytes is None and not cover_failed:
            fetched: bytes | None = None
            try:
                with _lazy("httpx").Client(timeout=10.0) as client:
                    fetched = _lazy("download_cover")(cover_url, client)
            except Exception:
                fetched = None
            with self._album_context_lock:
                cur = self._album_context.get(key)
                if cur is not None and cur.get("cover_url") == cover_url:
                    if fetched:
                        cur["cover_bytes"] = fetched
                        cur["cover_failed"] = False
                    else:
                        cur["cover_failed"] = True
                    snapshot = dict(cur)
                elif fetched:
                    snapshot["cover_bytes"] = fetched
        return snapshot

    def _on_download_complete(self, saved_path: Path, play_after: bool) -> tuple[str, bool, str]:
        summary = ""
        resolved_saved = saved_path.resolve()
        resolved_base = self.music_dir.resolve()
        try:
            rel_path = resolved_saved.relative_to(resolved_base)
            in_music_dir = True
            rel = rel_path.as_posix()
        except ValueError:
            rel_path = None
            in_music_dir = False
            rel = str(resolved_saved)
        if in_music_dir:
            try:
                album_ctx = self._get_album_context_for_dir(resolved_saved.parent)
                cover_bytes = album_ctx.get("cover_bytes") if album_ctx else None
                pp = _lazy("postprocess_track")(
                    saved_path,
                    library=self.library,
                    check_quality=False,
                    cover_bytes=cover_bytes,
                    force_cover=bool(cover_bytes),
                    album_override=(album_ctx.get("album_name") or None) if album_ctx else None,
                    albumartist_override=(album_ctx.get("album_artist") or None) if album_ctx else None,
                    date_override=(album_ctx.get("album_year") or None) if album_ctx else None,
                )
                summary = str(pp.get("summary") or "")
            except Exception:
                try:
                    self.library.upsert_track(saved_path)
                except Exception: pass
            try:
                _upsert_manifest_track(self, saved_path)
            except Exception: pass
        updated_playlists: list[str] = []
        if in_music_dir and rel_path is not None:
            try:
                parts = rel_path.parts
                target_pl_names: set[str] = set()
                if len(parts) == 1 or (parts and parts[0] == "单曲"):
                    if self.music_dir.name.strip():
                        target_pl_names.add(self.music_dir.name.strip())
                elif len(parts) >= 2 and parts[0] == "专辑":
                    target_pl_names.add(parts[1].strip())
                if target_pl_names:
                    for pl in self.playlists.list_playlists():
                        if str(pl.get("name") or "").strip() in target_pl_names:
                            pl_id = str(pl["id"])
                            if self._insert_track_into_playlist_ordered(pl_id, rel, saved_path.stem):
                                updated_playlists.append(pl_id)
            except Exception: pass
        self._broadcast_sse("downloads_changed", {"ts": time.time(), "file": rel, "updated_playlists": updated_playlists})
        played = False
        if play_after and in_music_dir:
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
            result.append(_read_external_track_meta(raw_p.resolve()) if raw_p.is_file() else _fallback_track_meta(rel, raw_p))
            continue
        base_name = rel.rsplit("/", 1)[-1]
        meta = (
            by_file.get(rel) or by_file.get(unicodedata.normalize("NFC", rel))
            or by_file.get(base_name) or by_file.get(unicodedata.normalize("NFC", base_name))
        )
        if meta:
            result.append({**meta, "file": rel})
            continue
        p = state.music_dir / rel
        disk_p = p if p.is_file() else next(
            (alt for form in ("NFC", "NFD") if (alt := Path(unicodedata.normalize(form, str(p)))).is_file()),
            None,
        )
        result.append({**_read_external_track_meta(disk_p.resolve()), "file": rel} if disk_p else _fallback_track_meta(rel, p))
    return result

def _upsert_manifest_track(state: _WebAppState, resolved: Path, file_key: str | None = None,) -> dict[str, Any]:
    updated_item = read_tags(resolved)
    rel_name = resolved.resolve().relative_to(state.music_dir.resolve()).as_posix()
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

        def _send_bytes(self, raw: bytes, content_type: str, status: int = HTTPStatus.OK, cache_control: str = "no-store", etag: str | None = None) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", cache_control)
                if etag:
                    self.send_header("ETag", etag)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError): return

        def _send_416(self, file_size: int) -> None:
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{file_size}")
            self.end_headers()

        def _send_audio_file(self, resolved: Path) -> None:
            mime = _AUDIO_MIME_MAP.get(resolved.suffix.lower()) or mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
            file_size = resolved.stat().st_size
            range_header = self.headers.get("Range")
            start, end, status = 0, file_size - 1, HTTPStatus.OK
            if range_header:
                m = None if (file_size == 0 or "," in range_header) else re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
                if not m or (not m.group(1) and not m.group(2)):
                    return self._send_416(file_size)
                s_raw, e_raw = m.group(1), m.group(2)
                if not s_raw:
                    suffix_len = int(e_raw)
                    if suffix_len <= 0:
                        return self._send_416(file_size)
                    start = max(0, file_size - suffix_len)
                else:
                    start = int(s_raw)
                    end = int(e_raw) if e_raw else file_size - 1
                end = min(end, file_size - 1)
                if start >= file_size or start > end:
                    return self._send_416(file_size)
                status = HTTPStatus.PARTIAL_CONTENT
            content_length = (end - start + 1) if file_size > 0 else 0
            try:
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(content_length))
                self.send_header("Cache-Control", "no-store")
                if status == HTTPStatus.PARTIAL_CONTENT:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.end_headers()
                if self.command == "HEAD" or content_length == 0:
                    return
                with resolved.open("rb") as f:
                    f.seek(start)
                    remaining = content_length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                return

        def _send_wav_stream(self, resolved: Path, target_rate: int | None, start_sec: float) -> None:
            try:
                with contextlib.closing(transcode_wav_stream(resolved, target_rate=target_rate, start_sec=start_sec)) as gen:
                    first = next(gen, None)
                    if first is None:
                        return self._send_json({"error": "音频转码失败"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if self.command == "HEAD":
                        return
                    if first:
                        self.wfile.write(first)
                    for chunk in gen:
                        if chunk:
                            self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as exc:
                try:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                except Exception:
                    pass

        def _send_html(self, path: Path) -> None:
            if not path.exists(): return self._send_json({"error": "UI 模板文件不存在"}, status=HTTPStatus.NOT_FOUND)
            raw = path.read_bytes()
            # 把已保存的主题直接注入 <html data-theme="...">，避免启动时先闪一下默认主题；
            # data-theme-saved="1" 表示这是用户保存过的选择（以服务端为准，不受 WKWebView localStorage 影响）
            if path == UI_HTML_PATH:
                theme = _load_ui_state().get("theme")
                if theme in ("dark", "light", "system"):
                    raw = raw.replace(
                        b'<html lang="zh-CN" data-theme="dark">',
                        f'<html lang="zh-CN" data-theme="{theme}" data-theme-saved="1">'.encode("utf-8"),
                        1,
                    )
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _verify_remote_pin(self, req_pin: str) -> tuple[bool, HTTPStatus | None, str | None]:
            """Verify remote PIN with rate limiting. Returns (ok, error_status, error_message)."""
            client_ip = self.client_address[0] if self.client_address else "unknown"
            now_ts = time.monotonic()
            with state._pin_rate_lock:
                recent_fails = [t for t in state._pin_failures.get(client_ip, []) if now_ts - t < 60.0]
                state._pin_failures[client_ip] = recent_fails
                if len(recent_fails) >= 5:
                    return False, HTTPStatus.TOO_MANY_REQUESTS, "尝试次数过多，请 60 秒后重试"
            if not req_pin:
                with state._pin_rate_lock:
                    state._pin_failures.setdefault(client_ip, []).append(now_ts)
                return False, HTTPStatus.UNAUTHORIZED, "PIN 校验失败"
            # Use hmac.compare_digest with UTF-8 encoding to handle non-ASCII safely
            if not hmac.compare_digest(req_pin.encode('utf-8'), state.remote_pin.encode('utf-8')):
                with state._pin_rate_lock:
                    state._pin_failures.setdefault(client_ip, []).append(now_ts)
                return False, HTTPStatus.UNAUTHORIZED, "PIN 校验失败"
            with state._pin_rate_lock:
                state._pin_failures.pop(client_ip, None)
            return True, None, None

        def _is_loopback(self) -> bool:
            client_ip = (self.client_address[0] if self.client_address else "")
            return client_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost")

        def _is_allowed_local_origin(self) -> bool:
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            if host_hdr:
                host_only = host_hdr.rsplit(":", 1)[0].strip("[]") if (":" in host_hdr and not host_hdr.endswith("]")) else host_hdr.strip("[]")
                if host_only not in ("127.0.0.1", "localhost", "::1"):
                    return False
            sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site == "cross-site":
                return False
            origin = (self.headers.get("Origin") or "").strip().lower()
            # Reject Origin: null on POST requests (CSRF protection)
            if self.command == "POST" and origin == "null":
                return False
            if origin and origin != "null":
                op = urlparse(origin)
                if op.hostname not in ("127.0.0.1", "localhost", "::1"):
                    return False
            return True

        def do_HEAD(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if path in ("/", "/index.html"):
                if not self._is_loopback() or not self._is_allowed_local_origin():
                    self.send_response(HTTPStatus.FORBIDDEN)
                    self.end_headers()
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                return
            self.do_GET()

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

        @staticmethod
        def _qs_str(qs: dict[str, list[str]], key: str, default: str = "") -> str:
            return (qs.get(key, [default])[0] or default).strip()

        @staticmethod
        def _qs_bool(qs: dict[str, list[str]], key: str, default: bool = False) -> bool:
            d = "1" if default else "0"
            return (qs.get(key, [d])[0] or d).lower() in ("1", "true", "yes")

        @staticmethod
        def _qs_int(qs: dict[str, list[str]], key: str, default: int, lo: int | None = None, hi: int | None = None) -> int:
            try:
                v = int(qs.get(key, [str(default)])[0] or default)
            except (TypeError, ValueError):
                return default
            if lo is not None:
                v = max(lo, v)
            if hi is not None:
                v = min(hi, v)
            return v

        def _ensure_lib_synced(self, force: bool = False) -> None:
            if (force or not state.library.get_status()["has_data"]) and state.music_dir.exists():
                state.library.sync(force_full=force)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path, qs = parsed.path, parse_qs(parsed.query)
            if path not in ("/remote", "/api/remote/cover"):
                if not self._is_loopback():
                    return self._send_json({"error": "仅允许本机访问，局域网请使用 /remote"}, status=HTTPStatus.FORBIDDEN)
                if not self._is_allowed_local_origin():
                    return self._send_json({"error": "安全限制：拒绝非法 Host/Origin 请求"}, status=HTTPStatus.FORBIDDEN)
            try:
                if path in ("/", "/index.html"):
                    return self._send_html(UI_HTML_PATH)
                if path == "/remote":
                    return self._send_bytes(_REMOTE_HTML.encode("utf-8"), "text/html; charset=utf-8")
                if path == "/api/remote/cover":
                    req_pin = (self.headers.get("X-Remote-Pin") or self._qs_str(qs, "pin")).strip()
                    ok, err_status, err_msg = self._verify_remote_pin(req_pin)
                    if not ok:
                        return self._send_json({"error": err_msg}, status=err_status)
                    cover = extract_cover(_resolve_authorized_track(self._qs_str(qs, "file"), state))
                    if cover is None:
                        return self._send_json({"error": "无封面"}, status=HTTPStatus.NOT_FOUND)
                    return self._send_bytes(cover[0], cover[1], cache_control="private, max-age=300")
                if path == "/api/events":
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    sub_q: queue.Queue[str] = queue.Queue(maxsize=32)
                    with state._sse_lock:
                        state._sse_queues.append(sub_q)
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
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        with state._sse_lock:
                            with contextlib.suppress(ValueError):
                                state._sse_queues.remove(sub_q)
                    return
                if path == "/api/status":
                    env_s, lib_s = _get_cached_env_status(), state.library.get_status()
                    return self._send_json({
                        "music_dir": str(state.music_dir), "music_dir_exists": state.music_dir.exists(),
                        "foobar_installed": env_s["foobar_installed"], "foobar_running": env_s["foobar_running"],
                        "go_server_healthy": env_s["go_server_healthy"], "manifest_exists": lib_s["has_data"],
                        "total_tracks": lib_s["total_tracks"], "flagged_tracks": lib_s["flagged_tracks"], "scanned_at": lib_s["scanned_at"],
                    })
                if path == "/api/remote/info":
                    lan_ip = _detect_lan_ip()
                    return self._send_json({"lan_ip": lan_ip, "port": state.server_port, "url": f"{'http'}://{lan_ip}:{state.server_port}/remote", "pin": state.remote_pin})
                if path == "/api/library":
                    self._ensure_lib_synced(self._qs_bool(qs, "rescan"))
                    return self._send_json(state.library.query_tracks(
                        q=self._qs_str(qs, "q"), issue_only=self._qs_bool(qs, "issue_only"),
                        ext=self._qs_str(qs, "ext").lower(), issue=self._qs_str(qs, "issue"),
                        genre=self._qs_str(qs, "genre"), year=self._qs_str(qs, "year"),
                        min_sample_rate=self._qs_int(qs, "min_sr", 0, lo=0),
                        verdict=self._qs_str(qs, "verdict"),
                        limit=self._qs_int(qs, "limit", 100, 1, 20000), offset=self._qs_int(qs, "offset", 0, lo=0),
                    ))
                if path in ("/api/library/facets", "/api/library/duplicates"):
                    self._ensure_lib_synced()
                    return self._send_json(state.library.list_facets() if path.endswith("facets") else state.library.find_duplicates())
                if path == "/api/download/dirs":
                    singles_dir, albums_dir = state.downloads.default_singles_dir(), state.music_dir / "专辑"
                    existing_albums: list[str] = []
                    if albums_dir.is_dir():
                        with contextlib.suppress(OSError):
                            existing_albums = sorted([p.name for p in albums_dir.iterdir() if p.is_dir() and not p.name.startswith(".")], key=str.lower)
                    return self._send_json({
                        "music_dir": str(state.music_dir), "music_dir_exists": state.music_dir.exists(),
                        "singles_dir": str(singles_dir), "albums_dir": str(albums_dir),
                        "default_target_dir": "单曲" if singles_dir != state.music_dir else "", "existing_albums": existing_albums,
                    })
                if path == "/api/download/status":
                    job = state.downloads.get_job(self._qs_str(qs, "job_id"))
                    return self._send_json(job) if job is not None else self._send_json({"error": "下载任务不存在或已过期"}, status=HTTPStatus.NOT_FOUND)
                if path == "/api/playlists/smart/get":
                    sid = self._qs_str(qs, "id")
                    defs = {d[0]: (d[1], d[2]) for d in state.library._smart_playlist_defs()}
                    if sid not in defs:
                        return self._send_json({"error": "智能歌单不存在"}, status=HTTPStatus.NOT_FOUND)
                    tracks = state.library.get_smart_playlist_tracks(sid)
                    return self._send_json({"id": sid, "name": defs[sid][0], "description": defs[sid][1], "track_count": len(tracks), "tracks": tracks})
                if path == "/api/playlists/get":
                    pl = state.playlists.get_playlist(self._qs_str(qs, "id"))
                    if pl is None:
                        return self._send_json({"error": "歌单不存在"}, status=HTTPStatus.NOT_FOUND)
                    tracks = _enrich_tracks(pl["tracks"], state)
                    return self._send_json({"id": pl["id"], "name": pl["name"], "source": pl["source"], "updated_at": pl["updated_at"], "track_count": len(tracks), "tracks": tracks})
                if path == "/api/playlists/export":
                    try:
                        name, content = state.playlists.export_m3u8(self._qs_str(qs, "id"))
                    except FileNotFoundError:
                        return self._send_json({"error": "歌单不存在"}, status=HTTPStatus.NOT_FOUND)
                    raw = content.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "audio/x-mpegurl; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Content-Disposition", f"attachment; filename=\"playlist.m3u8\"; filename*=UTF-8''{quote(name or 'playlist')}.m3u8")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if path == "/api/cover":
                    resolved = _resolve_authorized_track(self._qs_str(qs, "file"), state)
                    try:
                        st_m = resolved.stat()
                        etag = f'"{st_m.st_mtime_ns:x}-{st_m.st_size:x}"'
                    except OSError:
                        etag = None
                    if etag and (self.headers.get("If-None-Match") or "").strip() == etag:
                        self.send_response(HTTPStatus.NOT_MODIFIED)
                        self.send_header("ETag", etag)
                        self.send_header("Cache-Control", "no-cache")
                        self.end_headers()
                        return
                    cover = extract_cover(resolved)
                    if cover is None:
                        return self._send_json({"error": "无封面"}, status=HTTPStatus.NOT_FOUND)
                    return self._send_bytes(cover[0], cover[1], cache_control="no-cache", etag=etag)
                if path == "/api/lyrics":
                    resolved = _resolve_authorized_track(self._qs_str(qs, "file"), state)
                    return self._send_json(_lazy("fetch_track_lyrics")(resolved, fetch_online=self._qs_bool(qs, "fetch", True), force=self._qs_bool(qs, "force"), save_lrc=True))
                if path == "/api/audio":
                    resolved = _resolve_authorized_track(self._qs_str(qs, "file"), state)
                    try:
                        start_sec = max(0.0, float(self._qs_str(qs, "start", "0")))
                    except ValueError:
                        start_sec = 0.0
                    rate_raw = self._qs_str(qs, "rate")
                    target_rate = self._qs_int(qs, "rate", 0) or None if rate_raw else None
                    if resolved.suffix.lower() == ".dsf" or self._qs_bool(qs, "resample"):
                        return self._send_wav_stream(resolved, target_rate=target_rate, start_sec=start_sec)
                    return self._send_audio_file(resolved)
                if path == "/api/quality/summary":
                    summary = state.library.get_quality_summary()
                    with state._quality_lock:
                        summary["batch"] = dict(state._quality_batch)
                    return self._send_json(summary)
                if path == "/api/quality/batch/status":
                    with state._quality_lock:
                        return self._send_json(dict(state._quality_batch))
                simple_get = {
                    "/api/analytics/report": lambda: state.analytics.get_report(days=self._qs_int(qs, "days", 365, 1, 3650)),
                    "/api/discover/daily": lambda: {"tracks": state.analytics.get_daily_recommendations(state.library, limit=self._qs_int(qs, "limit", 20, 1, 100))},
                    "/api/discover/radio": lambda: {"tracks": state.analytics.get_personal_radio(state.library, seed_file=self._qs_str(qs, "seed") or None, limit=self._qs_int(qs, "limit", 25, 1, 100))},
                    "/api/tags/backups": lambda: {"backups": list_tag_backups(limit=self._qs_int(qs, "limit", 50, 1, 200))},
                    "/api/sources/health": lambda: {"sources": state.source_health.summary()},
                    "/api/ui/state": _load_ui_state,
                    "/api/library/albums": lambda: (lambda a: {"albums": a, "total": len(a)})(state.library.list_albums(q=self._qs_str(qs, "q"), sort=self._qs_str(qs, "sort", "name"))),
                    "/api/library/album": lambda: (lambda alb, art: {"album": alb, "artist": art, "tracks": state.library.get_album_tracks(alb, artist=art)})(self._qs_str(qs, "name"), self._qs_str(qs, "artist") or None),
                    "/api/library/artists": lambda: (lambda a: {"artists": a, "total": len(a)})(state.library.list_artists(q=self._qs_str(qs, "q"))),
                    "/api/library/artist": lambda: state.library.get_artist_detail(self._qs_str(qs, "name")),
                    "/api/downloads": lambda: {"jobs": state.downloads.list_jobs(limit=self._qs_int(qs, "limit", 100, 1, 500)), "counts": state.downloads.counts()},
                    "/api/player/state": state.player.get_state,
                    "/api/player/saved": lambda: state.player.load_playback_state() or {},
                    "/api/player/eq-presets": lambda: {"bands": list(EQ_BANDS), "presets": EQ_PRESETS},
                    "/api/playlists/smart": lambda: {"playlists": state.library.list_smart_playlists()},
                    "/api/player/devices": lambda: {"devices": list_output_devices()},
                    "/api/playlists": lambda: {"playlists": state.playlists.list_playlists()},
                    "/api/favorites": lambda: (lambda f: {"files": f, "tracks": _enrich_tracks(f, state)})(state.playlists.list_favorites()),
                    "/api/recent": lambda: (lambda f: {"files": f, "tracks": _enrich_tracks(f, state)})(state.playlists.list_recent()),
                }
                handler_fn = simple_get.get(path)
                if handler_fn is not None:
                    return self._send_json(handler_fn())
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN if "安全限制" in str(exc) else HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if not self._is_loopback() and path != "/api/remote/cmd":
                return self._send_json({"error": "仅允许本机访问，局域网请使用 /remote"}, status=HTTPStatus.FORBIDDEN)
            if path != "/api/remote/cmd" and not self._is_allowed_local_origin():
                return self._send_json({"error": "安全限制：拒绝非法 Host/Origin 请求"}, status=HTTPStatus.FORBIDDEN)
            # Reject simple cross-origin form/text-plain POST CSRF payloads on local routes
            if path != "/api/remote/cmd":
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                clen = int(self.headers.get("Content-Length") or "0") if str(self.headers.get("Content-Length") or "0").isdigit() else 0
                if clen > 0 and ctype != "application/json":
                    return self._send_json({"error": "Content-Type 必须为 application/json"}, status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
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
                        client = _lazy("PyMusicDLClient")(sources=sources, search_size_per_source=5)
                        results = client.search(query, sources=sources)
                        for song in results:
                            score = float(client.score_match(song, query))
                            tier = int(song.get("quality_tier") or 0)
                            scored.append((tier, score, song))
                    else:
                        go_client = _lazy("MusicDLClient")()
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
                    song = cached["song"]
                    engine = cached["engine"]
                    raw_target_dir = str(body.get("target_dir") or "").strip()
                    save_mode = str(body.get("save_mode") or "").strip().lower()
                    if save_mode == "album" and not raw_target_dir:
                        album_val = str(song.get("album") or "").strip()
                        artist_val = str(song.get("artist") or "").strip()
                        if album_val:
                            raw_target_dir = f"专辑/{_format_album_folder_name(artist_val, album_val)}"
                    elif save_mode == "singles":
                        raw_target_dir = ""
                    if (not raw_target_dir or not Path(raw_target_dir).is_absolute()) and not state.music_dir.exists():
                        return self._send_json({"error": f"音乐目录未挂载或不存在: {state.music_dir}"}, status=HTTPStatus.BAD_REQUEST,)
                    try:
                        state.downloads.resolve_target_dir(raw_target_dir)
                    except (ValueError, RuntimeError) as exc:
                        return self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    custom_filename = body.get("filename")
                    sanitize = _lazy("_sanitize_filename")
                    if custom_filename and isinstance(custom_filename, str): filename = sanitize(custom_filename.strip())
                    else:
                        artist = str(song.get("artist") or "").strip()
                        name = str(song.get("name") or "").strip()
                        base_name = f"{artist} - {name}" if artist and name else (name or artist or "track")
                        filename = sanitize(base_name)
                    do_play = bool(body.get("play_after", False) or body.get("play_in_foobar", False))
                    meta = {
                        "title": str(song.get("name") or song.get("title") or "").strip(),
                        "artist": str(song.get("artist") or "").strip(),
                        "album": str(song.get("album") or "").strip(),
                        "source": str(song.get("source") or "").strip(),
                        "quality_label": str(song.get("quality") or song.get("ext") or "").strip(),
                    }
                    job = state.downloads.enqueue(candidate_id=cid, engine=engine, song=song, filename=filename, play_after=do_play, meta=meta, target_dir=raw_target_dir,)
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
                    if playlist_id and not playlist_id.startswith("__") and not isinstance(queue_files, list):
                        pl = state.playlists.get_playlist(playlist_id)
                        if pl is not None: queue_files = pl["tracks"]
                    if not isinstance(queue_files, list): queue_files = None
                    if not file_key and queue_files:
                        idx = int(queue_index or 0)
                        idx = max(0, min(idx, len(queue_files) - 1))
                        file_key = str(queue_files[idx])
                        queue_index = idx
                    st = state.player.play(file_key, queue_files=queue_files, queue_index=int(queue_index) if queue_index is not None else None, playlist_id=playlist_id or None,)
                    if st.get("current_file"):
                        try:
                            state.playlists.record_recent(str(st["current_file"]))
                        except Exception: pass
                    return self._send_json({"ok": True, "state": st})
                simple_player = {
                    "/api/player/pause": lambda: state.player.toggle_pause(body.get("paused") if isinstance(body.get("paused"), bool) else None),
                    "/api/player/stop": state.player.stop,
                    "/api/player/seek": lambda: state.player.seek(float(body.get("position") or 0.0)),
                    "/api/player/next": state.player.next_track,
                    "/api/player/prev": state.player.prev_track,
                    "/api/player/volume": lambda: state.player.set_volume(volume=float(body["volume"]) if body.get("volume") is not None else None, muted=bool(body["muted"]) if body.get("muted") is not None else None),
                    "/api/player/mode": lambda: state.player.set_mode(str(body.get("mode") or "order")),
                    "/api/player/sleep-timer": lambda: state.player.set_sleep_timer(minutes=float(body["minutes"]) if body.get("minutes") is not None else None, after_track=bool(body.get("after_track", False))),
                    "/api/player/queue/clear": state.player.clear_queue,
                }
                if path in simple_player:
                    return self._send_json({"ok": True, "state": simple_player[path]()})
                if path == "/api/app/show":
                    if state.menubar is not None:
                        with contextlib.suppress(Exception):
                            state.menubar.show_window()
                    return self._send_json({"ok": True})
                if path == "/api/ui/state":
                    with contextlib.suppress(Exception):
                        _patch_ui_state(body)
                    return self._send_json({"ok": True})
                if path == "/api/player/config":
                    has_dev, raw_dev = "device_name" in body, body.get("device_name")
                    st = state.player.update_config(
                        device_name=str(raw_dev) if (has_dev and raw_dev) else None,
                        clear_device=(has_dev and (raw_dev is None or not str(raw_dev).strip())),
                        **{k: bool(body[k]) for k in ("resample_enabled", "auto_switch_rate", "gapless_enabled", "exclusive_mode", "eq_enabled") if k in body},
                        **({"eq_gains": body["eq_gains"]} if "eq_gains" in body else {}),
                        **{k: fn(body[k]) for k, fn in (("replaygain_mode", str), ("eq_preamp_db", float), ("target_sample_rate", int), ("buffer_ms", int), ("max_volume", float)) if body.get(k) is not None},
                    )
                    return self._send_json({"ok": True, "state": st})
                if path in ("/api/player/queue/add", "/api/player/queue/next"):
                    files = body.get("files")
                    if not isinstance(files, list) or not files:
                        return self._send_json({"error": "files 必须为非空数组"}, status=HTTPStatus.BAD_REQUEST)
                    fn = state.player.add_to_queue if path.endswith("add") else state.player.play_next
                    return self._send_json({"ok": True, "state": fn([str(f) for f in files if f])})
                if path == "/api/player/queue/remove":
                    try:
                        idx = int(body.get("index"))
                    except (TypeError, ValueError):
                        return self._send_json({"error": "index 必须为整数"}, status=HTTPStatus.BAD_REQUEST)
                    return self._send_json({"ok": True, "state": state.player.remove_from_queue(idx)})
                if path in ("/api/player/queue/move", "/api/playlists/reorder", "/api/playlists/reorder-list"):
                    try:
                        fi, ti = int(body.get("from_index")), int(body.get("to_index"))
                    except (TypeError, ValueError):
                        return self._send_json({"error": "from_index/to_index 必须为整数"}, status=HTTPStatus.BAD_REQUEST)
                    if path == "/api/player/queue/move":
                        return self._send_json({"ok": True, "state": state.player.move_queue_item(fi, ti)})
                    if path == "/api/playlists/reorder":
                        return self._send_json({"ok": True, "playlist": state.playlists.reorder_tracks(str(body.get("id") or ""), fi, ti)})
                    return self._send_json({"ok": True, "playlists": state.playlists.reorder_playlists(fi, ti)})
                if path in ("/api/favorites/toggle", "/api/recent/record"):
                    file_key = str(body.get("file") or "").strip()
                    if not file_key:
                        return self._send_json({"error": "缺少文件路径"}, status=HTTPStatus.BAD_REQUEST)
                    if path.endswith("record"):
                        state.playlists.record_recent(file_key)
                        return self._send_json({"ok": True})
                    favorited, files = state.playlists.toggle_favorite(file_key)
                    return self._send_json({"ok": True, "favorited": favorited, "files": files})
                if path == "/api/recent/clear":
                    state.playlists.clear_recent()
                    return self._send_json({"ok": True})
                if path == "/api/playlists/create":
                    tracks = body.get("tracks") if isinstance(body.get("tracks"), list) else None
                    return self._send_json({"ok": True, "playlist": state.playlists.create_playlist(str(body.get("name") or ""), tracks=tracks)})
                if path == "/api/playlists/rename":
                    return self._send_json({"ok": True, "playlist": state.playlists.rename_playlist(str(body.get("id") or ""), str(body.get("name") or ""))})
                if path == "/api/playlists/delete":
                    state.playlists.delete_playlist(str(body.get("id") or ""))
                    return self._send_json({"ok": True})
                if path == "/api/playlists/add-tracks":
                    files = body.get("files")
                    if not isinstance(files, list) or not files:
                        return self._send_json({"error": "files 必须为非空数组"}, status=HTTPStatus.BAD_REQUEST)
                    return self._send_json({"ok": True, "playlist": state.playlists.add_tracks(str(body.get("id") or ""), [str(f) for f in files if f])})
                if path == "/api/playlists/remove-tracks":
                    files = body.get("files") if isinstance(body.get("files"), list) else None
                    indices = body.get("indices") if isinstance(body.get("indices"), list) else None
                    return self._send_json({"ok": True, "playlist": state.playlists.remove_tracks(str(body.get("id") or ""), files=files, indices=indices)})
                if path == "/api/playlists/prune":
                    return self._send_json({"ok": True, **state.playlists.prune_missing_tracks(str(body.get("id") or ""))})
                if path == "/api/playlists/sync-library":
                    state.library.sync()
                    return self._send_json({"ok": True, **state.playlists.sync_with_library(str(body.get("id") or ""))})
                if path == "/api/playlists/import-m3u":
                    raw_path = str(body.get("path") or "").strip()
                    if not raw_path:
                        picked = _pick_m3u_file_macos()
                        if not picked:
                            return self._send_json({"ok": True, "cancelled": True})
                        raw_path = picked
                    m3u_p = Path(raw_path).expanduser().resolve()
                    tracks, skipped = parse_m3u_file(m3u_p, music_dir=state.music_dir)
                    pl_name = str(body.get("name") or "").strip() or m3u_p.stem
                    created = state.playlists.create_playlist(pl_name, tracks=tracks, source="m3u8")
                    return self._send_json({"ok": True, "playlist": created, "added": len(tracks), "skipped": skipped})
                if path == "/api/fs/pick-folder":
                    prompt_txt = str(body.get("prompt") or "").strip()
                    pick_only = bool(body.get("pick_only", False))
                    chosen = _pick_folder_macos(prompt_txt) if prompt_txt else _pick_folder_macos()
                    if not chosen: return self._send_json({"ok": True, "cancelled": True})
                    rel_path = ""
                    try:
                        rel_path = Path(chosen).resolve().relative_to(state.music_dir.resolve()).as_posix()
                    except ValueError:
                        rel_path = ""
                    if pick_only:
                        return self._send_json({"ok": True, "cancelled": False, "path": chosen, "name": Path(chosen).name, "relative_path": rel_path})
                    files = scan_folder_audio_files(chosen, music_dir=state.music_dir, recursive=True)
                    self._send_json({"ok": True, "cancelled": False, "path": chosen, "name": Path(chosen).name, "relative_path": rel_path, "audio_count": len(files), "files": files,})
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
                        remote = _lazy("fetch_online_playlist")(url)
                    except (ValueError, NotImplementedError) as exc: return self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    diff = _lazy("match_playlist_against_library")(remote.get("tracks") or [], state.library)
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
                                    client = _lazy("PyMusicDLClient")(search_size_per_source=3)
                                    results = client.search(query)
                                    if not results: continue
                                    results.sort(key=lambda s: (int(s.get("quality_tier") or 0), float(client.score_match(s, query))), reverse=True,)
                                    best = results[0]
                                    base_name = f"{artist} - {title}" if artist and title else (title or artist)
                                    filename = _lazy("_sanitize_filename")(base_name)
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
                if path == "/api/album/search":
                    query = str(body.get("query") or "").strip()
                    if not query: return self._send_json({"error": "请输入专辑名称或歌手关键词"}, status=HTTPStatus.BAD_REQUEST)
                    try:
                        limit = min(max(int(body.get("limit") or 12), 1), 30)
                    except (TypeError, ValueError): limit = 12
                    albums = _lazy("search_netease_albums")(query, limit=limit)
                    return self._send_json({"ok": True, "query": query, "albums": albums, "count": len(albums)})
                if path == "/api/album/fetch":
                    url_or_id = str(body.get("url_or_id") or body.get("url") or body.get("id") or "").strip()
                    if not url_or_id: return self._send_json({"error": "请输入专辑链接或网易云专辑 ID"}, status=HTTPStatus.BAD_REQUEST)
                    try:
                        album = _lazy("fetch_online_album")(url_or_id)
                    except (ValueError, NotImplementedError) as exc:
                        return self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    _ensure_fresh_library_for_matching(state)
                    diff = _lazy("match_playlist_against_library")(album.get("tracks") or [], state.library, strict_album=True)
                    folder_name = _format_album_folder_name(album.get("artist") or "", album.get("name") or "")
                    default_target_dir = f"专辑/{folder_name}"
                    return self._send_json({"ok": True, "album": album, "diff": diff, "default_target_dir": default_target_dir})
                if path == "/api/album/download":
                    album_name = str(body.get("album_name") or "").strip()
                    album_artist = str(body.get("album_artist") or "").strip()
                    album_cover = str(body.get("album_cover") or "").strip()
                    album_year = str(body.get("album_year") or "").strip()
                    tracks = body.get("tracks")
                    if not isinstance(tracks, list) or not tracks:
                        return self._send_json({"error": "专辑曲目列表为空"}, status=HTTPStatus.BAD_REQUEST)
                    target_dir = str(body.get("target_dir") or "").strip()
                    if not target_dir:
                        target_dir = f"专辑/{_format_album_folder_name(album_artist, album_name)}"
                    if not Path(target_dir).is_absolute() and not state.music_dir.exists():
                        return self._send_json({"error": f"音乐目录未挂载或不存在: {state.music_dir}"}, status=HTTPStatus.BAD_REQUEST)
                    try:
                        resolved_dir = state.downloads.resolve_target_dir(target_dir)
                    except (ValueError, RuntimeError) as exc:
                        return self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    if album_cover or album_name or album_artist or album_year:
                        state._register_album_context(
                            resolved_dir,
                            album_name=album_name,
                            album_artist=album_artist,
                            album_year=album_year,
                            cover_url=album_cover,
                        )
                    only_missing = bool(body.get("only_missing", True))
                    create_playlist = bool(body.get("create_playlist", True))
                    raw_sources = body.get("sources")
                    sources = ([str(s).strip() for s in raw_sources if str(s).strip()] if isinstance(raw_sources, list) and raw_sources else None)
                    _ensure_fresh_library_for_matching(state)
                    diff = _lazy("match_playlist_against_library")(tracks, state.library, strict_album=True)
                    diff_items = list(diff.get("items") or [])
                    existing_in_dir: dict[str, str] = {}
                    existing_album_files: list[Path] = []
                    if resolved_dir.exists() and resolved_dir.is_dir():
                        try:
                            base_resolved = state.music_dir.resolve()
                            for p in resolved_dir.iterdir():
                                if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in AUDIO_EXTS:
                                    existing_album_files.append(p)
                                    try:
                                        rel_p = p.resolve().relative_to(base_resolved).as_posix()
                                    except ValueError:
                                        rel_p = str(p.resolve())
                                    existing_in_dir[unicodedata.normalize("NFC", p.stem)] = rel_p
                        except OSError:
                            pass
                    slots: list[dict[str, Any]] = []
                    to_download: list[tuple[int, dict[str, Any], str]] = []
                    sanitize = _lazy("_sanitize_filename")
                    for album_idx, t in enumerate(tracks, start=1):
                        title = str(t.get("title") or t.get("name") or "").strip()
                        artist = str(t.get("artist") or album_artist or "").strip()
                        stem = sanitize(f"{album_idx:02d} - {title}" if title else f"{album_idx:02d} - track")
                        stem_nfc = unicodedata.normalize("NFC", stem)
                        slot_file: str | None = None
                        if only_missing:
                            if stem_nfc in existing_in_dir:
                                slot_file = existing_in_dir[stem_nfc]
                            elif album_idx - 1 < len(diff_items):
                                item = diff_items[album_idx - 1]
                                if item.get("status") == "local" and item.get("local_file"):
                                    slot_file = str(item["local_file"])
                        slots.append({"index": album_idx, "stem": stem_nfc, "title": title, "artist": artist, "file": slot_file})
                        if slot_file is None:
                            to_download.append((album_idx, dict(t), stem))
                    created_pl = None
                    if create_playlist:
                        pl_name = str(body.get("playlist_name") or "").strip() or Path(target_dir).name or _format_album_folder_name(album_artist, album_name)
                        initial_ordered = [str(s["file"]) for s in slots if s.get("file")]
                        existing_pl = next((p for p in state.playlists.list_playlists() if str(p.get("name") or "").strip() == pl_name), None)
                        if existing_pl is not None:
                            pl_id = str(existing_pl["id"])
                            state.playlists.set_tracks(pl_id, initial_ordered)
                            created_pl = state.playlists.get_playlist(pl_id)
                        else:
                            created_pl = state.playlists.create_playlist(pl_name, tracks=initial_ordered)
                        if created_pl is not None:
                            with state._album_slots_lock:
                                state._album_playlist_slots[str(created_pl["id"])] = slots
                    if to_download:
                        items_copy = list(to_download)
                        def _queue_album_tracks() -> None:
                            client = _lazy("PyMusicDLClient")(sources=sources, search_size_per_source=4)
                            def _resolve_and_enqueue(entry: tuple[int, dict[str, Any], str]) -> None:
                                _album_idx, t, stem = entry
                                title = str(t.get("title") or t.get("name") or "").strip()
                                artist = str(t.get("artist") or album_artist or "").strip()
                                dur_raw = t.get("duration")
                                try:
                                    expected_dur = float(dur_raw) if dur_raw not in (None, "", 0) else None
                                except (TypeError, ValueError):
                                    expected_dur = None
                                meta_base = {
                                    "title": title or stem,
                                    "artist": artist,
                                    "album": album_name or str(t.get("album") or ""),
                                }
                                if not (title or artist):
                                    return
                                try:
                                    best = _pick_best_album_candidate(
                                        client,
                                        title=title,
                                        artist=artist,
                                        expected_duration=expected_dur,
                                        sources=sources,
                                        expected_album=meta_base["album"] or None,
                                    )
                                    if best is None:
                                        state.downloads.enqueue_failed(
                                            filename=stem,
                                            error="未找到可下载音源（可能受版权限制或无有效链接）",
                                            meta=meta_base,
                                            target_dir=target_dir,
                                        )
                                        state._broadcast_sse("downloads_changed", {"ts": time.time()})
                                        return
                                    state.downloads.enqueue(
                                        candidate_id=f"alb_{uuid.uuid4().hex[:10]}",
                                        engine="pymusicdl",
                                        song=best,
                                        filename=stem,
                                        play_after=False,
                                        meta={
                                            **meta_base,
                                            "source": str(best.get("source") or ""),
                                            "quality_label": str(best.get("quality") or best.get("ext") or ""),
                                        },
                                        target_dir=target_dir,
                                    )
                                    state._broadcast_sse("downloads_changed", {"ts": time.time()})
                                except Exception as exc:
                                    state.downloads.enqueue_failed(
                                        filename=stem,
                                        error=f"搜索音源失败: {exc}",
                                        meta=meta_base,
                                        target_dir=target_dir,
                                    )
                                    state._broadcast_sse("downloads_changed", {"ts": time.time()})
                            with concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="album-search") as pool:
                                list(pool.map(_resolve_and_enqueue, items_copy))
                        threading.Thread(target=_queue_album_tracks, daemon=True, name="album-dl").start()
                    if existing_album_files and resolved_dir.name != "单曲" and (album_cover or album_name or album_artist or album_year):
                        files_to_unify = list(existing_album_files)
                        def _unify_existing_album_files() -> None:
                            ctx = state._get_album_context_for_dir(resolved_dir)
                            if not ctx:
                                return
                            c_bytes = ctx.get("cover_bytes")
                            alb_ov = ctx.get("album_name") or None
                            art_ov = ctx.get("album_artist") or None
                            yr_ov = ctx.get("album_year") or None
                            if not (c_bytes or alb_ov or art_ov or yr_ov):
                                return
                            for fp in files_to_unify:
                                try:
                                    _lazy("postprocess_track")(
                                        fp,
                                        library=state.library,
                                        fetch_lyrics=False,
                                        enrich_missing=False,
                                        check_quality=False,
                                        cover_bytes=c_bytes,
                                        force_cover=bool(c_bytes),
                                        album_override=alb_ov,
                                        albumartist_override=art_ov,
                                        date_override=yr_ov,
                                    )
                                    _upsert_manifest_track(state, fp)
                                except Exception:
                                    pass
                            state._broadcast_sse("downloads_changed", {"ts": time.time()})
                        threading.Thread(target=_unify_existing_album_files, daemon=True, name="album-cover-unify").start()
                    return self._send_json({
                        "ok": True,
                        "queued_total": len(to_download),
                        "skipped_existing": max(0, len(tracks) - len(to_download)),
                        "target_dir": target_dir,
                        "resolved_dir": str(resolved_dir),
                        "playlist": created_pl,
                    })
                if path == "/api/quality/check":
                    is_batch = bool(body.get("batch", False))
                    if not is_batch:
                        file_key = str(body.get("file") or "").strip()
                        resolved = _resolve_in_music_dir(file_key, state.music_dir)
                        res = _lazy("check_lossless")(resolved)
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
                        state._quality_cancel.clear()
                        snap = dict(state._quality_batch)
                    if unchecked:
                        def _run_batch() -> None:
                            try:
                                for idx, rel in enumerate(unchecked, start=1):
                                    if state._quality_cancel.is_set(): break
                                    with state._quality_lock: state._quality_batch["current"] = rel
                                    try:
                                        resolved = _resolve_in_music_dir(rel, state.music_dir)
                                        res = _lazy("check_lossless")(resolved)
                                        state.library.update_lossless_verdict(rel, str(res.get("verdict") or ""), res.get("cutoff_hz"),)
                                    except Exception as exc:
                                        with state._quality_lock: state._quality_batch["error"] = str(exc)
                                    with state._quality_lock:
                                        state._quality_batch["done"] = idx
                                        q_snap = dict(state._quality_batch)
                                    state._broadcast_sse("quality_changed", q_snap)
                            finally:
                                with state._quality_lock:
                                    state._quality_batch["running"] = False
                                    state._quality_batch["current"] = ""
                                    q_done = dict(state._quality_batch)
                                state._broadcast_sse("quality_changed", q_done)
                        threading.Thread(target=_run_batch, daemon=True, name="quality-batch").start()
                    return self._send_json({"ok": True, "batch": snap})
                if path == "/api/quality/batch/cancel":
                    state._quality_cancel.set()
                    return self._send_json({"ok": True})
                if path == "/api/reveal":
                    resolved = _resolve_authorized_track(str(body.get("file") or ""), state)
                    subprocess.run(["open", "-R", str(resolved)], check=True, timeout=10)
                    return self._send_json({"ok": True, "file": resolved.name})
                if path == "/api/remote/cmd":
                    req_pin = (self.headers.get("X-Remote-Pin") or str(body.get("pin") or "")).strip()
                    ok, err_status, err_msg = self._verify_remote_pin(req_pin)
                    if not ok:
                        return self._send_json({"error": err_msg}, status=err_status)
                    action = str(body.get("action") or "state").strip().lower()
                    if action == "play_pause": st = state.player.toggle_pause()
                    elif action == "next": st = state.player.next_track()
                    elif action == "prev": st = state.player.prev_track()
                    elif action == "volume":
                        raw_val = float(body.get("value") if body.get("value") is not None else 0.75)
                        max_vol = float(state.player.get_state().get("max_volume") or 1.0)
                        val = max(0.0, min(max_vol, raw_val))
                        st = state.player.set_volume(volume=val)
                    elif action == "seek":
                        pos_val = max(0.0, float(body.get("value") or 0.0))
                        st = state.player.seek(pos_val)
                    elif action == "mode":
                        mode_val = str(body.get("value") or "order").strip().lower()
                        st = state.player.set_mode(mode_val)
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
                    rg = _lazy("compute_replaygain_ebur128")(resolved)
                    if rg is None: return self._send_json({"error": "无法计算响度（文件为空或静音）"}, status=HTTPStatus.BAD_REQUEST)
                    ok = _lazy("write_replaygain_tags")(resolved, rg["track_gain_db"], rg["track_peak"])
                    if not ok: return self._send_json({"error": "该格式暂不支持写入 ReplayGain 标签"}, status=HTTPStatus.BAD_REQUEST)
                    return self._send_json({"ok": True, "file": file_key, "replaygain": rg})
                if path == "/api/tags/update":
                    file_key = str(body.get("file") or "")
                    resolved = _resolve_authorized_track(file_key, state)
                    raw_updates = body.get("updates")
                    if not isinstance(raw_updates, dict): return self._send_json({"error": "updates 必须为对象"}, status=HTTPStatus.BAD_REQUEST)
                    filtered = {k: str(v).strip() for k, v in raw_updates.items() if k in ALLOWED_TAG_KEYS and v is not None}
                    if not filtered: return self._send_json({"error": "没有可更新的标签字段"}, status=HTTPStatus.BAD_REQUEST)
                    try:
                        in_music_dir = resolved.is_relative_to(state.music_dir.resolve())
                    except AttributeError:
                        in_music_dir = os.path.commonpath([str(resolved.resolve()), str(state.music_dir.resolve())]) == str(state.music_dir.resolve())
                    if in_music_dir:
                        batch_res = batch_update_tags([{"file": str(resolved.relative_to(state.music_dir.resolve())), "updates": filtered}], state.music_dir)
                        if batch_res.get("error_count"):
                            raise ValueError(batch_res["errors"][0].get("error") or "标签更新失败")
                        updated_item = state.library.upsert_track(resolved)
                        try:
                            _upsert_manifest_track(state, resolved, file_key)
                        except Exception: pass
                    else:
                        write_tags(resolved, filtered)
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
                    resolved = _resolve_authorized_track(file_key, state)
                    try:
                        offset_ms = int(body.get("offset_ms") or 0)
                    except (TypeError, ValueError): return self._send_json({"error": "offset_ms 必须为整数"}, status=HTTPStatus.BAD_REQUEST)
                    offset_ms = max(-60000, min(60000, offset_ms))
                    ok = _lazy("set_lrc_offset")(resolved, offset_ms)
                    if not ok: return self._send_json({"error": "未找到可写入偏移的歌词文件"}, status=HTTPStatus.BAD_REQUEST)
                    return self._send_json({"ok": True, "file": file_key, "offset_ms": offset_ms})
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN if "安全限制" in str(exc) else HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
    return MusicDLWebHandler

def _local_ui_url(host: str, port: int) -> str:
    ui_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    return f"http://{ui_host}:{port}/"

class _MusicDLHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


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
    server = _MusicDLHTTPServer((host, port), _make_handler(state))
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
        server.server_close()
        state.shutdown()
    return 0
