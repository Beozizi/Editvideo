import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pianoflow.shared import Rating, SharedStore

T1 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
T2 = T1 + timedelta(hours=1)


def test_latest_rating_wins_across_machines(tmp_path: Path):
    a = SharedStore(tmp_path, "PC-A")
    b = SharedStore(tmp_path, "PC-B")
    a.add_rating("c", stars=3, at=T1)
    b.add_rating("c", stars=5, at=T2)

    r = SharedStore(tmp_path, "PC-C").ratings()["c"]
    assert isinstance(r, Rating)
    assert r.stars == 5
    assert r.machine == "PC-B"


def test_partial_line_ignored(tmp_path: Path):
    store = SharedStore(tmp_path, "PC-A")
    store.add_rating("ok", stars=4, at=T1)
    # Simulate another machine caught mid-write: no newline, truncated JSON.
    with open(tmp_path / "PC-B.jsonl", "w", encoding="utf-8") as f:
        f.write('{"t":"rating","clip":"x","sta')

    ratings = store.ratings()
    assert ratings["ok"].stars == 4
    assert "x" not in ratings


def test_last_used_max(tmp_path: Path):
    store = SharedStore(tmp_path, "PC-A")
    store.add_usage("vid1.mp4", ["c"], at=T1)
    store.add_usage("vid2.mp4", ["c", "d"], at=T2)

    assert SharedStore(tmp_path, "PC-B").last_used() == {"c": T2, "d": T2}


def test_missing_dir_reads_empty(tmp_path: Path):
    store = SharedStore(tmp_path / "does-not-exist", "PC-A")
    assert store.ratings() == {}
    assert store.last_used() == {}


def test_bad_lines_skipped_good_lines_kept(tmp_path: Path):
    lines = [
        "not json at all",
        "[1, 2, 3]",
        '{"t":"rating","clip":"no-at","stars":3,"rejected":false}',
        '{"t":"rating","clip":"bad-at","stars":3,"rejected":false,"at":"yesterday"}',
        '{"t":"rating","clip":"bad-stars","stars":"five","rejected":false,"at":"2026-12-01T10:00:00+00:00"}',
        '{"t":"usage","video":"v.mp4","clips":"not-a-list","at":"2026-12-01T10:00:00+00:00"}',
        '{"t":"mystery","clip":"?"}',
        '{"t":"rating","clip":"good","stars":2,"rejected":false,"at":"2026-12-01T10:00:00+00:00"}',
    ]
    (tmp_path).mkdir(exist_ok=True)
    (tmp_path / "PC-A.jsonl").write_bytes(("\n".join(lines) + "\n").encode("utf-8"))

    store = SharedStore(tmp_path, "PC-B")
    assert set(store.ratings()) == {"good"}
    assert store.last_used() == {}


def test_naive_datetime_treated_as_utc(tmp_path: Path):
    store = SharedStore(tmp_path, "PC-A")
    store.add_rating("c", stars=1, at=datetime(2026, 12, 1, 10, 0))  # naive

    raw = (tmp_path / "PC-A.jsonl").read_text(encoding="utf-8").strip()
    assert json.loads(raw)["at"] == "2026-12-01T10:00:00+00:00"
    assert store.ratings()["c"].at == T1


def test_machine_name_sanitised_for_filename(tmp_path: Path):
    store = SharedStore(tmp_path, 'PC:"1"/x?')
    store.add_rating("c", stars=2, at=T1)

    assert (tmp_path / "PC__1__x_.jsonl").exists()
    assert SharedStore(tmp_path, "reader").ratings()["c"].stars == 2


def test_record_format_and_unicode(tmp_path: Path):
    store = SharedStore(tmp_path, "PC-A")
    store.add_rating("clip-ñ", stars=None, rejected=True, at=T1)
    store.add_usage("video.mp4", ["a", "b"], at=T2)

    rating, usage = (tmp_path / "PC-A.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(rating) == {
        "t": "rating", "clip": "clip-ñ", "stars": None, "rejected": True,
        "at": T1.isoformat(),
    }
    assert json.loads(usage) == {
        "t": "usage", "video": "video.mp4", "clips": ["a", "b"], "at": T2.isoformat(),
    }
    assert store.ratings()["clip-ñ"].rejected is True


def test_write_after_partial_line_does_not_lose_new_record(tmp_path: Path):
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "PC-A.jsonl").write_bytes(b'{"t":"rating","clip":"x","sta')

    store = SharedStore(tmp_path, "PC-A")
    store.add_rating("fresh", stars=5, at=T1)

    assert store.ratings()["fresh"].stars == 5
