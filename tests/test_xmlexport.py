import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

from pianoflow.music import MusicPlan, Track
from pianoflow.planner import Plan, PlanItem, PlanRequest, timeline_length
from pianoflow.xmlexport import export_xmeml, pathurl_for

NTSC = Fraction(30000, 1001)
LIB = Path("\\\\172.10.10.3\\Team_Trung\\4K Piano")


def _plan(n=5, fps=NTSC, length=20.0, lut="D:/luts/Warm Look.cube"):
    items = [PlanItem(clip_id=f"id{i}", rel_path=f"Qu\u00e9bec/O'Hare {i}.mov",
                      clone_rel=f"Qu\u00e9bec/O'Hare {i}.mov.mp4", src_in=0.5,
                      src_out=0.5 + length, src_fps=NTSC, score=1.0, topic="T",
                      norm_brightness=0.0, norm_temperature_k=0.0) for i in range(n)]
    t = timeline_length(items)
    return Plan(request=PlanRequest(name="t", topics=["T"], theme_text="", duration_s=t,
                                    lut=lut), fps=fps, items=items, total_s=t)


def _music(total):
    tr = [Track(Path(r"D:\Music\a b.mp3"), 70.0, -14.0),
          Track(Path(r"D:\Music\c.mp3"), 70.0, -14.0)]
    return MusicPlan(tracks=tr, total_s=total, shortfall_s=0.0)


def _export(tmp_path, plan=None):
    plan = plan or _plan()
    out = tmp_path / "t.xml"
    export_xmeml(plan, _music(plan.total_s), LIB, out)
    return plan, out, ET.parse(out).getroot()


def test_pathurl_unc_and_unicode():
    p = Path("\\\\172.10.10.3\\Team_Trung\\4K Piano\\Qu\u00e9bec\\O'Hare view.mov")
    assert pathurl_for(p) == ("file://172.10.10.3/Team_Trung/4K%20Piano/"
                              "Qu%C3%A9bec/O%27Hare%20view.mov")
    assert pathurl_for(Path(r"D:\x\y.mp3")) == "file://localhost/D:/x/y.mp3"


def test_xmeml_structure(tmp_path):
    plan, out, root = _export(tmp_path)
    assert root.tag == "xmeml" and root.get("version") == "4"
    assert out.read_text(encoding="utf-8").startswith("<?xml")
    assert "<!DOCTYPE xmeml>" in out.read_text(encoding="utf-8")
    seq = root.find("sequence")
    assert seq.find("rate/timebase").text == "30"
    assert seq.find("rate/ntsc").text == "TRUE"
    assert seq.find("description").text == "LUT: Warm Look.cube"
    assert seq.find("media/video/format/samplecharacteristics/width").text == "3840"
    v1 = seq.find("media/video/track")
    clips = v1.findall("clipitem")
    assert len(clips) == 5
    assert len(v1.findall("transitionitem")) == 4
    assert int(clips[-1].find("end").text) == round(plan.total_s * 30000 / 1001)
    assert clips[0].find("start").text == "0"
    # butted clips, transition centred on the cut
    for a, b, t in zip(clips, clips[1:], v1.findall("transitionitem")):
        assert a.find("end").text == b.find("start").text
        cut = int(a.find("end").text)
        assert int(t.find("start").text) == cut - round(0.5 * 30000 / 1001)
        assert int(t.find("end").text) == int(t.find("start").text) + 30
        assert t.find("alignment").text == "center"
        assert t.find("effect/effectid").text == "Cross Dissolve"
    # first file defined once, later references are empty
    files = [c.find("file") for c in clips]
    assert files[0].find("pathurl") is not None
    a1 = seq.find("media/audio/track")
    assert len(a1.findall("clipitem")) == 2
    assert len(a1.findall("transitionitem")) == 1
    assert a1.find("transitionitem/effect/name").text == "Cross Fade (+3dB)"


def test_xmeml_points_to_originals(tmp_path):
    _, out, root = _export(tmp_path)
    urls = [e.text for e in root.iter("pathurl")]
    vid = [u for u in urls if u.endswith(".mov")]
    assert len(vid) == 5
    assert all(u.startswith("file://172.10.10.3/Team_Trung/4K%20Piano/") for u in vid)
    assert not any(".mp4" in u and "Hare" in u for u in urls)
    # each file element fully defined exactly once
    ids = [f.get("id") for f in root.iter("file")]
    defined = [f for f in root.iter("file") if f.find("pathurl") is not None]
    assert len(defined) == len(set(ids)) == 7


def _all_clips(root):
    return list(root.iter("clipitem"))


def test_music_tail_no_negative_clip(tmp_path):
    plan = _plan(n=5, length=20.0)  # total 95 s
    plan.total_s = 135.0
    tr = [Track(Path(r"D:\Music\m%d.mp3" % i), 70.0, -14.0) for i in range(3)]
    out = tmp_path / "t.xml"
    export_xmeml(plan, MusicPlan(tracks=tr, total_s=135.0, shortfall_s=0.0), LIB, out)
    root = ET.parse(out).getroot()
    a1 = root.find("sequence/media/audio/track")
    clips = a1.findall("clipitem")
    assert len(clips) == 2  # 3rd would start at 134 s, cut 135.5 s > total
    for c in _all_clips(root):
        assert int(c.find("start").text) < int(c.find("end").text)
    assert int(clips[-1].find("end").text) == round(135.0 * 30000 / 1001)


def test_file_reuse_defined_once(tmp_path):
    plan = _plan(n=3)
    for it in plan.items:
        it.rel_path = "same.mov"
    _, out, root = _export(tmp_path, plan)
    clips = root.find("sequence/media/video/track").findall("clipitem")
    assert clips[0].find("file/pathurl") is not None
    for c in clips[1:]:
        f = c.find("file")
        assert f.get("id") == clips[0].find("file").get("id")
        assert len(f) == 0


def test_no_speed_change_and_dissolve_frames(tmp_path):
    for fps, tb in ((Fraction(25), 25), (NTSC, 30)):
        plan = _plan(fps=fps)
        for it in plan.items:
            it.src_fps = fps
        _, _, root = _export(tmp_path, plan)
        v1 = root.find("sequence/media/video/track")
        for c in v1.findall("clipitem"):
            assert (int(c.find("out").text) - int(c.find("in").text)
                    == int(c.find("end").text) - int(c.find("start").text))
            assert int(c.find("start").text) < int(c.find("end").text)
        for t in v1.findall("transitionitem"):
            assert int(t.find("end").text) - int(t.find("start").text) == tb
        a1 = root.find("sequence/media/audio/track")
        for c in a1.findall("clipitem"):
            assert (int(c.find("out").text) - int(c.find("in").text)
                    == int(c.find("end").text) - int(c.find("start").text))
        for t in a1.findall("transitionitem"):
            assert int(t.find("end").text) - int(t.find("start").text) == 3 * tb


def test_music_shortfall_ends_at_natural_end(tmp_path):
    plan = _plan(n=5, length=20.0)
    plan.total_s = 300.0
    tr = [Track(Path(r"D:\Music\s%d.mp3" % i), 60.0, -14.0) for i in range(2)]
    out = tmp_path / "t.xml"
    export_xmeml(plan, MusicPlan(tracks=tr, total_s=117.0, shortfall_s=183.0), LIB, out)
    root = ET.parse(out).getroot()
    clips = root.find("sequence/media/audio/track").findall("clipitem")
    assert len(clips) == 2
    last = clips[-1]
    assert int(last.find("end").text) == round(117.0 * 30000 / 1001)
    assert int(last.find("out").text) <= int(last.find("duration").text)
    for c in _all_clips(root):
        assert int(c.find("start").text) < int(c.find("end").text)


def test_mixed_frame_rates_are_timed_in_the_sequence_rate(tmp_path):
    """A 60 fps and a 24 fps clip in a 25 fps sequence: clipitems use the sequence rate,
    out - in == end - start (no speed change); only <file> keeps the media rate."""
    plan = _plan(n=3, fps=Fraction(25))
    plan.items[0].src_fps = Fraction(60)
    plan.items[1].src_fps = Fraction(24000, 1001)
    plan.items[2].src_fps = Fraction(25)
    _, _, root = _export(tmp_path, plan)
    clips = root.find("sequence/media/video/track").findall("clipitem")
    for c in clips:
        assert c.find("rate/timebase").text == "25" and c.find("rate/ntsc").text == "FALSE"
        assert (int(c.find("out").text) - int(c.find("in").text)
                == int(c.find("end").text) - int(c.find("start").text))
        assert int(c.find("out").text) <= int(c.find("duration").text)
    assert [c.find("file/rate/timebase").text for c in clips] == ["60", "24", "25"]
    assert clips[0].find("in").text == str(round(0.5 * 25))            # 0.5 s head, 25 fps
    assert clips[1].find("in").text == str(round((0.5 + 0.5) * 25))    # + half a dissolve
    assert int(clips[0].find("file/duration").text) == round(21.0 * 60)


def test_music_is_a_linked_stereo_pair_and_follows_cuts(tmp_path):
    plan = _plan()
    tr = [Track(Path(r"D:\Music\a.mp3"), 70.0, -14.0, cut_head=2.0, cut_tail=8.0, xfade=6.0),
          Track(Path(r"D:\Music\b.mp3"), 70.0, -14.0, cut_head=1.0)]
    out = tmp_path / "m.xml"
    export_xmeml(plan, MusicPlan(tr, 0.0, 0.0), LIB, out)
    root = ET.parse(out).getroot()
    audio = root.find("sequence/media/audio")
    left, right = audio.findall("track")
    assert [t.find("outputchannelindex").text for t in (left, right)] == ["1", "2"]
    lc, rc = left.findall("clipitem"), right.findall("clipitem")
    assert len(lc) == len(rc) == 2
    assert lc[0].find("file/media/audio/channelcount").text == "2"
    assert len(rc[0].find("file")) == 0 and rc[0].find("file").get("id") == lc[0].find("file").get("id")
    assert [c.find("sourcetrack/trackindex").text for c in (lc[0], rc[0])] == ["1", "2"]
    assert {ln.find("linkclipref").text for ln in lc[0].findall("link")} == \
           {lc[0].get("id"), rc[0].get("id")}
    for a, b in zip(lc, rc):  # both channels sit at the same place
        assert [a.find(k).text for k in ("start", "end", "in", "out")] == \
               [b.find(k).text for k in ("start", "end", "in", "out")]
    # track a plays 2..62 s of its file, 6 s shared with b: the cut is at 60 - 3 = 57 s
    assert lc[0].find("in").text == str(round(2.0 * NTSC))
    assert lc[0].find("end").text == lc[1].find("start").text == str(round(57.0 * NTSC))
    assert lc[1].find("in").text == str(round((1.0 + 3.0) * NTSC))
    trans = left.find("transitionitem")
    assert int(trans.find("end").text) - int(trans.find("start").text) == round(6.0 * NTSC)
    # a butt join writes no transition
    tr[0] = Track(tr[0].path, 70.0, -14.0, cut_head=2.0, cut_tail=8.0, xfade=0.0)
    export_xmeml(plan, MusicPlan(tr, 0.0, 0.0), LIB, out)
    assert ET.parse(out).getroot().find("sequence/media/audio/track/transitionitem") is None
