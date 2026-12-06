"""Vietnamese command line: scan, clone, score, plan, render.

Exit codes: 0 ok, 1 error / verification failed, 2 shortfall (plan too short or not
enough music), 130 cancelled with Ctrl+C (finished segments are kept for resume).
"""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import threading
import time
import traceback
import zlib
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

from . import music, render, review, verify, xmlexport
from .catalog import Catalog, scan_library
from .catalogsync import (CatalogSyncError, publish_catalog, source_root, sync_catalog,
                          write_library_root)
from .clone import clone_all
from .config import Settings, load_settings
from .ffmpeg import Cancelled, FFmpeg, FFmpegError
from .names import validate_video_name
from .planner import Plan, PlanRequest, build_plan, count_low_res
from .shared import SharedStore
from .spec import AUDIO_PAD_S, DEFAULT_DURATION_S
from .techscore import score_catalog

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


# ------------------------------------------------------------------ scan / clone / score

def cmd_scan(args) -> int:
    settings, ff = _load(args)
    root = Path(settings.library_root)
    if not root.is_dir():
        raise CliError(f"Không truy cập được thư viện footage: {root}")
    cat = Catalog(settings.cache_db)
    try:
        only = set(args.only) if args.only else None
        say(f"Đang quét thư viện {root}"
            + (f" (các thư mục: {', '.join(sorted(only))})" if only else "") + " ...")
        st = scan_library(ff, root, cat, say, only)
        say(f"Xong quét: {st.added} clip mới, {st.updated} cập nhật, "
            f"{st.unchanged} không đổi, {st.skipped} bỏ qua.")
        if st.removed:
            say(f"Đã bỏ {st.removed} clip không còn trong thư viện (chưa có bản clone).")
        if st.orphaned:
            say(f"Đã bỏ {st.orphaned} dòng trùng: cùng file đó từng được quét theo một đường dẫn "
                "khác (do đổi thư mục footage). Bản clone cũ của chúng còn trên đĩa, có thể xóa tay.")
        say(f"Tổng trong danh mục: {len(cat.all())} clip, chủ đề: {', '.join(cat.topics())}")
    finally:
        cat.close()
    return EXIT_OK


def cmd_clone(args) -> int:
    settings, ff = _load(args)
    cat = Catalog(settings.cache_db)
    cancel = threading.Event()
    try:
        if args.retry_failed:
            n = cat.clear_clone_failed()
            say(f"Thử lại {n} clip từng clone lỗi.")
        only = set(args.only) if args.only else None
        todo = sum(1 for r in cat.needs_clone() if only is None or r.topic in only)
        say(f"Giới hạn đọc NAS: {settings.nas_read_limit_mbps:g} MB/s")
        say(f"Cần clone {todo} clip" + (f" (giới hạn {args.limit})" if args.limit else "") + ".")
        try:
            st = clone_all(ff, settings, cat, night_only=args.night_only, limit=args.limit,
                           log=say, cancel=cancel, topics=only)
        except KeyboardInterrupt:
            cancel.set()
            say("Đã dừng clone theo yêu cầu (Ctrl+C). Chạy lại lệnh clone để làm tiếp.")
            return EXIT_CANCEL
        say(f"Xong clone: {st.added} thành công, {st.failed} lỗi"
            + (f", {st.skipped_outside_window} để lại vì ngoài khung giờ đêm"
               if st.skipped_outside_window else "") + ".")
        if st.failed:
            say("Các clip lỗi sẽ được bỏ qua ở lần chạy sau; dùng --retry-failed để thử lại.")
    finally:
        cat.close()
    return EXIT_ERR if st.aborted else EXIT_OK


def cmd_score(args) -> int:
    settings, ff = _load(args)
    cat = Catalog(settings.cache_db)
    try:
        pending = cat.needs_score()
        no_clone = 0 if args.from_source else sum(1 for r in pending if not r.clone_rel)
        todo = len(pending) - no_clone
        if no_clone:
            say(f"Bỏ qua {no_clone} clip chưa có bản clone (chạy clone trước, hoặc thêm "
                "--from-source để chấm trực tiếp trên file gốc ở NAS).")
        say(f"Cần chấm điểm {todo} clip ...")
        n = score_catalog(ff, cat, settings.library_root, say, clone_root=settings.clone_root,
                          from_source=args.from_source)
        say(f"Xong chấm điểm: {n}/{todo} clip.")
    finally:
        cat.close()
    return EXIT_OK


# ------------------------------------------------------------------ publish / sync

def cmd_publish(args) -> int:
    """Clone server: put a snapshot of the catalog in the shared folder for render machines."""
    settings = _settings(args)
    dst = publish_catalog(settings.cache_db, settings.shared_dir)
    write_library_root(settings.shared_dir, settings.library_root)
    say(f"Đã gửi danh mục clip cho các máy render: {dst}")
    return EXIT_OK


def cmd_sync(args) -> int:
    """Render machine: fetch the catalog snapshot published by the clone server."""
    settings = _settings(args)
    changed = sync_catalog(settings.shared_dir, settings.cache_db)
    say("Đã lấy danh mục clip mới từ máy chủ." if changed
        else "Danh mục clip trên máy này đã là bản mới nhất.")
    return EXIT_OK


# ------------------------------------------------------------------ plan

_music_to_dict = music.plan_to_dict
_music_from_dict = music.plan_from_dict


def _shortfall_lines(plan: Plan, mp: music.MusicPlan) -> list[str]:
    lines = []
    if plan.shortfall_s > 0:
        lines.append(f"CẢNH BÁO: footage thiếu {_fmt_hms(plan.shortfall_s)} "
                     f"(cần {_fmt_hms(plan.request.duration_s)}, chỉ đủ "
                     f"{_fmt_hms(plan.total_s)} mà không lặp clip). Thêm footage, thêm chủ đề "
                     "hoặc giảm thời lượng.")
    if mp.shortfall_s > 0:
        lines.append(f"CẢNH BÁO: nhạc thiếu {_fmt_hms(mp.shortfall_s)} (có {len(mp.tracks)} bài, "
                     f"tổng {_fmt_hms(mp.total_s)}). Thêm bài nhạc vào thư mục nhạc.")
    return lines


def cmd_plan(args) -> int:
    settings, ff = _load(args)
    try:
        args.name = validate_video_name(args.name.strip())
    except ValueError as e:
        raise CliError(str(e)) from e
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
        known = cat.topics()
        unknown = [t for t in topics if t not in known]
        if unknown:
            raise CliError(f"Không có chủ đề: {', '.join(unknown)}. "
                           f"Các chủ đề hiện có: {', '.join(known) or '(trống — chạy scan trước)'}")
        clips = cat.by_topics(topics)
    finally:
        cat.close()
    if args.no_shared:
        say("CẢNH BÁO: --no-shared — BỎ QUA đánh giá/loại clip và lịch sử dùng clip của cả "
            "nhóm. Kế hoạch này có thể chọn clip đã bị loại hoặc vừa dùng ở video khác.")
        ratings, last_used, past_pairs = {}, {}, set()
    else:
        shared_dir = Path(settings.shared_dir)
        try:
            if not shared_dir.is_dir():
                raise OSError("không tồn tại")
            next(iter(shared_dir.iterdir()), None)
        except OSError as e:
            raise CliError(f"Không truy cập được thư mục chia sẻ {shared_dir} ({e}). Không lập "
                           "kế hoạch vì sẽ thiếu đánh giá và lịch sử dùng clip của nhóm. Kiểm "
                           "tra mạng/cấu hình 'shared_dir', hoặc thêm --no-shared nếu chắc chắn "
                           "muốn bỏ qua.") from e
        shared = SharedStore(shared_dir, settings.machine_name)
        ratings, last_used = shared.ratings(), shared.last_used()
        # a re-plan of the same video must not be steered away from its own earlier order
        past_pairs = review.past_pairs([u for u in shared.usages() if u[0] != args.name])
    req = PlanRequest(name=args.name, topics=topics, theme_text=args.theme, duration_s=duration,
                      lut=str(lut) if lut else None, music_dir=str(music_dir))
    plan = build_plan(req, clips, ratings, last_used, settings.weights,
                      now=datetime.now(timezone.utc), past_pairs=set(past_pairs))
    low_res = count_low_res(clips)
    if low_res:
        say(f"Loại {low_res} clip có độ phân giải dưới 3840×2160 (không phóng to footage).")
    say(f"Kế hoạch '{args.name}': {len(plan.items)} clip, mở đầu {plan.opening_count} clip, "
        f"tổng {_fmt_hms(plan.total_s)}, {float(plan.fps):.3f} fps.")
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


def cmd_render(args, timings: dict[str, float] | None = None) -> int:
    """timings (optional): filled with seconds per stage (also used by tools/dryrun_3h.py)."""
    settings, ff = _load(args)
    plan, music_doc = _read_plan(Path(args.plan))
    req = plan.request
    if not plan.items:
        raise CliError("Kế hoạch không có clip nào để dựng.")
    if plan.shortfall_s > 0 and not args.allow_short:
        say(f"Kế hoạch thiếu {_fmt_hms(plan.shortfall_s)} footage (chỉ có "
            f"{_fmt_hms(plan.total_s)}). Không dựng. Thêm --allow-short để vẫn dựng bản ngắn hơn "
            "(footage không bao giờ bị lặp).")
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

    clone_root = Path(settings.clone_root)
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
    work = out_dir / "_work"
    out_mp4 = out_dir / f"{req.name}.mp4"
    report_path = out_dir / f"{req.name}_baocao.txt"
    if out_mp4.is_file() and _report_passed(report_path) and not args.overwrite:
        raise CliError(f"Video '{req.name}' đã dựng xong và ĐẠT kiểm tra ({out_mp4}). Không ghi "
                       "đè. Thêm --overwrite nếu thật sự muốn dựng lại, hoặc đặt tên khác.")
    xml_path = out_dir / f"{req.name}.xml"
    cancel = threading.Event()
    if timings is None:
        timings = {}
    t_all = time.perf_counter()
    try:
        # 1. backend + colour self-test (abort before the long render on a colour error)
        if args.backend == "auto":
            first = clone_root / plan.items[0].clone_rel
            if not first.is_file():
                raise CliError(f"Không đọc được file clone: {first}")
            backend = render.detect_backend(ff, first)
        else:
            backend = args.backend
        say(f"Chế độ dựng: {'Vulkan (GPU)' if backend == 'vulkan' else 'CUDA + CPU'}")
        if backend == "cuda_cpu":
            say("CẢNH BÁO: máy này dùng chế độ dự phòng CUDA + CPU — tắt cân màu giữa các clip "
                "(độ sáng / nhiệt độ màu không được chỉnh cho đồng đều). Nên dựng trên máy "
                "chạy được Vulkan nếu cần màu đồng đều.")
        say("Đang tự kiểm tra màu ...")
        t0 = time.perf_counter()
        try:
            deltas = verify.color_selftest(ff, plan, clone_root, lut, backend, work / "selftest")
            verify.assert_color_ok(deltas)
        except verify.VerifyError as e:
            say(f"Lỗi: {e}")
            return EXIT_ERR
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
        if music.reusable_bed(ff, audio, bed_sig, min(audio_len, mp.total_s)):
            say("Dùng lại nhạc nền đã dựng ở lần chạy trước.")
        else:
            say("Đang dựng nhạc nền ...")
            (work / "nhac.m4a.sig").unlink(missing_ok=True)
            music.build_audio(ff, mp, audio_len, audio, cancel=cancel, fade_end_s=video_end)
            music.write_bed_signature(audio, bed_sig)
        timings["Dựng nhạc"] = time.perf_counter() - t0
        t0 = time.perf_counter()
        say(f"Đang dựng video {_fmt_hms(plan.total_s)} ({len(plan.items)} clip) ...")
        render.render_plan(ff, plan, clone_root, lut, audio, out_mp4, work, backend,
                           on_progress=_Progress(), cancel=cancel, timings=timings)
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
    report = _verify(ff, plan, clone_root, lut, backend, work, out_mp4, deltas, timings)
    timings["Kiểm tra (tổng)"] = time.perf_counter() - t0
    say("Đang ghi báo cáo ...")
    verify.write_report(report, report_path)

    # 4. Premiere XML (non-fatal)
    say("Đang xuất file XML cho Premiere ...")
    t0 = time.perf_counter()
    try:
        xmlexport.export_xmeml(plan, mp, source_root(settings.shared_dir, settings.library_root),
                               xml_path)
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
        shutil.rmtree(work, ignore_errors=True)
        say(f"KẾT QUẢ: ĐẠT. Thành phẩm trong {out_dir}")
        return EXIT_OK
    try:
        SharedStore(settings.shared_dir, settings.machine_name).add_usage(
            req.name, [it.clip_id for it in plan.items])
    except Exception as e:  # noqa: BLE001 - the video itself is finished and verified
        say(f"Cảnh báo: không ghi được lịch sử dùng clip vào {settings.shared_dir} ({e}). "
            "Video vẫn ĐẠT; báo người quản lý để các video sau không chọn lại các clip này.")
    shutil.rmtree(work, ignore_errors=True)
    say(f"KẾT QUẢ: ĐẠT. Thành phẩm trong {out_dir}")
    return EXIT_OK


def _report_passed(path: Path) -> bool:
    try:
        with open(path, encoding="utf-8") as f:
            return f.readline().strip() == "KẾT QUẢ: ĐẠT"
    except OSError:
        return False


def _verify(ff, plan, clone_root, lut, backend, work, out_mp4, deltas,
            timings: dict[str, float] | None = None) -> verify.VerifyReport:
    timings = timings if timings is not None else {}
    notes: list[str] = []
    ref = None
    say("Đang dựng bản tham chiếu VMAF ...")
    t0 = time.perf_counter()
    try:
        ref = verify.render_vmaf_reference(ff, plan, clone_root, lut, backend, work / "vmaf")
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
                                description="PianoFlow: tự dựng video piano 4K dài từ thư viện footage.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default="config.toml",
                        help="file cấu hình TOML (mặc định: config.toml)")
    sub = p.add_subparsers(dest="command", required=True, metavar="LỆNH")

    s = sub.add_parser("scan", parents=[common], help="quét thư viện footage vào danh mục")
    s.add_argument("--only", action="append", metavar="THƯ_MỤC",
                   help="chỉ quét thư mục này (lặp lại được); mặc định: tất cả")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("clone", parents=[common], help="tạo bản clone HEVC nhẹ cho clip mới")
    s.add_argument("--only", action="append", metavar="THƯ_MỤC",
                   help="chỉ clone clip của thư mục này (lặp lại được); mặc định: tất cả")
    s.add_argument("--night-only", action="store_true", help="chỉ chạy trong khung giờ đêm")
    s.add_argument("--limit", type=int, default=None, help="tối đa N clip lần này")
    s.add_argument("--retry-failed", action="store_true",
                   help="xóa đánh dấu lỗi của mọi clip rồi thử clone lại chúng")
    s.set_defaults(func=cmd_clone)

    s = sub.add_parser("score", parents=[common], help="chấm điểm kỹ thuật các clip")
    s.add_argument("--from-source", action="store_true",
                   help="chấm cả clip chưa có clone bằng cách đọc file gốc trên NAS (chậm)")
    s.set_defaults(func=cmd_score)

    s = sub.add_parser("publish", parents=[common],
                       help="(máy chủ) gửi danh mục clip cho các máy render")
    s.set_defaults(func=cmd_publish)

    s = sub.add_parser("sync", parents=[common],
                       help="(máy render) lấy danh mục clip mới từ máy chủ")
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("plan", parents=[common], help="lập kế hoạch một video")
    s.add_argument("--name", required=True, help="tên video (cũng là tên thư mục xuất)")
    s.add_argument("--topics", required=True, help='các chủ đề, cách nhau dấu phẩy: "A,B"')
    s.add_argument("--theme", default="", help="mô tả chủ đề video")
    s.add_argument("--duration", default=None, help="thời lượng H:MM:SS (mặc định 3:00:00)")
    s.add_argument("--lut", default=None, help="file LUT .cube (tùy chọn)")
    s.add_argument("--music", required=True, help="thư mục nhạc")
    s.add_argument("-o", "--output", required=True, help="file kế hoạch .json để lưu")
    s.add_argument("--no-shared", action="store_true",
                   help="vẫn lập kế hoạch khi không truy cập được thư mục chia sẻ "
                        "(bỏ qua đánh giá và lịch sử dùng clip)")
    s.set_defaults(func=cmd_plan)

    s = sub.add_parser("render", parents=[common], help="dựng video từ file kế hoạch")
    s.add_argument("plan", help="file kế hoạch .json")
    s.add_argument("--backend", choices=["auto", "vulkan", "cuda_cpu"], default="auto",
                   help="chế độ GPU (mặc định: tự chọn)")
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
    except (CliError, CatalogSyncError) as e:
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
