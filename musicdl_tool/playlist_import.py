from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import httpx

from .library_db import FAKE_LOSSLESS_VERDICTS

if TYPE_CHECKING:
    from .library_db import LibraryIndex

LOSSY_EXTS = frozenset({".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wma"})


def _norm_text(s: str) -> str:
    """Lowercase, strip, remove common bracketed suffixes, collapse punctuation/whitespace."""
    s = s.lower().strip()
    # Remove common bracketed suffixes like (Live), (Remastered), etc.
    s = re.sub(r'\s*[\(\[]\s*(live|remaster(ed)?|version|ver|edit|bonus|deluxe|explicit|clean|mono|stereo|instrumental|acoustic|feat\.?[^)]*)\s*[\)\]]', '', s)
    # Collapse all punctuation and whitespace into single spaces
    s = re.sub(r'[^\w\s]+', ' ', s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s


def parse_playlist_url(url: str) -> tuple[str, str] | None:
    """Parse a playlist URL or bare numeric ID and return (source, playlist_id) or None."""
    url = url.strip()

    # Bare digits (4 or more)
    if re.match(r'^\d{4,}$', url):
        return ("netease", url)

    parsed = urlparse(url)
    host = parsed.hostname or ""

    # NetEase
    if "music.163.com" in host or "y.music.163.com" in host:
        # Try query parameter ?id=12345
        qs = parse_qs(parsed.query)
        if "id" in qs and qs["id"][0].isdigit():
            return ("netease", qs["id"][0])

        # Try path-based: /playlist/12345 or /#/playlist?id=12345
        path = parsed.path
        m = re.search(r'/playlist/(\d+)', path)
        if m:
            return ("netease", m.group(1))

        # Handle hash-based URLs like music.163.com/#/playlist?id=12345
        fragment = parsed.fragment
        if fragment:
            # fragment might be like /playlist?id=12345
            frag_qs = parse_qs(fragment.split("?", 1)[1] if "?" in fragment else "")
            if "id" in frag_qs and frag_qs["id"][0].isdigit():
                return ("netease", frag_qs["id"][0])

    # QQ Music
    if "qq.com" in host:
        # y.qq.com/n/ryqq/playlist/12345
        m = re.search(r'/playlist/(\d+)', parsed.path)
        if m:
            return ("qq", m.group(1))

        # i.y.qq.com/n2/m/share/details/taoge.html?id=12345
        qs = parse_qs(parsed.query)
        if "id" in qs and qs["id"][0].isdigit():
            return ("qq", qs["id"][0])

    return None


def fetch_netease_playlist(playlist_id: str, timeout: float = 10.0) -> dict[str, Any]:
    """Fetch a NetEase playlist by ID and return structured track data."""
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://music.163.com/",
    }

    with httpx.Client(timeout=timeout, headers=headers) as client:
        # Try v6 API first
        data: dict[str, Any] = {}
        try:
            resp = client.get(
                f"https://music.163.com/api/v6/playlist/detail?id={playlist_id}"
            )
            if resp.status_code == 200:
                data = resp.json()
        except Exception:
            pass

        # Fallback to older API
        if not data or data.get("code") not in (200, 201, None):
            try:
                resp = client.get(
                    f"https://music.163.com/api/playlist/detail?id={playlist_id}"
                )
                if resp.status_code == 200:
                    data = resp.json()
            except Exception:
                pass

    if not data:
        raise RuntimeError(f"无法获取网易云歌单 {playlist_id}：接口返回为空")

    code = data.get("code")
    if code is not None and code not in (200, 201):
        raise RuntimeError(
            f"无法获取网易云歌单 {playlist_id}：接口返回错误码 {code}"
        )

    playlist = data.get("playlist") or data.get("result") or {}
    if not playlist:
        raise RuntimeError(f"无法获取网易云歌单 {playlist_id}：歌单数据为空")

    name: str = playlist.get("name") or ""
    creator_info = playlist.get("creator") or {}
    creator: str = creator_info.get("nickname") or "" if isinstance(creator_info, dict) else ""

    tracks: list[dict[str, Any]] = []
    for t in playlist.get("tracks") or []:
        title: str = t.get("name") or ""

        # Artist: join ar names or use artists field
        ar_list = t.get("ar") or t.get("artists") or []
        if isinstance(ar_list, list):
            artist = " / ".join(
                (a.get("name") if isinstance(a, dict) else str(a)) for a in ar_list
            )
        elif isinstance(ar_list, str):
            artist = ar_list
        else:
            artist = ""

        album_obj = t.get("al") or t.get("album") or {}
        album: str = album_obj.get("name") or "" if isinstance(album_obj, dict) else ""

        duration_ms = t.get("dt") or t.get("duration") or 0
        duration: float = float(duration_ms) / 1000.0

        tracks.append({
            "title": title,
            "artist": artist,
            "album": album,
            "duration": duration,
        })

    return {
        "source": "netease",
        "id": str(playlist_id),
        "name": name,
        "creator": creator,
        "tracks": tracks,
    }


def fetch_online_playlist(url: str, timeout: float = 10.0) -> dict[str, Any]:
    """Parse a playlist URL and fetch its tracks."""
    parsed = parse_playlist_url(url)
    if parsed is None:
        raise ValueError("不支持的歌单链接格式")

    source, pid = parsed

    if source == "netease":
        return fetch_netease_playlist(pid, timeout=timeout)

    if source == "qq":
        raise NotImplementedError(
            "QQ 音乐歌单接口暂需鉴权，请先使用网易云歌单链接"
        )

    raise ValueError("不支持的歌单链接格式")


def match_playlist_against_library(
    remote_tracks: list[dict[str, Any]],
    library: LibraryIndex,
) -> dict[str, Any]:
    """Match remote playlist tracks against the local library index."""
    local_result = library.query_tracks(limit=50000, offset=0)
    local_tracks: list[dict[str, Any]] = local_result["tracks"]

    # Build lookup dicts
    by_exact: dict[tuple[str, str], dict[str, Any]] = {}
    by_title: dict[str, list[dict[str, Any]]] = {}

    for track in local_tracks:
        norm_title = _norm_text(track.get("title") or "")
        norm_artist = _norm_text(track.get("artist") or "")

        by_exact[(norm_title, norm_artist)] = track

        if norm_title not in by_title:
            by_title[norm_title] = []
        by_title[norm_title].append(track)

    matched: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []

    for rt in remote_tracks:
        norm_title = _norm_text(rt.get("title") or "")
        norm_artist = _norm_text(rt.get("artist") or "")

        local_track: dict[str, Any] | None = None

        # Try exact match
        if (norm_title, norm_artist) in by_exact:
            local_track = by_exact[(norm_title, norm_artist)]
        else:
            # Try title-only match with artist substring check
            candidates = by_title.get(norm_title, [])
            if len(candidates) == 1 and not norm_artist:
                local_track = candidates[0]
            elif candidates:
                for cand in candidates:
                    cand_artist = _norm_text(cand.get("artist") or "")
                    if not norm_artist or not cand_artist:
                        # One side empty — accept if title matches
                        local_track = cand
                        break
                    if cand_artist in norm_artist or norm_artist in cand_artist:
                        local_track = cand
                        break

        if local_track is not None:
            local_file = local_track.get("file") or local_track.get("file_path") or local_track.get("path") or ""
            ext = str(local_track.get("ext") or (Path(local_file).suffix if local_file else "")).lower()
            verdict = str(local_track.get("lossless_verdict") or "").lower()
            if verdict in FAKE_LOSSLESS_VERDICTS:
                low_quality_reason = "fake_lossless"
            elif ext in LOSSY_EXTS:
                low_quality_reason = "lossy"
            else:
                low_quality_reason = ""
            entry: dict[str, Any] = {
                "title": rt.get("title"),
                "artist": rt.get("artist"),
                "album": rt.get("album"),
                "duration": rt.get("duration"),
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