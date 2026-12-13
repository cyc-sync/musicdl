from __future__ import annotations

from collections import defaultdict
import datetime
import random
import sqlite3
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .library_db import LibraryIndex

from .client import PROJECT_ROOT

DEFAULT_ANALYTICS_DB_PATH = PROJECT_ROOT / "data" / "analytics.db"


class AnalyticsStore:
    """Privacy-preserving local listening analytics backed by SQLite."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._db_path = Path(db_path) if db_path is not None else DEFAULT_ANALYTICS_DB_PATH
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._create_tables()

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _create_tables(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS play_events (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    file         TEXT    NOT NULL,
                    title        TEXT    DEFAULT '',
                    artist       TEXT    DEFAULT '',
                    album        TEXT    DEFAULT '',
                    genre        TEXT    DEFAULT '',
                    duration_sec REAL    DEFAULT 0,
                    listened_sec REAL    DEFAULT 0,
                    completed    INTEGER DEFAULT 0,
                    skipped      INTEGER DEFAULT 0,
                    played_at    REAL    NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_play_events_played_at ON play_events (played_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_play_events_file ON play_events (file)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_play_events_artist ON play_events (artist)"
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Record
    # ------------------------------------------------------------------

    def record_play(
        self,
        file: str,
        meta: dict[str, Any] | None = None,
        listened_sec: float = 0.0,
        completed: bool = False,
        skipped: bool = False,
        played_at: float | None = None,
    ) -> int:
        if meta is None:
            meta = {}
        ts = played_at if played_at is not None else time.time()
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO play_events
                    (file, title, artist, album, genre,
                     duration_sec, listened_sec, completed, skipped, played_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    file,
                    meta.get("title", ""),
                    meta.get("artist", ""),
                    meta.get("album", ""),
                    meta.get("genre", ""),
                    meta.get("duration", 0.0),
                    listened_sec,
                    int(completed),
                    int(skipped),
                    ts,
                ),
            )
            self._conn.commit()
            return cursor.lastrowid  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # Report
    # ------------------------------------------------------------------

    def get_report(self, days: int = 365) -> dict[str, Any]:
        cutoff = time.time() - days * 86400.0
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM play_events WHERE played_at >= ? ORDER BY played_at",
                (cutoff,),
            ).fetchall()

        total_plays = len(rows)
        total_listened = sum(r["listened_sec"] for r in rows)
        completed_count = sum(r["completed"] for r in rows)

        # Unique tracks & artists
        unique_tracks = len({r["file"] for r in rows})
        unique_artists = len({r["artist"] for r in rows if r["artist"]})

        # Completion rate
        completion_rate = round(completed_count / total_plays, 3) if total_plays > 0 else 0.0

        # Top tracks (by play count, then listened_sec)
        track_counter: dict[str, dict[str, Any]] = {}
        for r in rows:
            key = r["file"]
            if key not in track_counter:
                track_counter[key] = {
                    "file": r["file"],
                    "title": r["title"],
                    "artist": r["artist"],
                    "plays": 0,
                    "listened_sec": 0.0,
                }
            track_counter[key]["plays"] += 1
            track_counter[key]["listened_sec"] += r["listened_sec"]
        top_tracks = sorted(
            track_counter.values(),
            key=lambda t: (t["plays"], t["listened_sec"]),
            reverse=True,
        )[:10]

        # Top artists
        artist_counter: dict[str, dict[str, Any]] = {}
        for r in rows:
            artist = r["artist"]
            if not artist:
                continue
            if artist not in artist_counter:
                artist_counter[artist] = {
                    "artist": artist,
                    "plays": 0,
                    "listened_sec": 0.0,
                }
            artist_counter[artist]["plays"] += 1
            artist_counter[artist]["listened_sec"] += r["listened_sec"]
        top_artists = sorted(
            artist_counter.values(),
            key=lambda a: (a["plays"], a["listened_sec"]),
            reverse=True,
        )[:10]

        # Top genres
        genre_counter: dict[str, int] = defaultdict(int)
        for r in rows:
            genre = r["genre"]
            if genre:
                genre_counter[genre] += 1
        top_genres = sorted(genre_counter.items(), key=lambda g: g[1], reverse=True)[:5]
        top_genres_list = [{"genre": g, "plays": c} for g, c in top_genres]

        # Hourly distribution (local time)
        hourly_distribution: list[int] = [0] * 24
        for r in rows:
            hour = datetime.datetime.fromtimestamp(r["played_at"]).hour
            hourly_distribution[hour] += 1

        # Monthly counts
        monthly_counter: dict[str, int] = defaultdict(int)
        for r in rows:
            dt = datetime.datetime.fromtimestamp(r["played_at"])
            month_key = dt.strftime("%Y-%m")
            monthly_counter[month_key] += 1
        monthly_counts = [
            {"month": m, "plays": c}
            for m, c in sorted(monthly_counter.items())
        ]

        return {
            "days": int(days),
            "total_plays": total_plays,
            "total_hours": round(total_listened / 3600.0, 1),
            "unique_tracks": unique_tracks,
            "unique_artists": unique_artists,
            "completion_rate": completion_rate,
            "top_tracks": top_tracks,
            "top_artists": top_artists,
            "top_genres": top_genres_list,
            "hourly_distribution": hourly_distribution,
            "monthly_counts": monthly_counts,
        }

    # ------------------------------------------------------------------
    # Daily Recommendations
    # ------------------------------------------------------------------

    def get_daily_recommendations(
        self,
        library: LibraryIndex,
        limit: int = 20,
        seed_date: str | None = None,
    ) -> list[dict[str, Any]]:
        result = library.query_tracks(limit=50000)
        tracks: list[dict[str, Any]] = result.get("tracks", [])
        if not tracks:
            return []

        # Load play history from SQLite
        artist_plays: dict[str, int] = defaultdict(int)
        genre_plays: dict[str, int] = defaultdict(int)
        file_plays: dict[str, int] = defaultdict(int)
        file_skips: dict[str, int] = defaultdict(int)

        with self._lock:
            for row in self._conn.execute(
                "SELECT file, artist, genre, skipped FROM play_events"
            ).fetchall():
                artist = row["artist"]
                genre = row["genre"]
                file = row["file"]
                if artist:
                    artist_plays[artist] += 1
                if genre:
                    genre_plays[genre] += 1
                file_plays[file] += 1
                if row["skipped"]:
                    file_skips[file] += 1

        date_str = seed_date or datetime.date.today().isoformat()
        rng = random.Random(f"daily-{date_str}")

        scored: list[tuple[float, dict[str, Any]]] = []

        for track in tracks:
            artist = track.get("artist", "")
            genre = track.get("genre", "")
            file = track.get("file", "")

            artist_score = min(4.0, artist_plays[artist] * 0.6) if artist else 0.0
            genre_score = min(2.0, genre_plays[genre] * 0.4) if genre else 0.0

            fp = file_plays[file]
            discovery_bonus = 2.5 if fp == 0 else (0.8 if fp <= 2 else 0.0)

            sample_rate = track.get("sample_rate", 0)
            bits = track.get("bits_per_sample", 0)
            lossless_verdict = track.get("lossless_verdict", "")
            quality_bonus = (
                1.2
                if (
                    sample_rate > 48000
                    or bits >= 24
                    or lossless_verdict in ("likely_lossless", "lossless", "true_lossless", "real_lossless")
                )
                else 0.0
            )

            skip_penalty = file_skips[file] * 1.5
            jitter = rng.random() * 2.0

            total = artist_score + genre_score + discovery_bonus + quality_bonus - skip_penalty + jitter

            # Build human-readable reason
            reasons: list[str] = []
            if artist_score >= 2.0:
                reasons.append("常听歌手")
            elif artist_score > 0:
                reasons.append("相似歌手")
            if discovery_bonus >= 2.0:
                reasons.append("新发现")
            elif discovery_bonus > 0:
                reasons.append("偶尔一听")
            if quality_bonus > 0:
                reasons.append("Hi-Res 精选")
            if genre_score >= 1.0:
                reasons.append("常听风格")
            if not reasons:
                reasons.append("每日发现")

            recommend_reason = " · ".join(reasons)

            entry = dict(track)
            entry["recommend_reason"] = recommend_reason
            scored.append((total, entry))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [entry for _, entry in scored[:limit]]

    # ------------------------------------------------------------------
    # Personal Radio
    # ------------------------------------------------------------------

    def get_personal_radio(
        self,
        library: LibraryIndex,
        seed_file: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        result = library.query_tracks(limit=50000)
        tracks: list[dict[str, Any]] = result.get("tracks", [])
        if not tracks:
            return []

        # Determine seed artist / genre
        seed_artist = ""
        seed_genre = ""
        if seed_file:
            for track in tracks:
                if track.get("file", "") == seed_file:
                    seed_artist = track.get("artist", "")
                    seed_genre = track.get("genre", "")
                    break

        # Load play history
        artist_plays: dict[str, int] = defaultdict(int)
        genre_plays: dict[str, int] = defaultdict(int)
        file_plays: dict[str, int] = defaultdict(int)
        file_skips: dict[str, int] = defaultdict(int)

        with self._lock:
            for row in self._conn.execute(
                "SELECT file, artist, genre, skipped FROM play_events"
            ).fetchall():
                artist = row["artist"]
                genre = row["genre"]
                file = row["file"]
                if artist:
                    artist_plays[artist] += 1
                if genre:
                    genre_plays[genre] += 1
                file_plays[file] += 1
                if row["skipped"]:
                    file_skips[file] += 1

        rng = random.Random(f"radio-{seed_file or 'default'}-{int(time.time())}")

        scored: list[tuple[float, dict[str, Any]]] = []

        for track in tracks:
            artist = track.get("artist", "")
            genre = track.get("genre", "")
            file = track.get("file", "")

            # Skip the seed file itself
            if seed_file and file == seed_file:
                continue

            # Seed match boost
            seed_artist_boost = 5.0 if (seed_artist and artist == seed_artist) else 0.0
            seed_genre_boost = 3.0 if (seed_genre and genre == seed_genre) else 0.0

            # Artist affinity from history
            artist_affinity = min(4.0, artist_plays[artist] * 0.5) if artist else 0.0

            # Discovery bonus
            fp = file_plays[file]
            discovery_bonus = 2.5 if fp == 0 else (0.8 if fp <= 2 else 0.0)

            # Skip penalty
            skip_penalty = file_skips[file] * 1.5

            # Randomness
            jitter = rng.random() * 2.0

            total = (
                seed_artist_boost
                + seed_genre_boost
                + artist_affinity
                + discovery_bonus
                - skip_penalty
                + jitter
            )

            # Build reason
            reasons: list[str] = []
            if seed_artist_boost > 0:
                reasons.append("同歌手推荐")
            if seed_genre_boost > 0:
                reasons.append("同风格推荐")
            if artist_affinity >= 2.0:
                reasons.append("常听歌手")
            elif artist_affinity > 0:
                reasons.append("相似歌手")
            if discovery_bonus >= 2.0:
                reasons.append("新发现")
            if not reasons:
                reasons.append("电台推荐")

            recommend_reason = " · ".join(reasons)

            entry = dict(track)
            entry["recommend_reason"] = recommend_reason
            scored.append((total, entry))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [entry for _, entry in scored[:limit]]

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            if self._conn:
                self._conn.close()
                self._conn = None  # type: ignore[assignment]