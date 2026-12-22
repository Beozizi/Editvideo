"""Vietnamese command line: scan, score, plan, render.

Exit codes: 0 ok, 1 error / verification failed, 2 shortfall (plan too short or not
enough music), 130 cancelled with Ctrl+C (finished segments are kept for resume).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
import re
import sys
import threading
import time
import traceback
import zlib
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

from . import fetch, intro, lighting, music, render, review, sources, verify, xmlexport
from .catalog import Catalog, scan_library
from .config import Settings, load_settings, scratch_path
from .ffmpeg import Cancelled, FFmpeg, FFmpegError
from .names import validate_video_name
from .planner import Plan, PlanRequest, build_plan, count_low_res
from .shared import SharedStore
from .spec import AUDIO_PAD_S, DEFAULT_DURATION_S
from .techscore import score_catalog, shared_scores

EXIT_OK, EXIT_ERR, EXIT_SHORT, EXIT_CANCEL = 0, 1, 2, 130
# The final mux uses -shortest: the audio bed must outlast the last video frame
# (round(total * fps) frames can end up to half a frame after total_s).


class CliError(RuntimeError):
    """A user-facing error: printed as-is, exit code 1."""


def say(msg: str = "") -> None:
    print(msg, flush=True)


def _fmt_hms(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def parse_duration(text: str) -> float:
    """'H:MM:SS', 'M:SS' or plain seconds -> seconds (> 0)."""
    parts = text.strip().split(":")
    if not 1 <= len(parts) <= 3:
        raise ValueError(f"Thời lượng không hợp lệ: {text!r} (dạng H:MM:SS)")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        raise ValueError(f"Thời lượng không hợp lệ: {text!r} (dạng H:MM:SS)") from None
    secs = 0.0
    for n in nums:
        if n < 0:
            raise ValueError(f"Thời lượng không hợp lệ: {text!r}")
        secs = secs * 60 + n
    if secs <= 0:
        raise ValueError(f"Thời lượng phải lớn hơn 0: {text!r}")
    return secs


def _music_seed(name: str) -> int:
    return zlib.crc32(name.encode("utf-8"))


def _settings(args) -> Settings:
    cfg = Path(args.config)
    if not cfg.is_file():
        raise CliError(f"Không tìm thấy file cấu hình: {cfg}")
    try:
        return load_settings(cfg)
    except (OSError, ValueError, KeyError) as e:
        raise CliError(f"File cấu hình lỗi ({cfg}): {e}") from e


def _load(args) -> tuple[Settings, FFmpeg]:
    settings = _settings(args)
    ff = FFmpeg(settings.ffmpeg_dir)
    if not ff.ffmpeg.is_file() or not ff.ffprobe.is_file():
        raise CliError(f"Không thấy ffmpeg.exe / ffprobe.exe trong {settings.ffmpeg_dir}. "
                       "Cài bản ffmpeg full build rồi sửa 'ffmpeg_dir' trong cấu hình.")
    return settings, ff


# ------------------------------------------------------------------ scan / score

def cmd_scan(args) -> int:
    settings, ff = _load(args)
    libraries = sources.libraries(settings)
    only = set(args.only) if args.only else None
    selected = [lib for lib in libraries
                if only is None or any(lib.raw_topic(t) is not None for t in only)]
    if len(libraries) == 1 and not libraries[0].root.is_dir():
        raise CliError(f"Không truy cập được thư viện footage: {libraries[0].root}")
    cat = Catalog(settings.cache_db)
    try:
        say(f"Đang quét thư viện {', '.join(str(lib.root) for lib in selected)}"
            + (f" (các thư mục: {', '.join(sorted(only))})" if only else "") + " ...")
        st = scan_library(ff, libraries, cat, say, only)
        say(f"Xong quét: {st.added} clip mới, {st.updated} cập nhật, "
            f"{st.unchanged} không đổi, {st.skipped} bỏ qua.")
        if st.removed:
            say(f"Đã bỏ {st.removed} clip không còn trong thư viện.")
        if st.orphaned:
            say(f"Đã bỏ {st.orphaned} dòng trùng: cùng file đó từng được quét theo một đường dẫn "
                "khác (do đổi thư mục footage).")
        counts = {t: n for t, (n, _) in cat.topic_counts().items()
                  if any(lib.raw_topic(t) is not None for lib in libraries)}
        say(f"Tổng trong danh mục: {sum(counts.values())} clip, chủ đề: {', '.join(counts)}")
    finally:
        cat.close()
    return EXIT_OK


def cmd_score(args) -> int:
    settings, ff = _load(args)
    only = set(args.only) if getattr(args, "only", None) else None
    cat = Catalog(settings.cache_db)
    try:
        locate = sources.resolver(settings)
        libs = sources.libraries(settings)
        groups = []
        topics = only if only is not None else set(cat.topics())
        for lib in libs:
            subset = {t for t in topics if lib.raw_topic(t) is not None}
            if subset:
                groups.append((lib, subset))
        active = set().union(*(subset for _, subset in groups))
        if only and active != only:
            raise CliError("Nguồn footage đã thay đổi. Hãy cập nhật danh sách thư mục.")
        hits = sum(shared_scores(ff, cat, lib.root, subset, publish=False, path_of=locate)
                   for lib, subset in groups)
        if hits:
            say(f"Dùng lại điểm phân tích của {hits} clip từ bộ nhớ đệm chung.")
        todo = sum(r.topic in active for r in cat.needs_score())
        say(f"Cần chấm điểm {todo} clip ...")

        def progress(i: int, n: int) -> None:
            say(f"  [{(i - 1) * 100 // n:3d}%] Đang chấm điểm clip {i}/{n}")

        n = score_catalog(ff, cat, settings.library_root, say, active, progress,
                          path_of=locate, settings=settings)
        for lib, subset in groups:
            shared_scores(ff, cat, lib.root, subset, publish=True, path_of=locate)
        say(f"Xong chấm điểm: {n}/{todo} clip.")
        if todo and n == 0:
            raise CliError(f"Không chấm được clip nào trong {todo} clip. Kiểm tra ổ mạng tới thư "
                           "mục footage rồi làm lại.")
        if n < todo:
            say(f"CẢNH BÁO: không chấm được {todo - n}/{todo} clip (file hỏng hoặc NAS chập "
                "chờn); các clip đó chưa dùng được. Lập lại timeline để chấm lại.")
    finally:
        cat.close()
    return EXIT_OK


# ------------------------------------------------------------------ plan

_music_to_dict = music.plan_to_dict
_music_from_dict = music.plan_from_dict


def _shortfall_lines(plan: Plan, mp: music.MusicPlan) -> list[str]:
    lines = []
    if plan.shortfall_s > 0:
        lines.append(f"CẢNH BÁO: footage thiếu {_fmt_hms(plan.shortfall_s)} "
                     f"(cần {_fmt_hms(plan.request.duration_s)}, chỉ đủ "
                     f"{_fmt_hms(plan.total_s)}). Thêm footage, thêm chủ đề "
                     "hoặc giảm thời lượng.")
    if not mp.tracks:
        lines.append("CẢNH BÁO: thư mục nhạc không có bài nào dùng được (kể cả trong thư mục con). "
                     "Hãy chọn thư mục có file nhạc rồi lập lại timeline.")
    elif mp.shortfall_s > 0:
        lines.append(f"CẢNH BÁO: nhạc thiếu {_fmt_hms(mp.shortfall_s)} (có {len(mp.tracks)} bài, "
                     f"tổng {_fmt_hms(mp.total_s)}). Thêm bài nhạc vào thư mục nhạc.")
    return lines


def cmd_plan(args) -> int:
    settings, ff = _load(args)
    try:
        args.name = validate_video_name(args.name.strip())
    except ValueError as e:
        raise CliError(str(e)) from e
    if getattr(args, "topics_json", None):
        topics = json.loads(args.topics_json)
        if not isinstance(topics, list) or not all(isinstance(t, str) and t.strip() for t in topics):
            raise CliError("Danh sách chủ đề không hợp lệ.")
    else:
        topics = [t.strip() for t in args.topics.split(",") if t.strip()]
    if not topics:
        raise CliError("Chưa chọn chủ đề (--topics \"A,B\").")
    try:
        duration = parse_duration(args.duration) if args.duration else float(DEFAULT_DURATION_S)
    except ValueError as e:
        raise CliError(str(e)) from e
    lut = Path(args.lut).resolve() if args.lut else None
    if lut is not None and not lut.is_file():
        raise CliError(f"Không tìm thấy file LUT: {lut}")
    music_dir = Path(args.music).resolve()
    if not music_dir.is_dir():
        raise CliError(f"Không tìm thấy thư mục nhạc: {music_dir}")

    cat = Catalog(settings.cache_db)
    try:
        libs = sources.libraries(settings)
        known = [t for t in cat.topics() if any(lib.raw_topic(t) is not None for lib in libs)]
        unknown = [t for t in topics if t not in known]
        if unknown:
            raise CliError(f"Chưa có clip nào của thư mục: {', '.join(unknown)} (thư mục trống, "
                           "không đọc được, hoặc chưa quét). Các thư mục đã quét: "
                           f"{', '.join(known) or '(chưa có)'}")
        clips = sources.active_clips(settings, cat.by_topics(topics))
    finally:
        cat.close()
    if args.no_shared:
        say("CẢNH BÁO: --no-shared — BỎ QUA đánh giá/loại clip và lịch sử dùng clip của máy "
            "này. Kế hoạch này có thể chọn clip đã bị loại hoặc vừa dùng ở video khác.")
        ratings, last_used, past_pairs = {}, {}, set()
    else:
        shared = SharedStore(settings.history_dir, settings.machine_name)
        ratings, last_used = shared.ratings(), shared.last_used()
        # a re-plan of the same video must not be steered away from its own earlier order
        past_pairs = review.past_pairs([u for u in shared.usages() if u[0] != args.name])
    req = PlanRequest(name=args.name, topics=topics, theme_text=args.theme, duration_s=duration,
                      lut=str(lut) if lut else None, music_dir=str(music_dir),
                      beauty=not args.no_beauty,
                      dissolve_s=getattr(args, "dissolve", 1.0),
                      lighting=lighting.controls(json.loads(args.lighting_json)
                                                 if getattr(args, "lighting_json", None) else None),
                      intro=json.loads(args.intro_json) if getattr(args, "intro_json", None) else None)
    intro.validate_saved(req.intro, req.beauty)
    plan = build_plan(req, clips, ratings, last_used, settings.weights,
                      now=datetime.now(timezone.utc), past_pairs=set(past_pairs))
    if req.intro and not plan.beauty_count:
        raise CliError("Chưa có clip Phần đẹp để đặt intro. Hãy chọn thêm footage.")
    low_res = count_low_res(clips)
    if low_res:
        say(f"Loại {low_res} clip có độ phân giải dưới 3840×2160 (không phóng to footage).")
    head = f"phần đẹp {plan.beauty_count} clip" if req.beauty else "không có phần đẹp"
    say(f"Kế hoạch '{args.name}': {len(plan.items)} clip, {head}, "
        f"{len(plan.rounds)} lượt trộn, tổng {_fmt_hms(plan.total_s)}, {float(plan.fps):.3f} fps.")
    say("Đang đo âm lượng các bài nhạc ...")
    music_len = (plan.total_s if plan.items else duration) + AUDIO_PAD_S
    mp = music.prepare_music(ff, music_dir, music_len, _music_seed(args.name), say)
    say(f"Nhạc: {len(mp.tracks)} bài, tổng {_fmt_hms(mp.total_s)}.")

    doc = json.loads(plan.to_json())
    doc["music"] = _music_to_dict(mp)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    say(f"Đã lưu kế hoạch: {out}")
    warnings = _shortfall_lines(plan, mp)
    for w in warnings:
        say(w)
    return EXIT_SHORT if warnings else EXIT_OK


# ------------------------------------------------------------------ render

class _Progress:
    """Prints one line per stage change and every 5 %."""

    def __init__(self) -> None:
        self.label = None
        self.pct = -100

    def __call__(self, frac: float, label: str) -> None:
        pct = int(frac * 100)
        if label != self.label or pct >= self.pct + 5:
            self.label, self.pct = label, pct
            say(f"  [{pct:3d}%] {label}")


def _read_plan(path: Path) -> tuple[Plan, dict | None]:
    try:
        text = path.read_text(encoding="utf-8")
        return Plan.from_json(text), json.loads(text).get("music")
    except OSError as e:
        raise CliError(f"Không đọc được file kế hoạch {path}: {e}") from e
    except (ValueError, KeyError, TypeError) as e:
        raise CliError(f"File kế hoạch hỏng ({path}): {e}") from e


def _env_number(name: str, kind, low, high):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = kind(raw)
    except ValueError as e:
        raise CliError(f"{name} phải là số ({raw!r}).") from e
    if not low <= value <= high:
        raise CliError(f"{name} phải từ {low:g} đến {high:g}.")
    return value


def _render_workers(args, backend: str) -> int:
    """--workers, else HM_RENDER_WORKERS, else the backend's default (render.default_workers)."""
    chosen = getattr(args, "workers", None) or _env_number("HM_RENDER_WORKERS", int, 1, 8)
    if chosen is not None and not 1 <= chosen <= 8:
        raise CliError("--workers phải từ 1 đến 8.")
    return int(chosen or render.default_workers(backend))


def _segment_seconds(args) -> float:
    """--segment-s, else HM_SEGMENT_S, else SEGMENT_TARGET_S (engine tests and tuning only)."""
    chosen = getattr(args, "segment_s", None) or _env_number("HM_SEGMENT_S", float, 30, 3600)
    if chosen is not None and not 30 <= chosen <= 3600:
        raise CliError("--segment-s phải từ 30 đến 3600 giây.")
    return float(chosen or render.SEGMENT_TARGET_S)


def _clean_work(work: Path) -> None:
    """After successful verification, remove only the tool's working files."""
    if work.is_symlink() or work.is_junction():
        return
    try:
        files = [work / name for name in ("render.sig", "nhac.m4a", "nhac.m4a.sig")]
        for segment in render._segment_files(work):
            if render._read_receipt(segment):
                files.extend([segment, segment.with_suffix(".hm.json")])
        ref = work / "vmaf"
        if not ref.is_symlink() and not ref.is_junction():
            files.extend(p for p in ref.glob("vmaf_ref_*.mp4")
                         if re.fullmatch(r"vmaf_ref_\d+\.\d{3}\.mp4", p.name))
        for p in files:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                continue
        for folder in (ref, work / "selftest", work):
            try:
                folder.rmdir()
            except OSError:
                pass
    except OSError:
        say("Còn file tạm chưa dọn được. Video đã xuất vẫn được giữ nguyên.")


def cmd_render(args, timings: dict[str, float] | None = None) -> int:
    """timings (optional): filled with seconds per stage (also used by tools/dryrun_3h.py)."""
    settings, ff = _load(args)
    plan, music_doc = _read_plan(Path(args.plan))
    req = plan.request
    intro.validate_saved(req.intro, req.beauty and plan.beauty_count > 0)
    intro.resolve_key(ff, req.intro)
    if not plan.items:
        raise CliError("Kế hoạch không có clip nào để dựng.")
    if plan.shortfall_s > 0 and not args.allow_short:
        say(f"Kế hoạch thiếu {_fmt_hms(plan.shortfall_s)} footage (chỉ có "
            f"{_fmt_hms(plan.total_s)}). Không dựng. Thêm --allow-short để vẫn dựng bản ngắn hơn.")
        return EXIT_SHORT
    fps = Fraction(plan.fps)
    video_end = max(plan.total_s, float(round(plan.total_s * fps) / fps))
    audio_len = video_end + AUDIO_PAD_S
    if music_doc is not None:
        mp = _music_from_dict(music_doc)
    else:
        if not req.music_dir:
            raise CliError("Kế hoạch không có thư mục nhạc.")
        mp = music.prepare_music(ff, Path(req.music_dir), audio_len, _music_seed(req.name), say)
    if not mp.tracks or mp.total_s + 1e-6 < audio_len:
        say(f"Nhạc thiếu {audio_len - mp.total_s:.1f} s so với video. Thêm bài nhạc rồi "
            "chạy lại lệnh plan.")
        return EXIT_SHORT

    lut = Path(req.lut) if req.lut else None
    if lut is not None and not lut.is_file():
        raise CliError(f"Không tìm thấy file LUT: {lut}")
    try:
        validate_video_name(req.name)
    except ValueError as e:
        raise CliError(f"{e} Sửa tên trong file kế hoạch hoặc lập lại kế hoạch.") from e
    out_root = Path(settings.output_root).resolve()
    out_dir = Path(settings.output_root) / req.name
    if not out_dir.resolve().is_relative_to(out_root):
        raise CliError(f"Thư mục xuất {out_dir} nằm ngoài output_root ({out_root}).")
    out_mp4 = out_dir / f"{req.name}.mp4"
    work = scratch_path(settings.work_root, out_mp4, "render", settings.library_roots or settings.library_root)
    report_path = out_dir / f"{req.name}_baocao.txt"
    if out_mp4.is_file() and _report_passed(report_path) and not args.overwrite:
        raise CliError(f"Video '{req.name}' đã dựng xong và ĐẠT kiểm tra ({out_mp4}). Không ghi "
                       "đè. Thêm --overwrite nếu thật sự muốn dựng lại, hoặc đặt tên khác.")
    xml_path = out_dir / f"{req.name}.xml"
    cancel = threading.Event()
    if timings is None:
        timings = {}
    t_all = time.perf_counter()
    cache = sources.pool_dir(settings)
    try:
        # 0. originals: copy what this video uses from the NAS to this machine
        say("Đang chép các clip đã chọn từ thư mục footage ...")
        t0 = time.perf_counter()
        nas_of = sources.resolver(settings)
        try:
            got = fetch.fetch(
                fetch.jobs(plan, cache, lambda it: nas_of(it.rel_path), _catalog_sizes(settings)),
                reserve=render.disk_reserve(out_dir, work, plan.total_s),
                on_progress=_Progress(), cancel=cancel,
                legacy=sources.legacy_dir(settings, req.name))
        except fetch.FetchError as e:
            say(f"Lỗi: {e}")
            return EXIT_ERR
        say(f"  Nguồn: chép {got.copied} file ({got.bytes_copied / 1e9:.1f} GB), dùng lại "
            f"{got.reused} file đã có trên máy.")
        if got.evicted:
            say(f"  Đã xóa {got.evicted} nguồn tạm cũ ({got.bytes_evicted / 1e9:.1f} GB) để lấy chỗ.")
        say(f"  Nguồn tạm được giữ trong {cache} cho các video sau; khi ổ thiếu chỗ, app tự xóa "
            "bản ít dùng nhất.")
        timings["Tải nguồn"] = time.perf_counter() - t0
        if got.bytes_copied:
            say(f"Tốc độ tải trung bình {got.bytes_copied / 1e6 / max(0.001, timings['Tải nguồn']):.1f} MB/s.")

        lighting.prepare(ff, plan, cache, say, settings=settings)
        say(f"Chuyển cảnh giữa các clip: hòa tan {req.dissolve_s:g} giây.")
        if req.intro and req.intro.get("video_key"):
            say("Đã tách nền xanh lá của video intro.")
        # 1. Select a compatible backend. Grading is the editor's decision.
        if args.backend == "auto":
            first = cache / sources.local_name(plan.items[0])
            if not first.is_file():
                raise CliError(f"Không đọc được file nguồn: {first}")
            # the test render needs a source the GPU decodes; a video of ProRes only has none
            local = list(dict.fromkeys(cache / sources.local_name(it) for it in plan.items))
            sample = next((f for f in local[:_BACKEND_PROBES] if render.probe_source(ff, f).gpu),
                          None)
            backend = render.detect_backend(ff, sample)
        else:
            backend = args.backend
        say(f"Chế độ dựng: {'Vulkan (GPU)' if backend == 'vulkan' else 'CUDA + CPU'}")
        say(f"LUT do người dựng chọn: {lut.name}" if lut else "Không áp dụng LUT.")
        workers = _render_workers(args, backend)
        segment_s = _segment_seconds(args)
        if workers > 1:
            say(f"Dựng {workers} cụm song song, mỗi cụm khoảng {segment_s / 60:g} phút.")
        # colour self-test: the GPU path against a CPU reference, before the long render
        # (VMAF cannot catch a colour error, its reference is rendered by the same graph)
        say("Đang tự kiểm tra màu ...")
        t0 = time.perf_counter()

        def colour_check(mode: str) -> list[float]:
            got = verify.color_selftest(ff, plan, cache, lut, mode, work / "selftest", log=say)
            verify.assert_color_ok(got)
            return got

        try:
            deltas = colour_check(backend)
        except verify.VerifyError as e:
            if backend != "vulkan":
                say(f"Lỗi: {e}")
                return EXIT_ERR
            # A GPU/driver whose Vulkan colour path deviates (seen on one RTX 3060): the
            # CUDA + CPU path computes colour on the CPU, so try it before giving up.
            say(f"CẢNH BÁO: {e}")
            say("Đang thử lại bằng chế độ CUDA + CPU (màu tính trên CPU, dựng chậm hơn) ...")
            try:
                backend = "cuda_cpu"
                deltas = colour_check(backend)
            except verify.VerifyError as e2:
                say(f"Lỗi: {e2}")
                return EXIT_ERR
            say("Chế độ dựng: CUDA + CPU (Vulkan lệch màu trên máy này)")
        timings["Tự kiểm tra màu"] = time.perf_counter() - t0
        if deltas:
            say(f"  Sai lệch màu lớn nhất: {max(deltas, default=0.0):.2f} (đơn vị 10-bit)")
        else:
            say("  Lưu ý: bỏ qua tự kiểm tra màu — kế hoạch không có clip nào gắn thẻ màu "
                "BT.709 hoặc không gắn thẻ (ví dụ toàn clip P3).")

        # 2. audio bed + segmented render
        t0 = time.perf_counter()
        audio = work / "nhac.m4a"
        work.mkdir(parents=True, exist_ok=True)
        bed_sig = music.bed_signature(mp, audio_len, video_end)
        reuse = music.reusable_bed(ff, audio, bed_sig, min(audio_len, mp.total_s))
        overlap = (not reuse and plan.total_s >= 600 and backend == "vulkan"
                   and (os.process_cpu_count() or 1) >= 8
                   and os.environ.get("HM_PARALLEL_AUDIO", "1") != "0")

        def build_bed():
            start = time.perf_counter()
            (work / "nhac.m4a.sig").unlink(missing_ok=True)
            music.build_audio(ff, mp, audio_len, audio, cancel=cancel, fade_end_s=video_end)
            music.write_bed_signature(audio, bed_sig)
            return time.perf_counter() - start

        # Render each stream independently, but never mux until the complete bed is ready.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="hm-audio") as pool:
            future = None
            if reuse:
                say("Dùng lại nhạc nền đã dựng ở lần chạy trước.")
                timings["Dựng nhạc"] = time.perf_counter() - t0
            elif overlap:
                say("Đang dựng nhạc nền song song với hình ảnh ...")
                future = pool.submit(build_bed)
            else:
                say("Đang dựng nhạc nền ...")
                timings["Dựng nhạc"] = build_bed()
            progress = _Progress()

            def check_audio(frac, label):
                if future and future.done():
                    future.result()
                progress(frac, label)

            def wait_audio():
                if future:
                    if not future.done():
                        say("Đang chờ nhạc nền hoàn tất trước khi ghép ...")
                    timings["Dựng nhạc (song song)"] = future.result()

            t0 = time.perf_counter()
            try:
                say(f"Đang dựng video {_fmt_hms(plan.total_s)} ({len(plan.items)} clip) ...")
                render.render_plan(ff, plan, cache, lut, audio, out_mp4, work, backend,
                                   on_progress=check_audio, cancel=cancel, timings=timings,
                                   before_mux=wait_audio, workers=workers,
                                   segment_target_s=segment_s)
            except BaseException:
                cancel.set()
                raise
            timings["Dựng video (gồm ghép)"] = time.perf_counter() - t0
    except (KeyboardInterrupt, Cancelled):
        cancel.set()
        say("")
        say("Đã dừng theo yêu cầu (Ctrl+C). Các đoạn đã dựng xong được giữ lại; chạy lại "
            "đúng lệnh render này để tiếp tục từ chỗ dừng.")
        return EXIT_CANCEL

    # 3. verification (never fatal to the program: a failure is written to the report)
    say("Đang kiểm tra thành phẩm (thời lượng, khung hình, đoạn đen, VMAF) ...")
    t0 = time.perf_counter()
    report = _verify(ff, plan, cache, lut, backend, work, out_mp4, deltas, timings)
    timings["Kiểm tra (tổng)"] = time.perf_counter() - t0
    say("Đang ghi báo cáo ...")
    verify.write_report(report, report_path)

    # 4. Premiere XML (non-fatal)
    say("Đang xuất file XML cho Premiere ...")
    t0 = time.perf_counter()
    try:
        xmlexport.export_xmeml(plan, mp, sources.footage_root(settings), xml_path,
                               path_of=sources.resolver(settings))
    except Exception as e:  # noqa: BLE001 - the MP4 and report are still valid
        say(f"Cảnh báo: không xuất được file XML cho Premiere ({e}). Video và báo cáo vẫn dùng được.")
    timings["Xuất XML"] = time.perf_counter() - t0
    timings["Tổng"] = time.perf_counter() - t_all
    _append_timings(report_path, timings)
    for k, v in timings.items():
        say(f"  {k}: {v:.1f} s")

    if not report.ok:
        say(f"KẾT QUẢ: KHÔNG ĐẠT. Xem báo cáo: {report_path}")
        for m in report.messages:
            say(f"  - {m}")
        return EXIT_ERR
    if getattr(args, "no_usage", False):  # tools/dryrun_3h.py: engine test, never published
        say("Không ghi lịch sử dùng clip (chạy thử engine).")
        _clean_work(work)
        say(f"KẾT QUẢ: ĐẠT. Thành phẩm trong {out_dir}")
        return EXIT_OK
    try:
        SharedStore(settings.history_dir, settings.machine_name).add_usage(
            req.name, [it.clip_id for it in plan.items])
    except Exception as e:  # noqa: BLE001 - the video itself is finished and verified
        say(f"Cảnh báo: không ghi được lịch sử dùng clip vào {settings.history_dir} ({e}). "
            "Video vẫn ĐẠT, nhưng các video sau có thể chọn lại các clip này.")
    _clean_work(work)
    say(f"KẾT QUẢ: ĐẠT. Thành phẩm trong {out_dir}")
    return EXIT_OK


_BACKEND_PROBES = 20  # sources looked at to find one for the backend test


def _catalog_sizes(settings) -> dict[str, int]:
    """Size of every clip as the catalog of this machine has it ({} without a catalog)."""
    if not Path(settings.cache_db).is_file():
        return {}
    cat = Catalog(settings.cache_db)
    try:
        return {r.clip_id: r.size for r in cat.all()}
    finally:
        cat.close()


def _report_passed(path: Path) -> bool:
    try:
        with open(path, encoding="utf-8") as f:
            return f.readline().strip() == "KẾT QUẢ: ĐẠT"
    except OSError:
        return False


def _verify(ff, plan, src_root, lut, backend, work, out_mp4, deltas,
            timings: dict[str, float] | None = None) -> verify.VerifyReport:
    timings = timings if timings is not None else {}
    notes: list[str] = []
    ref = None
    say("Đang dựng bản tham chiếu VMAF ...")
    t0 = time.perf_counter()
    try:
        ref = verify.render_vmaf_reference(ff, plan, src_root, lut, backend, work / "vmaf")
    except (verify.VerifyError, FFmpegError) as e:
        notes.append(f"Không dựng được bản tham chiếu VMAF: {e}")
    timings["Bản tham chiếu VMAF"] = time.perf_counter() - t0
    try:
        rep = verify.verify_output(ff, out_mp4, plan, deltas, ref, log=say, timings=timings)
    except (verify.VerifyError, FFmpegError) as e:
        rep = verify.VerifyReport(False, 0.0, plan.total_s, -1, 0, color_deltas=list(deltas),
                                  messages=[f"Không kiểm tra xong thành phẩm: {e}"])
    if notes:
        rep.ok = False
        rep.messages = notes + rep.messages
    return rep


def _append_timings(path: Path, timings: dict[str, float]) -> None:
    lines = ["", "Thời gian xử lý:"] + [f"- {k}: {v:.1f} s" for k, v in timings.items()]
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# ------------------------------------------------------------------ main

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pianoflow",
                                description="Render Video HM: tự dựng video piano 4K dài từ thư viện footage.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default="config.toml",
                        help="file cấu hình TOML (mặc định: config.toml)")
    sub = p.add_subparsers(dest="command", required=True, metavar="LỆNH")

    s = sub.add_parser("scan", parents=[common], help="quét thư viện footage vào danh mục")
    s.add_argument("--only", action="append", metavar="THƯ_MỤC",
                   help="chỉ quét thư mục này (lặp lại được); mặc định: tất cả")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("score", parents=[common], help="chấm điểm kỹ thuật các clip")
    s.add_argument("--only", action="append", metavar="THƯ_MỤC",
                   help="chỉ chấm clip của thư mục này (lặp lại được); mặc định: tất cả")
    s.set_defaults(func=cmd_score)

    s = sub.add_parser("plan", parents=[common], help="lập kế hoạch một video")
    s.add_argument("--name", required=True, help="tên video (cũng là tên thư mục xuất)")
    topic_args = s.add_mutually_exclusive_group(required=True)
    topic_args.add_argument("--topics", help='các chủ đề, cách nhau dấu phẩy: "A,B"')
    topic_args.add_argument("--topics-json", help=argparse.SUPPRESS)
    s.add_argument("--theme", default="", help="mô tả chủ đề video")
    s.add_argument("--duration", default=None, help="thời lượng H:MM:SS (mặc định 3:00:00)")
    s.add_argument("--lut", default=None, help="file LUT .cube (tùy chọn)")
    s.add_argument("--music", required=True, help="thư mục nhạc")
    s.add_argument("-o", "--output", required=True, help="file kế hoạch .json để lưu")
    s.add_argument("--intro-json", help=argparse.SUPPRESS)
    s.add_argument("--lighting-json", help=argparse.SUPPRESS)
    s.add_argument("--dissolve", type=float, default=1.0, choices=(.5, 1., 1.5),
                   help="thời gian hòa tan giữa hai clip, tính bằng giây")
    s.add_argument("--no-beauty", action="store_true",
                   help="không xếp phần đẹp ở đầu: video chỉ gồm các lượt trộn (bản 2)")
    s.add_argument("--no-shared", action="store_true",
                   help="bỏ qua đánh giá và lịch sử dùng clip của máy này")
    s.set_defaults(func=cmd_plan)

    s = sub.add_parser("render", parents=[common], help="dựng video từ file kế hoạch")
    s.add_argument("plan", help="file kế hoạch .json")
    s.add_argument("--backend", choices=["auto", "vulkan", "cuda_cpu"], default="auto",
                   help="chế độ GPU (mặc định: tự chọn)")
    s.add_argument("--workers", type=int, default=None,
                   help="số cụm dựng song song trên GPU (mặc định theo máy; thử bằng "
                        "tools/dryrun_3h.py trước khi tăng)")
    s.add_argument("--segment-s", type=float, default=None, help=argparse.SUPPRESS)
    s.add_argument("--allow-short", action="store_true",
                   help="vẫn dựng khi footage không đủ thời lượng yêu cầu")
    s.add_argument("--overwrite", action="store_true",
                   help="dựng lại và ghi đè video đã dựng xong (báo cáo ĐẠT)")
    s.set_defaults(func=cmd_render)
    return p


def _utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_console()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except CliError as e:
        say(f"Lỗi: {e}")
        return EXIT_ERR
    except KeyboardInterrupt:
        say("Đã dừng theo yêu cầu (Ctrl+C).")
        return EXIT_CANCEL
    except (render.RenderError, verify.VerifyError, FFmpegError, ValueError, OSError) as e:
        detail = getattr(e, "stderr_tail", "") or ""
        say(f"Lỗi: {e}")
        if detail.strip():
            say(detail.strip().splitlines()[-1])
        return EXIT_ERR
    except Exception as e:  # noqa: BLE001 - never show a raw English traceback
        say(f"Lỗi không mong muốn: {type(e).__name__}: {e}")
        log_path = _write_crash_log(args, e)
        if log_path is not None:
            say(f"Chi tiết lỗi đã được ghi vào: {log_path} (gửi file này cho người hỗ trợ).")
        return EXIT_ERR


def _write_crash_log(args, exc: BaseException) -> Path | None:
    """Traceback file in the output folder (from the config) or the current folder."""
    folders: list[Path] = []
    try:
        folders.append(Path(load_settings(Path(args.config)).output_root))
    except Exception:  # noqa: BLE001 - the config itself may be the problem
        pass
    folders.append(Path.cwd())
    name = f"pianoflow_loi_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    text = (f"Lệnh: {' '.join(sys.argv)}\n"
            + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    for d in folders:
        try:
            d.mkdir(parents=True, exist_ok=True)
            path = d / name
            path.write_text(text, encoding="utf-8")
            return path
        except OSError:
            continue
    return None


if __name__ == "__main__":
    sys.exit(main())
