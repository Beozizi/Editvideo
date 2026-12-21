"""Regressions fixed in 0.12.7 (review of the 0.12.6 Team package)."""
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

from pianoflow import sources
from pianoflow.app.render_app import RenderApp
from pianoflow.config import load_settings
from pianoflow.planner import Plan, PlanItem, PlanRequest, timeline_length
from pianoflow.render import _segment_signature, _signature, split_segments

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
