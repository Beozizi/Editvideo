"""Local, optional exposure estimates. Never store frames or access the NAS on a cache hit."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Iterable

import numpy as np

from .catalog import ClipRecord
from .config import Settings
from .ffmpeg import Cancelled, FFmpeg
from .sources import library_key
from .spec import TRIM_HEAD_S, TRIM_TAIL_S

# Bound the lock pool while coalescing repeated requests for the same thumbnail.
_LOCKS = tuple(threading.Lock() for _ in range(32))
_TIMEOUT = .35


def _database(settings: Settings) -> Path:
    catalog = Path(settings.cache_db)
    return catalog.with_name(catalog.name + ".light-v1.sqlite")


def _identity(settings: Settings, record: ClipRecord) -> str:
    from . import exposure_ai

    # The original root may be reordered, while secondary roots are encoded in rel_path.
    root = getattr(settings, "legacy_library_key", "") or library_key(getattr(settings, "library_root", ""))
    fields = (exposure_ai.MODEL_VERSION, TRIM_HEAD_S, TRIM_TAIL_S, root, record.clip_id,
              record.rel_path.replace("\\", "/"), record.size, float(record.mtime),
              float(record.duration), str(record.fps), record.width, record.height)
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def _valid(value) -> bool:
    return isinstance(value, (int, float, np.floating)) and not isinstance(value, bool) and .80 <= value <= 1.42


def lookup(settings: Settings, records: Iterable[ClipRecord]) -> dict[str, float]:
    """Read all matching estimates in batches using catalog metadata, even if offline."""
    try:
        path = _database(settings)
        if not path.is_file():
            return {}
        ids = {_identity(settings, r): r.clip_id for r in records}
        keys = list(ids)
        result = {}
        with closing(sqlite3.connect(path, timeout=_TIMEOUT)) as db:
            for start in range(0, len(keys), 500):
                batch = keys[start:start + 500]
                query = "SELECT id, gamma FROM exposure WHERE id IN (" + ",".join("?" * len(batch)) + ")"
                for key, value in db.execute(query, batch):
                    if _valid(value):
                        result[ids[key]] = float(value)
        return result
    except (sqlite3.Error, OSError, ValueError, ImportError):
        return {}


def remember(settings: Settings, record: ClipRecord, frames: np.ndarray) -> float | None:
    """Use the RGB frames already decoded for scoring. AI is optional for the scorer."""
    try:
        from . import exposure_ai

        estimate = exposure_ai.estimate(frames)
        if not _valid(estimate):
            return None
        value = float(estimate)
    except Cancelled:
        raise
    except Exception:  # An unavailable model must never disqualify otherwise usable footage.
        return None
    try:
        path = _database(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        key = _identity(settings, record)
        with closing(sqlite3.connect(path, timeout=_TIMEOUT)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS exposure (id TEXT PRIMARY KEY, gamma REAL NOT NULL)")
            db.execute("INSERT OR REPLACE INTO exposure VALUES (?, ?)", (key, value))
    except (sqlite3.Error, OSError, ValueError):
        pass  # Read-only, busy or damaged sidecar: still apply this prediction.
    return value


def analyze(ff: FFmpeg, settings: Settings, record: ClipRecord, path: Path) -> float | None:
    """Backfill older catalogs using the caller's original or downloaded source."""
    from . import techscore

    lock = _LOCKS[hash(record.clip_id) % len(_LOCKS)]
    with lock:
        existing = lookup(settings, [record]).get(record.clip_id)
        if existing is not None:
            return existing
        try:
            frames = techscore.sample_frames(ff, path, record.duration, n=5, size=(160, 90))
        except Cancelled:
            raise
        except Exception:  # The caller will leave this clip alone and can retry when online.
            return None
        return remember(settings, record, frames)
