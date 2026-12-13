from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from .enrich import _has_cjk, search_netease
from .player import extract_lyrics
from .tags import read_tags

_MISS_CACHE: dict[str, float] = {}
_MISS_LOCK = threading.Lock()
_MISS_TTL_SEC = 1800.0


def _is_cached_miss(key: str) -> bool:
    with _MISS_LOCK:
        ts = _MISS_CACHE.get(key)
        if ts is None:
            return False
        if time.time() - ts > _MISS_TTL_SEC:
            del _MISS_CACHE[key]
            return False
        return True


def _mark_miss(key: str) -> None:
    with _MISS_LOCK:
        _MISS_CACHE[key] = time.time()


def _clear_miss(key: str) -> None:
    with _MISS_LOCK:
        _MISS_CACHE.pop(key, None)


def _norm_match(s: str) -> str:
    s = s.lower().strip()
    s = re.sub(r"[\s\-_()\[\]{}.,;:!?'\"""''…]+", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def fetch_lrclib(
    title: str,
    artist: str = "",
    album: str = "",
    duration: float = 0.0,
    timeout: float = 6.0,
) -> dict[str, Any] | None:
    try:
        with httpx.Client(timeout=timeout, headers={"User-Agent": "MusicDL-Studio/1.0"}) as client:
            params: dict[str, Any] = {"track_name": title}
            if artist:
                params["artist_name"] = artist
            if album:
                params["album_name"] = album
            if duration > 0:
                params["duration"] = int(round(duration))

            resp = client.get("https://lrclib.net/api/get", params=params)
            if resp.status_code == 200:
                data = resp.json()
                synced = data.get("syncedLyrics") or ""
                plain = data.get("plainLyrics") or ""
                lyrics = synced.strip() or plain.strip()
                if lyrics:
                    return {"lyrics": lyrics, "translated": None, "source": "lrclib"}

            # Fallback: search endpoint
            q = f"{artist} {title}".strip()
            resp2 = client.get("https://lrclib.net/api/search", params={"q": q})
            if resp2.status_code == 200:
                results = resp2.json()
                if isinstance(results, list):
                    norm_title = _norm_match(title)
                    best = None
                    for item in results:
                        item_title = item.get("trackName") or item.get("title") or ""
                        item_synced = item.get("syncedLyrics") or ""
                        item_plain = item.get("plainLyrics") or ""
                        lyrics = item_synced.strip() or item_plain.strip()
                        if not lyrics:
                            continue
                        if _norm_match(item_title) == norm_title:
                            if item_synced.strip():
                                best = item
                                break
                            elif best is None:
                                best = item
                    if best is None and results:
                        # Take first result with lyrics
                        for item in results:
                            lyrics = (item.get("syncedLyrics") or item.get("plainLyrics") or "").strip()
                            if lyrics:
                                best = item
                                break
                    if best:
                        lyrics = (best.get("syncedLyrics") or best.get("plainLyrics") or "").strip()
                        if lyrics:
                            return {"lyrics": lyrics, "translated": None, "source": "lrclib"}
    except Exception:
        pass
    return None


def fetch_netease_lyrics(
    title: str,
    artist: str = "",
    timeout: float = 6.0,
) -> dict[str, Any] | None:
    try:
        with httpx.Client(
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"},
        ) as client:
            query = f"{artist} {title}".strip()
            results = search_netease(query, limit=5, client=client)
            if not results:
                return None

            norm_title = _norm_match(title)
            norm_artist = _norm_match(artist)

            best_id = None
            best_score = -1
            for item in results:
                song_id = item.get("id")
                if not song_id:
                    continue
                item_title = _norm_match(item.get("title") or item.get("name") or "")
                item_artist = _norm_match(item.get("artist") or item.get("artists") or "")
                score = 0
                if norm_title and norm_title in item_title:
                    score += 10
                if norm_title == item_title:
                    score += 5
                if norm_artist and norm_artist in item_artist:
                    score += 3
                if score > best_score:
                    best_score = score
                    best_id = song_id

            if best_id is None:
                # Fallback: use first result with an id
                for item in results:
                    if item.get("id"):
                        best_id = item["id"]
                        break

            if best_id is None:
                return None

            resp = client.get(
                "https://music.163.com/api/song/lyric",
                params={"id": best_id, "lv": 1, "tv": 1},
            )
            if resp.status_code != 200:
                return None

            data = resp.json()
            lrc = (data.get("lrc") or {}).get("lyric") or ""
            tlyric = (data.get("tlyric") or {}).get("lyric") or ""

            if lrc.strip():
                return {
                    "lyrics": lrc.strip(),
                    "translated": tlyric.strip() or None,
                    "source": "netease",
                }
    except Exception:
        pass
    return None


def parse_lrc_offset(lyrics_text: str | None) -> int:
    """Parse ``[offset:±N]`` (milliseconds) from LRC text; returns 0 if absent."""
    if not lyrics_text:
        return 0
    m = re.search(r"\[offset:\s*([+-]?\d+)\s*\]", lyrics_text, flags=re.IGNORECASE)
    if not m:
        return 0
    try:
        return int(m.group(1))
    except ValueError:
        return 0


def set_lrc_offset(audio_path: Path | str, offset_ms: int) -> bool:
    """Persist ``[offset:<offset_ms>]`` in the sidecar ``.lrc`` file atomically."""
    audio_path = Path(audio_path)
    target = audio_path.with_suffix(".lrc")
    text = ""
    if target.exists():
        try:
            text = target.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            return False
    else:
        local = extract_lyrics(audio_path)
        if local and local[0]:
            text = local[0]
        else:
            return False

    tag = f"[offset:{int(offset_ms)}]"
    if re.search(r"\[offset:\s*[+-]?\d+\s*\]", text, flags=re.IGNORECASE):
        new_text = re.sub(
            r"\[offset:\s*[+-]?\d+\s*\]",
            tag,
            text,
            count=1,
            flags=re.IGNORECASE,
        )
    else:
        new_text = f"{tag}\n{text}" if text else f"{tag}\n"

    try:
        tmp = target.with_suffix(".lrc.tmp")
        tmp.write_text(new_text, encoding="utf-8")
        os.replace(str(tmp), str(target))
        return True
    except Exception:
        return False


def _decode_qq_lyric(raw: str) -> str:
    if not raw:
        return ""
    s = str(raw).strip()
    if "[0" in s:
        return s
    try:
        import base64

        decoded = base64.b64decode(s).decode("utf-8", errors="ignore").strip()
        return decoded if decoded else s
    except Exception:
        return s


def fetch_qq_lyrics(
    title: str,
    artist: str = "",
    timeout: float = 8.0,
) -> dict[str, Any] | None:
    """Fetch synced lyrics (and translation if available) from QQ Music."""
    query = f"{artist} {title}".strip()
    if not query:
        return None
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
            "Referer": "https://y.qq.com/",
        }
        with httpx.Client(timeout=timeout, headers=headers) as client:
            resp = client.get(
                "https://c.y.qq.com/soso/fcgi-bin/client_search_cp",
                params={"w": query, "format": "json", "p": 1, "n": 5},
            )
            resp.raise_for_status()
            songs = (((resp.json() or {}).get("data") or {}).get("song") or {}).get("list") or []
            if not songs:
                return None

            norm_title = _norm_match(title)
            norm_artist = _norm_match(artist)
            best_mid = None
            best_score = -1
            for s in songs:
                mid = s.get("songmid") or s.get("mid")
                if not mid:
                    continue
                st = _norm_match(s.get("songname") or s.get("name") or "")
                singers = s.get("singer") or []
                sa = _norm_match(" ".join(str(x.get("name") or "") for x in singers if isinstance(x, dict)))
                score = 0
                if norm_title and norm_title in st:
                    score += 10
                if norm_title == st:
                    score += 5
                if norm_artist and norm_artist in sa:
                    score += 3
                if score > best_score:
                    best_score = score
                    best_mid = mid

            if not best_mid:
                return None

            lresp = client.get(
                "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg",
                params={"songmid": best_mid, "format": "json", "nobase64": 1},
            )
            lresp.raise_for_status()
            ldata = lresp.json() or {}
            lyr = _decode_qq_lyric(ldata.get("lyric") or "")
            if not lyr:
                return None
            trans = _decode_qq_lyric(ldata.get("trans") or "")
            return {
                "lyrics": lyr,
                "translated": trans or None,
                "source": "qq",
            }
    except Exception:
        return None


def _save_lrc_sidecar(audio_path: Path, lyrics_text: str, overwrite: bool = False) -> bool:
    target = audio_path.with_suffix(".lrc")
    if target.exists() and not overwrite:
        return False
    try:
        tmp = target.with_suffix(".lrc.tmp")
        tmp.write_text(lyrics_text, encoding="utf-8")
        os.replace(str(tmp), str(target))
        return True
    except Exception:
        return False


def get_lyrics(
    path: Path | str,
    fetch_online: bool = True,
    force: bool = False,
    save_lrc: bool = True,
) -> dict[str, Any]:
    path = Path(path)
    empty: dict[str, Any] = {"lyrics": None, "translated": None, "source": None, "offset_ms": 0}

    if not force:
        local = extract_lyrics(path)
        if local:
            text, src = local
            if text:
                return {
                    "lyrics": text,
                    "translated": None,
                    "source": src,
                    "offset_ms": parse_lrc_offset(text),
                }

    if not fetch_online:
        return empty

    cache_key = str(path.resolve())
    if not force and _is_cached_miss(cache_key):
        return empty

    tags = read_tags(path)
    title = tags.get("title") or path.stem
    artist = tags.get("artist") or ""
    album = tags.get("album") or ""

    # Strip common suffixes from title
    title = re.sub(r"\s*\((Official|Official\s*(Video|Audio)|Lyric\s*Video|MV|Audio)\)\s*$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s*\[(Official|Official\s*(Video|Audio)|Lyric\s*Video|MV|Audio)\]\s*$", "", title, flags=re.IGNORECASE)
    title = title.strip()

    duration = 0.0
    try:
        duration = tags.get("duration", 0.0) or 0.0
    except Exception:
        pass

    res: dict[str, Any] | None = None

    if _has_cjk(f"{title} {artist}"):
        res = fetch_netease_lyrics(title, artist)
        if res is None:
            res = fetch_lrclib(title, artist, album, duration)
        if res is None:
            res = fetch_qq_lyrics(title, artist)
    else:
        res = fetch_lrclib(title, artist, album, duration)
        if res is None:
            res = fetch_netease_lyrics(title, artist)
        if res is None:
            res = fetch_qq_lyrics(title, artist)

    if res:
        _clear_miss(cache_key)
        res["offset_ms"] = parse_lrc_offset(res.get("lyrics"))
        if save_lrc and res.get("lyrics"):
            _save_lrc_sidecar(path, res["lyrics"], overwrite=force)
        return res

    _mark_miss(cache_key)
    return empty