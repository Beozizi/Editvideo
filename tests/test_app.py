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
from pianoflow.catalog import Catalog, ClipRecord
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
    write_config(cfg, {"ffmpeg_dir": "ffmpeg", "library_root": "//NAS/Team/4K Piano",
                       "cache_db": "cache/pianoflow.db", "output_root": "D:/Video"},
                 machine_name="RENDER-01")
    s = load_settings(cfg)
    assert str(s.library_root).replace("\\", "/") == "//NAS/Team/4K Piano"
    assert s.ffmpeg_dir == tmp_path / "ffmpeg" and s.cache_db == tmp_path / "cache" / "pianoflow.db"
    assert s.history_dir == tmp_path / "cache" / "lich-su" and s.machine_name == "RENDER-01"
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
    assert "Render Video HM" in _get(base + "/")[1]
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

def _db(tmp_path):
    """The catalog of the render app under test (its home is tmp_path / "home")."""
    return tmp_path / "home" / "cache" / "pianoflow.db"


def _local_catalog(tmp_path):
    """A footage folder with the folders Alps, Bali and Canada; Alps and Bali are scanned
    and scored in the app's catalog. Returns the footage folder."""
    lib = tmp_path / "lib"
    for name in ("Alps", "Bali", "Canada"):
        (lib / name).mkdir(parents=True, exist_ok=True)
    cat = Catalog(_db(tmp_path))
    for i, topic in enumerate(["Alps", "Alps", "Bali"]):
        rel = f"{topic}/c{i}.mov"
        cat.upsert(ClipRecord(clip_id=f"id{i}", rel_path=rel, topic=topic, size=1, mtime=1.0,
                              duration=20.0, fps=Fraction(30000, 1001), width=3840, height=2160,
                              transfer=None, primaries=None, keywords=[], tech_score=80.0))
    cat.close()
    return lib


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
    lib = _local_catalog(tmp_path)
    assert app.post("settings", {"library_root": str(lib), "output_root": str(tmp_path / "out")}) == {}
    s = load_settings(home / "config.toml")
    assert s.library_root == lib and s.cache_db == home / "cache" / "pianoflow.db"
    assert s.history_dir == home / "cache" / "lich-su"
    raw = (home / "config.toml").read_text(encoding="utf-8")
    assert "clone_root" not in raw and "shared_dir" not in raw
    state = app.state()
    assert state["configured"] is True and state["library_ok"] is True
    # every folder of the footage folder, with what this machine already knows
    assert state["topics"] == [
        {"topic": "Alps", "scanned": True, "known": 2, "clips": 2, "seconds": 40.0},
        {"topic": "Bali", "scanned": True, "known": 1, "clips": 1, "seconds": 20.0},
        {"topic": "Canada", "scanned": False, "known": 0, "clips": 0, "seconds": 0.0}]
    assert state["settings"] == {"library_root": norm_path(str(lib)),
                                 "output_root": norm_path(str(tmp_path / "out")),
                                 "source_cache": "", "render_workers": 1}


def test_settings_need_only_footage_and_output(render_app, tmp_path):
    app, home = render_app
    with pytest.raises(UserError, match="Chưa chọn thư mục footage"):
        app.post("settings", {"library_root": "", "output_root": str(tmp_path / "out")})
    with pytest.raises(UserError, match="Chưa chọn thư mục xuất video"):
        app.post("settings", {"library_root": str(tmp_path / "lib"), "output_root": ""})
    lib = _local_catalog(tmp_path)
    # nothing of the app may land in the footage folder (the NAS is only read)
    with pytest.raises(UserError, match="Thư mục xuất video không được"):
        app.post("settings", {"library_root": str(lib), "output_root": str(lib / "out")})
    assert not (lib / "out").exists()
    # an unreachable footage folder is saved, with a warning; the catalog's topics show
    out = app.post("settings", {"library_root": str(tmp_path / "gone"),
                                "output_root": str(tmp_path / "out")})
    assert "chưa mở được thư mục footage" in out["warning"]
    state = app.state()
    assert state["configured"] is True and state["library_ok"] is False
    assert [t["topic"] for t in state["topics"]] == ["Alps", "Bali"]
    with pytest.raises(UserError, match="Không mở được thư mục footage"):
        app.post("refresh", {})


def test_a_config_of_the_server_days_still_works(render_app, tmp_path):
    app, home = render_app
    lib = _local_catalog(tmp_path)
    (home / "config.toml").write_text(
        f'ffmpeg_dir = "ffmpeg"\nlibrary_root = "{lib.as_posix()}"\n'
        'clone_root = "//MAY-CHU/PianoFlow/clones"\nshared_dir = "//MAY-CHU/PianoFlow/shared"\n'
        f'cache_db = "cache/pianoflow.db"\noutput_root = "{(tmp_path / "out").as_posix()}"\n'
        'nas_read_limit_mbps = 20\n', encoding="utf-8")
    assert app.state()["configured"] is True
    s = load_settings(home / "config.toml")
    assert s.history_dir == home / "cache" / "lich-su"      # nothing points at a server
    assert app.post("refresh", {}) == {"folders": 3}
    assert [t["topic"] for t in app.state()["topics"]] == ["Alps", "Bali", "Canada"]


def test_topics_include_clips_lying_directly_in_the_footage_folder(render_app, tmp_path):
    app, _home = render_app
    lib = _local_catalog(tmp_path)
    (lib / "loose.mp4").write_bytes(b"x")
    (lib / "notes.txt").write_text("x", encoding="utf-8")
    app.post("settings", {"library_root": str(lib), "output_root": str(tmp_path / "out")})
    assert [t["topic"] for t in app.state()["topics"]] == ["Alps", "Bali", "Canada", "lib"]


def test_state_answers_while_the_footage_folder_hangs(render_app, tmp_path, monkeypatch):
    import time as _time

    from pianoflow.app import render_app as mod
    app, _home = render_app
    lib = _local_catalog(tmp_path)
    app.post("settings", {"library_root": str(lib), "output_root": str(tmp_path / "out")})
    gate = threading.Event()
    calls = []

    def slow(root):
        calls.append(root)
        gate.wait(10)
        return ["Alps", "Zulu"], False

    monkeypatch.setattr(mod, "list_folders", slow)
    monkeypatch.setattr(mod, "FOLDERS_TTL_S", 0.0)     # the list is stale at once
    t0 = _time.time()
    names = [t["topic"] for t in app.state()["topics"]]
    app.state()
    assert _time.time() - t0 < 2.0                     # did not wait for the NAS
    assert names == ["Alps", "Bali", "Canada"]         # the last known list meanwhile
    gate.set()
    for _ in range(100):
        if len(calls) >= 1 and not app._listing:
            break
        _time.sleep(0.05)
    monkeypatch.setattr(mod, "FOLDERS_TTL_S", 3600.0)
    assert [t["topic"] for t in app.state()["topics"]] == ["Alps", "Zulu"]


def test_run_scans_scores_then_plans_the_chosen_folders(render_app, tmp_path, monkeypatch):
    from pianoflow.app import render_app as mod
    app, _home = render_app
    lib = _local_catalog(tmp_path)
    app.post("settings", {"library_root": str(lib), "output_root": str(tmp_path / "out")})
    runs = []
    monkeypatch.setattr(mod, "run_cli", lambda job, args, cfg: (runs.append(args) or (0, [])))
    form = {"name": "V9", "theme": "", "duration": "0:10:00", "music": "m", "lut": "",
            "topics": ["Alps", "Canada"]}
    app.job.begin("x")
    app._run(form)
    assert [r[0] for r in runs] == ["scan", "score", "plan"]
    # "--only=": a folder name may start with a dash
    assert runs[0] == ["scan", "--only=Alps", "--only=Canada"]
    assert runs[1] == ["score", "--only=Alps", "--only=Canada"]
    assert app.job.snapshot()["result"] == "review"

    # review 3: clips that could not be scored are told on the review message
    warn = "CẢNH BÁO: không chấm được 1/3 clip (NAS chập chờn?)"
    monkeypatch.setattr(mod, "run_cli", lambda job, args, cfg: (
        0, [warn] if args[0] == "score" else []))
    app.job.begin("x")
    app._run(form)
    snap = app.job.snapshot()
    assert snap["result"] == "review" and warn in snap["message"]
    monkeypatch.setattr(mod, "run_cli", lambda job, args, cfg: (runs.append(args) or (0, [])))

    # a failed scan stops before anything else; a stop keeps what was scored
    for rc, result, text in ((1, "fail", "Lỗi: Không truy cập được"), (-1, "cancelled", "Đã dừng")):
        runs.clear()
        monkeypatch.setattr(mod, "run_cli", lambda job, args, cfg, rc=rc: (
            runs.append(args) or (rc, ["Lỗi: Không truy cập được thư viện footage: X"])))
        app.job.begin("x")
        app._run(form)
        snap = app.job.snapshot()
        assert [r[0] for r in runs] == ["scan"] and snap["result"] == result
        assert text in snap["message"]


def test_render_app_start_validates_the_form(render_app, tmp_path):
    app, _home = render_app
    app.post("settings", {"library_root": str(_local_catalog(tmp_path)),
                          "output_root": str(tmp_path / "out")})
    music = tmp_path / "music"
    (music / "album").mkdir(parents=True)
    (music / "album" / "a.mp3").write_bytes(b"x")
    empty = tmp_path / "no-music"
    (empty / "sub").mkdir(parents=True)
    (empty / "sub" / "notes.txt").write_bytes(b"x")
    good = {"name": "Thử 01", "topics": ["Alps"], "duration": "0:10:00", "music": str(music)}
    for patch, expect in [({"name": ""}, "Tên video"), ({"name": "a/b"}, "Tên video"),
                          ({"topics": []}, "Chưa chọn thư mục footage"),
                          ({"duration": "abc"}, "Thời lượng không hợp lệ"),
                          ({"music": str(tmp_path / "nope")}, "thư mục nhạc"),
                          ({"music": str(empty)}, "không có file nhạc nào"),
                          ({"lut": str(tmp_path / "x.cube")}, "Không tìm thấy file LUT")]:
        with pytest.raises(UserError, match=expect):
            app.post("start", {**good, **patch})
    assert app.job.snapshot()["running"] is False


def test_render_app_lists_finished_videos(render_app, tmp_path):
    app, _home = render_app
    out = tmp_path / "out"
    app.post("settings", {"library_root": str(_local_catalog(tmp_path)), "output_root": str(out)})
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

    lib = tmp_path / "lib"
    (lib / "Alps").mkdir(parents=True, exist_ok=True)
    cat = Catalog(_db(tmp_path))
    recs = []
    for i in range(n):
        rel = f"Alps/c{i}.mov"
        recs.append(ClipRecord(clip_id=f"id{i}", rel_path=rel, topic="Alps", size=1, mtime=1.0,
                               duration=20.0, fps=Fraction(25), width=3840, height=2160,
                               transfer=None, primaries=None, keywords=[f"k{i}"],
                               tech_score=90.0 - i))
        cat.upsert(recs[-1])
    cat.close()
    out = tmp_path / "out"
    app.post("settings", {"library_root": str(lib), "output_root": str(out)})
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
    SharedStore(tmp_path / "home" / "cache" / "lich-su", "may-khac").add_usage("Video cũ", ids[:2] + ["zz"])
    SharedStore(tmp_path / "home" / "cache" / "lich-su", "may-khac").add_usage("V1", ids)  # itself: ignored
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
    (music_dir / "a.mp3").write_bytes(b"x")
    form = {"name": "V1", "topics": ["Alps"], "duration": "0:01:30", "music": str(music_dir)}
    assert app.post("start", form) == {"exists": True, "music_changed": False, "old_music": "",
                                       "tracks": 2}
    assert app.job.snapshot()["running"] is False


def test_start_takes_music_from_a_new_folder_and_keeps_the_clips(render_app, tmp_path, monkeypatch):
    import json
    import time
    from pathlib import Path

    from pianoflow import music
    app, _home = render_app
    _review_setup(app, tmp_path)
    plan_path = tmp_path / "out" / "_kehoach" / "V1.json"
    before = json.loads(plan_path.read_text(encoding="utf-8"))
    before["request"]["music_dir"] = str(tmp_path / "old music")
    plan_path.write_text(json.dumps(before), encoding="utf-8")
    new = tmp_path / "new music"
    (new / "album").mkdir(parents=True)
    (new / "a.mp3").write_bytes(b"x")
    (new / "album" / "b.mp3").write_bytes(b"x")
    (new / "album" / "broken.mp3").write_bytes(b"x")
    form = {"name": "V1", "topics": ["Alps"], "duration": "0:01:30", "music": str(new)}
    # the saved timeline took its music elsewhere: the answer says so, nothing is started
    got = app.post("start", form)
    assert got["exists"] is True and got["music_changed"] is True and got["tracks"] == 2
    assert app.job.snapshot()["running"] is False

    def measure(ff, p):
        if Path(p).name == "broken.mp3":
            raise music.FFmpegError("bad")
        return music.Track(Path(p), 70.0, -18.0)

    monkeypatch.setattr(music, "measure_track", measure)
    assert app.post("start", {**form, "remusic": True}) == {}
    for _ in range(200):
        if not app.job.snapshot()["running"]:
            break
        time.sleep(0.05)
    snap = app.job.snapshot()
    assert snap["result"] == "review" and "2 bài" in snap["message"], snap
    assert any("broken.mp3" in ln for ln in snap["log"])
    after = json.loads(plan_path.read_text(encoding="utf-8"))
    assert after["items"] == before["items"] and after["rounds"] == before["rounds"]
    assert Path(after["request"]["music_dir"]) == new
    assert {Path(t["path"]).name for t in after["music"]["tracks"]} == {"a.mp3", "b.mp3"}
    assert after["music"]["shortfall_s"] == 0
    assert app.state()["last_name"] == "V1"
    assert app.post("plan_view", {"name": "V1"})["view"]["can_undo"] is True
    # asked again with the same folder: an ordinary "exists"
    got = app.post("start", form)
    assert got["exists"] is True and got["music_changed"] is False

    # a folder where nothing can be read leaves the timeline as it was
    monkeypatch.setattr(music, "measure_track", lambda ff, p: measure(ff, Path("broken.mp3")))
    bad = tmp_path / "bad music"
    bad.mkdir()
    (bad / "x.mp3").write_bytes(b"x")
    assert app.post("start", {**form, "music": str(bad), "remusic": True}) == {}
    for _ in range(200):
        if not app.job.snapshot()["running"]:
            break
        time.sleep(0.05)
    snap = app.job.snapshot()
    assert snap["result"] == "fail" and "không đọc được bài nào" in snap["message"]
    assert json.loads(plan_path.read_text(encoding="utf-8")) == after


def test_render_settings_keep_the_source_folder_and_the_local_footage_folder(render_app, tmp_path):
    from pathlib import Path

    app, home = render_app
    lib = _local_catalog(tmp_path)
    base = {"output_root": str(tmp_path / "out"), "library_root": str(lib)}
    app.post("settings", {**base, "source_cache": str(tmp_path / "ssd")})
    s = load_settings(home / "config.toml")
    assert s.source_cache == tmp_path / "ssd" and s.library_root == Path(lib)
    view = app.state()["settings"]
    assert view["source_cache"] == norm_path(str(tmp_path / "ssd"))
    assert view["library_root"] == norm_path(str(lib))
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
    local = tmp_path / "out" / "_nguon-tam" / "dung-chung" / (first["clip_id"] + ".mov")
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


def _looped_setup(app, tmp_path, duration=600.0):
    """Like _review_setup, but 'V1' is longer than its footage: beauty part + rounds."""
    from datetime import timezone
    from pathlib import Path

    from pianoflow import music, review
    from pianoflow.config import Weights
    from pianoflow.planner import PlanRequest, build_plan

    out, _ = _review_setup(app, tmp_path)
    cat = Catalog(_db(tmp_path))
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
    for page in ("render.html",):
        text = (static / page).read_text(encoding="utf-8")
        ids = set(re.findall(r'id="([^"]+)"', text))
        used = set(re.findall(r'[$][(]"#([A-Za-z0-9_-]+)"[)]', text))
        assert used - ids == set(), page


def test_render_settings_refuse_a_source_folder_that_holds_other_things(render_app, tmp_path):
    # review C2
    app, home = render_app
    lib = _local_catalog(tmp_path)
    base = {"output_root": str(tmp_path / "out"), "library_root": str(lib)}
    for bad in (tmp_path / "out", lib, lib / "Alps"):
        with pytest.raises(UserError, match="Thư mục chứa nguồn tạm"):
            app.post("settings", {**base, "source_cache": str(bad)})
    assert app.post("settings", {**base, "source_cache": str(tmp_path / "out" / "nguon")}) == {}


def test_no_user_text_mentions_a_server():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    files = [*(root / "src" / "pianoflow" / "app" / "static").glob("*.html"),
             *(root / "tools" / "portable").rglob("*.txt"),
             *(root / "tools" / "portable").rglob("*.bat"),
             root / "config.example.toml"]
    assert len(files) > 4 and not (root / "tools" / "portable" / "server").exists()
    hits = [f.name for f in files
            if "máy chủ" in f.read_text(encoding="utf-8", errors="replace").lower()]
    assert hits == []
    src = root / "src" / "pianoflow"
    code = [f.name for f in src.rglob("*.py") if "máy chủ" in f.read_text(encoding="utf-8").lower()]
    assert code == []


def test_changing_the_footage_folder_forgets_the_folders_of_the_old_one(render_app, tmp_path):
    # review 4
    app, _home = render_app
    lib = _local_catalog(tmp_path)
    app.post("settings", {"library_root": str(lib), "output_root": str(tmp_path / "out")})
    state = app.state()
    assert [t["topic"] for t in state["topics"]] == ["Alps", "Bali", "Canada"]
    assert state["folders_read"] is True
    app.post("settings", {"library_root": str(tmp_path / "gone"),
                          "output_root": str(tmp_path / "out")})
    state = app.state()
    # "Canada" was a folder of the old footage folder: not shown for the new one
    assert [t["topic"] for t in state["topics"]] == ["Alps", "Bali"]
    assert state["library_ok"] is False and state["folders_read"] is False
    other = tmp_path / "lib2"
    (other / "Zulu").mkdir(parents=True)
    app.post("settings", {"library_root": str(other), "output_root": str(tmp_path / "out")})
    # a late answer for the old folder is dropped
    assert app._read_folders(lib, own_root=False) is True
    assert [t["topic"] for t in app.state()["topics"]] == ["Zulu"]


def test_page_shows_folders_that_are_only_partly_scored():
    # review 5: the page uses "known" to say how many clips still wait for a score
    from pathlib import Path
    page = (Path(__file__).resolve().parents[1] / "src" / "pianoflow" / "app" / "static"
            / "render.html").read_text(encoding="utf-8")
    assert "t.known > t.clips" in page and "đã chấm" in page
    assert "s.folders_read" in page                       # review 7


# ------------------------------------------------------------------ ticked beauty part

def test_sources_list_and_ticking_the_opening(render_app, tmp_path):
    app, _home = render_app
    _out, plan = _looped_setup(app, tmp_path)
    src = app.post("plan_sources", {"name": "V1"})
    assert [c["id"] for c in src["clips"]] == [f"id{i}" for i in range(8)]   # every source once
    assert src["picked"] == [it.clip_id for it in plan.items[:plan.beauty_count]]
    assert src["clips"][0]["file"] == "c0.mov" and src["clips"][0]["usable"] > 0
    assert src["source"] == "auto" and src["want_s"] == 600.0

    r = app.post("plan_edit", {"name": "V1", "op": "beauty", "clips": ["id5", "id2", "id7"]})
    view = r["view"]
    assert [it["id"] for it in view["items"][:3]] == ["id5", "id2", "id7"]
    assert view["beauty_count"] == 3 and view["beauty_source"] == "picked"
    assert view["sections"][1]["at"] == 3
    first_round = view["items"][3:view["sections"][2]["at"]]
    assert sorted(it["id"] for it in first_round) == ["id0", "id1", "id3", "id4", "id6"]
    assert view["balance"]["even"] is True and abs(view["total_s"] - 600.0) < 1e-6
    assert view["music"]["short_s"] == 0                     # the music was topped up
    assert app.post("plan_sources", {"name": "V1"})["picked"] == ["id5", "id2", "id7"]

    with pytest.raises(UserError, match="không còn dùng được"):
        app.post("plan_edit", {"name": "V1", "op": "beauty", "clips": ["id5", "zz"]})
    # nothing ticked: the app's own choice again; undo brings the ticks back
    back = app.post("plan_edit", {"name": "V1", "op": "beauty", "clips": []})["view"]
    assert back["beauty_source"] == "auto"
    assert [it["id"] for it in back["items"]] == [it.clip_id for it in plan.items]
    undone = app.post("plan_edit", {"name": "V1", "op": "undo"})["view"]
    assert [it["id"] for it in undone["items"][:3]] == ["id5", "id2", "id7"]


def test_render_asks_before_rendering_uneven_repeats(render_app, tmp_path, monkeypatch):
    from pianoflow.app import review_api
    app, _home = render_app
    _out, plan = _looped_setup(app, tmp_path)
    assert app.post("plan_view", {"name": "V1"})["view"]["balance"]["even"] is True
    # put the same clip into three places of a later round
    last = len(plan.items) - 1
    settings, p, mp, _ = app._read_plan("V1")
    from dataclasses import replace
    items = list(p.items)
    for k in (last, last - 1, last - 2):
        items[k] = replace(items[0], src_in=items[k].src_in, src_out=items[k].src_out)
    app._write_plan(review_api.plan_file(settings, "V1"), replace(p, items=items), mp)
    view = app.post("plan_view", {"name": "V1"})["view"]
    assert view["balance"]["even"] is False and view["balance"]["over"][0]["id"] == items[0].clip_id
    r = app.post("plan_render", {"name": "V1"})
    assert r["uneven"] is True and app.job.snapshot()["running"] is False
    started = []
    monkeypatch.setattr(review_api.ReviewMixin, "_run_render", lambda self, name, args: started.append(args))
    assert app.post("plan_render", {"name": "V1", "uneven_ok": True}) == {}
    for _ in range(50):
        if started:
            break
        import time
        time.sleep(0.02)
    assert started


def test_review_page_has_the_source_picker_and_the_balance_line():
    from pathlib import Path
    static = Path(__file__).resolve().parents[1] / "src" / "pianoflow" / "app" / "static"
    page = (static / "render.html").read_text(encoding="utf-8")
    js = (static / "review.js").read_text(encoding="utf-8")
    import re
    ids = set(re.findall(r'id="([^"]+)"', page))
    used = set(re.findall(r'[$][(]"#([A-Za-z0-9_-]+)"[)]', js))
    assert used - ids == set()                      # every element review.js touches exists
    for needle in ("plan_sources", '"beauty"', "uneven_ok", "rv.balance", "data-view",
                   "unevenText(r.balance)"):
        assert needle in js, needle
    # review: a double click cannot work on a grid that every click redraws
    assert "ondblclick" not in js.split("function wireReview")[1].split('$("#cand-close")')[0].split(
        '$("#rv-pick")')[1]
    assert "Chọn nguồn mở đầu" in page


def test_version_2_plans_without_a_beauty_part_and_runs_beside_version_1(render_app, tmp_path,
                                                                         monkeypatch):
    from pianoflow.app import render_app as mod
    _app, _home = render_app
    form = {"name": "V9", "theme": "", "duration": "0:10:00", "music": "m", "lut": "",
            "topics": ["Alps"]}
    seen = {}
    for variant in ("2", ""):
        monkeypatch.setenv("PIANOFLOW_VARIANT", variant)
        app = mod.RenderApp()
        app.post("settings", {"library_root": str(_local_catalog(tmp_path)),
                              "output_root": str(tmp_path / "out")})
        runs = []
        monkeypatch.setattr(mod, "run_cli", lambda job, args, cfg, runs=runs: (
            runs.append(args) or (0, [])))
        app.job.begin("x")
        app._run(form)
        seen[variant] = (app.state()["variant"], "--no-beauty" in runs[2], app.app_id,
                         mod.port_of(app.variant))
    assert seen["2"][:2] == (2, True) and seen[""][:2] == (1, False)
    # the two versions are two apps: opening one must not close the other
    assert seen["2"][2] != seen[""][2] and seen["2"][3] != seen[""][3]
    assert seen[""][2:] == ("pianoflow-render", mod.PORT)


# ------------------------------------------------------------------ render queue

def _queue_setup(app, tmp_path, monkeypatch, results):
    """Timelines V1..V3 and a render that waits for ``gate``; results: name -> exit code."""
    import shutil
    import threading
    from pathlib import Path

    from pianoflow.app import review_api
    out, _plan = _review_setup(app, tmp_path)
    for n in ("V2", "V3"):
        shutil.copy(out / "_kehoach" / "V1.json", out / "_kehoach" / f"{n}.json")
    gate, ran = threading.Event(), []

    def fake_cli(job, args, cfg):
        name = Path(args[1]).stem
        ran.append(name)
        assert gate.wait(10)
        return results.get(name, 0), ["Lỗi: hỏng giữa chừng"]

    monkeypatch.setattr(review_api, "run_cli", fake_cli)
    return gate, ran


def _idle(app):
    import time
    for _ in range(400):
        s = app.state()
        if not s["render"]["running"] and (not s["queue"] or s["queue_paused"]):
            return s
        time.sleep(0.02)
    raise AssertionError("the queue did not come to rest")


def test_render_queue_takes_videos_while_one_renders_and_runs_them_in_turn(render_app, tmp_path,
                                                                            monkeypatch):
    app, _home = render_app
    gate, ran = _queue_setup(app, tmp_path, monkeypatch, {"V3": 1})
    assert app.post("plan_render", {"name": "V1"}) == {}
    assert app.post("plan_render", {"name": "V2"}) == {"queued": True, "position": 1}
    assert app.post("plan_render", {"name": "V3"}) == {"queued": True, "position": 2}
    for name, why in (("V1", "đang được dựng"), ("V2", "đã có trong hàng chờ")):
        with pytest.raises(UserError, match=why):
            app.post("plan_render", {"name": name})
    s = app.state()
    assert s["rendering"] == "V1" and s["render"]["running"] is True
    assert [q["name"] for q in s["queue"]] == ["V2", "V3"] and s["queue_paused"] is False
    # the next videos can be set up meanwhile: laying out a timeline is a job of its own
    assert s["job"]["running"] is False
    # the video being rendered is locked; one that waits can still be changed
    with pytest.raises(UserError, match="đang được dựng"):
        app.post("plan_edit", {"name": "V1", "op": "m_remove", "i": 1})
    app.post("plan_edit", {"name": "V2", "op": "m_remove", "i": 1})
    app.post("plan_edit", {"name": "V2", "op": "undo"})
    form = {"name": "V1", "topics": ["Alps"], "duration": "0:01:30", "replan": True}
    music = tmp_path / "music"
    music.mkdir()
    (music / "a.mp3").write_bytes(b"x")
    with pytest.raises(UserError, match="đang được dựng"):
        app.post("start", {**form, "music": str(music)})
    with pytest.raises(UserError, match="chưa đổi cài đặt"):
        app.post("settings", {"library_root": str(tmp_path / "lib"),
                              "output_root": str(tmp_path / "out")})
    assert app.is_busy() is True

    app.post("queue_move", {"name": "V3", "to": 0})
    assert [q["name"] for q in app.state()["queue"]] == ["V3", "V2"]
    app.post("queue_remove", {"name": "V2"})
    assert app.post("plan_render", {"name": "V2"}) == {"queued": True, "position": 2}
    # the queue survives the app being closed
    assert [q["name"] for q in app.memory.get("queue")] == ["V3", "V2"]
    gate.set()
    s = _idle(app)
    # V3 failed: it is told, and the video after it is still rendered
    assert ran == ["V1", "V3", "V2"] and s["queue"] == [] and app.memory.get("queue") == []
    done = {d["name"]: d["result"] for d in s["queue_done"]}
    assert done == {"V1": "ok", "V3": "fail", "V2": "ok"}
    assert "hỏng giữa chừng" in next(d for d in s["queue_done"] if d["name"] == "V3")["message"]
    assert app.is_busy() is False


def test_stopping_a_render_holds_the_queue_until_resumed(render_app, tmp_path, monkeypatch):
    from pianoflow.app.render_app import RenderApp
    app, _home = render_app
    gate, ran = _queue_setup(app, tmp_path, monkeypatch, {"V1": -1})
    app.post("plan_render", {"name": "V1"})
    app.post("plan_render", {"name": "V2"})
    gate.set()
    s = _idle(app)
    assert ran == ["V1"] and s["queue_paused"] is True
    assert [q["name"] for q in s["queue"]] == ["V2"] and s["queue_done"][-1]["result"] == "cancelled"
    # a newly opened app does not start rendering by itself either
    again = RenderApp()
    assert [q["name"] for q in again.state()["queue"]] == ["V2"]
    assert again.state()["queue_paused"] is True and again.state()["render"]["running"] is False
    app.post("queue_resume", {})
    s = _idle(app)
    assert ran == ["V1", "V2"] and s["queue"] == [] and s["queue_paused"] is False


def test_a_waiting_video_whose_timeline_is_gone_is_skipped(render_app, tmp_path, monkeypatch):
    app, _home = render_app
    gate, ran = _queue_setup(app, tmp_path, monkeypatch, {})
    app.post("plan_render", {"name": "V1"})
    app.post("plan_render", {"name": "V2"})
    app.post("plan_render", {"name": "V3"})
    (tmp_path / "out" / "_kehoach" / "V2.json").unlink()
    gate.set()
    s = _idle(app)
    assert ran == ["V1", "V3"]
    assert {d["name"]: d["result"] for d in s["queue_done"]} == {"V1": "ok", "V2": "fail", "V3": "ok"}


def test_the_native_chooser_script_is_valid_and_knows_every_kind():
    # 0.10.0 shipped it with a syntax error: every "Chọn…" button did nothing, silently
    import ast

    tree = ast.parse(core._PICK_SCRIPT)
    kinds = {c.value for n in ast.walk(tree) if isinstance(n, ast.Compare)
             for c in n.comparators if isinstance(c, ast.Constant)}
    assert kinds == {"file", "xml", "videos", "save"}


def test_a_chooser_that_cannot_run_is_told_not_swallowed(monkeypatch):
    monkeypatch.setattr(core, "_PICK_SCRIPT", "this is not python")
    with pytest.raises(UserError, match="Không mở được hộp chọn"):
        core.pick_path("folder", "")


def test_the_render_app_opens_the_join_tool_and_always_shows_the_queue(render_app, monkeypatch):
    app, home = render_app
    started = []
    monkeypatch.setattr(core.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw)))
    assert app.post("open_join", {}) == {}          # works before any setting is made
    (cmd, kw), = started
    assert cmd[-2:] == ["-m", "pianoflow.app.join_app"]
    assert kw["env"]["PIANOFLOW_HOME"] == str(home.resolve())
    page = (core.STATIC_DIR / "render.html").read_text(encoding="utf-8")
    assert 'id="open-join"' in page and 'id="queue-empty"' in page
    # the queue is a fixed part of the screen: an editor must see it before using it
    assert 'id="queue-card" style="display:none"' not in page
