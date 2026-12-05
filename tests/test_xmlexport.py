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
