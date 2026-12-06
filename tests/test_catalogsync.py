from fractions import Fraction

import pytest

from pianoflow.catalog import Catalog, ClipRecord
from pianoflow.catalogsync import (CatalogSyncError, catalog_stats, publish_catalog,
                                   published_path, sync_catalog, topic_stats)
from pianoflow.cli import main


def _rec(i: int, topic: str, *, clone: bool = True, failed: bool = False,
         score: float | None = 80.0) -> ClipRecord:
    rel = f"{topic}/clip{i}.mov"
    return ClipRecord(clip_id=f"id{topic}{i}", rel_path=rel, topic=topic, size=1, mtime=1.0,
                      duration=10.0 + i, fps=Fraction(30000, 1001), width=3840, height=2160,
                      transfer=None, primaries=None, keywords=["a"], tech_score=score,
                      clone_rel=rel + ".mp4" if clone else None,
                      clone_failed="lỗi" if failed else None)


def _server_catalog(tmp_path):
    db = tmp_path / "server" / "pf.db"
    cat = Catalog(db)
    cat.upsert(_rec(1, "Alps"))
    cat.upsert(_rec(2, "Alps"))
    cat.upsert(_rec(3, "Alps", clone=False, score=None))
    cat.upsert(_rec(1, "Bali", clone=False, failed=True, score=None))
    cat.upsert(_rec(2, "Bali"))
    return db, cat


def test_publish_then_sync_gives_render_machine_the_same_clips(tmp_path):
    db, cat = _server_catalog(tmp_path)
    shared = tmp_path / "shared"
    dst = publish_catalog(db, shared)
    cat.close()
    assert dst == published_path(shared) and dst.is_file()
    assert not list(dst.parent.glob("*.part")) and not list(dst.parent.glob("*-wal"))

    local = tmp_path / "render" / "cache" / "pf.db"
    assert sync_catalog(shared, local) is True
    got = Catalog(local)
    try:
        assert got.topics() == ["Alps", "Bali"]
        assert {r.clip_id for r in got.all()} == {"idAlps1", "idAlps2", "idAlps3",
                                                  "idBali1", "idBali2"}
    finally:
        got.close()


def test_sync_skips_when_unchanged_and_picks_up_a_new_publish(tmp_path):
    db, cat = _server_catalog(tmp_path)
    shared = tmp_path / "shared"
    local = tmp_path / "render" / "pf.db"
    publish_catalog(db, shared)
    assert sync_catalog(shared, local) is True
    assert sync_catalog(shared, local) is False

    cat.upsert(_rec(9, "Canada"))
    publish_catalog(db, shared)
    cat.close()
    assert sync_catalog(shared, local) is True
    assert [t.topic for t in topic_stats(local)] == ["Alps", "Bali", "Canada"]


def test_sync_replaces_a_local_copy_that_was_opened_in_wal_mode(tmp_path):
    db, cat = _server_catalog(tmp_path)
    shared = tmp_path / "shared"
    local = tmp_path / "render" / "pf.db"
    publish_catalog(db, shared)
    sync_catalog(shared, local)
    Catalog(local).close()            # what `plan` does on the render machine
    cat.upsert(_rec(5, "Dolomites"))
    publish_catalog(db, shared)
    cat.close()
    assert sync_catalog(shared, local) is True
    got = Catalog(local)
    try:
        assert "Dolomites" in got.topics()
    finally:
        got.close()


def test_stats(tmp_path):
    db, cat = _server_catalog(tmp_path)
    cat.close()
    st = catalog_stats(db)
    assert (st.total, st.cloned, st.clone_failed, st.scored, st.waiting_clone) == (5, 3, 1, 3, 1)
    by = {t.topic: t for t in topic_stats(db)}
    assert by["Alps"].clips == 2 and by["Alps"].seconds == pytest.approx(23.0)
    assert by["Bali"].clips == 1
    assert catalog_stats(tmp_path / "missing.db") is None
    assert topic_stats(tmp_path / "missing.db") == []


def test_errors_are_vietnamese(tmp_path):
    with pytest.raises(CatalogSyncError, match="Chưa có danh mục"):
        publish_catalog(tmp_path / "none.db", tmp_path / "shared")
    with pytest.raises(CatalogSyncError, match="Không lấy được danh mục"):
        sync_catalog(tmp_path / "shared", tmp_path / "local.db")


def _cfg(tmp_path, name: str, cache, shared) -> str:
    p = lambda x: str(x).replace("\\", "/")  # noqa: E731
    f = tmp_path / name
    f.write_text(f'ffmpeg_dir = "nowhere"\nlibrary_root = "lib"\nclone_root = "clones"\n'
                 f'shared_dir = "{p(shared)}"\ncache_db = "{p(cache)}"\n'
                 'output_root = "out"\n', encoding="utf-8")
    return str(f)


def test_cli_publish_and_sync(tmp_path, capsys):
    db, cat = _server_catalog(tmp_path)
    cat.close()
    shared = tmp_path / "shared"
    local = tmp_path / "render" / "pf.db"
    assert main(["publish", "--config", _cfg(tmp_path, "server.toml", db, shared)]) == 0
    render_cfg = _cfg(tmp_path, "render.toml", local, shared)
    assert main(["sync", "--config", render_cfg]) == 0
    assert main(["sync", "--config", render_cfg]) == 0
    out = capsys.readouterr().out
    assert "Đã gửi danh mục" in out and "Đã lấy danh mục clip mới" in out and "mới nhất" in out


def test_cli_sync_without_server_copy_fails_in_vietnamese(tmp_path, capsys):
    cfg = _cfg(tmp_path, "render.toml", tmp_path / "pf.db", tmp_path / "no-shared")
    assert main(["sync", "--config", cfg]) == 1
    assert "Không lấy được danh mục" in capsys.readouterr().out
