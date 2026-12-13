from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from .client import PROJECT_ROOT

DEFAULT_SOURCE_HEALTH_PATH = PROJECT_ROOT / "data" / "source_health.json"
LOSSLESS_EXTS = frozenset({".flac", ".wav", ".alac", ".ape", ".dsf"})


class SourceHealthTracker:
    """Thread-safe JSON-backed health tracker for music search/download sources."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._path = Path(db_path) if db_path else DEFAULT_SOURCE_HEALTH_PATH
        self._lock = threading.Lock()
        self._stats: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._stats = {
                    str(k): v for k, v in data.items() if isinstance(v, dict)
                }
        except Exception:
            self._stats = {}

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self._stats, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(str(tmp), str(self._path))
        except Exception:
            pass

    def record(
        self,
        source: str,
        ok: bool,
        latency_ms: float = 0.0,
        lossless: bool = False,
        error: str = "",
    ) -> None:
        src = str(source or "").strip().lower()
        if not src:
            return
        lat = max(0.0, float(latency_ms or 0.0))
        with self._lock:
            entry = self._stats.setdefault(
                src,
                {
                    "attempts": 0,
                    "successes": 0,
                    "total_latency_ms": 0.0,
                    "lossless_hits": 0,
                    "last_error": "",
                    "updated_at": 0.0,
                },
            )
            entry["attempts"] = int(entry.get("attempts", 0)) + 1
            if ok:
                entry["successes"] = int(entry.get("successes", 0)) + 1
                if lossless:
                    entry["lossless_hits"] = int(entry.get("lossless_hits", 0)) + 1
                entry["last_error"] = ""
            elif error:
                entry["last_error"] = str(error)[:200]
            entry["total_latency_ms"] = float(entry.get("total_latency_ms", 0.0)) + lat
            entry["updated_at"] = time.time()
            self._save()

    @staticmethod
    def _compute_metrics(source: str, entry: dict[str, Any]) -> dict[str, Any]:
        attempts = max(0, int(entry.get("attempts", 0)))
        successes = max(0, int(entry.get("successes", 0)))
        lossless_hits = max(0, int(entry.get("lossless_hits", 0)))
        total_lat = max(0.0, float(entry.get("total_latency_ms", 0.0)))

        success_rate = (successes / attempts) if attempts > 0 else 0.0
        lossless_rate = (lossless_hits / successes) if successes > 0 else 0.0
        avg_latency_ms = (total_lat / attempts) if attempts > 0 else 0.0
        score = round(
            success_rate * 60.0
            + lossless_rate * 25.0
            + max(0.0, 15.0 - avg_latency_ms / 500.0),
            2,
        )
        return {
            "source": source,
            "attempts": attempts,
            "successes": successes,
            "success_rate": round(success_rate, 3),
            "avg_latency_ms": round(avg_latency_ms, 1),
            "lossless_hits": lossless_hits,
            "lossless_rate": round(lossless_rate, 3),
            "score": score,
            "last_error": str(entry.get("last_error") or ""),
            "updated_at": float(entry.get("updated_at") or 0.0),
        }

    def summary(self) -> list[dict[str, Any]]:
        with self._lock:
            items = [self._compute_metrics(k, v) for k, v in self._stats.items()]
        items.sort(key=lambda x: (-x["score"], -x["successes"], x["source"]))
        return items

    def rank_sources(self, sources: list[str]) -> list[str]:
        with self._lock:
            known_scores = {
                k: self._compute_metrics(k, v)["score"]
                for k, v in self._stats.items()
            }
        indexed = list(enumerate(sources))

        def _key(pair: tuple[int, str]) -> tuple[int, float, int]:
            idx, name = pair
            k = str(name or "").strip().lower()
            if k in known_scores:
                return (0, -known_scores[k], idx)
            return (1, 0.0, idx)

        indexed.sort(key=_key)
        return [name for _, name in indexed]
