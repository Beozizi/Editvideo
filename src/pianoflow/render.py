"""Segmented GPU render: plan -> per-segment HEVC Main10 4K files -> concat + audio mux.

Each segment is one ffmpeg run: one ``-ss/-t`` input per piece, every frame passes a
per-piece colour filter (libplacebo on the Vulkan path), consecutive pieces are joined
with an editor-selected dissolve. Segments end in the middle of a clip body (never inside a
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
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from typing import Callable, Iterator, Literal

from . import lighting
from .ffmpeg import Cancelled, FFmpeg, FFmpegError
from .planner import Plan, PlanItem, timeline_length
from .sources import local_name
from .spec import (
    OUT_BITRATE,
    OUT_HEIGHT,
    OUT_MAXRATE,
    OUT_PIX_FMT,
    OUT_WIDTH,
    SEGMENT_TARGET_S,
)

log = logging.getLogger(__name__)

Backend = Literal["vulkan", "cuda_cpu"]

# Every input of a segment holds its own decoder (a hardware one with its surface pool, or
# a software one with its frame threads) for the whole ffmpeg run. Measured on RTX 5060
# 8 GB, 4K HEVC Main10, -threads 1: ~0.65 GB VRAM per input; 35 inputs (a 600 s segment)
# fail with VK_ERROR_OUT_OF_DEVICE_MEMORY. Cap the pieces per segment so a segment needs
# ~3.5 GB on top of the desktop.
MAX_PIECES_PER_SEGMENT = 4
# segments encoded at the same time per backend (see default_workers); 1 = as before
PARALLEL_SEGMENTS: dict[str, int] = {"vulkan": 1, "cuda_cpu": 1}
# Extra source time read past each piece's end: xfade discards input-0 frames after the
# dissolve, and the output is capped with -frames:v, so a small surplus is harmless while
# a deficit of one frame would shorten the segment. The plan keeps TRIM_TAIL_S behind src_out.
INPUT_MARGIN_FRAMES = 3
CONCAT_PROGRESS_SHARE = 0.03
OUTPUT_OVERHEAD = 1.05
DISK_FACTOR = 2.2  # segments + final file side by side
RENDER_VERSION = 8  # v8: H.264 8-bit output (was HEVC Main10); older segments cannot be joined to new ones.
HW_PIX_FMT = "nv12"         # the 8-bit hardware frame format the H.264 encoders take
# 10-bit software frames -> 8 bit. swscale dithers the depth reduction itself. Never a
# second zscale here: after a zscale that converted the range (full-range sources) the
# frame still carries the old range tag and a later zscale converts again (measured: the
# CPU reference and the CUDA path drifted 3 to 6 units of 10-bit on full-range clips).
TO_8BIT = f"format={OUT_PIX_FMT}"

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_EPS = 1e-6


class RenderError(RuntimeError):
    pass


@dataclass
class SegPiece:
    item_index: int
    path: Path          # the clip's original, as copied to this machine
    src_in: float
    src_out: float
    dissolve_in: bool


@dataclass
class Segment:
    index: int
    pieces: list[SegPiece]
    duration_s: float
    start_frame: int = 0  # absolute timeline offset, including for VMAF excerpts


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

def split_segments(plan: Plan, src_root: Path, target_s: float = SEGMENT_TARGET_S,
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
    D = plan.request.dissolve_s
    starts: list[float] = []
    t = 0.0
    for it in items:
        starts.append(t)
        t += (it.src_out - it.src_in) - D
    total = timeline_length(items, D)
    total_f = round(total * fps)
    target_f = math.ceil(Fraction(target_s) * fps - Fraction(1, 10**6))

    def body(j: int, after_f: int) -> tuple[int, int] | None:
        """Frames where item j may be cut: its non-dissolve body, after after_f, before the end."""
        s_ = starts[j]
        e_ = s_ + (items[j].src_out - items[j].src_in)
        lo = max(math.ceil((s_ + D) * fps - _EPS), after_f + 1)
        hi = min(math.floor((e_ - D) * fps + _EPS), total_f - 1)
        return (lo, hi) if lo <= hi else None

    # The intro is composited in software (hwdownload/overlay/hwupload on every frame of
    # its segment), so the segment carrying it ends as soon as the intro does.
    intro_end_f = round(_intro_end_s(plan) * fps)

    segs: list[Segment] = []
    pieces: list[SegPiece] = []
    seg_start_f = 0
    i = 0
    piece_in = items[0].src_in
    dissolve = False
    while i < len(items):
        want_f = seg_start_f + target_f
        if seg_start_f < intro_end_f < want_f:
            want_f = intro_end_f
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
        path = Path(src_root) / local_name(it)
        if cand is not None:
            lo_hi = body(i, seg_start_f)
            if lo_hi is not None:
                cand = align_cut(cand, lo_hi[0], lo_hi[1], shown_start_frame(starts[i], fps),
                                 phase_step(it.src_fps, fps))
            src_cut = continuation_in(it, starts[i], cand, fps)
            pieces.append(SegPiece(i, path, piece_in, src_cut, dissolve))
            segs.append(Segment(len(segs), pieces, float(Fraction(cand - seg_start_f) / fps),
                                seg_start_f))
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
    segs.append(Segment(len(segs), pieces, total - float(seg_start_f / fps), seg_start_f))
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


@dataclass(frozen=True)
class SourceInfo:
    """What the render needs to know about one source file."""
    tags: ColorTags = ColorTags()
    gpu: bool = True          # the GPU decodes it; False: decode on the CPU
    full_range: bool = False  # full-range (PC) levels


# Originals come as H.264, HEVC or ProRes. Hardware decoders take 4:2:0 only, and no 10-bit
# H.264 (measured: hwaccel refuses it and ffmpeg falls back to one slow CPU thread).
_GPU_PIX = {"h264": {"yuv420p", "yuvj420p"},
            "hevc": {"yuv420p", "yuvj420p", "yuv420p10le"}}


def gpu_decodable(codec: str, pix_fmt: str) -> bool:
    return pix_fmt in _GPU_PIX.get(codec, ())


def _probe_stream(ff: FFmpeg, path: Path) -> dict:
    try:
        r = subprocess.run(
            [str(ff.ffprobe), "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_name,pix_fmt,color_range,color_primaries,color_transfer,color_space",
             "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=_NO_WINDOW, timeout=60,
        )
        return (json.loads(r.stdout or "{}").get("streams") or [{}])[0]
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}


def probe_color_tags(ff: FFmpeg, path: Path) -> ColorTags:
    st = _probe_stream(ff, path)
    return ColorTags.from_probe(st.get("color_primaries"), st.get("color_transfer"),
                                st.get("color_space"))


def probe_source(ff: FFmpeg, path: Path) -> SourceInfo:
    """A file that cannot be probed is decoded on the CPU (always possible when readable)."""
    st = _probe_stream(ff, path)
    pix = st.get("pix_fmt") or ""
    return SourceInfo(
        tags=ColorTags.from_probe(st.get("color_primaries"), st.get("color_transfer"),
                                  st.get("color_space")),
        gpu=gpu_decodable(st.get("codec_name") or "", pix),
        full_range=st.get("color_range") == "pc" or pix.startswith("yuvj"))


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
                 backend: Backend, src_tags: ColorTags | None = None, *, gpu: bool = True,
                 full_range: bool = False, gamma: float = 1.0) -> str:
    """Per-piece colour/scale/fps chain. Input side trim is done with -ss/-t.

    src_tags, full_range (cuda_cpu only): the source's colour tags and levels; libplacebo
    reads them from the frames itself and treats untagged input as BT.709.
    gpu: the input arrives as hardware frames; False: software frames (CPU decode).
    """
    fps = Fraction(fps)
    if backend == "vulkan":
        # Ignore legacy per-clip corrections even when resuming a saved timeline.
        # libplacebo scales, applies the LUT and dithers (blue noise) down to the 8-bit
        # frames the H.264 encoder takes; xfade_vulkan works on those frames as well
        opts = [f"w={OUT_WIDTH}", f"h={OUT_HEIGHT}", f"crop_w={CROP_W_EXPR}",
                f"crop_h={CROP_H_EXPR}", f"fps={_frac_str(fps)}", f"format={HW_PIX_FMT}",
                "colorspace=bt709", "color_primaries=bt709", "color_trc=bt709", "range=tv"]
        if gamma != 1.0:
            opts.append(f"gamma={gamma:.7f}")
        if _needs_mixer(item.src_fps, fps):
            opts.append("frame_mixer=mitchell_clamp")
        if lut is not None:
            opts += [f"lut={filter_path(lut)}", "lut_type=normalized"]
        return "libplacebo=" + ":".join(opts)
    if backend == "cuda_cpu":
        tags = src_tags or ColorTags()
        rate = (f"framerate=fps={_frac_str(fps)}" if _needs_mixer(item.src_fps, fps)
                else f"fps={_frac_str(fps)}")
        # explicit input props: untagged sources would make zscale fail with
        # "no path between colorspaces"; untagged = BT.709, P3 is gamut-mapped
        colour = (f"primariesin={tags.primaries}:transferin={tags.transfer}"
                  f":matrixin={tags.matrix}:rangein={'full' if full_range else 'limited'}"
                  ":primaries=709:transfer=709:matrix=709:range=limited")
        if gpu:
            # crop works on CUDA frames (sets the frame crop; scale_cuda honours it, measured).
            # scale_cuda keeps the decoder's format: its own conversion to p010le mishandles
            # full-range sources (measured 1.4 units of 10-bit off); zscale does range and
            # depth on the CPU in one step.
            head = [f"crop=w={CROP_W_EXPR}:h={CROP_H_EXPR}",
                    f"scale_cuda=w={OUT_WIDTH}:h={OUT_HEIGHT}", "hwdownload",
                    "format=nv12|p010le", f"zscale={colour}"]
        else:  # software frames (ProRes, 4:2:2, 10-bit H.264): scale and convert in one step
            head = [f"crop=w={CROP_W_EXPR}:h={CROP_H_EXPR}",
                    f"zscale=w={OUT_WIDTH}:h={OUT_HEIGHT}:filter=bicubic:{colour}"]
        chain = [*head, "format=yuv420p10le", rate,
                 f"settb={fps.denominator}/{fps.numerator}"]  # xfade needs equal timebases
        if gamma != 1.0:
            # Work in high-precision planar RGB. No 8-bit eq filter or hard luma offset.
            power = f"gammaval({1.0 / gamma:.7f})"
            chain.extend(["format=gbrp16le", f"lutrgb=r={power}:g={power}:b={power}"])
        if lut is not None:
            chain.append(f"lut3d=file={filter_path(lut)}:interp=tetrahedral")
        chain.append("format=p010le")
        return ",".join(chain)
    raise ValueError(f"unknown backend {backend!r}")


@dataclass(frozen=True)
class _IntroLayer:
    path: Path
    frames: int
    still: bool
    key: str = ""


def _intro_end_s(plan: Plan) -> float:
    """Output time where the intro layers end (0.0: no intro). Review ends the beauty
    section when the first round starts fading in, and the intro never outlives it."""
    intro = getattr(plan.request, "intro", None)
    if not intro or not plan.request.beauty or plan.beauty_count <= 0:
        return 0.0
    if not (intro.get("video") or intro.get("png_path")):
        return 0.0
    end = timeline_length(plan.items[:plan.beauty_count], plan.request.dissolve_s)
    if plan.beauty_count < len(plan.items):
        end -= plan.request.dissolve_s
    return max(0.0, min(end, float(intro["duration"])))


def _intro_layers(plan: Plan, seg: Segment) -> list[_IntroLayer]:
    """Intersect the global opening with this segment. Video is below the canvas."""
    from .intro import video_key
    intro = getattr(plan.request, "intro", None)
    limit = _intro_end_s(plan)
    if limit <= 0.0:
        return []
    fps = Fraction(plan.fps)
    if seg.start_frame >= round(limit * fps):
        return []
    layers = []
    for key in ("video", "png_path"):
        if not intro.get(key):
            continue
        still = key == "png_path"
        seconds = limit if still else min(limit, float(intro.get("video_duration") or limit))
        frames = min(round(seg.duration_s * fps), round(seconds * fps) - seg.start_frame)
        if frames > 0:
            layers.append(_IntroLayer(Path(intro[key]), frames, still, "" if still else video_key(intro)))
    return layers


def _composite_intro(args: list[str], parts: list[str], cur: str, seg: Segment, fps: Fraction,
                     backend: Backend, layers: list[_IntroLayer]) -> str:
    """The existing footage stays the timing master. No extra clip or audio stream."""
    from .intro import key_filter
    rate = _frac_str(fps)
    tb = f"{fps.denominator}/{fps.numerator}"
    # Vulkan frames are already 8-bit here; the CUDA/CPU path is still 10-bit and is
    # dithered down once, so the overlay runs in the encoder's 8-bit format either way.
    download = f"hwdownload,format={HW_PIX_FMT},format={OUT_PIX_FMT}" if backend == "vulkan" else TO_8BIT
    parts.append(f"[{cur}]{download},settb={tb},setpts=N[footage]")
    cur = "footage"
    for idx, layer in enumerate(layers, len(seg.pieces)):
        if layer.still:
            args += ["-framerate", rate, "-i", str(layer.path)]
            # One RGBA frame in final canvas coordinates. Framesync holds it until
            # the exact cut; do not loop a 4K PNG through the decoder every frame.
            filters = "setpts=PTS-STARTPTS,scale=iw:ih:out_color_matrix=bt709:out_range=tv"
            sync = "repeatlast=1"
        else:
            stop = seg.start_frame + layer.frames
            args += ["-threads", "2", "-t", f"{float(stop / fps) + .5:.6f}", "-i", str(layer.path)]
            # Resample before trimming on the global frame grid. Seeking directly
            # to a mid-intro timestamp changes the phase of mixed-rate video.
            sar = "if(gt(sar,0),sar,1)"
            # Key only the plate, at its native resolution, before scaling
            # the overlay. Keep the footage and the separate RGBA title intact.
            key = key_filter(layer.key)
            filters = (f"setpts=PTS-STARTPTS,fps={rate},"
                       f"trim=start_frame={seg.start_frame}:end_frame={stop},setpts=PTS-STARTPTS,"
                       f"crop=w='min(iw,ih*16/9/{sar})':h='min(ih,iw*9/16*{sar})',"
                       f"{key}scale={OUT_WIDTH}:{OUT_HEIGHT}:out_color_matrix=bt709:out_range=tv")
            sync = "eof_action=pass:repeatlast=0"
        parts.append(f"[{idx}:v:0]{filters},format=yuva420p,setsar=1[layer{idx}]")
        # The half-frame threshold avoids rounding ambiguity at fractional rates.
        cutoff = float((layer.frames - 0.5) / fps)
        parts.append(f"[{cur}][layer{idx}]overlay=format=yuv420:alpha=straight:"
                     f"{sync}:enable='lt(t,{cutoff:.9f})'[mix{idx}]")
        cur = f"mix{idx}"
    upload = "hwupload" if backend == "vulkan" else "hwupload_cuda"
    parts.append(f"[{cur}]format={HW_PIX_FMT},{upload}[introout]")
    return "introout"


def segment_args(seg: Segment, plan: Plan, lut: Path | None, backend: Backend,
                 out: Path, tags: dict[Path, ColorTags] | None = None,
                 encoder_args: list[str] | None = None,
                 info: dict[Path, SourceInfo] | None = None) -> list[str]:
    """encoder_args replaces the whole encoder/rate-control block (e.g. near-lossless).

    info: per source file, how to decode it and its colour description (takes the place
    of tags). A file without an entry is decoded on the GPU."""
    fps = Fraction(plan.fps)
    margin = INPUT_MARGIN_FRAMES / float(fps)
    n_frames = round(seg.duration_s * fps)
    info = info or {}
    args: list[str] = []
    if backend == "vulkan":
        args += ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk"]
    else:
        args += ["-init_hw_device", "cuda=cu", "-filter_hw_device", "cu"]
    for p in seg.pieces:
        if p.path in info and not info[p.path].gpu:
            pass  # CPU decode with all threads: one thread gives 6-9 fps on 4K ProRes (measured)
        elif backend == "vulkan":
            # -threads 1: one decode context per input keeps the surface pool small
            args += ["-threads", "1", "-hwaccel", "vulkan", "-hwaccel_output_format", "vulkan"]
        else:
            args += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        args += ["-ss", f"{p.src_in:.6f}", "-t", f"{_piece_len(p) + margin:.6f}",
                 "-i", str(p.path)]

    xfade = "xfade_vulkan" if backend == "vulkan" else "xfade"
    dissolve = plan.request.dissolve_s
    light = lighting.controls(plan.request.lighting)
    parts: list[str] = []
    n = len(seg.pieces)
    for k, p in enumerate(seg.pieces):
        si = info.get(p.path)
        item = plan.items[p.item_index]
        f = piece_filter(p, item, fps, lut, backend,
                         si.tags if si else (tags or {}).get(p.path),
                         gpu=si.gpu if si else True,
                         full_range=si.full_range if si else False,
                         gamma=lighting.gamma(light, item.source_luma, item.ai_gamma, item.clip_id))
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
            offset = max(0.0, t_end - dissolve)
            parts.append(f"[{cur}][p{k}]{xfade}=transition=fade:duration={_num(dissolve)}"
                         f":offset={offset:.6f}[{nxt}]")
            t_end = offset + _piece_len(p)
        else:
            parts.append(f"[{cur}][p{k}]concat=n=2:v=1:a=0[{nxt}]")
            t_end += _piece_len(p)
        cur = nxt
    layers = _intro_layers(plan, seg)
    if layers:
        out_label = _composite_intro(args, parts, cur, seg, fps, backend, layers)
    elif backend == "vulkan":
        out_label = cur
    else:
        # the pieces and dissolves stay 10-bit; one dithered step down to 8 bit for NVENC
        parts.append(f"[{cur}]{TO_8BIT},hwupload_cuda[vout]")
        out_label = "vout"
    args += ["-filter_complex", ";".join(parts), "-map", f"[{out_label}]", "-an",
             "-r", _frac_str(fps), "-frames:v", str(n_frames)]
    args += list(encoder_args) if encoder_args is not None else output_encoder_args(backend, fps)
    args += [*OUTPUT_COLOUR_ARGS, str(out)]
    return args


OUTPUT_COLOUR_ARGS = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
                      "-color_range", "tv"]


def output_encoder_args(backend: Backend, fps: Fraction) -> list[str]:
    """Encoder and rate control of every video the tool writes. The join tool encodes with
    the same arguments: two files made with them can be joined without re-encoding."""
    gop = str(round(2 * fps))
    if backend == "vulkan":
        # h264_vulkan has no -forced-idr; every segment starts with an IDR anyway.
        return ["-c:v", "h264_vulkan", "-rc_mode", "vbr", "-b:v", OUT_BITRATE,
                "-maxrate", OUT_MAXRATE, "-profile:v", "high", "-g", gop]
    return ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-b:v", OUT_BITRATE,
            "-maxrate", OUT_MAXRATE, "-profile:v", "high", "-g", gop, "-forced-idr", "1"]


# ------------------------------------------------------------------------ backend / IO

def detect_backend(ff: FFmpeg, sample: Path | None) -> Backend:
    """1-second Vulkan test render (decode -> libplacebo -> xfade_vulkan -> h264_vulkan).

    sample: a source the GPU can decode; None (the video has none) tests the filters and
    the encoder on a generated picture."""
    missing = [n for n, ok in (("libplacebo", ff.has_filter("libplacebo")),
                               ("xfade_vulkan", ff.has_filter("xfade_vulkan")),
                               ("h264_vulkan", ff.has_encoder("h264_vulkan"))) if not ok]
    if missing:
        log.warning("Bản ffmpeg thiếu %s — chuyển sang chế độ CUDA + CPU (chậm hơn).",
                    ", ".join(missing))
        return "cuda_cpu"
    if sample is None:
        hw = ["-f", "lavfi", "-t", "1", "-i", f"color=c=gray:s={OUT_WIDTH}x{OUT_HEIGHT}:r=30"]
    else:
        hw = ["-hwaccel", "vulkan", "-hwaccel_output_format", "vulkan", "-t", "1", "-i", str(sample)]
    pl = f"libplacebo=w={OUT_WIDTH}:h={OUT_HEIGHT}:fps=30:format={HW_PIX_FMT}"
    graph = f"[0:v]{pl}[a];[1:v]{pl}[b];[a][b]xfade_vulkan=transition=fade:duration=0.5:offset=0.2[v]"
    try:
        ff.run(["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk", *hw, *hw,
                "-filter_complex", graph, "-map", "[v]", "-an", "-frames:v", "20",
                "-c:v", "h264_vulkan", "-profile:v", "high", "-f", "null", "-"])
    except FFmpegError as e:
        log.warning("GPU không chạy được Vulkan (%s) — chuyển sang chế độ CUDA + CPU (chậm hơn).",
                    ((e.stderr_tail or str(e)).strip().splitlines() or [str(e)])[-1])
        return "cuda_cpu"
    return "vulkan"


def estimate_output_bytes(duration_s: float) -> int:
    return int(duration_s * _rate(OUT_MAXRATE) / 8 * OUTPUT_OVERHEAD)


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


def _missing_source(path: Path) -> RenderError:
    return RenderError(f"Không đọc được file nguồn: {path}. "
                       "Bấm dựng lại để tải lại nguồn và tiếp tục.")


def _check_sources(seg: Segment) -> None:
    for p in seg.pieces:
        if not p.path.is_file():
            raise _missing_source(p.path)


def _unlink(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


@contextmanager
def _render_temp(directory: Path, suffix: str) -> Iterator[Path]:
    # Reserve a fresh name beside the destination for atomic replacement. Close
    # the handle before FFmpeg opens it on Windows. Only remove our own file.
    with tempfile.NamedTemporaryFile(dir=directory, prefix="hm-", suffix=suffix,
                                     delete=False) as f:
        path = Path(f.name)
    try:
        yield path
    finally:
        _unlink(path)


def _render_segment(ff: FFmpeg, seg: Segment, plan: Plan, lut: Path | None, backend: Backend,
                    out: Path, *, on_progress: Callable[[float], None] | None = None,
                    cancel: threading.Event | None = None,
                    info_cache: dict[Path, SourceInfo] | None = None) -> None:
    expected = round(seg.duration_s * Fraction(plan.fps))
    info = info_cache if info_cache is not None else {}
    for p in seg.pieces:
        if p.path not in info:
            info[p.path] = probe_source(ff, p.path)
    with _render_temp(out.parent, ".part.mp4") as part:
        try:
            try:
                ff.run(segment_args(seg, plan, lut, backend, part, info=info),
                       duration_s=seg.duration_s, on_progress=on_progress, cancel=cancel)
            except FFmpegError as e:
                _check_sources(seg)
                if not any(info[p.path].gpu for p in seg.pieces):
                    raise
                # a file this GPU cannot decode after all (other card, odd profile): the
                # CPU decodes anything, so try the segment once more without the GPU decoder
                log.warning("Đoạn %d: GPU không giải mã được nguồn (%s) — dựng lại đoạn này "
                            "với giải mã bằng CPU.", seg.index + 1,
                            ((e.stderr_tail or str(e)).strip().splitlines() or [str(e)])[-1])
                for p in seg.pieces:
                    info[p.path] = replace(info[p.path], gpu=False)
                ff.run(segment_args(seg, plan, lut, backend, part, info=info),
                       duration_s=seg.duration_s, on_progress=on_progress, cancel=cancel)
        except FFmpegError as e:
            _check_sources(seg)
            raise RenderError(f"Lỗi khi dựng đoạn {seg.index + 1}: {e}\n{e.stderr_tail}") from e
        got = count_frames(ff, part)
        if got != expected:
            _check_sources(seg)  # a local disk that drops mid-run looks like an early EOF
            raise RenderError(f"Đoạn {seg.index + 1} có {got} khung hình, cần {expected}.")
        os.replace(part, out)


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
    # "+faststart" writes the whole file a second time (35 min for 55 GB on a hard disk);
    # reserving the index room does the same in one pass. Fall back if the room is too small.
    reserve = ["-moov_size", str(moov_reserve_bytes(frames, duration_s or 0.0))]
    with _render_temp(workdir, ".txt") as lst, _render_temp(out.parent, ".part.mp4") as part:
        write_concat_list(segs, lst)
        base = ["-f", "concat", "-safe", "0", "-i", str(lst), "-i", str(audio),
                "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "copy", "-shortest"]
        try:
            try:
                ff.run([*base, *reserve, str(part)], duration_s=duration_s,
                       on_progress=on_progress, cancel=cancel)
            except FFmpegError as e:
                if "moov" not in (e.stderr_tail or "").lower():
                    raise
                log.warning("Chỗ dành cho chỉ mục MP4 không đủ, ghép lại theo cách cũ (chậm hơn).")
                ff.run([*base, "-movflags", "+faststart", str(part)], duration_s=duration_s,
                       on_progress=on_progress, cancel=cancel)
            os.replace(part, out)
        except FFmpegError as e:
            raise RenderError(f"Lỗi khi ghép các đoạn và âm thanh: {e}\n{e.stderr_tail}") from e


def _signature(plan: Plan, lut: Path | None, backend: Backend, target_s: float,
               max_pieces: int) -> str:
    """The plan-wide part of a segment's resume signature.

    The intro layer and the per-clip lighting values are left out here and added by
    _segment_signature only for the segments they reach, so that an intro edit (or one
    clip's new AI estimate) re-renders those segments and not the whole video."""
    doc = json.loads(plan.to_json())
    doc["request"].pop("intro", None)
    for it in doc["items"]:
        it.pop("ai_gamma", None)
        it.pop("source_luma", None)
    h = hashlib.sha256()
    h.update(json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    if lut is not None:
        h.update(str(Path(lut).resolve()).encode("utf-8"))
        try:
            h.update(Path(lut).read_bytes())
        except OSError:
            pass
    h.update(f"|v{RENDER_VERSION}|{backend}|{target_s}|{max_pieces}|{OUT_BITRATE}|{OUT_MAXRATE}".encode())
    return h.hexdigest()


def _segment_signature(base: str, plan: Plan, seg: Segment, light: dict | None) -> str:
    """base plus what only this segment's output depends on: the gamma each of its clips
    gets (as piece_filter writes it) and the intro layers that fall into it."""
    h = hashlib.sha256(base.encode("utf-8"))
    for p in seg.pieces:
        it = plan.items[p.item_index]
        g = lighting.gamma(light, it.source_luma, it.ai_gamma, it.clip_id)
        h.update(f"|{p.item_index}:{g:.7f}".encode("utf-8"))
    layers = _intro_layers(plan, seg)
    if layers:
        h.update(json.dumps(plan.request.intro, ensure_ascii=False, sort_keys=True,
                            default=str).encode("utf-8"))
        h.update(json.dumps([[str(ly.path), ly.frames, ly.still, ly.key] for ly in layers],
                            ensure_ascii=False).encode("utf-8"))
    return h.hexdigest()


def _seg_path(workdir: Path, index: int) -> Path:
    return workdir / f"seg_{index:04d}.mp4"


def _segment_files(workdir: Path) -> Iterator[Path]:
    for p in workdir.glob("seg_*.mp4"):
        index = p.stem[4:]
        if index.isdecimal() and p == _seg_path(workdir, int(index)) and p.is_file():
            yield p


def _volume(directory: Path) -> int:
    """Compare volumes even when the per-project folders do not exist yet."""
    p = directory.resolve()
    while not p.exists() and p != p.parent:
        p = p.parent
    return p.stat().st_dev


def disk_reserve(out_dir: Path, workdir: Path, total_s: float) -> dict[Path, int]:
    """Budget the final file and the working segments on their actual volumes."""
    full = estimate_output_bytes(total_s)
    both = int(DISK_FACTOR * full)
    # Completed files already consume space. Never subtract them from the budget
    # for the final video, and never count arbitrary files in the work directory.
    completed = 0
    if workdir.is_dir():
        for f in _segment_files(workdir):
            data = _read_receipt(f)
            if data is not None:
                completed += data["file"][2]
    credit = min(completed, full)
    if _volume(out_dir) == _volume(workdir):
        return {out_dir: both - credit}
    return {out_dir: both // 2, workdir: both - both // 2 - credit}


def _stamp(path: Path) -> list[int]:
    st = path.stat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def _source_identity(path: Path, known: dict[Path, list]) -> list | None:
    """One small sample per distinct local copy per run, even on a looping timeline."""
    try:
        stamp = _stamp(path)
    except FileNotFoundError:
        # A completed segment may be reused after its (local) source is removed.
        return None
    if path not in known:
        size = stamp[2]
        h = hashlib.sha256()
        block = 32768
        with path.open("rb") as f:
            for offset in sorted({0, max(0, (size - block) // 2), max(0, size - block)}):
                f.seek(offset)
                h.update(f.read(block))
        known[path] = [stamp, h.hexdigest()]
    if known[path][0] != stamp:
        raise RenderError(f"Nguồn thay đổi trong khi dựng: {path}. Hãy kiểm tra và dựng lại.")
    return known[path]


def _read_receipt(out: Path) -> dict | None:
    receipt = out.with_suffix(".hm.json")
    try:
        if (not out.is_file() or out.is_symlink() or receipt.is_symlink()
                or receipt.stat().st_size > 65536):
            return None
        data = json.loads(receipt.read_text(encoding="utf-8"))
        if (isinstance(data, dict) and data.get("index") == out.name
                and data.get("file") == _stamp(out) and isinstance(data.get("sources"), dict)):
            return data
    except (ValueError, OSError):
        pass
    return None


def _can_resume(out: Path, sig: str, expected: int, sources: dict[str, list | None]) -> bool:
    """Only reuse an output checked for frame count by _render_segment and still intact."""
    data = _read_receipt(out)
    return (data is not None and data.get("signature") == sig and data.get("frames") == expected
            and sources.keys() == data["sources"].keys()
            and all(value is None or data["sources"][key] == value
                    for key, value in sources.items()))


def _probe_next(ff: FFmpeg, paths: list[Path], cancel: threading.Event | None,
                stopped: threading.Event) -> dict[Path, tuple[list[int], SourceInfo]]:
    """Read metadata for one upcoming segment while the encoder is busy."""
    results = {}
    for path in paths:
        if stopped.is_set() or cancel is not None and cancel.is_set():
            break
        try:
            stamp = _stamp(path)
            results[path] = stamp, probe_source(ff, path)
        except OSError:
            continue  # the normal source checks still run just before the render
    return results


# ------------------------------------------------------------------------ main entry

def default_workers(backend: Backend) -> int:
    """Segments encoded at the same time when nothing else is asked for.

    One GPU runs the decode, the libplacebo filters and the encoder of every segment, so
    more workers only help while a single ffmpeg leaves part of it idle. Measured with
    tools/dryrun_3h.py on an RTX 5060 8 GB (30-minute plan, half ProRes, half H.264):
    1 worker 78 fps (GPU 33 %, NVENC 50 %, 6.9 GB VRAM in use), 2 workers 82 fps, 4 workers
    out of device memory in libplacebo. Hence 1; --workers / HM_RENDER_WORKERS override it."""
    return PARALLEL_SEGMENTS.get(backend, 1)


def render_plan(ff: FFmpeg, plan: Plan, src_root: Path, lut: Path | None, audio: Path,
                out_mp4: Path, workdir: Path, backend: Backend, *,
                on_progress: Callable[[float, str], None] | None = None,
                cancel: threading.Event | None = None,
                segment_target_s: float = SEGMENT_TARGET_S,
                max_pieces: int = MAX_PIECES_PER_SEGMENT,
                timings: dict[str, float] | None = None,
                before_mux: Callable[[], None] | None = None,
                workers: int | None = None) -> None:
    """timings (optional): filled with seconds for the segment and concat/mux stages.
    workers: segments encoded at the same time (each its own ffmpeg); None or 1 = one
    after the other, as before."""
    report = on_progress or (lambda f, m: None)
    workers = max(1, int(workers or 1))
    timings = timings if timings is not None else {}
    out_mp4 = Path(out_mp4)
    workdir = Path(workdir)
    total = plan.total_s or timeline_length(plan.items, plan.request.dissolve_s)

    # 1. disk space (segments + final side by side); finished segments already count
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)
    for folder, need in disk_reserve(out_mp4.parent, workdir, total).items():
        have = shutil.disk_usage(folder).free
        if have < need:
            raise RenderError(f"Không đủ dung lượng tại {folder}: cần {need / 1e9:.1f} GB, "
                              f"còn {have / 1e9:.1f} GB")

    segs = split_segments(plan, src_root, segment_target_s, max_pieces)
    if not segs:
        raise RenderError("Kế hoạch không có clip nào để dựng.")

    # stale segments from a different plan/LUT/backend must not be reused
    sig = _signature(plan, lut, backend, segment_target_s, max_pieces)
    light = lighting.controls(plan.request.lighting)
    sig_file = workdir / "render.sig"
    try:
        old = sig_file.read_text(encoding="utf-8").strip()
    except OSError:
        old = None
    if old != sig:
        # Each completed segment carries its own signature. Keep the old copy
        # until a replacement is fully encoded, checked and atomically renamed.
        sig_file.write_text(sig, encoding="utf-8")

    # 3. segments
    t_seg = time.perf_counter()
    video_share = 1.0 - CONCAT_PROGRESS_SHARE
    info_cache: dict[Path, SourceInfo] = {}
    known: dict[Path, list] = {}
    n = len(segs)
    paths = [_seg_path(workdir, seg.index) for seg in segs]

    # 3a. which segments are already done (their receipts), and what each one reads
    todo: list[tuple[Segment, str, int, dict[str, list | None], list[Path]]] = []
    finished_s = 0.0
    for seg in segs:
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        expected = round(seg.duration_s * Fraction(plan.fps))
        files = list(dict.fromkeys(p.path for p in seg.pieces))
        for layer in _intro_layers(plan, seg):
            if not layer.path.is_file():
                raise RenderError(f"Không tìm thấy tệp mở đầu: {layer.path}. Hãy chọn lại.")
            if layer.path not in files:
                files.append(layer.path)
        try:
            sources = {str(p): _source_identity(p, known) for p in files}
        except OSError as e:
            raise RenderError(f"Không đọc được file nguồn: {e}. Hãy kiểm tra và dựng lại.") from e
        seg_sig = _segment_signature(sig, plan, seg, light)
        if _can_resume(paths[seg.index], seg_sig, expected, sources):
            finished_s += seg.duration_s
            report(finished_s / total * video_share if total > 0 else 0.0,
                   f"Bỏ qua đoạn {seg.index + 1}/{n} (đã dựng xong)")
            continue
        todo.append((seg, seg_sig, expected, sources, files))

    # 3b. the rest, one after the other or `workers` at a time (each its own ffmpeg)
    progress_lock = threading.Lock()
    partial: dict[int, float] = {}       # seconds done inside the segments being rendered
    done = {"s": finished_s}
    suffix = f" ({workers} cụm song song)" if workers > 1 else ""

    def tell() -> None:
        # one label for all the segments being rendered, computed and reported under the
        # lock: the bar never goes backwards and the stage line does not flicker
        with progress_lock:
            now = done["s"] + sum(partial.values())
            active = sorted(partial)
            if len(active) > 1:
                label = f"Đang dựng đoạn {active[0] + 1}–{active[-1] + 1}/{n}{suffix}"
            else:
                label = f"Đang dựng đoạn {active[0] + 1 if active else 0}/{n}{suffix}"
            report(min(video_share, now / total * video_share) if total > 0 else 0.0, label)

    def run_one(seg: Segment, seg_sig: str, expected: int, sources: dict, files: list[Path],
                stop: threading.Event | None) -> None:
        out = paths[seg.index]
        _check_sources(seg)  # only segments that still need rendering

        def prog(f: float) -> None:
            with progress_lock:
                partial[seg.index] = f * seg.duration_s
            tell()

        with progress_lock:
            partial[seg.index] = 0.0
        tell()
        _render_segment(ff, seg, plan, lut, backend, out, on_progress=prog, cancel=stop,
                        info_cache=info_cache)
        if any(_source_identity(p, known) != sources[str(p)] for p in files):
            raise RenderError("Nguồn đã thay đổi trong khi dựng. Hãy kiểm tra và dựng lại.")
        receipt = {"signature": seg_sig, "index": out.name, "frames": expected,
                   "file": _stamp(out), "sources": sources}
        with _render_temp(workdir, ".json") as tmp:
            tmp.write_text(json.dumps(receipt), encoding="utf-8")
            os.replace(tmp, out.with_suffix(".hm.json"))
        with progress_lock:
            partial.pop(seg.index, None)
            done["s"] += seg.duration_s

    if workers == 1 or len(todo) < 2:
        # one segment at a time; the next segment's sources are probed meanwhile
        lookahead = os.environ.get("HM_RENDER_LOOKAHEAD", "1") != "0" and hasattr(ff, "ffprobe")
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hm-probe") if lookahead else None
        stopped = threading.Event()
        pending = None
        try:
            for k, item in enumerate(todo):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                seg, files = item[0], item[4]
                if pending is not None:
                    # The render thread owns the cache: never undo a CPU fallback.
                    for p, (stamp, info) in pending.result().items():
                        if p in known and stamp == known[p][0]:
                            info_cache.setdefault(p, info)
                    pending = None
                if pool is not None and k + 1 < len(todo):
                    nxt = todo[k + 1][0]
                    unseen = list(dict.fromkeys(p.path for p in nxt.pieces
                                                 if p.path not in info_cache and p.path not in files))
                    if unseen:
                        pending = pool.submit(_probe_next, ff, unseen, cancel, stopped)
                run_one(*item, cancel)
        finally:
            stopped.set()
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)
    else:
        # `stop` ends every sibling when one segment fails or the editor cancels
        stop = threading.Event()
        errors: list[BaseException] = []

        def relay() -> None:
            while not stop.is_set():
                if cancel.wait(0.1):
                    stop.set()

        watcher = threading.Thread(target=relay, daemon=True) if cancel is not None else None
        if watcher is not None:
            watcher.start()

        def work(item) -> None:
            if stop.is_set():
                return
            try:
                run_one(*item, stop)
            except BaseException as e:  # noqa: BLE001 - kept and raised on the main thread
                errors.append(e)
                stop.set()

        try:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hm-seg") as pool:
                list(pool.map(work, todo))
        finally:
            stop.set()
            if watcher is not None:
                watcher.join(timeout=1)
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if errors:
            # the segment that failed first; the siblings it stopped only report Cancelled
            real = [e for e in errors if not isinstance(e, Cancelled)]
            raise (real or errors)[0]

    timings["Dựng các đoạn"] = time.perf_counter() - t_seg
    # 4. concat + audio
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    if before_mux is not None:
        before_mux()
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    label = "Đang ghép các đoạn và âm thanh"
    report(video_share, label)
    t_mux = time.perf_counter()
    _concat_and_mux(ff, paths, audio, out_mp4, workdir, duration_s=total,
                    frames=round(total * Fraction(plan.fps)),
                    on_progress=lambda f: report(video_share + f * CONCAT_PROGRESS_SHARE, label),
                    cancel=cancel)
    timings["Ghép đoạn + âm thanh"] = time.perf_counter() - t_mux
    report(1.0, "Hoàn tất")
