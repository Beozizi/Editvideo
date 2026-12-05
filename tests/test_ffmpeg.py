import threading
import time
from fractions import Fraction

import pytest

from pianoflow.ffmpeg import Cancelled, FFmpegError


def test_probe_reads_fps_size_duration(ff, make_clip):
    clip = make_clip("c", 3, fps="25/1", size="640x360")
    info = ff.probe(clip)
    assert info.fps == Fraction(25)
    assert info.width == 640 and info.height == 360
    assert abs(info.duration - 3) < 0.1
    assert info.transfer == "bt709"
    assert info.has_audio is False


def test_run_reports_progress_and_raises_on_error(ff, tmp_path):
    seen = []
    ff.run(["-f", "lavfi", "-i", "testsrc=s=320x180:r=25:d=2", "-f", "null", "-"],
           duration_s=2, on_progress=seen.append)
    assert seen and seen[-1] >= 0.95
    with pytest.raises(FFmpegError) as ei:
        ff.run(["-i", str(tmp_path / "missing.mp4"), "-f", "null", "-"])
    assert ei.value.stderr_tail.strip()


def test_run_cancel(ff):
    ev = threading.Event()
    threading.Timer(0.5, ev.set).start()
    t0 = time.monotonic()
    with pytest.raises(Cancelled):
        ff.run(["-f", "lavfi", "-i", "testsrc=s=1280x720:r=30:d=60",
                "-c:v", "libx264", "-preset", "slow", "-f", "null", "-"],
               duration_s=60, cancel=ev)
    assert time.monotonic() - t0 < 3


def test_has_filter(ff):
    assert ff.has_filter("libplacebo")
    assert ff.has_filter("xfade_vulkan")
    assert not ff.has_filter("nope")
    assert ff.has_encoder("libx264")
    assert not ff.has_encoder("nope")


def test_probe_garbage_raises_ffmpeg_error(ff, tmp_path):
    import os
    bad = tmp_path / "junk.mov"
    bad.write_bytes(os.urandom(4096))
    with pytest.raises(FFmpegError):
        ff.probe(bad)
