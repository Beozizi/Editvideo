import os
import shutil
from fractions import Fraction

from pianoflow.catalog import (Catalog, ClipRecord, clip_id_for, iter_source_files,
                               keywords_of, scan_library, topic_of)


def _touch(p, data=b"x"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def test_iter_skips_junk(tmp_path):
    _touch(tmp_path / "A/x.mp4")
    _touch(tmp_path / "A/y.mov.crdownload")
    _touch(tmp_path / "A/Adobe Premiere Pro Auto-Save/z.mp4")
    _touch(tmp_path / "A/empty.mp4", b"")
    _touch(tmp_path / "A/proj.prproj")
    _touch(tmp_path / "A/.hidden.mp4")
    _touch(tmp_path / "A/s1/s2/ok.mp4")
    _touch(tmp_path / "B/C/D/E/deep.mp4")
    got = sorted(p.relative_to(tmp_path).as_posix() for p in iter_source_files(tmp_path))
    assert got == ["A/s1/s2/ok.mp4", "A/x.mp4"]


def test_keywords_of():
    kw = keywords_of(__import__("pathlib").Path(
        "aerial-journey-toward-the-iconic-the-matterhorn-fr-2026-01-21-13-28-42-utc.mov"))
    assert "aerial" in kw and "matterhorn" in kw
    assert "utc" not in kw and "2026" not in kw and "fr" not in kw


def test_topic_and_id(tmp_path):
    assert topic_of(tmp_path / "Québec" / "a" / "b.mp4", tmp_path) == "Québec"
    assert clip_id_for("A/x.mp4") == clip_id_for("A/x.mp4") and len(clip_id_for("A/x.mp4")) == 16


def test_catalog_roundtrip(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    rec = ClipRecord(clip_id="abc", rel_path="A/x.mp4", topic="A", size=1, mtime=2.0,
                     duration=3.5, fps=Fraction(30000, 1001), width=640, height=360,
                     transfer="bt709", primaries=None, keywords=["a", "b"])
    cat.upsert(rec)
    assert cat.get("abc") == rec
    assert cat.by_topics(["A"]) == [rec] and cat.by_topics([]) == []
    assert cat.needs_clone() == [rec] and cat.needs_score() == [rec]
    rec.clone_rel = "c/abc.mov"; rec.tech_score = 0.5
    cat.upsert(rec)
    assert cat.needs_clone() == [] and cat.needs_score() == []
    assert len(cat.all()) == 1


def test_scan_handles_unicode_and_broken(ff, make_clip, tmp_path):
    root = tmp_path / "lib"
    (root / "Québec").mkdir(parents=True)
    shutil.copy(make_clip("src", 1), root / "Québec" / "O'Hare view.mp4")
    (root / "Québec" / "broken.mov").write_bytes(os.urandom(2048))
    cat = Catalog(tmp_path / "c.db")
    logs = []
    stats = scan_library(ff, root, cat, logs.append)
    assert stats.added == 1 and stats.skipped == 1
    assert cat.topics() == ["Québec"]
    assert any(l.startswith("Bỏ qua (không đọc được): Québec/broken.mov") for l in logs)
    stats2 = scan_library(ff, root, cat, logs.append)
    assert stats2.unchanged == 1 and stats2.added == 0
