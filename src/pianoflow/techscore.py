"""Technical clip scoring: sampled frames -> sharpness/noise/exposure/shake -> 0..100."""
from __future__ import annotations

import os
import hashlib
import json
import math
import sqlite3
from contextlib import closing
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from . import light_cache
from .catalog import Catalog
from .config import Settings
from .ffmpeg import Cancelled, FFmpeg, FFmpegError
from .spec import TRIM_HEAD_S, TRIM_TAIL_S

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def shared_scores(ff: FFmpeg, cat: Catalog, root: Path, topics: set[str] | None,
                  *, publish: bool, path_of: Callable[[str], Path] | None = None) -> int:
    """Share numeric analysis only. The two catalogs still own their own rows and ratings."""
    folder = os.getenv("HM_ANALYSIS_DIR", "").strip()
    if folder.lower() == "off" or (not folder and not os.getenv("LOCALAPPDATA")):
        return 0
    directory = Path(folder) if folder else Path(os.environ["LOCALAPPDATA"]) / "RenderVideoHM/analysis-v1"
    loaded = []
    try:
        if not root.is_dir():
            return 0
        info = ff.ffmpeg.stat()
        # Invalidate if sampling, scorer, FFmpeg build, source root or file changes.
        version = (1, 8, 480, 270, TRIM_HEAD_S, TRIM_TAIL_S,
                   os.path.normcase(str(root.resolve())), info.st_size, info.st_mtime_ns)
        directory.mkdir(parents=True, exist_ok=True)
        rows = cat.by_topics(sorted(topics)) if topics is not None else cat.all()
        def identity(r):
            key = (version, r.rel_path, r.size, r.mtime, r.duration, str(r.fps), r.width, r.height)
            return hashlib.sha256(json.dumps(key).encode()).hexdigest()
        def valid(v):
            return (all(isinstance(x, (float, int)) and math.isfinite(x) for x in v)
                    and 0 <= v[0] <= 100 and all(0 <= x <= 1 for x in v[1:]))
        with closing(sqlite3.connect(directory / "scores.sqlite", timeout=0.75)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS scores "
                       "(id TEXT PRIMARY KEY, score REAL, y REAL, u REAL, v REAL)")
            if publish:
                def records():
                    for r in rows:
                        values = r.tech_score, r.mean_luma, r.mean_u, r.mean_v
                        if valid(values):
                            yield identity(r), *values
                db.executemany("INSERT OR IGNORE INTO scores VALUES (?,?,?,?,?)", records())
            else:
                for r in rows:
                    if r.tech_score is not None:
                        continue
                    v = db.execute("SELECT score,y,u,v FROM scores WHERE id=?", (identity(r),)).fetchone()
                    if v and valid(v):
                        try:
                            st = (path_of(r.rel_path) if path_of else root / r.rel_path).stat()
                        except OSError:
                            continue
                        if (st.st_size, st.st_mtime) == (r.size, r.mtime):
                            r.tech_score, r.mean_luma, r.mean_u, r.mean_v = v
                            loaded.append(r)
    except (sqlite3.Error, ValueError, OSError):
        return 0  # Cache is optional. Score locally when unavailable, busy or corrupt.
    if loaded:
        cat.upsert_many(loaded)
    return len(loaded)


@dataclass(frozen=True)
class TechMetrics:
    sharpness: float
    noise: float
    mean_luma: float
    dark_clip: float
    bright_clip: float
    shake: float
    black_ratio: float
    mean_u: float
    mean_v: float


def sample_frames(ff: FFmpeg, path: Path, duration: float, n: int = 8,
                  size: tuple[int, int] = (480, 270)) -> np.ndarray:
    """Read the original eight seeks in time order, at most two simultaneously.

    PIANOFLOW_SCORE_WORKERS=1 keeps the legacy single-process decoder settings
    for a shared NAS under heavy load. No other clips are opened in parallel.
    """
    w, h = size
    lo = TRIM_HEAD_S
    hi = max(lo, duration - TRIM_TAIL_S)
    times = [lo + (hi - lo) * (i + 0.5) / n for i in range(n)]
    out = np.empty((n, h, w, 3), np.uint8)
    need = w * h * 3
    def read(t: float, threads: int = 0) -> np.ndarray:
        cmd = [str(ff.ffmpeg), "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{t:.3f}"]
        if threads:
            cmd += ["-threads", str(threads)]
        cmd += ["-i", str(path), "-frames:v", "1", "-vf", f"scale={w}:{h}",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
        try:
            r = subprocess.run(cmd, capture_output=True, creationflags=_NO_WINDOW, timeout=120)
        except (subprocess.TimeoutExpired, OSError) as e:
            raise FFmpegError(f"ffmpeg could not sample {path}: {e}") from e
        tail = "\n".join(r.stderr.decode("utf-8", "replace").splitlines()[-40:])
        if r.returncode != 0:
            raise FFmpegError(f"ffmpeg failed sampling {path}", tail)
        if len(r.stdout) < need:
            raise FFmpegError(f"short frame at t={t:.2f}s of {path}", tail)
        return np.frombuffer(r.stdout[:need], np.uint8).reshape(h, w, 3)

    cpus = os.process_cpu_count() or 1
    workers = os.environ.get("PIANOFLOW_SCORE_WORKERS", "2").strip()
    done = 0
    if n > 1 and cpus >= 4 and workers == "2":
        # map yields in submission order even when the second seek finishes first.
        # Dropping pending work on failure avoids competing with the fallback.
        threads = min(4, cpus // 2)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                for frame in pool.map(lambda t: read(t, threads), times):
                    out[done] = frame
                    done += 1
        except FFmpegError:
            # Some decoders or SMB servers reject parallel reads. Retry only the
            # uncommitted tail with the old command and propagate a repeat error.
            pass
    for i in range(done, n):
        out[i] = read(times[i])
    return out


def _box3(a: np.ndarray) -> np.ndarray:
    """3x3 mean over the interior (shape h-2, w-2)."""
    h, w = a.shape
    s = np.zeros((h - 2, w - 2), np.float32)
    for dy in range(3):
        for dx in range(3):
            s += a[dy:h - 2 + dy, dx:w - 2 + dx]
    return s / 9.0


def _frame_sharp_noise(y: np.ndarray) -> tuple[float, float | None]:
    """y: float32 luma 0..255. Returns (laplacian variance, median |noise| on flat area)."""
    c = y[1:-1, 1:-1]
    lap = 4 * c - y[:-2, 1:-1] - y[2:, 1:-1] - y[1:-1, :-2] - y[1:-1, 2:]
    sharp = float(lap.var())
    blur = _box3(y)                      # aligned with c
    gy = np.abs(blur[1:, :] - blur[:-1, :])[:, :-1]
    gx = np.abs(blur[:, 1:] - blur[:, :-1])[:-1, :]
    flat = (gx + gy) < 4.0
    resid = np.abs(c - blur)[:-1, :-1]
    if flat.sum() < 100:
        return sharp, None
    return sharp, float(np.median(resid[flat]))


def _small(y: np.ndarray, g: int = 8) -> np.ndarray:
    h, w = y.shape
    y = y[: h - h % g, : w - w % g]
    return y.reshape(g, y.shape[0] // g, g, y.shape[1] // g).mean(axis=(1, 3))


def measure(frames: np.ndarray) -> TechMetrics:
    rgb = frames.astype(np.float32) / 255.0
    luma = 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]
    sharps, noises, smalls = [], [], []
    for yl in luma:
        s, nz = _frame_sharp_noise(yl * 255.0)
        sharps.append(s)
        if nz is not None:
            noises.append(nz)
        smalls.append(_small(yl))
    shake = 0.0
    if len(smalls) > 1:
        shake = float(np.mean([np.abs(a - b).mean() for a, b in zip(smalls[:-1], smalls[1:])]))
    frame_means = luma.mean(axis=(1, 2))
    mr, mg, mb = (float(rgb[..., i].mean()) for i in range(3))
    y = 0.2126 * mr + 0.7152 * mg + 0.0722 * mb
    return TechMetrics(
        sharpness=float(np.mean(sharps)),
        noise=float(np.mean(noises)) if noises else 0.0,
        mean_luma=float(luma.mean()),
        dark_clip=float((luma < 0.03).mean()),
        bright_clip=float((luma > 0.97).mean()),
        shake=shake,
        black_ratio=float((frame_means < 0.05).mean()),
        mean_u=float((mb - y) / 1.8556 + 0.5),
        mean_v=float((mr - y) / 1.5748 + 0.5),
    )


def _ramp(x: float, lo: float, hi: float) -> float:
    return float(min(1.0, max(0.0, (x - lo) / (hi - lo))))


def tech_score(m: TechMetrics) -> float:
    s = 100.0
    s -= 35.0 * (1.0 - _ramp(np.log1p(m.sharpness), 0.0, np.log1p(60.0)))
    s -= 20.0 * _ramp(m.noise, 1.5, 7.5)
    s -= 15.0 * _ramp(m.dark_clip, 0.05, 0.6)
    s -= 20.0 * _ramp(m.bright_clip, 0.02, 0.4)
    s -= 15.0 * _ramp(m.shake, 0.03, 0.2)
    s -= 40.0 * m.black_ratio
    s = max(0.0, min(100.0, s))
    if m.black_ratio > 0.5:
        s = min(s, 10.0)
    return s


def score_catalog(ff: FFmpeg, catalog: Catalog, root: Path, log: Callable[[str], None],
                  topics: set[str] | None = None,
                  on_progress: Callable[[int, int], None] | None = None, *,
                  path_of: Callable[[str], Path] | None = None,
                  settings: Settings | None = None) -> int:
    """Score clips that have no tech score yet, reading a few frames of the original.

    topics: only clips of these topics (None = all). on_progress(i, n) is called before
    clip i of n is read."""
    todo = [r for r in catalog.needs_score() if topics is None or r.topic in topics]
    done = 0
    for i, rec in enumerate(todo, 1):
        if on_progress is not None:
            on_progress(i, len(todo))
        path = path_of(rec.rel_path) if path_of else Path(root) / rec.rel_path
        try:
            frames = sample_frames(ff, path, rec.duration)
            m = measure(frames)
        except Cancelled:
            raise
        except Exception as e:  # keep going; tech_score stays None so it is retried later
            log(f"Không chấm được: {rec.rel_path} ({e})")
            continue
        rec.tech_score = tech_score(m)
        rec.mean_luma, rec.mean_u, rec.mean_v = m.mean_luma, m.mean_u, m.mean_v
        if settings is not None:
            light_cache.remember(settings, rec, frames)
        catalog.upsert(rec)
        done += 1
    return done
