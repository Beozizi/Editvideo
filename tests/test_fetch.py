import threading
from collections import namedtuple
from fractions import Fraction
from pathlib import Path

import pytest

from pianoflow import fetch
from pianoflow.fetch import FetchError, FetchJob
from pianoflow.ffmpeg import Cancelled
from pianoflow.planner import PlanItem

Usage = namedtuple("Usage", "total used free")


def _item(clip_id: str, rel: str) -> PlanItem:
    return PlanItem(clip_id=clip_id, rel_path=rel, clone_rel="", src_in=0.5, src_out=5.5,
                    src_fps=Fraction(25), score=1.0, topic="T", norm_brightness=0.0,
                    norm_temperature_k=0.0)


@pytest.fixture
def nas(tmp_path):
    root = tmp_path / "nas"
    for name, n in (("a.mov", 3000), ("b.mp4", 5000), ("c.mp4", 70)):
        (root / "T").mkdir(parents=True, exist_ok=True)
        (root / "T" / name).write_bytes(bytes([len(name)]) * n)
    return root


def _jobs(nas, cache, names=("a.mov", "b.mp4", "c.mp4"), sizes=None):
    return [FetchJob(nas / "T" / n, cache / f"id{i}{Path(n).suffix}",
                     (sizes or {}).get(n)) for i, n in enumerate(names)]


def test_jobs_one_per_clip_in_timeline_order(tmp_path):
    items = [_item("x", "T/a.mov"), _item("y", "T/b.mp4"), _item("x", "T/a.mov")]
    plan = type("P", (), {"items": items})()
    got = fetch.jobs(plan, tmp_path / "c", lambda it: Path("N:/") / it.rel_path, {"x": 3000})
    assert [(j.src, j.dst, j.size) for j in got] == [
        (Path("N:/T/a.mov"), tmp_path / "c" / "x.mov", 3000),
        (Path("N:/T/b.mp4"), tmp_path / "c" / "y.mp4", None)]


def test_copies_everything_then_reuses(nas, tmp_path):
    cache = tmp_path / "cache" / "Video"
    seen = []
    st = fetch.fetch(_jobs(nas, cache), on_progress=lambda f, m: seen.append((f, m)))
    assert (st.copied, st.reused, st.bytes_copied) == (3, 0, 8070)
    assert (cache / "id0.mov").read_bytes() == (nas / "T" / "a.mov").read_bytes()
    assert not list(cache.glob("*.part"))
    assert seen[-1][0] == 1.0 and seen[-1][1].startswith("Đang tải nguồn")
    st = fetch.fetch(_jobs(nas, cache))
    assert (st.copied, st.reused, st.bytes_copied) == (0, 3, 0)


def test_wrong_size_copy_and_leftover_part_are_redone(nas, tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "id0.mov").write_bytes(b"short")            # an interrupted copy under the real name
    (cache / "id1.mp4.part").write_bytes(b"junk" * 9999)  # a killed copy
    st = fetch.fetch(_jobs(nas, cache))
    assert (st.copied, st.reused) == (3, 0)
    assert (cache / "id0.mov").stat().st_size == 3000 and (cache / "id1.mp4").stat().st_size == 5000
    assert not list(cache.glob("*.part"))


def test_missing_source_stops_before_any_copy(nas, tmp_path):
    cache = tmp_path / "cache"
    (nas / "T" / "b.mp4").unlink()
    with pytest.raises(FetchError, match="b.mp4"):
        fetch.fetch(_jobs(nas, cache))
    assert not cache.exists() or not list(cache.iterdir())


def test_unreachable_library_is_named(tmp_path):
    jobs = _jobs(tmp_path / "gone", tmp_path / "cache")
    with pytest.raises(FetchError, match="Không truy cập được thư mục footage trên NAS"):
        fetch.fetch(jobs)


def test_source_changed_since_the_scan(nas, tmp_path):
    with pytest.raises(FetchError, match="Hãy lập lại timeline"):
        fetch.fetch(_jobs(nas, tmp_path / "cache", sizes={"a.mov": 3000, "b.mp4": 4999}))
    assert not (tmp_path / "cache" / "id0.mov").exists()


def test_not_enough_space_is_refused_before_copying(nas, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    out = tmp_path / "out"
    free = fetch.MARGIN_BYTES + 8070 + 1000
    monkeypatch.setattr(fetch.shutil, "disk_usage", lambda p: Usage(0, 0, free - 1))
    with pytest.raises(FetchError, match="Không đủ dung lượng") as e:
        fetch.fetch(_jobs(nas, cache), reserve={out: 1000})
    assert "GB" in str(e.value) and not list(cache.glob("*")) if cache.exists() else True
    monkeypatch.setattr(fetch.shutil, "disk_usage", lambda p: Usage(0, 0, free))
    assert fetch.fetch(_jobs(nas, cache), reserve={out: 1000}).copied == 3


def test_reserve_on_another_drive_is_counted_against_that_drive_only(nas, tmp_path, monkeypatch):
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.setattr(fetch.shutil, "disk_usage",
                        lambda p: Usage(0, 0, 10**13 if "elsewhere" in str(p)
                                        else fetch.MARGIN_BYTES + 8070))
    monkeypatch.setattr(fetch, "_drive", lambda p: "Q:" if "elsewhere" in str(p) else "C:")
    st = fetch.fetch(_jobs(nas, tmp_path / "cache"), reserve={tmp_path / "elsewhere": 10**12})
    assert st.copied == 3


def test_cancel_mid_copy_leaves_no_partial_file(nas, tmp_path):
    cache = tmp_path / "cache"
    cancel = threading.Event()

    def progress(frac, msg):
        if frac > 0:
            cancel.set()

    with pytest.raises(Cancelled):
        fetch.fetch(_jobs(nas, cache), on_progress=progress, cancel=cancel, copy_chunk=1000,
                    progress_every_s=0.0)
    assert not list(cache.glob("*.part"))
    assert not (cache / "id1.mp4").exists()   # stopped inside the first files


def test_output_drive_is_checked_before_copying_when_it_is_another_drive(nas, tmp_path, monkeypatch):
    # review I3: a full output drive must not be found out after a long copy
    cache = tmp_path / "cache"
    (tmp_path / "outdrive").mkdir()
    monkeypatch.setattr(fetch, "_drive", lambda p: "E:" if "outdrive" in str(p) else "D:")
    monkeypatch.setattr(fetch.shutil, "disk_usage",
                        lambda p: Usage(0, 0, 999 if "outdrive" in str(p) else 10**15))
    with pytest.raises(FetchError, match="Không đủ dung lượng trên ổ xuất video"):
        fetch.fetch(_jobs(nas, cache), reserve={tmp_path / "outdrive" / "V": 1000})
    assert not cache.exists() or not list(cache.iterdir())
    assert fetch.fetch(_jobs(nas, cache), reserve={tmp_path / "outdrive" / "V": 999}).copied == 3
