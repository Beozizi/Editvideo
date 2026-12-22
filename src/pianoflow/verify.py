"""Output verification: colour self-test (before render), duration/frames/black/VMAF checks
(after render) and a Vietnamese text report."""
from __future__ import annotations

import logging
import math
import re
import subprocess
import time
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import Callable

from .ffmpeg import FFmpeg, FFmpegError
from .planner import Plan, timeline_length
from .render import (
    CROP_H_EXPR,
    CROP_W_EXPR,
    HW_PIX_FMT,
    TO_8BIT,
    _probe_stream,
    Backend,
    ColorTags,
    Segment,
    SegPiece,
    align_cut,
    continuation_in,
    continuation_len,
    count_frames,
    filter_path,
    phase_step,
    piece_filter,
    probe_color_tags,
    probe_source,
    segment_args,
)
from .sources import local_name
from .spec import (
    BLACK_MAX_S,
    COLOR_UV_TOL,
    DURATION_TOL_S,
    OUT_HEIGHT,
    OUT_WIDTH,
    VMAF_MIN,
)

log = logging.getLogger(__name__)

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_STEP_TIMEOUT_S = 600


class VerifyError(RuntimeError):
    pass


class _FFTimeout(FFmpegError):
    pass


_HW_FAIL = re.compile(r"cuda|cuvid|nvdec|hwaccel|hardware|hwdownload|scale_cuda|"
                      r"Failed setup for format|decoder|device", re.IGNORECASE)


@dataclass
class VerifyReport:
    ok: bool
    duration_s: float
    expected_s: float
    frames: int
    expected_frames: int
    black_intervals: list[tuple[float, float]] = field(default_factory=list)
    color_deltas: list[float] = field(default_factory=list)
    vmaf: float | None = None
    messages: list[str] = field(default_factory=list)


def _run_ff(ff: FFmpeg, args: list, timeout: float = _STEP_TIMEOUT_S) -> str:
    """Run ffmpeg with a hard timeout; return stderr (filters log there)."""
    cmd = [str(ff.ffmpeg), "-hide_banner", "-nostdin", "-nostats", "-y", *[str(a) for a in args]]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", creationflags=_NO_WINDOW, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise _FFTimeout(f"ffmpeg quá thời gian chờ ({timeout:.0f} s)") from e
    except OSError as e:
        raise FFmpegError(f"không chạy được ffmpeg: {e}") from e
    if r.returncode != 0:
        tail = "\n".join(r.stderr.splitlines()[-40:])
        raise FFmpegError(f"ffmpeg exited with code {r.returncode}", tail)
    return r.stderr


# ------------------------------------------------------------------------ black detection

_BLACK_RE = re.compile(r"black_start:(\d+(?:\.\d+)?)\s+black_end:(\d+(?:\.\d+)?)")


def black_timeout_s(duration_s: float) -> float:
    """Time allowed for reading the whole file once: 4 h covers a 3 h video; a longer video
    (the footage repeats, up to 12 h and more) gets one and a half times its length."""
    return max(4 * 3600.0, 1.5 * float(duration_s))


def detect_black(ff: FFmpeg, path: Path, duration_s: float = 0.0) -> list[tuple[float, float]]:
    """Black intervals >= 0.5 s on a 480-px-wide downscale (cheap on a 3 h 4K file)."""
    limit = black_timeout_s(duration_s)
    bd = "blackdetect=d=0.5:pix_th=0.05"
    try:  # GPU decode + scale: ~3.4x faster than CPU decode on 4K (measured)
        err = _run_ff(ff, ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-i", path,
                           "-an", "-vf", f"scale_cuda=480:-2,hwdownload,format=nv12,{bd}",
                           "-f", "null", "-"], timeout=limit)
    except _FFTimeout as e:
        raise VerifyError("Quá thời gian chờ khi dò đoạn đen (giải mã GPU); "
                          "không chạy lại bằng CPU.") from e
    except FFmpegError as e:
        if not _HW_FAIL.search(e.stderr_tail or ""):
            raise
        log.info("Giải mã GPU cho blackdetect lỗi (%s), dùng CPU.", e)
        err = _run_ff(ff, ["-i", path, "-an", "-vf", f"scale=480:-2,{bd}", "-f", "null", "-"],
                      timeout=limit)
    return [(float(a), float(b)) for a, b in _BLACK_RE.findall(err)]


def assert_color_ok(deltas: list[float]) -> None:
    """Abort the render when the GPU colour path deviates from the CPU reference."""
    worst = max(deltas, default=0.0)
    if worst > COLOR_UV_TOL:
        raise VerifyError(f"Sai lệch màu GPU so với tham chiếu: {worst:.2f} > {COLOR_UV_TOL:g} "
                          "(đơn vị 10-bit). Dừng dựng để tránh ra video sai màu.")


# ------------------------------------------------------------------------ verify_output

def verify_output(ff: FFmpeg, out_mp4: Path, plan: Plan, color_deltas: list[float],
                  vmaf_reference: tuple[Path, float] | None, *,
                  log: Callable[[str], None] | None = None,
                  timings: dict[str, float] | None = None) -> VerifyReport:
    """log: stage lines (Vietnamese) before each long step; timings: seconds per step.
    color_deltas: the self-test's samples, judged again here so the report carries them."""
    say = log or (lambda m: None)
    timings = timings if timings is not None else {}
    expected_s = float(plan.total_s or timeline_length(plan.items, plan.request.dissolve_s))
    fps = Fraction(plan.fps)
    expected_frames = round(expected_s * fps)
    msgs: list[str] = []
    ok = True

    info = ff.probe(out_mp4)
    dur = info.duration
    if abs(dur - expected_s) > DURATION_TOL_S:
        ok = False
        msgs.append(f"Sai thời lượng: file dài {dur:.2f} s, kế hoạch {expected_s:.2f} s "
                    f"(cho phép lệch ±{DURATION_TOL_S:g} s).")
    frames = count_frames(ff, out_mp4)
    if frames != expected_frames:
        ok = False
        msgs.append(f"Sai số khung hình: có {frames}, cần {expected_frames}.")

    say("Đang dò đoạn đen ...")
    t0 = time.perf_counter()
    black = detect_black(ff, out_mp4, duration_s=expected_s)
    timings["Dò đoạn đen"] = time.perf_counter() - t0
    bad = [(s, e) for s, e in black if e - s >= BLACK_MAX_S]
    for s, e in bad:
        ok = False
        msgs.append(f"Có đoạn đen {e - s:.2f} s tại {s:.2f} s.")

    worst = max(color_deltas, default=0.0)
    if worst > COLOR_UV_TOL:
        ok = False
        msgs.append(f"Sai lệch màu {worst:.2f} vượt ngưỡng {COLOR_UV_TOL:g} (đơn vị 10-bit).")

    vmaf: float | None = None
    if vmaf_reference is not None:
        if not ff.has_filter("libvmaf"):
            msgs.append("Bỏ qua kiểm tra VMAF: bản ffmpeg không có libvmaf.")
        else:
            say("Đang đo VMAF ...")
            t0 = time.perf_counter()
            try:
                vmaf = compute_vmaf(ff, out_mp4, *vmaf_reference)
            except (FFmpegError, VerifyError) as e:
                ok = False
                msgs.append(f"Không hoàn tất được kiểm tra VMAF: {e}")
            timings["VMAF"] = time.perf_counter() - t0
            if vmaf is not None and vmaf < VMAF_MIN:
                ok = False
                msgs.append(f"VMAF {vmaf:.2f} thấp hơn ngưỡng {VMAF_MIN:g}.")
    else:
        msgs.append("Không có bản tham chiếu VMAF, bỏ qua kiểm tra VMAF.")
    return VerifyReport(ok, dur, expected_s, frames, expected_frames, black,
                        list(color_deltas), vmaf, msgs)


# ------------------------------------------------------------------------ report

def write_report(report: VerifyReport, path: Path) -> None:
    r = report
    yn = lambda b: "đạt" if b else "KHÔNG đạt"  # noqa: E731
    lines = ["KẾT QUẢ: ĐẠT" if r.ok else "KẾT QUẢ: KHÔNG ĐẠT", ""]
    lines.append(f"Thời lượng: {r.duration_s:.2f} s (kế hoạch {r.expected_s:.2f} s, "
                 f"cho phép ±{DURATION_TOL_S:g} s) - "
                 f"{yn(abs(r.duration_s - r.expected_s) <= DURATION_TOL_S)}")
    lines.append(f"Số khung hình: {r.frames} (cần {r.expected_frames}) - "
                 f"{yn(r.frames == r.expected_frames)}")
    if r.black_intervals:
        lines.append(f"Đoạn đen: {len(r.black_intervals)} đoạn - KHÔNG đạt")
        for s, e in r.black_intervals:
            lines.append(f"  - từ {s:.2f} s đến {e:.2f} s ({e - s:.2f} s)")
    else:
        lines.append("Đoạn đen: không có - đạt")
    if r.color_deltas:
        w = max(r.color_deltas)
        lines.append(f"Màu: sai lệch U/V lớn nhất {w:.2f} (ngưỡng {COLOR_UV_TOL:g}, 10-bit) - "
                     f"{yn(w <= COLOR_UV_TOL)}")
        lines.append("  các mẫu: " + ", ".join(f"{d:.2f}" for d in r.color_deltas))
    else:
        lines.append("Màu: chưa đo (không có clip BT.709 để so GPU với CPU)")
    if r.vmaf is None:
        lines.append("VMAF: không đo")
    else:
        lines.append(f"VMAF: {r.vmaf:.2f} (tối thiểu {VMAF_MIN:g}) - {yn(r.vmaf >= VMAF_MIN)}")
    if r.messages:
        lines += ["", "Ghi chú:"] + [f"- {m}" for m in r.messages]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


# ------------------------------------------------------------------------ VMAF

_VMAF_RE = re.compile(r"VMAF score:\s*([0-9.]+)")
_VMAF_W, _VMAF_H = 1920, 1080  # both sides are scaled to the same size/format


def compute_vmaf(ff: FFmpeg, out_mp4: Path, ref: Path, start_s: float) -> float:
    """VMAF of the output span starting at start_s against the reference excerpt."""
    ref_dur = ff.probe(ref).duration
    seconds = max(0.1, ref_dur - 0.05)
    norm = f"scale={_VMAF_W}:{_VMAF_H}:flags=bicubic,format=yuv420p10le,setpts=PTS-STARTPTS"
    graph = f"[0:v]{norm}[d];[1:v]{norm}[r];[d][r]libvmaf=n_threads=8"
    # input seeking: only the excerpt is decoded, not the 3 h file from the start
    err = _run_ff(ff, ["-ss", f"{start_s:.6f}", "-t", f"{seconds:.6f}", "-i", out_mp4,
                       "-t", f"{seconds:.6f}", "-i", ref, "-filter_complex", graph, "-an",
                       "-f", "null", "-"], timeout=1800)
    m = _VMAF_RE.search(err)
    if not m:
        raise VerifyError("Không đọc được điểm VMAF từ ffmpeg.")
    return float(m.group(1))


# ------------------------------------------------------------------------ colour self-test

_UV_RE = re.compile(r"lavfi\.signalstats\.(UAVG|VAVG)=([0-9.]+)")


def _uv_avg(stderr: str) -> tuple[float, float]:
    vals = dict(_UV_RE.findall(stderr))
    if "UAVG" not in vals or "VAVG" not in vals:
        raise VerifyError("Không đo được màu (signalstats không trả kết quả).")
    return float(vals["UAVG"]), float(vals["VAVG"])


_STATS = "format=yuv420p10le,signalstats,metadata=print"


def _gpu_frame_uv(ff: FFmpeg, plan: Plan, idx: int, src: Path, t: float, lut: Path | None,
                  backend: Backend) -> tuple[float, float]:
    # the colour path alone: no legacy normalisation and no lighting (gamma stays 1.0)
    item = replace(plan.items[idx], norm_brightness=0.0, norm_temperature_k=0.0)
    piece = SegPiece(idx, src, t, t + 1.0, False)
    fps = Fraction(plan.fps)
    si = probe_source(ff, src)
    if backend == "vulkan":
        pre = ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk"]
        if si.gpu:
            pre += ["-threads", "1", "-hwaccel", "vulkan", "-hwaccel_output_format", "vulkan"]
        tail = f"hwdownload,format={HW_PIX_FMT}"
    else:
        pre = ["-init_hw_device", "cuda=cu", "-filter_hw_device", "cu"]
        if si.gpu:
            pre += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        tail = None
    chain = "setpts=PTS-STARTPTS," + piece_filter(piece, item, fps, lut, backend, si.tags,
                                                  gpu=si.gpu, full_range=si.full_range)
    if tail:
        chain += "," + tail
    err = _run_ff(ff, [*pre, "-ss", f"{t:.6f}", "-i", src, "-vf", f"{chain},{_STATS}",
                       "-frames:v", "1", "-an", "-f", "null", "-"], timeout=180)
    return _uv_avg(err)


def _cpu_frame_uv(ff: FFmpeg, src: Path, t: float, lut: Path | None) -> tuple[float, float]:
    si = probe_source(ff, src)
    tg = si.tags
    chain = [f"crop=w={CROP_W_EXPR}:h={CROP_H_EXPR}",  # same 16:9 centre crop as the render
             f"zscale=w={OUT_WIDTH}:h={OUT_HEIGHT}:primariesin={tg.primaries}"
             f":transferin={tg.transfer}:matrixin={tg.matrix}"
             f":rangein={'full' if si.full_range else 'limited'}"
             ":primaries=709:transfer=709:matrix=709:range=limited:filter=bilinear"]
    if lut is not None:
        chain.append(f"lut3d=file={filter_path(lut)}:interp=tetrahedral")
    chain.append(TO_8BIT)   # the output is 8-bit: compare the two paths at the same depth
    err = _run_ff(ff, ["-ss", f"{t:.6f}", "-i", src, "-vf",
                       ",".join(chain) + "," + _STATS, "-frames:v", "1", "-an", "-f", "null", "-"],
                  timeout=180)
    return _uv_avg(err)


def color_selftest(ff: FFmpeg, plan: Plan, src_root: Path, lut: Path | None,
                   backend: Backend, workdir: Path, n: int = 5,
                   log: Callable[[str], None] | None = None) -> list[float]:
    """max(|dU|,|dV|) (10-bit) between the GPU filter and a CPU zscale+lut3d reference,
    for up to n plan items spread across the timeline (frame at the middle of each item).

    Only sources tagged BT.709 (or untagged, which means BT.709) are sampled; libplacebo
    and zscale gamut-map wide-gamut (e.g. P3) sources differently, so those would fail the
    tolerance without any real error. Returns [] when the plan has no BT.709/untagged
    source (the caller reports the self-test as skipped)."""
    items = plan.items
    if not items or n <= 0:
        return []
    n = min(n, len(items))
    targets = [round(k * (len(items) - 1) / max(n - 1, 1)) for k in range(n)]
    tag_cache: dict[Path, bool] = {}

    def eligible(i: int) -> bool:
        src = Path(src_root) / local_name(items[i])
        if src not in tag_cache:
            if not src.is_file():
                raise VerifyError(f"Không đọc được file nguồn: {src}")
            tag_cache[src] = probe_color_tags(ff, src) == ColorTags()
        return tag_cache[src]

    chosen: list[int] = []
    for tgt in targets:
        # nearest eligible item to this spread position that is not already sampled
        for d in range(len(items)):
            hit = next((i for i in (tgt - d, tgt + d) if 0 <= i < len(items)
                        and i not in chosen and eligible(i)), None)
            if hit is not None:
                chosen.append(hit)
                break
        else:
            break  # no eligible item left anywhere
    Path(workdir).mkdir(parents=True, exist_ok=True)
    out: list[float] = []
    for k, i in enumerate(sorted(chosen), 1):
        it = items[i]
        src = Path(src_root) / local_name(it)
        t = it.src_in + (it.src_out - it.src_in) / 2
        gu, gv = _gpu_frame_uv(ff, plan, i, src, t, lut, backend)
        cu, cv = _cpu_frame_uv(ff, src, t, lut)
        delta = max(abs(gu - cu), abs(gv - cv))
        out.append(delta)
        if log is not None:
            # one line per sample, so a failing machine's log says which clip and how
            try:
                st = _probe_stream(ff, src)
                si = probe_source(ff, src)
                what = (f"{st.get('codec_name', '?')} {st.get('pix_fmt', '?')} "
                        f"{st.get('color_primaries') or '-'}/{st.get('color_transfer') or '-'}/"
                        f"{st.get('color_space') or '-'}{' full' if si.full_range else ''}"
                        f"{' GPU-decode' if si.gpu else ' CPU-decode'}")
            except Exception:  # noqa: BLE001 - the detail line must never fail the test
                what = "?"
            log(f"  Mẫu {k}: {Path(it.rel_path).name} ({what}): GPU U/V {gu:.1f}/{gv:.1f}, "
                f"CPU {cu:.1f}/{cv:.1f}, lệch {delta:.2f}")
    return out


# ------------------------------------------------------------------------ VMAF reference

def _reference_window(plan: Plan, start_s: float, seconds: float) -> tuple[float, int, float]:
    """(start, item index, source cut time): the excerpt start, clamped to the timeline,
    moved onto the output frame grid and inside a non-dissolve clip body, so the excerpt
    can begin with a plain piece (no dissolve-in)."""
    items = plan.items
    if not items:
        raise VerifyError("Kế hoạch không có clip nào.")
    fps = Fraction(plan.fps)
    dissolve_s = plan.request.dissolve_s
    total = timeline_length(items, dissolve_s)
    want = max(0.0, min(float(start_s), total - float(seconds)))
    want_f = want * float(fps)
    best: tuple[float, int, int, float] | None = None  # (penalty, f, idx, t0)
    t0 = 0.0
    for i, it in enumerate(items):
        length = it.src_out - it.src_in
        lo = t0 + (dissolve_s if i > 0 else 0.0)
        hi = t0 + length - (dissolve_s if i < len(items) - 1 else 0.0)
        lo_f, hi_f = math.ceil(lo * float(fps) - 1e-6), math.floor(hi * float(fps) + 1e-6)
        if lo_f <= hi_f:
            f = int(min(max(round(want_f), lo_f), hi_f))
            # same join rule as the real render (phase-exact start for mixed-fps clips)
            step = phase_step(it.src_fps, fps)
            shown = round(t0 * fps)
            f = align_cut(f, lo_f, hi_f, shown, step)
            late = max(0.0, f / float(fps) - (total - float(seconds)))  # prefer fitting
            # A frame-mixed clip (e.g. 23.976 in a 25 fps video) entered at a frame where
            # the two frame grids do not coincide is blended with other weights than in the
            # real render: the excerpt would score ~80 against a perfect output (measured).
            # Start the excerpt on a clip that needs no mixing, or on an exact instant.
            off_phase = (f - shown) % step != 0
            pen = abs(f - want_f) + 1e6 * late + (1e5 if off_phase else 0.0)
            if best is None or pen < best[0]:
                best = (pen, f, i, t0)
        t0 += length - dissolve_s
    if best is None:
        raise VerifyError("Không có clip nào đủ dài để lấy mẫu VMAF.")
    _, f, idx, t0 = best
    start = float(Fraction(f) / fps)
    return start, idx, continuation_in(items[idx], t0, f, fps)


def _reference_segment(plan: Plan, src_root: Path, start: float, idx: int, cut: float,
                       seconds: float) -> Segment:
    items = plan.items
    fps = Fraction(plan.fps)
    dissolve_s = plan.request.dissolve_s
    t0 = sum((it.src_out - it.src_in) - dissolve_s for it in items[:idx])
    # piece 0 is a continuation, exactly as at a segment join of the real render
    start_f = round(start * fps)
    src_out0 = cut + continuation_len(items[idx], t0, start_f, fps)
    pieces = [SegPiece(idx, Path(src_root) / local_name(items[idx]), cut, src_out0, False)]
    end = src_out0 - cut  # output time (relative to start) where piece 0 ends
    j = idx
    # the next item is visible from its dissolve start (end - dissolve_s), not from end
    while end - dissolve_s < seconds + 1e-6 and j + 1 < len(items):
        j += 1
        it = items[j]
        pieces.append(SegPiece(j, Path(src_root) / local_name(it), it.src_in, it.src_out, True))
        end += (it.src_out - it.src_in) - dissolve_s
    return Segment(0, pieces, float(Fraction(round(min(seconds, end) * fps)) / fps), start_f)


def render_vmaf_reference(ff: FFmpeg, plan: Plan, src_root: Path, lut: Path | None,
                          backend: Backend, workdir: Path, start_s: float = 60.0,
                          seconds: float = 10.0) -> tuple[Path, float]:
    """Near-lossless excerpt [start, start+seconds) of the output timeline, rendered with
    the same graph as the real render. Returns (file, actual start)."""
    start, idx, cut = _reference_window(plan, start_s, seconds)
    seg = _reference_segment(plan, src_root, start, idx, cut, seconds)
    for p in seg.pieces:
        if not p.path.is_file():
            raise VerifyError(f"Không đọc được file nguồn: {p.path}")
    Path(workdir).mkdir(parents=True, exist_ok=True)
    out = Path(workdir) / f"vmaf_ref_{start:.3f}.mp4"
    info = {p.path: probe_source(ff, p.path) for p in seg.pieces}
    # near-lossless, same 8-bit frames as the real output; the codec of the reference does
    # not matter to VMAF, HEVC keeps the excerpt small
    if backend == "vulkan":
        enc = ["-c:v", "hevc_vulkan", "-rc_mode", "cqp", "-qp", "4", "-profile:v", "main"]
    else:
        enc = ["-c:v", "hevc_nvenc", "-preset", "p5", "-rc", "constqp", "-qp", "4",
               "-profile:v", "main"]
    args = segment_args(seg, plan, lut, backend, out, encoder_args=enc, info=info)
    ff.run(args, duration_s=seg.duration_s)
    return out, start
