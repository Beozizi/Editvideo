"""Fetch step: copy the original files of one video from the NAS to this machine.

The render then reads only the local copies, so a slow or dropped share cannot spoil it and
footage that repeats over several rounds is transferred once. The NAS is only read.
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .ffmpeg import Cancelled
from .sources import PART_SUFFIX, local_name

MARGIN_BYTES = 10 * 10**9   # kept free on the drive of the local copies
_MISSING_SHOWN = 5


class FetchError(RuntimeError):
    """User-facing (Vietnamese) reason why the originals could not be fetched."""


@dataclass(frozen=True)
class FetchJob:
    src: Path
    dst: Path
    size: int | None   # size the catalog recorded at scan time; None when unknown


@dataclass
class FetchStats:
    copied: int = 0
    reused: int = 0
    bytes_copied: int = 0


def jobs(plan, cache: Path, nas_of: Callable[[object], Path],
         sizes: dict[str, int]) -> list[FetchJob]:
    """One job per distinct clip of the timeline, in timeline order."""
    out: list[FetchJob] = []
    seen: set[str] = set()
    for it in plan.items:
        if it.clip_id in seen:
            continue
        seen.add(it.clip_id)
        out.append(FetchJob(Path(nas_of(it)), Path(cache) / local_name(it), sizes.get(it.clip_id)))
    return out


def _drive(path: Path) -> str:
    return os.path.splitdrive(os.path.abspath(path))[0].lower()


def _existing(path: Path) -> Path:
    p = Path(os.path.abspath(path))
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


def _gb(n: float) -> str:
    return f"{n / 1e9:.1f}"


def _eta(seconds: float) -> str:
    m = max(1, round(seconds / 60))
    return f"{m} phút" if m < 60 else f"{m // 60} giờ {m % 60:02d} phút"


def _unlink(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


def _source_sizes(job_list: list[FetchJob]) -> list[int]:
    """Size of every source on the NAS; raises FetchError when one cannot be used."""
    sizes: list[int] = []
    missing: list[Path] = []
    for j in job_list:
        try:
            st = j.src.stat()
            if not j.src.is_file():
                raise OSError("not a file")
            sizes.append(st.st_size)
        except OSError:
            missing.append(j.src)
            sizes.append(0)
    if missing and len(missing) == len(job_list):
        raise FetchError(
            f"Không truy cập được thư mục footage trên NAS: {missing[0].parent}. Kiểm tra ổ "
            "mạng và ô “Thư mục footage trên NAS” trong phần Cài đặt, rồi bấm dựng lại.")
    if missing:
        shown = "; ".join(str(p) for p in missing[:_MISSING_SHOWN])
        more = f" (và {len(missing) - _MISSING_SHOWN} file khác)" if len(missing) > _MISSING_SHOWN else ""
        raise FetchError(f"Không thấy {len(missing)} file gốc trên NAS: {shown}{more}. Hãy lập "
                         "lại timeline (app sẽ quét lại thư mục đó).")
    changed = [j.src for j, n in zip(job_list, sizes) if j.size is not None and j.size != n]
    if changed:
        shown = "; ".join(str(p) for p in changed[:_MISSING_SHOWN])
        raise FetchError(f"{len(changed)} file gốc trên NAS đã thay đổi so với danh mục: {shown}. "
                         "Hãy lập lại timeline (app sẽ quét lại thư mục đó).")
    return sizes


def _have(dst: Path, size: int) -> bool:
    try:
        return dst.is_file() and dst.stat().st_size == size
    except OSError:
        return False


def fetch(job_list: list[FetchJob], *, reserve: dict[Path, int] | None = None,
          on_progress: Callable[[float, str], None] | None = None,
          cancel: threading.Event | None = None, copy_chunk: int = 8 * 2**20,
          progress_every_s: float = 1.0) -> FetchStats:
    """Copy the sources that are not on this machine yet.

    reserve: bytes other steps still need in a folder (the output video); counted when
    that folder is on the drive of the local copies. Everything is checked before the
    first byte is copied. A copy is written to a ``.part`` name and renamed when complete,
    and a file is taken as present only when its size equals the source's.
    """
    stats = FetchStats()
    if not job_list:
        return stats
    report = on_progress or (lambda f, m: None)
    sizes = _source_sizes(job_list)
    todo = [(j, n) for j, n in zip(job_list, sizes) if not _have(j.dst, n)]
    stats.reused = len(job_list) - len(todo)
    total = sum(n for _, n in todo)
    if not todo:
        return stats

    cache = job_list[0].dst.parent
    need = total + MARGIN_BYTES + sum(
        n for folder, n in (reserve or {}).items() if _drive(folder) == _drive(cache))
    try:
        free = shutil.disk_usage(_existing(cache)).free
    except OSError as e:
        raise FetchError(f"Không kiểm tra được dung lượng ổ chứa nguồn tạm ({cache}): {e}") from e
    if free < need:
        raise FetchError(
            f"Không đủ dung lượng trên ổ chứa nguồn tạm ({cache}): cần {_gb(need)} GB (nguồn "
            f"còn phải chép {_gb(total)} GB, cộng chỗ cho video xuất và dự phòng), còn "
            f"{_gb(free)} GB. Dọn ổ hoặc đổi “Thư mục chứa nguồn tạm” trong phần Cài đặt.")
    # the output video on another drive: refuse now, not after a long copy
    for folder, n in (reserve or {}).items():
        if _drive(folder) == _drive(cache):
            continue
        try:
            there = shutil.disk_usage(_existing(folder)).free
        except OSError:
            continue  # the render checks its own folder again
        if there < n:
            raise FetchError(
                f"Không đủ dung lượng trên ổ xuất video ({folder}): cần {_gb(n)} GB, còn "
                f"{_gb(there)} GB. Dọn ổ hoặc đổi “Thư mục xuất video” trong phần Cài đặt.")
    try:
        cache.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise FetchError(f"Không tạo được thư mục chứa nguồn tạm {cache}: {e}") from e

    done = 0
    t0 = last = time.monotonic()

    def tell(force: bool = False) -> None:
        nonlocal last
        now = time.monotonic()
        if not force and now - last < progress_every_s:
            return
        last = now
        speed = done / max(now - t0, 1e-6)
        left = _eta((total - done) / speed) if speed > 0 and done < total else "0 phút"
        report(done / total if total else 1.0,
               f"Đang tải nguồn {_gb(done)}/{_gb(total)} GB ({speed / 1e6:.0f} MB/s, còn khoảng {left})")

    for job, size in todo:
        part = job.dst.with_name(job.dst.name + PART_SUFFIX)
        try:
            with open(job.src, "rb", buffering=0) as fin, open(part, "wb", buffering=0) as fout:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    buf = fin.read(copy_chunk)
                    if not buf:
                        break
                    fout.write(buf)
                    done += len(buf)
                    stats.bytes_copied += len(buf)
                    tell()
            if part.stat().st_size != size:
                raise OSError("file chép về không đủ kích thước")
            os.replace(part, job.dst)
        except Cancelled:
            _unlink(part)
            raise
        except OSError as e:
            _unlink(part)
            raise FetchError(f"Mất kết nối tới NAS hoặc lỗi đĩa khi chép {job.src} ({e}). Các "
                             "file đã chép xong được giữ lại; bấm dựng lại để chép tiếp.") from e
        stats.copied += 1
    tell(force=True)
    return stats
