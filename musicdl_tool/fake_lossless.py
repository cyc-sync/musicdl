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

DEFAULT_STAGING_DIR = Path(__file__).resolve().parent.parent / "data" / "staging"

FAST_LOSSLESS_SOURCES = ["QQMusicClient"]
FALLBACK_SOURCES = ["NeteaseMusicClient", "KuwoMusicClient"]

DEFAULT_CSV = Path("/Volumes/Sandisk TF/音乐/检测报告/无损检测报告.csv")
DEFAULT_MUSIC_DIR = Path("/Volumes/Sandisk TF/音乐")
DEFAULT_BACKUP_DIR = Path("/Volumes/Sandisk TF/音乐/_backup_replaced")

def load_flagged_rows(csv_path: str | Path = DEFAULT_CSV, grades: tuple[str, ...] = ("A", "B", "C"),) -> list[dict[str, str]]:
    want = {g.strip().upper() for g in grades}
    rows: list[dict[str, str]] = []
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as fp:
        for row in csv.DictReader(fp):
            verdict = (row.get("判定") or "").strip()
            letter = verdict[:1].upper()
            if letter in want: rows.append(row)
    return rows

def _guess_artist_title(filename: str, tags: dict[str, Any]) -> tuple[str, str]:
    artist = (tags.get("artist") or "").strip()
    title = (tags.get("title") or "").strip()
    stem = Path(filename).stem
    if " - " in stem:
        fn_artist, fn_title = stem.split(" - ", 1)
        artist = artist or fn_artist.strip()
        title = title or fn_title.strip()
    elif not title: title = stem
    return artist, title

def _find_best_with_engine(
    engine: str,
    query: str,
    title: str | None = None,
    artist: str | None = None,
    expected_duration: float | None = None,
    sources: list[str] | None = None,
    base_url: str | None = None,
    max_inspect: int = 12,
    allow_preview: bool = False,
) -> dict[str, Any]:
    if engine == "go":
        return MusicDLClient(base_url=base_url).find_best(
            query=query, title=title, artist=artist, expected_duration=expected_duration,
            sources=sources, max_inspect=max_inspect, allow_preview=allow_preview,
        )
    if engine == "pymusicdl":
        if sources:
            return PyMusicDLClient().find_best(
                query=query, title=title, artist=artist, expected_duration=expected_duration,
                sources=sources, allow_preview=allow_preview,
            )
        res = PyMusicDLClient().find_best(
            query=query, title=title, artist=artist, expected_duration=expected_duration,
            sources=FAST_LOSSLESS_SOURCES, allow_preview=allow_preview,
        )
        if res.get("best") and res["best"].get("quality_tier", 0) >= 3: return res
        res_fb = PyMusicDLClient().find_best(
            query=query, title=title, artist=artist, expected_duration=expected_duration,
            sources=FALLBACK_SOURCES, allow_preview=allow_preview,
        )
        b1, b2 = res.get("best"), res_fb.get("best")
        if b2 and (not b1 or b2.get("quality_tier", -1) > b1.get("quality_tier", -1)): return res_fb
        return res
    res_py = PyMusicDLClient().find_best(
        query=query, title=title, artist=artist, expected_duration=expected_duration,
        sources=sources, allow_preview=allow_preview,
    )
    if res_py.get("best") and res_py["best"].get("quality_tier", 0) >= 3: return res_py
    res_go = MusicDLClient(base_url=base_url).find_best(
        query=query, title=title, artist=artist, expected_duration=expected_duration,
        sources=sources, max_inspect=max_inspect, allow_preview=allow_preview,
    )
    b_py, b_go = res_py.get("best"), res_go.get("best")
    if b_go and (not b_py or b_go.get("quality_tier", -1) > b_py.get("quality_tier", -1)): return res_go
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
    root = Path(music_dir).resolve()
    flagged = load_flagged_rows(csv_path, grades=grades)
    if limit is not None: flagged = flagged[:limit]
    if engine in ("go", "both"): MusicDLClient(base_url=base_url).ensure_server()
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
                if done_files: print(f"Resuming: skipping {len(done_files)} already-matched tracks.", flush=True)
            except Exception: pass
    for idx, row in enumerate(flagged, 1):
        filename = row["文件"]
        if filename in done_files: continue
        # Validate path is strictly inside music_dir
        fpath_rel = Path(filename)
        if ".." in fpath_rel.parts:
            print(f"[{idx}/{len(flagged)}] {filename} -> SKIPPED_INVALID_PATH", flush=True)
            continue
        fpath = root / fpath_rel
        try:
            fpath.resolve().relative_to(root)
        except ValueError:
            print(f"[{idx}/{len(flagged)}] {filename} -> SKIPPED_TRAVERSAL", flush=True)
            continue
        tags = read_tags(fpath) if fpath.exists() else {}
        artist, title = _guess_artist_title(filename, tags)
        dur = None
        try:
            dur = float(row.get("时长(s)") or 0) or tags.get("duration")
        except ValueError: dur = tags.get("duration")
        query = f"{artist} {title}".strip()
        try:
            res = _find_best_with_engine(engine=engine, query=query, title=title, artist=artist, expected_duration=dur, sources=sources, base_url=base_url,)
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
    root = Path(music_dir).resolve()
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
        # Validate path is strictly inside music_dir
        rel_entry = Path(entry["file"])
        if ".." in rel_entry.parts:
            results.append({"file": entry["file"], "status": "skipped_invalid_path"})
            continue
        old_path = root / rel_entry
        try:
            old_path.resolve().relative_to(root)
        except ValueError:
            results.append({"file": entry["file"], "status": "skipped_traversal"})
            continue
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
        staging.mkdir(parents=True, exist_ok=True)
        old_tags = read_tags(old_path) if old_path.exists() else {}
        try:
            if best.get("engine") == "pymusicdl" or best.get("download_url"):
                staged_file = PyMusicDLClient().download(best, dest_dir=staging, filename=Path(entry["file"]).stem)
            else:
                staged_file = client.download(best, dest_dir=staging, filename=Path(entry["file"]).stem, embed=True)
        except Exception as exc:
            results.append({"file": entry["file"], "status": "download_error", "error": str(exc)})
            continue
        chk = check_lossless(staged_file)
        if not allow_unverified and chk["verdict"] != "likely_lossless":
            staged_file.unlink(missing_ok=True)
            results.append({"file": entry["file"], "status": "rejected_not_lossless", "lossless_check": chk["verdict"], "lossless_reason": chk["reason"],})
            continue
        cmp_res = None
        if old_path.exists():
            cmp_res = compare_audio_content(old_path, staged_file, min_similarity=min_similarity, max_duration_diff_s=max_duration_diff_s,)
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
        preserve: dict[str, str] = {}
        new_tags = read_tags(staged_file)
        for k in ("title", "artist", "album", "albumartist", "tracknumber", "discnumber", "date", "genre"):
            if not new_tags.get(k) and old_tags.get(k): preserve[k] = str(old_tags[k])
        if preserve:
            try:
                write_tags(staged_file, preserve)
            except Exception: pass
        new_file = old_path.parent / staged_file.name
        backup_path = backup / rel_entry
        staged_tmp = new_file.parent / f".{new_file.name}.replacetmp"
        # ALWAYS backup if old_path exists and backup_path differs from old_path
        if old_path.exists() and backup_path.resolve() != old_path.resolve():
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(old_path), str(backup_path))
        try:
            new_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(staged_file), str(staged_tmp))
            with open(staged_tmp, "rb") as _fp:
                import os as _os
                _os.fsync(_fp.fileno())
            import os as _os
            _os.replace(staged_tmp, new_file)
            if old_path.exists() and old_path.resolve() != new_file.resolve():
                old_path.unlink(missing_ok=True)
            staged_file.unlink(missing_ok=True)
        except Exception as exc:
            try:
                staged_tmp.unlink(missing_ok=True)
            except OSError:
                pass
            # If backup exists and old_path doesn't exist, restore from backup
            if backup_path.exists():
                try:
                    if not old_path.exists():
                        shutil.copy2(str(backup_path), str(old_path))
                except Exception:
                    pass
            results.append({"file": entry["file"], "status": "replace_error", "error": str(exc)})
            continue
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
