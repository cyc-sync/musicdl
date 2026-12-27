from __future__ import annotations

import datetime
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

from .storage_utils import PROJECT_ROOT, is_music_volume_available, normalize_track_key, probe_unicode_path
from .tags import AUDIO_EXTS, SKIP_DIRS, detect_issues, read_tags

DEFAULT_LIBRARY_DB_PATH = PROJECT_ROOT / "data" / "library.db"

TRUE_LOSSLESS_VERDICTS = ("likely_lossless", "lossless", "true_lossless", "real_lossless")
FAKE_LOSSLESS_VERDICTS = (
    "fake_upsampled", "fake_lossy_transcode", "suspicious_cutoff", "suspect",
    "fake", "lossy_transcode", "fake_lossless", "suspected_fake", "suspect_fake",
)
_TRUE_SET = frozenset(TRUE_LOSSLESS_VERDICTS)
_FAKE_SET = frozenset(FAKE_LOSSLESS_VERDICTS)
_LOSSLESS_EXTS = frozenset({".flac", ".wav", ".alac", ".ape"})
_LOSSLESS_DUP_EXTS = _LOSSLESS_EXTS | {".dsf"}

_UPSERT_SQL = """
INSERT OR REPLACE INTO tracks (
    file, mtime, size_bytes, ext, sample_rate, bits_per_sample,
    bitrate, duration, title, artist, album, albumartist,
    tracknumber, discnumber, track_num_int, disc_num_int,
    date, genre, has_cover, issues_json, error,
    lossless_verdict, lossless_cutoff_hz, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_SMART_PLAYLIST_DEFS: list[tuple[str, str, str]] = [
    ("hires", "Hi-Res 高解析无损", "采样率 > 48kHz 或位深 ≥ 24bit"),
    ("true_lossless", "已验证真无损", "频谱检测通过的真无损曲目"),
    ("suspect_fake", "疑似假无损待替换", "频谱截断疑似有损转码的无损文件"),
    ("missing_tags", "待整理标签", "缺少音轨号/封面/专辑等标签"),
    ("recent_added", "最近入库 Top 50", "按索引更新时间倒序"),
]


def _parse_leading_int(val: str) -> int:
    m = re.match(r"(\d+)", (val or "").strip())
    return int(m.group(1)) if m else 0


def _norm_search(text: str | None) -> str:
    return unicodedata.normalize("NFC", str(text or "")).lower()


def _search_tokens(query: str) -> tuple[str, list[str]]:
    full = _norm_search(query).strip()
    return (full, full.split()) if full else ("", [])


def _parse_issues(raw: Any) -> list[str]:
    if not raw or raw == "[]":
        return []
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _score_track_match(row: sqlite3.Row, full_q: str, tokens: list[str]) -> int:
    title = _norm_search(row["title"])
    artist = _norm_search(row["artist"])
    album = _norm_search(row["album"])
    albumartist = _norm_search(row["albumartist"])
    stem = _norm_search(Path(str(row["file"] or "")).stem)
    score = 0
    for tok in tokens:
        if tok in title: score += 30
        elif tok in artist: score += 25
        elif tok in album or tok in albumartist: score += 15
        elif tok in stem: score += 5
        else: return 0
    if title == full_q: score += 120
    elif artist == full_q: score += 100
    elif album == full_q: score += 70
    elif title.startswith(full_q): score += 60
    elif artist.startswith(full_q): score += 50
    elif album.startswith(full_q): score += 30
    return score


def _summarize_album(album_name: str, tracks: list[sqlite3.Row], include_artist: bool = False) -> dict[str, Any]:
    sample_cover = next((t["file"] for t in tracks if t["has_cover"]), tracks[0]["file"] if tracks else "")
    year = ""
    for t in tracks:
        m = re.search(r"\d{4}", t["date"] or "")
        if m:
            year = m.group(0)
            break
    summary: dict[str, Any] = {
        "album": album_name,
        "track_count": len(tracks),
        "total_duration": sum(t["duration"] for t in tracks),
        "sample_cover_file": sample_cover,
        "max_sample_rate": max((t["sample_rate"] for t in tracks), default=0),
        "max_bits": max((t["bits_per_sample"] for t in tracks), default=0),
        "year": year,
        "formats": sorted({t["ext"].upper().lstrip(".") for t in tracks if t["ext"]}),
    }
    if include_artist:
        cands = [t["albumartist"] for t in tracks if t["albumartist"]] or [t["artist"] for t in tracks if t["artist"]]
        summary["artist"] = Counter(cands).most_common(1)[0][0] if cands else ""
    return summary


def _build_upsert_tuple(
    file: str, mtime: float, size_bytes: int, ext: str, item: dict[str, Any],
    lossless_verdict: str | None, lossless_cutoff_hz: float | None, now: float,
) -> tuple[Any, ...]:
    error = str(item.get("error") or "")
    issues_json = json.dumps(detect_issues(item) if not error else [], ensure_ascii=False)
    tn = str(item.get("tracknumber") or "")
    dn = str(item.get("discnumber") or "")
    return (
        file, mtime, size_bytes, ext,
        int(item.get("sample_rate") or 0), int(item.get("bits_per_sample") or 0),
        int(item.get("bitrate") or 0), float(item.get("duration") or 0),
        str(item.get("title") or ""), str(item.get("artist") or ""),
        str(item.get("album") or ""), str(item.get("albumartist") or ""),
        tn, dn, _parse_leading_int(tn), _parse_leading_int(dn),
        str(item.get("date") or ""), str(item.get("genre") or ""),
        int(bool(item.get("has_cover"))), issues_json, error,
        lossless_verdict, lossless_cutoff_hz, now,
    )


class LibraryIndex:
    def __init__(self, music_dir: Path | str, db_path: Path | str | None = None, manifest_path: Path | str | None = None) -> None:
        self.music_dir = Path(music_dir)
        self._resolved_music_dir = self.music_dir.resolve()
        self._db_path = Path(db_path) if db_path else DEFAULT_LIBRARY_DB_PATH
        self._manifest_path = Path(manifest_path) if manifest_path else None
        self._lock = threading.RLock()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        for pragma in (
            "PRAGMA journal_mode=WAL;", "PRAGMA synchronous=NORMAL;",
            "PRAGMA temp_store=MEMORY;", "PRAGMA cache_size=-4000;",
            "PRAGMA mmap_size=0;", "PRAGMA busy_timeout=5000;",
        ):
            self._conn.execute(pragma)
        self._init_schema()
        if self._manifest_path and self._manifest_path.exists():
            with self._lock:
                count = self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
            if count == 0:
                self._import_manifest()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS tracks (
                    file TEXT PRIMARY KEY, mtime REAL DEFAULT 0, size_bytes INTEGER DEFAULT 0,
                    ext TEXT DEFAULT '', sample_rate INTEGER DEFAULT 0, bits_per_sample INTEGER DEFAULT 0,
                    bitrate INTEGER DEFAULT 0, duration REAL DEFAULT 0, title TEXT DEFAULT '',
                    artist TEXT DEFAULT '', album TEXT DEFAULT '', albumartist TEXT DEFAULT '',
                    tracknumber TEXT DEFAULT '', discnumber TEXT DEFAULT '',
                    track_num_int INTEGER DEFAULT 0, disc_num_int INTEGER DEFAULT 0,
                    date TEXT DEFAULT '', genre TEXT DEFAULT '', has_cover INTEGER DEFAULT 0,
                    issues_json TEXT DEFAULT '[]', error TEXT DEFAULT '',
                    lossless_verdict TEXT, lossless_cutoff_hz REAL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS library_meta (key TEXT PRIMARY KEY, value TEXT);
                CREATE INDEX IF NOT EXISTS idx_tracks_artist ON tracks(artist);
                CREATE INDEX IF NOT EXISTS idx_tracks_album ON tracks(album);
                CREATE INDEX IF NOT EXISTS idx_tracks_ext ON tracks(ext);
                CREATE INDEX IF NOT EXISTS idx_tracks_title ON tracks(title);
                CREATE INDEX IF NOT EXISTS idx_tracks_lossless_verdict ON tracks(lossless_verdict);
            """)

    def _import_manifest(self) -> None:
        try:
            manifest = json.loads(Path(self._manifest_path).read_text(encoding="utf-8"))  # type: ignore[arg-type]
        except Exception:
            return
        tracks = manifest.get("tracks")
        if not isinstance(tracks, list):
            return
        now = time.time()
        rows = []
        for entry in tracks:
            if not isinstance(entry, dict) or not entry.get("file"):
                continue
            tn, dn = str(entry.get("tracknumber") or ""), str(entry.get("discnumber") or "")
            rows.append((
                entry["file"], float(entry.get("mtime") or 0), int(entry.get("size_bytes") or 0),
                str(entry.get("ext") or ""), int(entry.get("sample_rate") or 0),
                int(entry.get("bits_per_sample") or 0), int(entry.get("bitrate") or 0),
                float(entry.get("duration") or 0), str(entry.get("title") or ""),
                str(entry.get("artist") or ""), str(entry.get("album") or ""),
                str(entry.get("albumartist") or ""), tn, dn,
                _parse_leading_int(tn), _parse_leading_int(dn),
                str(entry.get("date") or ""), str(entry.get("genre") or ""),
                int(bool(entry.get("has_cover"))),
                json.dumps(entry.get("issues", []), ensure_ascii=False),
                str(entry.get("error") or ""),
                entry.get("lossless_verdict"), entry.get("lossless_cutoff_hz"), now,
            ))
        if rows:
            with self._lock:
                self._conn.executemany(_UPSERT_SQL, rows)
                self._conn.commit()
        self._set_meta("scanned_at", datetime.datetime.now(datetime.timezone.utc).isoformat())

    def _set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO library_meta (key, value) VALUES (?, ?)", (key, value))
            self._conn.commit()

    def _get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM library_meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def _row_to_track(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "file": row["file"], "ext": row["ext"], "size_bytes": row["size_bytes"],
            "sample_rate": row["sample_rate"], "bits_per_sample": row["bits_per_sample"],
            "bitrate": row["bitrate"], "duration": row["duration"], "title": row["title"],
            "artist": row["artist"], "album": row["album"], "albumartist": row["albumartist"],
            "tracknumber": row["tracknumber"], "discnumber": row["discnumber"],
            "date": row["date"], "genre": row["genre"], "has_cover": bool(row["has_cover"]),
            "error": row["error"], "issues": _parse_issues(row["issues_json"]),
            "lossless_verdict": row["lossless_verdict"], "lossless_cutoff_hz": row["lossless_cutoff_hz"],
        }

    def _upsert_track_row(
        self, file: str, mtime: float, size_bytes: int, ext: str, sample_rate: int,
        bits_per_sample: int, bitrate: int, duration: float, title: str, artist: str,
        album: str, albumartist: str, tracknumber: str, discnumber: str,
        track_num_int: int, disc_num_int: int, date: str, genre: str, has_cover: int,
        issues_json: str, error: str, lossless_verdict: str | None,
        lossless_cutoff_hz: float | None, commit: bool = True,
    ) -> None:
        with self._lock:
            self._conn.execute(_UPSERT_SQL, (
                file, mtime, size_bytes, ext, sample_rate, bits_per_sample, bitrate, duration,
                title, artist, album, albumartist, tracknumber, discnumber, track_num_int,
                disc_num_int, date, genre, has_cover, issues_json, error,
                lossless_verdict, lossless_cutoff_hz, time.time(),
            ))
            if commit:
                self._conn.commit()

    def sync(self, force_full: bool = False, allow_empty_wipe: bool = False) -> dict[str, Any]:
        music_dir = self.music_dir
        if not is_music_volume_available(music_dir):
            with self._lock:
                total = self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
            return {"added": 0, "updated": 0, "removed": 0, "total_tracks": total, "scanned_at": self._get_meta("scanned_at"), "skipped": "volume_offline"}

        # Snapshot before enumeration so newly indexed downloads cannot appear deleted.
        with self._lock:
            version = self._conn.execute("PRAGMA data_version").fetchone()[0]
            changes = self._conn.total_changes
            rows = self._conn.execute("SELECT file, mtime, size_bytes, lossless_verdict, lossless_cutoff_hz FROM tracks").fetchall()
        existing = {
            normalize_track_key(r["file"]): (r["mtime"], r["size_bytes"], r["lossless_verdict"], r["lossless_cutoff_hz"], r["file"])
            for r in rows
        }

        errors: list[str] = []
        disk_files: dict[str, tuple[os.stat_result, Path]] = {}
        base_str = str(music_dir)
        base_prefix_len = len(base_str.rstrip(os.sep)) + 1

        def _scan_dir(dir_path: str) -> None:
            try:
                with os.scandir(dir_path) as it:
                    for entry in it:
                        name = entry.name
                        if name.startswith("."):
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if name not in SKIP_DIRS:
                                    _scan_dir(entry.path)
                            elif entry.is_file(follow_symlinks=False) and not name.startswith("._"):
                                dot = name.rfind(".")
                                if dot >= 0 and name[dot:].lower() in AUDIO_EXTS:
                                    disk_files[normalize_track_key(entry.path[base_prefix_len:])] = (
                                        entry.stat(follow_symlinks=False), Path(entry.path),
                                    )
                        except OSError as exc:
                            errors.append(str(exc))
            except OSError as exc:
                errors.append(str(exc))

        _scan_dir(base_str)

        if errors or not is_music_volume_available(music_dir):
            return {"added": 0, "updated": 0, "removed": 0, "total_tracks": len(existing),
                    "scanned_at": self._get_meta("scanned_at"), "skipped": "incomplete_scan",
                    "errors": len(errors), "first_error": errors[0] if errors else "volume_offline"}

        if not disk_files and existing and not allow_empty_wipe:
            return {"added": 0, "updated": 0, "removed": 0, "total_tracks": len(existing), "scanned_at": self._get_meta("scanned_at"), "skipped": "empty_scan_guard"}

        removed_files = set(existing) - set(disk_files)
        removed_verdict_map = {
            (round(existing[rel][0], 2), existing[rel][1]): (existing[rel][2], existing[rel][3])
            for rel in removed_files if existing[rel][2]
        }

        added = updated = removed = 0
        now_ts = time.time()
        pending_rows: list[tuple[Any, ...]] = []
        for rel, (st, abs_path) in disk_files.items():
            prev = existing.get(rel)
            if not force_full and prev and prev[4] == rel and abs(prev[0] - st.st_mtime) < 1e-3 and prev[1] == st.st_size:
                continue
            try:
                item = read_tags(abs_path)
            except Exception as exc:
                item = {"error": str(exc)}
            old_verdict, old_cutoff = (prev[2], prev[3]) if prev else removed_verdict_map.pop((round(st.st_mtime, 2), st.st_size), (None, None))
            pending_rows.append(_build_upsert_tuple(rel, st.st_mtime, st.st_size, abs_path.suffix.lower(), item, old_verdict, old_cutoff, now_ts))
            if prev: updated += 1
            else: added += 1

        raw_keys_to_remove = [existing[rel][4] for rel in removed_files] + [
            existing[rel][4] for rel in disk_files if rel in existing and existing[rel][4] != rel
        ]

        if pending_rows or raw_keys_to_remove:
            with self._lock, self._conn:
                # Only lock writers for the commit, never while walking the volume.
                self._conn.execute("BEGIN IMMEDIATE")
                if version != self._conn.execute("PRAGMA data_version").fetchone()[0] or changes != self._conn.total_changes:
                    return {"added": 0, "updated": 0, "removed": 0, "skipped": "concurrent_change",
                            "total_tracks": self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0],
                            "scanned_at": self._get_meta("scanned_at")}
                if not is_music_volume_available(music_dir):
                    return {"added": 0, "updated": 0, "removed": 0, "skipped": "volume_offline",
                            "total_tracks": len(existing), "scanned_at": self._get_meta("scanned_at")}
                if pending_rows:
                    self._conn.executemany(_UPSERT_SQL, pending_rows)
                if raw_keys_to_remove:
                    for i in range(0, len(raw_keys_to_remove), 500):
                        chunk = raw_keys_to_remove[i:i + 500]
                        self._conn.execute(f"DELETE FROM tracks WHERE file IN ({','.join('?' for _ in chunk)})", chunk)
                    removed = len(removed_files)
                self._conn.commit()
                try:
                    self._conn.execute("PRAGMA shrink_memory;")
                except Exception:
                    pass

        scanned_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._set_meta("scanned_at", scanned_at)
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
        return {"added": added, "updated": updated, "removed": removed, "total_tracks": total, "scanned_at": scanned_at}

    def upsert_track(self, resolved: Path, lossless_info: dict[str, Any] | None = None) -> dict[str, Any]:
        resolved = Path(resolved).resolve(strict=True)
        rel = normalize_track_key(str(resolved.relative_to(self._resolved_music_dir)))
        st = resolved.stat()
        mtime, size_bytes = st.st_mtime, st.st_size
        try:
            item = read_tags(resolved)
        except Exception as exc:
            item = {"error": str(exc)}
        with self._lock:
            prev = self._conn.execute("SELECT mtime, size_bytes, lossless_verdict, lossless_cutoff_hz FROM tracks WHERE file = ?", (rel,)).fetchone()
        if prev and (prev["mtime"] != mtime or prev["size_bytes"] != size_bytes):
            prev = None
        verdict = prev["lossless_verdict"] if prev else None
        cutoff = prev["lossless_cutoff_hz"] if prev else None
        if lossless_info is not None:
            verdict = lossless_info.get("verdict", verdict)
            cutoff = lossless_info.get("cutoff_hz", cutoff)
        row_tuple = _build_upsert_tuple(rel, mtime, size_bytes, resolved.suffix.lower(), item, verdict, cutoff, time.time())
        with self._lock:
            self._conn.execute(_UPSERT_SQL, row_tuple)
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM tracks WHERE file = ?", (rel,)).fetchone()
        return self._row_to_track(row)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(CASE WHEN issues_json != '[]' THEN 1 ELSE 0 END), 0) FROM tracks"
            ).fetchone()
            total, flagged = row[0], row[1]
        return {"total_tracks": total, "flagged_tracks": flagged, "scanned_at": self._get_meta("scanned_at"), "has_data": total > 0}

    def has_stale_paths(self) -> bool:
        if not is_music_volume_available(self.music_dir):
            return False
        with self._lock:
            rows = self._conn.execute("SELECT file FROM tracks").fetchall()
        return any(
            (rel := str(row["file"] or "").strip()) and probe_unicode_path(self.music_dir, rel) is None
            for row in rows
        )

    def query_tracks(
        self, q: str = "", issue_only: bool = False, ext: str = "", issue: str = "",
        genre: str = "", year: str = "", min_sample_rate: int = 0, verdict: str = "",
        limit: int = 100, offset: int = 0,
    ) -> dict[str, Any]:
        full_q, q_tokens = _search_tokens(q)
        genre_lower, year_prefix, verdict_norm = genre.strip().lower(), year.strip()[:4], verdict.strip().lower()
        where_clauses: list[str] = []
        params: list[Any] = []
        if ext:
            where_clauses.append("ext = ?")
            params.append(ext)
        if min_sample_rate:
            where_clauses.append("sample_rate >= ?")
            params.append(int(min_sample_rate))
        if issue_only:
            where_clauses.append("issues_json != '[]' AND issues_json != ''")
        if verdict_norm:
            if verdict_norm == "true":
                where_clauses.append(f"LOWER(COALESCE(lossless_verdict,'')) IN ({','.join('?' for _ in TRUE_LOSSLESS_VERDICTS)})")
                params.extend(TRUE_LOSSLESS_VERDICTS)
            elif verdict_norm == "fake":
                where_clauses.append(f"LOWER(COALESCE(lossless_verdict,'')) IN ({','.join('?' for _ in FAKE_LOSSLESS_VERDICTS)})")
                params.extend(FAKE_LOSSLESS_VERDICTS)
            elif verdict_norm == "unchecked":
                where_clauses.append("(lossless_verdict IS NULL OR TRIM(lossless_verdict) = '')")
                where_clauses.append(f"LOWER(ext) IN ({','.join('?' for _ in _LOSSLESS_EXTS)})")
                params.extend(sorted(_LOSSLESS_EXTS))
            else:
                where_clauses.append("LOWER(COALESCE(lossless_verdict,'')) = ?")
                params.append(verdict_norm)
        sql = "SELECT * FROM tracks" + (" WHERE " + " AND ".join(where_clauses) if where_clauses else "")
        with self._lock:
            all_rows = self._conn.execute("SELECT ext, issues_json FROM tracks").fetchall()
            candidate_rows = self._conn.execute(sql, params).fetchall()

        flagged_tracks = 0
        ext_counts: dict[str, int] = {}
        issue_counts: dict[str, int] = {}
        for row in all_rows:
            issues = _parse_issues(row["issues_json"])
            if issues:
                flagged_tracks += 1
                for iss in issues:
                    issue_counts[iss] = issue_counts.get(iss, 0) + 1
            if e := row["ext"]:
                ext_counts[e] = ext_counts.get(e, 0) + 1

        filtered: list[tuple[int, sqlite3.Row]] = []
        for row in candidate_rows:
            issues = _parse_issues(row["issues_json"])
            if (issue_only and not issues) or (issue and issue not in issues):
                continue
            if genre_lower and genre_lower not in (row["genre"] or "").lower():
                continue
            if year_prefix and not (row["date"] or "").strip().startswith(year_prefix):
                continue
            score = _score_track_match(row, full_q, q_tokens) if q_tokens else 0
            if q_tokens and score <= 0:
                continue
            filtered.append((score, row))

        filtered.sort(key=(lambda it: (-it[0], it[1]["file"])) if q_tokens else (lambda it: it[1]["file"]))
        page = [row for _, row in filtered[offset: offset + limit]]
        return {
            "total_tracks": len(all_rows), "flagged_tracks": flagged_tracks,
            "filtered_total": len(filtered), "ext_counts": ext_counts,
            "issue_counts": issue_counts, "scanned_at": self._get_meta("scanned_at"),
            "tracks": [self._row_to_track(r) for r in page],
        }

    def list_facets(self) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            rows = self._conn.execute("SELECT genre, date, sample_rate, ext FROM tracks").fetchall()
        genres: Counter[str] = Counter()
        years: Counter[str] = Counter()
        sample_rates: Counter[int] = Counter()
        exts: Counter[str] = Counter()
        for r in rows:
            if g := (r["genre"] or "").strip(): genres[g] += 1
            d = (r["date"] or "").strip()
            if len(d) >= 4 and d[:4].isdigit(): years[d[:4]] += 1
            if (sr := int(r["sample_rate"] or 0)) > 0: sample_rates[sr] += 1
            if e := (r["ext"] or "").strip().lower(): exts[e] += 1
        return {
            "genres": [{"value": k, "count": v} for k, v in sorted(genres.items(), key=lambda kv: (-kv[1], kv[0].lower()))],
            "years": [{"value": k, "count": v} for k, v in sorted(years.items(), key=lambda kv: kv[0], reverse=True)],
            "sample_rates": [{"value": k, "count": v} for k, v in sorted(sample_rates.items(), key=lambda kv: kv[0], reverse=True)],
            "exts": [{"value": k, "count": v} for k, v in sorted(exts.items(), key=lambda kv: (-kv[1], kv[0]))],
        }

    def find_duplicates(self) -> dict[str, Any]:
        norm_re = re.compile(r"[^\w\u4e00-\u9fff]+")
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tracks ORDER BY file ASC").fetchall()
        buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in rows:
            t = self._row_to_track(r)
            tk = norm_re.sub("", (t.get("title") or Path(t["file"]).stem).lower()).strip()
            ak = norm_re.sub("", (t.get("artist") or "").lower()).strip()
            if tk:
                buckets.setdefault((tk, ak), []).append(t)
        groups: list[dict[str, Any]] = []
        for _, items in sorted(buckets.items()):
            if len(items) < 2:
                continue
            scored: list[tuple[float, dict[str, Any]]] = []
            for t in items:
                v, ext = str(t.get("lossless_verdict") or "").lower(), str(t.get("ext") or "").lower()
                base = 400.0 if v in _TRUE_SET else (0.0 if v in _FAKE_SET else (250.0 if ext in _LOSSLESS_DUP_EXTS else 120.0))
                score = round(base + min(50.0, float(t.get("sample_rate") or 0) / 4000.0) + min(24.0, float(t.get("bits_per_sample") or 0)) + min(15.0, float(t.get("size_bytes") or 0) / 1e7), 2)
                scored.append((score, {**t, "quality_score": score}))
            scored.sort(key=lambda pair: (-pair[0], pair[1]["file"]))
            ranked = [{**entry, "recommended_keep": idx == 0} for idx, (_, entry) in enumerate(scored)]
            groups.append({"title": ranked[0].get("title") or Path(ranked[0]["file"]).stem, "artist": ranked[0].get("artist") or "", "count": len(ranked), "tracks": ranked})
        return {"group_count": len(groups), "duplicate_count": sum(g["count"] - 1 for g in groups), "groups": groups}

    def get_tracks_map(self, files: list[str]) -> dict[str, dict[str, Any]]:
        if not files:
            return {}
        seen_keys: set[str] = set()
        query_keys: list[str] = []
        for f in files:
            raw = str(f or "")
            if not raw:
                continue
            for cand in (raw, unicodedata.normalize("NFC", raw), unicodedata.normalize("NFD", raw)):
                if cand and cand not in seen_keys:
                    seen_keys.add(cand)
                    query_keys.append(cand)
        if not query_keys:
            return {}
        rows: list[sqlite3.Row] = []
        with self._lock:
            for i in range(0, len(query_keys), 500):
                chunk = query_keys[i:i + 500]
                rows.extend(self._conn.execute(f"SELECT * FROM tracks WHERE file IN ({','.join('?' for _ in chunk)})", chunk).fetchall())
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            track = self._row_to_track(row)
            f_val = str(row["file"] or "")
            result[f_val] = result[unicodedata.normalize("NFC", f_val)] = track
            basename = Path(f_val).name
            result.setdefault(basename, track)
            result.setdefault(unicodedata.normalize("NFC", basename), track)
        return result

    def list_albums(self, q: str = "", sort: str = "name") -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tracks").fetchall()
        albums: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            albums.setdefault(row["album"] or "未知专辑", []).append(row)
        _, q_tokens = _search_tokens(q)
        result = []
        for album_name, tracks in albums.items():
            summary = _summarize_album(album_name, tracks, include_artist=True)
            if q_tokens:
                hay = f"{_norm_search(album_name)} {_norm_search(summary['artist'])}"
                if not all(tok in hay for tok in q_tokens):
                    continue
            result.append(summary)
        sort_keys = {
            "year": lambda a: (-int(a["year"]) if a["year"].isdigit() else 0, a["album"]),
            "tracks": lambda a: (-a["track_count"], a["album"]),
            "artist": lambda a: (a["artist"], a["album"]),
        }
        result.sort(key=sort_keys.get(sort, lambda a: a["album"]))
        return result

    def get_album_tracks(self, album: str, artist: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = (
                self._conn.execute("SELECT * FROM tracks WHERE album = '' OR album IS NULL").fetchall()
                if album == "未知专辑"
                else self._conn.execute("SELECT * FROM tracks WHERE album = ?", (album,)).fetchall()
            )
            if artist:
                rows = [r for r in rows if r["artist"] == artist or r["albumartist"] == artist]
        rows.sort(key=lambda r: (r["disc_num_int"], r["track_num_int"], r["file"]))
        return [self._row_to_track(r) for r in rows]

    def list_artists(self, q: str = "") -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tracks").fetchall()
        artists: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            artists.setdefault(row["artist"] or "未知歌手", []).append(row)
        _, q_tokens = _search_tokens(q)
        result = []
        for artist_name, tracks in artists.items():
            if q_tokens and not all(tok in _norm_search(artist_name) for tok in q_tokens):
                continue
            sample_cover = next((t["file"] for t in tracks if t["has_cover"]), tracks[0]["file"] if tracks else "")
            result.append({
                "artist": artist_name, "track_count": len(tracks),
                "album_count": len({t["album"] for t in tracks if t["album"]}),
                "sample_cover_file": sample_cover,
                "max_sample_rate": max((t["sample_rate"] for t in tracks), default=0),
            })
        result.sort(key=lambda a: (-a["track_count"], a["artist"]))
        return result

    def get_artist_detail(self, artist: str) -> dict[str, Any]:
        with self._lock:
            rows = (
                self._conn.execute("SELECT * FROM tracks WHERE artist = '' OR artist IS NULL").fetchall()
                if artist == "未知歌手"
                else self._conn.execute("SELECT * FROM tracks WHERE artist = ?", (artist,)).fetchall()
            )
        albums_map: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            albums_map.setdefault(row["album"] or "未知专辑", []).append(row)
        albums = sorted((_summarize_album(name, ts) for name, ts in albums_map.items()), key=lambda a: a["album"])
        rows.sort(key=lambda r: (r["disc_num_int"], r["track_num_int"], r["file"]))
        return {"artist": artist, "albums": albums, "tracks": [self._row_to_track(r) for r in rows]}

    def _smart_playlist_defs(self) -> list[tuple[str, str, str]]:
        return list(_SMART_PLAYLIST_DEFS)

    def get_smart_playlist_tracks(self, smart_id: str) -> list[dict[str, Any]]:
        with self._lock:
            if smart_id == "hires":
                rows = self._conn.execute("SELECT * FROM tracks WHERE sample_rate > 48000 OR bits_per_sample >= 24 ORDER BY sample_rate DESC, bits_per_sample DESC, file ASC").fetchall()
            elif smart_id == "true_lossless":
                rows = self._conn.execute(f"SELECT * FROM tracks WHERE lossless_verdict IN ({','.join('?' for _ in TRUE_LOSSLESS_VERDICTS)}) ORDER BY file ASC", TRUE_LOSSLESS_VERDICTS).fetchall()
            elif smart_id == "suspect_fake":
                rows = self._conn.execute(f"SELECT * FROM tracks WHERE lossless_verdict IN ({','.join('?' for _ in FAKE_LOSSLESS_VERDICTS)}) ORDER BY lossless_cutoff_hz ASC, file ASC", FAKE_LOSSLESS_VERDICTS).fetchall()
            elif smart_id == "missing_tags":
                rows = self._conn.execute("SELECT * FROM tracks WHERE issues_json != '[]' AND issues_json != '' ORDER BY file ASC").fetchall()
            elif smart_id == "recent_added":
                rows = self._conn.execute("SELECT * FROM tracks ORDER BY updated_at DESC, file ASC LIMIT 50").fetchall()
            else:
                return []
        return [self._row_to_track(r) for r in rows]

    def list_smart_playlists(self) -> list[dict[str, Any]]:
        t_ph = ",".join("?" for _ in TRUE_LOSSLESS_VERDICTS)
        f_ph = ",".join("?" for _ in FAKE_LOSSLESS_VERDICTS)
        with self._lock:
            r = self._conn.execute(
                f"SELECT "
                f"COALESCE(SUM(CASE WHEN sample_rate > 48000 OR bits_per_sample >= 24 THEN 1 ELSE 0 END), 0), "
                f"COALESCE(SUM(CASE WHEN lossless_verdict IN ({t_ph}) THEN 1 ELSE 0 END), 0), "
                f"COALESCE(SUM(CASE WHEN lossless_verdict IN ({f_ph}) THEN 1 ELSE 0 END), 0), "
                f"COALESCE(SUM(CASE WHEN issues_json != '[]' AND issues_json != '' THEN 1 ELSE 0 END), 0), "
                f"COUNT(*) FROM tracks",
                TRUE_LOSSLESS_VERDICTS + FAKE_LOSSLESS_VERDICTS,
            ).fetchone()
        counts = {"hires": r[0], "true_lossless": r[1], "suspect_fake": r[2], "missing_tags": r[3], "recent_added": min(50, r[4])}
        return [{"id": sid, "name": name, "description": desc, "track_count": int(counts.get(sid, 0))} for sid, name, desc in _SMART_PLAYLIST_DEFS]

    def update_lossless_verdict(self, rel_file: str, verdict: str, cutoff_hz: float | None) -> int:
        nfc = normalize_track_key(rel_file)
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tracks SET lossless_verdict = ?, lossless_cutoff_hz = ?, updated_at = ? WHERE file IN (?, ?, ?)",
                (str(verdict or ""), float(cutoff_hz) if cutoff_hz is not None else None, time.time(), rel_file, nfc, unicodedata.normalize("NFD", nfc)),
            )
            self._conn.commit()
            return cur.rowcount

    def get_quality_summary(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tracks ORDER BY file ASC").fetchall()
        true_count = fake_count = unchecked_lossless = lossy_count = 0
        checked_fake: list[dict[str, Any]] = []
        checked_true: list[dict[str, Any]] = []
        checked_other: list[dict[str, Any]] = []
        unchecked_files: list[str] = []
        for r in rows:
            if str(r["ext"] or "").lower() not in _LOSSLESS_EXTS:
                lossy_count += 1
                continue
            verdict = str(r["lossless_verdict"] or "").strip()
            if not verdict:
                unchecked_lossless += 1
                unchecked_files.append(str(r["file"]))
            elif verdict in _FAKE_SET:
                fake_count += 1
                checked_fake.append(self._row_to_track(r))
            elif verdict in _TRUE_SET:
                true_count += 1
                checked_true.append(self._row_to_track(r))
            else:
                checked_other.append(self._row_to_track(r))
        return {
            "counts": {"total": len(rows), "true_lossless": true_count, "suspect_fake": fake_count, "unchecked_lossless": unchecked_lossless, "lossy": lossy_count},
            "checked_tracks": checked_fake + checked_other + checked_true,
            "unchecked_files": unchecked_files,
        }

    def close(self) -> None:
        with self._lock:
            try: self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception: pass
            try: self._conn.close()
            except Exception: pass
