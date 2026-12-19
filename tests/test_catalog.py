import os
import shutil
from pathlib import Path
from fractions import Fraction

from pianoflow.catalog import (Catalog, ClipRecord, clip_id_for, iter_library,
                               iter_source_files, keywords_of, scan_library, topic_of)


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
    assert cat.needs_score() == [rec]
    rec.clone_rel = "c/abc.mov"; rec.tech_score = 0.5
    cat.upsert(rec)
    assert cat.needs_score() == []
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


def test_iter_library_topics_or_single_topic_folder(tmp_path):
    lib = tmp_path / "4K Piano"
    _touch(lib / "Alaska/a.mp4")
    _touch(lib / "stray.mp4")
    got = [(p.relative_to(lib).as_posix(), t) for p, t in iter_library(lib)]
    # sub-folders are topics; loose clips are one more topic named after the chosen folder
    assert got == [("Alaska/a.mp4", "Alaska"), ("stray.mp4", "4K Piano")]

    single = tmp_path / "germany autumn"
    _touch(single / "b.mov")
    _touch(single / "a.mp4")
    _touch(single / "x.mp4.crdownload")
    _touch(single / "empty.mp4", b"")
    _touch(single / "Adobe Premiere Pro Auto-Save/z.mp4")
    got = [(p.name, t) for p, t in iter_library(single)]
    assert got == [("a.mp4", "germany autumn"), ("b.mov", "germany autumn")]
    assert list(iter_library(tmp_path / "missing")) == []


def test_scan_single_topic_folder_and_changed_library(ff, make_clip, tmp_path):
    cat = Catalog(tmp_path / "c.db")
    # leftovers of an earlier, different library folder: one never cloned, one cloned
    for cid, clone in (("old-uncloned", None), ("old-cloned", "Alaska/k.mp4.mp4")):
        cat.upsert(ClipRecord(clip_id=cid, rel_path=f"Alaska/{cid}.mp4", topic="Alaska", size=1,
                              mtime=1.0, duration=5.0, fps=Fraction(25), width=3840, height=2160,
                              transfer=None, primaries=None, keywords=[], clone_rel=clone))
    root = tmp_path / "germany autumn"
    root.mkdir()
    shutil.copy(make_clip("src", 1), root / "castle.mp4")
    stats = scan_library(ff, root, cat, [].append)
    assert (stats.added, stats.removed) == (1, 2)  # a clone no longer keeps a deleted clip
    assert {r.clip_id for r in cat.all()} == {clip_id_for("castle.mp4")}
    assert cat.get(clip_id_for("castle.mp4")).topic == "germany autumn"

    # an unreachable / empty listing must not wipe the catalog
    (root / "castle.mp4").rename(tmp_path / "moved.mp4")
    stats = scan_library(ff, root, cat, [].append)
    assert stats.removed == 0 and len(cat.all()) == 1


def test_scan_only_chosen_folders_and_drop_folders_that_left_the_library(ff, make_clip, tmp_path):
    import shutil

    from pianoflow.catalog import list_folders, scan_library
    top = tmp_path / "4K Piano"
    for rel in ("Iceland/a.mp4", "Iceland/Hallgrimskirkja/b.mp4", "Germany/c.mp4"):
        (top / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(make_clip(Path(rel).stem, 1), top / rel)
    assert list_folders(top) == (["Germany", "Iceland"], False)
    cat = Catalog(tmp_path / "pf.db")
    logs = []
    st = scan_library(ff, top, cat, logs.append, only={"Iceland"})
    assert st.added == 2 and {r.topic for r in cat.all()} == {"Iceland"}      # sub-folder too
    assert sorted(r.rel_path for r in cat.all()) == ["Iceland/Hallgrimskirkja/b.mp4", "Iceland/a.mp4"]
    st = scan_library(ff, top, cat, logs.append, only={"Germany"})
    assert st.added == 1 and st.removed == 0 and st.orphaned == 0
    assert cat.topic_counts() == {"Iceland": (2, 0), "Germany": (1, 0)}       # Iceland untouched

    # The same files scanned again with the Iceland folder itself as the library: the rows
    # of the earlier path go, and so does the Germany clip: its path was relative to the old
    # library folder and a video is rendered from the original, so it is not usable now.
    st = scan_library(ff, top / "Iceland", cat, logs.append)
    assert st.added == 2 and st.removed == 3
    assert sorted((r.rel_path, r.topic) for r in cat.all()) == [
        ("Hallgrimskirkja/b.mp4", "Hallgrimskirkja"), ("a.mp4", "Iceland")]
    cat.close()


def test_scan_keeps_the_catalog_when_a_folder_could_not_be_read(ff, make_clip, tmp_path, monkeypatch):
    # review I4: one unreadable folder must not drop its clips (and their scores)
    import shutil

    import pianoflow.catalog as c

    top = tmp_path / "lib"
    for rel in ("A/a.mp4", "B/b.mp4"):
        (top / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(make_clip(Path(rel).stem, 1), top / rel)
    cat = Catalog(tmp_path / "pf.db")
    assert scan_library(ff, top, cat, [].append).added == 2
    real = Path.iterdir

    def flaky(self):
        if self.name == "B":
            raise OSError("mạng rớt")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", flaky)
    logs = []
    st = scan_library(ff, top, cat, logs.append)
    assert st.removed == 0 and len(cat.all()) == 2
    assert any("Không đọc được thư mục" in ln for ln in logs)
    monkeypatch.setattr(Path, "iterdir", real)
    (top / "B" / "b.mp4").unlink()
    assert scan_library(ff, top, cat, [].append).removed == 1
    cat.close()


def test_topic_stats_counts_known_and_scored(tmp_path):
    from dataclasses import replace

    from pianoflow.catalog import ClipRecord, TopicStat, topic_stats

    db = tmp_path / "c" / "pf.db"
    assert topic_stats(db) == []                    # no catalog yet
    cat = Catalog(db)
    base = ClipRecord(clip_id="a", rel_path="Alps/a.mov", topic="Alps", size=1, mtime=1.0,
                      duration=20.0, fps=Fraction(25), width=3840, height=2160, transfer=None,
                      primaries=None, keywords=[], tech_score=80.0)
    cat.upsert(base)
    cat.upsert(replace(base, clip_id="b", rel_path="Alps/b.mov", duration=7.0, tech_score=None))
    cat.upsert(replace(base, clip_id="c", rel_path="Bali/c.mov", topic="Bali", tech_score=None))
    # read while the catalog is open for writing (a scan or scoring is running)
    assert topic_stats(db) == [TopicStat("Alps", 2, 1, 20.0), TopicStat("Bali", 1, 0, 0.0)]
    cat.close()
    db.write_bytes(b"not a database")
    assert topic_stats(db) == []


def _two_topics(make_clip, tmp_path):
    import shutil
    lib = tmp_path / "4K Piano"
    for rel in ("A/a.mp4", "B/b.mp4"):
        (lib / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(make_clip(Path(rel).stem, 1), lib / rel)
    return lib


def test_scan_only_drops_the_clips_of_an_emptied_or_deleted_folder(ff, make_clip, tmp_path):
    # review 1: a per-folder scan that finds nothing must still drop that folder's rows
    import shutil

    from pianoflow.catalog import scan_library
    lib = _two_topics(make_clip, tmp_path)
    cat = Catalog(tmp_path / "pf.db")
    scan_library(ff, lib, cat, [].append)
    (lib / "A" / "a.mp4").unlink()                       # folder A is empty now
    st = scan_library(ff, lib, cat, [].append, only={"A"})
    assert st.removed == 1 and [r.topic for r in cat.all()] == ["B"]
    shutil.rmtree(lib / "B")                             # folder B is gone
    st = scan_library(ff, lib, cat, [].append, only={"B"})
    assert st.removed == 1 and cat.all() == []
    cat.close()


def test_scan_only_keeps_everything_when_the_library_cannot_be_read(ff, make_clip, tmp_path):
    from pianoflow.catalog import scan_library
    lib = _two_topics(make_clip, tmp_path)
    cat = Catalog(tmp_path / "pf.db")
    scan_library(ff, lib, cat, [].append)
    logs = []
    st = scan_library(ff, tmp_path / "gone", cat, logs.append, only={"A"})   # drive not there
    assert st.removed == 0 and len(cat.all()) == 2 and logs
    lib.rename(tmp_path / "moved")
    lib.mkdir()                                          # mounted, but shows nothing at all
    st = scan_library(ff, lib, cat, [].append, only={"A"})
    assert st.removed == 0 and len(cat.all()) == 2
    cat.close()


def test_scan_only_leaves_the_same_file_of_another_folder_alone(ff, make_clip, tmp_path):
    # review 2: one clip copied into two folders; scanning one must not cost the other its score
    import shutil
    from dataclasses import replace

    from pianoflow.catalog import scan_library
    lib = tmp_path / "4K Piano"
    src = make_clip("same", 1)
    for topic in ("A", "B"):
        (lib / topic).mkdir(parents=True)
        shutil.copy(src, lib / topic / "DJI_0001.mp4")
    cat = Catalog(tmp_path / "pf.db")
    scan_library(ff, lib, cat, [].append, only={"B"})
    b = cat.all()[0]
    cat.upsert(replace(b, tech_score=77.0))
    st = scan_library(ff, lib, cat, [].append, only={"A"})
    assert st.added == 1 and st.orphaned == 0
    assert cat.get(b.clip_id).tech_score == 77.0
    cat.close()


def test_topic_stats_reads_a_catalog_in_a_folder_with_a_hash_sign(tmp_path):
    # review 6
    from pianoflow.catalog import ClipRecord, topic_stats
    db = tmp_path / "Piano #1 100%" / "pf.db"
    cat = Catalog(db)
    cat.upsert(ClipRecord(clip_id="a", rel_path="Alps/a.mov", topic="Alps", size=1, mtime=1.0,
                          duration=20.0, fps=Fraction(25), width=3840, height=2160,
                          transfer=None, primaries=None, keywords=[], tech_score=80.0))
    cat.close()
    assert [(t.topic, t.clips) for t in topic_stats(db)] == [("Alps", 1)]


def test_list_folders_counts_only_real_clips_as_loose(tmp_path):
    # review 11: what is listed as the loose topic must be what a scan can find
    from pianoflow.catalog import list_folders
    (tmp_path / "T").mkdir()
    (tmp_path / "empty.mp4").write_bytes(b"")
    assert list_folders(tmp_path) == (["T"], False)
    (tmp_path / "real.mp4").write_bytes(b"x")
    assert list_folders(tmp_path) == (["T"], True)
