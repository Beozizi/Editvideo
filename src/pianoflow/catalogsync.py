"""Catalog distribution: the clone server publishes a snapshot, render machines pull it.

The server keeps the live catalog (cache_db). ``publish_catalog`` writes a consistent
single-file copy into the shared folder; ``sync_catalog`` on a render machine copies that
snapshot over its local cache_db so ``plan`` can run there. Render machines never write to
the published file.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

PUBLISH_SUBDIR = "danh-muc"
PUBLISH_NAME = "pianoflow.db"
_REPLACE_TRIES = 5


class CatalogSyncError(RuntimeError):
    """User-facing (Vietnamese) catalog publish/sync error."""


def published_path(shared_dir: Path) -> Path:
    return Path(shared_dir) / PUBLISH_SUBDIR / PUBLISH_NAME


LIBRARY_NOTE = "thu-vien.txt"


def write_library_root(shared_dir: Path, library_root: Path) -> None:
    """Clone server: tell the render machines which folder the clip paths are relative to."""
    d = Path(shared_dir) / PUBLISH_SUBDIR
    d.mkdir(parents=True, exist_ok=True)
    (d / LIBRARY_NOTE).write_text(str(library_root), encoding="utf-8")


def source_root(shared_dir: Path, fallback: Path) -> Path:
    """Folder of the original clips as the clone server last published it; the render
    machine's own setting when the server has not said (older server version)."""
    try:
        text = (Path(shared_dir) / PUBLISH_SUBDIR / LIBRARY_NOTE).read_text(encoding="utf-8").strip()
    except OSError:
        return Path(fallback)
    return Path(text) if text else Path(fallback)


def _replace(src: Path, dst: Path) -> None:
    """os.replace with retries: another machine may hold dst open for a moment."""
    for attempt in range(_REPLACE_TRIES):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == _REPLACE_TRIES - 1:
                raise
            time.sleep(0.5 * (attempt + 1))


def publish_catalog(cache_db: Path, shared_dir: Path) -> Path:
    """Snapshot the live catalog into the shared folder. Returns the published path."""
    cache_db = Path(cache_db)
    if not cache_db.is_file():
        raise CatalogSyncError(f"Chưa có danh mục clip ({cache_db}). Hãy quét thư viện trước.")
    dst = published_path(shared_dir)
    part = dst.with_name(dst.name + ".part")
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if part.exists():
            part.unlink()
        src = sqlite3.connect(f"file:{cache_db.as_posix()}?mode=ro", uri=True)
        try:
            out = sqlite3.connect(str(part))
            try:
                src.backup(out)
                # one self-contained file: no -wal / -shm next to the published copy
                out.execute("PRAGMA journal_mode=DELETE")
                out.commit()
            finally:
                out.close()
        finally:
            src.close()
        _replace(part, dst)
    except (OSError, sqlite3.Error) as e:
        raise CatalogSyncError(f"Không gửi được danh mục clip tới {dst.parent}: {e}") from e
    return dst


def _stamp_path(cache_db: Path) -> Path:
    return cache_db.with_name(cache_db.name + ".stamp")


def _read_stamp(cache_db: Path) -> dict:
    try:
        return json.loads(_stamp_path(cache_db).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def sync_catalog(shared_dir: Path, cache_db: Path) -> bool:
    """Copy the published snapshot over the local catalog when it changed.

    Returns True when a new copy was taken, False when the local copy is already current.
    """
    src = published_path(shared_dir)
    cache_db = Path(cache_db)
    try:
        st = src.stat()
    except OSError as e:
        raise CatalogSyncError(
            f"Không lấy được danh mục clip từ máy chủ ({src}). Kiểm tra mạng và địa chỉ máy "
            "chủ trong phần Cài đặt; máy chủ phải chạy xong ít nhất một lượt.") from e
    stamp = {"mtime_ns": st.st_mtime_ns, "size": st.st_size}
    if cache_db.is_file() and _read_stamp(cache_db) == stamp:
        return False
    part = cache_db.with_name(cache_db.name + ".part")
    try:
        cache_db.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, part)
        # leftovers of the previous local copy must not be applied to the new file
        for suffix in ("-wal", "-shm"):
            side = cache_db.with_name(cache_db.name + suffix)
            if side.exists():
                side.unlink()
        _replace(part, cache_db)
        _stamp_path(cache_db).write_text(json.dumps(stamp), encoding="utf-8")
    except OSError as e:
        raise CatalogSyncError(f"Không chép được danh mục clip về máy này ({cache_db}): {e}") from e
    return True


@dataclass(frozen=True)
class TopicStat:
    topic: str
    clips: int          # clips that have a clone (usable for a video)
    seconds: float      # total source duration of those clips


@dataclass(frozen=True)
class CatalogStats:
    total: int
    cloned: int
    clone_failed: int
    scored: int

    @property
    def waiting_clone(self) -> int:
        return self.total - self.cloned - self.clone_failed


def _read_only(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True, timeout=5)


def topic_stats(db: Path) -> list[TopicStat]:
    """Per-topic count and duration of cloned clips; [] when the catalog is missing."""
    if not Path(db).is_file():
        return []
    try:
        con = _read_only(db)
        try:
            rows = con.execute(
                "SELECT topic, COUNT(*), COALESCE(SUM(duration), 0) FROM clips "
                "WHERE clone_rel IS NOT NULL GROUP BY topic ORDER BY topic").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    return [TopicStat(t, int(n), float(s)) for t, n, s in rows]


def catalog_stats(db: Path) -> CatalogStats | None:
    """Counts for the server status panel; None when the catalog cannot be read yet."""
    if not Path(db).is_file():
        return None
    try:
        con = _read_only(db)
        try:
            row = con.execute(
                "SELECT COUNT(*), COUNT(clone_rel), COUNT(clone_failed), COUNT(tech_score) "
                "FROM clips").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return CatalogStats(*(int(x) for x in row))
