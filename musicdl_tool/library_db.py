from __future__ import annotations

import datetime
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

from .storage_utils import PROJECT_ROOT, is_music_volume_available, normalize_track_key, probe_unicode_path
from .tags import AUDIO_EXTS, SKIP_DIRS, detect_issues, read_tags

DEFAULT_LIBRARY_DB_PATH = PROJECT_ROOT / "data" / "library.db"

TRUE_LOSSLESS_VERDICTS = ("likely_lossless", "lossless", "true_lossless", "real_lossless",)
FAKE_LOSSLESS_VERDICTS = ("fake_upsampled", "fake_lossy_transcode", "suspicious_cutoff", "suspect", "fake", "lossy_transcode", "fake_lossless", "suspected_fake", "suspect_fake",)

def _parse_leading_int(val: str) -> int:
    if not val: return 0
    val = val.strip()
    if not val: return 0
    m = re.match(r"(\d+)", val)
    if m: return int(m.group(1))
    return 0

def _norm_search(text: str | None) -> str:
    return unicodedata.normalize("NFC", str(text or "")).lower()

def _search_tokens(query: str) -> tuple[str, list[str]]:
    full = _norm_search(query).strip()
    if not full:
        return "", []
    return full, [tok for tok in full.split() if tok]

def _score_track_match(row: sqlite3.Row, full_q: str, tokens: list[str]) -> int:
    title = _norm_search(row["title"])
    artist = _norm_search(row["artist"])
    album = _norm_search(row["album"])
    albumartist = _norm_search(row["albumartist"])
    stem = _norm_search(Path(str(row["file"] or "")).stem)
    score = 0
    for tok in tokens:
        if tok in title:
            score += 30
        elif tok in artist:
            score += 25
        elif tok in album or tok in albumartist:
            score += 15
        elif tok in stem:
            score += 5
        else:
            return 0
    if title == full_q:
        score += 120
    elif artist == full_q:
        score += 100
    elif album == full_q:
        score += 70
    elif title.startswith(full_q):
        score += 60
    elif artist.startswith(full_q):
        score += 50
    elif album.startswith(full_q):
        score += 30
    return score

class LibraryIndex:

    def __init__(self, music_dir: Path | str, db_path: Path | str | None = None, manifest_path: Path | str | None = None,) -> None:
        self.music_dir = Path(music_dir)
        self._resolved_music_dir = self.music_dir.resolve()
        self._db_path = Path(db_path) if db_path else DEFAULT_LIBRARY_DB_PATH
        self._manifest_path = Path(manifest_path) if manifest_path else None
        self._lock = threading.RLock()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA temp_store=MEMORY;")
        self._conn.execute("PRAGMA cache_size=-4000;")
        self._conn.execute("PRAGMA mmap_size=0;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._init_schema()
        if self._manifest_path and self._manifest_path.exists():
            with self._lock:
                row = self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()
                count = row[0] if row else 0
            if count == 0: self._import_manifest()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS tracks (
                    file TEXT PRIMARY KEY,
                    mtime REAL DEFAULT 0,
                    size_bytes INTEGER DEFAULT 0,
                    ext TEXT DEFAULT '',
                    sample_rate INTEGER DEFAULT 0,
                    bits_per_sample INTEGER DEFAULT 0,
                    bitrate INTEGER DEFAULT 0,
                    duration REAL DEFAULT 0,
                    title TEXT DEFAULT '',
                    artist TEXT DEFAULT '',
                    album TEXT DEFAULT '',
                    albumartist TEXT DEFAULT '',
                    tracknumber TEXT DEFAULT '',
                    discnumber TEXT DEFAULT '',
                    track_num_int INTEGER DEFAULT 0,
                    disc_num_int INTEGER DEFAULT 0,
                    date TEXT DEFAULT '',
                    genre TEXT DEFAULT '',
                    has_cover INTEGER DEFAULT 0,
                    issues_json TEXT DEFAULT '[]',
                    error TEXT DEFAULT '',
                    lossless_verdict TEXT,
                    lossless_cutoff_hz REAL,
                    updated_at REAL NOT NULL
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS library_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_tracks_artist ON tracks(artist)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_tracks_album ON tracks(album)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_tracks_ext ON tracks(ext)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_tracks_title ON tracks(title)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_tracks_lossless_verdict ON tracks(lossless_verdict)")
            self._conn.commit()

    def _import_manifest(self) -> None:
        try:
            with open(self._manifest_path, "r", encoding="utf-8") as f: manifest = json.load(f)
        except Exception: return
        tracks = manifest.get("tracks")
        if not isinstance(tracks, list): return
        now = time.time()
        with self._lock:
            for entry in tracks:
                if not isinstance(entry, dict): continue
                file_path = entry.get("file", "")
                if not file_path: continue
                issues = entry.get("issues", [])
                issues_json = json.dumps(issues, ensure_ascii=False)
                tracknumber = str(entry.get("tracknumber") or "")
                discnumber = str(entry.get("discnumber") or "")
                self._conn.execute("""
                    INSERT OR REPLACE INTO tracks (
                        file, mtime, size_bytes, ext, sample_rate, bits_per_sample,
                        bitrate, duration, title, artist, album, albumartist,
                        tracknumber, discnumber, track_num_int, disc_num_int,
                        date, genre, has_cover, issues_json, error,
                        lossless_verdict, lossless_cutoff_hz, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    file_path,
                    float(entry.get("mtime") or 0),
                    int(entry.get("size_bytes") or 0),
                    str(entry.get("ext") or ""),
                    int(entry.get("sample_rate") or 0),
                    int(entry.get("bits_per_sample") or 0),
                    int(entry.get("bitrate") or 0),
                    float(entry.get("duration") or 0),
                    str(entry.get("title") or ""),
                    str(entry.get("artist") or ""),
                    str(entry.get("album") or ""),
                    str(entry.get("albumartist") or ""),
                    tracknumber,
                    discnumber,
                    _parse_leading_int(tracknumber),
                    _parse_leading_int(discnumber),
                    str(entry.get("date") or ""),
                    str(entry.get("genre") or ""),
                    int(bool(entry.get("has_cover"))),
                    issues_json,
                    str(entry.get("error") or ""),
                    entry.get("lossless_verdict"),
                    entry.get("lossless_cutoff_hz"),
                    now,
                ))
            self._conn.commit()
        scanned_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._set_meta("scanned_at", scanned_at)

    def _set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO library_meta (key, value) VALUES (?, ?)", (key, value),)
            self._conn.commit()

    def _get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM library_meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def _row_to_track(self, row: sqlite3.Row) -> dict[str, Any]:
        issues_raw = row["issues_json"]
        try:
            issues = json.loads(issues_raw) if issues_raw else []
        except (json.JSONDecodeError, TypeError): issues = []
        return {
            "file": row["file"],
            "ext": row["ext"],
            "size_bytes": row["size_bytes"],
            "sample_rate": row["sample_rate"],
            "bits_per_sample": row["bits_per_sample"],
            "bitrate": row["bitrate"],
            "duration": row["duration"],
            "title": row["title"],
            "artist": row["artist"],
            "album": row["album"],
            "albumartist": row["albumartist"],
            "tracknumber": row["tracknumber"],
            "discnumber": row["discnumber"],
            "date": row["date"],
            "genre": row["genre"],
            "has_cover": bool(row["has_cover"]),
            "error": row["error"],
            "issues": issues,
            "lossless_verdict": row["lossless_verdict"],
            "lossless_cutoff_hz": row["lossless_cutoff_hz"],
        }

    def _upsert_track_row(
        self,
        file: str,
        mtime: float,
        size_bytes: int,
        ext: str,
        sample_rate: int,
        bits_per_sample: int,
        bitrate: int,
        duration: float,
        title: str,
        artist: str,
        album: str,
        albumartist: str,
        tracknumber: str,
        discnumber: str,
        track_num_int: int,
        disc_num_int: int,
        date: str,
        genre: str,
        has_cover: int,
        issues_json: str,
        error: str,
        lossless_verdict: str | None,
        lossless_cutoff_hz: float | None,
        commit: bool = True,
    ) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute("""
                INSERT OR REPLACE INTO tracks (
                    file, mtime, size_bytes, ext, sample_rate, bits_per_sample,
                    bitrate, duration, title, artist, album, albumartist,
                    tracknumber, discnumber, track_num_int, disc_num_int,
                    date, genre, has_cover, issues_json, error,
                    lossless_verdict, lossless_cutoff_hz, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                file, mtime, size_bytes, ext, sample_rate, bits_per_sample,
                bitrate, duration, title, artist, album, albumartist,
                tracknumber, discnumber, track_num_int, disc_num_int,
                date, genre, has_cover, issues_json, error,
                lossless_verdict, lossless_cutoff_hz, now,
            ))
            if commit:
                self._conn.commit()

    def sync(self, force_full: bool = False, allow_empty_wipe: bool = False) -> dict[str, Any]:
        added = 0
        updated = 0
        removed = 0
        music_dir = self.music_dir
        if not is_music_volume_available(music_dir):
            with self._lock:
                total = self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
            return {
                "added": 0,
                "updated": 0,
                "removed": 0,
                "total_tracks": total,
                "scanned_at": self._get_meta("scanned_at"),
                "skipped": "volume_offline",
            }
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
                            elif entry.is_file(follow_symlinks=False):
                                if name.startswith("._"):
                                    continue
                                dot = name.rfind(".")
                                if dot < 0 or name[dot:].lower() not in AUDIO_EXTS:
                                    continue
                                st = entry.stat(follow_symlinks=False)
                                rel = normalize_track_key(entry.path[base_prefix_len:])
                                disk_files[rel] = (st, Path(entry.path))
                        except OSError:
                            continue
            except OSError:
                return

        _scan_dir(base_str)
        with self._lock:
            rows = self._conn.execute("SELECT file, mtime, size_bytes, lossless_verdict, lossless_cutoff_hz FROM tracks").fetchall()
        existing: dict[str, tuple[float, int, str | None, float | None, str]] = {}
        for row in rows:
            raw_key = row["file"]
            norm_key = normalize_track_key(raw_key)
            existing[norm_key] = (row["mtime"], row["size_bytes"], row["lossless_verdict"], row["lossless_cutoff_hz"], raw_key)

        if not disk_files and len(existing) >= 5 and not allow_empty_wipe:
            return {
                "added": 0,
                "updated": 0,
                "removed": 0,
                "total_tracks": len(existing),
                "scanned_at": self._get_meta("scanned_at"),
                "skipped": "empty_scan_guard",
            }

        db_set = set(existing.keys())
        disk_set = set(disk_files.keys())
        removed_files = db_set - disk_set
        removed_verdict_map: dict[tuple[float, int], tuple[str | None, float | None]] = {}
        for rel in removed_files:
            old_mtime, old_size, old_verdict, old_cutoff, _raw = existing[rel]
            if old_verdict:
                removed_verdict_map[(round(old_mtime, 2), old_size)] = (old_verdict, old_cutoff)

        # Read changed tags off the SD card BEFORE opening a SQLite write transaction
        pending_upserts: list[dict[str, Any]] = []
        for rel, (st, abs_path) in disk_files.items():
            ext = abs_path.suffix.lower()
            if not force_full and rel in existing:
                old_mtime, old_size, old_verdict, old_cutoff, raw_key = existing[rel]
                if raw_key == rel and abs(old_mtime - st.st_mtime) < 1e-3 and old_size == st.st_size:
                    continue
            try:
                item = read_tags(abs_path)
            except Exception as exc:
                item = {"error": str(exc)}
            error = str(item.get("error") or "")
            issues = detect_issues(item) if not error else []
            issues_json = json.dumps(issues, ensure_ascii=False)
            old_verdict = None
            old_cutoff = None
            if rel in existing:
                old_verdict = existing[rel][2]
                old_cutoff = existing[rel][3]
            elif removed_verdict_map:
                key = (round(st.st_mtime, 2), st.st_size)
                if key in removed_verdict_map:
                    old_verdict, old_cutoff = removed_verdict_map.pop(key)
            tracknumber = str(item.get("tracknumber") or "")
            discnumber = str(item.get("discnumber") or "")
            pending_upserts.append({
                "file": rel,
                "mtime": st.st_mtime,
                "size_bytes": st.st_size,
                "ext": ext,
                "sample_rate": int(item.get("sample_rate") or 0),
                "bits_per_sample": int(item.get("bits_per_sample") or 0),
                "bitrate": int(item.get("bitrate") or 0),
                "duration": float(item.get("duration") or 0),
                "title": str(item.get("title") or ""),
                "artist": str(item.get("artist") or ""),
                "album": str(item.get("album") or ""),
                "albumartist": str(item.get("albumartist") or ""),
                "tracknumber": tracknumber,
                "discnumber": discnumber,
                "track_num_int": _parse_leading_int(tracknumber),
                "disc_num_int": _parse_leading_int(discnumber),
                "date": str(item.get("date") or ""),
                "genre": str(item.get("genre") or ""),
                "has_cover": int(bool(item.get("has_cover"))),
                "issues_json": issues_json,
                "error": error,
                "lossless_verdict": old_verdict,
                "lossless_cutoff_hz": old_cutoff,
            })
            if rel in existing:
                updated += 1
            else:
                added += 1

        raw_keys_to_remove = [existing[rel][4] for rel in removed_files]
        # Also remove any old NFD duplicate rows that were migrated to NFC
        for rel in disk_files:
            if rel in existing and existing[rel][4] != rel:
                raw_keys_to_remove.append(existing[rel][4])

        if pending_upserts or raw_keys_to_remove:
            now_ts = time.time()
            with self._lock:
                if pending_upserts:
                    self._conn.executemany(
                        """
                        INSERT OR REPLACE INTO tracks (
                            file, mtime, size_bytes, ext, sample_rate, bits_per_sample,
                            bitrate, duration, title, artist, album, albumartist,
                            tracknumber, discnumber, track_num_int, disc_num_int,
                            date, genre, has_cover, issues_json, error,
                            lossless_verdict, lossless_cutoff_hz, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                r["file"], r["mtime"], r["size_bytes"], r["ext"], r["sample_rate"],
                                r["bits_per_sample"], r["bitrate"], r["duration"], r["title"], r["artist"],
                                r["album"], r["albumartist"], r["tracknumber"], r["discnumber"],
                                r["track_num_int"], r["disc_num_int"], r["date"], r["genre"], r["has_cover"],
                                r["issues_json"], r["error"], r["lossless_verdict"], r["lossless_cutoff_hz"],
                                now_ts,
                            )
                            for r in pending_upserts
                        ],
                    )
                if raw_keys_to_remove:
                    chunk_size = 500
                    for i in range(0, len(raw_keys_to_remove), chunk_size):
                        chunk = raw_keys_to_remove[i:i + chunk_size]
                        placeholders = ",".join("?" for _ in chunk)
                        self._conn.execute(f"DELETE FROM tracks WHERE file IN ({placeholders})", chunk)
                    removed = len(removed_files)
                self._conn.commit()
                try:
                    self._conn.execute("PRAGMA shrink_memory;")
                except Exception:
                    pass
        scanned_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._set_meta("scanned_at", scanned_at)
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()
            total = row[0]
        return {"added": added, "updated": updated, "removed": removed, "total_tracks": total, "scanned_at": scanned_at}

    def upsert_track(self, resolved: Path, lossless_info: dict[str, Any] | None = None,) -> dict[str, Any]:
        resolved = Path(resolved)
        try:
            rel = normalize_track_key(str(resolved.resolve().relative_to(self._resolved_music_dir)))
        except ValueError:
            try:
                rel = normalize_track_key(str(resolved.relative_to(self.music_dir)))
            except ValueError:
                rel = normalize_track_key(resolved.name)
        try:
            st = resolved.stat()
            mtime = st.st_mtime
            size_bytes = st.st_size
        except OSError:
            mtime = 0.0
            size_bytes = 0
        try:
            item = read_tags(resolved)
        except Exception as exc: item = {"error": str(exc)}
        error = str(item.get("error") or "")
        issues = detect_issues(item) if not error else []
        issues_json = json.dumps(issues, ensure_ascii=False)
        ext = resolved.suffix.lower()
        tracknumber = str(item.get("tracknumber") or "")
        discnumber = str(item.get("discnumber") or "")
        lossless_verdict = None
        lossless_cutoff_hz = None
        with self._lock: row = self._conn.execute("SELECT lossless_verdict, lossless_cutoff_hz FROM tracks WHERE file = ?", (rel,),).fetchone()
        if row:
            lossless_verdict = row["lossless_verdict"]
            lossless_cutoff_hz = row["lossless_cutoff_hz"]
        if lossless_info is not None:
            lossless_verdict = lossless_info.get("verdict", lossless_verdict)
            lossless_cutoff_hz = lossless_info.get("cutoff_hz", lossless_cutoff_hz)
        self._upsert_track_row(
            file=rel,
            mtime=mtime,
            size_bytes=size_bytes,
            ext=ext,
            sample_rate=int(item.get("sample_rate") or 0),
            bits_per_sample=int(item.get("bits_per_sample") or 0),
            bitrate=int(item.get("bitrate") or 0),
            duration=float(item.get("duration") or 0),
            title=str(item.get("title") or ""),
            artist=str(item.get("artist") or ""),
            album=str(item.get("album") or ""),
            albumartist=str(item.get("albumartist") or ""),
            tracknumber=tracknumber,
            discnumber=discnumber,
            track_num_int=_parse_leading_int(tracknumber),
            disc_num_int=_parse_leading_int(discnumber),
            date=str(item.get("date") or ""),
            genre=str(item.get("genre") or ""),
            has_cover=int(bool(item.get("has_cover"))),
            issues_json=issues_json,
            error=error,
            lossless_verdict=lossless_verdict,
            lossless_cutoff_hz=lossless_cutoff_hz,
        )
        with self._lock: row = self._conn.execute("SELECT * FROM tracks WHERE file = ?", (rel,)).fetchone()
        return self._row_to_track(row)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()
            total = row[0]
            row = self._conn.execute("SELECT COUNT(*) FROM tracks WHERE issues_json != '[]'").fetchone()
            flagged = row[0]
        scanned_at = self._get_meta("scanned_at")
        return {"total_tracks": total, "flagged_tracks": flagged, "scanned_at": scanned_at, "has_data": total > 0,}

    def has_stale_paths(self) -> bool:
        if not is_music_volume_available(self.music_dir):
            return False
        with self._lock:
            rows = self._conn.execute("SELECT file FROM tracks").fetchall()
        for row in rows:
            rel = str(row["file"] or "").strip()
            if rel and probe_unicode_path(self.music_dir, rel) is None:
                return True
        return False

    def query_tracks(
        self,
        q: str = "",
        issue_only: bool = False,
        ext: str = "",
        issue: str = "",
        genre: str = "",
        year: str = "",
        min_sample_rate: int = 0,
        verdict: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        full_q, q_tokens = _search_tokens(q)
        genre_lower = genre.strip().lower()
        year_prefix = year.strip()[:4]
        verdict_norm = verdict.strip().lower()
        true_set = set(TRUE_LOSSLESS_VERDICTS)
        fake_set = set(FAKE_LOSSLESS_VERDICTS)
        lossless_exts = {".flac", ".wav", ".alac", ".ape"}
        with self._lock:
            all_rows = self._conn.execute(
                "SELECT ext, issues_json FROM tracks"
            ).fetchall()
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
                    where_clauses.append(f"LOWER(ext) IN ({','.join('?' for _ in lossless_exts)})")
                    params.extend(sorted(lossless_exts))
                else:
                    where_clauses.append("LOWER(COALESCE(lossless_verdict,'')) = ?")
                    params.append(verdict_norm)
            sql = "SELECT * FROM tracks"
            if where_clauses:
                sql += " WHERE " + " AND ".join(where_clauses)
            candidate_rows = self._conn.execute(sql, params).fetchall()
        total_tracks = len(all_rows)
        flagged_tracks = 0
        ext_counts: dict[str, int] = {}
        issue_counts: dict[str, int] = {}
        for row in all_rows:
            issues_raw = row["issues_json"]
            try:
                issues = json.loads(issues_raw) if issues_raw else []
            except (json.JSONDecodeError, TypeError): issues = []
            if issues: flagged_tracks += 1
            e = row["ext"]
            if e: ext_counts[e] = ext_counts.get(e, 0) + 1
            for iss in issues: issue_counts[iss] = issue_counts.get(iss, 0) + 1
        scanned_at = self._get_meta("scanned_at")
        filtered: list[tuple[int, sqlite3.Row]] = []
        for row in candidate_rows:
            issues_raw = row["issues_json"]
            try:
                issues = json.loads(issues_raw) if issues_raw else []
            except (json.JSONDecodeError, TypeError): issues = []
            if issue_only and not issues: continue
            if issue and issue not in issues: continue
            if genre_lower and genre_lower not in (row["genre"] or "").lower(): continue
            if year_prefix and not (row["date"] or "").strip().startswith(year_prefix): continue
            score = 0
            if q_tokens:
                score = _score_track_match(row, full_q, q_tokens)
                if score <= 0: continue
            filtered.append((score, row))
        filtered_total = len(filtered)
        if q_tokens:
            filtered.sort(key=lambda item: (-item[0], item[1]["file"]))
        else:
            filtered.sort(key=lambda item: item[1]["file"])
        page = [row for _score, row in filtered[offset: offset + limit]]
        tracks = [self._row_to_track(r) for r in page]
        return {
            "total_tracks": total_tracks,
            "flagged_tracks": flagged_tracks,
            "filtered_total": filtered_total,
            "ext_counts": ext_counts,
            "issue_counts": issue_counts,
            "scanned_at": scanned_at,
            "tracks": tracks,
        }

    def list_facets(self) -> dict[str, list[dict[str, Any]]]:
        with self._lock: rows = self._conn.execute("SELECT genre, date, sample_rate, ext FROM tracks").fetchall()
        genres: dict[str, int] = {}
        years: dict[str, int] = {}
        sample_rates: dict[int, int] = {}
        exts: dict[str, int] = {}
        for r in rows:
            g = (r["genre"] or "").strip()
            if g: genres[g] = genres.get(g, 0) + 1
            d = (r["date"] or "").strip()
            if len(d) >= 4 and d[:4].isdigit():
                y = d[:4]
                years[y] = years.get(y, 0) + 1
            sr = int(r["sample_rate"] or 0)
            if sr > 0: sample_rates[sr] = sample_rates.get(sr, 0) + 1
            e = (r["ext"] or "").strip().lower()
            if e: exts[e] = exts.get(e, 0) + 1
        return {
            "genres": [{"value": k, "count": v} for k, v in sorted(genres.items(), key=lambda kv: (-kv[1], kv[0].lower()))],
            "years": [{"value": k, "count": v} for k, v in sorted(years.items(), key=lambda kv: kv[0], reverse=True)],
            "sample_rates": [{"value": k, "count": v} for k, v in sorted(sample_rates.items(), key=lambda kv: kv[0], reverse=True)],
            "exts": [{"value": k, "count": v} for k, v in sorted(exts.items(), key=lambda kv: (-kv[1], kv[0]))],
        }

    def find_duplicates(self) -> dict[str, Any]:
        lossless_exts = {".flac", ".wav", ".alac", ".ape", ".dsf"}
        true_set = set(TRUE_LOSSLESS_VERDICTS)
        fake_set = set(FAKE_LOSSLESS_VERDICTS)

        def _norm_key(val: str) -> str:
            s = re.sub(r"[^\w\u4e00-\u9fff]+", "", (val or "").lower())
            return s.strip()
        with self._lock: rows = self._conn.execute("SELECT * FROM tracks ORDER BY file ASC").fetchall()
        buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in rows:
            t = self._row_to_track(r)
            title_k = _norm_key(t.get("title") or Path(t["file"]).stem)
            artist_k = _norm_key(t.get("artist") or "")
            if not title_k: continue
            buckets.setdefault((title_k, artist_k), []).append(t)
        groups: list[dict[str, Any]] = []
        for (_tk, _ak), items in sorted(buckets.items()):
            if len(items) < 2: continue
            scored: list[tuple[float, dict[str, Any]]] = []
            for t in items:
                verdict = str(t.get("lossless_verdict") or "").lower()
                ext = str(t.get("ext") or "").lower()
                if verdict in true_set: base = 400.0
                elif verdict in fake_set: base = 0.0
                elif ext in lossless_exts: base = 250.0
                else: base = 120.0
                sr = min(50.0, float(t.get("sample_rate") or 0) / 4000.0)
                bits = min(24.0, float(t.get("bits_per_sample") or 0))
                size_mb = min(15.0, float(t.get("size_bytes") or 0) / 1e7)
                score = round(base + sr + bits + size_mb, 2)
                entry = dict(t)
                entry["quality_score"] = score
                scored.append((score, entry))
            scored.sort(key=lambda pair: (-pair[0], pair[1]["file"]))
            ranked: list[dict[str, Any]] = []
            for idx, (_s, entry) in enumerate(scored):
                entry["recommended_keep"] = idx == 0
                ranked.append(entry)
            groups.append({"title": ranked[0].get("title") or Path(ranked[0]["file"]).stem, "artist": ranked[0].get("artist") or "", "count": len(ranked), "tracks": ranked,})
        return {"group_count": len(groups), "duplicate_count": sum(g["count"] - 1 for g in groups), "groups": groups,}

    def get_tracks_map(self, files: list[str]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        if not files: return result
        query_keys: list[str] = []
        seen_keys: set[str] = set()
        for f in files:
            raw = str(f or "")
            if not raw: continue
            for cand in (raw, unicodedata.normalize("NFC", raw), unicodedata.normalize("NFD", raw)):
                if cand and cand not in seen_keys:
                    seen_keys.add(cand)
                    query_keys.append(cand)
        if not query_keys: return result
        rows: list[sqlite3.Row] = []
        chunk_size = 500
        with self._lock:
            for i in range(0, len(query_keys), chunk_size):
                chunk = query_keys[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows.extend(self._conn.execute(f"SELECT * FROM tracks WHERE file IN ({placeholders})", chunk).fetchall())
        for row in rows:
            track = self._row_to_track(row)
            f_val = str(row["file"] or "")
            result[f_val] = track
            f_nfc = unicodedata.normalize("NFC", f_val)
            result[f_nfc] = track
            basename = Path(f_val).name
            if basename not in result: result[basename] = track
            base_nfc = unicodedata.normalize("NFC", basename)
            if base_nfc not in result: result[base_nfc] = track
        return result

    def list_albums(self, q: str = "", sort: str = "name") -> list[dict[str, Any]]:
        with self._lock: rows = self._conn.execute("SELECT * FROM tracks").fetchall()
        albums: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            album = row["album"] or "未知专辑"
            albums.setdefault(album, []).append(row)
        _full_q, q_tokens = _search_tokens(q)
        result: list[dict[str, Any]] = []
        for album_name, tracks in albums.items():
            artist_candidates = [t["albumartist"] for t in tracks if t["albumartist"]]
            if artist_candidates:
                from collections import Counter
                artist = Counter(artist_candidates).most_common(1)[0][0]
            else:
                artist_candidates2 = [t["artist"] for t in tracks if t["artist"]]
                if artist_candidates2:
                    from collections import Counter
                    artist = Counter(artist_candidates2).most_common(1)[0][0]
                else: artist = ""
            if q_tokens:
                hay = f"{_norm_search(album_name)} {_norm_search(artist)}"
                if not all(tok in hay for tok in q_tokens): continue
            track_count = len(tracks)
            total_duration = sum(t["duration"] for t in tracks)
            max_sample_rate = max((t["sample_rate"] for t in tracks), default=0)
            max_bits = max((t["bits_per_sample"] for t in tracks), default=0)
            sample_cover_file = ""
            for t in tracks:
                if t["has_cover"]:
                    sample_cover_file = t["file"]
                    break
            if not sample_cover_file: sample_cover_file = tracks[0]["file"] if tracks else ""
            year = ""
            for t in tracks:
                date_val = t["date"]
                if date_val:
                    m = re.search(r"\d{4}", date_val)
                    if m:
                        year = m.group(0)
                        break
            formats = sorted(set(t["ext"].upper().lstrip(".") for t in tracks if t["ext"]))
            result.append({
                "album": album_name,
                "artist": artist,
                "track_count": track_count,
                "total_duration": total_duration,
                "sample_cover_file": sample_cover_file,
                "max_sample_rate": max_sample_rate,
                "max_bits": max_bits,
                "year": year,
                "formats": formats,
            })
        if sort == "year": result.sort(key=lambda a: (-int(a["year"]) if a["year"] and a["year"].isdigit() else 0, a["album"]))
        elif sort == "tracks": result.sort(key=lambda a: (-a["track_count"], a["album"]))
        elif sort == "artist": result.sort(key=lambda a: (a["artist"], a["album"]))
        else: result.sort(key=lambda a: a["album"])
        return result

    def get_album_tracks(self, album: str, artist: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if album == "未知专辑": rows = self._conn.execute("SELECT * FROM tracks WHERE album = '' OR album IS NULL").fetchall()
            else: rows = self._conn.execute("SELECT * FROM tracks WHERE album = ?", (album,)).fetchall()
            if artist: rows = [r for r in rows if r["artist"] == artist or r["albumartist"] == artist]
        rows.sort(key=lambda r: (r["disc_num_int"], r["track_num_int"], r["file"]))
        return [self._row_to_track(r) for r in rows]

    def list_artists(self, q: str = "") -> list[dict[str, Any]]:
        with self._lock: rows = self._conn.execute("SELECT * FROM tracks").fetchall()
        artists: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            artist = row["artist"] or "未知歌手"
            artists.setdefault(artist, []).append(row)
        _full_q, q_tokens = _search_tokens(q)
        result: list[dict[str, Any]] = []
        for artist_name, tracks in artists.items():
            if q_tokens:
                norm_artist = _norm_search(artist_name)
                if not all(tok in norm_artist for tok in q_tokens): continue
            track_count = len(tracks)
            album_set = set(t["album"] for t in tracks if t["album"])
            album_count = len(album_set)
            sample_cover_file = ""
            for t in tracks:
                if t["has_cover"]:
                    sample_cover_file = t["file"]
                    break
            if not sample_cover_file: sample_cover_file = tracks[0]["file"] if tracks else ""
            max_sample_rate = max((t["sample_rate"] for t in tracks), default=0)
            result.append({
                "artist": artist_name,
                "track_count": track_count,
                "album_count": album_count,
                "sample_cover_file": sample_cover_file,
                "max_sample_rate": max_sample_rate,
            })
        result.sort(key=lambda a: (-a["track_count"], a["artist"]))
        return result

    def get_artist_detail(self, artist: str) -> dict[str, Any]:
        with self._lock:
            if artist == "未知歌手": rows = self._conn.execute("SELECT * FROM tracks WHERE artist = '' OR artist IS NULL").fetchall()
            else: rows = self._conn.execute("SELECT * FROM tracks WHERE artist = ?", (artist,)).fetchall()
        albums_map: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            album = row["album"] or "未知专辑"
            albums_map.setdefault(album, []).append(row)
        albums: list[dict[str, Any]] = []
        for album_name, tracks in albums_map.items():
            track_count = len(tracks)
            total_duration = sum(t["duration"] for t in tracks)
            max_sample_rate = max((t["sample_rate"] for t in tracks), default=0)
            max_bits = max((t["bits_per_sample"] for t in tracks), default=0)
            sample_cover_file = ""
            for t in tracks:
                if t["has_cover"]:
                    sample_cover_file = t["file"]
                    break
            if not sample_cover_file: sample_cover_file = tracks[0]["file"] if tracks else ""
            year = ""
            for t in tracks:
                date_val = t["date"]
                if date_val:
                    m = re.search(r"\d{4}", date_val)
                    if m:
                        year = m.group(0)
                        break
            formats = sorted(set(t["ext"].upper().lstrip(".") for t in tracks if t["ext"]))
            albums.append({
                "album": album_name,
                "track_count": track_count,
                "total_duration": total_duration,
                "sample_cover_file": sample_cover_file,
                "max_sample_rate": max_sample_rate,
                "max_bits": max_bits,
                "year": year,
                "formats": formats,
            })
        albums.sort(key=lambda a: a["album"])
        rows.sort(key=lambda r: (r["disc_num_int"], r["track_num_int"], r["file"]))
        tracks = [self._row_to_track(r) for r in rows]
        return {"artist": artist, "albums": albums, "tracks": tracks,}

    def _smart_playlist_defs(self) -> list[tuple[str, str, str]]:
        return [
            ("hires", "Hi-Res 高解析无损", "采样率 > 48kHz 或位深 ≥ 24bit"),
            ("true_lossless", "已验证真无损", "频谱检测通过的真无损曲目"),
            ("suspect_fake", "疑似假无损待替换", "频谱截断疑似有损转码的无损文件"),
            ("missing_tags", "待整理标签", "缺少音轨号/封面/专辑等标签"),
            ("recent_added", "最近入库 Top 50", "按索引更新时间倒序"),
        ]

    def get_smart_playlist_tracks(self, smart_id: str) -> list[dict[str, Any]]:
        with self._lock:
            if smart_id == "hires":
                rows = self._conn.execute(
                    "SELECT * FROM tracks WHERE sample_rate > 48000 OR bits_per_sample >= 24 "
                    "ORDER BY sample_rate DESC, bits_per_sample DESC, file ASC"
                ).fetchall()
            elif smart_id == "true_lossless":
                placeholders = ",".join("?" for _ in TRUE_LOSSLESS_VERDICTS)
                rows = self._conn.execute(f"SELECT * FROM tracks WHERE lossless_verdict IN ({placeholders}) " "ORDER BY file ASC", TRUE_LOSSLESS_VERDICTS,).fetchall()
            elif smart_id == "suspect_fake":
                placeholders = ",".join("?" for _ in FAKE_LOSSLESS_VERDICTS)
                rows = self._conn.execute(
                    f"SELECT * FROM tracks WHERE lossless_verdict IN ({placeholders}) "
                    "ORDER BY lossless_cutoff_hz ASC, file ASC",
                    FAKE_LOSSLESS_VERDICTS,
                ).fetchall()
            elif smart_id == "missing_tags":
                rows = self._conn.execute("SELECT * FROM tracks WHERE issues_json != '[]' AND issues_json != '' " "ORDER BY file ASC").fetchall()
            elif smart_id == "recent_added": rows = self._conn.execute("SELECT * FROM tracks ORDER BY updated_at DESC, file ASC LIMIT 50").fetchall()
            else: return []
        return [self._row_to_track(r) for r in rows]

    def list_smart_playlists(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        with self._lock:
            counts = {
                "hires": self._conn.execute("SELECT COUNT(*) FROM tracks WHERE sample_rate > 48000 OR bits_per_sample >= 24").fetchone()[0],
                "true_lossless": self._conn.execute(
                    f"SELECT COUNT(*) FROM tracks WHERE lossless_verdict IN ({','.join('?' for _ in TRUE_LOSSLESS_VERDICTS)})",
                    TRUE_LOSSLESS_VERDICTS,
                ).fetchone()[0],
                "suspect_fake": self._conn.execute(
                    f"SELECT COUNT(*) FROM tracks WHERE lossless_verdict IN ({','.join('?' for _ in FAKE_LOSSLESS_VERDICTS)})",
                    FAKE_LOSSLESS_VERDICTS,
                ).fetchone()[0],
                "missing_tags": self._conn.execute("SELECT COUNT(*) FROM tracks WHERE issues_json != '[]' AND issues_json != ''").fetchone()[0],
                "recent_added": min(50, self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0],),
            }
        for sid, name, desc in self._smart_playlist_defs(): result.append({"id": sid, "name": name, "description": desc, "track_count": int(counts.get(sid, 0)),})
        return result

    def update_lossless_verdict(self, rel_file: str, verdict: str, cutoff_hz: float | None,) -> int:
        nfc_file = normalize_track_key(rel_file)
        nfd_file = unicodedata.normalize("NFD", nfc_file)
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tracks SET lossless_verdict = ?, lossless_cutoff_hz = ?, updated_at = ? WHERE file = ? OR file = ? OR file = ?",
                (str(verdict or ""), float(cutoff_hz) if cutoff_hz is not None else None, time.time(), rel_file, nfc_file, nfd_file),
            )
            self._conn.commit()
            return cur.rowcount

    def get_quality_summary(self) -> dict[str, Any]:
        lossless_exts = {".flac", ".wav", ".alac", ".ape"}
        true_set = set(TRUE_LOSSLESS_VERDICTS)
        fake_set = set(FAKE_LOSSLESS_VERDICTS)
        with self._lock: rows = self._conn.execute("SELECT * FROM tracks ORDER BY file ASC").fetchall()
        true_count = 0
        fake_count = 0
        unchecked_lossless = 0
        lossy_count = 0
        checked_fake: list[dict[str, Any]] = []
        checked_true: list[dict[str, Any]] = []
        checked_other: list[dict[str, Any]] = []
        unchecked_files: list[str] = []
        for r in rows:
            ext = str(r["ext"] or "").lower()
            verdict = str(r["lossless_verdict"] or "").strip()
            if ext not in lossless_exts:
                lossy_count += 1
                continue
            if not verdict:
                unchecked_lossless += 1
                unchecked_files.append(str(r["file"]))
            elif verdict in fake_set:
                fake_count += 1
                checked_fake.append(self._row_to_track(r))
            elif verdict in true_set:
                true_count += 1
                checked_true.append(self._row_to_track(r))
            else: checked_other.append(self._row_to_track(r))
        return {
            "counts": {"total": len(rows), "true_lossless": true_count, "suspect_fake": fake_count, "unchecked_lossless": unchecked_lossless, "lossy": lossy_count,},
            "checked_tracks": checked_fake + checked_other + checked_true,
            "unchecked_files": unchecked_files,
        }

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception: pass
            try:
                self._conn.close()
            except Exception: pass
