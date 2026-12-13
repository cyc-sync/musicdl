from __future__ import annotations

import csv
import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from .client import MusicDLClient
from .lossless_check import check_lossless, compare_audio_content
from .pymusicdl_client import PyMusicDLClient
from .tags import read_tags, write_tags

DEFAULT_STAGING_DIR = Path("/Users/cycle/Agents/musicdl/data/staging")

FAST_LOSSLESS_SOURCES = ["QQMusicClient"]
FALLBACK_SOURCES = ["NeteaseMusicClient", "KuwoMusicClient"]

DEFAULT_CSV = Path("/Volumes/Sandisk TF/音乐/检测报告/无损检测报告.csv")
DEFAULT_MUSIC_DIR = Path("/Volumes/Sandisk TF/音乐")
DEFAULT_BACKUP_DIR = Path("/Volumes/Sandisk TF/音乐/_backup_replaced")


def load_flagged_rows(
    csv_path: str | Path = DEFAULT_CSV,
    grades: tuple[str, ...] = ("A", "B", "C"),
) -> list[dict[str, str]]:
    want = {g.strip().upper() for g in grades}
    rows: list[dict[str, str]] = []
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as fp:
        for row in csv.DictReader(fp):
            verdict = (row.get("判定") or "").strip()
            letter = verdict[:1].upper()
            if letter in want:
                rows.append(row)
    return rows


def _guess_artist_title(filename: str, tags: dict[str, Any]) -> tuple[str, str]:
    artist = (tags.get("artist") or "").strip()
    title = (tags.get("title") or "").strip()
    stem = Path(filename).stem
    if " - " in stem:
        fn_artist, fn_title = stem.split(" - ", 1)
        artist = artist or fn_artist.strip()
        title = title or fn_title.strip()
    elif not title:
        title = stem
    return artist, title


def _find_best_with_engine(
    engine: str,
    query: str,
    title: str | None = None,
    artist: str | None = None,
    expected_duration: float | None = None,
    sources: list[str] | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    if engine == "go":
        return MusicDLClient(base_url=base_url).find_best(
            query=query, title=title, artist=artist, expected_duration=expected_duration, sources=sources
        )
    if engine == "pymusicdl":
        if sources:
            return PyMusicDLClient().find_best(
                query=query, title=title, artist=artist, expected_duration=expected_duration, sources=sources
            )
        res = PyMusicDLClient().find_best(
            query=query,
            title=title,
            artist=artist,
            expected_duration=expected_duration,
            sources=FAST_LOSSLESS_SOURCES,
        )
        if res.get("best") and res["best"].get("quality_tier", 0) >= 3:
            return res
        res_fb = PyMusicDLClient().find_best(
            query=query,
            title=title,
            artist=artist,
            expected_duration=expected_duration,
            sources=FALLBACK_SOURCES,
        )
        b1, b2 = res.get("best"), res_fb.get("best")
        if b2 and (not b1 or b2.get("quality_tier", -1) > b1.get("quality_tier", -1)):
            return res_fb
        return res
    # both
    res_py = PyMusicDLClient().find_best(
        query=query, title=title, artist=artist, expected_duration=expected_duration, sources=sources
    )
    if res_py.get("best") and res_py["best"].get("quality_tier", 0) >= 3:
        return res_py
    res_go = MusicDLClient(base_url=base_url).find_best(
        query=query, title=title, artist=artist, expected_duration=expected_duration, sources=sources
    )
    b_py, b_go = res_py.get("best"), res_go.get("best")
    if b_go and (not b_py or b_go.get("quality_tier", -1) > b_py.get("quality_tier", -1)):
        return res_go
    return res_py


def plan_replacements(
    csv_path: str | Path = DEFAULT_CSV,
    music_dir: str | Path = DEFAULT_MUSIC_DIR,
    out_path: str | Path | None = None,
    grades: tuple[str, ...] = ("A", "B", "C"),
    sources: list[str] | None = None,
    limit: int | None = None,
    engine: str = "pymusicdl",
    base_url: str | None = None,
) -> dict[str, Any]:
    root = Path(music_dir)
    flagged = load_flagged_rows(csv_path, grades=grades)
    if limit is not None:
        flagged = flagged[:limit]

    if engine in ("go", "both"):
        MusicDLClient(base_url=base_url).ensure_server()

    entries: list[dict[str, Any]] = []
    done_files: set[str] = set()
    out = Path(out_path) if out_path else None
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists():
            try:
                prev = json.loads(out.read_text(encoding="utf-8"))
                for e in prev.get("entries", []):
                    if e.get("file") and e.get("best"):
                        entries.append(e)
                        done_files.add(e["file"])
                if done_files:
                    print(f"Resuming: skipping {len(done_files)} already-matched tracks.", flush=True)
            except Exception:
                pass
    for idx, row in enumerate(flagged, 1):
        filename = row["文件"]
        if filename in done_files:
            continue
        fpath = root / filename
        tags = read_tags(fpath) if fpath.exists() else {}
        artist, title = _guess_artist_title(filename, tags)
        dur = None
        try:
            dur = float(row.get("时长(s)") or 0) or tags.get("duration")
        except ValueError:
            dur = tags.get("duration")

        query = f"{artist} {title}".strip()
        try:
            res = _find_best_with_engine(
                engine=engine,
                query=query,
                title=title,
                artist=artist,
                expected_duration=dur,
                sources=sources,
                base_url=base_url,
            )
        except Exception as exc:
            print(f"[{idx}/{len(flagged)}] {filename} -> ERROR: {exc}", flush=True)
            res = {"best": None, "usable_count": 0}
        best = res.get("best")
        print(
            f"[{idx}/{len(flagged)}] {filename} -> "
            + (f"{best['source']} {best.get('ext')} {best.get('file_size')} tier={best.get('quality_tier')} match={best.get('match_score'):.0f}" if best else "NO_MATCH"),
            flush=True,
        )
        entries.append(
            {
                "file": filename,
                "exists": fpath.exists(),
                "verdict": row.get("判定", ""),
                "reason": row.get("依据", ""),
                "current_format": row.get("格式", ""),
                "current_sample_rate": row.get("采样率(Hz)", ""),
                "current_bit_depth": row.get("位深(bit)", ""),
                "duration": dur,
                "query": query,
                "best": best,
                "usable_count": res.get("usable_count", 0),
                "approved": False,
            }
        )
        if out:
            partial = {
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "csv_path": str(csv_path),
                "music_dir": str(root),
                "grades": list(grades),
                "total_flagged": len(flagged),
                "processed_count": len(entries),
                "found_count": sum(1 for e in entries if e["best"]),
                "lossless_found_count": sum(1 for e in entries if e["best"] and e["best"].get("quality_tier") == 3),
                "entries": entries,
            }
            out.write_text(json.dumps(partial, ensure_ascii=False, indent=2), encoding="utf-8")

    plan = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "csv_path": str(csv_path),
        "music_dir": str(root),
        "grades": list(grades),
        "total_flagged": len(entries),
        "found_count": sum(1 for e in entries if e["best"]),
        "lossless_found_count": sum(1 for e in entries if e["best"] and e["best"].get("quality_tier") == 3),
        "entries": entries,
    }
    if out_path:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return plan


def execute_replacements(
    plan_path: str | Path,
    music_dir: str | Path = DEFAULT_MUSIC_DIR,
    backup_dir: str | Path = DEFAULT_BACKUP_DIR,
    dry_run: bool = True,
    only_approved: bool = True,
    min_quality_tier: int = 3,
    allow_unverified: bool = False,
    min_similarity: float = 0.75,
    max_duration_diff_s: float = 6.0,
) -> dict[str, Any]:
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    root = Path(music_dir)
    backup = Path(backup_dir)
    staging = DEFAULT_STAGING_DIR
    client = MusicDLClient()

    results: list[dict[str, Any]] = []
    for entry in plan.get("entries", []):
        best = entry.get("best")
        if not best:
            results.append({"file": entry["file"], "status": "skipped_no_candidate"})
            continue
        if only_approved and not entry.get("approved"):
            results.append({"file": entry["file"], "status": "skipped_not_approved"})
            continue
        if best.get("quality_tier", -1) < min_quality_tier:
            results.append({"file": entry["file"], "status": f"skipped_low_tier_{best.get('quality_tier')}"})
            continue

        old_path = root / entry["file"]
        if dry_run:
            results.append(
                {
                    "file": entry["file"],
                    "status": "would_replace",
                    "source": best["source"],
                    "bitrate": (best.get("inspect") or {}).get("bitrate") or best.get("bitrate"),
                    "size": (best.get("inspect") or {}).get("size") or best.get("file_size"),
                }
            )
            continue

        # Download into staging dir first; only move into music_dir after passing all gates
        staging.mkdir(parents=True, exist_ok=True)
        old_tags = read_tags(old_path) if old_path.exists() else {}
        if best.get("engine") == "pymusicdl" or best.get("download_url"):
            staged_file = PyMusicDLClient().download(best, dest_dir=staging, filename=Path(entry["file"]).stem)
        else:
            staged_file = client.download(best, dest_dir=staging, filename=Path(entry["file"]).stem, embed=True)

        # Gate 1: true lossless spectrum check
        chk = check_lossless(staged_file)
        if not allow_unverified and chk["verdict"] != "likely_lossless":
            staged_file.unlink(missing_ok=True)
            results.append(
                {
                    "file": entry["file"],
                    "status": "rejected_not_lossless",
                    "lossless_check": chk["verdict"],
                    "lossless_reason": chk["reason"],
                }
            )
            continue

        # Gate 2: duration + audio content similarity check against original file
        cmp_res = None
        if old_path.exists():
            cmp_res = compare_audio_content(
                old_path,
                staged_file,
                min_similarity=min_similarity,
                max_duration_diff_s=max_duration_diff_s,
            )
            if not allow_unverified and not cmp_res["same_content"]:
                staged_file.unlink(missing_ok=True)
                results.append(
                    {
                        "file": entry["file"],
                        "status": "rejected_content_mismatch",
                        "duration_diff_s": cmp_res["duration_diff_s"],
                        "content_similarity": cmp_res["similarity"],
                        "content_reason": cmp_res["reason"],
                        "lossless_check": chk["verdict"],
                    }
                )
                continue

        # Preserve clean existing tags if new file lacks them
        preserve: dict[str, str] = {}
        new_tags = read_tags(staged_file)
        for k in ("title", "artist", "album", "albumartist", "tracknumber", "discnumber", "date", "genre"):
            if not new_tags.get(k) and old_tags.get(k):
                preserve[k] = str(old_tags[k])
        if preserve:
            try:
                write_tags(staged_file, preserve)
            except Exception:
                pass

        new_file = root / staged_file.name
        if old_path.exists() and old_path.resolve() != new_file.resolve():
            backup.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_path), str(backup / old_path.name))
        shutil.move(str(staged_file), str(new_file))

        results.append(
            {
                "file": entry["file"],
                "status": "replaced",
                "new_file": new_file.name,
                "lossless_check": chk["verdict"],
                "lossless_reason": chk["reason"],
                "duration_diff_s": cmp_res["duration_diff_s"] if cmp_res else None,
                "content_similarity": cmp_res["similarity"] if cmp_res else None,
            }
        )

    return {"dry_run": dry_run, "results": results}
