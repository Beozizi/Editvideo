from dataclasses import replace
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


def test_short_footage_is_looped_not_reported_short():
    clips = [rec(f"c{i:03d}") for i in range(50)]
    plan = build_plan(req(), clips, {}, {}, W, NOW)
    assert plan.shortfall_s == 0 and abs(plan.total_s - 10800) < 0.01
    assert {it.clip_id for it in plan.items} == {c.clip_id for c in clips}


def test_no_footage_is_reported_short():
    plan = build_plan(req(), [], {}, {}, W, NOW)
    assert plan.items == [] and plan.shortfall_s == 10800 and plan.rounds == []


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
    assert ids == {f"c{i:03d}" for i in range(20)} | {"noclone"}  # no clone needed any more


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


# ---------------------------------------------------------------- rounds

def _round_slices(plan):
    bounds = [*plan.rounds, len(plan.items)]
    return list(zip(bounds, bounds[1:]))


def test_rounds_repeat_the_footage_until_the_target():
    clips = [rec(f"c{i:02d}", kw=[f"k{i}"], tech=60 + i) for i in range(12)]
    plan = build_plan(req(duration=900), clips, {}, {}, W, NOW)
    assert plan.shortfall_s == 0 and abs(plan.total_s - 900) < 1e-6
    assert plan.beauty_count >= 1 and plan.opening_count == plan.beauty_count
    assert plan.rounds[0] == plan.beauty_count and len(plan.rounds) >= 3
    ids = [it.clip_id for it in plan.items]
    beauty = set(ids[:plan.beauty_count])
    slices = _round_slices(plan)
    for k, (a, b) in enumerate(slices):
        assert b > a and len(set(ids[a:b])) == b - a
        if 0 < k < len(slices) - 1:
            assert set(ids[a:b]) == {c.clip_id for c in clips}
    a, b = slices[0]
    assert not beauty & set(ids[a:b])
    pairs = list(zip(ids, ids[1:]))
    assert len(pairs) == len(set(pairs))
    assert all(x != y for x, y in pairs)


def test_rounds_are_deterministic():
    clips = [rec(f"c{i:02d}") for i in range(12)]
    a = build_plan(req(duration=900), clips, {}, {}, W, NOW)
    b = build_plan(req(duration=900), list(reversed(clips)), {}, {}, W, NOW)
    assert a.to_json() == b.to_json()


def test_two_clips_still_reach_the_target():
    plan = build_plan(req(duration=300), [rec("a"), rec("b")], {}, {}, W, NOW)
    assert plan.shortfall_s == 0 and abs(plan.total_s - 300) < 1e-6
    ids = [it.clip_id for it in plan.items]
    assert all(x != y for x, y in zip(ids, ids[1:]))


def test_one_clip_still_reaches_the_target():
    plan = build_plan(req(duration=100), [rec("a")], {}, {}, W, NOW)
    assert plan.shortfall_s == 0 and abs(plan.total_s - 100) < 1e-6


def test_auto_beauty_is_at_most_a_quarter_of_the_footage():
    clips = [rec(f"c{i:02d}") for i in range(12)]
    plan = build_plan(req(duration=900), clips, {}, {}, W, NOW)
    footage = timeline_length(build_plan(req(duration=10), clips, {}, {}, W, NOW).items[:0]) \
        + 12 * 19.0 - 11 * DISSOLVE_S
    assert timeline_length(plan.items[:plan.beauty_count]) <= 0.25 * footage + 19.0


def test_footage_longer_than_the_video_is_one_round_of_the_best_clips():
    clips = [rec(f"c{i:03d}", kw=[f"k{i}"], tech=50 + i * 0.4) for i in range(100)]
    plan = build_plan(req(duration=600), clips, {}, {}, W, NOW)
    assert plan.shortfall_s == 0 and len(plan.rounds) <= 1
    ids = [it.clip_id for it in plan.items]
    assert len(ids) == len(set(ids))
    best = [c.clip_id for c in sorted(clips, key=lambda c: -c.tech_score)[:len(ids)]]
    assert set(ids) == set(best)


def test_rebuild_rounds_keeps_the_beauty_items():
    from pianoflow.planner import rebuild_rounds

    clips = [rec(f"c{i:02d}") for i in range(12)]
    plan = build_plan(req(duration=900), clips, {}, {}, W, NOW)
    head = [replace(plan.items[5], src_in=2.0, src_out=9.0), plan.items[7]]
    custom = replace(plan, items=head, beauty_count=2, beauty_source="premiere")
    out = rebuild_rounds(custom, clips, {}, {}, W, NOW)
    assert out.items[:2] == head and out.beauty_source == "premiere"
    assert out.beauty_count == out.opening_count == 2 and out.rounds[0] == 2
    assert abs(out.total_s - 900) < 1e-6 and out.shortfall_s == 0
    a, b = _round_slices(out)[0]
    assert not {h.clip_id for h in head} & {it.clip_id for it in out.items[a:b]}


def test_beauty_holding_every_clip_leaves_no_empty_round():
    from pianoflow.planner import rebuild_rounds

    clips = [rec(f"c{i:02d}") for i in range(6)]
    plan = build_plan(req(duration=400), clips, {}, {}, W, NOW)
    by_id = {}
    for it in plan.items:
        by_id.setdefault(it.clip_id, it)
    head = [by_id[c.clip_id] for c in clips]
    out = rebuild_rounds(replace(plan, items=head, beauty_count=6, beauty_source="premiere"),
                         clips, {}, {}, W, NOW)
    assert out.rounds[0] == 6 and all(b > a for a, b in _round_slices(out))
    assert abs(out.total_s - 400) < 1e-6


def test_beauty_longer_than_the_video_has_no_round():
    from pianoflow.planner import rebuild_rounds

    clips = [rec(f"c{i:02d}") for i in range(6)]
    plan = build_plan(req(duration=400), clips, {}, {}, W, NOW)
    short = replace(plan, request=replace(plan.request, duration_s=30.0),
                    items=plan.items[:4], beauty_count=4)
    out = rebuild_rounds(short, clips, {}, {}, W, NOW)
    assert out.items == plan.items[:4] and out.rounds == [] and out.shortfall_s == 0


def test_round_of():
    from pianoflow.planner import round_of

    clips = [rec(f"c{i:02d}") for i in range(12)]
    plan = build_plan(req(duration=900), clips, {}, {}, W, NOW)
    assert round_of(plan, 0) == -1
    assert round_of(plan, plan.rounds[0]) == 0
    assert round_of(plan, len(plan.items) - 1) == len(plan.rounds) - 1


def test_old_plan_file_loads():
    import json

    clips = [rec(f"c{i:02d}") for i in range(12)]
    plan = build_plan(req(duration=900), clips, {}, {}, W, NOW)
    d = json.loads(plan.to_json())
    for k in ("beauty_count", "beauty_source", "rounds"):
        d.pop(k)
    old = Plan.from_json(json.dumps(d))
    assert old.beauty_count == old.opening_count and old.beauty_source == "auto"
    assert old.rounds == [old.beauty_count]
    assert Plan.from_json(plan.to_json()).rounds == plan.rounds


def test_rebuild_with_more_footage_than_room_keeps_the_best_clips():
    from pianoflow.planner import rebuild_rounds

    clips = [rec(f"c{i:03d}", kw=[f"k{i}"], tech=50 + i * 0.4) for i in range(100)]
    plan = build_plan(req(duration=600), clips, {}, {}, W, NOW)
    head = plan.items[:2]
    out = rebuild_rounds(replace(plan, items=head, beauty_count=2, beauty_source="premiere"),
                         clips, {}, {}, W, NOW)
    assert abs(out.total_s - 600) < 1e-6 and out.rounds == [2]
    rest = [it.clip_id for it in out.items[2:]]
    others = [c for c in clips if c.clip_id not in {h.clip_id for h in head}]
    best = sorted(others, key=lambda c: -c.tech_score)[:len(rest)]
    assert set(rest) == {c.clip_id for c in best} and len(set(rest)) == len(rest)


def test_rebuild_matches_the_colour_of_the_beauty_part_to_the_whole_video():
    from pianoflow.planner import rebuild_rounds

    clips = [rec(f"c{i:02d}", luma=0.30 + 0.02 * i, u=0.5, v=0.5) for i in range(12)]
    plan = build_plan(req(duration=900), clips, {}, {}, W, NOW)
    first = plan.items[0]
    odd = replace(first, norm_brightness=0.123, src_in=2.0, src_out=9.0)
    out = rebuild_rounds(replace(plan, items=[odd], beauty_count=1, beauty_source="premiere"),
                         clips, {}, {}, W, NOW)
    again = next(it for it in out.items[1:] if it.clip_id == first.clip_id)
    assert out.items[0].norm_brightness == again.norm_brightness != 0.123
    assert (out.items[0].src_in, out.items[0].src_out) == (2.0, 9.0)


# ---------------------------------------------------------------- ticked beauty part, even repeats

def _shown(plan, clips):
    from collections import Counter
    counts = Counter(it.clip_id for it in plan.items)
    return [counts.get(c.clip_id, 0) for c in clips]


@pytest.mark.parametrize("n,dur,duration", [(12, 20.0, 900), (12, 20.0, 10800), (7, 33.0, 3600),
                                            (40, 11.0, 43200), (5, 60.0, 600), (30, 20.0, 300)])
def test_every_clip_is_shown_the_same_number_of_times_give_or_take_one(n, dur, duration):
    clips = [rec(f"c{i:02d}", dur=dur + i % 3, tech=60 + i, kw=[f"k{i}"]) for i in range(n)]
    plan = build_plan(req(duration=duration), clips, {}, {}, W, NOW)
    shown = _shown(plan, clips)
    assert max(shown) - min(shown) <= 1
    assert abs(plan.total_s - duration) < 1e-6


def test_pick_beauty_puts_the_ticked_clips_first_then_the_rest_once():
    from pianoflow.planner import BEAUTY_PICKED, pick_beauty

    clips = [rec(f"c{i:02d}", tech=60 + i, kw=[f"k{i}"]) for i in range(12)]
    plan = build_plan(req(duration=3600), clips, {}, {}, W, NOW)
    out = pick_beauty(plan, ["c07", "c02", "c09", "c02"], clips, {}, {}, W, NOW)
    assert [it.clip_id for it in out.items[:3]] == ["c07", "c02", "c09"]      # ticked order, once
    assert out.beauty_count == out.opening_count == 3 and out.beauty_source == BEAUTY_PICKED
    assert out.rounds[0] == 3
    for it in out.items[:3]:                      # a ticked clip is shown at its full length
        full = next(i for i in plan.items if i.clip_id == it.clip_id)
        assert it.src_out - it.src_in >= full.src_out - full.src_in - 1e-9
    _a, b = _round_slices(out)[0]
    # part 1 = the ticked clips, then every other clip once
    assert sorted(it.clip_id for it in out.items[:b]) == sorted(c.clip_id for c in clips)
    shown = _shown(out, clips)
    assert max(shown) - min(shown) <= 1 and abs(out.total_s - 3600) < 1e-6


@pytest.mark.parametrize("picked,duration", [(1, 900), (6, 900), (12, 900), (4, 43200), (11, 250)])
def test_pick_beauty_keeps_the_repeats_even(picked, duration):
    from pianoflow.planner import pick_beauty

    clips = [rec(f"c{i:02d}", dur=20.0 + i % 4, tech=60 + i, kw=[f"k{i}"]) for i in range(12)]
    plan = build_plan(req(duration=duration), clips, {}, {}, W, NOW)
    out = pick_beauty(plan, [c.clip_id for c in clips[:picked]], clips, {}, {}, W, NOW)
    shown = _shown(out, clips)
    assert max(shown) - min(shown) <= 1


def test_pick_beauty_refuses_unknown_clips_and_nothing_ticked_is_the_planners_choice():
    from pianoflow.planner import BEAUTY_AUTO, pick_beauty

    clips = [rec(f"c{i:02d}", tech=60 + i, kw=[f"k{i}"]) for i in range(12)]
    low = rec("low", tech=5.0)                               # below the minimum score
    plan = build_plan(req(duration=3600), clips + [low], {}, {}, W, NOW)
    for bad in ("nope", "low"):
        with pytest.raises(ValueError):
            pick_beauty(plan, ["c01", bad], clips + [low], {}, {}, W, NOW)
    picked = pick_beauty(plan, ["c01"], clips + [low], {}, {}, W, NOW)
    auto = pick_beauty(picked, [], clips + [low], {}, {}, W, NOW)
    assert auto.beauty_source == BEAUTY_AUTO
    assert [it.clip_id for it in auto.items] == [it.clip_id for it in plan.items]


# ---------------------------------------------------------------- version 2: no beauty part

@pytest.mark.parametrize("n,dur,duration", [(12, 20.0, 900), (7, 33.0, 3600), (40, 11.0, 43200),
                                            (30, 20.0, 300), (1, 20.0, 120)])
def test_no_beauty_plan_is_rounds_only_and_even(n, dur, duration):
    clips = [rec(f"c{i:02d}", dur=dur + i % 3, tech=60 + i, kw=[f"k{i}"]) for i in range(n)]
    request = replace(req(duration=duration), beauty=False)
    plan = build_plan(request, clips, {}, {}, W, NOW)
    assert plan.beauty_count == 0 and plan.opening_count == 0 and plan.beauty_source == "none"
    assert plan.rounds and plan.rounds[0] == 0
    assert plan.shortfall_s == 0 and abs(plan.total_s - duration) < 1e-6
    shown = _shown(plan, clips)
    assert max(shown) - min(shown) <= 1
    ids = [it.clip_id for it in plan.items]
    for a, b in _round_slices(plan)[:-1]:   # every full round shows every clip once
        assert sorted(ids[a:b]) == sorted(c.clip_id for c in clips)
    again = Plan.from_json(plan.to_json())
    assert again.request.beauty is False and again.beauty_source == "none"


def test_plan_files_without_the_beauty_switch_keep_their_beauty_part():
    clips = [rec(f"c{i:02d}", kw=[f"k{i}"], tech=60 + i) for i in range(12)]
    plan = build_plan(req(duration=900), clips, {}, {}, W, NOW)
    import json
    doc = json.loads(plan.to_json())
    del doc["request"]["beauty"]
    assert Plan.from_json(json.dumps(doc)).request.beauty is True
