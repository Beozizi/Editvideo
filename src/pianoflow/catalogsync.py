"""Catalog distribution: the clone server publishes a snapshot, render machines pull it.

The server keeps the live catalog (cache_db). ``publish_catalog`` writes a consistent
single-file copy into the shared folder; ``sync_catalog`` on a render machine copies that
snapshot over its local cache_db so ``plan`` can run there. Render machines never write to
the published file.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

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


def find_stores(shared_dir: Path) -> list[tuple[str, Path]]:
    """Clone stores a render machine reads: the configured data folder itself (name "")
    and every folder directly inside it that is a clone store of its own. Editors clone
    one footage folder at a time, each into its own folder below a common one."""
    shared_dir = Path(shared_dir)
    root = shared_dir.parent
    out = [("", root)] if published_path(shared_dir).is_file() else []
    try:
        subs = sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: d.name.lower())
    except OSError:
        subs = []
    out += [(d.name, d) for d in subs if published_path(d / shared_dir.name).is_file()]
    return out


def _file_key(row: dict) -> tuple[str, int]:
    return PureWindowsPath(row["rel_path"]).name.lower(), row["size"]


def _merged_rows(stores: list[tuple[str, Path]], shared_name: str) -> list[dict]:
    """Rows of all stores as one catalog. Clips of a sub-store get absolute clone and
    source paths (joining them to the configured roots leaves them unchanged). The same
    file in two stores is kept once, the cloned copy first."""
    rows: list[dict] = []
    at: dict[tuple[str, int], int] = {}
    ids: set[str] = set()
    for name, folder in stores:
        con = _read_only(published_path(folder / shared_name))
        con.row_factory = sqlite3.Row
        try:
            recs = [dict(r) for r in con.execute("SELECT * FROM clips ORDER BY rel_path")]
        finally:
            con.close()
        library = str(source_root(folder / shared_name, Path(""))) if name else ""
        for r in recs:
            key = _file_key(r)
            old = at.get(key)
            if old is not None and (rows[old]["clone_rel"] or not r["clone_rel"]):
                continue
            if name:
                rel = r["rel_path"]
                if r["clone_rel"]:
                    r["clone_rel"] = (folder / "clones" / r["clone_rel"]).as_posix()
                if library not in ("", "."):
                    r["rel_path"] = (Path(library) / rel).as_posix()
                if r["clip_id"] in ids:
                    r["clip_id"] = hashlib.sha1(f"{name}/{rel}".encode("utf-8")).hexdigest()[:16]
            if old is not None:
                ids.discard(rows[old]["clip_id"])
                rows[old] = r
            else:
                at[key] = len(rows)
                rows.append(r)
            ids.add(r["clip_id"])
    return rows


def sync_catalog(shared_dir: Path, cache_db: Path) -> bool:
    """Copy the published snapshot over the local catalog when it changed; with several
    clone stores in the data folder (see find_stores) the local catalog holds all of them.

    Returns True when a new copy was taken, False when the local copy is already current.
    """
    shared_dir, cache_db = Path(shared_dir), Path(cache_db)
    stores = find_stores(shared_dir) or [("", shared_dir.parent)]
    src = published_path(stores[0][1] / shared_dir.name)
    marks = []
    try:
        for name, folder in stores:
            st = published_path(folder / shared_dir.name).stat()
            marks.append([name, st.st_mtime_ns, st.st_size,
                          str(source_root(folder / shared_dir.name, Path("")))])
    except OSError as e:
        raise CatalogSyncError(
            f"Không lấy được danh mục clip từ máy chủ ({src}). Kiểm tra mạng và địa chỉ máy "
            "chủ trong phần Cài đặt; máy chủ phải chạy xong ít nhất một lượt.") from e
    merged = any(name for name, _ in stores)
    stamp = {"stores": marks} if merged else {"mtime_ns": marks[0][1], "size": marks[0][2]}
    if cache_db.is_file() and _read_stamp(cache_db) == stamp:
        return False
    part = cache_db.with_name(cache_db.name + ".part")
    try:
        cache_db.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, part)
        if merged:
            rows = _merged_rows(stores, shared_dir.name)
            con = sqlite3.connect(str(part))
            try:
                cols = [c[1] for c in con.execute("PRAGMA table_info(clips)")]
                con.execute("DELETE FROM clips")
                con.executemany(
                    f"INSERT INTO clips ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                    [[r.get(c) for c in cols] for r in rows])
                con.commit()
            finally:
                con.close()
        # leftovers of the previous local copy must not be applied to the new file
        for suffix in ("-wal", "-shm"):
            side = cache_db.with_name(cache_db.name + suffix)
            if side.exists():
                side.unlink()
        _replace(part, cache_db)
        _stamp_path(cache_db).write_text(json.dumps(stamp), encoding="utf-8")
    except (OSError, sqlite3.Error) as e:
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
