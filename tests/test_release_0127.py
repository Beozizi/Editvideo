"""Regressions fixed in 0.12.7 (review of the 0.12.6 Team package) and parallel segments."""
import threading
import time
from collections import namedtuple
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

import pytest

from pianoflow import sources
from pianoflow.app.render_app import RenderApp
from pianoflow.config import load_settings
from pianoflow.ffmpeg import Cancelled
from pianoflow.planner import Plan, PlanItem, PlanRequest, timeline_length
from pianoflow.render import _segment_signature, _signature, split_segments
from pianoflow.sources import local_name

NTSC = Fraction(30000, 1001)


def _item(i: int, length: float) -> PlanItem:
    rel = f"T/c{i:03d}.mov.mp4"
    return PlanItem(clip_id=f"id{i}", rel_path=rel[:-4], clone_rel=rel, src_in=0.5,
                    src_out=0.5 + length, src_fps=NTSC, score=1.0, topic="T",
                    norm_brightness=0.0, norm_temperature_k=0.0)


def _plan(intro: dict | None, n: int = 4, length: float = 60.0) -> Plan:
    items = [_item(i, length) for i in range(n)]
    total = timeline_length(items)
    return Plan(request=PlanRequest(name="t", topics=["T"], theme_text="", duration_s=total,
                                    intro=intro),
                fps=NTSC, items=items, total_s=total, beauty_count=n, opening_count=n,
                created=datetime(2026, 1, 1, tzinfo=timezone.utc))


# ---------------------------------------------------------------- settings: moving a library

def test_moving_the_only_footage_root_keeps_the_catalog_bound(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PIANOFLOW_HOME", str(home))
    old, new, other, out = (tmp_path / n for n in ("W", "X", "Y", "out"))
    for d in (old, new, other):
        (d / "Alps").mkdir(parents=True)
    app = RenderApp()
    app.post("settings", {"library_roots": [str(old)], "output_root": str(out)})
    # the drive letter changed: the same library at a new path still owns the old rows
    app.post("settings", {"library_roots": [str(new)], "output_root": str(out)})
    s = load_settings(home / "config.toml")
    assert s.legacy_library_key == ""
    assert [lib.key for lib in sources.libraries(s)] == [""]
    assert sources.resolver(s)("Alps/a.mp4") == new / "Alps" / "a.mp4"
    # a second source binds the untagged rows to the first one for good
    app.post("settings", {"library_roots": [str(new), str(other)], "output_root": str(out)})
    s = load_settings(home / "config.toml")
    assert s.legacy_library_key == sources.library_key(new)
    assert [lib.key for lib in sources.libraries(s)] == ["", sources.library_key(other)]
    # removing the first one afterwards does not hand its rows to the other
    app.post("settings", {"library_roots": [str(other)], "output_root": str(out)})
    s = load_settings(home / "config.toml")
    assert s.legacy_library_key == sources.library_key(new)
    assert [lib.key for lib in sources.libraries(s)] == [sources.library_key(other)]


def test_render_workers_setting_round_trips_and_reaches_the_command(tmp_path, monkeypatch):
    from pianoflow.app.review_api import render_workers_of

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PIANOFLOW_HOME", str(home))
    (tmp_path / "lib" / "Alps").mkdir(parents=True)
    app = RenderApp()
    base = {"library_roots": [str(tmp_path / "lib")], "output_root": str(tmp_path / "out")}
    app.post("settings", base)
    assert app.state()["settings"]["render_workers"] == 1
    assert "render_workers =" not in (home / "config.toml").read_text(encoding="utf-8")
    app.post("settings", {**base, "render_workers": 2})
    assert app.state()["settings"]["render_workers"] == 2
    assert render_workers_of(app._raw()) == 2
    # the value survives a save that does not mention it (an older page)
    app.post("settings", base)
    assert app.state()["settings"]["render_workers"] == 2
    with pytest.raises(Exception, match="1 đến 8"):
        app.post("settings", {**base, "render_workers": 9})
    assert render_workers_of({"render_workers": "x"}) == 1 and render_workers_of({}) == 1


# ---------------------------------------------------------------- render: intro and resume

def _intro(text: str) -> dict:
    return {"text": text, "font": "Segoe UI", "font_path": "", "png": "", "video": "",
            "position": "top-left", "size": 100.0, "duration": 5.0, "bold": True,
            "italic": False, "uppercase": True, "shadow": True, "key_mode": "auto",
            "png_path": str(Path("C:/x") / "layer.png"), "png_sha256": "0" * 64}


def test_intro_segment_ends_with_the_intro(tmp_path):
    plan = _plan(_intro("canada"))
    segs = split_segments(plan, tmp_path, target_s=120.0)
    fps = float(NTSC)
    # the segment carrying the software-composited intro is the intro alone
    assert segs[0].start_frame == 0 and abs(segs[0].duration_s - 5.0) < 1.0
    assert all(s.start_frame >= round(5.0 * fps) for s in segs[1:])
    assert abs(sum(s.duration_s for s in segs) - plan.total_s) < 1e-6
    # without an intro nothing changes
    plain = split_segments(_plan(None), tmp_path, target_s=120.0)
    assert plain[0].duration_s > 100.0


def test_resume_signature_changes_only_where_the_intro_is(tmp_path):
    a, b = _plan(_intro("canada")), _plan(_intro("iceland"))
    base_a, base_b = (_signature(p, None, "vulkan", 120.0, 12) for p in (a, b))
    assert base_a == base_b
    segs_a, segs_b = (split_segments(p, tmp_path, target_s=120.0) for p in (a, b))
    sig_a = [_segment_signature(base_a, a, s, None) for s in segs_a]
    sig_b = [_segment_signature(base_b, b, s, None) for s in segs_b]
    assert sig_a[0] != sig_b[0]
    assert sig_a[1:] == sig_b[1:]
    # one clip's lighting estimate only touches the segments showing that clip
    a.items[-1].ai_gamma = 1.2
    light = {"mode": "ai", "strength": 70}
    lit = [_segment_signature(base_a, a, s, light) for s in segs_a]
    unlit = [_segment_signature(base_b, b, s, light) for s in segs_b]
    assert lit[-1] != unlit[-1] and lit[1:-1] == unlit[1:-1]


# ---------------------------------------------------------------- render: segments in parallel

DU = namedtuple("DU", "total used free")


def _clones(plan: Plan, root: Path) -> None:
    for it in plan.items:
        p = root / local_name(it)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")


def _render(r, plan, tmp_path, workers, on_progress=None, cancel=None):
    r.render_plan(None, plan, tmp_path / "clones", None, tmp_path / "a.m4a",
                  tmp_path / "out" / "v.mp4", tmp_path / "work", "vulkan",
                  on_progress=on_progress, cancel=cancel, segment_target_s=40.0, workers=workers)


def test_parallel_segments_render_together_then_resume(monkeypatch, tmp_path):
    import pianoflow.render as r

    plan = _plan(None, n=8, length=30.0)
    monkeypatch.setattr(r.shutil, "disk_usage", lambda p: DU(10**13, 0, 10**13))
    _clones(plan, tmp_path / "clones")
    lock, active, peak, rendered = threading.Lock(), [0], [0], []

    def fake_seg(ff, seg, plan_, lut, backend, out, **kw):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        kw["on_progress"](0.5)
        kw["on_progress"](1.0)
        out.write_bytes(b"seg")
        with lock:
            active[0] -= 1
            rendered.append(seg.index)

    monkeypatch.setattr(r, "_render_segment", fake_seg)
    monkeypatch.setattr(r, "_concat_and_mux", lambda *a, **k: None)
    msgs = []
    _render(r, plan, tmp_path, 3, on_progress=lambda f, m: msgs.append((f, m)))
    segs = r.split_segments(plan, tmp_path / "clones", 40.0)
    assert len(segs) >= 4 and sorted(rendered) == list(range(len(segs)))
    assert peak[0] >= 2, "segments were not encoded at the same time"
    fr = [f for f, _ in msgs]
    assert fr == sorted(fr) and fr[-1] == pytest.approx(1.0)
    assert any("3 cụm song song" in m for _, m in msgs)
    assert all((tmp_path / "work" / f"seg_{i:04d}.hm.json").is_file() for i in range(len(segs)))
    # the receipts are complete: a second run renders nothing again
    rendered.clear()
    _render(r, plan, tmp_path, 3)
    assert rendered == []


def test_parallel_failure_stops_the_siblings_and_raises_it(monkeypatch, tmp_path):
    import pianoflow.render as r

    plan = _plan(None, n=8, length=30.0)
    monkeypatch.setattr(r.shutil, "disk_usage", lambda p: DU(10**13, 0, 10**13))
    _clones(plan, tmp_path / "clones")
    stopped = []

    def fake_seg(ff, seg, plan_, lut, backend, out, **kw):
        if seg.index == 1:
            time.sleep(0.02)
            raise r.RenderError("hỏng đoạn 2")
        # a sibling: ends as soon as the shared stop event is set, as ffmpeg would
        if kw["cancel"].wait(5.0):
            stopped.append(seg.index)
            raise Cancelled()
        out.write_bytes(b"seg")

    monkeypatch.setattr(r, "_render_segment", fake_seg)
    monkeypatch.setattr(r, "_concat_and_mux", lambda *a, **k: None)
    t0 = time.perf_counter()
    with pytest.raises(r.RenderError, match="hỏng đoạn 2"):
        _render(r, plan, tmp_path, 3)
    assert stopped and time.perf_counter() - t0 < 4.0


def test_cancel_reaches_parallel_segments(monkeypatch, tmp_path):
    import pianoflow.render as r

    plan = _plan(None, n=8, length=30.0)
    monkeypatch.setattr(r.shutil, "disk_usage", lambda p: DU(10**13, 0, 10**13))
    _clones(plan, tmp_path / "clones")
    cancel = threading.Event()

    def fake_seg(ff, seg, plan_, lut, backend, out, **kw):
        cancel.set()                      # the editor presses Dừng while this one runs
        if kw["cancel"].wait(5.0):
            raise Cancelled()
        out.write_bytes(b"seg")

    monkeypatch.setattr(r, "_render_segment", fake_seg)
    monkeypatch.setattr(r, "_concat_and_mux", lambda *a, **k: None)
    t0 = time.perf_counter()
    with pytest.raises(Cancelled):
        _render(r, plan, tmp_path, 2, cancel=cancel)
    assert time.perf_counter() - t0 < 4.0
