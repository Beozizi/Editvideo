"""Render benchmark: the first N real clones as one plan (silent audio) -> fps.

    python tools/bench_render.py --config config.toml --clips 30 [--backend vulkan]

Acceptance on the RTX 5060: >= 150 fps for the segment render stage.
"""
from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
import time
from fractions import Fraction
from pathlib import Path

from pianoflow.catalog import Catalog
from pianoflow.config import load_settings
from pianoflow.ffmpeg import FFmpeg
from pianoflow.planner import Plan, PlanItem, PlanRequest, choose_fps, timeline_length
from pianoflow.render import render_plan
from pianoflow.spec import MIN_CLIP_S, TRIM_HEAD_S, TRIM_TAIL_S


def build_bench_plan(recs, n: int) -> Plan:
    recs = [r for r in recs if r.clone_rel and r.duration - TRIM_HEAD_S - TRIM_TAIL_S >= MIN_CLIP_S]
    recs = recs[:n]
    if not recs:
        raise SystemExit("Không có clip nào đã clone để chạy benchmark.")
    fps = choose_fps(recs)
    items = [PlanItem(clip_id=r.clip_id, rel_path=r.rel_path, clone_rel=r.clone_rel,
                      src_in=TRIM_HEAD_S, src_out=r.duration - TRIM_TAIL_S, src_fps=r.fps,
                      score=1.0, topic=r.topic, norm_brightness=0.0, norm_temperature_k=0.0)
             for r in recs]
    total = timeline_length(items)
    return Plan(request=PlanRequest(name="bench", topics=sorted({r.topic for r in recs}),
                                    theme_text="", duration_s=total),
                fps=fps, items=items, total_s=total)


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="PianoFlow render benchmark")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--clips", type=int, default=30)
    ap.add_argument("--backend", choices=["vulkan", "cuda_cpu"], default="vulkan")
    ap.add_argument("--keep", action="store_true", help="giữ file kết quả")
    a = ap.parse_args(argv)

    settings = load_settings(Path(a.config))
    ff = FFmpeg(settings.ffmpeg_dir)
    cat = Catalog(settings.cache_db)
    try:
        plan = build_bench_plan(cat.all(), a.clips)
    finally:
        cat.close()
    frames = round(plan.total_s * Fraction(plan.fps))
    print(f"Benchmark: {len(plan.items)} clip, {plan.total_s:.1f} s, {float(plan.fps):.3f} fps, "
          f"{frames} khung hình, backend {a.backend}", flush=True)

    tmp = Path(tempfile.mkdtemp(prefix="pf_bench_"))
    try:
        audio = tmp / "silence.m4a"
        ff.run(["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", f"{plan.total_s + 1:.3f}",
                "-c:a", "aac", "-b:a", "64k", str(audio)])
        marks: dict[str, float] = {}

        def prog(f: float, label: str) -> None:
            if label.startswith("Đang ghép") and "concat" not in marks:
                marks["concat"] = time.perf_counter()

        t0 = time.perf_counter()
        render_plan(ff, plan, settings.clone_root, None, audio, tmp / "bench.mp4", tmp / "work",
                    a.backend, on_progress=prog)
        t1 = time.perf_counter()
        seg_s = marks.get("concat", t1) - t0
        print(f"Dựng các đoạn: {seg_s:.1f} s -> {frames / seg_s:.0f} fps", flush=True)
        print(f"Tổng (gồm ghép + kiểm tra đọc): {t1 - t0:.1f} s -> {frames / (t1 - t0):.0f} fps")
        ok = frames / seg_s >= 150
        print("ĐẠT (>= 150 fps)" if ok else "CHƯA ĐẠT (< 150 fps)")
        if a.keep:
            print(f"Giữ kết quả tại {tmp}")
        return 0
    finally:
        if not a.keep:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
