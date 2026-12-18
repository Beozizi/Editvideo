"""Reading a timeline exported by Premiere back into a plan (pianoflow.premiere)."""
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

import pytest

from pianoflow import music, premiere, review
from pianoflow.catalog import ClipRecord
from pianoflow.config import Weights
from pianoflow.music import MusicPlan, Track
from pianoflow.planner import PlanRequest, build_plan
from pianoflow.spec import DISSOLVE_S
from pianoflow.xmlexport import export_xmeml

LIB = Path("Y:/4K Piano")
NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
FPS = Fraction(25)


def recs(n=8, dur=20.0):
    return [ClipRecord(clip_id=f"id{i}", rel_path=f"Alps/clip {i}.mov", topic="Alps", size=1,
                       mtime=0.0, duration=dur, fps=FPS, width=3840, height=2160,
                       transfer=None, primaries=None, keywords=[f"k{i}"], tech_score=90.0 - i,
                       mean_luma=0.5, mean_u=0.5, mean_v=0.5, clone_rel=f"Alps/clip {i}.mov.mp4")
            for i in range(n)]


def make(n=8, duration=150.0):
    req = PlanRequest(name="v", topics=["Alps"], theme_text="", duration_s=duration)
    plan = build_plan(req, recs(n), {}, {}, Weights(), NOW)
    tracks = [Track(Path(f"D:/Music/s{i}.mp3"), 60.0, -20.0, cut_head=1.0, cut_tail=2.0)
              for i in range(3)]
    mp = music.recount(MusicPlan(tracks, 0.0, 0.0), review.music_need(plan))
    return plan, mp


def premierize(root: ET.Element) -> None:
    """Rewrite our export the way Premiere exports it: a clip next to a transition gets
    start/end -1 and in/out stretched over that transition."""
    for track in root.iter("track"):
        kids = [c for c in track if c.tag in ("clipitem", "transitionitem")]
        for k, c in enumerate(kids):
            if c.tag != "clipitem":
                continue
            start, end = int(c.find("start").text), int(c.find("end").text)
            cin, cout = int(c.find("in").text), int(c.find("out").text)
            if k and kids[k - 1].tag == "transitionitem":
                ts = int(kids[k - 1].find("start").text)
                c.find("in").text = str(cin - (start - ts))
                c.find("start").text = "-1"
            if k + 1 < len(kids) and kids[k + 1].tag == "transitionitem":
                te = int(kids[k + 1].find("end").text)
                c.find("out").text = str(cout + (te - end))
                c.find("end").text = "-1"


def exported(tmp_path, plan, mp, change=None) -> Path:
    out = tmp_path / "from-premiere.xml"
    export_xmeml(plan, mp, LIB, out)
    tree = ET.parse(out)
    premierize(tree.getroot())
    if change:
        change(tree.getroot())
    tree.write(out, encoding="utf-8", xml_declaration=True)
    return out


def imported(tmp_path, plan, mp, change=None, clips=None):
    tl = premiere.read_timeline(exported(tmp_path, plan, mp, change))
    new_plan, notes = premiere.build_plan(tl, clips or recs(), LIB, plan.request)
    known = {str(t.path).replace("\\", "/").lower(): t for t in [*mp.tracks, *mp.pool]}
    new_mp, more = premiere.build_music(tl, known, lambda p: Track(p, 60.0, -20.0),
                                        round(new_plan.total_s * new_plan.fps),
                                        [*mp.tracks, *mp.pool])
    return tl, new_plan, music.recount(new_mp, review.music_need(new_plan)), notes + more


def test_path_from_url():
    assert premiere.path_from_url("file://localhost/Y%3a/4K%20Piano/a%20b.mov") == "Y:/4K Piano/a b.mov"
    assert premiere.path_from_url("file://172.10.10.3/Team/x.mov") == "//172.10.10.3/Team/x.mov"


def test_round_trip_gives_the_same_plan(tmp_path):
    plan, mp = make()
    tl, got, got_mp, notes = imported(tmp_path, plan, mp)
    # 8 clips for 150 s: the footage repeats, which is told, not refused
    assert tl.fps == FPS and all("nhiều lần" in n for n in notes)
    assert [it.clip_id for it in got.items] == [it.clip_id for it in plan.items]
    for a, b in zip(plan.items, got.items):
        assert abs(a.src_in - b.src_in) <= 0.05 and abs(a.src_out - b.src_out) <= 0.05
        assert a.clone_rel == b.clone_rel and a.src_fps == b.src_fps
    assert abs(got.total_s - plan.total_s) < 0.1 and got.shortfall_s == 0
    for a, b in zip(mp.tracks, got_mp.tracks):
        assert a.path == b.path and abs(a.cut_head - b.cut_head) <= 0.05
    # joins keep their crossfade; the last track keeps its own ending (bed outlasts the video)
    assert [round(t.xfade, 1) for t in got_mp.tracks[:-1]] == [3.0] * (len(got_mp.tracks) - 1)
    assert got_mp.tracks[-1].cut_tail == mp.tracks[-1].cut_tail
    assert got_mp.shortfall_s == 0


def test_reordered_timeline_is_followed(tmp_path):
    plan, mp = make()
    moved = review.move_items(plan, [3, 4], 0)
    swapped = review.move_track(mp, 1, 0, review.music_need(moved))
    _tl, got, got_mp, _ = imported(tmp_path, moved, swapped)
    assert [it.clip_id for it in got.items] == [it.clip_id for it in moved.items]
    assert [t.path.name for t in got_mp.tracks] == [t.path.name for t in swapped.tracks]


def test_hard_cut_becomes_the_standard_dissolve(tmp_path):
    """The editor removed a transition: both clips still get half a dissolve of handle."""
    plan, mp = make()

    def drop_first_transition(root):
        track = root.find("sequence/media/video/track")
        kids = [c for c in track if c.tag in ("clipitem", "transitionitem")]
        tr, a, b = kids[1], kids[0], kids[2]
        cut = int(tr.find("start").text) + (int(tr.find("end").text) - int(tr.find("start").text)) // 2
        ts, te = int(tr.find("start").text), int(tr.find("end").text)
        a.find("out").text = str(int(a.find("out").text) - (te - cut))
        a.find("end").text = str(cut)
        b.find("in").text = str(int(b.find("in").text) + (cut - ts))
        b.find("start").text = str(cut)
        track.remove(tr)

    _tl, got, _mp, _ = imported(tmp_path, plan, mp, drop_first_transition)
    assert len(got.items) == len(plan.items)
    assert abs(got.items[0].src_out - plan.items[0].src_out) <= 0.05
    assert abs(got.items[1].src_in - plan.items[1].src_in) <= 0.05
    assert abs(got.total_s - plan.total_s) < 0.1


def test_trimmed_clip_shortens_the_video(tmp_path):
    plan, mp = make()

    def trim_last(root):
        track = root.find("sequence/media/video/track")
        last = track.findall("clipitem")[-1]
        last.find("out").text = str(int(last.find("out").text) - 50)   # 2 s shorter
        last.find("end").text = str(int(last.find("end").text) - 50)

    _tl, got, got_mp, _ = imported(tmp_path, plan, mp, trim_last)
    assert abs(got.total_s - (plan.total_s - 2.0)) < 0.1
    assert abs(got.request.duration_s - got.total_s) < 1e-9


def _problems(tmp_path, change, clips=None, n=8):
    plan, mp = make(n)
    with pytest.raises(premiere.ImportProblems) as e:
        imported(tmp_path, plan, mp, change, clips)
    return "\n".join(e.value.problems)


def test_problems_are_reported_not_built(tmp_path):
    def gap(root):
        clips = root.find("sequence/media/video/track").findall("clipitem")
        root.find("sequence/media/video/track").remove(clips[2])

    assert "khoảng trống" in _problems(tmp_path, gap)

    def speed(root):
        c = root.find("sequence/media/video/track").findall("clipitem")[1]
        c.find("out").text = str(int(c.find("out").text) + 80)

    assert "đổi tốc độ" in _problems(tmp_path, speed)

    def second_track(root):
        video = root.find("sequence/media/video")
        first = video.find("track")
        extra = ET.SubElement(video, "track")
        clip = ET.fromstring(ET.tostring(first.findall("clipitem")[0]))
        clip.find("start").text, clip.find("end").text = "0", "100"
        clip.find("in").text, clip.find("out").text = "10", "110"
        extra.append(clip)

    assert "track hình" in _problems(tmp_path, second_track)

    def disabled(root):
        root.find("sequence/media/video/track").findall("clipitem")[1].find("enabled").text = "FALSE"

    assert "bị tắt" in _problems(tmp_path, disabled)

    def music_gap(root):
        for track in root.findall("sequence/media/audio/track"):
            clips = track.findall("clipitem")
            for tr in track.findall("transitionitem"):
                track.remove(tr)
            track.remove(clips[1])
            clips[0].find("end").text = "1000"
            clips[2].find("start").text = "2000"

    assert "Nhạc" in _problems(tmp_path, music_gap)

    assert "không có trong danh sách clip" in _problems(tmp_path, None, clips=recs(2))


def test_too_short_clip_and_repeated_footage(tmp_path):
    def tiny(root):
        track = root.find("sequence/media/video/track")
        kids = [c for c in track if c.tag in ("clipitem", "transitionitem")]
        # leave only 1 s of the last clip
        last = kids[-1]
        cut = int(kids[-2].find("start").text) + 12
        last.find("out").text = str(int(last.find("in").text) + 37)
        last.find("end").text = str(int(kids[-2].find("start").text) + 37)
        assert cut

    assert "ngắn hơn mức tối thiểu" in _problems(tmp_path, tiny)

    def twice(root):
        track = root.find("sequence/media/video/track")
        clips = track.findall("clipitem")
        name = clips[0].find("file/name").text
        url = clips[0].find("file/pathurl").text
        clips[1].find("file/name").text = name
        clips[1].find("file/pathurl").text = url

    # the same picture twice is no longer a fault: long videos repeat their footage
    plan, mp = make(8, duration=100.0)
    _tl, got, _mp, notes = imported(tmp_path, plan, mp, twice)
    assert len(got.items) == len(plan.items) and any("nhiều lần" in n for n in notes)


def test_butt_join_in_music_and_new_file_is_measured(tmp_path):
    plan, mp = make()

    def no_fade_and_new_song(root):
        for track in root.findall("sequence/media/audio/track"):
            kids = [c for c in track if c.tag in ("clipitem", "transitionitem")]
            tr, a, b = kids[1], kids[0], kids[2]
            ts, te = int(tr.find("start").text), int(tr.find("end").text)
            cut = ts + (te - ts) // 2
            a.find("out").text = str(int(a.find("out").text) - (te - cut))
            a.find("end").text = str(cut)
            b.find("in").text = str(int(b.find("in").text) + (cut - ts))
            b.find("start").text = str(cut)
            track.remove(tr)
        f = root.find("sequence/media/audio/track").findall("clipitem")[1].find("file")
        f.find("pathurl").text = "file://localhost/D%3a/Music/new%20song.mp3"
        f.find("name").text = "new song.mp3"

    _tl, _plan, got_mp, _ = imported(tmp_path, plan, mp, no_fade_and_new_song)
    assert got_mp.tracks[0].xfade == 0.0
    assert got_mp.tracks[1].path == Path("D:/Music/new song.mp3")
    assert [t.path.name for t in got_mp.pool] == ["s1.mp3"]     # the replaced song is spare now


def test_not_a_premiere_file(tmp_path):
    f = tmp_path / "x.xml"
    f.write_text("<html></html>", encoding="utf-8")
    with pytest.raises(premiere.ImportProblems, match="không phải timeline"):
        premiere.read_timeline(f)
    f.write_text("not xml", encoding="utf-8")
    with pytest.raises(premiere.ImportProblems, match="Không đọc được"):
        premiere.read_timeline(f)
    assert DISSOLVE_S == 1.0


def test_imported_clips_start_on_whole_frames(tmp_path):
    """25 fps, 1 s dissolve = 25 frames: handles are 12 + 13 frames, never 12.5."""
    plan, mp = make()
    _tl, got, _mp, _ = imported(tmp_path, plan, mp)
    t = 0.0
    for it in got.items:
        assert abs(t * 25 - round(t * 25)) < 1e-6
        t += (it.src_out - it.src_in) - DISSOLVE_S
