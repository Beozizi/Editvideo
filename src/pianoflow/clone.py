"""Clone builder: heavy NAS source -> light HEVC Main10 clone, gentle on the shared NAS."""
from __future__ import annotations

import errno
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Callable

from .catalog import Catalog, ClipRecord
from .config import Settings
from .ffmpeg import Cancelled, FFmpeg, FFmpegError, ProbeInfo
from .spec import (CLONE_BUFSIZE, CLONE_CQ, CLONE_MAXRATE, CLONE_MIN_PSNR, NIGHT_END_H,
                   NIGHT_START_H)

_GPU_DECODE_CODECS = {"h264", "hevc"}
_EXCERPT_S = 1.0
_PSNR_Y = re.compile(r"PSNR y:(inf|[0-9.]+)")


class CloneQualityError(RuntimeError):
    pass


@dataclass
class CloneResult:
    psnr: float
    seconds: float


@dataclass
class CloneStats:
    added: int = 0
    failed: int = 0
    skipped_outside_window: int = 0
    aborted: str | None = None  # Vietnamese reason when the batch was stopped early


MAX_CONSECUTIVE_FAILURES = 5
MIN_FREE_BYTES = 2 * 10**9  # free space needed on clone_root before each file


def clone_rel_for(rel_path: str) -> str:
    return Path(rel_path.replace("\\", "/")).as_posix() + ".mp4"


def _colorspace_for(primaries: str | None) -> str | None:
    if primaries == "bt709":
        return "bt709"
    if primaries == "bt2020":
        return "bt2020nc"
    return None


def clone_args(src: Path, dst: Path, info: ProbeInfo, *, gpu_decode: bool | None = None,
               cq: int | None = None) -> list[str]:
    if gpu_decode is None:
        gpu_decode = info.codec in _GPU_DECODE_CODECS
    args: list[str] = []
    if gpu_decode:
        args += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    args += ["-i", str(src), "-map", "0:v:0", "-an"]
    if gpu_decode:
        args += ["-vf", "scale_cuda=format=p010le"]
    else:
        args += ["-pix_fmt", "p010le"]
    fps = float(info.fps) if info.fps else 30.0
    args += ["-c:v", "hevc_nvenc", "-preset", "p5", "-profile:v", "main10",
             "-rc", "vbr", "-cq", str(cq if cq is not None else CLONE_CQ), "-b:v", "0",
             "-maxrate", CLONE_MAXRATE, "-bufsize", CLONE_BUFSIZE,
             "-g", str(max(1, round(2 * fps))), "-fps_mode", "passthrough"]
    if info.primaries:
        args += ["-color_primaries", info.primaries]
    if info.transfer:
        args += ["-color_trc", info.transfer]
    args += ["-color_range", "pc" if info.pix_fmt.startswith("yuvj") else "tv"]
    cs = _colorspace_for(info.primaries)
    if cs:
        args += ["-colorspace", cs]
    args += ["-tag:v", "hvc1", "-movflags", "+faststart", "-f", "mp4", str(dst)]
    return args


def _excerpt_starts(duration: float) -> list[float]:
    if duration < 3.0:
        return [0.0]
    return [max(0.0, min(duration * f, duration - _EXCERPT_S - 0.05)) for f in (0.1, 0.5, 0.9)]


def _measure_psnr(ff: FFmpeg, src: Path, clone: Path, duration: float,
                  cancel: threading.Event | None, fps: float = 30.0) -> float:
    """Worst luma PSNR over up to three one-second excerpts, frame-exactly aligned.

    Both files keep their own timestamps (-copyts) and are trimmed in the filter graph to
    the same window, whose edges sit half a frame away from any frame time. Seeking each
    input on its own instead let one of them start or end a frame later: the pairs were
    then off by a frame and good clones measured 18-36 dB instead of ~44 (15 of 48 real
    clips were rejected that way).
    """
    fps = fps if fps and fps > 0 else 30.0
    frames = max(1, round(_EXCERPT_S * fps))
    worst = float("inf")
    for start in _excerpt_starts(duration):
        first = round(start * fps)
        t0 = max(0.0, (first - 0.5) / fps)
        t1 = (first + frames - 0.5) / fps
        window = f"trim=start={t0:.6f}:end={t1:.6f},format=yuv420p10le"
        seek = ["-ss", f"{max(0.0, t0 - 0.25):.4f}", "-t", f"{t1 - t0 + 0.75:.4f}"]
        stderr = ff.run(
            ["-copyts", *seek, "-i", str(src), *seek, "-i", str(clone),
             "-filter_complex", f"[0:v]{window}[a];[1:v]{window}[b];[a][b]psnr",
             "-f", "null", "-"],
            cancel=cancel)
        m = _PSNR_Y.search(stderr)
        if not m:
            raise CloneQualityError("Không đo được PSNR")
        worst = min(worst, float(m.group(1)) if m.group(1) != "inf" else float("inf"))
    return worst


def _unlink(p: Path) -> None:
    try:
        p.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


_HW_FAIL = re.compile(r"cuda|cuvid|nvdec|hwaccel|decoder surfaces|not supported|"
                      r"impossible to convert|hardware", re.I)


def _is_hw_failure(e: FFmpegError) -> bool:
    return bool(_HW_FAIL.search(e.stderr_tail or ""))


def build_clone(ff: FFmpeg, src: Path, dst: Path, info: ProbeInfo,
                cancel: threading.Event | None = None) -> CloneResult:
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_suffix(".part.mp4")
    t0 = time.monotonic()
    try:
        try:
            ff.run(clone_args(src, part, info), duration_s=info.duration, cancel=cancel)
        except FFmpegError as e:
            if info.codec not in _GPU_DECODE_CODECS or not _is_hw_failure(e):
                raise
            # some GPUs/profiles cannot hw-decode (e.g. 10-bit H.264): retry with CPU decode
            _unlink(part)
            ff.run(clone_args(src, part, info, gpu_decode=False),
                   duration_s=info.duration, cancel=cancel)
        psnr = _measure_psnr(ff, src, part, info.duration, cancel,
                             fps=float(info.fps) if info.fps else 30.0)
        if psnr < CLONE_MIN_PSNR:
            raise CloneQualityError(f"PSNR {psnr:.1f} dB < {CLONE_MIN_PSNR:.0f} dB")
        os.replace(part, dst)
    except BaseException:
        _unlink(part)
        raise
    return CloneResult(psnr=psnr, seconds=time.monotonic() - t0)


def in_night_window(now: datetime) -> bool:
    h = now.hour
    return h >= NIGHT_START_H or h < NIGHT_END_H


class ReadThrottle:
    """Keeps the average NAS read rate at or below limit_mbps (megabytes/s, 1 MB = 1e6 B)."""

    def __init__(self, limit_mbps: float, sleep: Callable[[float], None] = time.sleep):
        self.limit_bps = max(limit_mbps, 1e-9) * 1_000_000
        self._sleep = sleep

    def after_file(self, nbytes: int, elapsed_s: float) -> None:
        wait = nbytes / self.limit_bps - elapsed_s
        if wait > 0:
            self._sleep(wait)


def _topic_order(recs: list[ClipRecord]) -> list[ClipRecord]:
    totals: dict[str, int] = {}
    for r in recs:
        totals[r.topic] = totals.get(r.topic, 0) + r.size
    return sorted(recs, key=lambda r: (-totals[r.topic], r.topic, r.rel_path))


def _reachable(path: Path) -> bool:
    try:
        return Path(path).is_dir()
    except OSError:
        return False


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


_DISK_FULL = re.compile(r"No space left on device|not enough space on the disk|"
                        r"disk is full|ENOSPC", re.I)


def _is_disk_full(e: BaseException) -> bool:
    if isinstance(e, OSError) and (e.errno == errno.ENOSPC
                                   or getattr(e, "winerror", None) in (39, 112)):
        return True
    text = f"{e} {getattr(e, 'stderr_tail', '') or ''}"
    return bool(_DISK_FULL.search(text))


def _batch_problem(settings: Settings) -> str | None:
    """A reason (Vietnamese) why no clone can succeed right now, else None."""
    lib, dst = Path(settings.library_root), Path(settings.clone_root)
    if not _reachable(lib):
        return f"Không truy cập được thư viện footage (NAS): {lib}"
    try:
        dst.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    if not _reachable(dst):
        return f"Không truy cập được thư mục clone: {dst}"
    return None


def _low_space(settings: Settings) -> str | None:
    try:
        free = _free_bytes(Path(settings.clone_root))
    except OSError as e:
        return f"Không kiểm tra được dung lượng thư mục clone ({e})"
    if free < MIN_FREE_BYTES:
        return (f"Ổ chứa thư mục clone sắp đầy: còn {free / 1e9:.1f} GB, cần ít nhất "
                f"{MIN_FREE_BYTES / 1e9:.0f} GB")
    return None


def clone_all(ff: FFmpeg, settings: Settings, catalog: Catalog, *, night_only: bool,
              limit: int | None, log: Callable[[str], None],
              cancel: threading.Event | None = None,
              topics: set[str] | None = None) -> CloneStats:
    """Clone every clip that still needs it (topics: only clips of these folders).

    A failure is only recorded on the clip (clone_failed, skipped by later runs) when it
    looks specific to that file. The batch is aborted and nothing is marked when the NAS
    or the clone folder is unreachable, the disk is full, free space is below 2 GB, or
    MAX_CONSECUTIVE_FAILURES clips fail in a row (a systemic problem, not broken files).
    """
    stats = CloneStats()
    todo = _topic_order([r for r in catalog.needs_clone()
                         if topics is None or r.topic in topics])
    throttle = ReadThrottle(settings.nas_read_limit_mbps)

    def abort(reason: str) -> CloneStats:
        pending.clear()  # a systemic stop: the failures just before it are not the clips' fault
        stats.aborted = reason
        log(f"DỪNG CLONE: {reason}. Không đánh dấu lỗi clip nào; sửa sự cố rồi chạy lại "
            "lệnh clone.")
        return stats

    pending: list[tuple[ClipRecord, str]] = []  # failures not yet recorded (maybe systemic)
    if todo:
        problem = _batch_problem(settings)
        if problem:
            return abort(problem)

    def flush() -> None:
        for r, m in pending:
            catalog.upsert(replace(r, clone_failed=m))
            stats.failed += 1
        pending.clear()

    done = 0
    for i, rec in enumerate(todo):
        if cancel is not None and cancel.is_set():
            log("Đã hủy clone.")
            break
        if limit is not None and done >= limit:
            break
        if night_only and not in_night_window(datetime.now()):
            stats.skipped_outside_window = len(todo) - i
            log(f"Ngoài khung giờ đêm, dừng clone ({stats.skipped_outside_window} clip còn lại).")
            break
        space = _low_space(settings)
        if space:
            return abort(space)
        done += 1
        src = Path(settings.library_root) / rec.rel_path
        clone_rel = clone_rel_for(rec.rel_path)
        dst = Path(settings.clone_root) / clone_rel
        t0 = time.monotonic()
        try:
            info = ff.probe(src)
            res = build_clone(ff, src, dst, info, cancel)
        except Cancelled:
            log("Đã hủy clone.")
            break
        except Exception as e:  # one broken file must not stop the batch
            if _is_disk_full(e):
                return abort("Ổ đĩa đầy (hết dung lượng khi ghi file clone)")
            problem = _batch_problem(settings)
            if problem:
                return abort(problem)
            detail = getattr(e, "stderr_tail", "") or ""
            msg = f"Lỗi clone: {e}" + (f" | {detail.strip().splitlines()[-1]}" if detail.strip() else "")
            pending.append((rec, msg))
            log(f"{msg} ({rec.rel_path})")
            if len(pending) >= MAX_CONSECUTIVE_FAILURES:
                return abort(f"{MAX_CONSECUTIVE_FAILURES} clip liên tiếp bị lỗi — có thể NAS, "
                             "GPU hoặc ffmpeg đang gặp sự cố chung")
            throttle.after_file(rec.size, time.monotonic() - t0)
            continue
        flush()  # a success in between: the earlier failures were specific to those files
        catalog.upsert(replace(rec, clone_rel=clone_rel, clone_failed=None))
        stats.added += 1
        log(f"Đã clone {rec.rel_path} (PSNR {res.psnr:.1f} dB, {res.seconds:.0f}s)")
        throttle.after_file(rec.size, time.monotonic() - t0)
    flush()
    return stats
