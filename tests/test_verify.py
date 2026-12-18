import math
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from pianoflow.planner import Plan, PlanItem, PlanRequest, timeline_length

NTSC = Fraction(30000, 1001)


def _plan(items: list[PlanItem], fps: Fraction = NTSC, total: float | None = None) -> Plan:
    t = total if total is not None else timeline_length(items)
    return Plan(request=PlanRequest(name="t", topics=["T"], theme_text="", duration_s=t),
                fps=fps, items=items, total_s=t)


def _item(i: int, rel: str, length: float, fps: Fraction = NTSC, bright: float = 0.0,
          temp: float = 0.0) -> PlanItem:
    return PlanItem(clip_id=f"id{i}", rel_path=rel[:-4], clone_rel=rel, src_in=0.5,
                    src_out=0.5 + length, src_fps=fps, score=1.0, topic="T",
                    norm_brightness=bright, norm_temperature_k=temp)


def _write_warm_lut(path: Path, n: int = 17) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"LUT_3D_SIZE {n}"]
    for b in range(n):
        for g in range(n):
            for r_ in range(n):
                R, G, B = r_ / (n - 1), g / (n - 1), b / (n - 1)
                lines.append(f"{min(1.0, R * 1.08):.6f} {G:.6f} {B * 0.92:.6f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _clone_setup(make_clip, tmp_path, n: int = 3, seconds: float = 6, length: float = 5.0):
    clone_root = tmp_path / "clone root"
    items = []
    for i in range(n):
        src = make_clip(f"c{i}", seconds, pattern="testsrc2" if i % 2 == 0 else "smptehdbars")
        rel = f"Alps/c{i}.mov.mp4"
        dst = clone_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        # non-zero normalisation must be ignored by the self-test
        items.append(_item(i, rel, length, bright=0.03, temp=200.0))
    return _plan(items), clone_root


def _concat(ff, parts: list[Path], out: Path) -> Path:
    lst = out.with_suffix(".txt")
    lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
    subprocess.run([str(ff.ffmpeg), "-y", "-v", "error", "-f", "concat", "-safe", "0",
                    "-i", str(lst), "-c", "copy", str(out)], check=True, timeout=120,
                   capture_output=True)
    return out


# ---------------------------------------------------------------- color self-test

@pytest.mark.gpu
@pytest.mark.parametrize("backend", ["vulkan", "cuda_cpu"])
def test_color_selftest_within_tolerance(ff, make_clip, tmp_path, backend):
    from pianoflow.spec import COLOR_UV_TOL
    from pianoflow.verify import color_selftest

    plan, clone_root = _clone_setup(make_clip, tmp_path)
    lut = _write_warm_lut(tmp_path / "LUTs" / "O'Hare warm.cube")
    deltas = color_selftest(ff, plan, clone_root, lut, backend, tmp_path / "w", n=3)
    assert len(deltas) == 3
    print(f"\n{backend} colour deltas: {deltas}")
    assert all(d <= COLOR_UV_TOL for d in deltas), deltas


# ---------------------------------------------------------------- verify_output

def test_verify_detects_black_gap(ff, make_clip, tmp_path):
    from pianoflow.verify import verify_output

    a = make_clip("a", 4, fps="30")
    b = make_clip("b", 2, fps="30", pattern="black")
    c = make_clip("c", 4, fps="30")
    out = _concat(ff, [a, b, c], tmp_path / "gap.mp4")
    plan = _plan([_item(0, "T/x.mov.mp4", 10.0, fps=Fraction(30))], fps=Fraction(30), total=10.0)
    rep = verify_output(ff, out, plan, [0.1], None)
    assert rep.ok is False
    assert len(rep.black_intervals) == 1
    s, e = rep.black_intervals[0]
    assert s == pytest.approx(4.0, abs=0.1) and e == pytest.approx(6.0, abs=0.1)
    assert rep.frames == 300 and rep.expected_frames == 300
    assert any("đen" in m for m in rep.messages)


def test_verify_duration_mismatch(ff, make_clip, tmp_path):
    from pianoflow.verify import verify_output

    out = make_clip("ten", 10, fps="30")
    plan = _plan([_item(0, "T/x.mov.mp4", 12.0, fps=Fraction(30))], fps=Fraction(30), total=12.0)
    rep = verify_output(ff, out, plan, [], None)
    assert rep.ok is False
    assert rep.duration_s == pytest.approx(10.0, abs=0.1)
    assert rep.expected_s == pytest.approx(12.0)
    assert rep.black_intervals == []
    assert any("thời lượng" in m for m in rep.messages)


def test_verify_ok_and_color_failure(ff, make_clip, tmp_path):
    from pianoflow.verify import verify_output

    out = make_clip("ten", 10, fps="30")
    plan = _plan([_item(0, "T/x.mov.mp4", 10.0, fps=Fraction(30))], fps=Fraction(30), total=10.0)
    assert verify_output(ff, out, plan, [0.5, 1.0], None).ok is True
    bad = verify_output(ff, out, plan, [0.5, 3.0], None)
    assert bad.ok is False and any("màu" in m for m in bad.messages)


def test_verify_missing_libvmaf_is_not_failure(ff, make_clip, tmp_path, monkeypatch):
    from pianoflow.verify import verify_output

    out = make_clip("ten", 10, fps="30")
    plan = _plan([_item(0, "T/x.mov.mp4", 10.0, fps=Fraction(30))], fps=Fraction(30), total=10.0)
    monkeypatch.setattr(ff, "has_filter", lambda n: False if n == "libvmaf" else True)
    rep = verify_output(ff, out, plan, [], (out, 0.0))
    assert rep.ok is True and rep.vmaf is None
    assert any("VMAF" in m for m in rep.messages)


# ---------------------------------------------------------------- VMAF reference

def test_vmaf_reference_window_clamped():
    from pianoflow.verify import _reference_window

    items = [_item(i, f"T/c{i}.mov.mp4", 5.0) for i in range(3)]  # 13 s timeline
    plan = _plan(items)
    start, idx, cut = _reference_window(plan, 60.0, 4.0)
    assert 0 <= start <= 13.0 - 4.0 + 1e-9
    # start on the frame grid and inside a non-dissolve body of item idx
    f = start * NTSC
    assert abs(f - round(f)) < 1e-6
    t0 = sum(5.0 - 1.0 for _ in range(idx))
    assert t0 + 1.0 - 1e-6 <= start <= t0 + 5.0 - 1.0 + 1e-6
    # frame-exact: counted from the frame where item idx was first shown
    first = math.ceil(0.5 * NTSC) / NTSC  # first decoded source frame after -ss 0.5
    assert cut == pytest.approx(float(first) + (round(start * NTSC) - round(t0 * NTSC))
                                / float(NTSC) - 1e-4, abs=1e-6)


def test_vmaf_reference_includes_clip_dissolving_in_before_window_end(tmp_path):
    """Window ending inside a dissolve: the incoming clip must be in the reference."""
    from pianoflow.verify import _reference_segment, _reference_window

    items = [_item(i, f"T/c{i}.mov.mp4", 7.0) for i in range(3)]  # starts 0, 6, 12
    plan = _plan(items)
    start, idx, cut = _reference_window(plan, 2.5, 4.0)  # window 2.5..6.5 covers dissolve 6..7
    seg = _reference_segment(plan, tmp_path, start, idx, cut, 4.0)
    assert [p.item_index for p in seg.pieces] == [0, 1]
    assert seg.pieces[1].dissolve_in


@pytest.mark.gpu
def test_vmaf_reference_aligned_with_output(ff, make_clip, make_tone, tmp_path):
    from pianoflow.render import render_plan
    from pianoflow.spec import VMAF_MIN
    from pianoflow.verify import render_vmaf_reference, verify_output

    if not ff.has_filter("libvmaf"):
        pytest.skip("libvmaf missing")
    plan, clone_root = _clone_setup(make_clip, tmp_path, n=3, seconds=6, length=5.0)  # 13 s
    lut = _write_warm_lut(tmp_path / "LUTs" / "warm.cube")
    audio = make_tone("music", 14)
    out = tmp_path / "out" / "v.mp4"
    render_plan(ff, plan, clone_root, lut, audio, out, tmp_path / "work", "vulkan",
                segment_target_s=6)
    ref, start = render_vmaf_reference(ff, plan, clone_root, lut, "vulkan", tmp_path / "vref",
                                       start_s=3.0, seconds=4.0)
    assert ref.exists()
    rep = verify_output(ff, out, plan, [0.1], (ref, start))
    print(f"\naligned VMAF {rep.vmaf}")
    assert rep.vmaf is not None and rep.vmaf >= VMAF_MIN, rep.messages
    assert rep.ok is True, rep.messages
    shifted = verify_output(ff, out, plan, [0.1], (ref, start + 0.5))
    print(f"offset VMAF {shifted.vmaf}")
    assert shifted.vmaf is not None and shifted.vmaf < rep.vmaf - 10
    assert shifted.ok is False


# ---------------------------------------------------------------- report

def _report(ok: bool):
    from pianoflow.verify import VerifyReport

    return VerifyReport(ok=ok, duration_s=10800.2, expected_s=10800.0, frames=323676,
                        expected_frames=323676, black_intervals=[] if ok else [(4.0, 6.0)],
                        color_deltas=[0.4, 0.9], vmaf=97.3 if ok else None,
                        messages=[] if ok else ["Có đoạn đen 2.00 s tại 4.00 s"])


def test_write_report_vietnamese(tmp_path):
    from pianoflow.verify import write_report

    p = tmp_path / "v.report.txt"
    write_report(_report(True), p)
    text = p.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert lines[0] == "KẾT QUẢ: ĐẠT"
    assert "Thời lượng" in text and "Số khung hình" in text and "VMAF" in text
    assert "Màu" in text and "Đoạn đen" in text


def test_write_report_fail(tmp_path):
    from pianoflow.verify import write_report

    p = tmp_path / "v.report.txt"
    write_report(_report(False), p)
    text = p.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "KẾT QUẢ: KHÔNG ĐẠT"
    assert "4.00" in text


# ---------------------------------------------------------------- fix round 1

def test_verify_vmaf_failure_keeps_report(ff, make_clip, tmp_path):
    from pianoflow.verify import verify_output

    if not ff.has_filter("libvmaf"):
        pytest.skip("libvmaf missing")
    out = make_clip("ten", 10, fps="30")
    plan = _plan([_item(0, "T/x.mov.mp4", 10.0, fps=Fraction(30))], fps=Fraction(30), total=10.0)
    rep = verify_output(ff, out, plan, [0.1], (tmp_path / "missing.mp4", 0.0))
    assert rep.vmaf is None and rep.ok is False
    assert any("VMAF" in m for m in rep.messages)
    assert rep.duration_s == pytest.approx(10.0, abs=0.1)


def test_assert_color_ok():
    from pianoflow.verify import VerifyError, assert_color_ok

    assert_color_ok([])
    assert_color_ok([0.5, 2.0])
    with pytest.raises(VerifyError, match="Sai lệch màu GPU so với tham chiếu"):
        assert_color_ok([0.5, 2.5])


def test_segment_args_encoder_override(tmp_path):
    from pianoflow.render import Segment, SegPiece, segment_args

    plan = _plan([_item(0, "T/x.mov.mp4", 5.0)])
    seg = Segment(0, [SegPiece(0, tmp_path / "x.mp4", 0.5, 5.5, False)], 5.0)
    enc = ["-c:v", "hevc_vulkan", "-rc_mode", "cqp", "-qp", "4"]
    a = segment_args(seg, plan, None, "vulkan", tmp_path / "o.mp4", None, encoder_args=enc)
    i = a.index("-c:v")
    assert a[i:i + 6] == enc and "-b:v" not in a and a[-1] == str(tmp_path / "o.mp4")
    d = segment_args(seg, plan, None, "vulkan", tmp_path / "o.mp4")
    assert "-b:v" in d  # default unchanged


def test_detect_black_fallback_rules(monkeypatch, tmp_path):
    import pianoflow.verify as v
    from pianoflow.ffmpeg import FFmpegError

    calls = []

    def stub(exc):
        def run(ff, args, timeout=0):
            calls.append("gpu" if "-hwaccel" in args else "cpu")
            if "-hwaccel" in args and exc is not None:
                raise exc
            return "black_start:1.0 black_end:2.0 black_duration:1"
        return run

    monkeypatch.setattr(v, "_run_ff", stub(v._FFTimeout("timeout")))
    with pytest.raises(v.VerifyError):
        v.detect_black(None, tmp_path / "x.mp4")
    assert calls == ["gpu"]

    calls.clear()
    monkeypatch.setattr(v, "_run_ff", stub(FFmpegError("x", "Cannot load cuda decoder")))
    assert v.detect_black(None, tmp_path / "x.mp4") == [(1.0, 2.0)]
    assert calls == ["gpu", "cpu"]

    calls.clear()
    monkeypatch.setattr(v, "_run_ff", stub(FFmpegError("x", "Invalid data found")))
    with pytest.raises(FFmpegError):
        v.detect_black(None, tmp_path / "x.mp4")
    assert calls == ["gpu"]


# ---------------------------------------------------------------- I3 / ruling R18

def _tag_plan(tmp_path, tags_by_name):
    from pianoflow.planner import Plan, PlanItem, PlanRequest, timeline_length

    items = []
    for i, name in enumerate(tags_by_name):
        rel = f"T/{name}.mp4"
        (tmp_path / "T").mkdir(exist_ok=True)
        (tmp_path / rel).write_bytes(b"x")
        items.append(PlanItem(name, rel, rel, 0.5, 8.5, Fraction(30000, 1001), 1.0, "T", 0.0, 0.0))
    return Plan(PlanRequest("t", ["T"], ""), Fraction(30000, 1001), items,
                total_s=timeline_length(items))


def test_color_selftest_samples_only_bt709_or_untagged(tmp_path, monkeypatch):
    import pianoflow.verify as v
    from pianoflow.render import ColorTags

    tags = {"a709": ColorTags(), "p3x": ColorTags.from_probe("smpte432", "iec61966-2-1", None),
            "untag": ColorTags.from_probe(None, None, None),
            "p3y": ColorTags.from_probe("smpte432", "iec61966-2-1", "bt709")}
    plan = _tag_plan(tmp_path, list(tags))
    monkeypatch.setattr(v, "probe_color_tags", lambda ff, p: tags[Path(p).stem])
    sampled = []
    monkeypatch.setattr(v, "_gpu_frame_uv",
                        lambda ff, plan, i, clone, t, lut, b: sampled.append(Path(clone).stem)
                        or (512.0, 512.0))
    monkeypatch.setattr(v, "_cpu_frame_uv", lambda ff, clone, t, lut: (512.5, 512.0))
    deltas = v.color_selftest(None, plan, tmp_path, None, "vulkan", tmp_path / "w", n=5)
    assert sorted(sampled) == ["a709", "untag"]
    assert deltas == [0.5, 0.5]


def test_color_selftest_skipped_when_no_bt709_clone(tmp_path, monkeypatch):
    import pianoflow.verify as v
    from pianoflow.render import ColorTags

    plan = _tag_plan(tmp_path, ["p1", "p2"])
    monkeypatch.setattr(v, "probe_color_tags",
                        lambda ff, p: ColorTags.from_probe("smpte432", "iec61966-2-1", None))
    monkeypatch.setattr(v, "_gpu_frame_uv", lambda *a: pytest.fail("must not sample P3"))
    assert v.color_selftest(None, plan, tmp_path, None, "vulkan", tmp_path / "w") == []


def test_verify_output_logs_black_and_vmaf_stages(tmp_path, monkeypatch):
    import pianoflow.verify as v
    from pianoflow.ffmpeg import ProbeInfo

    plan = _plan([_item(0, "T/a.mp4", 10.0)])

    class FF:
        def probe(self, p):
            return ProbeInfo(plan.total_s, NTSC, 3840, 2160, "hevc", "yuv420p10le", "bt709",
                             "bt709", 1, True)

        def has_filter(self, n):
            return True

    monkeypatch.setattr(v, "count_frames", lambda ff, p: round(plan.total_s * NTSC))
    monkeypatch.setattr(v, "detect_black", lambda ff, p, **kw: [])
    monkeypatch.setattr(v, "compute_vmaf", lambda ff, out, ref, st: 98.0)
    logs, timings = [], {}
    rep = v.verify_output(FF(), tmp_path / "o.mp4", plan, [0.1], (tmp_path / "r.mp4", 1.0),
                          log=logs.append, timings=timings)
    assert rep.ok
    assert logs == ["Đang dò đoạn đen ...", "Đang đo VMAF ..."]
    assert set(timings) == {"Dò đoạn đen", "VMAF"}


def test_vmaf_reference_window_avoids_off_phase_start_in_frame_mixed_clip():
    """25 fps video: the clip under the wanted start is 23.976 fps (frame-mixed), so the
    excerpt starts on the nearest clip that needs no mixing instead."""
    from pianoflow.verify import _reference_window
    film = Fraction(24000, 1001)
    items = [_item(0, "a.mov", 30.0, fps=Fraction(25)), _item(1, "b.mov", 30.0, fps=film),
             _item(2, "c.mov", 30.0, fps=Fraction(25)), _item(3, "d.mov", 30.0, fps=Fraction(25))]
    plan = _plan(items, fps=Fraction(25))
    start, idx, _cut = _reference_window(plan, 40.0, 10.0)   # 40 s lies inside item 1
    assert idx in (0, 2) and idx != 1
    same = [_item(i, f"{i}.mov", 30.0, fps=Fraction(25)) for i in range(4)]
    start, idx, _cut = _reference_window(_plan(same, fps=Fraction(25)), 40.0, 10.0)
    assert idx == 1 and abs(start - 40.0) < 0.05             # unchanged when nothing is mixed


def test_black_detection_timeout_grows_with_the_video(monkeypatch, tmp_path):
    import pianoflow.verify as v

    assert v.black_timeout_s(2 * 3600) == 4 * 3600 and v.black_timeout_s(3 * 3600) == 4.5 * 3600
    assert v.black_timeout_s(12 * 3600) == 18 * 3600
    seen = []
    monkeypatch.setattr(v, "_run_ff", lambda ff, args, timeout=0: seen.append(timeout) or "")
    v.detect_black(None, tmp_path / "x.mp4", duration_s=12 * 3600)
    v.detect_black(None, tmp_path / "x.mp4")
    assert seen == [18 * 3600, 4 * 3600]
