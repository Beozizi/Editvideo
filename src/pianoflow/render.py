"""Segmented GPU render: plan -> per-segment HEVC Main10 4K files -> concat + audio mux.

Each segment is one ffmpeg run: one ``-ss/-t`` input per piece, every frame passes a
per-piece colour filter (libplacebo on the Vulkan path), consecutive pieces are joined
with a 1 s ``xfade`` dissolve. Segments end in the middle of a clip body (never inside a
dissolve), so the joins between segments are invisible and ``-c copy`` concat is exact.
Finished segments survive a crash/cancel and are reused on the next run (resume).
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable, Literal

from .ffmpeg import FFmpeg, FFmpegError
from .planner import Plan, PlanItem, timeline_length
from .spec import (
    CLONE_BITRATE,
    DISSOLVE_S,
    OUT_BITRATE,
    OUT_HEIGHT,
    OUT_MAXRATE,
    OUT_WIDTH,
    READ_WARN_MBPS,
    SEGMENT_TARGET_S,
)

log = logging.getLogger(__name__)

Backend = Literal["vulkan", "cuda_cpu"]

# Every input of a segment holds its own hardware decoder (+ surface pool) for the whole
# ffmpeg run. Measured on RTX 5060 8 GB, 4K HEVC Main10, -threads 1: ~0.65 GB VRAM per
# input; 35 inputs (a 600 s segment) fail with VK_ERROR_OUT_OF_DEVICE_MEMORY. Cap the
# pieces per segment so a segment needs ~3.5 GB on top of the desktop.
MAX_PIECES_PER_SEGMENT = 4
# Extra source time read past each piece's end: xfade discards input-0 frames after the
# dissolve, and the output is capped with -frames:v, so a small surplus is harmless while
# a deficit of one frame would shorten the segment. Clones keep TRIM_TAIL_S behind src_out.
INPUT_MARGIN_FRAMES = 3
CONCAT_PROGRESS_SHARE = 0.03
OUTPUT_OVERHEAD = 1.05
DISK_FACTOR = 2.2  # segments + final file side by side
RENDER_VERSION = 3  # v3: R17 white-balance sign, R19 no cuda_cpu normalisation; bump when segment encoding changes so stale segments are not reused

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_EPS = 1e-6


class RenderError(RuntimeError):
    pass


@dataclass
class SegPiece:
    item_index: int
    clone_path: Path
    src_in: float
    src_out: float
    dissolve_in: bool


@dataclass
class Segment:
    index: int
    pieces: list[SegPiece]
    duration_s: float


# ------------------------------------------------------------------------ helpers

def _rate(s: str) -> float:
    s = s.strip().upper()
    mult = {"K": 1e3, "M": 1e6, "G": 1e9}.get(s[-1:], 1.0)
    return float(s[:-1]) * mult if s[-1:] in "KMG" else float(s)


def _frac_str(f: Fraction) -> str:
    return f"{f.numerator}/{f.denominator}"


def _num(x: float) -> str:
    return f"{x:.6g}"


def _opt_escape(v: str) -> str:
    """Escape a value for the filter-option level (key=value:key=value)."""
    return "".join("\\" + c if c in "\\':" else c for c in v)


def _graph_escape(v: str) -> str:
    """Escape for the filtergraph level (applied on top of the option level)."""
    return "".join("\\" + c if c in "\\'[],;" else c for c in v)


def filter_path(p: Path) -> str:
    """A file path usable as a filter option value inside a -filter_complex graph."""
    return _graph_escape(_opt_escape(str(Path(p).resolve()).replace("\\", "/")))


def _piece_len(p: SegPiece) -> float:
    return p.src_out - p.src_in


def shown_start_frame(start_s: float, fps: Fraction) -> int:
    """Output frame where an item that starts (dissolves in) at timeline time start_s is
    first shown: xfade rounds its offset to the nearest frame."""
    return round(start_s * fps)


# Seek this much before the wanted source frame so -ss keeps exactly that frame.
_SEEK_EPS = Fraction(1, 10_000)


def _first_frame_time(item: PlanItem) -> Fraction:
    """Source time of the first frame decoded after -ss src_in (frames sit at k / src_fps)."""
    sf = Fraction(item.src_fps) if item.src_fps else None
    if not sf:
        return Fraction(item.src_in)
    return Fraction(math.ceil(Fraction(item.src_in) * sf - Fraction(1, 10**6))) / sf


def phase_step(src_fps: Fraction, fps: Fraction) -> int:
    """Output frames between instants where the source and output frame grids coincide.
    A segment join inside a frame-mixed clip is exact only at such an instant."""
    if not src_fps or not _needs_mixer(src_fps, fps):
        return 1
    return (Fraction(src_fps) / Fraction(fps)).denominator


def align_cut(cand: int, lo: int, hi: int, shown_f: int, step: int) -> int:
    """Nearest frame in [lo, hi] with (frame - shown_f) % step == 0 (prefer later);
    cand unchanged when there is none (the join then has a sub-frame phase error)."""
    if step <= 1:
        return cand
    up = cand + (-(cand - shown_f)) % step
    down = up - step if up != cand else cand
    for c in sorted({up, down}, key=lambda c: (abs(c - cand), -c)):
        if lo <= c <= hi:
            return c
    return cand


def continuation_in(item: PlanItem, start_s: float, cut_f: int, fps: Fraction) -> float:
    """Source time to seek to when the item is continued from output frame cut_f (a
    segment join). The uncut render shows the item's first decoded frame at the frame
    where xfade first showed it, then advances 1/fps per output frame; the continuation
    keeps that mapping, so the join is frame-exact (and phase-exact for mixed fps when
    the cut is aligned with phase_step)."""
    n = cut_f - shown_start_frame(start_s, fps)
    return float(_first_frame_time(item) + Fraction(n) / fps - _SEEK_EPS)


def continuation_len(item: PlanItem, start_s: float, cut_f: int, fps: Fraction) -> float:
    """Timeline time the item is still on screen after output frame cut_f (incl. its
    dissolve-out): a continued piece of this length keeps the next xfade offset exactly
    where the uncut render has it."""
    return float(Fraction(start_s) + Fraction(item.src_out - item.src_in) - Fraction(cut_f) / fps)


# ------------------------------------------------------------------------ splitting

def split_segments(plan: Plan, clone_root: Path, target_s: float = SEGMENT_TARGET_S,
                   max_pieces: int = MAX_PIECES_PER_SEGMENT) -> list[Segment]:
    """Cut the timeline into segments of >= target_s (or <= max_pieces inputs).

    A cut always lands on the output frame grid and inside a clip's non-dissolve body
    (>= DISSOLVE_S from both clip ends); the clip continues as the first piece of the
    next segment from the same source time, without a dissolve.
    """
    if max_pieces < 2:
        raise ValueError("max_pieces must be >= 2")
    items = plan.items
    if not items:
        return []
    fps = Fraction(plan.fps)
    D = DISSOLVE_S
    starts: list[float] = []
    t = 0.0
    for it in items:
        starts.append(t)
        t += (it.src_out - it.src_in) - D
    total = timeline_length(items)
    total_f = round(total * fps)
    target_f = math.ceil(Fraction(target_s) * fps - Fraction(1, 10**6))

    def body(j: int, after_f: int) -> tuple[int, int] | None:
        """Frames where item j may be cut: its non-dissolve body, after after_f, before the end."""
        s_ = starts[j]
        e_ = s_ + (items[j].src_out - items[j].src_in)
        lo = max(math.ceil((s_ + D) * fps - _EPS), after_f + 1)
        hi = min(math.floor((e_ - D) * fps + _EPS), total_f - 1)
        return (lo, hi) if lo <= hi else None

    segs: list[Segment] = []
    pieces: list[SegPiece] = []
    seg_start_f = 0
    i = 0
    piece_in = items[0].src_in
    dissolve = False
    while i < len(items):
        want_f = seg_start_f + target_f
        forced = len(pieces) + 1 >= max_pieces
        bd = body(i, seg_start_f)
        cand = None
        if bd is not None:
            if want_f <= bd[1]:
                cand = max(bd[0], want_f)
            elif forced:
                cand = max(bd[0], min(want_f, (bd[0] + bd[1]) // 2))
        if cand is None and forced:
            # This clip has no body to cut (shorter than 2 x DISSOLVE_S): cut an earlier
            # piece of the segment instead, so the piece cap always holds. Piece 0 of a
            # later segment is a continuation; cutting it again would make no progress.
            for k in range(len(pieces) - 1, 0 if segs else -1, -1):
                bk = body(pieces[k].item_index, seg_start_f)
                if bk is not None:
                    cand = max(bk[0], min(want_f, (bk[0] + bk[1]) // 2))
                    i = pieces[k].item_index
                    piece_in, dissolve = pieces[k].src_in, pieces[k].dissolve_in
                    pieces = pieces[:k]
                    break
            else:
                raise ValueError(f"Không chia được đoạn quanh clip {i + 1}: các clip quá ngắn "
                                 f"(cần dài hơn {2 * D:g} s) để giữ tối đa {max_pieces} clip/đoạn.")
        it = items[i]
        path = Path(clone_root) / it.clone_rel
        if cand is not None:
            lo_hi = body(i, seg_start_f)
            if lo_hi is not None:
                cand = align_cut(cand, lo_hi[0], lo_hi[1], shown_start_frame(starts[i], fps),
                                 phase_step(it.src_fps, fps))
            src_cut = continuation_in(it, starts[i], cand, fps)
            pieces.append(SegPiece(i, path, piece_in, src_cut, dissolve))
            segs.append(Segment(len(segs), pieces, float(Fraction(cand - seg_start_f) / fps)))
            pieces = []
            seg_start_f = cand
            piece_in = src_cut
            dissolve = False
            continue  # the same clip may be cut again
        # a continued item (piece 0 of a later segment): length = its remaining screen time
        cont = not dissolve and not pieces and seg_start_f > 0
        src_out = (piece_in + continuation_len(it, starts[i], seg_start_f, fps) if cont
                   else it.src_out)
        pieces.append(SegPiece(i, path, piece_in, src_out, dissolve))
        i += 1
        if i < len(items):
            piece_in = items[i].src_in
            dissolve = True
    segs.append(Segment(len(segs), pieces, total - float(seg_start_f / fps)))
    return segs


# ------------------------------------------------------------------------ colour tags

# Values zscale accepts for its *in options (ffprobe spells them the same way).
_Z_PRIMARIES = {"bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m", "film", "bt2020",
                "smpte428", "smpte431", "smpte432", "jedec-p22", "ebu3213"}
_Z_TRANSFER = {"bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m", "linear", "log100",
               "log316", "bt2020-10", "bt2020-12", "smpte2084", "iec61966-2-4",
               "iec61966-2-1", "arib-std-b67"}
_Z_MATRIX = {"bt709", "fcc", "bt470bg", "smpte170m", "smpte240m", "ycgco", "bt2020nc",
             "bt2020c", "chroma-derived-nc", "chroma-derived-c", "ictcp"}


@dataclass(frozen=True)
class ColorTags:
    """Input colour description for the CPU path; missing/unknown tags mean BT.709."""
    primaries: str = "bt709"
    transfer: str = "bt709"
    matrix: str = "bt709"

    @staticmethod
    def from_probe(primaries: str | None, transfer: str | None, matrix: str | None) -> ColorTags:
        return ColorTags(primaries if primaries in _Z_PRIMARIES else "bt709",
                         transfer if transfer in _Z_TRANSFER else "bt709",
                         matrix if matrix in _Z_MATRIX else "bt709")


def probe_color_tags(ff: FFmpeg, path: Path) -> ColorTags:
    try:
        r = subprocess.run(
            [str(ff.ffprobe), "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=color_primaries,color_transfer,color_space", "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=_NO_WINDOW, timeout=60,
        )
        st = (json.loads(r.stdout or "{}").get("streams") or [{}])[0]
    except (OSError, subprocess.TimeoutExpired, ValueError):
        st = {}
    return ColorTags.from_probe(st.get("color_primaries"), st.get("color_transfer"),
                                st.get("color_space"))


# ------------------------------------------------------------------------ filters

def _needs_mixer(src_fps: Fraction, fps: Fraction) -> bool:
    if not src_fps or src_fps == fps:
        return False
    return Fraction(src_fps) / Fraction(fps) != 2


# Ruling R20: never stretch. Centre-crop any non-16:9 source to 16:9 before scaling to
# 3840x2160 (a no-op for 16:9). Commas are escaped for the filtergraph level.
CROP_W_EXPR = r"min(iw\,ih*16/9)"
CROP_H_EXPR = r"min(ih\,iw*9/16)"


def piece_filter(piece: SegPiece, item: PlanItem, fps: Fraction, lut: Path | None,
                 backend: Backend, src_tags: ColorTags | None = None) -> str:
    """Per-piece colour/scale/fps chain. Input side trim is done with -ss/-t.

    src_tags (cuda_cpu only): the clone's colour tags; libplacebo reads them from the
    frames itself and treats untagged input as BT.709.
    """
    fps = Fraction(fps)
    if backend == "vulkan":
        temp = 6500.0 + float(item.norm_temperature_k)
        bright = float(item.norm_brightness)
        opts = [f"w={OUT_WIDTH}", f"h={OUT_HEIGHT}", f"crop_w={CROP_W_EXPR}",
                f"crop_h={CROP_H_EXPR}", f"fps={_frac_str(fps)}", "format=p010le",
                "colorspace=bt709", "color_primaries=bt709", "color_trc=bt709", "range=tv",
                f"brightness={_num(bright)}", f"temperature={_num(temp)}"]
        if _needs_mixer(item.src_fps, fps):
            opts.append("frame_mixer=mitchell_clamp")
        if lut is not None:
            opts += [f"lut={filter_path(lut)}", "lut_type=normalized"]
        return "libplacebo=" + ":".join(opts)
    if backend == "cuda_cpu":
        tags = src_tags or ColorTags()
        rate = (f"framerate=fps={_frac_str(fps)}" if _needs_mixer(item.src_fps, fps)
                else f"fps={_frac_str(fps)}")
        # crop works on CUDA frames (sets the frame crop; scale_cuda honours it, measured)
        chain = [f"crop=w={CROP_W_EXPR}:h={CROP_H_EXPR}",
                 f"scale_cuda=w={OUT_WIDTH}:h={OUT_HEIGHT}:format=p010le", "hwdownload",
                 "format=p010le",
                 # explicit input props: untagged clones would make zscale fail with
                 # "no path between colorspaces"; untagged = BT.709, P3 is gamut-mapped
                 f"zscale=primariesin={tags.primaries}:transferin={tags.transfer}"
                 f":matrixin={tags.matrix}:rangein=limited"
                 ":primaries=709:transfer=709:matrix=709:range=limited",
                 "format=yuv420p10le", rate,
                 f"settb={fps.denominator}/{fps.numerator}"]  # xfade needs equal timebases
        # Ruling R19: no per-clip normalisation on this fallback. ffmpeg's eq/colortemperature
        # do not match libplacebo (brightness +0.08 -> +68 vs +38 luma; colortemperature also
        # shifts luma), so norm_brightness / norm_temperature_k are ignored here.
        if lut is not None:
            chain.append(f"lut3d=file={filter_path(lut)}:interp=tetrahedral")
        chain.append("format=p010le")
        return ",".join(chain)
    raise ValueError(f"unknown backend {backend!r}")


def segment_args(seg: Segment, plan: Plan, lut: Path | None, backend: Backend,
                 out: Path, tags: dict[Path, ColorTags] | None = None,
                 encoder_args: list[str] | None = None) -> list[str]:
    """encoder_args replaces the whole encoder/rate-control block (e.g. near-lossless)."""
    fps = Fraction(plan.fps)
    margin = INPUT_MARGIN_FRAMES / float(fps)
    n_frames = round(seg.duration_s * fps)
    args: list[str] = []
    if backend == "vulkan":
        args += ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk"]
    else:
        args += ["-init_hw_device", "cuda=cu", "-filter_hw_device", "cu"]
    for p in seg.pieces:
        if backend == "vulkan":
            # -threads 1: one decode context per input keeps the surface pool small
            args += ["-threads", "1", "-hwaccel", "vulkan", "-hwaccel_output_format", "vulkan"]
        else:
            args += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        args += ["-ss", f"{p.src_in:.6f}", "-t", f"{_piece_len(p) + margin:.6f}",
                 "-i", str(p.clone_path)]

    xfade = "xfade_vulkan" if backend == "vulkan" else "xfade"
    parts: list[str] = []
    n = len(seg.pieces)
    for k, p in enumerate(seg.pieces):
        f = piece_filter(p, plan.items[p.item_index], fps, lut, backend,
                         (tags or {}).get(p.clone_path))
        if k + 1 < n and not seg.pieces[k + 1].dissolve_in:
            f += f",trim=duration={_piece_len(p):.6f}"  # hard cut: drop the input margin
        # zero-based pts: after -ss the first frame sits at ~+2 ms and libplacebo/fps would
        # emit a black (fill) frame for t=0 — a visible flash at every segment start.
        parts.append(f"[{k}:v]setpts=PTS-STARTPTS,{f}[p{k}]")
    cur = "p0"
    t_end = _piece_len(seg.pieces[0])
    for k in range(1, n):
        p = seg.pieces[k]
        nxt = f"x{k}"
        if p.dissolve_in:
            offset = max(0.0, t_end - DISSOLVE_S)
            parts.append(f"[{cur}][p{k}]{xfade}=transition=fade:duration={_num(DISSOLVE_S)}"
                         f":offset={offset:.6f}[{nxt}]")
            t_end = offset + _piece_len(p)
        else:
            parts.append(f"[{cur}][p{k}]concat=n=2:v=1:a=0[{nxt}]")
            t_end += _piece_len(p)
        cur = nxt
    if backend == "vulkan":
        out_label = cur
    else:
        parts.append(f"[{cur}]format=p010le,hwupload_cuda[vout]")
        out_label = "vout"
    args += ["-filter_complex", ";".join(parts), "-map", f"[{out_label}]", "-an",
             "-r", _frac_str(fps), "-frames:v", str(n_frames)]
    gop = str(round(2 * fps))
    if encoder_args is not None:
        args += list(encoder_args)
    elif backend == "vulkan":
        # hevc_vulkan has no -forced-idr; every segment starts with an IDR anyway.
        args += ["-c:v", "hevc_vulkan", "-rc_mode", "vbr", "-b:v", OUT_BITRATE,
                 "-maxrate", OUT_MAXRATE, "-profile:v", "main10", "-g", gop]
    else:
        args += ["-c:v", "hevc_nvenc", "-preset", "p5", "-rc", "vbr", "-b:v", OUT_BITRATE,
                 "-maxrate", OUT_MAXRATE, "-profile:v", "main10", "-g", gop,
                 "-forced-idr", "1"]
    args += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
             "-color_range", "tv", str(out)]
    return args


# ------------------------------------------------------------------------ backend / IO

def detect_backend(ff: FFmpeg, sample: Path) -> Backend:
    """1-second Vulkan test render (decode -> libplacebo -> xfade_vulkan -> hevc_vulkan)."""
    missing = [n for n, ok in (("libplacebo", ff.has_filter("libplacebo")),
                               ("xfade_vulkan", ff.has_filter("xfade_vulkan")),
                               ("hevc_vulkan", ff.has_encoder("hevc_vulkan"))) if not ok]
    if missing:
        log.warning("Bản ffmpeg thiếu %s — chuyển sang chế độ CUDA + CPU (chậm hơn).",
                    ", ".join(missing))
        return "cuda_cpu"
    hw = ["-hwaccel", "vulkan", "-hwaccel_output_format", "vulkan", "-t", "1", "-i", str(sample)]
    pl = f"libplacebo=w={OUT_WIDTH}:h={OUT_HEIGHT}:fps=30:format=p010le"
    graph = f"[0:v]{pl}[a];[1:v]{pl}[b];[a][b]xfade_vulkan=transition=fade:duration=0.5:offset=0.2[v]"
    try:
        ff.run(["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk", *hw, *hw,
                "-filter_complex", graph, "-map", "[v]", "-an", "-frames:v", "20",
                "-c:v", "hevc_vulkan", "-f", "null", "-"])
    except FFmpegError as e:
        log.warning("GPU không chạy được Vulkan (%s) — chuyển sang chế độ CUDA + CPU (chậm hơn).",
                    ((e.stderr_tail or str(e)).strip().splitlines() or [str(e)])[-1])
        return "cuda_cpu"
    return "vulkan"


def estimate_output_bytes(duration_s: float) -> int:
    return int(duration_s * _rate(OUT_MAXRATE) / 8 * OUTPUT_OVERHEAD)


def measure_read_speed(paths: list[Path], max_bytes: int = 256 * 2**20) -> float:
    """MB/s (1 MB = 10^6 bytes) reading up to max_bytes sequentially; 0.0 if nothing read."""
    chunk = 8 * 2**20
    total = 0
    t0 = time.perf_counter()
    for p in paths:
        if total >= max_bytes:
            break
        try:
            with open(p, "rb", buffering=0) as fh:
                while total < max_bytes:
                    b = fh.read(min(chunk, max_bytes - total))
                    if not b:
                        break
                    total += len(b)
        except OSError:
            continue
    elapsed = time.perf_counter() - t0
    if total == 0:
        return 0.0
    return total / 1e6 / max(elapsed, 1e-6)


def _probe_int(ff: FFmpeg, path: Path, opts: list[str], entry: str, timeout: float) -> int:
    try:
        r = subprocess.run(
            [str(ff.ffprobe), "-v", "error", "-select_streams", "v:0", *opts,
             "-show_entries", f"stream={entry}", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=_NO_WINDOW, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return -1
    try:
        return int(r.stdout.strip().split(",")[0]) if r.returncode == 0 else -1
    except ValueError:
        return -1


def count_frames(ff: FFmpeg, path: Path) -> int:
    """Video frame count; -1 if unreadable. The MP4 index (nb_frames) answers at once;
    reading every packet is the fallback and may take minutes for a 3 h file on a hard
    disk, so its timeout grows with the file size."""
    n = _probe_int(ff, path, [], "nb_frames", 120)
    if n > 0:
        return n
    try:
        gb = Path(path).stat().st_size / 1e9
    except OSError:
        return -1
    return _probe_int(ff, path, ["-count_packets"], "nb_read_packets", 300 + 60 * gb)


def write_concat_list(paths: list[Path], dst: Path) -> None:
    lines = []
    for p in paths:
        s = str(Path(p).resolve()).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{s}'")
    dst.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _missing_clone(path: Path) -> RenderError:
    return RenderError(f"Không đọc được file clone: {path}. "
                       "Kiểm tra máy chủ clone rồi chạy lại để tiếp tục.")


def _check_clones(seg: Segment) -> None:
    for p in seg.pieces:
        if not p.clone_path.is_file():
            raise _missing_clone(p.clone_path)


def _unlink(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


def _render_segment(ff: FFmpeg, seg: Segment, plan: Plan, lut: Path | None, backend: Backend,
                    out: Path, *, on_progress: Callable[[float], None] | None = None,
                    cancel: threading.Event | None = None,
                    tags_cache: dict[Path, ColorTags] | None = None) -> None:
    part = out.with_name(out.stem + ".part.mp4")
    _unlink(part)
    expected = round(seg.duration_s * Fraction(plan.fps))
    tags: dict[Path, ColorTags] | None = None
    if backend == "cuda_cpu":
        cache = tags_cache if tags_cache is not None else {}
        for p in seg.pieces:
            if p.clone_path not in cache:
                cache[p.clone_path] = probe_color_tags(ff, p.clone_path)
        tags = cache
    try:
        try:
            ff.run(segment_args(seg, plan, lut, backend, part, tags), duration_s=seg.duration_s,
                   on_progress=on_progress, cancel=cancel)
        except FFmpegError as e:
            _check_clones(seg)
            raise RenderError(f"Lỗi khi dựng đoạn {seg.index + 1}: {e}\n{e.stderr_tail}") from e
        got = count_frames(ff, part)
        if got != expected:
            _check_clones(seg)  # a share that drops mid-run looks like an early EOF
            raise RenderError(f"Đoạn {seg.index + 1} có {got} khung hình, cần {expected}.")
        os.replace(part, out)
    finally:
        _unlink(part)


def moov_reserve_bytes(frames: int, duration_s: float) -> int:
    """Room kept at the start of the MP4 for its index, so the file is written once and
    still starts with the index. Measured: ~10 bytes per video frame / audio packet
    (10 min: 0.42 MB); this reserves about five times that."""
    audio_packets = duration_s * 48000 / 1024
    return int(2**20 + 48 * frames + 16 * audio_packets)


def _concat_and_mux(ff: FFmpeg, segs: list[Path], audio: Path, out: Path, workdir: Path, *,
                    duration_s: float | None = None, frames: int = 0,
                    on_progress: Callable[[float], None] | None = None,
                    cancel: threading.Event | None = None) -> None:
    lst = workdir / "concat.txt"
    write_concat_list(segs, lst)
    part = out.with_name(out.stem + ".part.mp4")
    _unlink(part)
    base = ["-f", "concat", "-safe", "0", "-i", str(lst), "-i", str(audio),
            "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "copy", "-shortest"]
    # "+faststart" writes the whole file a second time (35 min for 55 GB on a hard disk);
    # reserving the index room does the same in one pass. Fall back if the room is too small.
    reserve = ["-moov_size", str(moov_reserve_bytes(frames, duration_s or 0.0))]
    try:
        try:
            ff.run([*base, *reserve, str(part)], duration_s=duration_s,
                   on_progress=on_progress, cancel=cancel)
        except FFmpegError as e:
            if "moov" not in (e.stderr_tail or "").lower():
                raise
            log.warning("Chỗ dành cho chỉ mục MP4 không đủ, ghép lại theo cách cũ (chậm hơn).")
            _unlink(part)
            ff.run([*base, "-movflags", "+faststart", str(part)], duration_s=duration_s,
                   on_progress=on_progress, cancel=cancel)
        os.replace(part, out)
    except FFmpegError as e:
        raise RenderError(f"Lỗi khi ghép các đoạn và âm thanh: {e}\n{e.stderr_tail}") from e
    finally:
        _unlink(part)


def _signature(plan: Plan, lut: Path | None, backend: Backend, target_s: float,
               max_pieces: int) -> str:
    h = hashlib.sha256()
    h.update(plan.to_json().encode("utf-8"))
    if lut is not None:
        h.update(str(Path(lut).resolve()).encode("utf-8"))
        try:
            h.update(Path(lut).read_bytes())
        except OSError:
            pass
    h.update(f"|v{RENDER_VERSION}|{backend}|{target_s}|{max_pieces}|{OUT_BITRATE}|{OUT_MAXRATE}".encode())
    return h.hexdigest()


def _seg_path(workdir: Path, index: int) -> Path:
    return workdir / f"seg_{index:04d}.mp4"


# ------------------------------------------------------------------------ main entry

def render_plan(ff: FFmpeg, plan: Plan, clone_root: Path, lut: Path | None, audio: Path,
                out_mp4: Path, workdir: Path, backend: Backend, *,
                on_progress: Callable[[float, str], None] | None = None,
                cancel: threading.Event | None = None,
                segment_target_s: float = SEGMENT_TARGET_S,
                max_pieces: int = MAX_PIECES_PER_SEGMENT,
                timings: dict[str, float] | None = None) -> None:
    """timings (optional): filled with seconds for the segment and concat/mux stages."""
    report = on_progress or (lambda f, m: None)
    timings = timings if timings is not None else {}
    out_mp4 = Path(out_mp4)
    workdir = Path(workdir)
    total = plan.total_s or timeline_length(plan.items)

    # 1. disk space (segments + final side by side); finished segments already count
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    need = DISK_FACTOR * estimate_output_bytes(total)
    have = shutil.disk_usage(out_mp4.parent).free
    if workdir.is_dir():
        have += sum(p.stat().st_size for p in workdir.glob("seg_*.mp4"))
    if have < need:
        raise RenderError(f"Không đủ dung lượng: cần {need / 1e9:.1f} GB, "
                          f"còn {have / 1e9:.1f} GB")

    segs = split_segments(plan, clone_root, segment_target_s, max_pieces)
    if not segs:
        raise RenderError("Kế hoạch không có clip nào để dựng.")

    # 2. clone read speed (warning only)
    clone_paths = list(dict.fromkeys(Path(clone_root) / it.clone_rel for it in plan.items))
    speed = measure_read_speed(clone_paths)
    if 0 < speed < READ_WARN_MBPS:
        clone_bytes = sum(it.src_out - it.src_in for it in plan.items) * _rate(CLONE_BITRATE) / 8
        minutes = clone_bytes / (speed * 1e6) / 60
        report(0.0, f"Cảnh báo: tốc độ đọc file clone chậm ({speed:.0f} MB/s, dưới "
                    f"{READ_WARN_MBPS} MB/s). Thời gian dựng ước tính ít nhất "
                    f"{math.ceil(minutes)} phút.")

    # stale segments from a different plan/LUT/backend must not be reused
    workdir.mkdir(parents=True, exist_ok=True)
    sig = _signature(plan, lut, backend, segment_target_s, max_pieces)
    sig_file = workdir / "render.sig"
    try:
        old = sig_file.read_text(encoding="utf-8").strip()
    except OSError:
        old = None
    if old != sig:
        for p in workdir.glob("seg_*.mp4"):
            _unlink(p)
        sig_file.write_text(sig, encoding="utf-8")

    # 3. segments
    t_seg = time.perf_counter()
    video_share = 1.0 - CONCAT_PROGRESS_SHARE
    tags_cache: dict[Path, ColorTags] = {}
    done_s = 0.0
    n = len(segs)
    paths: list[Path] = []
    for seg in segs:
        out = _seg_path(workdir, seg.index)
        paths.append(out)
        base = done_s / total * video_share if total > 0 else 0.0
        label = f"Đang dựng đoạn {seg.index + 1}/{n}"
        report(base, label)
        expected = round(seg.duration_s * Fraction(plan.fps))
        if out.is_file() and ff is not None and count_frames(ff, out) == expected:
            report(base, f"Bỏ qua đoạn {seg.index + 1}/{n} (đã dựng xong)")
        else:
            _check_clones(seg)  # only segments that still need rendering
            seg_d = seg.duration_s

            def prog(f: float, base=base, seg_d=seg_d, label=label) -> None:
                report(base + f * seg_d / total * video_share if total > 0 else 0.0, label)

            _render_segment(ff, seg, plan, lut, backend, out, on_progress=prog, cancel=cancel,
                            tags_cache=tags_cache)
        done_s += seg.duration_s

    timings["Dựng các đoạn"] = time.perf_counter() - t_seg
    # 4. concat + audio
    label = "Đang ghép các đoạn và âm thanh"
    report(video_share, label)
    t_mux = time.perf_counter()
    _concat_and_mux(ff, paths, audio, out_mp4, workdir, duration_s=total,
                    frames=round(total * Fraction(plan.fps)),
                    on_progress=lambda f: report(video_share + f * CONCAT_PROGRESS_SHARE, label),
                    cancel=cancel)
    timings["Ghép đoạn + âm thanh"] = time.perf_counter() - t_mux
    report(1.0, "Hoàn tất")
