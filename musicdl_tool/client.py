from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
from bs4 import BeautifulSoup
from mutagen import File as MutagenFile

PROJECT_ROOT = Path("/Users/cycle/Agents/musicdl")
DEFAULT_BIN = PROJECT_ROOT / "bin" / "music-dl"
DEFAULT_LOG = PROJECT_ROOT / "data" / "server.log"
DEFAULT_PORT = 8080
DEFAULT_BASE_URL = f"http://127.0.0.1:{DEFAULT_PORT}/music"

DEFAULT_SOURCES = [
    "netease",
    "qq",
    "kugou",
    "kuwo",
    "migu",
    "soda",
    "qianqian",
    "joox",
    "bilibili",
    "jamendo",
    "apple",
    "spotify",
]


def _parse_bitrate_kbps(val: Any) -> float:
    if not val:
        return 0.0
    s = str(val).strip().lower()
    if s in {"-", "unknown", "none"}:
        return 0.0
    if "flac" in s or "lossless" in s or "alac" in s or "wav" in s or "sq" in s:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:kbps|k)?", s)
        return max(float(m.group(1)) if m else 1000.0, 900.0)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:kbps|k)", s)
    if m:
        return float(m.group(1))
    m = re.search(r"(\d+(?:\.\d+)?)\s*mbps", s)
    if m:
        return float(m.group(1)) * 1000.0
    m = re.search(r"^\s*(\d+(?:\.\d+)?)\s*$", s)
    return float(m.group(1)) if m else 0.0


def _parse_size_mb(val: Any) -> float:
    if not val:
        return 0.0
    s = str(val).strip().lower()
    m = re.search(r"(\d+(?:\.\d+)?)\s*(gb|mb|kb|b)?", s)
    if not m:
        return 0.0
    num = float(m.group(1))
    unit = m.group(2) or "mb"
    if unit == "gb":
        return num * 1024.0
    if unit == "kb":
        return num / 1024.0
    if unit == "b":
        return num / (1024.0 * 1024.0)
    return num


def _norm_text(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"[\s\-_·.,!?'\"`’‘“”()（）\[\]【】《》/]+", "", s)
    return s


def _sanitize_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip()
    name = re.sub(r"\s+", " ", name)
    return name[:200] or "track"


def _ext_from_content_type_or_cd(content_type: str, content_disp: str, fallback: str = ".mp3") -> str:
    if content_disp:
        m = re.search(r"filename\*=UTF-8''([^;]+)", content_disp, re.I)
        if m:
            ext = Path(unquote(m.group(1))).suffix.lower()
            if ext:
                return ext
        m = re.search(r'filename="?([^";]+)"?', content_disp, re.I)
        if m:
            ext = Path(m.group(1)).suffix.lower()
            if ext:
                return ext
    ct = (content_type or "").split(";")[0].strip().lower()
    mapping = {
        "audio/flac": ".flac",
        "audio/x-flac": ".flac",
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/mp4": ".m4a",
        "audio/x-m4a": ".m4a",
        "audio/aac": ".m4a",
        "audio/ogg": ".ogg",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "audio/ape": ".ape",
    }
    return mapping.get(ct, fallback)


def _ext_from_url(url: str) -> str:
    if not url:
        return ""
    path = url.split("?", 1)[0].split("#", 1)[0]
    ext = Path(path).suffix.lower()
    if ext in {".flac", ".wav", ".m4a", ".alac", ".mp3", ".ogg", ".opus", ".aac", ".ape", ".dsf"}:
        return ext
    return ""


def _quality_tier(inspect_info: dict[str, Any]) -> int:
    url = str(inspect_info.get("url") or "")
    fmt = str(inspect_info.get("format") or inspect_info.get("ext") or "").lower()
    ext = _ext_from_url(url) or (f".{fmt}" if fmt and not fmt.startswith(".") else fmt)
    br = _parse_bitrate_kbps(inspect_info.get("bitrate"))
    if ext in {".flac", ".wav", ".alac", ".dsf", ".ape"} or br >= 700:
        return 3  # Lossless
    if br >= 300:
        return 2  # High lossy (320k)
    if br >= 160 or ext in {".m4a", ".aac", ".ogg", ".opus"}:
        return 1  # Medium
    return 0


class MusicDLClient:
    def __init__(self, base_url: str | None = None, timeout: float = 20.0):
        env_url = os.environ.get("MUSICDL_BASE_URL")
        self.base_url = (base_url or env_url or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout

    def _port(self) -> int:
        m = re.search(r":(\d+)", self.base_url)
        return int(m.group(1)) if m else DEFAULT_PORT

    def health(self) -> bool:
        try:
            with httpx.Client(timeout=2.5) as client:
                r = client.get(f"{self.base_url}/healthz")
                return r.status_code == 200 and r.json().get("status") == "ok"
        except Exception:
            return False

    def ensure_server(self, wait_seconds: float = 12.0) -> bool:
        if self.health():
            return True
        if not DEFAULT_BIN.exists():
            raise FileNotFoundError(f"music-dl binary not found at {DEFAULT_BIN}")
        DEFAULT_LOG.parent.mkdir(parents=True, exist_ok=True)
        port = str(self._port())
        log_fp = open(DEFAULT_LOG, "a", encoding="utf-8")
        subprocess.Popen(
            [str(DEFAULT_BIN), "web", "--no-browser", "-p", port],
            cwd=str(PROJECT_ROOT),
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if self.health():
                return True
            time.sleep(0.4)
        raise RuntimeError(f"music-dl web failed to start at {self.base_url}; check {DEFAULT_LOG}")

    def search(
        self,
        query: str,
        sources: list[str] | None = None,
        exact_artist: bool = False,
    ) -> list[dict[str, Any]]:
        self.ensure_server()
        params: list[tuple[str, str]] = [("q", query), ("type", "song")]
        if exact_artist:
            params.append(("exact_artist", "1"))
        use_sources = sources if sources is not None else DEFAULT_SOURCES
        for src in use_sources:
            params.append(("sources", src))

        with httpx.Client(timeout=max(self.timeout, 30.0)) as client:
            r = client.get(f"{self.base_url}/search", params=params)
            r.raise_for_status()
            html_doc = r.text

        soup = BeautifulSoup(html_doc, "html.parser")
        results: list[dict[str, Any]] = []
        for li in soup.select("li.song-card"):
            raw_extra = li.get("data-extra") or "{}"
            try:
                extra = json.loads(raw_extra) if isinstance(raw_extra, str) else raw_extra
            except json.JSONDecodeError:
                extra = {}
            dur_raw = li.get("data-duration") or "0"
            try:
                duration = int(float(dur_raw))
            except (TypeError, ValueError):
                duration = 0
            results.append(
                {
                    "id": str(li.get("data-id") or "").strip(),
                    "source": str(li.get("data-source") or "").strip(),
                    "name": str(li.get("data-name") or "").strip(),
                    "artist": str(li.get("data-artist") or "").strip(),
                    "album": str(li.get("data-album") or "").strip(),
                    "album_id": str(li.get("data-album-id") or "").strip(),
                    "duration": duration,
                    "cover": str(li.get("data-cover") or "").strip(),
                    "extra": extra if isinstance(extra, dict) else {},
                }
            )
        return [x for x in results if x["id"] and x["source"]]

    def inspect(self, song: dict[str, Any]) -> dict[str, Any]:
        self.ensure_server()
        params: dict[str, str] = {
            "id": str(song["id"]),
            "source": str(song["source"]),
        }
        if song.get("duration"):
            params["duration"] = str(song["duration"])
        if song.get("extra"):
            params["extra"] = json.dumps(song["extra"], separators=(",", ":"), ensure_ascii=False)
        try:
            with httpx.Client(timeout=self.timeout) as client:
                r = client.get(f"{self.base_url}/inspect", params=params)
                data = r.json()
                if not isinstance(data, dict):
                    return {"valid": False, "reason": f"http_{r.status_code}"}
                return data
        except Exception as e:
            return {"valid": False, "reason": f"inspect_error: {e}"}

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
        score = 0.0

        target_title = _norm_text(title or "")
        target_artist = _norm_text(artist or "")
        q_norm = _norm_text(query)

        if target_title:
            if cand_name == target_title:
                score += 50.0
            elif target_title in cand_name or cand_name in target_title:
                score += 30.0
            else:
                score -= 10.0
            # Penalize live/cover/karaoke unless requested
            for kw in ("live", "翻自", "翻唱", "伴奏", "instrumental", "cover", "dj", "remix", "ktv", "现场", "karaoke"):
                if kw in cand_name and kw not in target_title:
                    score -= 40.0
        elif q_norm:
            if q_norm in cand_name or q_norm in (cand_artist + cand_name):
                score += 35.0
            elif cand_name and cand_name in q_norm:
                score += 20.0
            for kw in ("翻自", "翻唱", "伴奏", "instrumental", "cover", "karaoke"):
                if kw in cand_name and kw not in query.lower():
                    score -= 40.0

        if target_artist:
            if cand_artist == target_artist:
                score += 35.0
            elif target_artist in cand_artist or cand_artist in target_artist:
                score += 22.0
            else:
                score -= 12.0

        if expected_duration and song.get("duration"):
            diff = abs(float(song["duration"]) - float(expected_duration))
            if diff <= 3:
                score += 20.0
            elif diff <= 8:
                score += 10.0
            elif diff <= 20:
                score += 0.0
            else:
                score -= min(30.0, diff * 0.5)

        return score

    def find_best(
        self,
        query: str,
        title: str | None = None,
        artist: str | None = None,
        expected_duration: float | None = None,
        sources: list[str] | None = None,
        max_inspect: int = 12,
        allow_preview: bool = False,
    ) -> dict[str, Any]:
        candidates = self.search(query, sources=sources)
        if not candidates:
            return {"query": query, "best": None, "candidates": []}

        # Deduplicate and rank by metadata match first, keeping diversity across sources
        seen: set[tuple[str, str]] = set()
        scored: list[dict[str, Any]] = []
        for c in candidates:
            key = (c["source"], c["id"])
            if key in seen:
                continue
            seen.add(key)
            item = dict(c)
            item["match_score"] = self.score_match(
                c, query=query, title=title, artist=artist, expected_duration=expected_duration
            )
            scored.append(item)

        scored.sort(key=lambda x: x["match_score"], reverse=True)

        # Pick top candidates across sources (at most 2 per source first)
        to_inspect: list[dict[str, Any]] = []
        per_source: dict[str, int] = {}
        overflow: list[dict[str, Any]] = []
        for item in scored:
            src = item["source"]
            if per_source.get(src, 0) < 2 and len(to_inspect) < max_inspect:
                to_inspect.append(item)
                per_source[src] = per_source.get(src, 0) + 1
            else:
                overflow.append(item)
        for item in overflow:
            if len(to_inspect) >= max_inspect:
                break
            to_inspect.append(item)

        checked: list[dict[str, Any]] = []
        for item in to_inspect:
            info = self.inspect(item)
            entry = dict(item)
            entry["inspect"] = info
            entry["valid"] = bool(info.get("valid"))
            entry["preview_only"] = bool(info.get("preview_only"))
            entry["quality_tier"] = _quality_tier(info) if entry["valid"] else -1
            entry["bitrate_kbps"] = _parse_bitrate_kbps(info.get("bitrate"))
            entry["size_mb"] = _parse_size_mb(info.get("size"))
            entry["ext"] = _ext_from_url(str(info.get("url") or ""))
            checked.append(entry)

        usable = [
            x
            for x in checked
            if x["valid"] and (allow_preview or not x["preview_only"])
        ]
        # Prefer good metadata match when deciding quality: require match_score >= 25 if any exist
        strong = [x for x in usable if x["match_score"] >= 25]
        pool = strong if strong else usable
        pool.sort(
            key=lambda x: (
                0 if x["preview_only"] else 1,
                x["quality_tier"],
                x["bitrate_kbps"],
                x["size_mb"],
                x["match_score"],
            ),
            reverse=True,
        )
        return {
            "query": query,
            "best": pool[0] if pool else None,
            "checked_count": len(checked),
            "usable_count": len(usable),
            "candidates": pool[:10] if pool else checked[:10],
        }

    def download(
        self,
        song: dict[str, Any],
        dest_dir: str | Path,
        filename: str | None = None,
        embed: bool = True,
        progress_cb: Any | None = None,
    ) -> Path:
        self.ensure_server()
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)

        params: dict[str, str] = {
            "id": str(song["id"]),
            "source": str(song["source"]),
            "name": str(song.get("name") or ""),
            "artist": str(song.get("artist") or ""),
            "album": str(song.get("album") or ""),
        }
        if song.get("cover"):
            params["cover"] = str(song["cover"])
        if embed:
            params["embed"] = "1"
        if song.get("extra"):
            params["extra"] = json.dumps(song["extra"], separators=(",", ":"), ensure_ascii=False)

        fallback_ext_hint = song.get("ext") or _ext_from_url(str((song.get("inspect") or {}).get("url") or "")) or ".mp3"
        if filename:
            hint_target = dest / f"{_sanitize_filename(Path(filename).stem)}{fallback_ext_hint}"
        else:
            base_hint = f"{song.get('artist', '')} - {song.get('name', '')}".strip(" -")
            hint_target = dest / f"{_sanitize_filename(base_hint)}{fallback_ext_hint}"
        hint_part = hint_target.with_suffix(hint_target.suffix + ".part")
        existing_size = hint_part.stat().st_size if hint_part.exists() else 0
        req_headers: dict[str, str] = {}
        if existing_size > 0:
            req_headers["Range"] = f"bytes={existing_size}-"

        timeout = httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=15.0)
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            with client.stream("GET", f"{self.base_url}/download", params=params, headers=req_headers) as r:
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
                ct = r.headers.get("content-type", "")
                cd = r.headers.get("content-disposition", "")
                fallback_ext = song.get("ext") or _ext_from_url(str((song.get("inspect") or {}).get("url") or "")) or ".mp3"
                ext = _ext_from_content_type_or_cd(ct, cd, fallback=fallback_ext)
                if filename:
                    stem = Path(filename).stem
                    target = dest / f"{_sanitize_filename(stem)}{ext}"
                else:
                    base = f"{song.get('artist', '')} - {song.get('name', '')}".strip(" -")
                    target = dest / f"{_sanitize_filename(base)}{ext}"

                part = target.with_suffix(target.suffix + ".part")
                resumed = (
                    r.status_code == 206
                    and existing_size > 0
                    and part == hint_part
                    and part.exists()
                )
                if resumed:
                    total = existing_size
                    if expected_total is not None:
                        expected_total = existing_size + expected_total
                    mode = "ab"
                else:
                    total = 0
                    mode = "wb"
                if progress_cb is not None:
                    progress_cb(total, expected_total)
                with open(part, mode) as fp:
                    for chunk in r.iter_bytes(chunk_size=65536):
                        if chunk:
                            fp.write(chunk)
                            total += len(chunk)
                            if progress_cb is not None:
                                progress_cb(total, expected_total)

        if total < 10_000:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"Downloaded file too small ({total} bytes); likely failed or blocked")

        # Validate audio file with mutagen (best effort; warn if unreadable)
        audio = MutagenFile(str(part))
        if audio is None or getattr(audio, "info", None) is None:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"Downloaded file is not a valid audio stream ({target.name})")

        part.replace(target)
        return target
