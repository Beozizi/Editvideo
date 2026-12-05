"""Technical clip scoring: sampled frames -> sharpness/noise/exposure/shake -> 0..100."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from .catalog import Catalog
from .ffmpeg import FFmpeg, FFmpegError
from .spec import TRIM_HEAD_S, TRIM_TAIL_S

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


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
    w, h = size
    lo = TRIM_HEAD_S
    hi = max(lo, duration - TRIM_TAIL_S)
    times = [lo + (hi - lo) * (i + 0.5) / n for i in range(n)]
    out = np.empty((n, h, w, 3), np.uint8)
    need = w * h * 3
    for i, t in enumerate(times):
        cmd = [str(ff.ffmpeg), "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{t:.3f}",
               "-i", str(path), "-frames:v", "1", "-vf", f"scale={w}:{h}",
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
        out[i] = np.frombuffer(r.stdout[:need], np.uint8).reshape(h, w, 3)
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


def score_catalog(ff: FFmpeg, catalog: Catalog, root: Path,
                  log: Callable[[str], None], clone_root: Path | None = None,
                  from_source: bool = False) -> int:
    """Score clips that have no tech score yet, reading their clone.

    Clips without a clone are skipped (they are not plannable anyway) unless from_source,
    which reads the original from the NAS library instead."""
    done = 0
    for rec in catalog.needs_score():
        if rec.clone_rel and clone_root is not None:
            path = Path(clone_root) / rec.clone_rel
        elif from_source:
            path = Path(root) / rec.rel_path
        else:
            continue
        try:
            m = measure(sample_frames(ff, path, rec.duration))
        except Exception as e:  # keep going; tech_score stays None so it is retried later
            log(f"Không chấm được: {rec.rel_path} ({e})")
            continue
        rec.tech_score = tech_score(m)
        rec.mean_luma, rec.mean_u, rec.mean_v = m.mean_luma, m.mean_u, m.mean_v
        catalog.upsert(rec)
        done += 1
    return done
