from __future__ import annotations

import contextlib
import io
import logging
import re
from pathlib import Path
from typing import Any

import httpx
from mutagen import File as MutagenFile

from .client import _norm_text, _parse_size_mb, _sanitize_filename

DEFAULT_HEADLESS_SOURCES = [
    "QQMusicClient",
    "NeteaseMusicClient",
    "KuwoMusicClient",
    "MiguMusicClient",
    "KugouMusicClient",
]

LOSSLESS_EXTS = {".flac", ".wav", ".alac", ".ape", ".dsf"}
HIGH_LOSSY_EXTS = {".ogg", ".m4a", ".aac", ".opus"}

COVER_KEYWORDS = ("翻自", "翻唱", "伴奏", "instrumental", "cover", "dj", "remix", "ktv", "live", "现场", "karaoke", "消音", "纯音乐")

SOURCE_ALIASES = {
    "qq": "QQMusicClient",
    "netease": "NeteaseMusicClient",
    "kuwo": "KuwoMusicClient",
    "migu": "MiguMusicClient",
    "kugou": "KugouMusicClient",
}


def _normalize_sources(sources: list[str] | None) -> list[str]:
    if not sources:
        return list(DEFAULT_HEADLESS_SOURCES)
    out: list[str] = []
    for s in sources:
        key = s.strip()
        if not key:
            continue
        out.append(SOURCE_ALIASES.get(key.lower(), key))
    return out or list(DEFAULT_HEADLESS_SOURCES)


def _ext_with_dot(ext: str | None) -> str:
    e = (ext or "").strip().lower()
    if not e:
        return ""
    return e if e.startswith(".") else f".{e}"


def _quality_tier(ext: str, file_size_bytes: int, duration_s: float) -> int:
    e = _ext_with_dot(ext)
    if e in LOSSLESS_EXTS:
        return 3
    if duration_s > 0 and file_size_bytes > 0:
        kbps = (file_size_bytes * 8.0 / 1000.0) / duration_s
        if kbps >= 700:
            return 3
        if kbps >= 280:
            return 2
        if kbps >= 160:
            return 1
    if e in HIGH_LOSSY_EXTS:
        return 1
    return 0


class PyMusicDLClient:
    def __init__(self, sources: list[str] | None = None, search_size_per_source: int = 3):
        self.sources = _normalize_sources(sources)
        self.search_size_per_source = search_size_per_source

    def _build_client(self, sources: list[str]):
        from musicdl import musicdl as mdl

        cfg = {
            s: {
                "disable_print": True,
                "search_size_per_source": self.search_size_per_source,
                "max_retries": 1,
                "default_search_cookies": {},
            }
            for s in sources
        }
        return mdl.MusicClient(
            music_sources=sources,
            init_music_clients_cfg=cfg,
            clients_threadings={s: 3 for s in sources},
            requests_overrides={s: {"timeout": 8} for s in sources},
        )

    def search(self, query: str, sources: list[str] | None = None) -> list[dict[str, Any]]:
        use_sources = _normalize_sources(sources) if sources else self.sources
        # Suppress noisy Rich/logging stdout from musicdl so CLI --json stays clean
        logger = logging.getLogger("musicdl")
        prev_level = logger.level
        logger.setLevel(logging.CRITICAL)
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                client = self._build_client(use_sources)
                raw_results = client.search(query)
        finally:
            logger.setLevel(prev_level)

        items: list[dict[str, Any]] = []
        for src_name, songs in (raw_results or {}).items():
            for s in songs or []:
                ext = _ext_with_dot(getattr(s, "ext", ""))
                dur = float(getattr(s, "duration_s", 0) or 0)
                fbytes = int(getattr(s, "file_size_bytes", 0) or 0)
                size_str = str(getattr(s, "file_size", "") or "")
                size_mb = (fbytes / (1024 * 1024)) if fbytes > 0 else _parse_size_mb(size_str)
                if fbytes <= 0 and size_mb > 0:
                    fbytes = int(size_mb * 1024 * 1024)
                url = str(getattr(s, "download_url", "") or "").strip()
                est_kbps = round((fbytes * 8.0 / 1000.0) / dur, 1) if (dur > 0 and fbytes > 0) else 0.0
                items.append(
                    {
                        "id": str(getattr(s, "identifier", "") or url),
                        "source": str(getattr(s, "source", src_name) or src_name),
                        "name": str(getattr(s, "song_name", "") or "").strip(),
                        "artist": str(getattr(s, "singers", "") or "").strip(),
                        "album": str(getattr(s, "album", "") or "").strip(),
                        "duration": round(dur, 2),
                        "ext": ext,
                        "file_size": size_str or (f"{size_mb:.2f} MB" if size_mb else ""),
                        "file_size_bytes": fbytes,
                        "size_mb": round(size_mb, 2),
                        "bitrate": getattr(s, "bitrate", None) or (f"{est_kbps:.0f} kbps" if est_kbps else ""),
                        "bitrate_kbps": est_kbps,
                        "samplerate": getattr(s, "samplerate", None),
                        "codec": getattr(s, "codec", None),
                        "download_url": url,
                        "headers": dict(getattr(s, "default_download_headers", None) or {}),
                        "cookies": dict(getattr(s, "default_download_cookies", None) or {}),
                        "cover": str(getattr(s, "cover_url", "") or "").strip(),
                        "engine": "pymusicdl",
                        "quality_tier": _quality_tier(ext, fbytes, dur),
                        "preview_only": bool(0 < dur <= 45 and size_mb < 2.0),
                    }
                )
        return items

    @staticmethod
    def score_match(
        song: dict[str, Any],
        query: str,
        title: str | None = None,
        artist: str | None = None,
        expected_duration: float | None = None,
    ) -> float:
        cand_name = _norm_text(song.get("name", ""))
        cand_artist = _norm_text(song.get("artist", ""))
        raw_name_lower = (song.get("name") or "").lower()
        raw_alb_lower = (song.get("album") or "").lower()
        score = 0.0

        target_title = _norm_text(title or "")
        target_artist = _norm_text(artist or "")
        q_norm = _norm_text(query)

        if target_title:
            if cand_name == target_title:
                score += 55.0
            elif target_title in cand_name or cand_name in target_title:
                score += 32.0
            else:
                score -= 15.0
            for kw in COVER_KEYWORDS:
                if (kw in raw_name_lower or kw in cand_name) and kw not in (title or "").lower():
                    score -= 40.0
                if kw in ("remix", "live", "现场", "ktv", "伴奏") and kw in raw_alb_lower and kw not in (title or "").lower():
                    score -= 20.0
        elif q_norm:
            if q_norm in cand_name or q_norm in (cand_artist + cand_name):
                score += 35.0
            elif cand_name and cand_name in q_norm:
                score += 20.0
            for kw in ("翻自", "翻唱", "伴奏", "instrumental", "cover", "karaoke"):
                if kw in raw_name_lower and kw not in query.lower():
                    score -= 40.0

        if target_artist:
            if cand_artist == target_artist:
                score += 40.0
            elif target_artist in cand_artist or cand_artist in target_artist:
                score += 22.0
            else:
                score -= 25.0

        if expected_duration and song.get("duration"):
            diff = abs(float(song["duration"]) - float(expected_duration))
            if diff <= 3:
                score += 25.0
            elif diff <= 8:
                score += 12.0
            elif diff <= 20:
                score += 0.0
            else:
                score -= min(35.0, diff * 0.5)

        if song.get("preview_only"):
            score -= 50.0

        return score

    @staticmethod
    def check_url(song: dict[str, Any], timeout: float = 6.0) -> bool:
        url = song.get("download_url") or ""
        if not url:
            return False
        headers = dict(song.get("headers") or {})
        headers.setdefault("User-Agent", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36")
        cookies = song.get("cookies") or None
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True, verify=False) as client:
                r = client.head(url, headers=headers, cookies=cookies)
                if 200 <= r.status_code < 400:
                    return True
                # Some CDNs disallow HEAD -> try 1-byte Range GET
                r2 = client.get(url, headers={**headers, "Range": "bytes=0-0"}, cookies=cookies)
                return r2.status_code in (200, 206)
        except Exception:
            return False

    def find_best(
        self,
        query: str,
        title: str | None = None,
        artist: str | None = None,
        expected_duration: float | None = None,
        sources: list[str] | None = None,
        allow_preview: bool = False,
        verify_url: bool = True,
    ) -> dict[str, Any]:
        candidates = self.search(query, sources=sources)
        with_url = [c for c in candidates if c.get("download_url")]
        if not with_url:
            return {"query": query, "engine": "pymusicdl", "best": None, "candidates": []}

        scored: list[dict[str, Any]] = []
        for c in with_url:
            item = dict(c)
            item["match_score"] = self.score_match(
                c, query=query, title=title, artist=artist, expected_duration=expected_duration
            )
            item["valid"] = True
            scored.append(item)

        if not allow_preview:
            non_prev = [x for x in scored if not x.get("preview_only")]
            pool = non_prev if non_prev else []
        else:
            pool = scored

        # Strongly prefer genuine original match (match_score >= 40) when available
        strong = [x for x in pool if x["match_score"] >= 40]
        rank_pool = strong if strong else pool
        rank_pool.sort(
            key=lambda x: (
                1 if x["match_score"] >= 40 else 0,
                0 if x.get("preview_only") else 1,
                x.get("quality_tier", 0),
                x.get("size_mb", 0.0),
                x.get("match_score", 0.0),
            ),
            reverse=True,
        )

        best = None
        checked_count = 0
        if verify_url:
            for cand in rank_pool[:8]:
                checked_count += 1
                if self.check_url(cand):
                    best = cand
                    break
        elif rank_pool:
            best = rank_pool[0]

        if best is not None:
            best["inspect"] = {
                "valid": True,
                "preview_only": best.get("preview_only", False),
                "bitrate": best.get("bitrate", ""),
                "size": best.get("file_size", ""),
                "url": best.get("download_url", ""),
            }

        return {
            "query": query,
            "engine": "pymusicdl",
            "best": best,
            "checked_count": checked_count or len(rank_pool),
            "usable_count": len(rank_pool),
            "candidates": rank_pool[:10],
        }

    def download(
        self,
        song: dict[str, Any],
        dest_dir: str | Path,
        filename: str | None = None,
        progress_cb: Any | None = None,
    ) -> Path:
        url = song.get("download_url") or ""
        if not url:
            raise ValueError("Song candidate has no download_url")
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        ext = _ext_with_dot(song.get("ext")) or ".flac"
        if filename:
            stem = Path(filename).stem
            target = dest / f"{_sanitize_filename(stem)}{ext}"
        else:
            base = f"{song.get('artist', '')} - {song.get('name', '')}".strip(" -")
            target = dest / f"{_sanitize_filename(base)}{ext}"

        part = target.with_suffix(target.suffix + ".part")
        headers = dict(song.get("headers") or {})
        headers.setdefault("User-Agent", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36")
        existing_size = part.stat().st_size if part.exists() else 0
        if existing_size > 0:
            headers["Range"] = f"bytes={existing_size}-"
        cookies = song.get("cookies") or None

        timeout = httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=15.0)
        total = 0
        with httpx.Client(timeout=timeout, follow_redirects=True, verify=False) as client:
            with client.stream("GET", url, headers=headers, cookies=cookies) as r:
                r.raise_for_status()
                cl = r.headers.get("content-length")
                expected_total: int | None = None
                if cl:
                    try:
                        val = int(cl)
                        if val > 0:
                            expected_total = val
                    except ValueError:
                        expected_total = None
                resumed = r.status_code == 206 and existing_size > 0
                if resumed:
                    total = existing_size
                    if expected_total is not None:
                        expected_total = existing_size + expected_total
                    mode = "ab"
                else:
                    total = 0
                    mode = "wb"
                if expected_total is None:
                    fs_bytes = song.get("file_size_bytes")
                    if fs_bytes:
                        try:
                            val = int(fs_bytes)
                            if val > 0:
                                expected_total = val
                        except (TypeError, ValueError):
                            expected_total = None
                if progress_cb is not None:
                    progress_cb(total, expected_total)
                with open(part, mode) as fp:
                    for chunk in r.iter_bytes(chunk_size=131072):
                        if chunk:
                            fp.write(chunk)
                            total += len(chunk)
                            if progress_cb is not None:
                                progress_cb(total, expected_total)

        if total < 50_000:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"Downloaded file too small ({total} bytes); likely blocked or invalid")

        audio = MutagenFile(str(part))
        if audio is None or getattr(audio, "info", None) is None:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"Downloaded file is not a valid audio file ({target.name})")

        part.replace(target)
        return target
