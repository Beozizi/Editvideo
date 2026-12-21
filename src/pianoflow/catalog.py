"""Library discovery and the SQLite clip catalog (local file, one per machine)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import quote

from .ffmpeg import FFmpeg, FFmpegError
from .sources import Library
from .spec import JUNK_DIR_NAMES, JUNK_SUFFIXES, VIDEO_EXT

MAX_SUBDIRS = 2  # subfolders allowed between a topic folder and the file

_STAMP = re.compile(r"\d{4}(-\d{2}){5}")
_DROP = {"4k", "utc", "hd", "uhd", "fps"}


def _entries(folder: Path, fresh: bool = False) -> list[os.DirEntry | Path]:
    # For a full refresh that can prune every topic, use fresh stats. For normal
    # desktop scans, Windows already returns size and mtime in the SMB listing.
    if fresh:
        return sorted(folder.iterdir(), key=lambda p: p.name.lower())
    with os.scandir(folder) as entries:
        return sorted(entries, key=lambda e: e.name.lower())


def _kind(entry: os.DirEntry | Path) -> tuple[bool, os.stat_result | None]:
    """(directory, nonempty video metadata). At most one stat per clip."""
    if isinstance(entry, Path):
        st = entry.stat()
        if stat.S_ISDIR(st.st_mode):
            return True, None
    else:
        if entry.is_dir():
            return True, None
        st = None
    suffix = os.path.splitext(entry.name)[1].lower()
    if suffix in JUNK_SUFFIXES or suffix not in VIDEO_EXT:
        return False, None
    if st is None:
        st = entry.stat()
    return False, st if stat.S_ISREG(st.st_mode) and st.st_size > 0 else None


def _discover(root: Path, only: set[str] | None, errors: list[Path] | None,
              *, loose: bool = True, fresh: bool = False
              ) -> tuple[bool, Iterator[tuple[Path, str, os.stat_result]]]:
    """List root once, preserving the old order (topics before loose clips)."""
    def unreadable(folder: Path) -> None:
        if errors is not None and folder not in errors:
            errors.append(folder)

    def read(folder: Path):
        try:
            return _entries(folder, fresh)
        except OSError:
            unreadable(folder)
            return []

    def walk(folder, entries, topic, depth):
        # Depth 0 is the first-level topic folder. Depth -1 is the library.
        pending = []
        for e in entries:
            if e.name.startswith(".") or e.name in JUNK_DIR_NAMES:
                continue
            if depth < 0 and only is not None and e.name not in only and topic not in only:
                continue
            try:
                is_dir, st = _kind(e)
            except OSError:
                # An unavailable entry must never be interpreted as a deleted clip.
                unreadable(folder)
                continue
            if is_dir:
                if depth >= MAX_SUBDIRS or (depth < 0 and only is not None and e.name not in only):
                    continue
                child = folder / e.name
                yield from walk(child, read(child), e.name if depth < 0 else topic, depth + 1)
            elif st is not None:
                if depth >= 0:
                    yield folder / e.name, topic, st
                elif loose and (only is None or topic in only):
                    pending.append((folder / e.name, topic, st))
        yield from pending

    entries = read(root)
    return bool(entries), walk(root, entries, loose_topic(root), -1)


def iter_source_files(root: Path, only: set[str] | None = None,
                      errors: list[Path] | None = None) -> Iterator[Path]:
    """Only clips inside first-level topic folders, excluding loose root files."""
    _, rows = _discover(Path(root), only, errors, loose=False)
    for path, _, _ in rows:
        yield path


def topic_of(path: Path, root: Path) -> str:
    return Path(path).relative_to(root).parts[0]


def keywords_of(path: Path) -> list[str]:
    stem = _STAMP.sub(" ", Path(path).stem.lower())
    out: list[str] = []
    for tok in re.split(r"[-_ .]+", stem):
        if len(tok) <= 2 or tok.isdigit() or tok in _DROP or tok in out:
            continue
        out.append(tok)
    return out


def clip_id_for(rel_path: str) -> str:
    return hashlib.sha1(rel_path.replace("\\", "/").encode("utf-8")).hexdigest()[:16]


@dataclass
class ClipRecord:
    clip_id: str
    rel_path: str
    topic: str
    size: int
    mtime: float
    duration: float
    fps: Fraction
    width: int
    height: int
    transfer: str | None
    primaries: str | None
    keywords: list[str]
    tech_score: float | None = None
    mean_luma: float | None = None
    mean_u: float | None = None
    mean_v: float | None = None
    clone_rel: str | None = None
    clone_failed: str | None = None
    embedding: bytes | None = None


@dataclass
class ScanStats:
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: int = 0
    removed: int = 0     # catalog rows dropped: no longer in the library
    orphaned: int = 0    # rows dropped: the same file scanned earlier under another path


_COLS = ("clip_id", "rel_path", "topic", "size", "mtime", "duration", "fps_num", "fps_den",
         "width", "height", "transfer", "primaries", "keywords", "tech_score", "mean_luma",
         "mean_u", "mean_v", "clone_rel", "clone_failed", "embedding")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS clips (
    clip_id TEXT PRIMARY KEY, rel_path TEXT NOT NULL, topic TEXT NOT NULL,
    size INTEGER NOT NULL, mtime REAL NOT NULL, duration REAL NOT NULL,
    fps_num INTEGER NOT NULL, fps_den INTEGER NOT NULL,
    width INTEGER NOT NULL, height INTEGER NOT NULL,
    transfer TEXT, primaries TEXT, keywords TEXT NOT NULL,
    tech_score REAL, mean_luma REAL, mean_u REAL, mean_v REAL,
    clone_rel TEXT, clone_failed TEXT, embedding BLOB
);
CREATE INDEX IF NOT EXISTS idx_clips_topic ON clips(topic);
"""


def _row_to_rec(r: sqlite3.Row) -> ClipRecord:
    return ClipRecord(
        clip_id=r["clip_id"], rel_path=r["rel_path"], topic=r["topic"], size=r["size"],
        mtime=r["mtime"], duration=r["duration"], fps=Fraction(r["fps_num"], r["fps_den"] or 1),
        width=r["width"], height=r["height"], transfer=r["transfer"], primaries=r["primaries"],
        keywords=json.loads(r["keywords"]), tech_score=r["tech_score"], mean_luma=r["mean_luma"],
        mean_u=r["mean_u"], mean_v=r["mean_v"], clone_rel=r["clone_rel"],
        clone_failed=r["clone_failed"],
        embedding=bytes(r["embedding"]) if r["embedding"] is not None else None,
    )


class Catalog:
    def __init__(self, db_path: Path):
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(db_path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        self._db.commit()

    def upsert(self, rec: ClipRecord) -> None:
        self.upsert_many([rec])

    def upsert_many(self, records: list[ClipRecord]) -> None:
        if not records:
            return
        vals = [(rec.clip_id, rec.rel_path, rec.topic, rec.size, rec.mtime, rec.duration,
                 rec.fps.numerator, rec.fps.denominator, rec.width, rec.height, rec.transfer,
                 rec.primaries, json.dumps(rec.keywords, ensure_ascii=False), rec.tech_score,
                 rec.mean_luma, rec.mean_u, rec.mean_v, rec.clone_rel, rec.clone_failed,
                 rec.embedding) for rec in records]
        sql = (f"INSERT OR REPLACE INTO clips ({','.join(_COLS)}) "
               f"VALUES ({','.join('?' * len(_COLS))})")
        with self._lock, self._db:
            self._db.executemany(sql, vals)

    def _scan_index(self, *, topics: bool = False) -> dict[str, tuple[int, float, str | None]]:
        # A scan does not need score data, embeddings or deserialized keyword lists.
        # Intern labels so the source path is not held once for every single clip.
        label = "topic" if topics else "NULL"
        with self._lock:
            return {cid: (size, mtime, sys.intern(topic) if topic is not None else None)
                    for cid, size, mtime, topic in self._db.execute(
                        f"SELECT clip_id, size, mtime, {label} FROM clips")}

    def _relabel(self, changes: list[tuple[str, str, str]]) -> None:
        if changes:
            with self._lock, self._db:
                self._db.executemany("UPDATE clips SET topic=? WHERE clip_id=? AND topic=?", changes)

    def _query(self, where: str = "", args: tuple = ()) -> list[ClipRecord]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM clips {where} ORDER BY rel_path", args).fetchall()
        return [_row_to_rec(r) for r in rows]

    def get(self, clip_id: str) -> ClipRecord | None:
        r = self._query("WHERE clip_id = ?", (clip_id,))
        return r[0] if r else None

    def all(self) -> list[ClipRecord]:
        return self._query()

    def by_topics(self, topics: list[str]) -> list[ClipRecord]:
        if not topics:
            return []
        return self._query(f"WHERE topic IN ({','.join('?' * len(topics))})", tuple(topics))

    def topics(self) -> list[str]:
        with self._lock:
            rows = self._db.execute("SELECT DISTINCT topic FROM clips").fetchall()
        return sorted(r[0] for r in rows)

    def needs_score(self) -> list[ClipRecord]:
        return self._query("WHERE tech_score IS NULL")

    def remove_missing(self, seen: set[str], topics: set[str] | None = None,
                       *, owners: list[Library] | None = None) -> int:
        """Drop rows not in ``seen`` (files deleted from the library): a video is rendered
        from the original, so such a clip is not usable any more. topics: only rows of
        these topics are considered."""
        with self._lock:
            rows = self._db.execute("SELECT clip_id, topic, rel_path FROM clips")
            gone = [(r[0],) for r in rows
                    if r[0] not in seen and (topics is None or r[1] in topics)
                    and (owners is None or any(lib.owns(r[2]) for lib in owners))]
            if gone:
                self._db.executemany("DELETE FROM clips WHERE clip_id = ?", gone)
                self._db.commit()
        return len(gone)

    def remove_duplicates_of(self, seen: set[str],
                             exists: Callable[[str], bool] | None = None) -> int:
        """Drop rows outside ``seen`` that are the same file (name and size) as a row in
        ``seen``. Rows of other folders that are simply not part of this scan stay.
        exists(rel_path): a row whose file is really there is kept (the same clip copied
        into two folders is two clips)."""
        with self._lock:
            rows = self._db.execute("SELECT clip_id, rel_path, size FROM clips").fetchall()
            key = lambda r: (r[1].replace("\\", "/").rsplit("/", 1)[-1].lower(), r[2])  # noqa: E731
            fresh = {key(r) for r in rows if r[0] in seen}
            gone = [(r[0],) for r in rows if r[0] not in seen and key(r) in fresh
                    and not (exists is not None and exists(r[1]))]
            if gone:
                self._db.executemany("DELETE FROM clips WHERE clip_id = ?", gone)
                self._db.commit()
        return len(gone)

    def topic_counts(self) -> dict[str, tuple[int, int]]:
        """topic -> (clips known, clips scored)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT topic, COUNT(*), SUM(tech_score IS NOT NULL) FROM clips GROUP BY topic")
            return {r[0]: (int(r[1]), int(r[2] or 0)) for r in rows}

    def close(self) -> None:
        with self._lock:
            self._db.close()


def scan_library(ff: FFmpeg, root: Path | tuple[Library, ...], catalog: Catalog,
                 log: Callable[[str], None], only: set[str] | None = None) -> ScanStats:
    """Scan selected topics. Source-qualified paths keep identical filenames independent.

    A bare Path retains the old best-effort scan behavior. With configured libraries,
    fail if a requested source cannot be read rather than plan from stale cached clips.
    """
    legacy = not isinstance(root, tuple)
    libraries = (Library(Path(root)),) if legacy else root
    selected: list[tuple[Library, set[str] | None]] = []
    remaining = set(only or ())
    for lib in libraries:
        if only is None or legacy:
            selected.append((lib, only))
            remaining.clear()
            continue
        names = {name: raw for name in remaining if (raw := lib.raw_topic(name)) is not None}
        if names:
            selected.append((lib, set(names.values())))
            remaining.difference_update(names)
    if remaining:
        raise ValueError("Nguồn footage không còn trong cài đặt: " + ", ".join(sorted(remaining)))

    stats = ScanStats()
    seen: set[str] = set()
    known = catalog._scan_index(topics=not legacy)
    relabeled: list[tuple[str, str, str]] = []
    complete: list[Library] = []
    failed: list[Path] = []

    def discover() -> Iterator[tuple[Path, str, str, os.stat_result]]:
        for lib, chosen in selected:
            unread: list[Path] = []
            populated, rows = _discover(lib.root, chosen, unread, fresh=only is None and bool(known))
            found = False
            labels = {}
            for path, topic, st in rows:
                found = True
                rel = lib.rel(path.relative_to(lib.root).as_posix())
                if topic not in labels:
                    labels[topic] = lib.topic(topic)
                yield path, rel, labels[topic], st
            if unread:
                failed.append(lib.root)
                msg = (f"Không đọc được thư mục {unread[0]}"
                       + (f" (và {len(unread) - 1} thư mục khác)" if len(unread) > 1 else "")
                       + ". Đã giữ danh mục của nguồn này. Kiểm tra lại kết nối ổ đĩa hoặc NAS.")
                if not legacy and only is not None:
                    raise ValueError(msg)
                log(msg)
            elif found or (only is not None and populated):
                complete.append(lib)
            elif not legacy and only is not None:
                # An empty mount may be a disconnected network drive.
                raise ValueError(f"Nguồn footage đang trống: {lib.root}. Kiểm tra lại thư mục.")

    batch: list[ClipRecord] = []
    try:
        for path, rel, topic, st in discover():
            cid = clip_id_for(rel)
            seen.add(cid)
            old = known.get(cid)
            if old and old[0] == st.st_size and old[1] == st.st_mtime:
                # A Windows root re-added with different casing keeps its stable ID
                # but its human-readable topic may now have a different suffix.
                if old[2] is not None and old[2] != topic:
                    relabeled.append((topic, cid, old[2]))
                stats.unchanged += 1
                continue
            try:
                info = ff.probe(path)
            except FFmpegError:
                log(f"Bỏ qua (không đọc được): {rel}")
                stats.skipped += 1
                continue
            # A changed file gets a fresh record: stale score data is reset.
            batch.append(ClipRecord(
                clip_id=cid, rel_path=rel, topic=topic, size=st.st_size,
                mtime=st.st_mtime, duration=info.duration, fps=info.fps, width=info.width,
                height=info.height, transfer=info.transfer, primaries=info.primaries,
                keywords=keywords_of(path),
            ))
            if old is None:
                stats.added += 1
            else:
                stats.updated += 1
            if len(batch) == 32:
                ready, batch = batch, []
                catalog.upsert_many(ready)
    finally:
        # Keep completed probes on cancellation. No SQLite lock is held over NAS I/O.
        catalog.upsert_many(batch)
    catalog._relabel(relabeled)
    # Do not prune during a partial or cancelled walk. In particular, a full scan
    # after removing a source from settings cannot delete that source's scores.
    if complete:
        stats.removed = catalog.remove_missing(seen, only, owners=complete)
        if legacy and seen and only is not None:
            # Old single-source scans may relink after a change of parent folder.
            # Never probe paths that belong to another library.
            lib = libraries[0]
            stats.orphaned = catalog.remove_duplicates_of(
                seen, lambda rel: not lib.owns(rel) or _is_file(lib.root / rel))
    elif not legacy and only is None and len(failed) == len(selected):
        raise ValueError("Không đọc được nguồn footage. Kiểm tra ổ đĩa hoặc NAS: "
                         + ", ".join(str(p) for p in failed))
    return stats


def _is_file(p: Path) -> bool:
    try:
        return p.is_file()
    except OSError:
        return True     # cannot tell: keep the row


def loose_topic(root: Path) -> str:
    """Topic of the clips lying directly in the library folder: the folder's own name."""
    return Path(root).name or "Thư viện"


def list_folders(root: Path) -> tuple[list[str], bool]:
    """(first-level folders, whether clips lie directly in root). Raises OSError when the
    folder cannot be read."""
    dirs = []
    loose = False
    for entry in _entries(Path(root)):
        if entry.name.startswith(".") or entry.name in JUNK_DIR_NAMES:
            continue
        try:
            is_dir, st = _kind(entry)
        except OSError:
            continue
        if is_dir:
            dirs.append(entry.name)
        elif st is not None:
            loose = True
    return dirs, loose


def iter_library(root: Path, only: set[str] | None = None,
                 errors: list[Path] | None = None) -> Iterator[tuple[Path, str]]:
    """(clip path, topic) for every clip of the library.

    Each first-level folder is a topic (with everything below it). Clips lying directly in
    the chosen folder form one more topic, named after that folder: a folder such as
    "Iceland" often holds most of its clips loose plus a few sub-folders (real case: 295
    loose clips and one sub-folder of 11).
    only: topics to walk (None = all); the loose clips count as topic ``loose_topic(root)``.
    errors: gets every folder below root that could not be listed.
    """
    _, rows = _discover(Path(root), only, errors)
    for path, topic, _ in rows:
        yield path, topic


@dataclass(frozen=True)
class TopicStat:
    topic: str
    known: int          # clips in the catalog
    clips: int          # scored clips (usable for a video)
    seconds: float      # total source duration of the scored clips


def topic_stats(db: Path) -> list[TopicStat]:
    """What the catalog knows per topic; [] when it is missing or cannot be read. Opens the
    file read-only, so it can run while a scan or scoring writes to it."""
    if not Path(db).is_file():
        return []
    try:
        # quoted: "#", "?" or "%" in the folder name would cut the URI short
        con = sqlite3.connect(f"file:{quote(Path(db).as_posix(), safe='/:')}?mode=ro",
                              uri=True, timeout=5)
        try:
            rows = con.execute(
                "SELECT topic, COUNT(*), COUNT(tech_score), COALESCE(SUM(CASE WHEN tech_score "
                "IS NOT NULL THEN duration END), 0) FROM clips GROUP BY topic ORDER BY topic"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    return [TopicStat(t, int(k), int(n), float(s)) for t, k, n, s in rows]
