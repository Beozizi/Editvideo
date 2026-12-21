"""Fetch step: copy the original files of one video from the NAS to this machine.

The render then reads only the local copies, so a slow or dropped share cannot spoil it and
footage that repeats over several rounds is transferred once. The NAS is only read.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

from .ffmpeg import Cancelled
from .sources import PART_SUFFIX, local_name, receipt_path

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


def _source_stats(job_list: list[FetchJob], cancel: threading.Event | None) -> list[os.stat_result]:
    """One NAS stat per source for both the preflight and the cache check."""
    records: list[os.stat_result] = []
    missing: list[Path] = []
    for j in job_list:
        _check_cancel(cancel)
        try:
            st = j.src.stat()
            if not stat.S_ISREG(st.st_mode):
                raise OSError("not a file")
            records.append(st)
        except OSError:
            missing.append(j.src)
    if missing and len(missing) == len(job_list):
        raise FetchError(
            f"Không truy cập được thư mục footage trên NAS: {missing[0].parent}. Kiểm tra ổ "
            "mạng và ô “Thư mục footage trên NAS” trong phần Cài đặt, rồi bấm dựng lại.")
    if missing:
        shown = "; ".join(str(p) for p in missing[:_MISSING_SHOWN])
        more = f" (và {len(missing) - _MISSING_SHOWN} file khác)" if len(missing) > _MISSING_SHOWN else ""
        raise FetchError(f"Không thấy {len(missing)} file gốc trên NAS: {shown}{more}. Hãy lập "
                         "lại timeline (app sẽ quét lại thư mục đó).")
    changed = [j.src for j, s in zip(job_list, records) if j.size is not None and j.size != s.st_size]
    if changed:
        shown = "; ".join(str(p) for p in changed[:_MISSING_SHOWN])
        raise FetchError(f"{len(changed)} file gốc trên NAS đã thay đổi so với danh mục: {shown}. "
                         "Hãy lập lại timeline (app sẽ quét lại thư mục đó).")
    return records


def _stamp(s: os.stat_result) -> list[int]:
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns]


def _receipt(job: FetchJob, source: os.stat_result, local: os.stat_result) -> dict:
    return {"path": os.path.abspath(job.src), "source": _stamp(source), "local": _stamp(local)}


def _have(job: FetchJob, source: os.stat_result) -> bool:
    """Never infer that a legacy cache file is current simply from its length."""
    try:
        local = job.dst.lstat()
        if not stat.S_ISREG(local.st_mode) or local.st_size != source.st_size:
            return False
        marker = receipt_path(job.dst)
        with marker.open("rb") as f:
            raw = f.read(8193)
        return len(raw) <= 8192 and json.loads(raw) == _receipt(job, source, local)
    except (OSError, ValueError, RecursionError):
        return False


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def _write_all(fout: BinaryIO, data: memoryview) -> None:
    # The unbuffered file API permits a short successful write.
    while data:
        n = fout.write(data)
        if not n:
            raise OSError("Không ghi đủ dữ liệu vào ổ đĩa.")
        data = data[n:]


def _stream(fin: BinaryIO, fout: BinaryIO, size: int, chunk: int, advance: Callable[[int], None],
            cancel: threading.Event | None) -> None:
    """One reader, one writer, at most two chunks. No extra connections to the NAS."""
    _check_cancel(cancel)
    if size <= chunk or os.environ.get("PIANOFLOW_FETCH_READAHEAD", "1") == "0":
        while True:
            _check_cancel(cancel)
            data = fin.read(chunk)
            if not data:
                return
            _write_all(fout, memoryview(data))
            advance(len(data))

    # Keep the next network read in flight while writing the current block.
    # Join the reader before leaving this function, also on error/cancellation.
    current, other = memoryview(bytearray(chunk)), memoryview(bytearray(chunk))
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="hm-read") as reader:
        n = fin.readinto(current)
        while n:
            _check_cancel(cancel)
            pending = reader.submit(fin.readinto, other)
            _write_all(fout, current[:n])
            advance(n)
            _check_cancel(cancel)
            n = pending.result()
            current, other = other, current


@contextmanager
def _temporary(cache: Path) -> Iterator[Path]:
    with tempfile.NamedTemporaryFile(dir=cache, prefix=".hm-", suffix=PART_SUFFIX, delete=False) as f:
        part = Path(f.name)
    try:
        yield part
    finally:
        _unlink(part)


def _copy(job: FetchJob, source: os.stat_result, chunk: int, advance: Callable[[int], None],
          cancel: threading.Event | None) -> None:
    with _temporary(job.dst.parent) as part:
        with open(job.src, "rb", buffering=0) as fin, open(part, "wb", buffering=0) as fout:
            _stream(fin, fout, source.st_size, chunk, advance, cancel)
        _check_cancel(cancel)
        local = part.stat()
        if local.st_size != source.st_size:
            raise OSError("file chép về không đủ kích thước")
        if _stamp(job.src.stat()) != _stamp(source):
            raise FetchError(f"File gốc thay đổi trong lúc chép: {job.src}. Hãy lập lại timeline.")
        os.replace(part, job.dst)
    marker = receipt_path(job.dst)
    with _temporary(marker.parent) as meta:
        meta.write_text(json.dumps(_receipt(job, source, local)), encoding="utf-8")
        os.replace(meta, marker)
    # This legacy scratch name is reserved by sources.remove_cache for this clip.
    _unlink(job.dst.with_name(job.dst.name + PART_SUFFIX))


def fetch(job_list: list[FetchJob], *, reserve: dict[Path, int] | None = None,
          on_progress: Callable[[float, str], None] | None = None,
          cancel: threading.Event | None = None, copy_chunk: int = 8 * 2**20,
          progress_every_s: float = 1.0) -> FetchStats:
    """Copy the sources that are not on this machine yet.

    reserve: bytes other steps still need in a folder (the output video); counted when
    that folder is on the drive of the local copies. Everything is checked before the
    first byte is copied. A copy is written to a ``.part`` name and renamed when complete,
    and reuse requires matching source and destination metadata.
    """
    stats = FetchStats()
    if not job_list:
        return stats
    report = on_progress or (lambda f, m: None)
    if copy_chunk <= 0:
        raise ValueError("copy_chunk must be positive")
    records = _source_stats(job_list, cancel)
    todo = [(j, s) for j, s in zip(job_list, records) if not _have(j, s)]
    stats.reused = len(job_list) - len(todo)
    total = sum(s.st_size for _, s in todo)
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
        receipt_path(job_list[0].dst).parent.mkdir(exist_ok=True)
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
        report(min(1.0, done / total) if total else 1.0,
               f"Đang tải nguồn {_gb(done)}/{_gb(total)} GB ({speed / 1e6:.0f} MB/s, còn khoảng {left})")

    def advance(n: int) -> None:
        nonlocal done
        done += n
        stats.bytes_copied += n
        tell()

    for job, source in todo:
        _check_cancel(cancel)
        try:
            _copy(job, source, copy_chunk, advance, cancel)
        except OSError as e:
            raise FetchError(f"Mất kết nối tới NAS hoặc lỗi đĩa khi chép {job.src} ({e}). Các "
                             "file đã chép xong được giữ lại; bấm dựng lại để chép tiếp.") from e
        stats.copied += 1
    tell(force=True)
    return stats
