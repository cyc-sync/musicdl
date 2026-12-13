from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .dsp import compute_replaygain_ebur128, read_replaygain_db, write_replaygain_tags
from .enrich import download_cover, search_itunes, search_netease
from .lossless_check import check_lossless
from .lyrics import get_lyrics
from .tags import embed_cover, read_tags, write_tags

if TYPE_CHECKING:
    from .library_db import LibraryIndex

LOSSLESS_EXTS = frozenset({".flac", ".wav", ".alac", ".ape"})


def _norm(s: str) -> str:
    return " ".join(s.lower().strip().split())


def postprocess_track(
    path: Path | str,
    library: LibraryIndex | None = None,
    fetch_lyrics: bool = True,
    enrich_missing: bool = True,
    check_quality: bool = True,
) -> dict[str, Any]:
    path = Path(path)
    lossless: dict | None = None
    replaygain: dict[str, float] | None = None
    tags_updated: list[str] = []
    cover_embedded: bool = False
    lyrics_saved: bool = False

    # Step A: 真无损检测
    if check_quality and path.suffix.lower() in LOSSLESS_EXTS:
        try:
            res = check_lossless(path)
            verdict = res.get("verdict")
            cutoff_hz = res.get("cutoff_hz")
            lossless = {"verdict": verdict, "cutoff_hz": cutoff_hz}
        except Exception:
            pass

    # Step A2: 自动计算并写入 ReplayGain (EBU R128)
    try:
        if read_replaygain_db(path) is None:
            rg = compute_replaygain_ebur128(path)
            if rg is not None and write_replaygain_tags(
                path, rg["track_gain_db"], rg["track_peak"]
            ):
                replaygain = rg
    except Exception:
        pass

    # Step B: 补齐缺失标签与封面
    try:
        tags = read_tags(path)
    except Exception:
        tags = {}

    missing_fields = [
        f for f in ("album", "date", "tracknumber") if not tags.get(f)
    ]
    need_cover = not bool(tags.get("has_cover"))

    if enrich_missing and (missing_fields or need_cover):
        try:
            query = f"{tags.get('artist', '')} {tags.get('title') or path.stem}".strip()
            with httpx.Client(timeout=8.0) as client:
                candidates = search_netease(query, limit=5, client=client)
                if not candidates:
                    candidates = search_itunes(query, limit=5, client=client)

                if candidates:
                    title_norm = _norm(tags.get("title") or path.stem)
                    cand = None
                    for c in candidates:
                        c_title = _norm(c.get("title", ""))
                        if c_title == title_norm or title_norm in c_title or c_title in title_norm:
                            cand = c
                            break
                    if cand is None:
                        cand = candidates[0]

                    updates: dict[str, str] = {}
                    for field in ("album", "date", "tracknumber", "discnumber", "artist"):
                        if not tags.get(field) and cand.get(field):
                            updates[field] = cand[field]

                    if updates:
                        write_tags(path, updates)
                        tags_updated = sorted(updates.keys())

                    if need_cover and cand.get("cover_url"):
                        img_bytes = download_cover(cand["cover_url"], client)
                        embed_cover(path, img_bytes)
                        cover_embedded = True
        except Exception:
            pass

    # Step C: 自动获取歌词
    if fetch_lyrics:
        try:
            lyr = get_lyrics(path, fetch_online=True, force=False, save_lrc=True)
            lyrics_saved = bool(
                lyr.get("lyrics") and lyr.get("source") in ("lrclib", "netease")
            )
        except Exception:
            pass

    # Step D: 入库到 SQLite 索引
    if library is not None:
        try:
            library.upsert_track(path, lossless_info=lossless)
        except Exception:
            pass

    # Build summary
    parts: list[str] = []

    if lossless:
        verdict = lossless.get("verdict", "")
        cutoff_hz = lossless.get("cutoff_hz")
        if verdict in ("likely_lossless", "lossless", "true_lossless", "real_lossless"):
            parts.append("真无损")
        elif verdict in (
            "fake_upsampled",
            "fake_lossy_transcode",
            "suspicious_cutoff",
            "suspect",
            "fake",
            "lossy_transcode",
            "fake_lossless",
            "suspected_fake",
            "suspect_fake",
        ):
            if cutoff_hz:
                cutoff_khz = round(cutoff_hz / 1000, 1)
                parts.append(f"疑似假无损({cutoff_khz}kHz)")
            else:
                parts.append("疑似假无损")
        else:
            parts.append(verdict)

    if replaygain is not None:
        parts.append("已写RG")

    if tags_updated or cover_embedded:
        fields = tags_updated + (["cover"] if cover_embedded else [])
        parts.append("已补标签(" + ",".join(fields) + ")")

    if lyrics_saved:
        parts.append("已存歌词")

    if parts:
        summary = " · ".join(parts)
    else:
        summary = "已入库" if library is not None else "完成"

    return {
        "lossless": lossless,
        "replaygain": replaygain,
        "tags_updated": tags_updated,
        "cover_embedded": cover_embedded,
        "lyrics_saved": lyrics_saved,
        "summary": summary,
    }