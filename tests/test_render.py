import shutil
import subprocess
import threading
from collections import namedtuple
from fractions import Fraction
from pathlib import Path

import pytest

from pianoflow.planner import Plan, PlanItem, PlanRequest, timeline_length
from pianoflow.sources import local_name
from pianoflow.spec import DISSOLVE_S, SEGMENT_TARGET_S

NTSC = Fraction(30000, 1001)


def _item(i: int, length: float, fps: Fraction = NTSC, clone_rel: str | None = None,
          brightness: float = 0.0, temp: float = 0.0) -> PlanItem:
    rel = clone_rel or f"T/c{i:03d}.mov.mp4"
    return PlanItem(clip_id=f"id{i}", rel_path=rel[:-4], clone_rel=rel, src_in=0.5,
                    src_out=0.5 + length, src_fps=fps, score=1.0, topic="T",
                    norm_brightness=brightness, norm_temperature_k=temp)


def _plan(items: list[PlanItem], fps: Fraction = NTSC, duration_s: float | None = None) -> Plan:
    total = timeline_length(items)
    return Plan(request=PlanRequest(name="t", topics=["T"], theme_text="",
                                    duration_s=duration_s or total),
                fps=fps, items=items, total_s=total)


# ---------------------------------------------------------------- split_segments

def test_split_segments_conserves_duration_and_cuts_in_body(tmp_path):
    from pianoflow.render import split_segments

    plan = _plan([_item(i, 20.0) for i in range(100)])
    segs = split_segments(plan, tmp_path, max_pieces=1000)
    assert len(segs) >= 2
    for s in segs[:-1]:
        assert s.duration_s >= SEGMENT_TARGET_S
    assert abs(sum(s.duration_s for s in segs) - plan.total_s) <= 1 / float(plan.fps)
    for a, b in zip(segs, segs[1:]):
        last, first = a.pieces[-1], b.pieces[0]
        assert last.item_index == first.item_index
        assert first.dissolve_in is False
        assert first.src_in == pytest.approx(last.src_out)
        it = plan.items[last.item_index]
        assert last.src_out >= it.src_in + DISSOLVE_S - 1e-9
        assert last.src_out <= it.src_out - DISSOLVE_S + 1e-9
    # every piece after the first of a segment dissolves in
    for s in segs:
        assert all(p.dissolve_in for p in s.pieces[1:])
    assert segs[0].pieces[0].dissolve_in is False
    assert segs[0].pieces[0].path == tmp_path / "id0.mov"


def test_split_segments_caps_pieces_per_segment(tmp_path):
    from pianoflow.render import split_segments

    plan = _plan([_item(i, 20.0) for i in range(100)])
    segs = split_segments(plan, tmp_path, max_pieces=4)
    assert all(len(s.pieces) <= 4 for s in segs)
    assert abs(sum(s.duration_s for s in segs) - plan.total_s) <= 1 / float(plan.fps)
    fps = float(plan.fps)
    for s in segs[:-1]:  # cuts land on the frame grid
        assert abs(s.duration_s * fps - round(s.duration_s * fps)) < 1e-6


def test_split_segments_long_clip_split_several_times(tmp_path):
    from pianoflow.render import split_segments

    plan = _plan([_item(0, 50.0), _item(1, 10.0)])
    segs = split_segments(plan, tmp_path, target_s=15)
    assert [p.item_index for p in segs[0].pieces] == [0]
    assert len(segs) >= 3
    assert abs(sum(s.duration_s for s in segs) - plan.total_s) <= 1 / float(plan.fps)


# ---------------------------------------------------------------- filters / args

def test_piece_filter_vulkan_has_libplacebo_lut_normalized(tmp_path):
    from pianoflow.render import SegPiece, piece_filter

    it = _item(0, 10.0, brightness=0.03, temp=-200)
    lut = tmp_path / "Québec" / "O'Hare warm.cube"
    p = SegPiece(0, tmp_path / it.clone_rel, it.src_in, it.src_out, False)
    f = piece_filter(p, it, NTSC, lut, "vulkan")
    assert f.startswith("libplacebo=")
    assert "w=3840:h=2160" in f and "fps=30000/1001" in f and "format=nv12" in f
    assert "colorspace=bt709" in f and "color_primaries=bt709" in f and "color_trc=bt709" in f
    assert "range=tv" in f and "brightness=0.03" in f and "temperature=6300" in f
    assert "lut_type=normalized" in f
    assert "O\\\\\\'Hare" in f  # option-level \' then graph-level escaping
    assert "'Hare" not in f.replace("\\'", "")
    assert "\\\\:" in f  # drive-letter colon: option-level \: then graph-level \\:
    assert "frame_mixer" not in f


def test_piece_filter_no_lut(tmp_path):
    from pianoflow.render import SegPiece, piece_filter

    it = _item(0, 10.0)
    p = SegPiece(0, tmp_path / it.clone_rel, it.src_in, it.src_out, False)
    f = piece_filter(p, it, NTSC, None, "vulkan")
    assert "lut" not in f


def test_piece_filter_frame_mixer_only_for_odd_ratio(tmp_path):
    from pianoflow.render import SegPiece, piece_filter

    it25 = _item(0, 10.0, fps=Fraction(25))
    it5994 = _item(1, 10.0, fps=Fraction(60000, 1001))
    p25 = SegPiece(0, tmp_path / "a", 0.5, 10.5, False)
    p5994 = SegPiece(1, tmp_path / "b", 0.5, 10.5, False)
    assert "frame_mixer=mitchell_clamp" in piece_filter(p25, it25, NTSC, None, "vulkan")
    assert "frame_mixer" not in piece_filter(p5994, it5994, NTSC, None, "vulkan")
    assert "framerate=" in piece_filter(p25, it25, NTSC, None, "cuda_cpu")
    assert "framerate=" not in piece_filter(p5994, it5994, NTSC, None, "cuda_cpu")


def test_piece_filter_cuda_cpu_chain(tmp_path):
    from pianoflow.render import SegPiece, piece_filter

    it = _item(0, 10.0, brightness=0.02, temp=300)
    p = SegPiece(0, tmp_path / "a", 0.5, 10.5, False)
    f = piece_filter(p, it, NTSC, tmp_path / "w.cube", "cuda_cpu")
    order = ["scale_cuda", "hwdownload", "zscale", "lut3d=", "interp=tetrahedral"]
    pos = [f.index(k) for k in order]
    assert pos == sorted(pos)
    assert f.endswith("format=p010le")
    # ruling R19: no per-clip normalisation on the cuda_cpu fallback
    assert "eq=" not in f and "colortemperature" not in f


def test_render_version_bumped_for_r17_r19():
    from pianoflow.render import RENDER_VERSION

    assert RENDER_VERSION >= 3


def _seg_plan(tmp_path):
    from pianoflow.render import split_segments

    plan = _plan([_item(i, 8.0) for i in range(5)])
    segs = split_segments(plan, tmp_path, target_s=SEGMENT_TARGET_S, max_pieces=10)
    assert len(segs) == 1
    return plan, segs[0]


def test_segment_args_uses_xfade_vulkan_and_bitrate(tmp_path):
    from pianoflow.render import segment_args

    plan, seg = _seg_plan(tmp_path)
    out = tmp_path / "seg_0000.mp4"
    args = segment_args(seg, plan, tmp_path / "w.cube", "vulkan", out)
    s = " ".join(map(str, args))
    assert args.count("-i") == len(seg.pieces) == 5
    assert args.count("-ss") == 5 and args.count("-t") == 5
    assert "-init_hw_device" in args and "-hwaccel" in args and "vulkan" in args
    graph = args[args.index("-filter_complex") + 1]
    assert graph.count("xfade_vulkan=transition=fade:duration=1:offset=") == 4
    assert graph.count("libplacebo=") == 5
    # offsets: 7, 14, 21, 28 (8 s clips, 1 s dissolve)
    for o in (7, 14, 21, 28):
        assert f"offset={o:.6f}" in graph
    for kv in ("-c:v h264_vulkan", "-rc_mode vbr", "-b:v 40M", "-maxrate 45M",
               "-profile:v high", "-g 60", "-an", "-r 30000/1001",
               "-color_primaries bt709", "-color_trc bt709", "-colorspace bt709"):
        assert kv in s
    n = round(seg.duration_s * float(plan.fps))
    assert args[args.index("-frames:v") + 1] == str(n)
    assert args[-1] == str(out)


def test_segment_args_cuda_cpu(tmp_path):
    from pianoflow.render import segment_args

    plan, seg = _seg_plan(tmp_path)
    args = segment_args(seg, plan, None, "cuda_cpu", tmp_path / "o.mp4")
    s = " ".join(map(str, args))
    graph = args[args.index("-filter_complex") + 1]
    assert graph.count("xfade=transition=fade:duration=1:offset=") == 4
    assert "xfade_vulkan" not in graph and "libplacebo" not in graph
    assert "hwupload_cuda" in graph
    for kv in ("-c:v h264_nvenc", "-preset p5", "-rc vbr", "-b:v 40M", "-maxrate 45M",
               "-profile:v high", "-an"):
        assert kv in s
    # the 10-bit pieces are dithered down once, right before the 8-bit encoder
    assert "format=yuv420p,hwupload_cuda" in graph and "zscale=dither" not in graph


def test_estimate_output_bytes():
    from pianoflow.render import estimate_output_bytes

    assert estimate_output_bytes(100.0) == int(100 * 45e6 / 8 * 1.05)


# ---------------------------------------------------------------- render_plan (no GPU)

DU = namedtuple("DU", "total used free")


def _big_plan():
    items = [_item(i, 18.0) for i in range(640)]
    return _plan(items, duration_s=10800)


def test_disk_precheck(monkeypatch, tmp_path):
    import pianoflow.render as r

    plan = _big_plan()
    assert plan.total_s > 10000
    monkeypatch.setattr(r.shutil, "disk_usage", lambda p: DU(10**12, 10**12 - 10 * 10**9, 10 * 10**9))
    with pytest.raises(r.RenderError) as ei:
        r.render_plan(None, plan, tmp_path / "clones", None, tmp_path / "a.m4a",
                      tmp_path / "out" / "v.mp4", tmp_path / "work", "vulkan")
    assert "GB" in str(ei.value) and "Không đủ dung lượng" in str(ei.value)


def test_progress_runs_from_start_to_end(monkeypatch, tmp_path):
    import pianoflow.render as r

    plan = _plan([_item(i, 8.0) for i in range(5)])
    monkeypatch.setattr(r.shutil, "disk_usage", lambda p: DU(10**13, 0, 10**13))
    for it in plan.items:
        p = tmp_path / "clones" / local_name(it)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    rendered, concatenated = [], []

    def fake_seg(ff, seg, plan_, lut, backend, out, **kw):
        out.write_bytes(b"seg")
        rendered.append(seg.index)

    monkeypatch.setattr(r, "_render_segment", fake_seg)
    monkeypatch.setattr(r, "_concat_and_mux", lambda ff, segs, audio, out, workdir, **kw:
                        concatenated.append(out))
    msgs = []
    r.render_plan(None, plan, tmp_path / "clones", None, tmp_path / "a.m4a",
                  tmp_path / "out" / "v.mp4", tmp_path / "work", "vulkan",
                  on_progress=lambda f, m: msgs.append((f, m)))
    assert rendered == list(range(len(r.split_segments(plan, tmp_path / "clones")))) and concatenated
    fr = [f for f, _ in msgs]
    assert fr == sorted(fr) and fr[-1] == pytest.approx(1.0)


def test_missing_clone_error_message(monkeypatch, tmp_path):
    import pianoflow.render as r

    plan = _plan([_item(i, 8.0) for i in range(3)])
    monkeypatch.setattr(r.shutil, "disk_usage", lambda p: DU(10**13, 0, 10**13))
    with pytest.raises(r.RenderError) as ei:
        r.render_plan(None, plan, tmp_path / "clones", None, tmp_path / "a.m4a",
                      tmp_path / "out" / "v.mp4", tmp_path / "work", "vulkan")
    msg = str(ei.value)
    assert msg.startswith("Không đọc được file nguồn: ")
    assert "id0.mov" in msg and "tải lại nguồn" in msg


def test_concat_list_escapes_apostrophe(tmp_path):
    from pianoflow.render import write_concat_list

    segs = [tmp_path / "O'Hare" / "seg_0000.mp4", tmp_path / "Québec" / "seg_0001.mp4"]
    lst = tmp_path / "list.txt"
    write_concat_list(segs, lst)
    text = lst.read_text(encoding="utf-8")
    assert "O'\\''Hare" in text and "Québec" in text
    assert text.count("file '") == 2


# ---------------------------------------------------------------- GPU end to end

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


def _e2e_setup(make_clip, tmp_path):
    clone_root = tmp_path / "clone root"
    specs = [("a", "Alps", "30000/1001"), ("b", "Québec", "25"), ("O'Hare view", "US", "30000/1001"),
             ("d", "Alps", "25"), ("e", "Alps", "30000/1001"), ("f", "Alps", "30000/1001"),
             ("g", "Alps", "30000/1001")]
    items = []
    for i, (name, folder, fps) in enumerate(specs):
        src = make_clip(name, 8, fps=fps, size="640x360")
        rel = f"{folder}/{name}.mov.mp4"
        dst = clone_root / f"id{i}.mov"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        length = 7.0 if i < 6 else 4.0  # 6×7 + 4 − 6×1 = 40 s
        items.append(PlanItem(clip_id=f"id{i}", rel_path=rel[:-4], clone_rel=rel, src_in=0.5,
                              src_out=0.5 + length, src_fps=Fraction(fps), score=1.0,
                              topic=folder, norm_brightness=0.02 * (i % 3 - 1),
                              norm_temperature_k=100.0 * (i % 3 - 1)))
    plan = _plan(items, duration_s=40.0)
    assert plan.total_s == pytest.approx(40.0)
    lut = _write_warm_lut(tmp_path / "LUTs" / "O'Hare warm.cube")
    return plan, clone_root, lut


def _decode_errors(ff, path: Path) -> str:
    r = subprocess.run([str(ff.ffmpeg), "-v", "error", "-i", str(path), "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.stderr.strip()


def _min_luma(ff, path: Path) -> float:
    """Lowest per-frame average luma (10-bit units) over the whole video."""
    r = subprocess.run([str(ff.ffmpeg), "-hide_banner", "-i", str(path), "-vf",
                        "scale=480:-2,signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-",
                        "-an", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    vals = [float(line.split("=", 1)[1]) for line in r.stdout.splitlines()
            if line.startswith("lavfi.signalstats.YAVG=")]
    assert vals, r.stderr[-2000:]
    return min(vals)


@pytest.mark.gpu
def test_render_small_plan_end_to_end(ff, make_clip, make_tone, tmp_path, ffprobe_json):
    import time

    from pianoflow.render import render_plan

    plan, clone_root, lut = _e2e_setup(make_clip, tmp_path)
    audio = make_tone("music", 41)
    out = tmp_path / "out dir" / "Phim O'Hare.mp4"
    work = tmp_path / "work"
    prog = []
    t0 = time.perf_counter()
    render_plan(ff, plan, clone_root, lut, audio, out, work, "vulkan",
                on_progress=lambda f, m: prog.append((f, m)), segment_target_s=15)
    elapsed = time.perf_counter() - t0
    assert out.exists()
    info = ffprobe_json(out)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert any(s["codec_type"] == "audio" for s in info["streams"])
    assert v["width"] == 3840 and v["height"] == 2160
    assert v["codec_name"] == "h264" and v["pix_fmt"] == "yuv420p"
    assert v.get("color_primaries") == "bt709" and v.get("color_transfer") == "bt709"
    assert abs(float(v["duration"]) - 40.0) <= 1 / 29.97 + 1e-6
    assert len(list(work.glob("seg_*.mp4"))) == 3
    assert not list(work.glob("*.part.mp4"))
    assert _decode_errors(ff, out) == ""
    # no black flash at segment / piece starts (libplacebo fps needs zero-based pts)
    assert _min_luma(ff, out) > 150
    print(f"\nE2E render: 40 s @ 29.97 = 1199 frames in {elapsed:.1f} s "
          f"-> {1199 / elapsed:.0f} fps overall")


@pytest.mark.gpu
def test_resume_after_missing_clone(ff, make_clip, make_tone, tmp_path):
    from pianoflow.render import RenderError, render_plan, split_segments

    plan, clone_root, lut = _e2e_setup(make_clip, tmp_path)
    audio = make_tone("music", 41)
    out = tmp_path / "out" / "v.mp4"
    work = tmp_path / "work"
    segs = split_segments(plan, clone_root, target_s=15)
    assert len(segs) == 3
    early = {p.path for s in segs[:2] for p in s.pieces}
    victim = next(p.path for p in segs[2].pieces if p.path not in early)
    hidden = victim.with_name(victim.name + ".hidden")
    victim.rename(hidden)
    with pytest.raises(RenderError) as ei:
        render_plan(ff, plan, clone_root, lut, audio, out, work, "vulkan", segment_target_s=15)
    assert str(victim) in str(ei.value)
    seg0 = work / "seg_0000.mp4"
    assert seg0.exists()
    m0 = seg0.stat().st_mtime_ns
    hidden.rename(victim)
    render_plan(ff, plan, clone_root, lut, audio, out, work, "vulkan", segment_target_s=15)
    assert seg0.stat().st_mtime_ns == m0
    assert out.exists()
    assert _decode_errors(ff, out) == ""


@pytest.mark.gpu
def test_detect_backend_vulkan(ff, make_clip):
    from pianoflow.render import detect_backend

    assert detect_backend(ff, make_clip("s", 2)) == "vulkan"


@pytest.mark.gpu
def test_render_cuda_cpu_backend_small(ff, make_clip, make_tone, tmp_path):
    from pianoflow.render import render_plan

    plan, clone_root, lut = _e2e_setup(make_clip, tmp_path)
    audio = make_tone("music", 41)
    out = tmp_path / "out" / "cpu.mp4"
    render_plan(ff, plan, clone_root, lut, audio, out, tmp_path / "w", "cuda_cpu",
                segment_target_s=15)
    p = ff.probe(out)
    assert p.width == 3840 and p.pix_fmt == "yuv420p" and p.has_audio
    assert abs(p.duration - 40.0) <= 0.1


def test_detect_backend_falls_back(tmp_path, caplog):
    from pianoflow.ffmpeg import FFmpegError
    from pianoflow.render import detect_backend

    class FakeFF:
        def __init__(self, ok_caps: bool):
            self.ok = ok_caps

        def has_filter(self, n):
            return self.ok

        def has_encoder(self, n):
            return self.ok

        def run(self, args, **kw):
            raise FFmpegError("ffmpeg exited with code 1", "VK_ERROR_INITIALIZATION_FAILED")

    with caplog.at_level("WARNING"):
        assert detect_backend(FakeFF(False), tmp_path / "s.mp4") == "cuda_cpu"
        assert detect_backend(FakeFF(True), tmp_path / "s.mp4") == "cuda_cpu"
    assert "VK_ERROR_INITIALIZATION_FAILED" in caplog.text and "CUDA" in caplog.text


# ---------------------------------------------------------------- fix round 1

def test_cuda_cpu_zscale_gets_explicit_input_tags(tmp_path):
    from pianoflow.render import ColorTags, SegPiece, piece_filter

    it = _item(0, 10.0)
    p = SegPiece(0, tmp_path / "a", 0.5, 10.5, False)
    untagged = piece_filter(p, it, NTSC, None, "cuda_cpu")
    assert "primariesin=bt709:transferin=bt709:matrixin=bt709:rangein=limited" in untagged
    p3 = ColorTags.from_probe("smpte432", "iec61966-2-1", None)
    f = piece_filter(p, it, NTSC, None, "cuda_cpu", p3)
    assert "primariesin=smpte432:transferin=iec61966-2-1:matrixin=bt709" in f
    assert "primaries=709:transfer=709:matrix=709" in f
    assert ColorTags.from_probe("unknown", "reserved", "") == ColorTags()


def test_split_segments_cap_holds_with_short_clip(tmp_path):
    from pianoflow.render import split_segments

    plan = _plan([_item(0, 10.0), _item(1, 10.0), _item(2, 1.8), _item(3, 10.0),
                  _item(4, 10.0), _item(5, 1.8), _item(6, 10.0)])
    segs = split_segments(plan, tmp_path, target_s=600, max_pieces=3)
    assert all(len(s.pieces) <= 3 for s in segs)
    assert abs(sum(s.duration_s for s in segs) - plan.total_s) <= 1 / float(plan.fps)
    for a, b in zip(segs, segs[1:]):
        last = a.pieces[-1]
        it = plan.items[last.item_index]
        assert it.src_in + DISSOLVE_S - 1e-9 <= last.src_out <= it.src_out - DISSOLVE_S + 1e-9
        assert b.pieces[0].item_index == last.item_index
        assert b.pieces[0].src_in == pytest.approx(last.src_out)
    # every item is covered exactly in order
    order = [p.item_index for s in segs for p in s.pieces]
    assert sorted(set(order)) == list(range(7)) and order == sorted(order)


def test_split_segments_cap_impossible_raises(tmp_path):
    from pianoflow.render import split_segments

    plan = _plan([_item(0, 10.0), _item(1, 1.8), _item(2, 1.8), _item(3, 10.0)])
    with pytest.raises(ValueError):
        split_segments(plan, tmp_path, target_s=600, max_pieces=3)


def _prep_clones(plan, root):
    for it in plan.items:
        p = root / local_name(it)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")


def test_resume_ignores_missing_clone_of_finished_segment(monkeypatch, tmp_path):
    import pianoflow.render as r

    plan = _plan([_item(i, 8.0) for i in range(8)])
    root = tmp_path / "clones"
    _prep_clones(plan, root)
    monkeypatch.setattr(r.shutil, "disk_usage", lambda p: DU(10**13, 0, 10**13))
    segs = r.split_segments(plan, root)
    assert len(segs) >= 2
    rendered = []

    def fake_seg(ff, seg, plan_, lut, backend, out, **kw):
        out.write_bytes(b"seg")
        rendered.append(seg.index)

    expected = {r._seg_path(tmp_path / "work", s.index): round(s.duration_s * plan.fps)
                for s in segs}
    monkeypatch.setattr(r, "_render_segment", fake_seg)
    monkeypatch.setattr(r, "_concat_and_mux", lambda *a, **k: None)
    monkeypatch.setattr(r, "count_frames", lambda ff, path: expected.get(path, -1))
    fake_ff = object()
    r.render_plan(fake_ff, plan, root, None, tmp_path / "a.m4a", tmp_path / "o" / "v.mp4",
                  tmp_path / "work", "vulkan")
    assert rendered == list(range(len(segs)))
    # clone used only by segment 0 disappears; segment 0 is done -> resume must not stop
    later = {p.path for s in segs[1:] for p in s.pieces}
    only0 = next(p.path for p in segs[0].pieces if p.path not in later)
    only0.unlink()
    rendered.clear()
    (tmp_path / "work" / "seg_0001.mp4").unlink()
    r.render_plan(fake_ff, plan, root, None, tmp_path / "a.m4a", tmp_path / "o" / "v.mp4",
                  tmp_path / "work", "vulkan")
    assert rendered == [1]


def test_short_segment_with_vanished_clone_reports_clone(monkeypatch, tmp_path):
    import pianoflow.render as r

    plan = _plan([_item(i, 8.0) for i in range(2)])
    root = tmp_path / "clones"
    _prep_clones(plan, root)
    seg = r.split_segments(plan, root)[0]
    victim = seg.pieces[1].path

    class FakeFF:
        def run(self, args, **kw):  # share drops mid-run: ffmpeg sees EOF, exits 0
            victim.unlink()
            Path(args[-1]).write_bytes(b"short")
            return ""

    monkeypatch.setattr(r, "count_frames", lambda ff, path: 10)
    monkeypatch.setattr(r, "probe_source", lambda ff, path: r.SourceInfo())
    with pytest.raises(r.RenderError) as ei:
        r._render_segment(FakeFF(), seg, plan, None, "vulkan", tmp_path / "seg_0000.mp4")
    assert str(ei.value).startswith("Không đọc được file nguồn: ") and str(victim) in str(ei.value)
    assert not (tmp_path / "seg_0000.mp4").exists()


def _make_tagged_clip(ff, path: Path, tags: dict | None, seconds: float = 5) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    x265 = "log-level=error"
    extra: list[str] = []
    if tags:
        x265 += (f":colorprim={tags['primaries']}:transfer={tags['transfer']}"
                 f":colormatrix={tags['matrix']}")
        extra = ["-color_primaries", tags["primaries"], "-color_trc", tags["transfer"],
                 "-colorspace", tags["matrix"]]
    subprocess.run([str(ff.ffmpeg), "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"testsrc2=s=640x360:r=30000/1001:d={seconds}", "-c:v", "libx265",
                    "-pix_fmt", "yuv420p10le", "-x265-params", x265, *extra, "-an", str(path)],
                   check=True)
    return path


@pytest.mark.gpu
@pytest.mark.parametrize("backend", ["vulkan", "cuda_cpu"])
def test_untagged_and_p3_clones_render(ff, make_tone, tmp_path, ffprobe_json, backend):
    from pianoflow.render import render_plan

    root = tmp_path / "clones"
    _make_tagged_clip(ff, root / "u.mp4", None)
    _make_tagged_clip(ff, root / "p.mp4", {"primaries": "smpte432",
                                                  "transfer": "iec61966-2-1",
                                                  "matrix": "bt709"})
    v0 = next(s for s in ffprobe_json(root / "u.mp4")["streams"])
    assert v0.get("color_primaries") in (None, "unknown")
    v1 = next(s for s in ffprobe_json(root / "p.mp4")["streams"])
    assert v1.get("color_primaries") == "smpte432"
    items = [PlanItem("u", "U/untagged.mp4", "", 0.5, 4.5, NTSC, 1.0, "U", 0.0, 0.0),
             PlanItem("p", "P/p3.mp4", "", 0.5, 4.5, NTSC, 1.0, "P", 0.0, 0.0)]
    plan = _plan(items)
    out = tmp_path / "out" / f"{backend}.mp4"
    render_plan(ff, plan, root, None, make_tone("m", 10), out, tmp_path / "w", backend)
    p = ff.probe(out)
    assert p.width == 3840 and p.pix_fmt == "yuv420p" and p.primaries == "bt709"
    assert abs(p.duration - plan.total_s) <= 0.1
    assert _decode_errors(ff, out) == ""


def test_segment_joins_frame_exact_with_off_grid_starts(tmp_path):
    """Items whose timeline start is off the output frame grid (7.008 s clips at 29.97):
    a continued item must resume with the frame after the one shown before the join, and
    the next dissolve must land on the same frame as in an uncut render (xfade rounds its
    offset to the nearest frame)."""
    import math
    import re

    from pianoflow.render import segment_args, split_segments

    items = [_item(i, 7.008) for i in range(12)]
    plan = _plan(items)
    fps = plan.fps
    starts, t = [], 0.0
    for it in items:
        starts.append(t)
        t += (it.src_out - it.src_in) - DISSOLVE_S
    segs = split_segments(plan, tmp_path, target_s=15)
    assert len(segs) >= 3
    seg_start_f = 0
    for a, b in zip(segs, segs[1:]):
        seg_start_f += round(a.duration_s * fps)
        j = b.pieces[0].item_index
        shown_f = round(starts[j] * fps)  # frame where item j was first shown
        first = math.ceil(items[j].src_in * fps) / fps  # first decoded source frame
        assert b.pieces[0].src_in == pytest.approx(
            float(first) + (seg_start_f - shown_f) / float(fps) - 1e-4, abs=1e-6)
        if len(b.pieces) > 1:  # next dissolve: same frame as the uncut timeline
            args = segment_args(b, plan, None, "vulkan", tmp_path / "o.mp4")
            graph = args[args.index("-filter_complex") + 1]
            off = float(re.search(r"offset=([0-9.]+)", graph).group(1))
            assert round(off * fps) == round(starts[j + 1] * fps) - seg_start_f


def test_segment_joins_phase_exact_for_mixed_fps(tmp_path):
    """23.976 clips in a 29.97 plan are frame-mixed: a join is only seamless where the
    source and output frame grids coincide (every 5 output frames), and the continuation
    must seek onto that source frame."""
    import math

    from pianoflow.render import split_segments

    src = Fraction(24000, 1001)
    items = [_item(i, 9.01, fps=src) for i in range(12)]
    plan = _plan(items)
    fps = plan.fps
    starts, t = [], 0.0
    for it in items:
        starts.append(t)
        t += (it.src_out - it.src_in) - DISSOLVE_S
    segs = split_segments(plan, tmp_path, target_s=15)
    assert len(segs) >= 3
    seg_start_f = 0
    for a, b in zip(segs, segs[1:]):
        seg_start_f += round(a.duration_s * fps)
        j = b.pieces[0].item_index
        n = seg_start_f - round(starts[j] * fps)
        assert n % 5 == 0
        k = (b.pieces[0].src_in + 1e-4) * src  # on the source frame grid
        assert abs(k - round(k)) < 1e-6
        first = math.ceil(0.5 * src) / src
        assert b.pieces[0].src_in == pytest.approx(float(first + Fraction(n) / fps) - 1e-4, abs=1e-6)


# ---------------------------------------------------------------- final fix wave

def _src_uv(ff, clip):
    from pianoflow.verify import _STATS, _run_ff, _uv_avg

    err = _run_ff(ff, ["-i", clip, "-vf", _STATS, "-frames:v", "1", "-an", "-f", "null", "-"],
                  timeout=60)
    u, v = _uv_avg(err)
    return u / 1023.0, v / 1023.0


def _vulkan_frame_uv(ff, clip, temp_k):
    from pianoflow.render import SegPiece, piece_filter
    from pianoflow.verify import _STATS, _run_ff, _uv_avg

    it = _item(0, 2.0, temp=temp_k)
    chain = ("setpts=PTS-STARTPTS," + piece_filter(SegPiece(0, clip, 0.5, 2.5, False), it,
                                                   NTSC, None, "vulkan")
             + ",hwdownload,format=p010le," + _STATS)
    err = _run_ff(ff, ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk", "-threads",
                       "1", "-hwaccel", "vulkan", "-hwaccel_output_format", "vulkan",
                       "-ss", "0.5", "-i", clip, "-vf", chain, "-frames:v", "1", "-an",
                       "-f", "null", "-"], timeout=120)
    return _uv_avg(err)


@pytest.mark.gpu
def test_white_balance_normalisation_moves_warm_clip_toward_mean(ff, make_clip):
    """C1 / ruling R17: the planner's kelvin offset must pull a warm clip toward the mean."""
    from pianoflow.catalog import ClipRecord
    from pianoflow.planner import normalisation

    warm = make_clip("warm", 2, size="320x180", color="0xC89060")
    neutral = make_clip("neutral", 2, size="320x180", color="0x909090")
    recs = []
    for name, clip in (("warm", warm), ("neutral", neutral)):
        u, v = _src_uv(ff, clip)
        recs.append(ClipRecord(name, name, "T", 1, 0.0, 2.0, NTSC, 320, 180, "bt709", "bt709",
                               [], 80.0, 0.5, u, v))
    mu = sum(r.mean_u for r in recs) / 2
    mv = sum(r.mean_v for r in recs) / 2
    _, k = normalisation(recs[0], 0.5, mu, mv)
    assert k > 0  # warmer than the mean -> positive offset
    mean_vu = (mv - mu) * 1023.0
    u0, v0 = _vulkan_frame_uv(ff, warm, 0.0)
    u1, v1 = _vulkan_frame_uv(ff, warm, k)
    assert abs((v1 - u1) - mean_vu) < abs((v0 - u0) - mean_vu)


def test_piece_filter_centre_crops_to_16_9(tmp_path):
    """Ruling R20: never stretch; non-16:9 sources are centre-cropped before scaling."""
    from pianoflow.render import SegPiece, piece_filter

    it = _item(0, 10.0)
    p = SegPiece(0, tmp_path / "a", 0.5, 10.5, False)
    v = piece_filter(p, it, NTSC, None, "vulkan")
    assert r"crop_w=min(iw\,ih*16/9)" in v and r"crop_h=min(ih\,iw*9/16)" in v
    c = piece_filter(p, it, NTSC, None, "cuda_cpu")
    assert c.startswith(r"crop=w=min(iw\,ih*16/9):h=min(ih\,iw*9/16),scale_cuda=")


def _make_bars_clip(ff, path: Path) -> Path:
    """512x270 (4096x2160 proportions): grey with 16-px red bars at both sides. A correct
    centre crop to 16:9 (480x270) removes the bars completely."""
    path.parent.mkdir(parents=True, exist_ok=True)
    src = ("color=c=gray:s=512x270:r=30000/1001:d=6,"
           "drawbox=x=0:y=0:w=16:h=270:c=red:t=fill,drawbox=x=496:y=0:w=16:h=270:c=red:t=fill")
    subprocess.run([str(ff.ffmpeg), "-y", "-v", "error", "-f", "lavfi", "-i", src,
                    "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-x265-params",
                    "log-level=error", "-an", str(path)], check=True, timeout=120)
    return path


@pytest.mark.gpu
@pytest.mark.parametrize("backend", ["vulkan", "cuda_cpu"])
def test_wide_source_rendered_without_squeeze(ff, make_tone, tmp_path, backend):
    from pianoflow.render import render_plan
    from pianoflow.verify import _run_ff, _uv_avg

    root = tmp_path / "clones"
    _make_bars_clip(ff, root / "w.mp4")
    items = [PlanItem("w", "W/wide.mp4", "", 0.5, 5.0, NTSC, 1.0, "W", 0.0, 0.0)
             for i in range(2)]
    plan = _plan(items)
    out = tmp_path / "out" / f"{backend}.mp4"
    render_plan(ff, plan, root, None, make_tone("m", 12), out, tmp_path / "w", backend)
    p = ff.probe(out)
    assert (p.width, p.height) == (3840, 2160)
    for x in (0, 3800):  # left and right 40-px columns: grey, not red
        err = _run_ff(ff, ["-ss", "2", "-i", out, "-vf",
                           f"crop=40:2160:{x}:0,format=yuv420p10le,signalstats,metadata=print",
                           "-frames:v", "1", "-an", "-f", "null", "-"], timeout=120)
        _, v = _uv_avg(err)
        assert v < 600, (backend, x, v)


def test_count_frames_uses_index_then_packets(monkeypatch, tmp_path):
    import pianoflow.render as r
    f = tmp_path / "a.mp4"
    f.write_bytes(b"x")
    seen = []

    def probe(ff, path, opts, entry, timeout):
        seen.append(entry)
        return {"nb_frames": -1, "nb_read_packets": 77}[entry]

    monkeypatch.setattr(r, "_probe_int", probe)
    assert r.count_frames(None, f) == 77 and seen == ["nb_frames", "nb_read_packets"]
    monkeypatch.setattr(r, "_probe_int", lambda ff, path, opts, entry, timeout: 15000)
    assert r.count_frames(None, f) == 15000


def test_moov_reserve_covers_measured_index_size():
    import pianoflow.render as r
    assert r.moov_reserve_bytes(15000, 600.0) > 3 * 419466  # measured on a 10 min output
    assert r.moov_reserve_bytes(323676, 10800.0) < 40 * 2**20


# ---------------------------------------------------------------- originals: GPU or CPU decode

@pytest.mark.parametrize("codec,pix,expected", [
    ("h264", "yuv420p", True), ("h264", "yuvj420p", True), ("h264", "yuv420p10le", False),
    ("h264", "yuv422p", False), ("hevc", "yuv420p10le", True), ("hevc", "yuv422p10le", False),
    ("prores", "yuv422p10le", False), ("prores", "yuv444p10le", False), ("", "", False)])
def test_gpu_decodable(codec, pix, expected):
    from pianoflow.render import gpu_decodable

    assert gpu_decodable(codec, pix) is expected


@pytest.mark.parametrize("backend", ["vulkan", "cuda_cpu"])
def test_segment_args_cpu_input_gets_no_hwaccel_and_all_threads(tmp_path, backend):
    import pianoflow.render as r

    plan = _plan([_item(i, 8.0) for i in range(2)])
    seg = r.split_segments(plan, tmp_path)[0]
    cpu, gpu = seg.pieces[0].path, seg.pieces[1].path
    info = {cpu: r.SourceInfo(gpu=False, full_range=True), gpu: r.SourceInfo()}
    args = r.segment_args(seg, plan, None, backend, tmp_path / "o.mp4", info=info)
    first, second = args.index(str(cpu)), args.index(str(gpu))
    assert "-hwaccel" not in args[:first] and "-threads" not in args[:first]
    assert "-hwaccel" in args[first:second]
    assert ("-threads" in args[first:second]) is (backend == "vulkan")
    graph = args[args.index("-filter_complex") + 1]
    if backend == "cuda_cpu":
        p0, p1 = graph.split(";")[0], graph.split(";")[1]
        assert "scale_cuda" not in p0 and "rangein=full" in p0 and f"zscale=w={r.OUT_WIDTH}" in p0
        assert "scale_cuda" in p1 and "rangein=limited" in p1
    # without info every input is decoded on the GPU, as before
    assert r.segment_args(seg, plan, None, backend, tmp_path / "o.mp4").count("-hwaccel") == 2


def test_segment_is_rendered_again_on_the_cpu_when_the_gpu_refuses_a_source(monkeypatch, tmp_path):
    import pianoflow.render as r
    from pianoflow.ffmpeg import FFmpegError

    plan = _plan([_item(i, 8.0) for i in range(2)])
    root = tmp_path / "clones"
    _prep_clones(plan, root)
    seg = r.split_segments(plan, root)[0]
    runs = []

    class FakeFF:
        def run(self, args, **kw):
            runs.append(args.count("-hwaccel"))
            if len(runs) == 1:
                raise FFmpegError("ffmpeg lỗi", "Failed setup for format vulkan")
            Path(args[-1]).write_bytes(b"ok")
            return ""

    monkeypatch.setattr(r, "probe_source", lambda ff, path: r.SourceInfo())
    monkeypatch.setattr(r, "count_frames", lambda ff, path: round(seg.duration_s * NTSC))
    r._render_segment(FakeFF(), seg, plan, None, "vulkan", tmp_path / "seg_0000.mp4")
    assert runs == [2, 0] and (tmp_path / "seg_0000.mp4").read_bytes() == b"ok"

    runs.clear()

    class AlwaysFails:
        def run(self, args, **kw):
            runs.append(args.count("-hwaccel"))
            raise FFmpegError("ffmpeg lỗi", "boom")

    with pytest.raises(r.RenderError, match="Lỗi khi dựng đoạn 1"):
        r._render_segment(AlwaysFails(), seg, plan, None, "vulkan", tmp_path / "seg_0001.mp4")
    assert runs == [2, 0]


def _make_original(ff, path: Path, kind: str, seconds: float = 6) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    enc = {"prores": ["-c:v", "prores_ks", "-profile:v", "2", "-pix_fmt", "yuv422p10le"],
           "h264": ["-c:v", "libx264", "-pix_fmt", "yuv420p"],
           "h264_10": ["-c:v", "libx264", "-pix_fmt", "yuv420p10le"],
           "h264_full": ["-c:v", "libx264", "-pix_fmt", "yuvj420p", "-color_range", "pc"]}[kind]
    ff.run(["-f", "lavfi", "-i", f"testsrc2=s=640x360:r=30000/1001:d={seconds}", *enc,
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
            "-an", str(path)])
    return path


@pytest.mark.gpu
def test_probe_source_tells_gpu_from_cpu_files(ff, tmp_path):
    from pianoflow.render import probe_source

    assert probe_source(ff, _make_original(ff, tmp_path / "a.mov", "prores")).gpu is False
    assert probe_source(ff, _make_original(ff, tmp_path / "b.mp4", "h264_10")).gpu is False
    got = probe_source(ff, _make_original(ff, tmp_path / "c.mp4", "h264_full"))
    assert got.gpu is True and got.full_range is True
    got = probe_source(ff, _make_original(ff, tmp_path / "d.mp4", "h264"))
    assert got.gpu is True and got.full_range is False
    assert probe_source(ff, tmp_path / "missing.mp4").gpu is False


@pytest.mark.gpu
@pytest.mark.parametrize("backend", ["vulkan", "cuda_cpu"])
def test_prores_and_h264_originals_render_in_one_video(ff, make_tone, tmp_path, backend):
    from pianoflow.render import count_frames, render_plan

    root = tmp_path / "nguon"
    kinds = ["prores", "h264", "h264_10", "h264_full", "prores"]
    items = []
    for i, kind in enumerate(kinds):
        ext = ".mov" if kind == "prores" else ".mp4"
        _make_original(ff, root / f"k{i}{ext}", kind)
        items.append(PlanItem(f"k{i}", f"T/clip {i}{ext}", "", 0.5, 5.5, NTSC, 1.0, "T", 0.0, 0.0))
    plan = _plan(items)   # 5 x 5 s - 4 x 1 s = 21 s
    out = tmp_path / "out" / f"{backend}.mp4"
    render_plan(ff, plan, root, None, make_tone("m", 25), out, tmp_path / "w", backend,
                segment_target_s=8)
    assert count_frames(ff, out) == round(plan.total_s * NTSC)
    p = ff.probe(out)
    assert (p.width, p.height, p.codec) == (3840, 2160, "h264")
