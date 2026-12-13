from __future__ import annotations

import datetime
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .client import PROJECT_ROOT
from .tags import AUDIO_EXTS, detect_issues, read_tags

DEFAULT_LIBRARY_DB_PATH = PROJECT_ROOT / "data" / "library.db"

TRUE_LOSSLESS_VERDICTS = (
    "likely_lossless",
    "lossless",
    "true_lossless",
    "real_lossless",
)
FAKE_LOSSLESS_VERDICTS = (
    "fake_upsampled",
    "fake_lossy_transcode",
    "suspicious_cutoff",
    "suspect",
    "fake",
    "lossy_transcode",
    "fake_lossless",
    "suspected_fake",
    "suspect_fake",
)


def _parse_leading_int(val: str) -> int:
    """Extract the leading integer before '/' or '-' from a track/disc number string."""
    if not val:
        return 0
    val = val.strip()
    if not val:
        return 0
    m = re.match(r"(\d+)", val)
    if m:
        return int(m.group(1))
    return 0


class LibraryIndex:
    """SQLite-backed incremental music library index for MusicDL Studio."""

    def __init__(
        self,
        music_dir: Path | str,
        db_path: Path | str | None = None,
        manifest_path: Path | str | None = None,
    ) -> None:
        self.music_dir = Path(music_dir)
        self._db_path = Path(db_path) if db_path else DEFAULT_LIBRARY_DB_PATH
        self._manifest_path = Path(manifest_path) if manifest_path else None
        self._lock = threading.Lock()

        # Ensure parent directory exists
        self._db_path.parent.mkdir(parents=True, exist_ok=True)

        # Connect
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")

        # Create schema
        self._init_schema()

        # Import manifest if DB is empty and manifest exists
        if self._manifest_path and self._manifest_path.exists():
            with self._lock:
                row = self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()
                count = row[0] if row else 0
            if count == 0:
                self._import_manifest()

    # ------------------------------------------------------------------ schema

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
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tracks_artist ON tracks(artist)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tracks_album ON tracks(album)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tracks_ext ON tracks(ext)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tracks_title ON tracks(title)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tracks_lossless_verdict ON tracks(lossless_verdict)"
            )
            self._conn.commit()

    def _import_manifest(self) -> None:
        """Import tracks from a manifest JSON file into SQLite."""
        try:
            with open(self._manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)
        except Exception:
            return

        tracks = manifest.get("tracks")
        if not isinstance(tracks, list):
            return

        now = time.time()
        with self._lock:
            for entry in tracks:
                if not isinstance(entry, dict):
                    continue
                file_path = entry.get("file", "")
                if not file_path:
                    continue
                issues = entry.get("issues", [])
                issues_json = json.dumps(issues, ensure_ascii=False)
                tracknumber = str(entry.get("tracknumber", ""))
                discnumber = str(entry.get("discnumber", ""))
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
                    str(entry.get("title", "")),
                    str(entry.get("artist", "")),
                    str(entry.get("album", "")),
                    str(entry.get("albumartist", "")),
                    tracknumber,
                    discnumber,
                    _parse_leading_int(tracknumber),
                    _parse_leading_int(discnumber),
                    str(entry.get("date", "")),
                    str(entry.get("genre", "")),
                    int(entry.get("has_cover", 0)),
                    issues_json,
                    str(entry.get("error", "")),
                    entry.get("lossless_verdict"),
                    entry.get("lossless_cutoff_hz"),
                    now,
                ))
            self._conn.commit()

        # Store scanned_at
        scanned_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._set_meta("scanned_at", scanned_at)

    # ------------------------------------------------------------------ helpers

    def _set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO library_meta (key, value) VALUES (?, ?)",
                (key, value),
            )
            self._conn.commit()

    def _get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM library_meta WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row else None

    def _row_to_track(self, row: sqlite3.Row) -> dict[str, Any]:
        issues_raw = row["issues_json"]
        try:
            issues = json.loads(issues_raw) if issues_raw else []
        except (json.JSONDecodeError, TypeError):
            issues = []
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
            self._conn.commit()

    # ------------------------------------------------------------------ sync

    def sync(self, force_full: bool = False) -> dict[str, Any]:
        """Walk music_dir, scan new/changed files, remove deleted ones."""
        added = 0
        updated = 0
        removed = 0

        # Collect files on disk
        disk_files: dict[str, os.stat_result] = {}
        music_dir = self.music_dir
        if music_dir.exists():
            for root, _dirs, filenames in os.walk(music_dir):
                for fname in filenames:
                    if fname.startswith(".") or fname.startswith("._"):
                        continue
                    fpath = Path(root) / fname
                    if fpath.suffix.lower() not in AUDIO_EXTS:
                        continue
                    rel = str(fpath.relative_to(music_dir))
                    try:
                        st = fpath.stat()
                    except OSError:
                        continue
                    disk_files[rel] = st

        # Load existing from DB
        with self._lock:
            rows = self._conn.execute(
                "SELECT file, mtime, size_bytes, lossless_verdict, lossless_cutoff_hz FROM tracks"
            ).fetchall()
        existing: dict[str, tuple[float, int, str | None, float | None]] = {}
        for row in rows:
            existing[row["file"]] = (
                row["mtime"],
                row["size_bytes"],
                row["lossless_verdict"],
                row["lossless_cutoff_hz"],
            )

        # Process each file on disk
        for rel, st in disk_files.items():
            abs_path = music_dir / rel
            ext = abs_path.suffix.lower()

            if not force_full and rel in existing:
                old_mtime, old_size, old_verdict, old_cutoff = existing[rel]
                if abs(old_mtime - st.st_mtime) < 1e-3 and old_size == st.st_size:
                    continue

            # Read tags
            try:
                item = read_tags(abs_path)
            except Exception as exc:
                item = {"error": str(exc)}

            error = item.get("error", "")
            issues = detect_issues(item) if not error else []
            issues_json = json.dumps(issues, ensure_ascii=False)

            # Preserve existing lossless info if unchanged
            old_verdict = None
            old_cutoff = None
            if rel in existing:
                old_verdict = existing[rel][2]
                old_cutoff = existing[rel][3]

            tracknumber = str(item.get("tracknumber", ""))
            discnumber = str(item.get("discnumber", ""))

            self._upsert_track_row(
                file=rel,
                mtime=st.st_mtime,
                size_bytes=st.st_size,
                ext=ext,
                sample_rate=int(item.get("sample_rate", 0)),
                bits_per_sample=int(item.get("bits_per_sample", 0)),
                bitrate=int(item.get("bitrate", 0)),
                duration=float(item.get("duration", 0)),
                title=str(item.get("title", "")),
                artist=str(item.get("artist", "")),
                album=str(item.get("album", "")),
                albumartist=str(item.get("albumartist", "")),
                tracknumber=tracknumber,
                discnumber=discnumber,
                track_num_int=_parse_leading_int(tracknumber),
                disc_num_int=_parse_leading_int(discnumber),
                date=str(item.get("date", "")),
                genre=str(item.get("genre", "")),
                has_cover=int(item.get("has_cover", 0)),
                issues_json=issues_json,
                error=error,
                lossless_verdict=old_verdict,
                lossless_cutoff_hz=old_cutoff,
            )

            if rel in existing:
                updated += 1
            else:
                added += 1

        # Remove deleted files
        db_files = set(existing.keys())
        disk_set = set(disk_files.keys())
        to_remove = db_files - disk_set
        if to_remove:
            with self._lock:
                placeholders = ",".join("?" for _ in to_remove)
                self._conn.execute(
                    f"DELETE FROM tracks WHERE file IN ({placeholders})",
                    list(to_remove),
                )
                self._conn.commit()
            removed = len(to_remove)

        # Update scanned_at
        scanned_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._set_meta("scanned_at", scanned_at)

        # Total
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()
            total = row[0]

        return {
            "added": added,
            "updated": updated,
            "removed": removed,
            "total_tracks": total,
            "scanned_at": scanned_at,
        }

    # ------------------------------------------------------------------ upsert

    def upsert_track(
        self,
        resolved: Path,
        lossless_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Upsert a single track by resolved path."""
        resolved = Path(resolved)

        # Compute relative path
        try:
            rel = str(resolved.relative_to(self.music_dir))
        except ValueError:
            rel = resolved.name

        try:
            st = resolved.stat()
            mtime = st.st_mtime
            size_bytes = st.st_size
        except OSError:
            mtime = 0.0
            size_bytes = 0

        try:
            item = read_tags(resolved)
        except Exception as exc:
            item = {"error": str(exc)}

        error = item.get("error", "")
        issues = detect_issues(item) if not error else []
        issues_json = json.dumps(issues, ensure_ascii=False)

        ext = resolved.suffix.lower()
        tracknumber = str(item.get("tracknumber", ""))
        discnumber = str(item.get("discnumber", ""))

        # Preserve existing lossless info
        lossless_verdict = None
        lossless_cutoff_hz = None

        with self._lock:
            row = self._conn.execute(
                "SELECT lossless_verdict, lossless_cutoff_hz FROM tracks WHERE file = ?",
                (rel,),
            ).fetchone()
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
            sample_rate=int(item.get("sample_rate", 0)),
            bits_per_sample=int(item.get("bits_per_sample", 0)),
            bitrate=int(item.get("bitrate", 0)),
            duration=float(item.get("duration", 0)),
            title=str(item.get("title", "")),
            artist=str(item.get("artist", "")),
            album=str(item.get("album", "")),
            albumartist=str(item.get("albumartist", "")),
            tracknumber=tracknumber,
            discnumber=discnumber,
            track_num_int=_parse_leading_int(tracknumber),
            disc_num_int=_parse_leading_int(discnumber),
            date=str(item.get("date", "")),
            genre=str(item.get("genre", "")),
            has_cover=int(item.get("has_cover", 0)),
            issues_json=issues_json,
            error=error,
            lossless_verdict=lossless_verdict,
            lossless_cutoff_hz=lossless_cutoff_hz,
        )

        # Return track dict
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tracks WHERE file = ?", (rel,)
            ).fetchone()
        return self._row_to_track(row)

    # ------------------------------------------------------------------ status

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()
            total = row[0]
            row = self._conn.execute(
                "SELECT COUNT(*) FROM tracks WHERE issues_json != '[]'"
            ).fetchone()
            flagged = row[0]

        scanned_at = self._get_meta("scanned_at")
        return {
            "total_tracks": total,
            "flagged_tracks": flagged,
            "scanned_at": scanned_at,
            "has_data": total > 0,
        }

    # ------------------------------------------------------------------ query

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
        with self._lock:
            all_rows = self._conn.execute("SELECT * FROM tracks").fetchall()

        total_tracks = len(all_rows)
        flagged_tracks = 0
        ext_counts: dict[str, int] = {}
        issue_counts: dict[str, int] = {}

        for row in all_rows:
            issues_raw = row["issues_json"]
            try:
                issues = json.loads(issues_raw) if issues_raw else []
            except (json.JSONDecodeError, TypeError):
                issues = []
            if issues:
                flagged_tracks += 1
            e = row["ext"]
            if e:
                ext_counts[e] = ext_counts.get(e, 0) + 1
            for iss in issues:
                issue_counts[iss] = issue_counts.get(iss, 0) + 1

        scanned_at = self._get_meta("scanned_at")

        # Filter
        filtered = []
        q_lower = q.lower() if q else ""
        genre_lower = genre.strip().lower()
        year_prefix = year.strip()[:4]
        verdict_norm = verdict.strip().lower()
        true_set = set(TRUE_LOSSLESS_VERDICTS)
        fake_set = set(FAKE_LOSSLESS_VERDICTS)
        lossless_exts = {".flac", ".wav", ".alac", ".ape"}
        for row in all_rows:
            issues_raw = row["issues_json"]
            try:
                issues = json.loads(issues_raw) if issues_raw else []
            except (json.JSONDecodeError, TypeError):
                issues = []

            if issue_only and not issues:
                continue
            if issue and issue not in issues:
                continue
            if ext and row["ext"] != ext:
                continue
            if genre_lower and genre_lower not in (row["genre"] or "").lower():
                continue
            if year_prefix and not (row["date"] or "").strip().startswith(year_prefix):
                continue
            if min_sample_rate and int(row["sample_rate"] or 0) < min_sample_rate:
                continue
            if verdict_norm:
                rv = (row["lossless_verdict"] or "").strip().lower()
                if verdict_norm == "true":
                    if rv not in true_set:
                        continue
                elif verdict_norm == "fake":
                    if rv not in fake_set:
                        continue
                elif verdict_norm == "unchecked":
                    if rv or (row["ext"] or "").lower() not in lossless_exts:
                        continue
                elif rv != verdict_norm:
                    continue
            if q_lower:
                searchable = " ".join([
                    row["file"],
                    row["title"],
                    row["artist"],
                    row["album"],
                    row["albumartist"],
                ]).lower()
                if q_lower not in searchable:
                    continue

            filtered.append(row)

        filtered_total = len(filtered)

        # Sort by file for stable ordering
        filtered.sort(key=lambda r: r["file"])

        # Slice
        page = filtered[offset: offset + limit]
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
        """Return aggregated counts by genre, year, sample_rate, and ext."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT genre, date, sample_rate, ext FROM tracks"
            ).fetchall()

        genres: dict[str, int] = {}
        years: dict[str, int] = {}
        sample_rates: dict[int, int] = {}
        exts: dict[str, int] = {}

        for r in rows:
            g = (r["genre"] or "").strip()
            if g:
                genres[g] = genres.get(g, 0) + 1
            d = (r["date"] or "").strip()
            if len(d) >= 4 and d[:4].isdigit():
                y = d[:4]
                years[y] = years.get(y, 0) + 1
            sr = int(r["sample_rate"] or 0)
            if sr > 0:
                sample_rates[sr] = sample_rates.get(sr, 0) + 1
            e = (r["ext"] or "").strip().lower()
            if e:
                exts[e] = exts.get(e, 0) + 1

        return {
            "genres": [
                {"value": k, "count": v}
                for k, v in sorted(genres.items(), key=lambda kv: (-kv[1], kv[0].lower()))
            ],
            "years": [
                {"value": k, "count": v}
                for k, v in sorted(years.items(), key=lambda kv: kv[0], reverse=True)
            ],
            "sample_rates": [
                {"value": k, "count": v}
                for k, v in sorted(sample_rates.items(), key=lambda kv: kv[0], reverse=True)
            ],
            "exts": [
                {"value": k, "count": v}
                for k, v in sorted(exts.items(), key=lambda kv: (-kv[1], kv[0]))
            ],
        }

    def find_duplicates(self) -> dict[str, Any]:
        """Find duplicate tracks by normalized (title, artist) and rank by quality."""
        lossless_exts = {".flac", ".wav", ".alac", ".ape", ".dsf"}
        true_set = set(TRUE_LOSSLESS_VERDICTS)
        fake_set = set(FAKE_LOSSLESS_VERDICTS)

        def _norm_key(val: str) -> str:
            s = re.sub(r"[^\w\u4e00-\u9fff]+", "", (val or "").lower())
            return s.strip()

        with self._lock:
            rows = self._conn.execute("SELECT * FROM tracks ORDER BY file ASC").fetchall()

        buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in rows:
            t = self._row_to_track(r)
            title_k = _norm_key(t.get("title") or Path(t["file"]).stem)
            artist_k = _norm_key(t.get("artist") or "")
            if not title_k:
                continue
            buckets.setdefault((title_k, artist_k), []).append(t)

        groups: list[dict[str, Any]] = []
        for (_tk, _ak), items in sorted(buckets.items()):
            if len(items) < 2:
                continue
            scored: list[tuple[float, dict[str, Any]]] = []
            for t in items:
                verdict = str(t.get("lossless_verdict") or "").lower()
                ext = str(t.get("ext") or "").lower()
                if verdict in true_set:
                    base = 400.0
                elif verdict in fake_set:
                    base = 0.0
                elif ext in lossless_exts:
                    base = 250.0
                else:
                    base = 120.0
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
            groups.append(
                {
                    "title": ranked[0].get("title") or Path(ranked[0]["file"]).stem,
                    "artist": ranked[0].get("artist") or "",
                    "count": len(ranked),
                    "tracks": ranked,
                }
            )

        return {
            "group_count": len(groups),
            "duplicate_count": sum(g["count"] - 1 for g in groups),
            "groups": groups,
        }

    # ------------------------------------------------------------------ tracks map

    def get_tracks_map(self, files: list[str]) -> dict[str, dict[str, Any]]:
        """Fast lookup returning dict keyed by relative path and basename."""
        result: dict[str, dict[str, Any]] = {}
        if not files:
            return result

        with self._lock:
            placeholders = ",".join("?" for _ in files)
            rows = self._conn.execute(
                f"SELECT * FROM tracks WHERE file IN ({placeholders})",
                files,
            ).fetchall()

        for row in rows:
            track = self._row_to_track(row)
            result[row["file"]] = track
            basename = Path(row["file"]).name
            if basename not in result:
                result[basename] = track

        return result

    # ------------------------------------------------------------------ albums

    def list_albums(self, q: str = "", sort: str = "name") -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tracks").fetchall()

        # Group by album
        albums: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            album = row["album"] or "未知专辑"
            albums.setdefault(album, []).append(row)

        q_lower = q.lower() if q else ""

        result: list[dict[str, Any]] = []
        for album_name, tracks in albums.items():
            # Determine artist
            artist_candidates = [t["albumartist"] for t in tracks if t["albumartist"]]
            if artist_candidates:
                # Most common albumartist
                from collections import Counter
                artist = Counter(artist_candidates).most_common(1)[0][0]
            else:
                artist_candidates2 = [t["artist"] for t in tracks if t["artist"]]
                if artist_candidates2:
                    from collections import Counter
                    artist = Counter(artist_candidates2).most_common(1)[0][0]
                else:
                    artist = ""

            if q_lower and q_lower not in album_name.lower() and q_lower not in artist.lower():
                continue

            track_count = len(tracks)
            total_duration = sum(t["duration"] for t in tracks)
            max_sample_rate = max((t["sample_rate"] for t in tracks), default=0)
            max_bits = max((t["bits_per_sample"] for t in tracks), default=0)

            # Sample cover file
            sample_cover_file = ""
            for t in tracks:
                if t["has_cover"]:
                    sample_cover_file = t["file"]
                    break
            if not sample_cover_file:
                sample_cover_file = tracks[0]["file"] if tracks else ""

            # Year
            year = ""
            for t in tracks:
                date_val = t["date"]
                if date_val:
                    m = re.search(r"\d{4}", date_val)
                    if m:
                        year = m.group(0)
                        break

            # Formats
            formats = sorted(set(
                t["ext"].upper().lstrip(".") for t in tracks if t["ext"]
            ))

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

        # Sort
        if sort == "year":
            result.sort(key=lambda a: (-int(a["year"]) if a["year"] and a["year"].isdigit() else 0, a["album"]))
        elif sort == "tracks":
            result.sort(key=lambda a: (-a["track_count"], a["album"]))
        elif sort == "artist":
            result.sort(key=lambda a: (a["artist"], a["album"]))
        else:
            result.sort(key=lambda a: a["album"])

        return result

    # ------------------------------------------------------------------ album tracks

    def get_album_tracks(self, album: str, artist: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if album == "未知专辑":
                rows = self._conn.execute(
                    "SELECT * FROM tracks WHERE album = '' OR album IS NULL"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM tracks WHERE album = ?", (album,)
                ).fetchall()

            if artist:
                rows = [
                    r for r in rows
                    if r["artist"] == artist or r["albumartist"] == artist
                ]

        rows.sort(key=lambda r: (r["disc_num_int"], r["track_num_int"], r["file"]))
        return [self._row_to_track(r) for r in rows]

    # ------------------------------------------------------------------ artists

    def list_artists(self, q: str = "") -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tracks").fetchall()

        # Group by artist
        artists: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            artist = row["artist"] or "未知歌手"
            artists.setdefault(artist, []).append(row)

        q_lower = q.lower() if q else ""

        result: list[dict[str, Any]] = []
        for artist_name, tracks in artists.items():
            if q_lower and q_lower not in artist_name.lower():
                continue

            track_count = len(tracks)
            album_set = set(t["album"] for t in tracks if t["album"])
            album_count = len(album_set)

            # Sample cover file
            sample_cover_file = ""
            for t in tracks:
                if t["has_cover"]:
                    sample_cover_file = t["file"]
                    break
            if not sample_cover_file:
                sample_cover_file = tracks[0]["file"] if tracks else ""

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

    # ------------------------------------------------------------------ artist detail

    def get_artist_detail(self, artist: str) -> dict[str, Any]:
        with self._lock:
            if artist == "未知歌手":
                rows = self._conn.execute(
                    "SELECT * FROM tracks WHERE artist = '' OR artist IS NULL"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM tracks WHERE artist = ?", (artist,)
                ).fetchall()

        # Group into albums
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
            if not sample_cover_file:
                sample_cover_file = tracks[0]["file"] if tracks else ""

            year = ""
            for t in tracks:
                date_val = t["date"]
                if date_val:
                    m = re.search(r"\d{4}", date_val)
                    if m:
                        year = m.group(0)
                        break

            formats = sorted(set(
                t["ext"].upper().lstrip(".") for t in tracks if t["ext"]
            ))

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

        # All tracks sorted
        rows.sort(key=lambda r: (r["disc_num_int"], r["track_num_int"], r["file"]))
        tracks = [self._row_to_track(r) for r in rows]

        return {
            "artist": artist,
            "albums": albums,
            "tracks": tracks,
        }

    # ------------------------------------------------------------------ smart playlists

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
                rows = self._conn.execute(
                    f"SELECT * FROM tracks WHERE lossless_verdict IN ({placeholders}) "
                    "ORDER BY file ASC",
                    TRUE_LOSSLESS_VERDICTS,
                ).fetchall()
            elif smart_id == "suspect_fake":
                placeholders = ",".join("?" for _ in FAKE_LOSSLESS_VERDICTS)
                rows = self._conn.execute(
                    f"SELECT * FROM tracks WHERE lossless_verdict IN ({placeholders}) "
                    "ORDER BY lossless_cutoff_hz ASC, file ASC",
                    FAKE_LOSSLESS_VERDICTS,
                ).fetchall()
            elif smart_id == "missing_tags":
                rows = self._conn.execute(
                    "SELECT * FROM tracks WHERE issues_json != '[]' AND issues_json != '' "
                    "ORDER BY file ASC"
                ).fetchall()
            elif smart_id == "recent_added":
                rows = self._conn.execute(
                    "SELECT * FROM tracks ORDER BY updated_at DESC, file ASC LIMIT 50"
                ).fetchall()
            else:
                return []
        return [self._row_to_track(r) for r in rows]

    def list_smart_playlists(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        with self._lock:
            counts = {
                "hires": self._conn.execute(
                    "SELECT COUNT(*) FROM tracks WHERE sample_rate > 48000 OR bits_per_sample >= 24"
                ).fetchone()[0],
                "true_lossless": self._conn.execute(
                    f"SELECT COUNT(*) FROM tracks WHERE lossless_verdict IN ({','.join('?' for _ in TRUE_LOSSLESS_VERDICTS)})",
                    TRUE_LOSSLESS_VERDICTS,
                ).fetchone()[0],
                "suspect_fake": self._conn.execute(
                    f"SELECT COUNT(*) FROM tracks WHERE lossless_verdict IN ({','.join('?' for _ in FAKE_LOSSLESS_VERDICTS)})",
                    FAKE_LOSSLESS_VERDICTS,
                ).fetchone()[0],
                "missing_tags": self._conn.execute(
                    "SELECT COUNT(*) FROM tracks WHERE issues_json != '[]' AND issues_json != ''"
                ).fetchone()[0],
                "recent_added": min(
                    50,
                    self._conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0],
                ),
            }
        for sid, name, desc in self._smart_playlist_defs():
            result.append({
                "id": sid,
                "name": name,
                "description": desc,
                "track_count": int(counts.get(sid, 0)),
            })
        return result

    # ------------------------------------------------------------------ quality archive

    def update_lossless_verdict(
        self,
        rel_file: str,
        verdict: str,
        cutoff_hz: float | None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE tracks SET lossless_verdict = ?, lossless_cutoff_hz = ?, updated_at = ? WHERE file = ?",
                (str(verdict or ""), float(cutoff_hz) if cutoff_hz is not None else None, time.time(), rel_file),
            )
            self._conn.commit()

    def get_quality_summary(self) -> dict[str, Any]:
        lossless_exts = {".flac", ".wav", ".alac", ".ape"}
        true_set = set(TRUE_LOSSLESS_VERDICTS)
        fake_set = set(FAKE_LOSSLESS_VERDICTS)
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tracks ORDER BY file ASC").fetchall()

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
            else:
                checked_other.append(self._row_to_track(r))

        return {
            "counts": {
                "total": len(rows),
                "true_lossless": true_count,
                "suspect_fake": fake_count,
                "unchecked_lossless": unchecked_lossless,
                "lossy": lossy_count,
            },
            "checked_tracks": checked_fake + checked_other + checked_true,
            "unchecked_files": unchecked_files,
        }

    # ------------------------------------------------------------------ close

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass