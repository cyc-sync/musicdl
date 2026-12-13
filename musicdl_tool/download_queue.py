from __future__ import annotations

import concurrent.futures
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "download_queue.db"
TERMINAL_STAGES = frozenset({"done", "error", "cancelled"})
ACTIVE_STAGES = frozenset({"queued", "connecting", "downloading", "postprocessing"})

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS download_jobs (
    job_id          TEXT PRIMARY KEY,
    candidate_id    TEXT NOT NULL,
    engine          TEXT NOT NULL,
    song_json       TEXT NOT NULL,
    title           TEXT DEFAULT '',
    artist          TEXT DEFAULT '',
    album           TEXT DEFAULT '',
    source          TEXT DEFAULT '',
    quality_label   TEXT DEFAULT '',
    filename        TEXT NOT NULL,
    play_after      INTEGER DEFAULT 0,
    stage           TEXT NOT NULL,
    downloaded_bytes INTEGER DEFAULT 0,
    total_bytes     INTEGER,
    percent         REAL,
    speed_bps       REAL DEFAULT 0,
    file            TEXT,
    path            TEXT,
    played          INTEGER DEFAULT 0,
    error           TEXT,
    postprocess_summary TEXT DEFAULT '',
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
)
"""


class _DownloadCancelledError(Exception):
    """Internal signal raised when a download is cancelled mid-flight."""


class DownloadQueueManager:
    """Persistent SQLite-backed download queue manager for MusicDL Studio."""

    def __init__(
        self,
        music_dir: Path | str,
        db_path: Path | str | None = None,
        max_concurrency: int = 2,
        on_complete: Callable[[Path, bool], tuple[str, bool]] | None = None,
        downloader_fn: Callable[
            [str, dict[str, Any], Path, str, Callable[[int, int | None], None]],
            Path,
        ]
        | None = None,
    ) -> None:
        self.music_dir = Path(music_dir)
        self.music_dir.mkdir(parents=True, exist_ok=True)

        self._db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self._db_path.parent.mkdir(parents=True, exist_ok=True)

        self._max_concurrency = max_concurrency
        self._on_complete = on_complete
        self._downloader_fn = downloader_fn

        self._lock = threading.Lock()
        self._live_jobs: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._last_db_flush: dict[str, float] = {}
        self._shutdown_flag = False

        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute(_CREATE_TABLE_SQL)
        # Safe schema migration for pre-P1 databases
        try:
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(download_jobs)").fetchall()}
            if "postprocess_summary" not in cols:
                self._conn.execute("ALTER TABLE download_jobs ADD COLUMN postprocess_summary TEXT DEFAULT ''")
        except Exception:
            pass
        self._conn.commit()

        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_concurrency,
            thread_name_prefix="dlq",
        )

        self._recover_on_startup()

    # ------------------------------------------------------------------
    # Startup recovery
    # ------------------------------------------------------------------

    def _recover_on_startup(self) -> None:
        now = time.time()
        with self._lock:
            # Mark interrupted downloads as errors.
            self._conn.execute(
                "UPDATE download_jobs SET stage='error', error=?, updated_at=? "
                "WHERE stage IN ('connecting', 'downloading', 'postprocessing')",
                ("服务重启中断，可点击重试", now),
            )
            self._conn.commit()

            # Re-queue any jobs that were still queued.
            rows = self._conn.execute(
                "SELECT job_id FROM download_jobs WHERE stage='queued' ORDER BY created_at ASC"
            ).fetchall()

        for row in rows:
            job_id = row[0]
            self._executor.submit(self._run_job, job_id)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d.pop("song_json", None)
        d["play_after"] = bool(d.get("play_after", 0))
        d["played"] = bool(d.get("played", 0))
        return d

    def _update_job(self, job_id: str, *, force_db: bool = True, **fields: Any) -> None:
        with self._lock:
            live = self._live_jobs.get(job_id)
            if live is not None:
                live.update(fields)

            should_flush = force_db
            if not should_flush:
                last = self._last_db_flush.get(job_id, 0.0)
                if time.time() - last >= 0.35:
                    should_flush = True

            if should_flush:
                set_parts = []
                values: list[Any] = []
                for k, v in fields.items():
                    if isinstance(v, bool):
                        v = int(v)
                    set_parts.append(f"{k}=?")
                    values.append(v)
                set_parts.append("updated_at=?")
                values.append(time.time())
                values.append(job_id)
                sql = f"UPDATE download_jobs SET {', '.join(set_parts)} WHERE job_id=?"
                self._conn.execute(sql, values)
                self._conn.commit()
                self._last_db_flush[job_id] = time.time()

    def _read_job(self, job_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM download_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if row is None:
            return None
        return self._row_to_dict(row)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def enqueue(
        self,
        candidate_id: str,
        engine: str,
        song: dict[str, Any],
        filename: str,
        play_after: bool = False,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:16]
        now = time.time()
        meta = meta or {}

        title = meta.get("title") or song.get("title", "")
        artist = meta.get("artist") or song.get("artist", "")
        album = meta.get("album") or song.get("album", "")
        source = meta.get("source") or song.get("source", "")
        quality_label = meta.get("quality_label") or song.get("quality_label", "")

        row = {
            "job_id": job_id,
            "candidate_id": candidate_id,
            "engine": engine,
            "song_json": json.dumps(song, ensure_ascii=False),
            "title": title,
            "artist": artist,
            "album": album,
            "source": source,
            "quality_label": quality_label,
            "filename": filename,
            "play_after": int(play_after),
            "stage": "queued",
            "downloaded_bytes": 0,
            "total_bytes": None,
            "percent": None,
            "speed_bps": 0,
            "file": None,
            "path": None,
            "played": 0,
            "error": None,
            "created_at": now,
            "updated_at": now,
        }

        cols = ", ".join(row.keys())
        placeholders = ", ".join(["?"] * len(row))
        with self._lock:
            self._conn.execute(
                f"INSERT INTO download_jobs ({cols}) VALUES ({placeholders})",
                list(row.values()),
            )
            self._conn.commit()
            public = self._row_to_dict(
                self._conn.execute(
                    "SELECT * FROM download_jobs WHERE job_id=?", (job_id,)
                ).fetchone()
            )

        self._executor.submit(self._run_job, job_id)
        return public

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            live = self._live_jobs.get(job_id)
            if live is not None:
                return dict(live)
            return self._read_job(job_id)

    def list_jobs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM download_jobs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            live_copy = {k: dict(v) for k, v in self._live_jobs.items()}
        result: list[dict[str, Any]] = []
        for row in rows:
            d = self._row_to_dict(row)
            live = live_copy.get(d["job_id"])
            if live is not None:
                for k, v in live.items():
                    if k != "song_json":
                        d[k] = v
            result.append(d)
        return result

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT stage, COUNT(*) as cnt FROM download_jobs GROUP BY stage"
            ).fetchall()
        stage_counts: dict[str, int] = {
            s: 0 for s in ("queued", "connecting", "downloading", "postprocessing", "done", "error", "cancelled")
        }
        for row in rows:
            stage_counts[row[0]] = row[1]
        total = sum(stage_counts.values())
        active = (
            stage_counts["queued"]
            + stage_counts["connecting"]
            + stage_counts["downloading"]
            + stage_counts["postprocessing"]
        )
        return {
            "total": total,
            "active": active,
            "queued": stage_counts["queued"],
            "downloading": stage_counts["downloading"],
            "postprocessing": stage_counts["postprocessing"],
            "done": stage_counts["done"],
            "error": stage_counts["error"],
            "cancelled": stage_counts["cancelled"],
        }

    def retry_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM download_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                return None
            stage = row["stage"]
            if stage in ACTIVE_STAGES:
                raise ValueError(f"Job {job_id} is currently active and cannot be retried.")
            if stage == "done":
                raise ValueError(f"Job {job_id} is already done and cannot be retried.")

            now = time.time()
            self._conn.execute(
                "UPDATE download_jobs SET stage='queued', error=NULL, "
                "downloaded_bytes=0, total_bytes=NULL, percent=NULL, speed_bps=0, "
                "file=NULL, path=NULL, played=0, updated_at=? WHERE job_id=?",
                (now, job_id),
            )
            self._conn.commit()

            # Clear old cancel event if present.
            old_event = self._cancel_events.pop(job_id, None)
            if old_event is not None:
                old_event.clear()

            self._live_jobs.pop(job_id, None)
            self._last_db_flush.pop(job_id, None)

        self._executor.submit(self._run_job, job_id)
        return self._read_job(job_id)

    def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM download_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                return None

            stage = row["stage"]
            if stage in ACTIVE_STAGES:
                event = self._cancel_events.get(job_id)
                if event is not None:
                    event.set()
                now = time.time()
                self._conn.execute(
                    "UPDATE download_jobs SET stage='cancelled', error=?, updated_at=? WHERE job_id=?",
                    ("已取消", now, job_id),
                )
                self._conn.commit()
                live = self._live_jobs.get(job_id)
                if live is not None:
                    live["stage"] = "cancelled"
                    live["error"] = "已取消"

        return self._read_job(job_id)

    def clear_finished(self) -> int:
        with self._lock:
            placeholders = ", ".join(["?"] * len(TERMINAL_STAGES))
            cursor = self._conn.execute(
                f"DELETE FROM download_jobs WHERE stage IN ({placeholders})",
                list(TERMINAL_STAGES),
            )
            deleted = cursor.rowcount
            self._conn.commit()

            # Remove finished jobs from live state.
            for jid in list(self._live_jobs.keys()):
                live_stage = self._live_jobs[jid].get("stage", "")
                if live_stage in TERMINAL_STAGES:
                    del self._live_jobs[jid]
                    self._last_db_flush.pop(jid, None)

        return deleted

    # ------------------------------------------------------------------
    # Internal job execution
    # ------------------------------------------------------------------

    def _run_job(self, job_id: str) -> None:
        if self._shutdown_flag:
            return

        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM download_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                return
            if row["stage"] != "queued":
                return

            cancel_event = threading.Event()
            self._cancel_events[job_id] = cancel_event

            now = time.time()
            self._conn.execute(
                "UPDATE download_jobs SET stage='connecting', updated_at=? WHERE job_id=?",
                (now, job_id),
            )
            self._conn.commit()

            song = json.loads(row["song_json"])
            engine = row["engine"]
            filename = row["filename"]
            play_after = bool(row["play_after"])

            self._live_jobs[job_id] = {
                "job_id": job_id,
                "candidate_id": row["candidate_id"],
                "engine": engine,
                "title": row["title"],
                "artist": row["artist"],
                "album": row["album"],
                "source": row["source"],
                "quality_label": row["quality_label"],
                "filename": filename,
                "play_after": play_after,
                "stage": "connecting",
                "downloaded_bytes": 0,
                "total_bytes": None,
                "percent": None,
                "speed_bps": 0,
                "file": None,
                "path": None,
                "played": False,
                "error": None,
                "created_at": row["created_at"],
                "updated_at": now,
            }

        saved_path: Path | None = None

        try:
            # Build progress callback
            ema_speed: float = 0.0
            last_bytes: int = 0
            last_time: float = time.time()

            def _progress(downloaded: int, total: int | None) -> None:
                if cancel_event.is_set():
                    raise _DownloadCancelledError()

                nonlocal ema_speed, last_bytes, last_time
                now = time.time()
                dt = now - last_time
                if dt > 0:
                    instant = (downloaded - last_bytes) / dt
                    ema_speed = ema_speed * 0.7 + instant * 0.3 if ema_speed > 0 else instant
                last_bytes = downloaded
                last_time = now

                percent = (downloaded / total * 100.0) if total and total > 0 else None

                self._update_job(
                    job_id,
                    force_db=False,
                    downloaded_bytes=downloaded,
                    total_bytes=total,
                    percent=percent,
                    speed_bps=ema_speed,
                    stage="downloading",
                )

            # Execute download
            if self._downloader_fn is not None:
                saved_path = self._downloader_fn(
                    engine, song, self.music_dir, filename, _progress
                )
            else:
                # Lazy import of real clients
                if engine == "pymusicdl":
                    from .pymusicdl_client import PyMusicDLClient
                    client = PyMusicDLClient()
                    saved_path = client.download(song, self.music_dir, filename=filename, progress_cb=_progress)
                else:
                    from .client import MusicDLClient
                    client = MusicDLClient()
                    saved_path = client.download(song, self.music_dir, filename=filename, embed=True, progress_cb=_progress)

            # Check cancel after download
            if cancel_event.is_set():
                raise _DownloadCancelledError()

            # Run post-processing / completion hook
            self._update_job(job_id, force_db=True, stage="postprocessing", percent=100.0)
            postprocess_summary = ""
            if self._on_complete is not None:
                res = self._on_complete(saved_path, play_after)
                if len(res) >= 3:
                    rel_file, played, postprocess_summary = res[0], bool(res[1]), str(res[2] or "")
                else:
                    rel_file, played = res[0], bool(res[1])
            else:
                try:
                    rel_file = str(saved_path.relative_to(self.music_dir))
                except ValueError:
                    rel_file = saved_path.name
                played = False

            self._update_job(
                job_id,
                force_db=True,
                stage="done",
                file=rel_file,
                path=str(saved_path),
                played=played,
                percent=100.0,
                postprocess_summary=postprocess_summary,
            )

        except _DownloadCancelledError:
            self._update_job(job_id, force_db=True, stage="cancelled", error="已取消")

        except Exception as exc:
            self._update_job(job_id, force_db=True, stage="error", error=str(exc))

        finally:
            with self._lock:
                self._cancel_events.pop(job_id, None)
                self._last_db_flush.pop(job_id, None)
                self._live_jobs.pop(job_id, None)

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def shutdown(self) -> None:
        self._shutdown_flag = True

        with self._lock:
            for event in self._cancel_events.values():
                event.set()

        self._executor.shutdown(wait=False, cancel_futures=True)

        with self._lock:
            self._conn.close()