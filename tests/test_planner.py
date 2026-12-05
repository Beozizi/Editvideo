from datetime import datetime, timedelta, timezone
from fractions import Fraction

import numpy as np
import pytest

from pianoflow.catalog import ClipRecord
from pianoflow.config import Weights
from pianoflow.planner import (
    Plan,
    PlanItem,
    PlanRequest,
    build_plan,
    choose_fps,
    clip_score,
    normalisation,
    timeline_length,
)
from pianoflow.shared import Rating
from pianoflow.spec import DISSOLVE_S, MIN_CLIP_S, NORM_BRIGHTNESS_MAX, NORM_TEMP_MAX_K, OPENING_S

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
W = Weights()


def rec(id, topic="Lakes", dur=20.0, fps="30000/1001", tech=80.0, kw=None,
        luma=None, u=None, v=None, clone=True):
    return ClipRecord(
        clip_id=id, rel_path=f"{topic}/{id}.mov", topic=topic, size=1, mtime=0.0,
        duration=dur, fps=Fraction(fps), width=3840, height=2160,
        transfer="bt709", primaries="bt709", keywords=list(kw or []),
        tech_score=tech, mean_luma=luma, mean_u=u, mean_v=v,
        clone_rel=f"{topic}/{id}.mov.mp4" if clone else None,
    )


def req(topics=("Lakes",), duration=10800.0):
    return PlanRequest(name="t", topics=list(topics), theme_text="calm lakes", duration_s=duration)


def starts(items):
    out, t = [], 0.0
    for it in items:
        out.append(t)
        t += (it.src_out - it.src_in) - DISSOLVE_S
    return out


def jaccard(a, b):
    a, b = set(a), set(b)
    return len(a & b) / len(a | b) if a | b else 0.0


def test_timeline_length():
    items = [PlanItem("a", "a", "a", 0.5, 10.5, Fraction(30), 1.0, "x", 0.0, 0.0)] * 3
    assert timeline_length(items) == pytest.approx(30 - 2 * DISSOLVE_S)
    assert timeline_length([]) == 0.0


def test_no_clip_repeats_and_exact_duration():
    clips = [rec(f"c{i:03d}", kw=[f"k{i % 37}", f"j{i % 11}"], tech=60 + i % 40) for i in range(700)]
    plan = build_plan(req(), clips, {}, {}, W, NOW)
    ids = [it.clip_id for it in plan.items]
    assert len(ids) == len(set(ids))
    assert abs(plan.total_s - 10800) < 0.01
    assert abs(timeline_length(plan.items) - 10800) < 0.01
    assert plan.shortfall_s == 0
    assert all(it.src_out - it.src_in >= MIN_CLIP_S - 1e-9 for it in plan.items)
    assert plan.created == NOW


def test_shortfall_reported_not_looped():
    clips = [rec(f"c{i:03d}") for i in range(50)]
    plan = build_plan(req(), clips, {}, {}, W, NOW)
    ids = [it.clip_id for it in plan.items]
    assert plan.shortfall_s > 0
    assert len(ids) == len(set(ids)) == 50
    assert plan.shortfall_s == pytest.approx(10800 - plan.total_s)


def test_opening_has_top_scores():
    clips = []
    for i in range(300):
        clips.append(rec(f"hi{i:03d}", tech=95, kw=[f"h{i}"]))
        clips.append(rec(f"lo{i:03d}", tech=50, kw=[f"l{i}"]))
    by_id = {c.clip_id: c for c in clips}
    plan = build_plan(req(), clips, {}, {}, W, NOW)
    opening = [it for it, s in zip(plan.items, starts(plan.items)) if s < OPENING_S]
    assert opening and len(opening) <= plan.opening_count
    assert all(by_id[it.clip_id].tech_score >= 90 for it in opening)
    assert timeline_length(plan.items[:plan.opening_count]) >= OPENING_S


def test_rejected_and_low_tech_excluded():
    clips = [rec(f"c{i:03d}") for i in range(20)]
    clips += [rec("bad", tech=10), rec("rej", tech=99), rec("none", tech=None),
              rec("short", dur=4.5), rec("noclone", clone=False), rec("other", topic="Snow")]
    ratings = {"rej": Rating("rej", None, True, NOW, "PC-A")}
    plan = build_plan(req(), clips, ratings, {}, W, NOW)
    ids = {it.clip_id for it in plan.items}
    assert ids == {f"c{i:03d}" for i in range(20)}


def test_recency_penalty():
    a, b, c = rec("a"), rec("b"), rec("c")
    used = {"b": NOW - timedelta(days=1), "c": NOW - timedelta(days=200)}
    sa = clip_score(a, None, used, NOW, W, None, None)
    sb = clip_score(b, None, used, NOW, W, None, None)
    sc = clip_score(c, None, used, NOW, W, None, None)
    assert sb < sa
    assert abs(sc - sa) / sa < 0.01
    plan = build_plan(req(duration=60), [a, b], {}, used, W, NOW)
    assert [it.clip_id for it in plan.items][0] == "a"


def test_naive_now_treated_as_utc():
    a = rec("a")
    used = {"a": NOW - timedelta(days=1)}
    assert clip_score(a, None, used, NOW.replace(tzinfo=None), W, None, None) == \
        pytest.approx(clip_score(a, None, used, NOW, W, None, None))


def test_stars_term():
    a = rec("a")
    s3 = clip_score(a, Rating("a", 3, False, NOW, "m"), {}, NOW, W, None, None)
    s5 = clip_score(a, Rating("a", 5, False, NOW, "m"), {}, NOW, W, None, None)
    s0 = clip_score(a, None, {}, NOW, W, None, None)
    assert s3 == pytest.approx(s0)
    assert s5 == pytest.approx(s0 * 1.2)


def test_fps_majority_and_bonus():
    clips = [rec(f"n{i}", fps="30000/1001", dur=31.0) for i in range(6)]  # 6 x 30 usable
    clips += [rec(f"p{i}", fps="25", dur=41.0) for i in range(3)]  # 3 x 40 usable (less total)
    assert choose_fps(clips) == Fraction(30000, 1001)
    plan = build_plan(req(), clips, {}, {}, W, NOW)
    assert plan.fps == Fraction(30000, 1001)
    same = clip_score(clips[0], None, {}, NOW, W, None, plan.fps)
    other = clip_score(clips[-1], None, {}, NOW, W, None, plan.fps)
    assert same == pytest.approx(other * W.same_fps_bonus)


def test_adjacent_similar_avoided_in_opening():
    clips = []
    for i in range(200):
        # pairs of near-duplicates: same topic + same keywords, adjacent in score
        clips.append(rec(f"a{i:03d}", topic="Lakes", kw=[f"g{i}", "lake"], tech=99 - i * 0.1))
        clips.append(rec(f"b{i:03d}", topic="Lakes", kw=[f"g{i}", "lake"], tech=99 - i * 0.1 - 0.01))
    by_id = {c.clip_id: c for c in clips}
    plan = build_plan(req(), clips, {}, {}, W, NOW)
    op = plan.items[:plan.opening_count]
    assert len(op) > 10
    for x, y in zip(op, op[1:]):
        rx, ry = by_id[x.clip_id], by_id[y.clip_id]
        assert not (rx.topic == ry.topic and jaccard(rx.keywords, ry.keywords) >= 0.5)


def test_opening_similarity_uses_embeddings():
    clips = [rec(f"c{i:02d}", tech=99 - i) for i in range(80)]
    emb = {}
    for i, c in enumerate(clips):
        v = np.zeros(8, dtype=np.float32)
        v[(i // 2) % 8] = 1.0  # consecutive pairs identical
        emb[c.clip_id] = v
    plan = build_plan(req(), clips, {}, {}, W, NOW, embeddings=emb)
    op = plan.items[:plan.opening_count]
    for x, y in zip(op, op[1:]):
        assert float(np.dot(emb[x.clip_id], emb[y.clip_id])) < 0.92


def test_deterministic():
    clips = [rec(f"c{i:03d}", kw=[f"k{i % 7}"], tech=60 + i % 30) for i in range(300)]
    p1 = build_plan(req(duration=3000), clips, {}, {}, W, NOW)
    p2 = build_plan(req(duration=3000), list(reversed(clips)), {}, {}, W, NOW)
    assert p1 == p2


def test_plan_json_roundtrip():
    clips = [rec(f"c{i:03d}", kw=[f"k{i % 5}"], luma=0.4 + i * 0.001, u=0.5, v=0.5 + i * 0.0003)
             for i in range(120)]
    plan = build_plan(req(duration=1500), clips, {}, {"c001": NOW - timedelta(days=3)}, W, NOW)
    s = plan.to_json()
    back = Plan.from_json(s)
    assert back == plan
    assert isinstance(back.fps, Fraction) and isinstance(back.items[0].src_fps, Fraction)
    assert back.created.tzinfo is not None


def test_normalisation_clamped():
    r = rec("a", luma=0.2, u=0.5, v=0.5)
    b, k = normalisation(r, 0.5, 0.5, 0.5)
    assert b == pytest.approx(NORM_BRIGHTNESS_MAX)
    b, _ = normalisation(rec("a", luma=0.8, u=0.5, v=0.5), 0.5, 0.5, 0.5)
    assert b == pytest.approx(-NORM_BRIGHTNESS_MAX)
    # ruling R17: warmer clip (v - u larger than video) -> POSITIVE kelvin offset; a
    # positive libplacebo temperature offset cools the picture (measured on both backends)
    _, k = normalisation(rec("w", luma=0.5, u=0.49, v=0.51), 0.5, 0.5, 0.5)
    assert k == pytest.approx(80.0)
    _, k = normalisation(rec("w", luma=0.5, u=0.3, v=0.7), 0.5, 0.5, 0.5)
    assert k == NORM_TEMP_MAX_K
    _, k = normalisation(rec("c", luma=0.5, u=0.7, v=0.3), 0.5, 0.5, 0.5)
    assert k == -NORM_TEMP_MAX_K
    assert normalisation(rec("m"), 0.5, 0.5, 0.5) == (0.0, 0.0)


def test_plan_items_carry_normalisation():
    clips = [rec(f"c{i:02d}", luma=0.3 if i % 2 else 0.5, u=0.5, v=0.5) for i in range(10)]
    plan = build_plan(req(duration=100), clips, {}, {}, W, NOW)
    means = np.mean([c.mean_luma for c in clips if c.clip_id in {it.clip_id for it in plan.items}])
    by_id = {c.clip_id: c for c in clips}
    for it in plan.items:
        exp = max(-NORM_BRIGHTNESS_MAX, min(NORM_BRIGHTNESS_MAX, means - by_id[it.clip_id].mean_luma))
        assert it.norm_brightness == pytest.approx(exp)
        assert it.norm_temperature_k == pytest.approx(0.0)
        assert it.clone_rel == by_id[it.clip_id].clone_rel


def test_trim_keeps_min_clip():
    # duration chosen so the last clip would need < MIN_CLIP_S
    clips = [rec(f"c{i}", dur=11.0) for i in range(10)]  # 10 s usable, 9 s net each
    d = 9 * 3 + 1 + 2  # three clips = 28 s; need 2 s more -> 4th clip would be 3 s (< MIN)
    plan = build_plan(req(duration=d), clips, {}, {}, W, NOW)
    assert abs(plan.total_s - d) < 0.01
    assert plan.shortfall_s == 0
    assert all(it.src_out - it.src_in >= MIN_CLIP_S - 1e-9 for it in plan.items)
    assert all(it.src_in == 0.5 for it in plan.items)


def test_opening_boundary_no_low_score_before_900():
    # Regression (review I1): opening ending in [900, 901) let a low-score clip start < 900 s.
    clips = [rec(f"hi{i:03d}", topic="Lakes", dur=19.99, tech=95, kw=[f"h{i}"]) for i in range(300)]
    clips += [rec(f"lo{i:03d}", topic="Snow", dur=19.99, tech=50, kw=[f"l{i}"]) for i in range(300)]
    by_id = {c.clip_id: c for c in clips}
    plan = build_plan(req(topics=("Lakes", "Snow")), clips, {}, {}, W, NOW)
    st = starts(plan.items)
    early = [it for it, s in zip(plan.items, st) if s < OPENING_S]
    assert all(by_id[it.clip_id].tech_score >= 90 for it in early)
    assert plan.opening_count == len(early)
    assert st[plan.opening_count] >= OPENING_S


def test_fit_pulls_unused_clips_when_trim_cannot_absorb():
    # 9 top clips at exactly MIN_CLIP_S usable, then one short-ish clip last: trimming
    # cannot absorb the excess, dropping it leaves a gap -> pull the next unused clips in.
    clips = [rec(f"s{i}", dur=MIN_CLIP_S + 1.0, tech=99, kw=[f"s{i}"]) for i in range(9)]
    clips.append(rec("L", dur=6.0, tech=90, kw=["L"]))
    clips += [rec(f"x{i:02d}", dur=20.0, tech=80, kw=[f"x{i}"]) for i in range(20)]
    d = 30.0
    plan = build_plan(req(duration=d), clips, {}, {}, W, NOW)
    ids = [it.clip_id for it in plan.items]
    assert len(ids) == len(set(ids))
    assert plan.shortfall_s == 0
    assert abs(plan.total_s - d) < 0.01
    assert all(it.src_out - it.src_in >= MIN_CLIP_S - 1e-9 for it in plan.items)
    assert any(i.startswith("x") for i in ids)


def test_low_resolution_clips_excluded():
    """Ruling R20: eligibility needs width >= 3840 and height >= 2160."""
    from dataclasses import replace

    from pianoflow.planner import count_low_res

    good = [rec(f"g{i}") for i in range(3)]
    wide = replace(rec("wide"), width=4096, height=2160)
    hd = replace(rec("hd"), width=1920, height=1080)
    short = replace(rec("short"), width=3840, height=1600)
    clips = good + [wide, hd, short]
    plan = build_plan(req(duration=60), clips, {}, {}, W, NOW)
    ids = {it.clip_id for it in plan.items}
    assert "hd" not in ids and "short" not in ids
    assert "wide" in ids
    assert count_low_res(clips) == 2
