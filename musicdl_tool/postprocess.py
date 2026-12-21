from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .dsp import compute_replaygain_ebur128, read_replaygain_db, write_replaygain_tags
from .enrich import download_cover, search_itunes, search_netease
from .lossless_check import check_lossless
from .lyrics import get_lyrics
from .tags import embed_cover, read_tags, write_tags

if TYPE_CHECKING: from .library_db import LibraryIndex

LOSSLESS_EXTS = frozenset({".flac", ".wav", ".alac", ".ape"})

def _norm(s: str) -> str:
    return " ".join(s.lower().strip().split())

def postprocess_track(
    path: Path | str,
    library: LibraryIndex | None = None,
    fetch_lyrics: bool = True,
    enrich_missing: bool = True,
    check_quality: bool = True,
    cover_bytes: bytes | None = None,
    force_cover: bool = False,
    album_override: str | None = None,
    albumartist_override: str | None = None,
    date_override: str | None = None,
) -> dict[str, Any]:
    path = Path(path)
    lossless: dict | None = None
    replaygain: dict[str, float] | None = None
    tags_updated: list[str] = []
    cover_embedded: bool = False
    lyrics_saved: bool = False
    if check_quality and path.suffix.lower() in LOSSLESS_EXTS:
        try:
            res = check_lossless(path)
            verdict = res.get("verdict")
            cutoff_hz = res.get("cutoff_hz")
            lossless = {"verdict": verdict, "cutoff_hz": cutoff_hz}
        except Exception: pass
    try:
        if read_replaygain_db(path) is None:
            rg = compute_replaygain_ebur128(path)
            if rg is not None and write_replaygain_tags(path, rg["track_gain_db"], rg["track_peak"]): replaygain = rg
    except Exception: pass
    try:
        tags = read_tags(path)
    except Exception: tags = {}
    override_updates: dict[str, str] = {}
    if album_override and str(album_override).strip():
        val = str(album_override).strip()
        if tags.get("album") != val:
            override_updates["album"] = val
    if albumartist_override and str(albumartist_override).strip():
        val = str(albumartist_override).strip()
        if tags.get("albumartist") != val:
            override_updates["albumartist"] = val
    if date_override and str(date_override).strip():
        val = str(date_override).strip()
        if tags.get("date") != val:
            override_updates["date"] = val
    if override_updates:
        try:
            write_tags(path, override_updates)
            tags.update(override_updates)
            tags_updated = sorted(set(tags_updated) | set(override_updates.keys()))
        except Exception:
            pass
    need_cover = not bool(tags.get("has_cover"))
    if cover_bytes and (force_cover or need_cover):
        try:
            embed_cover(path, cover_bytes)
            cover_embedded = True
            need_cover = False
        except Exception:
            pass
    missing_fields = [f for f in ("album", "date", "tracknumber") if not tags.get(f)]
    if enrich_missing and (missing_fields or need_cover):
        try:
            album_tag = str(tags.get("album") or "").strip()
            title_str = str(tags.get("title") or path.stem).strip()
            artist_str = str(tags.get("artist") or "").strip()
            query = " ".join(p for p in (artist_str, title_str, album_tag) if p).strip()
            with httpx.Client(timeout=8.0) as client:
                candidates = search_netease(query, limit=5, client=client)
                if not candidates: candidates = search_itunes(query, limit=5, client=client)
                if candidates:
                    title_norm = _norm(title_str)
                    album_norm = _norm(album_tag) if album_tag else ""
                    cand = None
                    if album_norm:
                        for c in candidates:
                            c_title = _norm(c.get("title", ""))
                            c_album = _norm(c.get("album", ""))
                            title_ok = c_title == title_norm or title_norm in c_title or c_title in title_norm
                            album_ok = c_album == album_norm or album_norm in c_album or c_album in album_norm
                            if title_ok and album_ok:
                                cand = c
                                break
                    if cand is None:
                        for c in candidates:
                            c_title = _norm(c.get("title", ""))
                            if c_title == title_norm or title_norm in c_title or c_title in title_norm:
                                cand = c
                                break
                    if cand is None: cand = candidates[0]
                    updates: dict[str, str] = {}
                    for field in ("album", "date", "tracknumber", "discnumber", "artist"):
                        if not tags.get(field) and cand.get(field): updates[field] = cand[field]
                    if updates:
                        write_tags(path, updates)
                        tags_updated = sorted(set(tags_updated) | set(updates.keys()))
                    if need_cover and cand.get("cover_url"):
                        img_bytes = download_cover(cand["cover_url"], client)
                        embed_cover(path, img_bytes)
                        cover_embedded = True
        except Exception: pass
    if fetch_lyrics:
        try:
            lyr = get_lyrics(path, fetch_online=True, force=False, save_lrc=True)
            lyrics_saved = bool(lyr.get("lyrics") and lyr.get("source") in ("lrclib", "netease"))
        except Exception: pass
    if library is not None:
        try:
            library.upsert_track(path, lossless_info=lossless)
        except Exception: pass
    parts: list[str] = []
    if lossless:
        verdict = lossless.get("verdict", "")
        cutoff_hz = lossless.get("cutoff_hz")
        if verdict in ("likely_lossless", "lossless", "true_lossless", "real_lossless"): parts.append("真无损")
        elif verdict in ("fake_upsampled", "fake_lossy_transcode", "suspicious_cutoff", "suspect", "fake", "lossy_transcode", "fake_lossless", "suspected_fake", "suspect_fake",):
            if cutoff_hz:
                cutoff_khz = round(cutoff_hz / 1000, 1)
                parts.append(f"疑似假无损({cutoff_khz}kHz)")
            else: parts.append("疑似假无损")
        else: parts.append(verdict)
    if replaygain is not None: parts.append("已写RG")
    if tags_updated or cover_embedded:
        fields = tags_updated + (["cover"] if cover_embedded else [])
        parts.append("已补标签(" + ",".join(fields) + ")")
    if lyrics_saved: parts.append("已存歌词")
    if parts: summary = " · ".join(parts)
    else: summary = "已入库" if library is not None else "完成"
    return {"lossless": lossless, "replaygain": replaygain, "tags_updated": tags_updated, "cover_embedded": cover_embedded, "lyrics_saved": lyrics_saved, "summary": summary,}
