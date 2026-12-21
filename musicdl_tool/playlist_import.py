from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import httpx

from .library_db import FAKE_LOSSLESS_VERDICTS

if TYPE_CHECKING: from .library_db import LibraryIndex

LOSSY_EXTS = frozenset({".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wma"})

def _norm_text(s: str) -> str:
    s = s.lower().strip()
    s = re.sub(r'\s*[\(\[]\s*(live|remaster(ed)?|version|ver|edit|bonus|deluxe|explicit|clean|mono|stereo|instrumental|acoustic|feat\.?[^)]*)\s*[\)\]]', '', s)
    s = re.sub(r'[^\w\s]+', ' ', s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s

def parse_playlist_url(url: str) -> tuple[str, str] | None:
    url = url.strip()
    if re.match(r'^\d{4,}$', url): return ("netease", url)
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if "music.163.com" in host or "y.music.163.com" in host:
        qs = parse_qs(parsed.query)
        if "id" in qs and qs["id"][0].isdigit(): return ("netease", qs["id"][0])
        path = parsed.path
        m = re.search(r'/playlist/(\d+)', path)
        if m: return ("netease", m.group(1))
        fragment = parsed.fragment
        if fragment:
            frag_qs = parse_qs(fragment.split("?", 1)[1] if "?" in fragment else "")
            if "id" in frag_qs and frag_qs["id"][0].isdigit(): return ("netease", frag_qs["id"][0])
    if "qq.com" in host:
        m = re.search(r'/playlist/(\d+)', parsed.path)
        if m: return ("qq", m.group(1))
        qs = parse_qs(parsed.query)
        if "id" in qs and qs["id"][0].isdigit(): return ("qq", qs["id"][0])
    return None

def fetch_netease_playlist(playlist_id: str, timeout: float = 10.0) -> dict[str, Any]:
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/",}
    with httpx.Client(timeout=timeout, headers=headers) as client:
        data: dict[str, Any] = {}
        try:
            resp = client.get(f"https://music.163.com/api/v6/playlist/detail?id={playlist_id}")
            if resp.status_code == 200: data = resp.json()
        except Exception: pass
        if not data or data.get("code") not in (200, 201, None):
            try:
                resp = client.get(f"https://music.163.com/api/playlist/detail?id={playlist_id}")
                if resp.status_code == 200: data = resp.json()
            except Exception: pass
    if not data: raise RuntimeError(f"无法获取网易云歌单 {playlist_id}：接口返回为空")
    code = data.get("code")
    if code is not None and code not in (200, 201): raise RuntimeError(f"无法获取网易云歌单 {playlist_id}：接口返回错误码 {code}")
    playlist = data.get("playlist") or data.get("result") or {}
    if not playlist: raise RuntimeError(f"无法获取网易云歌单 {playlist_id}：歌单数据为空")
    name: str = playlist.get("name") or ""
    creator_info = playlist.get("creator") or {}
    creator: str = creator_info.get("nickname") or "" if isinstance(creator_info, dict) else ""
    tracks: list[dict[str, Any]] = []
    for t in playlist.get("tracks") or []:
        title: str = t.get("name") or ""
        ar_list = t.get("ar") or t.get("artists") or []
        if isinstance(ar_list, list): artist = " / ".join((a.get("name") if isinstance(a, dict) else str(a)) for a in ar_list)
        elif isinstance(ar_list, str): artist = ar_list
        else: artist = ""
        album_obj = t.get("al") or t.get("album") or {}
        album: str = album_obj.get("name") or "" if isinstance(album_obj, dict) else ""
        duration_ms = t.get("dt") or t.get("duration") or 0
        duration: float = float(duration_ms) / 1000.0
        tracks.append({"title": title, "artist": artist, "album": album, "duration": duration,})
    return {"source": "netease", "id": str(playlist_id), "name": name, "creator": creator, "tracks": tracks,}

def fetch_online_playlist(url: str, timeout: float = 10.0) -> dict[str, Any]:
    parsed = parse_playlist_url(url)
    if parsed is None: raise ValueError("不支持的歌单链接格式")
    source, pid = parsed
    if source == "netease": return fetch_netease_playlist(pid, timeout=timeout)
    if source == "qq": raise NotImplementedError("QQ 音乐歌单接口暂需鉴权，请先使用网易云歌单链接")
    raise ValueError("不支持的歌单链接格式")

def _ts_ms_to_year(ts_ms: Any) -> str:
    try:
        val = int(ts_ms or 0)
        if val <= 0:
            return ""
        from datetime import datetime
        return str(datetime.fromtimestamp(val / 1000.0).year)
    except Exception:
        return ""

def parse_album_url(url: str) -> tuple[str, str] | None:
    raw = str(url or "").strip()
    if not raw:
        return None
    if re.match(r"^\d{3,}$", raw):
        return ("netease", raw)
    parsed = urlparse(raw)
    host = parsed.hostname or ""
    if "music.163.com" in host or "y.music.163.com" in host:
        qs = parse_qs(parsed.query)
        if "id" in qs and qs["id"][0].isdigit():
            if "album" in parsed.path or "album" in parsed.fragment or "playlist" not in parsed.path:
                return ("netease", qs["id"][0])
        m = re.search(r"/album/(\d+)", parsed.path)
        if m:
            return ("netease", m.group(1))
        fragment = parsed.fragment
        if fragment and "album" in fragment:
            frag_qs = parse_qs(fragment.split("?", 1)[1] if "?" in fragment else "")
            if "id" in frag_qs and frag_qs["id"][0].isdigit():
                return ("netease", frag_qs["id"][0])
    return None

def search_netease_albums(query: str, limit: int = 10, timeout: float = 10.0) -> list[dict[str, Any]]:
    q = str(query or "").strip()
    if not q:
        return []
    limit = max(1, min(int(limit or 10), 30))
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"}
    data: dict[str, Any] = {}
    with httpx.Client(timeout=timeout, headers=headers) as client:
        for url in ("https://music.163.com/api/search/get/web", "https://music.163.com/api/cloudsearch/pc"):
            try:
                resp = client.get(url, params={"s": q, "type": 10, "limit": limit, "offset": 0})
                if resp.status_code == 200:
                    payload = resp.json()
                    if payload and (payload.get("result") or {}).get("albums"):
                        data = payload
                        break
            except Exception:
                continue
    albums_raw = (data.get("result") or {}).get("albums") or []
    results: list[dict[str, Any]] = []
    for a in albums_raw[:limit]:
        if not isinstance(a, dict):
            continue
        ar_list = a.get("artists") or ([a["artist"]] if isinstance(a.get("artist"), dict) else [])
        artist = " / ".join(str(x.get("name") or "") for x in ar_list if isinstance(x, dict) and x.get("name"))
        results.append({
            "source": "netease",
            "id": str(a.get("id") or ""),
            "name": str(a.get("name") or ""),
            "artist": artist,
            "year": _ts_ms_to_year(a.get("publishTime")),
            "size": int(a.get("size") or 0),
            "cover": str(a.get("picUrl") or a.get("blurPicUrl") or ""),
            "company": str(a.get("company") or ""),
        })
    return results

def fetch_netease_album(album_id: str, timeout: float = 10.0) -> dict[str, Any]:
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"}
    data: dict[str, Any] = {}
    with httpx.Client(timeout=timeout, headers=headers) as client:
        for url in (f"https://music.163.com/api/v1/album/{album_id}", f"https://music.163.com/api/album/{album_id}"):
            try:
                resp = client.get(url)
                if resp.status_code == 200:
                    payload = resp.json()
                    if payload and payload.get("code") in (200, 201, None) and (payload.get("album") or payload.get("songs")):
                        data = payload
                        break
            except Exception:
                continue
    if not data:
        raise RuntimeError(f"无法获取网易云专辑 {album_id}：接口返回为空")
    code = data.get("code")
    if code is not None and code not in (200, 201):
        raise RuntimeError(f"无法获取网易云专辑 {album_id}：接口返回错误码 {code}")
    album_obj = data.get("album") or {}
    songs = data.get("songs") or album_obj.get("songs") or []
    album_name = str(album_obj.get("name") or "")
    ar_list = album_obj.get("artists") or ([album_obj["artist"]] if isinstance(album_obj.get("artist"), dict) else [])
    album_artist = " / ".join(str(x.get("name") or "") for x in ar_list if isinstance(x, dict) and x.get("name"))
    year = _ts_ms_to_year(album_obj.get("publishTime"))
    cover = str(album_obj.get("picUrl") or album_obj.get("blurPicUrl") or "")
    tracks: list[dict[str, Any]] = []
    for idx, t in enumerate(songs, 1):
        if not isinstance(t, dict):
            continue
        title = str(t.get("name") or "")
        t_ar = t.get("ar") or t.get("artists") or []
        if isinstance(t_ar, list):
            artist = " / ".join((a.get("name") if isinstance(a, dict) else str(a)) for a in t_ar if a)
        elif isinstance(t_ar, str):
            artist = t_ar
        else:
            artist = album_artist
        duration_ms = t.get("dt") or t.get("duration") or 0
        duration = float(duration_ms) / 1000.0
        track_num = int(t.get("no") or idx)
        disc_raw = str(t.get("cd") or "1").strip()
        try:
            disc_num = int(disc_raw) if disc_raw.isdigit() else 1
        except Exception:
            disc_num = 1
        tracks.append({
            "track_num": track_num,
            "track_number": track_num,
            "disc_num": disc_num,
            "title": title,
            "artist": artist or album_artist,
            "album": album_name,
            "duration": duration,
        })
    return {
        "source": "netease",
        "id": str(album_id),
        "name": album_name,
        "artist": album_artist,
        "year": year,
        "cover": cover,
        "track_count": len(tracks),
        "tracks": tracks,
    }

def fetch_online_album(url_or_id: str, timeout: float = 10.0) -> dict[str, Any]:
    parsed = parse_album_url(url_or_id)
    if parsed is None:
        raise ValueError("不支持的专辑链接或 ID 格式")
    source, aid = parsed
    if source == "netease":
        return fetch_netease_album(aid, timeout=timeout)
    raise ValueError("不支持的专辑来源")

def _albums_match(alb_a: str, alb_b: str) -> bool:
    na = _norm_text(alb_a)
    nb = _norm_text(alb_b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    return len(na) >= 2 and len(nb) >= 2 and (na in nb or nb in na)

def match_playlist_against_library(
    remote_tracks: list[dict[str, Any]],
    library: LibraryIndex,
    *,
    strict_album: bool = False,
) -> dict[str, Any]:
    local_result = library.query_tracks(limit=50000, offset=0)
    local_tracks: list[dict[str, Any]] = local_result["tracks"]
    by_exact: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_title: dict[str, list[dict[str, Any]]] = {}
    for track in local_tracks:
        norm_title = _norm_text(track.get("title") or "")
        norm_artist = _norm_text(track.get("artist") or "")
        by_exact.setdefault((norm_title, norm_artist), []).append(track)
        by_title.setdefault(norm_title, []).append(track)
    matched: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    used_local_files: set[str] = set()

    def _pick_local(cands: list[dict[str, Any]], want_album: str, want_artist: str, require_artist_overlap: bool) -> dict[str, Any] | None:
        filtered: list[dict[str, Any]] = []
        for cand in cands:
            key = str(cand.get("file") or cand.get("file_path") or cand.get("path") or "")
            if key in used_local_files:
                continue
            if require_artist_overlap:
                cand_artist = _norm_text(cand.get("artist") or "")
                if want_artist and cand_artist and not (cand_artist in want_artist or want_artist in cand_artist):
                    continue
            filtered.append(cand)
        if not filtered:
            return None
        if want_album:
            alb_hits = [c for c in filtered if _albums_match(str(c.get("album") or ""), want_album)]
            if alb_hits:
                return alb_hits[0]
            if strict_album:
                return None
        return filtered[0]

    for rt in remote_tracks:
        norm_title = _norm_text(rt.get("title") or "")
        norm_artist = _norm_text(rt.get("artist") or "")
        want_album = str(rt.get("album") or "").strip()
        local_track: dict[str, Any] | None = None
        exact_cands = by_exact.get((norm_title, norm_artist), [])
        if exact_cands:
            local_track = _pick_local(exact_cands, want_album, norm_artist, require_artist_overlap=False)
        if local_track is None:
            title_cands = by_title.get(norm_title, [])
            if len(title_cands) == 1 and not norm_artist:
                local_track = _pick_local(title_cands, want_album, norm_artist, require_artist_overlap=False)
            elif title_cands:
                local_track = _pick_local(title_cands, want_album, norm_artist, require_artist_overlap=True)
        t_num = rt.get("track_number") or rt.get("track_num")
        if local_track is not None:
            local_file = local_track.get("file") or local_track.get("file_path") or local_track.get("path") or ""
            if local_file: used_local_files.add(str(local_file))
            ext = str(local_track.get("ext") or (Path(local_file).suffix if local_file else "")).lower()
            verdict = str(local_track.get("lossless_verdict") or "").lower()
            if verdict in FAKE_LOSSLESS_VERDICTS: low_quality_reason = "fake_lossless"
            elif ext in LOSSY_EXTS: low_quality_reason = "lossy"
            else: low_quality_reason = ""
            entry: dict[str, Any] = {
                "title": rt.get("title"),
                "artist": rt.get("artist"),
                "album": rt.get("album"),
                "duration": rt.get("duration"),
                "track_number": t_num,
                "status": "local",
                "local_file": local_file,
                "local_track": local_track,
                "is_low_quality": bool(low_quality_reason),
                "low_quality_reason": low_quality_reason,
            }
            matched.append(entry)
        else:
            entry = {
                "title": rt.get("title"),
                "artist": rt.get("artist"),
                "album": rt.get("album"),
                "duration": rt.get("duration"),
                "track_number": t_num,
                "status": "missing",
            }
            missing.append(entry)
        items.append(entry)
    low_quality = [e for e in matched if e.get("is_low_quality")]
    return {
        "total": len(remote_tracks),
        "matched_count": len(matched),
        "missing_count": len(missing),
        "low_quality_count": len(low_quality),
        "matched": matched,
        "missing": missing,
        "low_quality": low_quality,
        "items": items,
    }
