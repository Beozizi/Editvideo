import json
import threading
import urllib.error
import urllib.request
from datetime import datetime
from fractions import Fraction

import pytest

from pianoflow.app import APP_VERSION, core
from pianoflow.app.core import (AppServer, Job, UserError, error_text, norm_path,
                                parse_progress, read_raw_config, write_config)
from pianoflow.app.render_app import RenderApp
from pianoflow.app.server_app import ServerApp, night_key
from pianoflow.catalog import Catalog, ClipRecord
from pianoflow.catalogsync import publish_catalog
from pianoflow.config import load_settings


# ------------------------------------------------------------------ core helpers

def test_parse_progress():
    assert parse_progress("  [ 48%] Đang dựng đoạn 185/386") == (48, "Đang dựng đoạn 185/386")
    assert parse_progress("  [100%] Hoàn tất") == (100, "Hoàn tất")
    assert parse_progress("Đang dò đoạn đen ...") is None


def test_job_feed_tracks_stage_and_log():
    job = Job()
    assert job.begin("Dựng video") and not job.begin("lần hai")
    job.feed("  [ 20%] Đang dựng đoạn 1/5")
    assert (job.snapshot()["pct"], job.snapshot()["stage"]) == (20, "Đang dựng đoạn 1/5")
    job.feed("Đang dò đoạn đen ...")
    snap = job.snapshot()
    assert snap["pct"] is None and snap["stage"] == "Đang dò đoạn đen ..." and snap["log_total"] == 2
    job.finish("ok", "xong")
    snap = job.snapshot()
    assert (snap["running"], snap["result"], snap["pct"]) == (False, "ok", 100)


def test_error_text_picks_the_useful_lines():
    lines = ["Đang quét ...", "KẾT QUẢ: KHÔNG ĐẠT. Xem báo cáo: x", "  - Sai số khung hình: có -1"]
    assert error_text(lines, "x") == "KẾT QUẢ: KHÔNG ĐẠT. Xem báo cáo: x\n- Sai số khung hình: có -1"
    assert error_text(["dòng cuối"], "x") == "dòng cuối"
    assert error_text([], "mặc định") == "mặc định"


def test_norm_path():
    assert norm_path(' "D:\\Nhac\\Piano\\" ') == "D:/Nhac/Piano"
    assert norm_path("\\\\MAY-CHU\\PianoFlow") == "//MAY-CHU/PianoFlow"
    assert norm_path("") == ""


def test_write_config_roundtrip_keeps_weights_and_unc(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('ffmpeg_dir = "old"\n\n[weights]\nmin_tech_score = 12.5\n', encoding="utf-8")
    write_config(cfg, {"ffmpeg_dir": "ffmpeg", "library_root": "Y:/4K Piano",
                       "clone_root": "//MAY-CHU/PianoFlow/clones",
                       "shared_dir": "//MAY-CHU/PianoFlow/shared",
                       "cache_db": "cache/pianoflow.db", "output_root": "D:/Video"},
                 nas_read_limit=35, machine_name="RENDER-01")
    s = load_settings(cfg)
    assert str(s.clone_root).replace("\\", "/") == "//MAY-CHU/PianoFlow/clones"
    assert s.ffmpeg_dir == tmp_path / "ffmpeg" and s.cache_db == tmp_path / "cache" / "pianoflow.db"
    assert s.nas_read_limit_mbps == 35 and s.machine_name == "RENDER-01"
    assert s.weights.min_tech_score == 12.5
    assert read_raw_config(tmp_path / "missing.toml") == {}


# ------------------------------------------------------------------ http

class _FakeApp:
    app_id = "fake"
    page = "render.html"

    def __init__(self):
        self.calls = []
        self.job = Job()
        self.server = None

    def state(self):
        return {"hello": "xin chào"}

    def post(self, action, data):
        self.calls.append((action, data))
        if action == "boom":
            raise UserError("Lỗi cho người dùng")
        if action == "quit":      # what the real apps do: stop serving shortly after
            threading.Thread(target=lambda: (self.server.shutdown(), self.server.server_close()),
                             daemon=True).start()
        return {"echo": data}


@pytest.fixture
def served():
    app = _FakeApp()
    server = AppServer(0, app)
    app.server = server
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _get(url, headers=None):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=5) as r:
        return r.status, r.read().decode("utf-8")


def _post(url, body, headers=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")


def test_http_state_page_and_static(served):
    _app, base = served
    assert json.loads(_get(base + "/api/state")[1]) == {"hello": "xin chào",
                                                        "version": APP_VERSION}
    ping = json.loads(_get(base + "/api/ping")[1])
    assert (ping["app"], ping["version"], ping["busy"]) == ("fake", APP_VERSION, False)
    assert "PianoFlow" in _get(base + "/")[1]
    assert "--primary" in _get(base + "/static/style.css")[1]
    for bad in ("/static/../core.py", "/static/nope.css", "/static/README.txt", "/other"):
        with pytest.raises(urllib.error.HTTPError) as e:
            _get(base + bad)
        assert e.value.code == 404


def test_http_post_needs_the_app_header_and_local_host(served):
    app, base = served
    assert _post(base + "/api/go", {"a": 1})[0] == 403
    assert _post(base + "/api/go", {"a": 1}, {"X-PianoFlow": "1", "Host": "evil.example"})[0] == 403
    with pytest.raises(urllib.error.HTTPError) as e:
        _get(base + "/api/state", {"Host": "evil.example"})
    assert e.value.code == 403
    assert app.calls == []
    code, body = _post(base + "/api/go", {"a": 1}, {"X-PianoFlow": "1"})
    assert code == 200 and json.loads(body) == {"ok": True, "echo": {"a": 1}}
    code, body = _post(base + "/api/boom", {}, {"X-PianoFlow": "1"})
    assert code == 200 and json.loads(body) == {"ok": False, "error": "Lỗi cho người dùng"}


# ------------------------------------------------------------------ render app

def _published_catalog(tmp_path):
    server = tmp_path / "server"
    cat = Catalog(server / "cache" / "pianoflow.db")
    for i, topic in enumerate(["Alps", "Alps", "Bali"]):
        rel = f"{topic}/c{i}.mov"
        cat.upsert(ClipRecord(clip_id=f"id{i}", rel_path=rel, topic=topic, size=1, mtime=1.0,
                              duration=20.0, fps=Fraction(30000, 1001), width=3840, height=2160,
                              transfer=None, primaries=None, keywords=[], tech_score=80.0,
                              clone_rel=rel + ".mp4"))
    publish_catalog(server / "cache" / "pianoflow.db", server / "shared")
    cat.close()
    return server


@pytest.fixture
def render_app(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PIANOFLOW_HOME", str(home))
    return RenderApp(), home


def test_render_app_first_run_then_settings_gives_topics(render_app, tmp_path):
    app, home = render_app
    assert app.state()["configured"] is False
    with pytest.raises(UserError, match="Chưa cài đặt"):
        app.post("start", {})
    server = _published_catalog(tmp_path)
    out = app.post("settings", {"server_dir": str(server), "output_root": str(tmp_path / "out"),
                                "library_root": ""})
    # nothing is refused, but the footage folder of this machine is not there: told at once
    assert list(out) == ["warning"] and "chưa mở được thư mục footage" in out["warning"]
    s = load_settings(home / "config.toml")
    assert s.clone_root == server / "clones" and s.shared_dir == server / "shared"
    assert s.cache_db == home / "cache" / "pianoflow.db" and s.library_root.name == "4K Piano"
    state = app.state()
    assert state["configured"] is True
    assert state["topics"] == [{"topic": "Alps", "clips": 2, "seconds": 40.0},
                               {"topic": "Bali", "clips": 1, "seconds": 20.0}]
    assert state["settings"]["server_dir"] == norm_path(str(server))


def test_render_app_settings_warns_when_server_unreachable(render_app, tmp_path):
    app, _home = render_app
    out = app.post("settings", {"server_dir": str(tmp_path / "no-server"),
                                "output_root": str(tmp_path / "out")})
    assert "Không lấy được danh mục" in out["warning"]
    assert app.state()["configured"] is True and app.state()["topics"] == []
    with pytest.raises(UserError, match="Chưa nhập thư mục dữ liệu"):
        app.post("settings", {"server_dir": "", "output_root": "x"})


def test_render_app_start_validates_the_form(render_app, tmp_path):
    app, _home = render_app
    app.post("settings", {"server_dir": str(_published_catalog(tmp_path)),
                          "output_root": str(tmp_path / "out")})
    music = tmp_path / "music"
    music.mkdir()
    good = {"name": "Thử 01", "topics": ["Alps"], "duration": "0:10:00", "music": str(music)}
    for patch, expect in [({"name": ""}, "Tên video"), ({"name": "a/b"}, "Tên video"),
                          ({"topics": []}, "Chưa chọn thư mục footage"),
                          ({"duration": "abc"}, "Thời lượng không hợp lệ"),
                          ({"music": str(tmp_path / "nope")}, "thư mục nhạc"),
                          ({"lut": str(tmp_path / "x.cube")}, "Không tìm thấy file LUT")]:
        with pytest.raises(UserError, match=expect):
            app.post("start", {**good, **patch})
    assert app.job.snapshot()["running"] is False


def test_render_app_lists_finished_videos(render_app, tmp_path):
    app, _home = render_app
    out = tmp_path / "out"
    app.post("settings", {"server_dir": str(_published_catalog(tmp_path)), "output_root": str(out)})
    for name, first in [("Đạt rồi", "KẾT QUẢ: ĐẠT"), ("Hỏng", "KẾT QUẢ: KHÔNG ĐẠT")]:
        (out / name).mkdir(parents=True)
        (out / name / f"{name}.mp4").write_bytes(b"x")
        (out / name / f"{name}_baocao.txt").write_text(first + "\n", encoding="utf-8")
    (out / "Dở").mkdir()
    (out / "Dở" / "_work").mkdir()
    (out / "_kehoach").mkdir()
    (out / "rỗng").mkdir()
    got = {v["name"]: v["status"] for v in app.state()["videos"]}
    assert got == {"Đạt rồi": "ok", "Hỏng": "fail", "Dở": "partial"}
    with pytest.raises(UserError):
        app.post("open", {"what": "video", "name": "../x"})


# ------------------------------------------------------------------ server app

@pytest.fixture
def server_app(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PIANOFLOW_HOME", str(home))
    return ServerApp(), home


def test_night_key_groups_one_night():
    assert night_key(datetime(2026, 12, 6, 22, 30)) == "2026-12-06"
    assert night_key(datetime(2026, 12, 7, 3, 0)) == "2026-12-06"
    assert night_key(datetime(2026, 12, 7, 23, 0)) == "2026-12-07"


def test_server_app_settings_and_stats(server_app, tmp_path):
    app, home = server_app
    assert app.state()["configured"] is False
    lib, data = tmp_path / "lib", tmp_path / "data"
    lib.mkdir()
    assert app.post("settings", {"library_root": str(lib), "data_dir": str(data),
                                 "nas_limit": "35"}) == {}
    s = load_settings(home / "config.toml")
    assert s.clone_root == data / "clones" and s.cache_db == data / "cache" / "pianoflow.db"
    assert s.nas_read_limit_mbps == 35 and (data / "shared").is_dir()
    state = app.state()
    assert state["configured"] is True and state["stats"] is None and state["free_gb"] > 0
    warn = app.post("settings", {"library_root": str(tmp_path / "gone"), "data_dir": str(data)})
    assert "chưa mở được thư mục footage" in warn["warning"]
    for bad in ({"library_root": "", "data_dir": "x"}, {"library_root": "x", "data_dir": ""},
                {"library_root": "x", "data_dir": "y", "nas_limit": "nhanh"},
                {"library_root": "x", "data_dir": "y", "nas_limit": "0"}):
        with pytest.raises(UserError):
            app.post("settings", bad)


def test_server_app_nightly_tick_runs_once_per_night(server_app, tmp_path, monkeypatch):
    app, _home = server_app
    lib = tmp_path / "lib"
    lib.mkdir()
    app.post("settings", {"library_root": str(lib), "data_dir": str(tmp_path / "data")})
    started = []
    monkeypatch.setattr(app, "start", lambda **kw: started.append(kw))
    night, day = datetime(2026, 12, 6, 23, 0), datetime(2026, 12, 6, 15, 0)
    assert app.tick(night) is False                      # switch is off
    app.post("auto", {"enabled": True})
    assert app.tick(night) is False and started == []    # no folder ticked: nothing to do
    app.post("folders", {"names": ["Alps"]})
    assert app.tick(day) is False                        # outside the night window
    assert app.tick(night) is True and started == [{"night_only": True}]
    assert app.tick(datetime(2026, 12, 7, 2, 0)) is False    # same night: no second run
    assert app.tick(datetime(2026, 12, 7, 22, 5)) is True    # next night
    assert len(started) == 2


def test_already_running_is_false_for_a_free_port():
    assert core.already_running(9, "pianoflow-render") is False


def test_new_install_replaces_an_idle_old_instance(served, tmp_path, monkeypatch):
    app, base = served
    port = int(base.rsplit(":", 1)[1])
    info = core.running_instance(port, "fake")
    assert info and core.running_instance(port, "other-app") is None
    assert core._same_install(info) is True                # same version, same folder
    assert core._same_install({**info, "version": "0.2.0"}) is False
    assert core._same_install({"app": "fake"}) is False    # 0.2.0 / 0.2.1 answered like this
    monkeypatch.setenv("PIANOFLOW_HOME", str(tmp_path))    # "unpacked to another folder"
    assert core._same_install(info) is False
    assert core._ask_to_quit(port, "fake", wait_s=10) is True
    assert ("quit", {}) in app.calls and core.running_instance(port, "fake") is None


# ------------------------------------------------------------------ review screen

def _review_setup(app, tmp_path, n=8):
    """A render app with a published catalog of n clips and a saved timeline 'V1'."""
    from datetime import timezone
    from pathlib import Path

    from pianoflow import music, review
    from pianoflow.config import Weights
    from pianoflow.planner import PlanRequest, build_plan

    server = tmp_path / "server"
    cat = Catalog(server / "cache" / "pianoflow.db")
    recs = []
    for i in range(n):
        rel = f"Alps/c{i}.mov"
        recs.append(ClipRecord(clip_id=f"id{i}", rel_path=rel, topic="Alps", size=1, mtime=1.0,
                               duration=20.0, fps=Fraction(25), width=3840, height=2160,
                               transfer=None, primaries=None, keywords=[f"k{i}"],
                               tech_score=90.0 - i, clone_rel=rel + ".mp4"))
        cat.upsert(recs[-1])
    publish_catalog(server / "cache" / "pianoflow.db", server / "shared")
    cat.close()
    out = tmp_path / "out"
    app.post("settings", {"server_dir": str(server), "output_root": str(out)})
    req = PlanRequest(name="V1", topics=["Alps"], theme_text="", duration_s=90.0)
    plan = build_plan(req, recs[:6], {}, {}, Weights(),
                      datetime(2026, 12, 6, tzinfo=timezone.utc))
    tracks = [music.Track(Path(f"t{i}.mp3"), 60.0, -20.0) for i in range(3)]
    mp = music.recount(music.MusicPlan(tracks[:2], 0.0, 0.0, tracks[2:]), review.music_need(plan))
    (out / "_kehoach").mkdir(parents=True)
    app._write_plan(out / "_kehoach" / "V1.json", plan, mp)
    return out, plan


def test_review_view_edit_undo_and_persistence(render_app, tmp_path):
    app, _home = render_app
    out, plan = _review_setup(app, tmp_path)
    view = app.post("plan_view", {"name": "V1"})["view"]
    order = [it["id"] for it in view["items"]]
    assert order == [it.clip_id for it in plan.items] and view["can_undo"] is False
    assert view["music"]["short_s"] == 0 and [p["name"] for p in view["music"]["pool"]] == ["t2.mp3"]

    r = app.post("plan_edit", {"name": "V1", "op": "move", "indices": [4, 2], "to": 0})
    moved = [it["id"] for it in r["view"]["items"]]
    assert moved[:2] == [order[2], order[4]] and r["selected"] == [0, 1]
    assert r["view"]["can_undo"] is True
    # saved at once: a fresh app instance sees the same order
    again = RenderApp().post("plan_view", {"name": "V1"})["view"]
    assert [it["id"] for it in again["items"]] == moved

    r = app.post("plan_edit", {"name": "V1", "op": "m_join", "i": 0, "cut_tail": 2.5, "xfade": 0})
    t0 = r["view"]["music"]["tracks"][0]
    assert t0["cut_tail"] == 2.5 and t0["xfade_used"] == 0 and t0["played"] == 57.5
    r = app.post("plan_edit", {"name": "V1", "op": "m_add", "pool": 0})
    assert [t["name"] for t in r["view"]["music"]["tracks"]] == ["t0.mp3", "t1.mp3", "t2.mp3"]
    assert r["view"]["music"]["tracks"][2]["needed"] is False

    for _ in range(3):
        r = app.post("plan_edit", {"name": "V1", "op": "undo"})
    assert [it["id"] for it in r["view"]["items"]] == order and r["view"]["can_undo"] is False
    with pytest.raises(UserError, match="Không còn thao tác"):
        app.post("plan_edit", {"name": "V1", "op": "undo"})
    with pytest.raises(UserError, match="Vị trí"):
        app.post("plan_edit", {"name": "V1", "op": "move", "indices": [0], "to": 99})
    with pytest.raises(UserError, match="Chưa có timeline"):
        app.post("plan_view", {"name": "Không có"})


def test_review_replace_uses_only_unused_clips(render_app, tmp_path):
    app, _home = render_app
    _out, plan = _review_setup(app, tmp_path)
    cands = app.post("plan_candidates", {"name": "V1", "index": 1})
    have = {it.clip_id for it in plan.items}
    assert cands["total"] == 8 - len(have) and all(c["id"] not in have for c in cands["clips"])
    pick = cands["clips"][0]["id"]
    r = app.post("plan_edit", {"name": "V1", "op": "replace", "index": 1, "clip": pick})
    assert r["view"]["items"][1]["id"] == pick and r["selected"] == [1]
    with pytest.raises(UserError, match="không dùng được"):
        app.post("plan_edit", {"name": "V1", "op": "replace", "index": 0, "clip": pick})


def test_review_marks_history_and_lists_drafts(render_app, tmp_path):
    from pianoflow.shared import SharedStore
    app, _home = render_app
    out, plan = _review_setup(app, tmp_path)
    ids = [it.clip_id for it in plan.items]
    SharedStore(tmp_path / "server" / "shared", "may-khac").add_usage("Video cũ", ids[:2] + ["zz"])
    SharedStore(tmp_path / "server" / "shared", "may-khac").add_usage("V1", ids)  # itself: ignored
    view = app.post("plan_view", {"name": "V1"})["view"]
    assert view["repeats"] == 1 and view["items"][0]["repeat"] == "Video cũ"
    assert view["items"][1]["used"] == ["Video cũ"] and view["items"][2]["used"] == []
    rows = {v["name"]: v for v in app.state()["videos"]}
    assert rows["V1"]["status"] == "draft" and rows["V1"]["has_plan"] is True


def test_review_render_needs_enough_music_and_confirms_overwrite(render_app, tmp_path):
    app, _home = render_app
    out, _plan = _review_setup(app, tmp_path)
    app.post("plan_edit", {"name": "V1", "op": "m_remove", "i": 1})
    with pytest.raises(UserError, match="Nhạc còn thiếu"):
        app.post("plan_render", {"name": "V1"})
    app.post("plan_edit", {"name": "V1", "op": "undo"})
    (out / "V1").mkdir()
    (out / "V1" / "V1.mp4").write_bytes(b"x")
    (out / "V1" / "V1_baocao.txt").write_text("KẾT QUẢ: ĐẠT\n", encoding="utf-8")
    assert app.post("plan_render", {"name": "V1"}) == {"exists": True}
    assert app.job.snapshot()["running"] is False


def test_start_asks_before_replacing_an_existing_timeline(render_app, tmp_path):
    app, _home = render_app
    _review_setup(app, tmp_path)
    music_dir = tmp_path / "music"
    music_dir.mkdir()
    form = {"name": "V1", "topics": ["Alps"], "duration": "0:01:30", "music": str(music_dir)}
    assert app.post("start", form) == {"exists": True}
    assert app.job.snapshot()["running"] is False


def test_render_settings_keep_the_source_folder_and_the_local_footage_folder(render_app, tmp_path):
    from pathlib import Path

    app, home = render_app
    server = _published_catalog(tmp_path)
    base = {"server_dir": str(server), "output_root": str(tmp_path / "out"),
            "library_root": "W:/4K Piano"}
    app.post("settings", {**base, "source_cache": str(tmp_path / "ssd")})
    s = load_settings(home / "config.toml")
    assert s.source_cache == tmp_path / "ssd" and s.library_root == Path("W:/4K Piano")
    view = app.state()["settings"]
    assert view["source_cache"] == norm_path(str(tmp_path / "ssd"))
    assert view["library_root"] == "W:/4K Piano"
    app.post("settings", {**base, "source_cache": ""})
    assert load_settings(home / "config.toml").source_cache is None
    assert app.state()["settings"]["source_cache"] == ""


def test_thumb_and_clip_preview_read_the_original(render_app, tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    from pianoflow.app import review_api

    app, home = render_app
    _review_setup(app, tmp_path)
    raw = (home / "config.toml").read_text(encoding="utf-8")
    nas = tmp_path / "nas" / "4K Piano"
    lines = [f'library_root = "{nas.as_posix()}"' if ln.startswith("library_root") else ln
             for ln in raw.splitlines()]
    (home / "config.toml").write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    seen = []

    def fake_run(cmd, **k):
        seen.append(Path(cmd[cmd.index("-i") + 1]))
        Path(cmd[-1]).write_bytes(b"jpg")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(review_api.subprocess, "run", fake_run)
    assert app.get("/thumb/id0.jpg")[0] == b"jpg"
    assert seen == [nas / "Alps" / "c0.mov"]

    opened = []
    monkeypatch.setattr(review_api.os, "startfile", lambda p: opened.append(Path(p)), raising=False)
    with pytest.raises(UserError, match="Không đọc được file nguồn"):
        app.post("plan_open_clip", {"name": "V1", "index": 0})
    plan = json.loads((tmp_path / "out" / "_kehoach" / "V1.json").read_text(encoding="utf-8"))
    first = plan["items"][0]
    src = nas / first["rel_path"]
    src.parent.mkdir(parents=True)
    src.write_bytes(b"nas")
    app.post("plan_open_clip", {"name": "V1", "index": 0})
    local = tmp_path / "out" / "_nguon-tam" / "V1" / (first["clip_id"] + ".mov")
    local.parent.mkdir(parents=True)
    local.write_bytes(b"local")
    app.post("plan_open_clip", {"name": "V1", "index": 0})
    assert opened == [src, local]     # the local copy is preferred once it exists


def test_no_user_text_mentions_clones():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    files = [*(root / "src" / "pianoflow" / "app" / "static").glob("*.*"),
             *(root / "tools" / "portable").rglob("*.txt"),
             *(root / "tools" / "portable").rglob("*.bat")]
    assert len(files) > 6
    # the one allowed mention: the name of the old folder a manager may delete by hand
    hits = [f.name for f in files
            if "clone" in f.read_text(encoding="utf-8", errors="replace").replace('"clones"', "").lower()]
    assert hits == []


def test_extra_get_routes(render_app, tmp_path):
    app, home = render_app
    _review_setup(app, tmp_path)
    assert app.get("/thumb/../x.jpg") is None and app.get("/nothing") is None
    assert app.get("/thumb/khong-co.jpg") is None          # unknown clip: no file, no crash
    (home / "cache" / "thumbs").mkdir(parents=True)
    (home / "cache" / "thumbs" / "id0.jpg").write_bytes(b"jpg")
    assert app.get("/thumb/id0.jpg") == (b"jpg", "image/jpeg", "max-age=86400")
    assert app.get("/media/join/0123456789abcdef.m4a") is None


def test_review_export_xml_then_import_from_premiere(render_app, tmp_path, monkeypatch):
    import xml.etree.ElementTree as ET

    from pianoflow.app import review_api
    from tests.test_premiere import premierize

    app, _home = render_app
    out, plan = _review_setup(app, tmp_path)
    opened = []
    monkeypatch.setattr(review_api.subprocess, "Popen", lambda cmd, **kw: opened.append(cmd))
    app.post("plan_edit", {"name": "V1", "op": "move", "indices": [3], "to": 0})
    want = [it["id"] for it in app.post("plan_view", {"name": "V1"})["view"]["items"]]
    xml = app.post("plan_export_xml", {"name": "V1"})["path"]
    assert xml.endswith("V1.xml") and opened and opened[0][0] == "explorer"

    tree = ET.parse(xml)
    premierize(tree.getroot())
    back = tmp_path / "tu-premiere.xml"
    tree.write(back, encoding="utf-8", xml_declaration=True)
    app.post("plan_edit", {"name": "V1", "op": "move", "indices": [0], "to": len(want)})   # now differs
    r = app.post("plan_import", {"name": "V1", "path": str(back)})
    assert [it["id"] for it in r["view"]["items"]] == want
    assert r["summary"].startswith(f"{len(want)} clip") and r["view"]["can_undo"] is True
    assert r["view"]["music"]["short_s"] == 0

    (tmp_path / "bad.xml").write_text("<xmeml version='4'><sequence><rate><timebase>25</timebase>"
                                      "</rate><media><video/></media></sequence></xmeml>",
                                      encoding="utf-8")
    with pytest.raises(UserError, match="Chưa dựng được"):
        app.post("plan_import", {"name": "V1", "path": str(tmp_path / "bad.xml")})
    with pytest.raises(UserError, match="Chưa chọn file XML"):
        app.post("plan_import", {"name": "V1", "path": str(tmp_path / "nope.xml")})


def test_server_app_lists_folders_and_runs_only_the_ticked_ones(server_app, tmp_path, monkeypatch):
    from pianoflow.app import server_app as mod
    app, _home = server_app
    lib = tmp_path / "Iceland"
    for rel in ("Hallgrimskirkja/a.mp4", "Waterfalls/b.mov", "loose.mp4"):
        (lib / rel).parent.mkdir(parents=True, exist_ok=True)
        (lib / rel).write_bytes(b"x")
    app.post("settings", {"library_root": str(lib), "data_dir": str(tmp_path / "data")})
    rows = app.state()["folders"]
    assert [(r["name"], r["loose"], r["selected"]) for r in rows] == [
        ("Iceland", True, False), ("Hallgrimskirkja", False, False), ("Waterfalls", False, False)]
    with pytest.raises(UserError, match="Chưa chọn thư mục nào"):
        app.post("start", {})
    app.post("folders", {"names": ["Iceland", "Waterfalls"]})
    assert [r["selected"] for r in app.state()["folders"]] == [True, False, True]
    calls = []
    monkeypatch.setattr(mod, "run_cli", lambda job, args, cfg: (calls.append(args), (0, []))[1])
    app.post("start", {})
    for _ in range(100):
        if not app.job.snapshot()["running"]:
            break
        threading.Event().wait(0.05)
    assert calls[0] == ["scan", "--only", "Iceland", "--only", "Waterfalls"]
    assert [c[0] for c in calls[1:]] == ["score", "publish"]


def _looped_setup(app, tmp_path, duration=600.0):
    """Like _review_setup, but 'V1' is longer than its footage: beauty part + rounds."""
    from datetime import timezone
    from pathlib import Path

    from pianoflow import music, review
    from pianoflow.config import Weights
    from pianoflow.planner import PlanRequest, build_plan

    out, _ = _review_setup(app, tmp_path)
    cat = Catalog(tmp_path / "server" / "cache" / "pianoflow.db")
    recs = cat.all()
    cat.close()
    req = PlanRequest(name="V1", topics=["Alps"], theme_text="", duration_s=duration)
    plan = build_plan(req, recs, {}, {}, Weights(), datetime(2026, 12, 6, tzinfo=timezone.utc))
    tracks = [music.Track(Path(f"t{i}.mp3"), 60.0, -20.0) for i in range(3)]
    mp = music.fill(music.MusicPlan(tracks, 0.0, 0.0), review.music_need(plan), 1)
    app._write_plan(out / "_kehoach" / "V1.json", plan, mp)
    return out, plan


def test_review_candidates_are_the_clips_missing_from_the_round(render_app, tmp_path):
    app, _home = render_app
    _out, plan = _looped_setup(app, tmp_path)
    assert len(plan.rounds) >= 3
    first, full = plan.rounds[0], plan.rounds[1]
    cands = app.post("plan_candidates", {"name": "V1", "index": first})
    beauty = {it.clip_id for it in plan.items[:plan.beauty_count]}
    assert {c["id"] for c in cands["clips"]} == beauty and cands["note"] == ""
    none = app.post("plan_candidates", {"name": "V1", "index": full})
    assert none["clips"] == [] and "đã có đủ mọi clip" in none["note"]
    pick = cands["clips"][0]["id"]
    r = app.post("plan_edit", {"name": "V1", "op": "replace", "index": first, "clip": pick})
    assert r["view"]["items"][first]["id"] == pick
    assert [s["at"] for s in r["view"]["sections"]] == [0, *plan.rounds]
    with pytest.raises(UserError, match="không dùng được"):
        app.post("plan_edit", {"name": "V1", "op": "replace", "index": full, "clip": pick})


def _as_premiere(xml, back):
    import xml.etree.ElementTree as ET

    from tests.test_premiere import premierize

    tree = ET.parse(xml)
    premierize(tree.getroot())
    tree.write(back, encoding="utf-8", xml_declaration=True)
    return str(back)


def test_beauty_part_goes_to_premiere_and_back(render_app, tmp_path, monkeypatch):
    from pathlib import Path

    from pianoflow import premiere
    from pianoflow.app import review_api

    app, _home = render_app
    out, plan = _looped_setup(app, tmp_path)
    n = plan.beauty_count
    assert n >= 2
    monkeypatch.setattr(review_api.subprocess, "Popen", lambda cmd, **kw: None)
    app.post("plan_edit", {"name": "V1", "op": "move", "indices": [n - 1], "to": 0})
    xml = app.post("plan_export_beauty", {"name": "V1"})["path"]
    assert xml.endswith("V1_phan-dep.xml")
    tl = premiere.read_timeline(Path(_as_premiere(xml, tmp_path / "dep.xml")))
    assert len(tl.video) == n and tl.music == []
    app.post("plan_edit", {"name": "V1", "op": "undo"})

    r = app.post("plan_import_beauty", {"name": "V1", "path": str(tmp_path / "dep.xml")})
    v = r["view"]
    head = [it["id"] for it in v["items"][:n]]
    assert head == [plan.items[n - 1].clip_id, *(it.clip_id for it in plan.items[:n - 1])]
    assert v["beauty_source"] == "premiere" and v["beauty_count"] == n
    assert [s["label"] for s in v["sections"]][:2] == ["Phần đẹp", "Lượt 1"]
    assert abs(v["total_s"] - v["want_s"]) < 0.1 and v["shortfall_s"] == 0
    assert v["music"]["short_s"] == 0 and v["can_undo"] is True
    first = v["sections"][1]["at"], v["sections"][2]["at"]
    assert not set(head) & {it["id"] for it in v["items"][first[0]:first[1]]}
    assert r["summary"].startswith(f"Phần đẹp {n} clip")
    back = app.post("plan_edit", {"name": "V1", "op": "undo"})["view"]
    assert back["beauty_source"] == "auto"
    assert [it["id"] for it in back["items"]] == [it.clip_id for it in plan.items]
    with pytest.raises(UserError, match="Chưa chọn file XML"):
        app.post("plan_import_beauty", {"name": "V1", "path": str(tmp_path / "nope.xml")})


def test_beauty_part_longer_than_the_video(render_app, tmp_path, monkeypatch):
    from dataclasses import replace
    from pathlib import Path

    from pianoflow import music
    from pianoflow.app import review_api

    app, _home = render_app
    out, plan = _looped_setup(app, tmp_path)
    monkeypatch.setattr(review_api.subprocess, "Popen", lambda cmd, **kw: None)
    xml = app.post("plan_export_beauty", {"name": "V1"})["path"]
    back = _as_premiere(xml, tmp_path / "dep.xml")
    short = replace(plan, request=replace(plan.request, duration_s=30.0))
    mp = music.MusicPlan([music.Track(Path("t0.mp3"), 60.0, -20.0)], 60.0, 0.0)
    app._write_plan(out / "_kehoach" / "V1.json", short, mp)
    r = app.post("plan_import_beauty", {"name": "V1", "path": back})
    assert [s["label"] for s in r["view"]["sections"]] == ["Phần đẹp"]
    assert len(r["view"]["items"]) == plan.beauty_count and r["view"]["shortfall_s"] == 0
    assert any("dài hơn thời lượng video" in n for n in r["notes"])


def test_whole_timeline_import_is_one_round_and_keeps_enough_music(render_app, tmp_path, monkeypatch):
    from pianoflow.app import review_api

    app, _home = render_app
    out, plan = _looped_setup(app, tmp_path)
    monkeypatch.setattr(review_api.subprocess, "Popen", lambda cmd, **kw: None)
    xml = app.post("plan_export_xml", {"name": "V1"})["path"]
    r = app.post("plan_import", {"name": "V1", "path": _as_premiere(xml, tmp_path / "all.xml")})
    v = r["view"]
    assert [it["id"] for it in v["items"]] == [it.clip_id for it in plan.items]
    assert [(s["label"], s["at"]) for s in v["sections"]][-1] == ("Lượt 1", 0)
    assert v["beauty_count"] == 0 and v["music"]["short_s"] == 0


def test_pages_only_use_elements_that_exist():
    # review C1: a removed input left its reader behind and killed the Save button
    import re
    from pathlib import Path

    static = Path(__file__).resolve().parents[1] / "src" / "pianoflow" / "app" / "static"
    for page in ("server.html", "render.html"):
        text = (static / page).read_text(encoding="utf-8")
        ids = set(re.findall(r'id="([^"]+)"', text))
        used = set(re.findall(r'[$][(]"#([A-Za-z0-9_-]+)"[)]', text))
        assert used - ids == set(), page


def test_render_settings_refuse_a_source_folder_that_holds_other_things(render_app, tmp_path):
    # review C2
    app, home = render_app
    server = _published_catalog(tmp_path)
    lib = tmp_path / "nas" / "4K Piano"
    lib.mkdir(parents=True)
    base = {"server_dir": str(server), "output_root": str(tmp_path / "out"), "library_root": str(lib)}
    for bad in (tmp_path / "out", lib, lib / "Alps", server):
        with pytest.raises(UserError, match="Thư mục chứa nguồn tạm"):
            app.post("settings", {**base, "source_cache": str(bad)})
    assert app.post("settings", {**base, "source_cache": str(tmp_path / "out" / "nguon")}) == {}


def test_render_settings_blank_footage_folder_means_the_servers_folder(render_app, tmp_path):
    # review I2
    app, home = render_app
    server = _published_catalog(tmp_path)
    (server / "shared" / "danh-muc" / "thu-vien.txt").write_text("Z:/Kho footage", encoding="utf-8")
    app.post("settings", {"server_dir": str(server), "output_root": str(tmp_path / "out"),
                          "library_root": ""})
    assert load_settings(home / "config.toml").library_root.as_posix() == "Z:/Kho footage"
