import subprocess
import threading
from fractions import Fraction
from pathlib import Path

import pytest

from pianoflow import join
from pianoflow.ffmpeg import Cancelled
from pianoflow.join import JoinError, Target, VideoInfo

NTSC = Fraction(30000, 1001)
T = Target(width=3840, height=2160, fps=NTSC, vhash="V", ahash="A")


def info(name, dur, **kw):
    base = dict(path=Path(f"X:/{name}.mp4"), size=int(dur * 5_000_000), duration=dur, vcodec="hevc",
                profile="Main 10", pix_fmt="yuv420p10le", width=3840, height=2160, fps=NTSC,
                vhash="V", acodec="aac", arate=48000, achannels=2, ahash="A", plain=True)
    return VideoInfo(**{**base, **kw})


def test_a_video_in_the_tools_format_is_copied_and_the_rest_is_encoded():
    files = [info("dep", 900, vcodec="h264", profile="High", pix_fmt="yuv420p", vhash="P",
                  arate=44100, ahash="Q"),
             info("tool", 36000),
             info("nosound", 600, acodec=None, arate=0, achannels=0, ahash=None),
             info("other-encoder", 3600, vhash="Z"),
             info("small", 60, width=1920, height=1080),
             info("extra-streams", 60, plain=False)]
    plan = join.plan_join(files, T)
    got = [(s.info.path.stem, s.video, s.audio) for s in plan.steps]
    assert got == [("dep", "encode", "encode"), ("tool", "copy", "copy"),
                   ("nosound", "copy", "silence"), ("other-encoder", "encode", "copy"),
                   ("small", "encode", "copy"), ("extra-streams", "copy", "copy")]
    assert [s.untouched for s in plan.steps] == [False, True, False, False, False, False]
    assert all(s.why for s in plan.steps if not s.untouched) and plan.steps[1].why == ()
    assert plan.total_s == sum(f.duration for f in files)
    # only what is written anew needs room in the work folder
    assert plan.work_bytes < plan.out_bytes and plan.work_bytes > 0
    assert plan.encode_s == 900 + 3600 + 60


def test_the_longest_video_sets_size_and_frame_rate():
    files = [info("a", 900, width=1920, height=1080, fps=Fraction(25)), info("b", 7200),
             info("c", 100, fps=Fraction(60))]
    assert join.reference(files).path.stem == "b"
    with pytest.raises(JoinError, match="ít nhất hai"):
        join.plan_join(files[:1], T)


def test_room_is_checked_on_the_drives_before_anything_is_written(monkeypatch, tmp_path):
    from collections import namedtuple
    usage = namedtuple("U", "total used free")
    plan = join.plan_join([info("a", 900, vhash="Z"), info("b", 36000)], T)
    monkeypatch.setattr(join.shutil, "disk_usage", lambda p: usage(0, 0, 10 * 2**30))
    with pytest.raises(JoinError, match="Không đủ dung lượng"):
        join.check_room(plan, tmp_path / "out.mp4", tmp_path / "work")
    monkeypatch.setattr(join.shutil, "disk_usage", lambda p: usage(0, 0, 10**13))
    join.check_room(plan, tmp_path / "out.mp4", tmp_path / "work")


# ---------------------------------------------------------------- real files, CPU encoder

def _h264_with_sound(ff, path: Path, seconds: float) -> Path:
    subprocess.run([str(ff.ffmpeg), "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"smptebars=s=320x180:r=25:d={seconds}", "-f", "lavfi", "-i",
                    f"sine=frequency=500:sample_rate=44100:duration={seconds}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(path)], check=True)
    return path


def test_join_encodes_what_differs_and_copies_what_fits(ff, make_clip, tmp_path):
    a = make_clip("a", 3)
    b = _h264_with_sound(ff, tmp_path / "b.mp4", 2)
    c = make_clip("c", 5)
    work = tmp_path / "work"
    infos = [join.probe(ff, p) for p in (a, b, c)]
    assert infos[0].acodec is None and infos[1].arate == 44100
    target = join.standard(ff, "cpu", join.reference(infos), work)
    assert (target.width, target.height, target.fps) == (640, 360, NTSC)
    plan = join.plan_join(infos, target)
    # nothing here was written by this machine's encoder: all three are encoded
    assert [s.video for s in plan.steps] == ["encode"] * 3
    assert [s.audio for s in plan.steps] == ["silence", "encode", "silence"]
    out1 = tmp_path / "out1.mp4"
    seen = []
    join.join(ff, plan, out1, work, "cpu", on_progress=lambda f, m: seen.append((f, m)))
    got = join.probe(ff, out1)
    assert abs(got.duration - 10) < 0.3 and (got.width, got.height, got.fps) == (640, 360, NTSC)
    assert (got.vhash, got.ahash, got.plain) == (target.vhash, target.ahash, True)
    assert seen[-1][0] == 1.0 and any("Đang mã hóa" in m for _f, m in seen)
    assert not work.exists()

    # the joined file is in the tool's format now: joined again, it is copied
    infos = [join.probe(ff, p) for p in (out1, b)]
    plan = join.plan_join(infos, join.standard(ff, "cpu", join.reference(infos), work))
    assert [(s.video, s.audio) for s in plan.steps] == [("copy", "copy"), ("encode", "encode")]
    out2 = tmp_path / "out2.mp4"
    join.join(ff, plan, out2, work, "cpu")
    assert abs(join.probe(ff, out2).duration - 12) < 0.4

    with pytest.raises(JoinError, match="trùng với một video nguồn"):
        join.join(ff, plan, out1, work, "cpu")
    stop = threading.Event()
    stop.set()
    with pytest.raises(Cancelled):
        join.join(ff, plan, tmp_path / "out3.mp4", work, "cpu", cancel=stop)
    assert not (tmp_path / "out3.mp4").exists()


def test_probe_refuses_what_is_not_a_video(ff, make_tone, tmp_path):
    with pytest.raises(JoinError, match="Không mở được"):
        join.probe(ff, tmp_path / "missing.mp4")
    with pytest.raises(JoinError, match="không có hình"):
        join.probe(ff, make_tone("only-sound", 2))
