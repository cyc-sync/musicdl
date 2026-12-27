from __future__ import annotations

import base64
import json
import re
import unicodedata
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from mutagen import File as MutagenFile
from mutagen.dsf import DSF
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TALB, TDRC, TCON, TIT2, TPE1, TPE2, TPOS, TRCK
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggvorbis import OggVorbis

try:
    from mutagen.oggopus import OggOpus
except ImportError:
    OggOpus = None

from .storage_utils import PROJECT_ROOT, atomic_write_json, safe_save_mutagen

AUDIO_EXTS = {".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav", ".dsf", ".ape", ".alac", ".aac"}
SKIP_DIRS = {"检测报告", "_backup_replaced", ".Spotlight-V100", ".Trashes", "__MACOSX"}
BACKUP_DIR = PROJECT_ROOT / "data" / "tag_backups"
ALLOWED_TAG_KEYS = ("title", "artist", "album", "albumartist", "tracknumber", "discnumber", "date", "genre",)

JUNK_PATTERNS = [
    re.compile(r"(www\.|\.com|\.cn|\.net|\.cc)", re.I),
    re.compile(r"(更多|免费|无损|资源|下载|分享|QQ群|微信|关注|微博)", re.I),
    re.compile(r"^\s*track\s*\d+\s*$", re.I),
    re.compile(r"^\s*unknown(\s+album|\s+artist)?\s*$", re.I),
    re.compile(r"^\s*未知(专辑|歌手|艺术家)?\s*$"),
]

def _first_str(val: Any) -> str:
    if val is None: return ""
    if isinstance(val, list): return str(val[0]).strip() if val else ""
    if isinstance(val, tuple): return f"{val[0]}/{val[1]}" if len(val) >= 2 and val[1] else str(val[0])
    return str(val).strip()

def _parse_num_pair(val: str) -> tuple[int, int]:
    s = (val or "").strip()
    if not s: return (0, 0)
    m = re.match(r"^(\d+)\s*(?:/|of)\s*(\d+)$", s, re.I)
    if m: return (int(m.group(1)), int(m.group(2)))
    m = re.match(r"^(\d+)$", s)
    if m: return (int(m.group(1)), 0)
    return (0, 0)

def read_tags(path: Path) -> dict[str, Any]:
    ext = path.suffix.lower()
    info: dict[str, Any] = {
        "file": path.name,
        "ext": ext,
        "size_bytes": path.stat().st_size,
        "sample_rate": None,
        "bits_per_sample": None,
        "bitrate": None,
        "duration": None,
        "title": "",
        "artist": "",
        "album": "",
        "albumartist": "",
        "tracknumber": "",
        "discnumber": "",
        "date": "",
        "genre": "",
        "has_cover": False,
        "error": "",
    }
    try:
        audio = MutagenFile(str(path), easy=False)
        if audio is None:
            info["error"] = "unreadable"
            return info
        ainfo = getattr(audio, "info", None)
        if ainfo is not None:
            info["sample_rate"] = getattr(ainfo, "sample_rate", None)
            info["bits_per_sample"] = getattr(ainfo, "bits_per_sample", None)
            br = getattr(ainfo, "bitrate", None)
            info["bitrate"] = int(br) if br else None
            dur = getattr(ainfo, "length", None)
            info["duration"] = round(float(dur), 2) if dur else None
        if isinstance(audio, FLAC):
            tags = audio.tags or {}
            info["title"] = _first_str(tags.get("title"))
            info["artist"] = _first_str(tags.get("artist"))
            info["album"] = _first_str(tags.get("album"))
            info["albumartist"] = _first_str(tags.get("albumartist"))
            info["tracknumber"] = _first_str(tags.get("tracknumber"))
            info["discnumber"] = _first_str(tags.get("discnumber"))
            info["date"] = _first_str(tags.get("date"))
            info["genre"] = _first_str(tags.get("genre"))
            info["has_cover"] = bool(audio.pictures)
        elif isinstance(audio, OggVorbis) or (OggOpus is not None and isinstance(audio, OggOpus)):
            tags = audio.tags or {}
            info["title"] = _first_str(tags.get("title"))
            info["artist"] = _first_str(tags.get("artist"))
            info["album"] = _first_str(tags.get("album"))
            info["albumartist"] = _first_str(tags.get("albumartist"))
            info["tracknumber"] = _first_str(tags.get("tracknumber"))
            info["discnumber"] = _first_str(tags.get("discnumber"))
            info["date"] = _first_str(tags.get("date"))
            info["genre"] = _first_str(tags.get("genre"))
            info["has_cover"] = bool(tags and "metadata_block_picture" in tags)
        elif isinstance(audio, MP4):
            tags = audio.tags or {}
            info["title"] = _first_str(tags.get("\xa9nam"))
            info["artist"] = _first_str(tags.get("\xa9ART"))
            info["album"] = _first_str(tags.get("\xa9alb"))
            info["albumartist"] = _first_str(tags.get("aART"))
            trkn = tags.get("trkn")
            if trkn and isinstance(trkn[0], tuple):
                t, tot = trkn[0][0], trkn[0][1]
                info["tracknumber"] = f"{t}/{tot}" if tot else str(t)
            disk = tags.get("disk")
            if disk and isinstance(disk[0], tuple):
                d, tot = disk[0][0], disk[0][1]
                info["discnumber"] = f"{d}/{tot}" if tot else str(d)
            info["date"] = _first_str(tags.get("\xa9day"))
            info["genre"] = _first_str(tags.get("\xa9gen"))
            info["has_cover"] = bool(tags and tags.get("covr"))
        else:
            tags = getattr(audio, "tags", None)
            if tags is not None:
                info["title"] = _first_str(tags.get("TIT2"))
                info["artist"] = _first_str(tags.get("TPE1"))
                info["album"] = _first_str(tags.get("TALB"))
                info["albumartist"] = _first_str(tags.get("TPE2"))
                info["tracknumber"] = _first_str(tags.get("TRCK"))
                info["discnumber"] = _first_str(tags.get("TPOS"))
                info["date"] = _first_str(tags.get("TDRC"))
                info["genre"] = _first_str(tags.get("TCON"))
                info["has_cover"] = any(k.startswith("APIC") for k in tags.keys())
        if isinstance(audio, (FLAC, OggVorbis)) or (OggOpus is not None and isinstance(audio, OggOpus)):
            # Vorbis comments often store the total in a separate field.
            for number, keys in (("tracknumber", ("tracktotal", "totaltracks")),
                                 ("discnumber", ("disctotal", "totaldiscs"))):
                total = _first_str(tags.get(keys[0])) or _first_str(tags.get(keys[1]))
                if total.isdigit() and info[number].isdigit():
                    info[number] += "/" + total
    except Exception as e: info["error"] = str(e)
    return info

def detect_issues(item: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    if item.get("error"): return [f"read_error:{item['error']}"]
    title = item.get("title", "")
    artist = item.get("artist", "")
    album = item.get("album", "")
    track = item.get("tracknumber", "")
    disc = item.get("discnumber", "")
    if not title: issues.append("missing_title")
    if not artist: issues.append("missing_artist")
    if not album: issues.append("missing_album")
    if not item.get("has_cover"): issues.append("missing_cover")
    if not track: issues.append("missing_tracknumber")
    else:
        t_num, t_tot = _parse_num_pair(track)
        if not re.match(r"^\d+(?:\s*/\s*\d+)?$", track.strip()): issues.append("weird_tracknumber_format")
        elif t_num <= 0 or t_num > 99: issues.append("weird_tracknumber_value")
        elif t_tot and t_num > t_tot: issues.append("track_gt_total")
    if disc:
        d_num, d_tot = _parse_num_pair(disc)
        if not re.match(r"^\d+(?:\s*/\s*\d+)?$", disc.strip()): issues.append("weird_discnumber_format")
        elif d_num <= 0 or (d_tot and d_num > d_tot): issues.append("weird_discnumber_value")
    for field_name, val in (("title", title), ("artist", artist), ("album", album)):
        if val:
            for pat in JUNK_PATTERNS:
                if pat.search(val):
                    issues.append(f"junk_in_{field_name}")
                    break
    stem = unicodedata.normalize("NFC", Path(item["file"]).stem)
    if " - " in stem:
        fn_artist, fn_title = stem.split(" - ", 1)
        fn_title_norm = re.sub(r"[\s\-_·.,!?'\"()（）\[\]]+", "", fn_title).lower()
        t_norm = re.sub(r"[\s\-_·.,!?'\"()（）\[\]]+", "", unicodedata.normalize("NFC", title)).lower()
        if title and fn_title_norm and t_norm and (fn_title_norm not in t_norm and t_norm not in fn_title_norm): issues.append("title_filename_mismatch")
    return issues

def scan_library(music_dir: str | Path, out_path: str | Path) -> dict[str, Any]:
    import os
    root = Path(music_dir)
    if not root.exists(): raise FileNotFoundError(f"Music directory not found: {root}")
    tracks: list[dict[str, Any]] = []
    issue_counts: Counter[str] = Counter()
    ext_counts: Counter[str] = Counter()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in SKIP_DIRS)
        for fname in sorted(filenames, key=str.lower):
            if fname.startswith("."): continue
            entry = Path(dirpath) / fname
            if entry.suffix.lower() not in AUDIO_EXTS: continue
            item = read_tags(entry)
            item["file"] = entry.relative_to(root).as_posix()
            issues = detect_issues(item)
            item["issues"] = issues
            tracks.append(item)
            ext_counts[item["ext"]] += 1
            for iss in issues: issue_counts[iss] += 1
    flagged_count = sum(1 for t in tracks if t["issues"])
    manifest = {
        "music_dir": str(root),
        "scanned_at": datetime.now().isoformat(timespec="seconds"),
        "total_tracks": len(tracks),
        "flagged_tracks": flagged_count,
        "ext_counts": dict(ext_counts),
        "issue_counts": dict(issue_counts.most_common()),
        "tracks": tracks,
    }
    out = Path(out_path)
    atomic_write_json(out, manifest)
    return manifest

def write_tags(path: Path, updates: dict[str, str]) -> None:
    audio_probe = MutagenFile(str(path), easy=False)
    if audio_probe is None: raise ValueError(f"Unsupported or unreadable audio file: {path}")

    def _mutate(audio: Any) -> None:
        if isinstance(audio, (FLAC, OggVorbis)) or (OggOpus is not None and isinstance(audio, OggOpus)):
            for k in ("title", "artist", "album", "albumartist", "tracknumber", "discnumber", "date", "genre"):
                if k in updates:
                    val = str(updates[k]).strip()
                    totals = {"tracknumber": ("tracktotal", "totaltracks"),
                              "discnumber": ("disctotal", "totaldiscs")}
                    if k in totals and any(key in audio for key in totals[k]):
                        val, _, total = val.partition("/")
                        for key in totals[k]:
                            if key in audio:
                                if total: audio[key] = total
                                else: del audio[key]
                    if val: audio[k] = val
                    elif k in audio: del audio[k]
            return
        if isinstance(audio, MP4):
            atom_map = {"title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb", "albumartist": "aART", "date": "\xa9day", "genre": "\xa9gen"}
            if audio.tags is None: audio.add_tags()
            for k, atom in atom_map.items():
                if k in updates:
                    val = str(updates[k]).strip()
                    if val: audio.tags[atom] = [val]
                    elif atom in audio.tags: del audio.tags[atom]
            if "tracknumber" in updates:
                val = str(updates["tracknumber"]).strip()
                if val: audio.tags["trkn"] = [_parse_num_pair(val)]
                elif "trkn" in audio.tags: del audio.tags["trkn"]
            if "discnumber" in updates:
                val = str(updates["discnumber"]).strip()
                if val: audio.tags["disk"] = [_parse_num_pair(val)]
                elif "disk" in audio.tags: del audio.tags["disk"]
            return
        if getattr(audio, "tags", None) is None: audio.add_tags()
        tags = audio.tags
        if not isinstance(tags, ID3): raise ValueError(f"Unsupported tag container {type(tags).__name__} for {path.name}")
        frame_map = {
            "title": ("TIT2", TIT2),
            "artist": ("TPE1", TPE1),
            "album": ("TALB", TALB),
            "albumartist": ("TPE2", TPE2),
            "tracknumber": ("TRCK", TRCK),
            "discnumber": ("TPOS", TPOS),
            "date": ("TDRC", TDRC),
            "genre": ("TCON", TCON),
        }
        for k, (fid, cls) in frame_map.items():
            if k in updates:
                val = str(updates[k]).strip()
                if val: tags.setall(fid, [cls(encoding=3, text=val)])
                else: tags.delall(fid)

    safe_save_mutagen(audio_probe, path, save_fn=_mutate)

def detect_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"): return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"): return "image/png"
    return None

def embed_cover(path: Path, image_bytes: bytes) -> None:
    if not image_bytes or len(image_bytes) < 1024: raise ValueError(f"Cover image data too small ({len(image_bytes) if image_bytes else 0} bytes)")
    mime = detect_image_mime(image_bytes)
    if mime is None: raise ValueError("Unsupported or invalid cover image format (expected JPEG or PNG)")
    audio_probe = MutagenFile(str(path), easy=False)
    if audio_probe is None: raise ValueError(f"Unsupported or unreadable audio file: {path}")

    def _mutate(audio: Any) -> None:
        if isinstance(audio, FLAC):
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.desc = "Cover"
            pic.data = image_bytes
            audio.clear_pictures()
            audio.add_picture(pic)
            return
        if isinstance(audio, OggVorbis) or (OggOpus is not None and isinstance(audio, OggOpus)):
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.desc = "Cover"
            pic.data = image_bytes
            audio["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
            return
        if isinstance(audio, MP4):
            if audio.tags is None: audio.add_tags()
            img_fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            audio.tags["covr"] = [MP4Cover(image_bytes, imageformat=img_fmt)]
            return
        if getattr(audio, "tags", None) is None: audio.add_tags()
        tags = audio.tags
        if not isinstance(tags, ID3): raise ValueError(f"Unsupported tag container {type(tags).__name__} for {path.name}")
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=image_bytes))

    safe_save_mutagen(audio_probe, path, save_fn=_mutate)

def apply_tag_plan(plan_path: str | Path, music_dir: str | Path, dry_run: bool = True,) -> dict[str, Any]:
    root = Path(music_dir).resolve()
    plan_raw = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    items = plan_raw.get("changes", plan_raw) if isinstance(plan_raw, dict) else plan_raw
    if not isinstance(items, list): raise ValueError("Tag plan JSON must be a list or an object with a 'changes' list")
    backup_records: list[dict[str, Any]] = []
    applied: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    # Phase 1: collect pending ops and backup records
    pending_ops: list[dict[str, Any]] = []
    for entry in items:
        rel_file = entry.get("file")
        updates = entry.get("updates") or {}
        if not rel_file or not updates: continue
        target = (root / str(rel_file)).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            errors.append({"file": rel_file, "error": "invalid_path"})
            continue
        if not target.exists():
            errors.append({"file": rel_file, "error": "file_not_found"})
            continue
        before = read_tags(target)
        diff = {k: {"before": before.get(k, ""), "after": str(v).strip()} for k, v in updates.items() if str(before.get(k, "")).strip() != str(v).strip()}
        if not diff: continue
        backup_records.append({"file": rel_file, "before": before, "updates": updates})
        pending_ops.append({"rel_file": rel_file, "target": target, "diff": diff})
    # Flush backup JSON BEFORE modifying audio files
    backup_file = None
    if not dry_run and backup_records:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup_file = BACKUP_DIR / f"tags_backup_{ts}.json"
        atomic_write_json(backup_file, backup_records)
    # Phase 2: execute writes (or report preview in dry_run mode)
    if dry_run:
        for op in pending_ops:
            applied.append({"file": op["rel_file"], "diff": op["diff"]})
    else:
        for op in pending_ops:
            try:
                write_tags(op["target"], {k: v["after"] for k, v in op["diff"].items()})
                applied.append({"file": op["rel_file"], "diff": op["diff"]})
            except Exception as e:
                errors.append({"file": op["rel_file"], "error": str(e)})
    return {
        "dry_run": dry_run,
        "changed_count": len(applied),
        "error_count": len(errors),
        "backup_file": str(backup_file) if backup_file else None,
        "changes": applied,
        "errors": errors,
    }

def batch_update_tags(items: list[dict[str, Any]], music_dir: str | Path, backup_dir: str | Path | None = None,) -> dict[str, Any]:
    root = Path(music_dir).resolve()
    bdir = Path(backup_dir) if backup_dir else BACKUP_DIR
    backup_records: list[dict[str, Any]] = []
    changed_files: list[str] = []
    errors: list[dict[str, Any]] = []
    # Phase 1: collect pending ops and backup records
    pending_ops: list[dict[str, Any]] = []
    for entry in items:
        if not isinstance(entry, dict): continue
        rel_file = str(entry.get("file") or "").strip()
        raw_updates = entry.get("updates")
        if not rel_file or not isinstance(raw_updates, dict): continue
        target = (root / rel_file).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            errors.append({"file": rel_file, "error": "invalid_path"})
            continue
        if not target.exists():
            errors.append({"file": rel_file, "error": "file_not_found"})
            continue
        filtered = {k: str(v).strip() for k, v in raw_updates.items() if k in ALLOWED_TAG_KEYS and v is not None}
        if not filtered: continue
        before = read_tags(target)
        diff = {k: v for k, v in filtered.items() if str(before.get(k, "")).strip() != v}
        if not diff: continue
        backup_records.append({"file": rel_file, "before": {k: before.get(k, "") for k in diff}, "updates": diff,})
        pending_ops.append({"rel_file": rel_file, "target": target, "diff": diff})
    # Flush backup JSON BEFORE modifying audio files
    backup_file: Path | None = None
    if backup_records:
        bdir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup_file = bdir / f"tags_backup_{ts}.json"
        atomic_write_json(backup_file, backup_records)
    # Phase 2: execute writes
    for op in pending_ops:
        try:
            write_tags(op["target"], op["diff"])
            changed_files.append(op["rel_file"])
        except Exception as exc:
            errors.append({"file": op["rel_file"], "error": str(exc)})
    return {
        "changed_count": len(changed_files),
        "error_count": len(errors),
        "backup_file": backup_file.name if backup_file else None,
        "changed_files": changed_files,
        "errors": errors,
    }

def list_tag_backups(backup_dir: str | Path | None = None, limit: int = 50,) -> list[dict[str, Any]]:
    bdir = Path(backup_dir) if backup_dir else BACKUP_DIR
    if not bdir.exists(): return []
    files = sorted(bdir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    out: list[dict[str, Any]] = []
    for p in files[: max(1, int(limit))]:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            records = data if isinstance(data, list) else []
            preview = [str(r.get("file") or "") for r in records[:10] if isinstance(r, dict)]
            out.append({"name": p.name, "created_at": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds"), "count": len(records), "files": preview,})
        except Exception: continue
    return out

def rollback_tag_backup(backup_name: str, music_dir: str | Path, backup_dir: str | Path | None = None,) -> dict[str, Any]:
    root = Path(music_dir).resolve()
    bdir = (Path(backup_dir) if backup_dir else BACKUP_DIR).resolve()
    name = str(backup_name or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name: raise ValueError("Invalid backup name")
    backup_path = (bdir / name).resolve()
    try:
        backup_path.relative_to(bdir)
    except ValueError as exc: raise ValueError("Invalid backup path") from exc
    if not backup_path.exists(): raise FileNotFoundError(f"Backup not found: {name}")
    records = json.loads(backup_path.read_text(encoding="utf-8"))
    if not isinstance(records, list): raise ValueError("Invalid backup format")
    restored_files: list[str] = []
    errors: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, dict): continue
        rel_file = str(rec.get("file") or "").strip()
        before = rec.get("before")
        if not rel_file or not isinstance(before, dict): continue
        target = (root / rel_file).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            errors.append({"file": rel_file, "error": "invalid_path"})
            continue
        if not target.exists():
            errors.append({"file": rel_file, "error": "file_not_found"})
            continue
        restore_fields = {k: str(v).strip() for k, v in before.items() if k in ALLOWED_TAG_KEYS and v is not None}
        if not restore_fields: continue
        try:
            write_tags(target, restore_fields)
            restored_files.append(rel_file)
        except Exception as exc: errors.append({"file": rel_file, "error": str(exc)})
    return {"restored_count": len(restored_files), "error_count": len(errors), "restored_files": restored_files, "errors": errors,}
