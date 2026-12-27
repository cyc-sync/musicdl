"""Offline, read-only library scans. Metadata changes require separate explicit commands."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from .storage_utils import (PROJECT_ROOT, atomic_write_json, is_music_volume_available,
                            normalize_track_key)
from .tags import AUDIO_EXTS, SKIP_DIRS, _parse_num_pair, detect_issues, read_tags

LABELS = {
    "missing_title": "缺标题", "missing_artist": "缺歌手", "missing_album": "缺专辑",
    "missing_cover": "缺封面", "missing_tracknumber": "缺曲序", "missing_date": "缺年份",
    "weird_tracknumber_format": "曲序格式异常", "weird_tracknumber_value": "曲序异常",
    "track_gt_total": "曲序超过总数", "weird_discnumber_format": "碟号格式异常",
    "weird_discnumber_value": "碟号异常", "junk_in_title": "标题疑似含杂项",
    "junk_in_artist": "歌手疑似含杂项", "junk_in_album": "专辑名疑似含杂项",
    "title_filename_mismatch": "标题与文件名不同",
}
VERDICTS = {"likely_lossless": "未见明显截频", "fake_upsampled": "疑似升频",
            "fake_lossy_transcode": "疑似有损转码", "suspicious_cutoff": "高频陡降待核实",
            "unknown": "证据不足", "error": "频谱分析失败", "lossy_format": "有损编码"}
CONFIDENCE = {"high": "高", "medium": "中", "low": "低"}


def stamp(path):
    st = path.stat()
    return f"{st.st_dev}-{st.st_ino}-{st.st_size}-{st.st_mtime_ns}-{st.st_ctime_ns}"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def now():
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def folder(root, data_dir):
    key = hashlib.sha256(os.fsencode(root.resolve())).hexdigest()[:24]
    return data_dir / "health" / key


def inventory(root):
    files = []
    def failed(error):
        raise error
    for base, dirs, names in os.walk(root, onerror=failed):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS
                         and not (Path(base) / d).is_symlink())
        for name in sorted(names):
            path = Path(base) / name
            if not name.startswith(".") and path.suffix.lower() in AUDIO_EXTS and not path.is_symlink():
                if path.is_file():
                    files.append(path)
    return files


def deep_features(path):
    """Decode through EOF. Bound fingerprint memory independently of track length."""
    import av
    import numpy as np
    from .lossless_check import _band_fingerprint, check_lossless

    result = {"hash": digest(path)}
    try:
        samples = []
        count = 0
        duration = 0.0
        with av.open(str(path), options={"protocol_whitelist": "file"}) as source:
            if not source.streams.audio:
                raise ValueError("没有音频流")
            stream = source.streams.audio[0]
            resampler = av.AudioResampler(format="flt", layout="mono", rate=8000)
            for frame in source.decode(stream):
                if frame.is_corrupt:
                    raise ValueError("损坏的音频帧")
                duration += frame.samples / frame.sample_rate
                if count < 8000 * 90:
                    for mono in resampler.resample(frame):
                        samples.append(mono.to_ndarray().ravel())
                        count += mono.samples
        if not count:
            raise ValueError("无有效采样")
        result["seconds"] = round(duration, 3)
        fp = _band_fingerprint(np.concatenate(samples)[:720000])
        # Suppress silence and stationary spectra. Keep time variation across bands.
        if len(fp) >= 10 and np.isfinite(fp).all():
            fp -= fp.mean(axis=0)
            if np.mean(np.linalg.norm(fp, axis=1)) > 0.025:
                result["fp"] = np.clip(np.rint(fp * 100), -127, 127).astype("i1").tobytes().hex()
    except Exception as exc:
        result["decode_error"] = str(exc)
        return result
    try:
        q = check_lossless(path, window_s=5)
        result["quality"] = {k: q.get(k) for k in ("verdict", "confidence", "cutoff_hz", "drop_db", "windows", "reason")}
    except Exception as exc:
        result["quality"] = {"verdict": "error", "reason": str(exc)}
    return result


def compare_fp(left, right):
    import numpy as np
    best = 0.0
    for delta in range(-8, 9):
        x, y = left[max(0, delta):], right[max(0, -delta):]
        n = min(len(x), len(y))
        if n < max(10, 0.8 * min(len(left), len(right))):
            continue
        a, b = x[:n], y[:n]
        norm = np.linalg.norm(a) * np.linalg.norm(b)
        if norm > 0:
            best = max(best, float(np.sum(a * b) / norm))
    return min(1.0, best)


def album_checks(groups, add):
    for (artist, album, disc), items in groups.items():
        numbers = Counter(n for n, _ in (x[1] for x in items) if 0 < n <= 999)
        totals = {total for _, (_, total), _ in items if 0 < total <= 999}
        messages = []
        if len(totals) > 1:
            messages.append("曲目总数标注冲突")
        top = max(numbers, default=0)
        if len(totals) == 1:
            top = max(top, next(iter(totals)))
        missing = sorted(set(range(1, top + 1)) - numbers.keys())
        repeats = sorted(n for n, count in numbers.items() if count > 1)
        for label, values in (("可能缺少曲序", missing), ("重复曲序", repeats)):
            if values:
                messages.append(label + " " + "、".join(map(str, values[:20])) + ("…" if len(values) > 20 else ""))
        if not numbers:
            messages.append("缺少可用曲序")
        covers = sum(x[2] for x in items)
        if covers < len(items):
            messages.append(f"{len(items) - covers} 首缺封面")
        if messages:
            add("album", f"{album} · {artist} · 碟 {disc}", "，".join(messages), [x[0] for x in items])


def duplicates(entries, add):
    """Match identical files first, then look for similar recordings and alternate versions."""
    names, hashes, buckets = defaultdict(list), defaultdict(list), defaultdict(list)
    duplicate_bytes = 0
    for entry in entries:
        if entry["name"]:
            names[entry["name"]].append(entry)
        if entry.get("hash"):
            hashes[entry["hash"]].append(entry)
    exact = set()
    for group in hashes.values():
        if len(group) < 2:
            continue
        physical = len({e["inode"] for e in group})
        size = (physical - 1) * group[0]["size"]
        duplicate_bytes += size
        add("duplicate", "文件完全相同", f"SHA-256 一致 · {len(group)} 个路径 · {physical} 个独立文件",
            [e["file"] for e in group], size=size)
        exact.update(e["file"] for e in group[1:])
    for group in names.values():
        group = [e for e in group if e["file"] not in exact]
        if len(group) > 1:
            lengths = [e["duration"] for e in group if e["duration"] > 0]
            variant = len(lengths) > 1 and max(lengths) - min(lengths) > 6
            add("version", "可能是不同版本" if variant else "同名曲目",
                "同一歌手和曲名 · " + " / ".join(f"{e['ext']} {e['duration']:.1f} 秒" for e in group[:8]),
                [e["file"] for e in group])
    candidates = [e for e in entries if e.get("fp") and e["file"] not in exact]
    if candidates:
        import numpy as np
        for entry in candidates:
            packed = np.frombuffer(bytes.fromhex(entry.pop("fp")), dtype="i1").reshape(-1, 24)
            fp = packed.astype("f")
            # A coarse time-frequency signature narrows comparisons within duration buckets.
            seconds = entry["seconds"]
            key = int(seconds // 3)
            brief = np.linalg.norm(fp, axis=0)
            brief /= max(float(np.linalg.norm(brief)), 1e-6)
            matches = []
            for k in range(key - 2, key + 3):
                for other, signature, ref in buckets[k]:
                    if abs(seconds - other["seconds"]) <= 6:
                        matches.append((float(brief @ signature), other, ref))
            for _, other, ref in sorted(matches, key=lambda x: -x[0])[:12]:
                score = compare_fp(fp, ref.astype("f"))
                if score >= 0.86:
                    add("duplicate", "音频指纹相近", f"相似度 {score:.1%} · 时长差 {abs(seconds - other['seconds']):.1f} 秒 · 请试听确认",
                        [other["file"], entry["file"]])
                    break
            buckets[key].append((entry, brief, packed))
    return duplicate_bytes


def scan(root, base, deep=False, progress=lambda *args: None, force=False):
    root = root.resolve()
    if not is_music_volume_available(root):
        raise RuntimeError("曲库未挂载")
    files = inventory(root)
    if not files:
        raise RuntimeError("未找到音频文件，保留上次报告")
    base.mkdir(parents=True, exist_ok=True)
    findings, entries = [], []
    formats, albums = {}, defaultdict(list)
    cached = 0

    def add(kind, title, detail, paths, *, size=0, review=True):
        findings.append(dict(kind=kind, title=title, detail=detail, files=paths, size=size, review=review))

    with closing(sqlite3.connect(base / "features.sqlite")) as cache:
        cache.execute("CREATE TABLE IF NOT EXISTS features (file TEXT PRIMARY KEY, stamp TEXT, payload TEXT)")
        last = 0
        for i, path in enumerate(files):
            rel = normalize_track_key(path.relative_to(root).as_posix())
            if time.monotonic() - last > 0.15:
                progress(i, len(files), rel)
                last = time.monotonic()
            st = path.stat()
            signature = "v1:" + stamp(path)
            ext = path.suffix[1:].upper()
            fmt = formats.setdefault(ext, {"name": ext, "bytes": 0, "count": 0})
            fmt["count"] += 1
            fmt["bytes"] += st.st_size
            tags = read_tags(path)
            duration = tags.get("duration") or 0
            artist, title = tags["artist"], tags["title"]
            plain = re.sub(r"[（(\[][^)）\]]*[)）\]]", "", title).strip()
            name = (artist.casefold(), plain.casefold()) if artist and plain else None
            entry = dict(file=rel, ext=ext, duration=duration, name=name,
                         inode=(st.st_dev, st.st_ino), size=st.st_size)
            entries.append(entry)
            if tags["error"]:
                add("file", "标签读取失败", tags["error"], [rel])
            else:
                issues = detect_issues(tags)
                if not tags["date"]:
                    issues.append("missing_date")
                if issues:
                    add("tags", "标签待整理", "、".join(LABELS.get(x, x) for x in issues), [rel])
                if tags["album"]:
                    disc = _parse_num_pair(tags["discnumber"])[0] or 1
                    key = (tags["albumartist"] or artist or "未知歌手", tags["album"], disc)
                    albums[key].append((rel, _parse_num_pair(tags["tracknumber"]), tags["has_cover"]))
            if not 1 <= duration <= 7200:
                add("file", "时长需核实", f"标签时长 {duration:.1f} 秒", [rel])
            if not deep:
                continue
            row = cache.execute("SELECT payload FROM features WHERE file=? AND stamp=?", (rel, signature)).fetchone()
            info = None
            if row and not force:
                try:
                    info = json.loads(row[0])
                    cached += 1
                except json.JSONDecodeError:
                    pass
            if info is None:
                info = deep_features(path)
                if signature != "v1:" + stamp(path):
                    raise RuntimeError(f"扫描期间文件发生变化，请重试 · {rel}")
                if not info.get("decode_error"):
                    cache.execute("INSERT OR REPLACE INTO features VALUES(?,?,?)", (rel, signature, json.dumps(info)))
                    cache.commit()
            entry.update(info)
            if info.get("decode_error"):
                add("file", "解码失败", info["decode_error"], [rel])
            elif duration and abs(info["seconds"] - duration) > max(2, duration * 0.02):
                add("file", "时长不一致", f"标签 {duration:.1f} 秒 · 解码 {info['seconds']:.1f} 秒", [rel])
            if q := info.get("quality"):
                verdict = q["verdict"]
                detail = []
                if q.get("cutoff_hz"):
                    detail.append(f"截止约 {q['cutoff_hz']/1000:.1f} kHz")
                if q.get("drop_db") is not None:
                    detail.append(f"衰减 {q['drop_db']:.1f} dB")
                if verdict != "lossy_format":
                    detail.append(f"{q.get('windows', 0)} 个片段 · 证据强度{CONFIDENCE.get(q.get('confidence'), '低')}")
                if q.get("reason") and verdict not in {"likely_lossless", "lossy_format"}:
                    detail.append(q["reason"])
                add("quality", VERDICTS[verdict], " · ".join(detail) or ext, [rel],
                    review=verdict not in ("likely_lossless", "lossy_format"))
    progress(len(files), len(files), "汇总专辑和重复曲目")
    album_checks(albums, add)
    redundant = duplicates(entries, add)
    if not is_music_volume_available(root):
        raise RuntimeError("扫描期间曲库断开")
    summary = dict(id=uuid4().hex, date=now(), deep=deep, count=len(files), cached=cached,
                   total=sum(x["bytes"] for x in formats.values()), redundant=redundant,
                   flagged=len({f for item in findings if item["review"] for f in item["files"]}))
    report = dict(summary=summary, formats=sorted(formats.values(), key=lambda x: -x["bytes"]), findings=findings)
    reports = base / "reports"
    atomic_write_json(reports / (summary["id"] + ".json"), report, indent=None)
    for old in sorted(reports.glob("*.json"), key=lambda f: f.stat().st_mtime_ns, reverse=True)[10:]:
        old.unlink()
    return report


def checked_path(root, file):
    rel = Path(file)
    if rel.is_absolute() or ".." in rel.parts or rel.suffix.lower() not in AUDIO_EXTS:
        raise ValueError("曲库路径无效")
    if not is_music_volume_available(root):
        raise RuntimeError("曲库未挂载")
    path = root / rel
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("不能修改链接或非普通文件")
    return path


def record_path(directory, key):
    if not re.fullmatch("[a-f0-9]{32}", key):
        raise ValueError("无效的记录编号")
    return directory / (key + ".json")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def records(base):
    reports = sorted((base / "reports").glob("*.json"), key=lambda f: f.stat().st_mtime_ns, reverse=True)
    # Read only the small header, never deserialize every historical finding.
    summaries = []
    for path in reports:
        try:
            with path.open(encoding="utf-8") as fp:
                header = fp.read(1024)
            summary = json.JSONDecoder().raw_decode(header.split(":", 1)[1].lstrip())[0]
            if summary["id"] == path.stem:
                summaries.append(summary)
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            continue
    changes = []
    for path in (base / "changes").glob("*.json"):
        try:
            item = load(path)
            if item["id"] == path.stem and "date" in item:
                changes.append(item)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return dict(reports=summaries, changes=sorted(changes, key=lambda x: x["date"], reverse=True))


def mutate(root, base, request, data_dir):
    import fcntl
    import shutil
    import tempfile
    from .tags import ALLOWED_TAG_KEYS, write_tags
    from .library_db import LibraryIndex

    directory = base / "changes"
    directory.mkdir(parents=True, exist_ok=True)
    undo = request["action"] == "undo"
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if undo:
            previous = load(record_path(directory, request["id"]))
            file = previous["file"]
        else:
            file = request["file"]
        path = checked_path(root, file)
        signature = stamp(path)
        if path.stat().st_nlink != 1:
            raise ValueError("硬链接文件请单独处理")
        before = digest(path)
        if undo:
            backup = record_path(directory, request["id"]).with_suffix(".bak")
            if before != previous["after"] or digest(backup) != previous["before"]:
                raise ValueError("文件已被更改或备份不完整，拒绝覆盖")
            changes = previous["fields"]
            diff = {k: list(reversed(v)) for k, v in previous.get("diff", {}).items()}
        else:
            if signature != request["stamp"]:
                raise ValueError("文件已变更，请重新打开标签")
            tags = read_tags(path)
            updates = request["updates"]
            if tags["error"] or not updates or set(updates) - set(ALLOWED_TAG_KEYS):
                raise ValueError("不支持修改这些标签")
            updates = {k: v.strip() for k, v in updates.items() if v.strip() != tags[k]}
            if not updates:
                raise ValueError("标签没有变化")
            for key in ("tracknumber", "discnumber"):
                if updates.get(key):
                    num, total = _parse_num_pair(updates[key])
                    if not num or (total and num > total):
                        raise ValueError("曲序和碟号请使用 1 或 1/12 格式")
            changes = list(updates)
            diff = {k: [tags[k], v] for k, v in updates.items()}

        uid = uuid4().hex
        log = record_path(directory, uid)
        original = log.with_suffix(".bak")
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".health-", suffix=path.suffix)
        os.close(fd)
        temp = Path(name)
        try:
            shutil.copy2(backup if undo else path, temp)
            if not undo:
                write_tags(temp, updates)
                actual = read_tags(temp)
                if actual["error"] or any(actual[k] != v for k, v in updates.items()):
                    raise ValueError("写入后标签校验失败，原文件未改动")
            after = digest(temp)
            if undo and after != previous["before"]:
                raise ValueError("还原副本校验失败")
            with original.open("xb") as out, path.open("rb") as source:
                shutil.copyfileobj(source, out)
                out.flush()
                os.fsync(out.fileno())
            shutil.copystat(path, original)
            if digest(original) != before or stamp(path) != signature:
                raise ValueError("备份校验失败，原文件未改动")
            change = dict(id=uid, date=now(), file=file, before=before, after=after,
                          fields=changes, diff=diff, undo=undo, committed=False)
            atomic_write_json(log, change)
            if stamp(path) != signature:
                raise ValueError("原文件已变化，操作中止")
            os.replace(temp, path)
            change["committed"] = True
            try:
                atomic_write_json(log, change)
            except OSError:
                return "文件已保存，备份已保留，日志未确认完成，请刷新曲库"
        finally:
            temp.unlink(missing_ok=True)
            if not log.exists():
                original.unlink(missing_ok=True)
        try:
            with closing(LibraryIndex(root, data_dir / "library.db")) as db:
                db.upsert_track(path)
        except Exception as exc:
            return f"文件已保存，索引更新失败，请手动刷新 · {exc}"
        return "已恢复备份" if undo else "标签已保存并备份"


def execute(root, request, progress=lambda *args: None, data_dir=None):
    from .tags import ALLOWED_TAG_KEYS
    data_dir = data_dir or PROJECT_ROOT / "data"
    root = root.resolve()
    base = folder(root, data_dir)
    action = request["action"]
    if action == "inspect":
        path = checked_path(root, request["file"])
        signature = stamp(path)
        tags = read_tags(path)
        if tags["error"]:
            raise ValueError(tags["error"])
        return dict(stamp=signature, tags={k: tags[k] for k in ALLOWED_TAG_KEYS})
    if action == "report":
        return dict(report=load(record_path(base / "reports", request["id"])))
    if action == "scan":
        report = scan(root, base, request.get("deep", False), progress, request.get("force", False))
        return dict(report=report, **records(base))
    if action in ("edit", "undo"):
        message = mutate(root, base, request, data_dir)
        return dict(message=message, **records(base))
    if action == "list":
        return records(base)
    raise ValueError("未知体检操作")
