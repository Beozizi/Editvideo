"""Review edits (clip order, music joins), history of earlier videos, silence cuts."""
import subprocess
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path

import pytest

from pianoflow import music, review
from pianoflow.catalog import ClipRecord
from pianoflow.config import Weights
from pianoflow.music import MusicPlan, Track
from pianoflow.planner import Plan, PlanRequest, build_plan, timeline_length
from pianoflow.shared import SharedStore
from pianoflow.spec import DISSOLVE_S, MUSIC_XFADE_S

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def rec(id, dur=20.0, tech=80.0, kw=None):
    return ClipRecord(
        clip_id=id, rel_path=f"Lakes/{id}.mov", topic="Lakes", size=1, mtime=0.0,
        duration=dur, fps=Fraction(25), width=3840, height=2160, transfer="bt709",
        primaries="bt709", keywords=list(kw or [id]), tech_score=tech, mean_luma=0.5,
        mean_u=0.5, mean_v=0.5, clone_rel=f"Lakes/{id}.mov.mp4")


def make_plan(n=10, duration=150.0) -> Plan:
    clips = [rec(f"c{i:02d}", tech=90 - i) for i in range(n)]
    req = PlanRequest(name="v", topics=["Lakes"], theme_text="", duration_s=duration)
    return build_plan(req, clips, {}, {}, Weights(), NOW)


def ids(plan):
    return [it.clip_id for it in plan.items]


# ------------------------------------------------------------------ history

def test_usages_keep_order_and_sort_by_time(tmp_path):
    s = SharedStore(tmp_path, "may1")
    s.add_usage("B", ["x", "y"], at=NOW)
    s.add_usage("A", ["y", "x", "z"], at=NOW - timedelta(days=1))
    (tmp_path / "may2.jsonl").write_text('{"t": "usage", "video": 5}\nnot json\n', encoding="utf-8")
    got = s.usages()
    assert [(v, c) for v, c, _ in got] == [("A", ["y", "x", "z"]), ("B", ["x", "y"])]


def test_past_pairs_used_in_and_repeats():
    hist = [("A", ["a", "b", "c"], NOW - timedelta(days=2)), ("B", ["b", "c", "d"], NOW)]
    pairs = review.past_pairs(hist)
    assert pairs[("a", "b")] == "A" and pairs[("b", "c")] == "B"  # the newest video wins
    assert review.used_in(hist)["b"] == ["B", "A"]
    assert review.repeated_at(["c", "d", "a", "b"], pairs) == {0: "B", 2: "A"}


def test_planner_avoids_neighbour_pairs_of_earlier_videos():
    first = make_plan()
    pairs = set(zip(ids(first), ids(first)[1:]))
    clips = [rec(f"c{i:02d}", tech=90 - i) for i in range(10)]
    req = PlanRequest(name="w", topics=["Lakes"], theme_text="", duration_s=150.0)
    second = build_plan(req, clips, {}, {}, Weights(), NOW, past_pairs=pairs)
    again = set(zip(ids(second), ids(second)[1:]))
    assert len(again & pairs) < len(pairs) / 2
    assert sorted(ids(second)) == sorted(ids(first))  # same clips, no repeats inside


# ------------------------------------------------------------------ clip order

def test_move_items_keeps_block_order_and_totals():
    p = make_plan()
    before = ids(p)
    q = review.move_items(p, [5, 2], 0)
    assert ids(q) == [before[2], before[5]] + [c for i, c in enumerate(before) if i not in (2, 5)]
    assert sorted(ids(q)) == sorted(before)
    assert abs(q.total_s - timeline_length(q.items)) < 1e-9
    assert abs(q.total_s - p.total_s) < 1e-9
    end = review.move_items(p, [0], len(before))
    assert ids(end) == before[1:] + before[:1]
    assert ids(review.move_items(p, [3], 3)) == before  # onto itself: nothing moves


def test_move_items_rejects_bad_input():
    p = make_plan()
    for bad, to in (([], 0), ([99], 0), ([0], 99), (["x"], 0)):
        with pytest.raises(review.EditError):
            review.move_items(p, bad, to)


def test_shuffle_changes_only_chosen_positions_and_avoids_past_pairs():
    p = make_plan()
    before = ids(p)
    q = review.shuffle_items(p, [1, 3, 5, 7], seed=3)
    assert [c for i, c in enumerate(ids(q)) if i % 2 == 0 or i > 7] == \
           [c for i, c in enumerate(before) if i % 2 == 0 or i > 7]
    assert sorted(ids(q)) == sorted(before) and ids(q) != before
    pairs = {(a, b): "old" for a, b in zip(before, before[1:])}
    r = review.shuffle_items(p, list(range(len(before))), seed=1, pairs=pairs)
    assert len(review.repeated_at(ids(r), pairs)) <= 2
    with pytest.raises(review.EditError):
        review.shuffle_items(p, [4], seed=1)


def test_replace_item_same_length_or_shorter():
    p = make_plan(n=6, duration=60.0)
    recs = {r.clip_id: r for r in (rec(f"c{i:02d}") for i in range(6))}
    old_len = p.items[1].src_out - p.items[1].src_in
    q = review.replace_item(p, 1, rec("new", dur=40.0), 0.5, recs)
    assert q.items[1].clip_id == "new"
    assert abs((q.items[1].src_out - q.items[1].src_in) - old_len) < 1e-9
    assert abs(q.total_s - p.total_s) < 1e-9
    short = review.replace_item(p, 1, rec("tiny", dur=6.0), 0.5, recs)
    assert abs(short.total_s - (p.total_s - old_len + 5.0)) < 1e-9
    assert short.shortfall_s > 0
    with pytest.raises(review.EditError):
        review.replace_item(p, 1, rec(p.items[2].clip_id), 0.5, recs)


# ------------------------------------------------------------------ music

def tracks(n=4, dur=100.0):
    return [Track(Path(f"t{i}.mp3"), dur, -20.0) for i in range(n)]


def test_bed_length_uses_cuts_and_per_join_crossfade():
    t = tracks(3)
    assert abs(music.bed_length(t) - (300 - 2 * MUSIC_XFADE_S)) < 1e-9
    mp = MusicPlan(t, 0.0, 0.0)
    mp = review.set_join(mp, 0, 250.0, cut_tail=4.0, xfade=0.0)
    mp = review.set_join(mp, 1, 250.0, xfade=10.0)
    assert abs(mp.total_s - (96 + 100 + 100 - 0 - 10)) < 1e-9
    assert music.track_starts(mp.tracks) == [0.0, 96.0, 186.0]
    assert mp.shortfall_s == 0.0
    assert abs(review.set_join(mp, 2, 400.0, cut_head=1.0).shortfall_s - (400 - 285)) < 1e-9


def test_set_join_limits():
    mp = MusicPlan(tracks(2, dur=20.0), 0.0, 0.0)
    with pytest.raises(review.EditError):
        review.set_join(mp, 0, 30.0, cut_tail=16.0)   # would leave less than 5 s
    with pytest.raises(review.EditError):
        review.set_join(mp, 0, 30.0, xfade=31.0)
    with pytest.raises(review.EditError):
        review.set_join(mp, 0, 30.0, xfade="abc")
    wide = review.set_join(mp, 0, 30.0, xfade=30.0)   # asked 30 s, half a track is used
    assert music.join_xfade(wide.tracks[0], wide.tracks[1]) == 10.0


def test_move_remove_add_track():
    t = tracks(3)
    mp = MusicPlan(t, 0.0, 0.0, [Track(Path("extra.mp3"), 50.0, -18.0)])
    moved = review.move_track(mp, 2, 0, 200.0)
    assert [x.path.name for x in moved.tracks] == ["t2.mp3", "t0.mp3", "t1.mp3"]
    less = review.remove_track(mp, 1, 200.0)
    assert [x.path.name for x in less.tracks] == ["t0.mp3", "t2.mp3"]
    assert [x.path.name for x in less.pool] == ["t1.mp3", "extra.mp3"]
    more = review.add_track(less, 1, 200.0)
    assert [x.path.name for x in more.tracks] == ["t0.mp3", "t2.mp3", "extra.mp3"]
    assert [x.path.name for x in more.pool] == ["t1.mp3"]
    with pytest.raises(review.EditError):
        review.remove_track(MusicPlan(tracks(1), 0.0, 0.0), 0, 10.0)
    with pytest.raises(review.EditError):
        review.add_track(mp, 5, 200.0)


def test_music_dict_roundtrip_and_old_plans():
    mp = MusicPlan([Track(Path("a.mp3"), 10.0, -20.0, 0.5, 1.5, 2.0)], 8.0, 0.0,
                   [Track(Path("b.mp3"), 9.0, -19.0)])
    assert music.plan_from_dict(music.plan_to_dict(mp)) == mp
    old = music.plan_from_dict({"tracks": [{"path": "a.mp3", "duration": 10.0, "lufs": -20.0}],
                                "total_s": 10.0, "shortfall_s": 0.0})
    assert old.tracks[0].cut_tail == 0.0 and old.tracks[0].xfade == MUSIC_XFADE_S and old.pool == []


def test_end_silences_parsing():
    log = ("[silencedetect @ 1] silence_start: 0\n"
           "[silencedetect @ 1] silence_end: 1.25 | silence_duration: 1.25\n"
           "[silencedetect @ 1] silence_start: 40.2\n"
           "[silencedetect @ 1] silence_end: 41 | silence_duration: 0.8\n"
           "[silencedetect @ 1] silence_start: 95.5\n")
    assert music.end_silences(log, 100.0) == (1.25, 4.5)
    assert music.end_silences("", 100.0) == (0.0, 0.0)
    closed = log + "[silencedetect @ 1] silence_end: 100 | silence_duration: 4.5\n"
    assert music.end_silences(closed, 100.0) == (1.25, 4.5)
    middle = "silence_start: 10\nsilence_end: 12 | silence_duration: 2\n"
    assert music.end_silences(middle, 100.0) == (0.0, 0.0)


# ------------------------------------------------------------------ view

def test_view_marks_history_and_music_need():
    p = make_plan(n=6, duration=60.0)
    order = ids(p)
    hist = [("Cũ", [order[0], order[1], "zzz"], NOW)]
    mp = music.recount(MusicPlan(tracks(2, dur=40.0), 0.0, 0.0), review.music_need(p))
    v = review.view(p, mp, hist)
    assert v["items"][0]["repeat"] == "Cũ" and v["items"][1]["repeat"] == ""
    assert v["items"][0]["used"] == ["Cũ"] and v["items"][2]["used"] == []
    assert v["repeats"] == 1 and len(v["items"]) == len(order)
    assert abs(v["items"][1]["start"] - (v["items"][0]["len"] - DISSOLVE_S)) < 1e-9
    assert v["music"]["tracks"][0]["xfade_used"] == MUSIC_XFADE_S
    assert v["music"]["tracks"][1]["xfade_used"] == 0.0
    assert abs(v["music"]["need_s"] - (p.total_s + 0.5)) < 0.05
    assert v["music"]["short_s"] == 0.0


# ------------------------------------------------------------------ real audio (ffmpeg)

def _tone(ff, path, seconds, lead=0.0, tail=0.0):
    parts, n = [], 0
    for kind, d in (("anullsrc=r=48000:cl=stereo", lead),
                    ("sine=frequency=440:sample_rate=48000", seconds),
                    ("anullsrc=r=48000:cl=stereo", tail)):
        if d > 0:
            parts += ["-f", "lavfi", "-t", str(d), "-i", kind]
            n += 1
    graph = "".join(f"[{i}:a]aformat=channel_layouts=stereo[s{i}];" for i in range(n))
    graph += "".join(f"[s{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[o]"
    subprocess.run([str(ff.ffmpeg), "-hide_banner", "-loglevel", "error", "-y", *parts,
                    "-filter_complex", graph, "-map", "[o]", str(path)], check=True)


def _dur(ff, path) -> float:
    out = subprocess.run([str(ff.ffprobe), "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def test_measure_track_cuts_silent_ends(ff, tmp_path):
    f = tmp_path / "a.wav"
    _tone(ff, f, 6.0, lead=1.0, tail=3.0)
    t = music.measure_track(ff, f)
    assert abs(t.cut_head - 0.9) < 0.1      # 1.0 s of silence, 0.1 s kept
    assert abs(t.cut_tail - 2.5) < 0.1      # 3.0 s of silence, 0.5 s kept
    plain = tmp_path / "b.wav"
    _tone(ff, plain, 6.0)
    t2 = music.measure_track(ff, plain)
    assert t2.cut_head == 0.0 and t2.cut_tail == 0.0


def test_bed_and_join_preview_follow_the_cuts(ff, tmp_path):
    a, b = tmp_path / "a.wav", tmp_path / "b.wav"
    _tone(ff, a, 12.0, tail=3.0)
    _tone(ff, b, 12.0)
    ta = Track(a, 15.0, -20.0, cut_tail=3.0, xfade=2.0)
    tb = Track(b, 12.0, -20.0, cut_head=1.0)
    mp = music.recount(MusicPlan([ta, tb], 0.0, 0.0), 10.0)
    assert abs(mp.total_s - (12 + 11 - 2)) < 1e-9
    bed = tmp_path / "bed.m4a"
    music.build_audio(ff, mp, mp.total_s, bed)
    assert abs(_dur(ff, bed) - 21.0) < 0.1
    prev = tmp_path / "join.m4a"
    at = music.build_join_preview(ff, ta, tb, prev, lead_s=4.0)
    assert abs(at - 2.0) < 1e-6                    # 4 s of a, the last 2 s shared with b
    assert abs(_dur(ff, prev) - 6.0) < 0.1         # 4 + 4 - 2
    butt = Track(a, 15.0, -20.0, cut_tail=3.0, xfade=0.0)
    assert abs(music.build_join_preview(ff, butt, tb, prev, lead_s=4.0) - 4.0) < 1e-6
    assert abs(_dur(ff, prev) - 8.0) < 0.1


# ------------------------------------------------------------------ beauty part and rounds

def looped(n=8, duration=600.0) -> Plan:
    p = make_plan(n=n, duration=duration)
    assert len(p.rounds) >= 3
    return p


def slices(plan):
    b = [*plan.rounds, len(plan.items)]
    return list(zip(b, b[1:]))


def test_refresh_keeps_beauty_and_rounds():
    from dataclasses import replace

    p = looped()
    q = review.refresh(replace(p, items=list(reversed(p.items))))
    assert (q.beauty_count, q.rounds, q.opening_count) == (p.beauty_count, p.rounds, p.beauty_count)
    moved = review.move_items(p, [len(p.items) - 1], 0)
    assert (moved.beauty_count, moved.rounds) == (p.beauty_count, p.rounds)


def test_shuffle_without_selection_shuffles_inside_each_round():
    p = looped()
    q = review.shuffle_items(p, [], seed=5)
    assert ids(q)[:p.beauty_count] == ids(p)[:p.beauty_count] and ids(q) != ids(p)
    for a, b in slices(p):
        assert sorted(ids(q)[a:b]) == sorted(ids(p)[a:b])
    pairs = list(zip(ids(q), ids(q)[1:]))
    assert all(x != y for x, y in pairs)


def test_replace_is_refused_only_inside_the_same_round():
    p = looped()
    recs = {r.clip_id: r for r in (rec(f"c{i:02d}") for i in range(8))}
    a, b = slices(p)[0]                      # round 1 leaves out the beauty clips
    beauty_clip = ids(p)[0]
    q = review.replace_item(p, a, rec(beauty_clip), 0.5, recs)
    assert q.items[a].clip_id == beauty_clip
    with pytest.raises(review.EditError, match="lượt"):
        review.replace_item(p, a, rec(ids(p)[a + 1]), 0.5, recs)
    with pytest.raises(review.EditError, match="phần đẹp"):
        review.replace_item(p, 0, rec(ids(p)[p.beauty_count - 1] if p.beauty_count > 1
                                      else ids(p)[0]), 0.5, recs)
    assert review.section_ids(p, a) == set(ids(p)[a:b])
    assert review.section_ids(p, 0) == set(ids(p)[:p.beauty_count])


def test_view_marks_sections_and_repeats_inside_the_video():
    from dataclasses import replace

    p = looped()
    mp = music.recount(MusicPlan(tracks(8), 0.0, 0.0), review.music_need(p))
    v = review.view(p, mp, [])
    labels = [s["label"] for s in v["sections"]]
    assert labels == ["Phần đẹp"] + [f"Lượt {k + 1}" for k in range(len(p.rounds))]
    assert [s["at"] for s in v["sections"]] == [0, *p.rounds]
    assert abs(sum(s["len_s"] for s in v["sections"]) - p.total_s) < 1e-6
    assert v["beauty_count"] == p.beauty_count and v["beauty_source"] == "auto"
    assert abs(v["beauty_s"] - v["items"][p.beauty_count]["start"]) < 1e-9
    assert v["repeats"] == 0
    twice = review.refresh(replace(p, items=[*p.items[:2], *p.items[:2], *p.items[2:]]))
    v2 = review.view(twice, mp, [])
    assert v2["items"][2]["repeat"] == "video này" and v2["repeats"] >= 1


def test_plan_without_rounds_has_only_the_beauty_section():
    p = make_plan()                           # 150 s from 181 s of footage: all "opening"
    mp = music.recount(MusicPlan(tracks(3), 0.0, 0.0), review.music_need(p))
    assert p.rounds == []
    assert [s["label"] for s in review.view(p, mp, [])["sections"]] == ["Phần đẹp"]
    with pytest.raises(review.EditError):
        review.shuffle_items(p, [], seed=1)


def test_shuffle_of_a_hand_made_timeline_never_puts_a_clip_next_to_itself():
    from dataclasses import replace

    p = looped(n=8, duration=900.0)
    flat = replace(p, beauty_count=0, opening_count=0, rounds=[0])   # as after a whole import
    for seed in range(20):
        order = ids(review.shuffle_items(flat, [], seed=seed))
        assert sorted(order) == sorted(ids(p))
        assert all(a != b for a, b in zip(order, order[1:])), seed


# ------------------------------------------------------------------ even repeats

def test_balance_counts_how_often_every_source_is_shown():
    from dataclasses import replace

    plan = make_plan(n=4, duration=300.0)                 # 4 clips of 20 s: several rounds
    b = review.balance(plan, set(ids(plan)))
    assert b["even"] is True and b["max"] - b["min"] <= 1 and b["over"] == b["under"] == []
    # a source of the folder that the video never shows, and one shown far too often
    odd = replace(plan, items=[*plan.items, plan.items[0], plan.items[0], plan.items[0]])
    b = review.balance(odd, set(ids(plan)) | {"c99"})
    assert b["even"] is False and b["min"] == 0
    assert b["under"] == [{"id": "c99", "file": "c99", "n": 0}]
    assert [o["id"] for o in b["over"]] == [plan.items[0].clip_id]
    assert b["over"][0]["n"] == b["max"] and b["over"][0]["file"].endswith(".mov")
    # no repeat at all (more footage than the video needs): unused sources are fine
    short = make_plan(n=10, duration=60.0)
    assert review.balance(short, {f"c{i:02d}" for i in range(10)})["even"] is True
    assert review.balance(replace(plan, items=[]), set())["even"] is True


def test_view_carries_the_balance():
    plan = make_plan(n=4, duration=300.0)
    mp = MusicPlan([Track(Path("a.mp3"), 400.0, -20.0)], 400.0, 0.0)
    v = review.view(plan, mp, [], pool=set(ids(plan)) | {"c99"})
    assert v["balance"]["even"] is False and v["balance"]["under"][0]["id"] == "c99"
    assert review.view(plan, mp, [])["balance"]["even"] is True
