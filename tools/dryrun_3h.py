"""ENGINE TEST ONLY: a long render (default 3 h) straight from the catalog's clips.

    python tools/dryrun_3h.py --config CFG --hours 3 [--lut PATH] --music DIR --name NAME
                              [--backend auto|vulkan|cuda_cpu] [--overwrite]

The plan cycles through every scored clip as many times as needed (repeats get a
distinct clip_id suffix "#rN") and the music folder is looped likewise (hard joins
between tracks). Such a video repeats footage and MUST NOT be published. The plan is
written to <output_root>/<NAME>/<NAME>_dryrun_plan.json and rendered through the same
code path as `pianoflow render` (cli.cmd_render). Usage history is NOT written to the
shared folder. Timing of every stage is printed at the end and appended to
<output_root>/<NAME>/<NAME>_timing.txt.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

from pianoflow import cli, music
from pianoflow.catalog import Catalog
from pianoflow.config import load_settings
from pianoflow.ffmpeg import FFmpeg, FFmpegError
from pianoflow.names import validate_video_name
from pianoflow.planner import (Plan, PlanItem, PlanRequest, _count_starting_before, _trim,
                               _usable, choose_fps, normalisation, timeline_length)
from pianoflow.spec import AUDIO_CHANNELS, AUDIO_RATE, DISSOLVE_S, MIN_CLIP_S, TRIM_HEAD_S
from pianoflow.verify import _run_ff

BANNER = ("=" * 78 + "\n"
          "  CHẠY THỬ ENGINE — KẾ HOẠCH NÀY LẶP LẠI FOOTAGE (VÀ NHẠC).\n"
          "  CHỈ DÙNG ĐỂ ĐO TỐC ĐỘ / ĐỘ ỔN ĐỊNH. TUYỆT ĐỐI KHÔNG ĐĂNG VIDEO NÀY.\n"
          + "=" * 78)


def build_cycled_plan(recs, name: str, target_s: float, lut: str | None,
                      music_dir: str) -> Plan:
    """Cycle through recs (stable order) until the timeline reaches target_s exactly."""
    recs = sorted((r for r in recs if r.tech_score is not None and _usable(r) >= MIN_CLIP_S),
                  key=lambda r: r.rel_path)
    if not recs:
        raise SystemExit("Không có clip nào đã chấm điểm (chạy scan + score trước).")
    chosen: list[tuple[object, int]] = []
    lengths: list[float] = []
    length = DISSOLVE_S  # sum(usable - D) + D identity (see planner)
    rnd = 0
    while length < target_s:
        for r in recs:
            if length >= target_s:
                break
            chosen.append((r, rnd))
            lengths.append(_usable(r))
            length += _usable(r) - DISSOLVE_S
        rnd += 1
    fitted = _trim(lengths, target_s)
    while fitted is None:  # the last clips cannot absorb the excess: drop one and retry
        chosen.pop()
        lengths.pop()
        fitted = _trim(lengths, target_s)
    metric = [r for r, _ in chosen if r.mean_luma is not None and r.mean_u is not None
              and r.mean_v is not None]
    if metric:
        vl = sum(r.mean_luma for r in metric) / len(metric)
        vu = sum(r.mean_u for r in metric) / len(metric)
        vv = sum(r.mean_v for r in metric) / len(metric)
    else:
        vl = vu = vv = None
    fps = choose_fps(recs)
    items = []
    for (r, k), ln in zip(chosen, fitted):
        b, t = normalisation(r, vl, vu, vv)
        items.append(PlanItem(
            clip_id=r.clip_id if k == 0 else f"{r.clip_id}#r{k}", rel_path=r.rel_path,
            clone_rel=r.clone_rel or "", src_in=TRIM_HEAD_S, src_out=TRIM_HEAD_S + ln, src_fps=r.fps,
            score=1.0, topic=r.topic, norm_brightness=b, norm_temperature_k=t))
    total = timeline_length(items)
    req = PlanRequest(name=name, topics=sorted({r.topic for r in recs}),
                      theme_text="CHẠY THỬ ENGINE — lặp footage", duration_s=target_s, lut=lut,
                      music_dir=music_dir)
    return Plan(request=req, fps=fps, items=items, total_s=total,
                shortfall_s=max(0.0, target_s - total) if target_s - total > 1e-6 else 0.0,
                opening_count=_count_starting_before(items, 900),
                created=datetime.now(timezone.utc))


def build_looped_music(ff: FFmpeg, music_dir: Path, need_s: float, seed: int,
                       workdir: Path) -> music.MusicPlan:
    """One long track: every usable track (shuffled) decoded to uniform WAV, then looped
    with the concat demuxer until need_s is covered. A single input keeps build_audio
    cheap even for 3 h of short tracks."""
    tracks: list[music.Track] = []
    for p in music.list_tracks(music_dir):
        try:
            tracks.append(music.measure_track(ff, p))
        except FFmpegError:
            print(f"Bỏ qua bài nhạc lỗi: {p.name}", flush=True)
    if not tracks:
        raise SystemExit(f"Không có bài nhạc dùng được trong {music_dir}")
    random.Random(seed).shuffle(tracks)
    workdir.mkdir(parents=True, exist_ok=True)
    wavs: list[Path] = []
    for i, t in enumerate(tracks):
        w = workdir / f"bai_{i:03d}.wav"
        gain = music.spec.MUSIC_LUFS - t.lufs  # level-match tracks before looping
        _run_ff(ff, ["-i", t.path, "-vn", "-af", f"volume={gain:.3f}dB", "-ar", str(AUDIO_RATE),
                     "-ac", str(AUDIO_CHANNELS), "-c:a", "pcm_s16le", w], timeout=600)
        wavs.append(w)
    cycle = sum(t.duration for t in tracks)
    loops = int(need_s // cycle) + 2
    lst = workdir / "vong_nhac.txt"
    lines = [f"file '{w.resolve().as_posix()}'" for _ in range(loops) for w in wavs]
    lst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = workdir / "nhac_lap.m4a"
    length = need_s + 5.0
    _run_ff(ff, ["-f", "concat", "-safe", "0", "-i", lst, "-t", f"{length:.3f}",
                 "-c:a", "aac", "-b:a", "320k", "-ar", str(AUDIO_RATE), out], timeout=4 * 3600)
    for w in wavs:
        w.unlink(missing_ok=True)
    looped = music.measure_track(ff, out)
    print(f"Nhạc thử: {len(tracks)} bài, lặp {loops} vòng -> {looped.duration / 60:.1f} phút",
          flush=True)
    return music.MusicPlan([looped], looped.duration, 0.0)


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="PianoFlow: chạy thử engine với video dài (lặp footage)")
    ap.add_argument("--config", required=True)
    ap.add_argument("--hours", type=float, default=3.0)
    ap.add_argument("--lut", default=None)
    ap.add_argument("--music", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--backend", choices=["auto", "vulkan", "cuda_cpu"], default="auto")
    ap.add_argument("--overwrite", action="store_true")
    a = ap.parse_args(argv)
    print(BANNER, flush=True)

    name = validate_video_name(a.name.strip())
    if a.hours <= 0:
        raise SystemExit("--hours phải lớn hơn 0")
    settings = load_settings(Path(a.config))
    ff = FFmpeg(settings.ffmpeg_dir)
    lut = str(Path(a.lut).resolve()) if a.lut else None
    if lut and not Path(lut).is_file():
        raise SystemExit(f"Không tìm thấy file LUT: {lut}")
    music_dir = Path(a.music).resolve()
    out_dir = Path(settings.output_root) / name
    out_dir.mkdir(parents=True, exist_ok=True)
    timings: dict[str, float] = {}
    t_start = time.perf_counter()

    t0 = time.perf_counter()
    cat = Catalog(settings.cache_db)
    try:
        plan = build_cycled_plan(cat.all(), name, a.hours * 3600.0, lut, str(music_dir))
    finally:
        cat.close()
    repeats = sum(1 for it in plan.items if "#r" in it.clip_id)
    print(f"Kế hoạch thử: {len(plan.items)} clip ({repeats} lần lặp lại), "
          f"{plan.total_s / 3600:.3f} giờ, {float(plan.fps):.3f} fps", flush=True)
    timings["Lập kế hoạch thử"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    fps = Fraction(plan.fps)
    need = max(plan.total_s, float(round(plan.total_s * fps) / fps)) + cli.AUDIO_PAD_S
    mp = build_looped_music(ff, music_dir, need, cli._music_seed(name), out_dir / "_dryrun")
    timings["Chuẩn bị nhạc thử (lặp)"] = time.perf_counter() - t0

    doc = json.loads(plan.to_json())
    doc["music"] = cli._music_to_dict(mp)
    plan_path = out_dir / f"{name}_dryrun_plan.json"
    plan_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Đã lưu kế hoạch thử: {plan_path}", flush=True)

    args = argparse.Namespace(config=a.config, plan=str(plan_path), backend=a.backend,
                              allow_short=False, overwrite=a.overwrite, no_usage=True)
    render_timings: dict[str, float] = {}
    t0 = time.perf_counter()
    try:
        rc = cli.cmd_render(args, render_timings)
    except cli.CliError as e:
        print(f"Lỗi: {e}", flush=True)
        rc = cli.EXIT_ERR
    except Exception as e:  # noqa: BLE001 - still write the timing file
        print(f"Lỗi không mong muốn: {type(e).__name__}: {e}", flush=True)
        rc = cli.EXIT_ERR
    timings["render (cmd_render)"] = time.perf_counter() - t0
    for k, v in render_timings.items():
        timings[f"  {k}"] = v
    timings["TỔNG chạy thử"] = time.perf_counter() - t_start

    frames = round(plan.total_s * fps)
    seg = render_timings.get("Dựng các đoạn")
    lines = [f"Chạy thử {name} — {datetime.now().isoformat(timespec='seconds')}",
             f"Thời lượng {plan.total_s:.1f} s ({frames} khung hình), {len(plan.items)} clip, "
             f"backend {a.backend}, mã thoát {rc}"]
    lines += [f"{k}: {v:.1f} s" for k, v in timings.items()]
    if seg:
        lines.append(f"Tốc độ dựng đoạn: {frames / seg:.0f} khung hình/giây "
                     f"({plan.total_s / seg:.2f}x thời gian thực)")
    print("\n".join(["", "Thời gian các bước:"] + lines[2:]), flush=True)
    timing_path = out_dir / f"{name}_timing.txt"
    with open(timing_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n\n")
    print(f"Đã ghi thời gian vào: {timing_path}", flush=True)
    print(BANNER, flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
