import threading
from datetime import datetime
from fractions import Fraction
from pathlib import Path

import pytest

from pianoflow.catalog import Catalog, ClipRecord, clip_id_for, topic_of
from pianoflow.clone import (CloneQualityError, ReadThrottle, build_clone, clone_all,
                             clone_args, clone_rel_for, in_night_window)
from pianoflow.config import Settings
from pianoflow.ffmpeg import ProbeInfo
from pianoflow.spec import CLONE_BUFSIZE, CLONE_CQ, CLONE_MAXRATE, CLONE_MIN_PSNR


def _info(codec="h264", fps=Fraction(30000, 1001)):
    return ProbeInfo(duration=10.0, fps=fps, width=3840, height=2160, codec=codec,
                     pix_fmt="yuv420p", transfer="bt709", primaries="bt709",
                     bitrate=100_000_000, has_audio=False)


def test_clone_rel_for():
    assert clone_rel_for("Québec/a/b.MOV") == "Québec/a/b.MOV.mp4"
    assert clone_rel_for("T/x.mov") != clone_rel_for("T/x.mp4")


def test_clone_args_prores_uses_cpu_decode():
    args = clone_args(Path("a.mov"), Path("b.part.mp4"), _info("prores"))
    assert "-hwaccel" not in args
    assert "hevc_nvenc" in args and "-cq" in args and "main10" in args
    assert "-b:v" in args and args[args.index("-b:v") + 1] == "0"
    assert "tv" in args  # color_range
    assert args[args.index("-cq") + 1] == str(CLONE_CQ)
    assert args[args.index("-maxrate") + 1] == CLONE_MAXRATE
    assert args[args.index("-bufsize") + 1] == CLONE_BUFSIZE
    assert "p010le" in args


def test_clone_args_h264_uses_cuda():
    args = clone_args(Path("a.mp4"), Path("b.part.mp4"), _info("h264"))
    assert "-hwaccel" in args and "cuda" in args
    assert any("scale_cuda=format=p010le" in str(a) for a in args)
    assert "hvc1" in args and "-an" in args


def test_throttle_sleeps_to_limit():
    slept = []
    t = ReadThrottle(50, sleep=slept.append)
    t.after_file(100_000_000, 1.0)
    assert slept and slept[0] == pytest.approx(1.0, abs=0.05)


def test_throttle_no_sleep_when_slow():
    slept = []
    ReadThrottle(50, sleep=slept.append).after_file(10_000_000, 5.0)
    assert not slept


def test_night_window():
    assert in_night_window(datetime(2026, 1, 1, 23, 0))
    assert in_night_window(datetime(2026, 1, 1, 22, 0))
    assert in_night_window(datetime(2026, 1, 1, 6, 59))
    assert not in_night_window(datetime(2026, 1, 1, 7, 0))
    assert not in_night_window(datetime(2026, 1, 1, 12, 0))


@pytest.mark.gpu
def test_build_clone_roundtrip(ff, make_clip, tmp_path):
    src = make_clip("src", 4)
    dst = tmp_path / "out" / "Québec" / "src.mp4"
    res = build_clone(ff, src, dst, ff.probe(src))
    assert res.psnr >= CLONE_MIN_PSNR
    assert dst.exists()
    assert not list(dst.parent.glob("*.part.mp4"))
    p = ff.probe(dst)
    assert p.codec == "hevc" and p.pix_fmt == "yuv420p10le"


def _settings(tmp_path, ff):
    return Settings(ffmpeg_dir=ff.ffmpeg.parent, library_root=tmp_path / "lib",
                    clone_root=tmp_path / "clones", shared_dir=tmp_path / "sh",
                    cache_db=tmp_path / "c.db", output_root=tmp_path / "o",
                    machine_name="t", nas_read_limit_mbps=1e9)


def _add(cat, root, path, topic_root):
    st = path.stat()
    rel = path.relative_to(root).as_posix()
    cat.upsert(ClipRecord(clip_id=clip_id_for(rel), rel_path=rel, topic=topic_of(path, root),
                          size=st.st_size, mtime=st.st_mtime, duration=2.0,
                          fps=Fraction(30000, 1001), width=640, height=360,
                          transfer="bt709", primaries="bt709", keywords=[]))
    return clip_id_for(rel)


@pytest.mark.gpu
def test_clone_all_continues_after_broken_file(ff, make_clip, tmp_path):
    s = _settings(tmp_path, ff)
    (s.library_root / "T1").mkdir(parents=True)
    good = make_clip("good", 3)
    bad_src = make_clip("bad", 3)
    g = s.library_root / "T1" / "good.mp4"
    b = s.library_root / "T1" / "bad.mp4"
    g.write_bytes(good.read_bytes())
    data = bad_src.read_bytes()
    b.write_bytes(data[: len(data) // 3])  # truncated: moov missing
    cat = Catalog(s.cache_db)
    gid = _add(cat, s.library_root, g, None)
    bid = _add(cat, s.library_root, b, None)
    logs = []
    st = clone_all(ff, s, cat, night_only=False, limit=None, log=logs.append,
                   cancel=threading.Event())
    assert st.added == 1 and st.failed == 1
    assert cat.get(gid).clone_rel == "T1/good.mp4.mp4"
    assert (s.clone_root / "T1" / "good.mp4.mp4").exists()
    assert cat.get(bid).clone_failed.startswith("Lỗi clone: ")
    st2 = clone_all(ff, s, cat, night_only=False, limit=None, log=logs.append,
                    cancel=threading.Event())
    assert st2.added == 0 and st2.failed == 0


def test_clone_all_outside_window(tmp_path, monkeypatch):
    import pianoflow.clone as c
    cat = Catalog(tmp_path / "c.db")
    (tmp_path / "lib" / "T").mkdir(parents=True)
    p = tmp_path / "lib" / "T" / "a.mp4"
    p.write_bytes(b"x")
    _add(cat, tmp_path / "lib", p, None)
    monkeypatch.setattr(c, "in_night_window", lambda now: False)
    s = Settings(Path("."), tmp_path / "lib", tmp_path / "cl", tmp_path, tmp_path / "c.db",
                 tmp_path, "t", 60)
    st = clone_all(None, s, cat, night_only=True, limit=None, log=lambda m: None,
                   cancel=threading.Event())
    assert st.skipped_outside_window == 1 and st.added == 0


@pytest.mark.gpu
@pytest.mark.slow
@pytest.mark.parametrize("name", ["h264_4k_2997.mov", "prores_4k_23976.mov"])
def test_build_clone_real_4k_samples(ff, tmp_path, name):
    import os
    d = os.environ.get("PIANOFLOW_REAL_SAMPLES")
    if not d or not (Path(d) / name).exists():
        pytest.skip("PIANOFLOW_REAL_SAMPLES not set or sample missing")
    src = Path(d) / name
    info = ff.probe(src)
    dst = tmp_path / (name + ".mp4")
    res = build_clone(ff, src, dst, info)
    mbps = dst.stat().st_size * 8 / info.duration / 1e6
    print(f"{name}: psnr={res.psnr:.2f} dB, {mbps:.1f} Mbps")
    assert res.psnr >= CLONE_MIN_PSNR
    assert mbps <= 85
    out = ff.probe(dst)
    assert out.codec == "hevc" and out.pix_fmt == "yuv420p10le"
    assert out.fps == info.fps


# ------------------------------------------------------------ I1: transient failures

class _StubFF:
    def probe(self, path):
        return _info()


def _stub_setup(tmp_path, n=3):
    lib = tmp_path / "lib"
    (lib / "T").mkdir(parents=True)
    s = Settings(Path("."), lib, tmp_path / "cl", tmp_path / "sh", tmp_path / "c.db",
                 tmp_path / "out", "t", 1e9)
    cat = Catalog(s.cache_db)
    ids = []
    for i in range(n):
        p = lib / "T" / f"c{i}.mp4"
        p.write_bytes(b"x")
        ids.append(_add(cat, lib, p, None))
    return s, cat, ids


def _fake_build(monkeypatch, outcomes):
    """outcomes: list consumed per call; an Exception instance is raised, None succeeds."""
    import pianoflow.clone as c
    calls = []

    def fake(ff, src, dst, info, cancel=None):
        calls.append(src)
        o = outcomes.pop(0) if outcomes else None
        if o is not None:
            raise o
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        Path(dst).write_bytes(b"c")
        return c.CloneResult(psnr=45.0, seconds=0.0)

    monkeypatch.setattr(c, "build_clone", fake)
    return calls


def _run_clone(s, cat, logs=None):
    return clone_all(_StubFF(), s, cat, night_only=False, limit=None,
                     log=(logs if logs is not None else []).append, cancel=threading.Event())


def test_clone_aborts_when_library_unreachable_before_batch(tmp_path, monkeypatch):
    s, cat, ids = _stub_setup(tmp_path)
    calls = _fake_build(monkeypatch, [])
    import shutil as sh
    sh.rmtree(s.library_root)
    logs = []
    st = _run_clone(s, cat, logs)
    assert st.aborted and "thư viện" in st.aborted
    assert calls == [] and all(cat.get(i).clone_failed is None for i in ids)


def test_clone_aborts_when_share_drops_mid_batch(tmp_path, monkeypatch):
    import pianoflow.clone as c
    s, cat, ids = _stub_setup(tmp_path)
    _fake_build(monkeypatch, [OSError("network name no longer available")])
    real = c._reachable
    state = {"n": 0}

    def reach(p):
        state["n"] += 1
        return real(p) if state["n"] <= 2 else False  # ok at batch start, gone after failure

    monkeypatch.setattr(c, "_reachable", reach)
    st = _run_clone(s, cat)
    assert st.aborted and st.failed == 0 and st.added == 0
    assert all(cat.get(i).clone_failed is None for i in ids)


def test_clone_aborts_on_disk_full_without_marking(tmp_path, monkeypatch):
    import errno
    s, cat, ids = _stub_setup(tmp_path)
    _fake_build(monkeypatch, [OSError(errno.ENOSPC, "No space left on device")])
    st = _run_clone(s, cat)
    assert st.aborted and "đầy" in st.aborted
    assert all(cat.get(i).clone_failed is None for i in ids)


def test_clone_aborts_on_ffmpeg_disk_full_stderr(tmp_path, monkeypatch):
    from pianoflow.ffmpeg import FFmpegError
    s, cat, ids = _stub_setup(tmp_path)
    _fake_build(monkeypatch, [FFmpegError("ffmpeg exited with code 1",
                                          "av_interleaved_write_frame(): No space left on device")])
    st = _run_clone(s, cat)
    assert st.aborted and all(cat.get(i).clone_failed is None for i in ids)


def test_clone_stops_after_five_consecutive_failures(tmp_path, monkeypatch):
    s, cat, ids = _stub_setup(tmp_path, n=7)
    calls = _fake_build(monkeypatch, [RuntimeError("x")] * 7)
    st = _run_clone(s, cat)
    assert len(calls) == 5
    assert st.aborted and "5" in st.aborted
    assert all(cat.get(i).clone_failed is None for i in ids)


def test_clone_marks_isolated_failures(tmp_path, monkeypatch):
    s, cat, ids = _stub_setup(tmp_path, n=3)
    _fake_build(monkeypatch, [RuntimeError("hỏng"), None, None])
    st = _run_clone(s, cat)
    assert not st.aborted and st.failed == 1 and st.added == 2
    assert sum(cat.get(i).clone_failed is not None for i in ids) == 1


def test_clone_checks_free_space_before_each_file(tmp_path, monkeypatch):
    import pianoflow.clone as c
    s, cat, ids = _stub_setup(tmp_path)
    calls = _fake_build(monkeypatch, [])
    monkeypatch.setattr(c, "_free_bytes", lambda p: 1_500_000_000)
    st = _run_clone(s, cat)
    assert calls == [] and st.aborted and "GB" in st.aborted


def test_catalog_clear_clone_failed(tmp_path):
    from dataclasses import replace
    s, cat, ids = _stub_setup(tmp_path)
    cat.upsert(replace(cat.get(ids[0]), clone_failed="Lỗi clone: x"))
    assert len(cat.needs_clone()) == 2
    assert cat.clear_clone_failed() == 1
    assert len(cat.needs_clone()) == 3


def test_clone_abort_drops_earlier_pending_failures(tmp_path, monkeypatch):
    """A clip fails, then the share drops: the first failure is not recorded either."""
    import pianoflow.clone as c
    s, cat, ids = _stub_setup(tmp_path, n=3)
    _fake_build(monkeypatch, [RuntimeError("x"), OSError("network name no longer available")])
    real = c._reachable
    state = {"fail": 0}
    orig_problem = c._batch_problem

    def problem(settings):
        state["fail"] += 1
        return None if state["fail"] <= 2 else "Không truy cập được thư viện"

    monkeypatch.setattr(c, "_batch_problem", problem)
    st = _run_clone(s, cat)
    assert st.aborted and st.failed == 0
    assert all(cat.get(i).clone_failed is None for i in ids)
