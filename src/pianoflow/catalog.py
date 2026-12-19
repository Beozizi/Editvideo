"""Library discovery and the SQLite clip catalog (local file, one per machine)."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import quote

from .ffmpeg import FFmpeg, FFmpegError
from .spec import JUNK_DIR_NAMES, JUNK_SUFFIXES, VIDEO_EXT

MAX_SUBDIRS = 2  # subfolders allowed between a topic folder and the file

_STAMP = re.compile(r"\d{4}(-\d{2}){5}")
_DROP = {"4k", "utc", "hd", "uhd", "fps"}


def iter_source_files(root: Path, only: set[str] | None = None,
                      errors: list[Path] | None = None) -> Iterator[Path]:
    """only: names of the first-level folders to walk (None = all of them).
    errors: gets every folder below root that could not be listed."""
    root = Path(root)

    def walk(d: Path, depth: int) -> Iterator[Path]:
        # depth = number of folders below the topic folder (topic folder itself = 0)
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            if errors is not None:
                errors.append(d)
            return
        for p in entries:
            name = p.name
            if name.startswith("."):
                continue
            if p.is_dir():
                if name in JUNK_DIR_NAMES:
                    continue
                if depth < MAX_SUBDIRS:
                    yield from walk(p, depth + 1)
            elif p.is_file():
                suffix = p.suffix.lower()
                if suffix in JUNK_SUFFIXES or suffix not in VIDEO_EXT:
                    continue
                try:
                    if p.stat().st_size == 0:
                        continue
                except OSError:
                    continue
                yield p

    try:
        tops = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        if errors is not None:
            errors.append(root)
        return
    for t in tops:
        if t.name.startswith(".") or t.name in JUNK_DIR_NAMES:
            continue
        if t.is_dir() and (only is None or t.name in only):
            yield from walk(t, 0)
        # files directly under root: see iter_library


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
        vals = (rec.clip_id, rec.rel_path, rec.topic, rec.size, rec.mtime, rec.duration,
                rec.fps.numerator, rec.fps.denominator, rec.width, rec.height, rec.transfer,
                rec.primaries, json.dumps(rec.keywords, ensure_ascii=False), rec.tech_score,
                rec.mean_luma, rec.mean_u, rec.mean_v, rec.clone_rel, rec.clone_failed,
                rec.embedding)
        sql = (f"INSERT OR REPLACE INTO clips ({','.join(_COLS)}) "
               f"VALUES ({','.join('?' * len(_COLS))})")
        with self._lock:
            self._db.execute(sql, vals)
            self._db.commit()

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

    def remove_missing(self, seen: set[str], topics: set[str] | None = None) -> int:
        """Drop rows not in ``seen`` (files deleted from the library): a video is rendered
        from the original, so such a clip is not usable any more. topics: only rows of
        these topics are considered."""
        with self._lock:
            rows = self._db.execute("SELECT clip_id, topic FROM clips").fetchall()
            gone = [(r[0],) for r in rows
                    if r[0] not in seen and (topics is None or r[1] in topics)]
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


def scan_library(ff: FFmpeg, root: Path, catalog: Catalog,
                 log: Callable[[str], None], only: set[str] | None = None) -> ScanStats:
    """only: topics (first-level folders) to scan; the rest of the catalog is left alone."""
    root = Path(root)
    stats = ScanStats()
    seen: set[str] = set()
    unread: list[Path] = []
    for path, topic in iter_library(root, only, unread):
        rel = path.relative_to(root).as_posix()
        cid = clip_id_for(rel)
        seen.add(cid)
        try:
            st = path.stat()
        except OSError:
            log(f"Bỏ qua (không đọc được): {rel}")
            stats.skipped += 1
            continue
        old = catalog.get(cid)
        if old is not None and old.size == st.st_size and old.mtime == st.st_mtime:
            stats.unchanged += 1
            continue
        try:
            info = ff.probe(path)
        except FFmpegError:
            log(f"Bỏ qua (không đọc được): {rel}")
            stats.skipped += 1
            continue
        # a changed file gets a fresh record: stale clone/score data is reset
        catalog.upsert(ClipRecord(
            clip_id=cid, rel_path=rel, topic=topic, size=st.st_size,
            mtime=st.st_mtime, duration=info.duration, fps=info.fps, width=info.width,
            height=info.height, transfer=info.transfer, primaries=info.primaries,
            keywords=keywords_of(path),
        ))
        if old is None:
            stats.added += 1
        else:
            stats.updated += 1
    # only after a complete walk (a stopped scan must not look like "files are gone"), and
    # never when nothing at all was found: that is a network problem, not an empty library
    if unread:
        # a folder that could not be listed is a network hiccup, not deleted footage: its
        # clips (and their scores) stay, and nothing is dropped in this run
        log(f"Không đọc được thư mục {unread[0]}"
            + (f" (và {len(unread) - 1} thư mục khác)" if len(unread) > 1 else "")
            + ". Lượt này không bỏ clip nào khỏi danh mục; hãy chạy lại khi NAS ổn định.")
    elif seen or (only is not None and _has_entries(root)):
        # A scan of chosen folders that finds nothing means those folders were emptied or
        # deleted (the library itself was listed and is not empty): their clips go too.
        stats.removed = catalog.remove_missing(seen, only)
        # The same file may already be in the catalog under another path: it was scanned
        # earlier with a different library folder (e.g. the folder "Iceland" itself, now its
        # parent). Keeping both would put the same footage twice into one video. A scan of
        # chosen folders checks that the other file is really gone: one clip copied into two
        # folders must keep both rows and their scores.
        gone = (lambda rel: _is_file(root / rel)) if only is not None else None
        stats.orphaned = catalog.remove_duplicates_of(seen, gone) if seen else 0
    return stats


def _has_entries(root: Path) -> bool:
    try:
        return any(True for _ in root.iterdir())
    except OSError:
        return False


def _is_file(p: Path) -> bool:
    try:
        return p.is_file()
    except OSError:
        return True     # cannot tell: keep the row


def _is_clip_file(p: Path) -> bool:
    if p.name.startswith(".") or not p.is_file():
        return False
    suffix = p.suffix.lower()
    if suffix in JUNK_SUFFIXES or suffix not in VIDEO_EXT:
        return False
    try:
        return p.stat().st_size > 0
    except OSError:
        return False


def loose_topic(root: Path) -> str:
    """Topic of the clips lying directly in the library folder: the folder's own name."""
    return Path(root).name or "Thư viện"


def list_folders(root: Path) -> tuple[list[str], bool]:
    """(first-level folders, whether clips lie directly in root). Raises OSError when the
    folder cannot be read."""
    entries = sorted(Path(root).iterdir(), key=lambda p: p.name.lower())
    dirs = [p.name for p in entries
            if p.is_dir() and not p.name.startswith(".") and p.name not in JUNK_DIR_NAMES]
    loose = any(_is_clip_file(p) for p in entries)   # the same rule as the scan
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
    root = Path(root)
    for path in iter_source_files(root, only, errors):
        yield path, topic_of(path, root)
    topic = loose_topic(root)
    if only is not None and topic not in only:
        return
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        if errors is not None:
            errors.append(root)
        return
    for p in entries:
        if _is_clip_file(p):
            yield p, topic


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
