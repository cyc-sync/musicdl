from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from .tags import AUDIO_EXTS, BACKUP_DIR, SKIP_DIRS, detect_image_mime, embed_cover, read_tags, write_tags

COVER_CACHE_DIR = Path("/Users/cycle/Agents/musicdl/data/cover_cache")
NETEASE_HEADERS = {"Referer": "https://music.163.com/", "User-Agent": "Mozilla/5.0"}

_ITUNES_LOCK = threading.Lock()
_ITUNES_LAST_TS = 0.0
_ITUNES_MIN_INTERVAL = 1.5


def _has_cjk(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF or 0x3040 <= code <= 0x30FF:
            return True
    return False


def _is_primarily_non_chinese(text: str) -> bool:
    """True if text has mostly Latin/Japanese/non-Han characters."""
    han = sum(1 for ch in text if 0x4E00 <= ord(ch) <= 0x9FFF or 0x3400 <= ord(ch) <= 0x4DBF)
    alpha = sum(1 for ch in text if ch.isalpha())
    if alpha == 0:
        return False
    return (han / alpha) < 0.2


def _norm_album(s: str) -> str:
    return re.sub(r"[\s\-_·.,!?'\"()（）\[\]【】《》/\\:：]+", "", unicodedata.normalize("NFC", s or "")).lower()


def _derive_artist_title(item: dict[str, Any]) -> tuple[str, str]:
    artist = (item.get("artist") or "").strip()
    title = (item.get("title") or "").strip()
    stem = unicodedata.normalize("NFC", Path(item["file"]).stem)
    if (not artist or not title) and " - " in stem:
        fn_artist, fn_title = stem.split(" - ", 1)
        if not artist:
            artist = fn_artist.strip()
        if not title:
            title = fn_title.strip()
    elif not title:
        title = stem.strip()
    return artist, title


def search_netease(query: str, limit: int = 6, client: httpx.Client | None = None) -> list[dict[str, Any]]:
    q = (query or "").strip()
    if not q:
        return []
    own = client is None
    cli = client or httpx.Client(timeout=10.0, follow_redirects=True)
    try:
        resp = cli.post(
            "https://music.163.com/api/cloudsearch/pc",
            data={"s": q, "type": 1, "limit": limit},
            headers=NETEASE_HEADERS,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        songs = (data.get("result") or {}).get("songs") or []
        out: list[dict[str, Any]] = []
        for s in songs:
            al = s.get("al") or {}
            ar = s.get("ar") or []
            pic = str(al.get("picUrl") or "").strip()
            if pic.startswith("http://"):
                pic = "https://" + pic[len("http://") :]
            pub_ts = al.get("publishTime")
            pub_year = ""
            if isinstance(pub_ts, (int, float)) and pub_ts > 0:
                try:
                    import datetime as _dt

                    pub_year = str(_dt.datetime.fromtimestamp(pub_ts / 1000.0, tz=_dt.timezone.utc).year)
                except (OSError, OverflowError, ValueError):
                    pub_year = ""
            out.append(
                {
                    "id": s.get("id"),
                    "source": "netease",
                    "title": str(s.get("name") or "").strip(),
                    "artist": " / ".join(str(a.get("name") or "").strip() for a in ar if a.get("name")),
                    "album": str(al.get("name") or "").strip(),
                    "duration": round((s.get("dt") or 0) / 1000.0, 1),
                    "cover_url": pic,
                    "tracknumber": str(s.get("no") or "").strip(),
                    "discnumber": str(s.get("cd") or "").strip(),
                    "date": pub_year,
                }
            )
        return out
    except Exception:
        return []
    finally:
        if own:
            cli.close()


def search_itunes(query: str, limit: int = 5, client: httpx.Client | None = None) -> list[dict[str, Any]]:
    global _ITUNES_LAST_TS
    q = (query or "").strip()
    if not q:
        return []

    with _ITUNES_LOCK:
        now = time.monotonic()
        wait = _ITUNES_MIN_INTERVAL - (now - _ITUNES_LAST_TS)
        if wait > 0:
            time.sleep(wait)
        _ITUNES_LAST_TS = time.monotonic()

    own = client is None
    cli = client or httpx.Client(timeout=10.0, follow_redirects=True)
    try:
        resp = cli.get(
            "https://itunes.apple.com/search",
            params={"term": q, "media": "music", "entity": "song", "limit": limit},
        )
        if resp.status_code in (403, 429) or resp.status_code != 200:
            return []
        results = resp.json().get("results") or []
        out: list[dict[str, Any]] = []
        for x in results:
            art = str(x.get("artworkUrl100") or "").strip()
            if art:
                art = art.replace("100x100bb", "800x800bb")
            dur_ms = x.get("trackTimeMillis") or 0
            out.append(
                {
                    "source": "itunes",
                    "title": str(x.get("trackName") or "").strip(),
                    "artist": str(x.get("artistName") or "").strip(),
                    "album": str(x.get("collectionName") or "").strip(),
                    "duration": round(dur_ms / 1000.0, 1) if dur_ms else 0.0,
                    "cover_url": art,
                    "tracknumber": str(x.get("trackNumber") or "").strip(),
                    "discnumber": str(x.get("discNumber") or "").strip(),
                    "date": str(x.get("releaseDate") or "").strip()[:4],
                }
            )
        return out
    except Exception:
        return []
    finally:
        if own:
            cli.close()


def _dedupe_candidates(cands: list[dict[str, Any]], cap: int = 8) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str, str]] = set()
    out: list[dict[str, Any]] = []
    for c in cands:
        key = (
            c.get("source", ""),
            (c.get("title") or "").strip().lower(),
            (c.get("artist") or "").strip().lower(),
            (c.get("album") or "").strip().lower(),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
        if len(out) >= cap:
            break
    return out


def _fetch_for_track(item: dict[str, Any], client: httpx.Client) -> dict[str, Any]:
    artist, title = _derive_artist_title(item)
    album = (item.get("album") or "").strip()
    dur = float(item.get("duration") or 0.0)
    need_album = not album
    need_cover = not item.get("has_cover")

    cands: list[dict[str, Any]] = []
    base_q = f"{artist} {title}".strip()

    if album:
        cands.extend(search_netease(f"{base_q} {album}", limit=5, client=client))
        if len(cands) < 2:
            cands.extend(search_netease(base_q, limit=5, client=client))
    else:
        cands.extend(search_netease(base_q, limit=8, client=client))

    # Decide whether to call iTunes fallback (throttled globally)
    has_good_ne = any(
        c.get("cover_url") and (dur <= 0 or abs(float(c.get("duration") or 0) - dur) <= 5.0)
        for c in cands
    )
    local_alb_norm = _norm_album(album)
    ne_matched_album = bool(
        local_alb_norm
        and any(
            c.get("cover_url")
            and (local_alb_norm in _norm_album(c.get("album", "")) or _norm_album(c.get("album", "")) in local_alb_norm)
            for c in cands
            if c.get("album")
        )
    )
    non_chinese = _is_primarily_non_chinese(base_q)

    if (not has_good_ne) or (non_chinese and not ne_matched_album):
        it_q = f"{base_q} {album}".strip() if (album and non_chinese) else base_q
        cands.extend(search_itunes(it_q, limit=5, client=client))

    cands = _dedupe_candidates(cands, cap=8)

    return {
        "file": item["file"],
        "ext": item["ext"],
        "title": title,
        "artist": artist,
        "album": album,
        "duration": dur,
        "has_cover": bool(item.get("has_cover")),
        "need_album": need_album,
        "need_cover": need_cover,
        "candidates": cands,
    }


def fetch_candidates_for_library(
    music_dir: str | Path,
    out_path: str | Path,
    max_workers: int = 4,
) -> dict[str, Any]:
    root = Path(music_dir)
    if not root.exists():
        raise FileNotFoundError(f"Music directory not found: {root}")

    targets: list[dict[str, Any]] = []
    missing_album_count = 0
    missing_cover_count = 0

    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith(".") or entry.name in SKIP_DIRS:
            continue
        if not entry.is_file() or entry.suffix.lower() not in AUDIO_EXTS:
            continue
        info = read_tags(entry)
        if info.get("error"):
            continue
        need_alb = not (info.get("album") or "").strip()
        need_cov = not bool(info.get("has_cover"))
        if need_alb or need_cov:
            targets.append(info)
            if need_alb:
                missing_album_count += 1
            if need_cov:
                missing_cover_count += 1

    results_by_file: dict[str, dict[str, Any]] = {}
    with httpx.Client(timeout=10.0, follow_redirects=True) as client:
        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            futs = {pool.submit(_fetch_for_track, item, client): item["file"] for item in targets}
            for fut in as_completed(futs):
                fname = futs[fut]
                try:
                    results_by_file[fname] = fut.result()
                except Exception as e:
                    orig = next((t for t in targets if t["file"] == fname), {})
                    artist, title = _derive_artist_title(orig) if orig else ("", fname)
                    results_by_file[fname] = {
                        "file": fname,
                        "ext": orig.get("ext", ""),
                        "title": title,
                        "artist": artist,
                        "album": orig.get("album", ""),
                        "duration": orig.get("duration", 0.0),
                        "has_cover": bool(orig.get("has_cover")),
                        "need_album": not bool(orig.get("album")),
                        "need_cover": not bool(orig.get("has_cover")),
                        "candidates": [],
                        "fetch_error": str(e),
                    }

    items = [results_by_file[t["file"]] for t in targets]
    with_cands = sum(1 for it in items if it.get("candidates"))
    payload = {
        "music_dir": str(root),
        "scanned_at": datetime.now().isoformat(timespec="seconds"),
        "total_target": len(items),
        "missing_album_count": missing_album_count,
        "missing_cover_count": missing_cover_count,
        "with_candidates_count": with_cands,
        "without_candidates_count": len(items) - with_cands,
        "items": items,
    }
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def download_cover(url: str, client: httpx.Client) -> bytes:
    raw_url = (url or "").strip()
    if raw_url.startswith("http://"):
        raw_url = "https://" + raw_url[len("http://") :]

    fetch_url = raw_url
    is_netease_resized = False
    if "music.126.net" in fetch_url and "param=" not in fetch_url:
        fetch_url = f"{fetch_url}?param=800y800"
        is_netease_resized = True

    COVER_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_key = hashlib.sha256(fetch_url.encode("utf-8")).hexdigest()[:16]
    cache_file = COVER_CACHE_DIR / f"{cache_key}.img"
    if cache_file.exists():
        cached = cache_file.read_bytes()
        if len(cached) >= 1024 and detect_image_mime(cached) is not None:
            return cached

    def _get(target_url: str) -> bytes:
        resp = client.get(target_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15.0)
        resp.raise_for_status()
        return resp.content

    data = _get(fetch_url)
    if (len(data) < 1024 or detect_image_mime(data) is None) and is_netease_resized:
        data = _get(raw_url)

    if len(data) < 1024 or detect_image_mime(data) is None:
        raise ValueError(f"Invalid cover image downloaded from {fetch_url} ({len(data)} bytes)")

    cache_file.write_bytes(data)
    return data


def apply_enrich_plan(
    plan_path: str | Path,
    music_dir: str | Path,
    dry_run: bool = True,
    min_confidence: str = "medium",
) -> dict[str, Any]:
    root = Path(music_dir)
    raw = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    items = raw.get("items", raw) if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("Enrich plan JSON must be a list or an object with an 'items' list")

    conf_level = (min_confidence or "medium").strip().lower()
    if conf_level == "high":
        allowed = {"high"}
    elif conf_level == "low":
        allowed = {"high", "medium", "low"}
    else:
        allowed = {"high", "medium"}

    updated_album = 0
    embedded_cover = 0
    skipped_low_confidence = 0
    skipped_no_change = 0
    skipped_items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    backup_records: list[dict[str, Any]] = []

    with httpx.Client(timeout=15.0, follow_redirects=True) as client:
        for entry in items:
            rel_file = entry.get("file")
            if not rel_file:
                continue
            conf = str(entry.get("confidence") or "low").strip().lower()
            reason = str(entry.get("reason") or "").strip()
            if conf not in allowed:
                skipped_low_confidence += 1
                skipped_items.append({"file": rel_file, "confidence": conf, "reason": reason})
                continue

            target = root / rel_file
            if not target.exists():
                errors.append({"file": rel_file, "error": "file_not_found"})
                continue

            before = read_tags(target)
            if before.get("error"):
                errors.append({"file": rel_file, "error": f"read_error:{before['error']}"})
                continue

            new_album = str(entry.get("album") or "").strip()
            cover_url = str(entry.get("cover_url") or "").strip()

            # Strict safety guards: NEVER overwrite existing album or cover!
            do_album = bool(not (before.get("album") or "").strip() and new_album)
            do_cover = bool(not bool(before.get("has_cover")) and cover_url)

            if not do_album and not do_cover:
                skipped_no_change += 1
                continue

            backup_records.append(
                {
                    "file": rel_file,
                    "before": before,
                    "planned_album": new_album if do_album else None,
                    "planned_cover_url": cover_url if do_cover else None,
                    "confidence": conf,
                    "reason": reason,
                }
            )

            if dry_run:
                if do_album:
                    updated_album += 1
                if do_cover:
                    embedded_cover += 1
                continue

            try:
                if do_album:
                    write_tags(target, {"album": new_album})
                    updated_album += 1
                if do_cover:
                    img_bytes = download_cover(cover_url, client)
                    embed_cover(target, img_bytes)
                    embedded_cover += 1
            except Exception as e:
                errors.append({"file": rel_file, "error": str(e)})

    backup_file = None
    if not dry_run and backup_records:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_file = BACKUP_DIR / f"enrich_backup_{ts}.json"
        backup_file.write_text(json.dumps(backup_records, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "dry_run": dry_run,
        "min_confidence": conf_level,
        "updated_album": updated_album,
        "embedded_cover": embedded_cover,
        "skipped_low_confidence": skipped_low_confidence,
        "skipped_no_change": skipped_no_change,
        "error_count": len(errors),
        "backup_file": str(backup_file) if backup_file else None,
        "errors": errors,
        "skipped_items": skipped_items,
    }
