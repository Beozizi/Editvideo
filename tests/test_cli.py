import json
import os
import shutil
from fractions import Fraction
from pathlib import Path

import pytest

from pianoflow.catalog import Catalog, ClipRecord


def _ffdir_or_skip() -> Path:
    v = os.environ.get("PIANOFLOW_FFMPEG_DIR")
    if not v or not (Path(v) / "ffmpeg.exe").exists():
        pytest.skip("PIANOFLOW_FFMPEG_DIR not set")
    return Path(v)


def _write_config(tmp_path: Path, library: Path, min_tech: float = 0.0) -> Path:
    ffdir = _ffdir_or_skip()
    cfg = tmp_path / "config.toml"
    (tmp_path / "shared").mkdir(exist_ok=True)
    p = lambda x: str(x).replace("\\", "/")  # noqa: E731
    cfg.write_text(
        f'ffmpeg_dir = "{p(ffdir)}"\n'
        f'library_root = "{p(library)}"\n'
        f'history_dir = "{p(tmp_path / "shared")}"\n'
        f'cache_db = "{p(tmp_path / "cache" / "pf.db")}"\n'
        f'output_root = "{p(tmp_path / "output")}"\n'
        'machine_name = "TEST-PC"\n'
        "[weights]\n"
        f"min_tech_score = {min_tech}\n",
        encoding="utf-8")
    return cfg


def _music_dir(make_tone, tmp_path: Path, n: int = 3, seconds: float = 25) -> Path:
    d = tmp_path / "music"
    d.mkdir()
    for i in range(n):
        src = make_tone(f"tone{i}", seconds, freq=330 + 110 * i)
        shutil.move(str(src), str(d / src.name))
    return d


@pytest.mark.gpu
def test_cli_full_flow(ff, make_clip, make_tone, tmp_path, capsys, monkeypatch):
    from pianoflow import planner
    from pianoflow.cli import main

    # tiny test media: lift the 4K-only eligibility rule (R20) for this flow test
    monkeypatch.setattr(planner, "MIN_SRC_WIDTH", 1)
    monkeypatch.setattr(planner, "MIN_SRC_HEIGHT", 1)

    lib = tmp_path / "lib"
    for i in range(12):
        topic = "Zermatt" if i % 2 == 0 else "Québec"
        src = make_clip(f"{topic.lower()}_view{i:02d}", 8)
        dst = lib / topic / f"{topic.lower()}_view{i:02d}.mp4"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
    music = _music_dir(make_tone, tmp_path)
    cfg = str(_write_config(tmp_path, lib))

    assert main(["scan", "--config", cfg]) == 0
    assert main(["score", "--config", cfg]) == 0
    plan1 = tmp_path / "plan1.json"
    assert main(["plan", "--config", cfg, "--name", "Video Một", "--topics", "Zermatt,Québec",
                 "--theme", "núi tuyết", "--duration", "0:01:00", "--music", str(music),
                 "-o", str(plan1)]) == 0
    capsys.readouterr()
    # the plan file carries the join controls and the measured-but-unused tracks
    saved = json.loads(plan1.read_text(encoding="utf-8"))["music"]
    assert all({"cut_head", "cut_tail", "xfade"} <= set(t) for t in saved["tracks"])
    assert len(saved["tracks"]) + len(saved["pool"]) == 3
    assert main(["render", str(plan1), "--config", cfg]) == 0
    out_dir = tmp_path / "output" / "Video Một"
    assert (out_dir / "Video Một.mp4").is_file()
    assert (out_dir / "Video Một.xml").is_file()
    report = (out_dir / "Video Một_baocao.txt").read_text(encoding="utf-8")
    assert report.startswith("KẾT QUẢ: ĐẠT"), report
    assert not (out_dir / "_work").exists()

    plan2 = tmp_path / "plan2.json"
    rc = main(["plan", "--config", cfg, "--name", "Video Hai", "--topics", "Zermatt,Québec",
               "--theme", "núi tuyết", "--duration", "0:01:00", "--music", str(music),
               "-o", str(plan2)])
    assert rc in (0, 2)
    first1 = json.loads(plan1.read_text(encoding="utf-8"))["items"][0]["clip_id"]
    d2 = json.loads(plan2.read_text(encoding="utf-8"))
    used1 = {it["clip_id"] for it in json.loads(plan1.read_text(encoding="utf-8"))["items"]}
    assert d2["items"][0]["clip_id"] != first1
    assert d2["items"][0]["clip_id"] not in used1


def _fake_catalog(cfg_dir: Path, n: int = 5) -> None:
    cat = Catalog(cfg_dir / "cache" / "pf.db")
    for i in range(n):
        cat.upsert(ClipRecord(
            clip_id=f"c{i}", rel_path=f"Zermatt/z{i}.mov", topic="Zermatt", size=1, mtime=0.0,
            duration=20.0, fps=Fraction(30000, 1001), width=3840, height=2160,
            transfer="bt709", primaries="bt709", keywords=[f"z{i}"], tech_score=80.0,
            clone_rel=f"Zermatt/z{i}.mov.mp4"))
    cat.close()


def test_cli_plan_loops_short_footage_and_music(make_tone, tmp_path, capsys):
    from pianoflow.cli import main

    lib = tmp_path / "lib"
    lib.mkdir()
    cfg = _write_config(tmp_path, lib)
    _fake_catalog(tmp_path)
    music = _music_dir(make_tone, tmp_path, n=1, seconds=5)
    out = tmp_path / "plan.json"
    rc = main(["plan", "--config", str(cfg), "--name", "Dài", "--topics", "Zermatt",
               "--theme", "x", "--music", str(music), "-o", str(out)])
    text = capsys.readouterr().out
    assert rc == 0 and "thiếu" not in text and "lượt trộn" in text
    doc = json.loads(out.read_text("utf-8"))
    assert doc["shortfall_s"] == 0 and doc["music"]["shortfall_s"] == 0


def test_parse_duration():
    from pianoflow.cli import parse_duration

    assert parse_duration("3:00:00") == 10800
    assert parse_duration("0:01:00") == 60
    assert parse_duration("2:30") == 150
    assert parse_duration("90") == 90
    with pytest.raises(ValueError):
        parse_duration("abc")
    with pytest.raises(ValueError):
        parse_duration("0:00:00")


# ------------------------------------------------------------ render command (faked heavy steps)

def _fake_plan_file(tmp_path: Path, shortfall: float = 0.0, music_short: float = 0.0) -> Path:
    from pianoflow.planner import Plan, PlanItem, PlanRequest, timeline_length

    items = [PlanItem(f"c{i}", f"Zermatt/z{i}.mov", f"Zermatt/z{i}.mov.mp4", 0.5, 10.5,
                      Fraction(30000, 1001), 1.0, "Zermatt", 0.0, 0.0) for i in range(3)]
    for it in items:  # placeholder originals on the "NAS" (every ffmpeg step is faked)
        c = tmp_path / "lib" / it.rel_path
        c.parent.mkdir(parents=True, exist_ok=True)
        c.write_bytes(b"x")
    total = timeline_length(items)
    plan = Plan(request=PlanRequest(name="Phim", topics=["Zermatt"], theme_text="x",
                                    duration_s=total + shortfall, music_dir=str(tmp_path)),
                fps=Fraction(30000, 1001), items=items, total_s=total, shortfall_s=shortfall)
    doc = json.loads(plan.to_json())
    doc["music"] = {"tracks": [{"path": str(tmp_path / "a.mp3"), "duration": total + 5,
                                "lufs": -20.0}],
                    "total_s": total + 5 - music_short, "shortfall_s": music_short}
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return p


@pytest.fixture
def fake_render(monkeypatch, tmp_path):
    """Replace every GPU/ffmpeg step of `render`; returns a dict of calls/knobs."""
    from pianoflow import cli, music, render, verify, xmlexport

    state = {"calls": [], "deltas": [0.5], "ok": True, "verify_exc": None, "xml_exc": None,
             "render_exc": None}

    def call(name):
        state["calls"].append(name)

    monkeypatch.setattr(render, "detect_backend",
                        lambda ff, s: call("detect") or state.get("backend", "vulkan"))
    monkeypatch.setattr(verify, "color_selftest",
                        lambda *a, **k: call("selftest") or list(state["deltas"]))

    def build_audio(ff, mp, dur, out, **k):
        call("audio")
        state["audio_dur"] = dur
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"a")

    monkeypatch.setattr(music, "build_audio", build_audio)

    def render_plan(ff, plan, clone_root, lut, audio, out_mp4, workdir, backend, **k):
        call("render")
        if state["render_exc"] is not None:
            raise state["render_exc"]
        Path(workdir).mkdir(parents=True, exist_ok=True)
        Path(out_mp4).write_bytes(b"v")

    monkeypatch.setattr(render, "render_plan", render_plan)
    monkeypatch.setattr(verify, "render_vmaf_reference",
                        lambda *a, **k: call("vmafref") or (tmp_path / "ref.mp4", 10.0))

    def verify_output(ff, out, plan, deltas, ref, **k):
        call("verify")
        if state["verify_exc"] is not None:
            raise state["verify_exc"]
        return verify.VerifyReport(state["ok"], plan.total_s, plan.total_s, 1, 1,
                                   color_deltas=list(deltas), vmaf=97.0)

    monkeypatch.setattr(verify, "verify_output", verify_output)

    def export(plan, mp, root, out, path_of=None):
        call("xml")
        if state["xml_exc"] is not None:
            raise state["xml_exc"]
        Path(out).write_text("<xmeml/>", encoding="utf-8")

    monkeypatch.setattr(xmlexport, "export_xmeml", export)
    assert cli  # imported so the patched modules are the ones it uses
    return state


def _cfg(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir(exist_ok=True)
    return str(_write_config(tmp_path, lib))


def test_render_success_writes_outputs_and_usage(fake_render, tmp_path):
    from pianoflow.cli import main
    from pianoflow.shared import SharedStore

    cfg = _cfg(tmp_path)
    plan = _fake_plan_file(tmp_path)
    assert main(["render", str(plan), "--config", cfg]) == 0
    out = tmp_path / "output" / "Phim"
    assert (out / "Phim.mp4").is_file() and (out / "Phim.xml").is_file()
    assert (out / "Phim_baocao.txt").read_text(encoding="utf-8").startswith("KẾT QUẢ: ĐẠT")
    assert not (out / "_work").exists()
    assert fake_render["calls"] == ["detect", "selftest", "audio", "render", "vmafref",
                                    "verify", "xml"]
    used = SharedStore(tmp_path / "shared", "x").last_used()
    assert set(used) == {"c0", "c1", "c2"}


def test_render_keeps_the_originals_for_the_next_video(fake_render, tmp_path, capsys):
    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    plan = _fake_plan_file(tmp_path)
    pool = tmp_path / "output" / "_nguon-tam" / "dung-chung"
    fake_render["ok"] = False
    assert main(["render", str(plan), "--config", cfg]) == 1
    assert sorted(p.name for p in pool.iterdir()) == ["c0.mov", "c1.mov", "c2.mov"]  # kept
    fake_render["ok"] = True
    assert main(["render", str(plan), "--config", cfg]) == 0
    out = capsys.readouterr().out
    assert "dùng lại 3 file đã có trên máy" in out and "giữ trong" in out
    assert sorted(p.name for p in pool.iterdir()) == ["c0.mov", "c1.mov", "c2.mov"]  # still
    assert not (tmp_path / "output" / "_nguon-tam" / "Phim").exists()
    assert (tmp_path / "lib" / "Zermatt" / "z0.mov").is_file()   # the NAS is only read


def test_render_moves_the_copies_of_an_older_version_into_the_pool(fake_render, tmp_path, capsys):
    from pianoflow import fetch, sources
    from pianoflow.cli import _read_plan, main
    from pianoflow.config import load_settings

    cfg = _cfg(tmp_path)
    plan = _fake_plan_file(tmp_path)
    settings = load_settings(Path(cfg))
    legacy = sources.legacy_dir(settings, "Phim")
    nas = sources.resolver(settings)
    plan_doc, _ = _read_plan(plan)
    fetch.fetch(fetch.jobs(plan_doc, legacy, lambda it: nas(it.rel_path), {}))   # 0.13.3 layout
    assert sorted(p.name for p in legacy.iterdir()) == ["c0.mov", "c1.mov", "c2.mov"]
    assert main(["render", str(plan), "--config", cfg]) == 0
    assert "chép 0 file" in capsys.readouterr().out
    assert not legacy.exists()
    assert sorted(p.name for p in sources.pool_dir(settings).iterdir()) == ["c0.mov", "c1.mov", "c2.mov"]


def test_render_stops_when_an_original_is_missing(fake_render, tmp_path, capsys):
    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    plan = _fake_plan_file(tmp_path)
    (tmp_path / "lib" / "Zermatt" / "z1.mov").unlink()
    assert main(["render", str(plan), "--config", cfg]) == 1
    assert "Không thấy 1 file gốc trên NAS" in capsys.readouterr().out
    assert fake_render["calls"] == []
    assert not (tmp_path / "output" / "_nguon-tam" / "dung-chung" / "c0.mov").exists()


def test_render_refuses_video_shortfall_unless_allowed(fake_render, tmp_path, capsys):
    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    plan = _fake_plan_file(tmp_path, shortfall=100.0)
    assert main(["render", str(plan), "--config", cfg]) == 2
    assert "thiếu" in capsys.readouterr().out
    assert fake_render["calls"] == []
    assert main(["render", str(plan), "--config", cfg, "--allow-short"]) == 0


def test_render_refuses_music_shortfall(fake_render, tmp_path, capsys):
    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    plan = _fake_plan_file(tmp_path, music_short=8.0)
    assert main(["render", str(plan), "--config", cfg, "--allow-short"]) == 2
    assert "thiếu" in capsys.readouterr().out
    assert "render" not in fake_render["calls"]


def test_render_color_selftest_failure_aborts(fake_render, tmp_path, capsys):
    from pianoflow.cli import main

    fake_render["deltas"] = [0.5, 3.5]
    cfg = _cfg(tmp_path)
    assert main(["render", str(_fake_plan_file(tmp_path)), "--config", cfg]) == 1
    assert "Sai lệch màu" in capsys.readouterr().out
    assert "render" not in fake_render["calls"]


def test_render_falls_back_to_cuda_cpu_when_vulkan_colour_is_off(fake_render, tmp_path, capsys,
                                                                 monkeypatch):
    from pianoflow import render, verify
    from pianoflow.cli import main

    tested, used = [], []
    monkeypatch.setattr(verify, "color_selftest",
                        lambda ff, plan, root, lut, backend, work, **k:
                        tested.append(backend) or ([6.19] if backend == "vulkan" else [0.3]))
    faked = render.render_plan   # the fixture's fake

    def render_plan(ff, plan, root, lut, audio, out, work, backend, **k):
        used.append(backend)
        return faked(ff, plan, root, lut, audio, out, work, backend, **k)

    monkeypatch.setattr(render, "render_plan", render_plan)
    cfg = _cfg(tmp_path)
    assert main(["render", str(_fake_plan_file(tmp_path)), "--config", cfg]) == 0
    assert tested == ["vulkan", "cuda_cpu"] and used == ["cuda_cpu"]
    out = capsys.readouterr().out
    assert "CẢNH BÁO: Sai lệch màu" in out and "Chế độ dựng: CUDA + CPU" in out


def test_render_verify_exception_reports_not_ok(fake_render, tmp_path):
    from pianoflow.cli import main
    from pianoflow.verify import VerifyError

    fake_render["verify_exc"] = VerifyError("Quá thời gian chờ khi dò đoạn đen")
    cfg = _cfg(tmp_path)
    assert main(["render", str(_fake_plan_file(tmp_path)), "--config", cfg]) == 1
    rep = (tmp_path / "output" / "Phim" / "Phim_baocao.txt").read_text(encoding="utf-8")
    assert rep.startswith("KẾT QUẢ: KHÔNG ĐẠT")
    assert "Quá thời gian chờ" in rep
    assert (tmp_path / "output" / "Phim" / "_work").exists()  # kept for a re-run


def test_render_xml_failure_is_not_fatal(fake_render, tmp_path, capsys):
    from pianoflow.cli import main

    fake_render["xml_exc"] = ValueError("boom")
    cfg = _cfg(tmp_path)
    assert main(["render", str(_fake_plan_file(tmp_path)), "--config", cfg]) == 0
    assert "XML" in capsys.readouterr().out
    assert (tmp_path / "output" / "Phim" / "Phim_baocao.txt").is_file()


def test_render_ctrl_c_exits_130(fake_render, tmp_path, capsys):
    from pianoflow.cli import main

    fake_render["render_exc"] = KeyboardInterrupt()
    cfg = _cfg(tmp_path)
    assert main(["render", str(_fake_plan_file(tmp_path)), "--config", cfg]) == 130
    assert "tiếp tục" in capsys.readouterr().out


def test_render_audio_longer_than_video(fake_render, tmp_path):
    """The concat uses -shortest: audio shorter than the last video frame trims frames."""
    from fractions import Fraction as F

    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    plan_path = _fake_plan_file(tmp_path)
    total = json.loads(plan_path.read_text(encoding="utf-8"))["total_s"]
    assert main(["render", str(plan_path), "--config", cfg]) == 0
    video_end = round(total * F(30000, 1001)) / float(F(30000, 1001))
    assert fake_render["audio_dur"] >= max(total, video_end) + 0.25


def test_plan_rejects_name_unusable_as_folder(tmp_path, capsys):
    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    (tmp_path / "m").mkdir()
    rc = main(["plan", "--config", cfg, "--name", "A/B: video", "--topics", "Zermatt",
               "--music", str(tmp_path / "m"), "-o", str(tmp_path / "p.json")])
    assert rc == 1
    assert "Tên video" in capsys.readouterr().out


def test_render_cuda_cpu_fallback_warns_colour_matching_off(fake_render, tmp_path, capsys):
    from pianoflow.cli import main

    fake_render["backend"] = "cuda_cpu"
    cfg = _cfg(tmp_path)
    assert main(["render", str(_fake_plan_file(tmp_path)), "--config", cfg]) == 0
    out = capsys.readouterr().out
    assert "CẢNH BÁO" in out and "cân màu" in out


@pytest.mark.parametrize("gone", ["clone", "publish", "sync"])
def test_commands_of_the_server_days_are_gone(tmp_path, gone):
    from pianoflow import cli

    with pytest.raises(SystemExit) as e:
        cli.main([gone, "--config", _cfg(tmp_path)])
    assert e.value.code == 2


def test_render_notes_skipped_colour_selftest(fake_render, tmp_path, capsys):
    from pianoflow.cli import main

    fake_render["deltas"] = []
    cfg = _cfg(tmp_path)
    assert main(["render", str(_fake_plan_file(tmp_path)), "--config", cfg]) == 0
    assert "bỏ qua tự kiểm tra màu" in capsys.readouterr().out


def _plan_args(cfg, tmp_path, *extra):
    music = tmp_path / "m"
    music.mkdir(exist_ok=True)
    return ["plan", "--config", cfg, "--name", "Phim", "--topics", "Zermatt", "--music",
            str(music), "-o", str(tmp_path / "p.json"), *extra]


def test_plan_needs_no_history_folder(tmp_path, monkeypatch, capsys):
    from pianoflow import cli, music

    cfg = _cfg(tmp_path)
    _fake_catalog(tmp_path)
    shutil.rmtree(tmp_path / "shared")       # a machine that never rendered anything
    monkeypatch.setattr(music, "prepare_music",
                        lambda *a, **k: music.MusicPlan([], 0.0, 0.0))
    assert cli.main(_plan_args(cfg, tmp_path)) in (0, 2)
    assert (tmp_path / "p.json").exists() and "Lỗi" not in capsys.readouterr().out
    rc = cli.main(_plan_args(cfg, tmp_path, "--no-shared"))
    assert rc in (0, 2)
    out = capsys.readouterr().out
    assert "CẢNH BÁO" in out and "lịch sử" in out


def test_plan_of_a_folder_never_scanned_says_so(tmp_path, monkeypatch, capsys):
    from pianoflow import cli

    cfg = _cfg(tmp_path)
    _fake_catalog(tmp_path)
    args = _plan_args(cfg, tmp_path)
    args[args.index("--topics") + 1] = "Zermatt,Canada"
    assert cli.main(args) == 1
    out = capsys.readouterr().out
    assert "Chưa có clip nào của thư mục: Canada" in out and "Zermatt" in out


def test_score_only_the_given_folders_with_progress(tmp_path, monkeypatch, capsys):
    from dataclasses import replace

    from pianoflow import cli, techscore

    cfg = _cfg(tmp_path)
    _fake_catalog(tmp_path, n=3)
    cat = Catalog(tmp_path / "cache" / "pf.db")
    rows = cat.all()
    for r in rows:
        cat.upsert(replace(r, tech_score=None))
    cat.upsert(replace(rows[0], clip_id="other", rel_path="Bali/x.mov", topic="Bali",
                       tech_score=None))
    cat.close()
    seen = []
    monkeypatch.setattr(techscore, "sample_frames", lambda ff, path, d, *a, **k: seen.append(path)
                        or (_ for _ in ()).throw(RuntimeError("stop")))
    assert cli.main(["score", "--only", rows[0].topic, "--config", cfg]) == 1
    out = capsys.readouterr().out
    assert "Cần chấm điểm 3 clip" in out and len(seen) == 3
    assert all("Bali" not in str(p) for p in seen)
    assert "[  0%] Đang chấm điểm clip 1/3" in out and "[ 66%] Đang chấm điểm clip 3/3" in out


def test_render_usage_write_failure_is_not_fatal(fake_render, tmp_path, monkeypatch, capsys):
    from pianoflow.cli import main
    from pianoflow.shared import SharedStore

    def boom(self, *a, **k):
        raise OSError("mất kết nối")

    monkeypatch.setattr(SharedStore, "add_usage", boom)
    cfg = _cfg(tmp_path)
    assert main(["render", str(_fake_plan_file(tmp_path)), "--config", cfg]) == 0
    out = capsys.readouterr().out
    assert "Cảnh báo" in out and "lịch sử dùng clip" in out
    assert not (tmp_path / "output" / "Phim" / "_work").exists()


def test_score_reads_every_unscored_clip_from_its_original(tmp_path, monkeypatch, capsys):
    from dataclasses import replace

    from pianoflow import cli, techscore

    cfg = _cfg(tmp_path)
    _fake_catalog(tmp_path, n=3)
    cat = Catalog(tmp_path / "cache" / "pf.db")
    for r in cat.all():
        cat.upsert(replace(r, tech_score=None, clone_rel=None))
    cat.close()
    seen = []
    monkeypatch.setattr(techscore, "sample_frames", lambda ff, path, d, *a, **k: seen.append(path)
                        or (_ for _ in ()).throw(RuntimeError("stop")))
    assert cli.main(["score", "--config", cfg]) == 1      # nothing could be scored
    out = capsys.readouterr().out
    assert "Cần chấm điểm 3 clip" in out and "Không chấm được clip nào" in out
    assert len(seen) == 3 and all("clones" not in str(p) for p in seen)


def _plan_with_name(tmp_path, name):
    p = _fake_plan_file(tmp_path)
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["request"]["name"] = name
    p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return p


@pytest.mark.parametrize("name", ["../../thoát", "CON", "a/b", "x."])
def test_render_rejects_unsafe_name_from_plan(fake_render, tmp_path, capsys, name):
    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    assert main(["render", str(_plan_with_name(tmp_path, name)), "--config", cfg]) == 1
    assert "Tên video" in capsys.readouterr().out
    assert fake_render["calls"] == []


def test_render_refuses_to_overwrite_passed_video(fake_render, tmp_path, capsys):
    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    plan = _fake_plan_file(tmp_path)
    assert main(["render", str(plan), "--config", cfg]) == 0
    fake_render["calls"].clear()
    assert main(["render", str(plan), "--config", cfg]) == 1
    assert "--overwrite" in capsys.readouterr().out
    assert fake_render["calls"] == []
    assert main(["render", str(plan), "--config", cfg, "--overwrite"]) == 0
    assert "render" in fake_render["calls"]


def test_render_reruns_when_previous_report_failed(fake_render, tmp_path):
    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    plan = _fake_plan_file(tmp_path)
    fake_render["ok"] = False
    assert main(["render", str(plan), "--config", cfg]) == 1
    fake_render["ok"] = True
    assert main(["render", str(plan), "--config", cfg]) == 0


def test_plan_rejects_reserved_device_name(tmp_path, capsys):
    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    (tmp_path / "m").mkdir()
    rc = main(["plan", "--config", cfg, "--name", "nul.mp4", "--topics", "Zermatt",
               "--music", str(tmp_path / "m"), "-o", str(tmp_path / "p.json")])
    assert rc == 1 and "Tên video" in capsys.readouterr().out


def test_plan_reports_low_resolution_exclusions(tmp_path, monkeypatch, capsys):
    from dataclasses import replace

    from pianoflow import cli, music

    cfg = _cfg(tmp_path)
    _fake_catalog(tmp_path, n=4)
    cat = Catalog(tmp_path / "cache" / "pf.db")
    r = cat.get("c0")
    cat.upsert(replace(r, width=1920, height=1080))
    cat.close()
    monkeypatch.setattr(music, "prepare_music", lambda *a, **k: music.MusicPlan([], 0.0, 0.0))
    cli.main(_plan_args(cfg, tmp_path))
    out = capsys.readouterr().out
    assert "Loại 1 clip có độ phân giải dưới 3840×2160" in out
    ids = {it["clip_id"] for it in json.loads((tmp_path / "p.json").read_text("utf-8"))["items"]}
    assert "c0" not in ids


def test_render_prints_stage_lines_in_order(fake_render, tmp_path, capsys):
    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    assert main(["render", str(_fake_plan_file(tmp_path)), "--config", cfg]) == 0
    out = capsys.readouterr().out
    stages = ["Đang tự kiểm tra màu", "Đang dựng nhạc nền", "Đang dựng video",
              "Đang kiểm tra thành phẩm", "Đang dựng bản tham chiếu VMAF", "Đang ghi báo cáo",
              "Đang xuất file XML"]
    pos = [out.index(s) for s in stages]
    assert pos == sorted(pos)


def test_render_reuses_music_bed_on_resume(fake_render, tmp_path, monkeypatch, capsys):
    from pianoflow import music
    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    plan = _fake_plan_file(tmp_path)
    monkeypatch.setattr(music, "_audio_duration", lambda ff, p: fake_render["audio_dur"])
    fake_render["ok"] = False  # keep _work for the re-run
    assert main(["render", str(plan), "--config", cfg]) == 1
    assert fake_render["calls"].count("audio") == 1
    assert main(["render", str(plan), "--config", cfg]) == 1
    assert fake_render["calls"].count("audio") == 1  # reused
    assert "Dùng lại nhạc nền" in capsys.readouterr().out
    # a changed music plan invalidates the cached bed
    doc = json.loads(plan.read_text(encoding="utf-8"))
    doc["music"]["tracks"][0]["lufs"] = -18.0
    plan.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    assert main(["render", str(plan), "--config", cfg]) == 1
    assert fake_render["calls"].count("audio") == 2


def test_render_rebuilds_music_bed_with_wrong_duration(fake_render, tmp_path, monkeypatch):
    from pianoflow import music
    from pianoflow.cli import main

    cfg = _cfg(tmp_path)
    plan = _fake_plan_file(tmp_path)
    monkeypatch.setattr(music, "_audio_duration", lambda ff, p: 3.0)  # truncated file
    fake_render["ok"] = False
    assert main(["render", str(plan), "--config", cfg]) == 1
    assert main(["render", str(plan), "--config", cfg]) == 1
    assert fake_render["calls"].count("audio") == 2


def test_unexpected_exception_is_reported_in_vietnamese_with_log(tmp_path, monkeypatch, capsys):
    from pianoflow import cli

    cfg = _cfg(tmp_path)

    def boom(args):
        raise ZeroDivisionError("chia cho 0")

    monkeypatch.setattr(cli, "cmd_scan", boom)
    assert cli.main(["scan", "--config", cfg]) == 1
    cap = capsys.readouterr()
    assert "Lỗi không mong muốn: ZeroDivisionError: chia cho 0" in cap.out
    assert "Traceback" not in cap.out and "Traceback" not in cap.err
    logs = list((tmp_path / "output").glob("pianoflow_loi_*.log"))
    assert len(logs) == 1 and str(logs[0]) in cap.out
    assert "ZeroDivisionError" in logs[0].read_text(encoding="utf-8")


def test_unexpected_exception_log_falls_back_to_cwd(tmp_path, monkeypatch, capsys):
    from pianoflow import cli

    monkeypatch.chdir(tmp_path)

    def boom(args):
        raise KeyError("x")

    monkeypatch.setattr(cli, "cmd_scan", boom)
    assert cli.main(["scan", "--config", str(tmp_path / "khong_co.toml")]) == 1
    assert list(tmp_path.glob("pianoflow_loi_*.log"))
    assert "Lỗi không mong muốn: KeyError" in capsys.readouterr().out


def test_cmd_render_no_usage_for_engine_dryrun(fake_render, tmp_path):
    import argparse

    from pianoflow import cli
    from pianoflow.shared import SharedStore

    cfg = _cfg(tmp_path)
    timings = {}
    args = argparse.Namespace(config=cfg, plan=str(_fake_plan_file(tmp_path)), backend="auto",
                              allow_short=False, overwrite=False, no_usage=True)
    assert cli.cmd_render(args, timings) == 0
    assert SharedStore(tmp_path / "shared", "x").last_used() == {}
    assert "Tổng" in timings and "Xuất XML" in timings


def test_plan_says_how_many_rounds(tmp_path, monkeypatch, capsys):
    from pianoflow import cli, music

    cfg = _cfg(tmp_path)
    _fake_catalog(tmp_path, n=4)
    monkeypatch.setattr(music, "prepare_music", lambda *a, **k: music.MusicPlan([], 0.0, 0.0))
    cli.main(_plan_args(cfg, tmp_path, "--duration", "0:10:00"))
    out = capsys.readouterr().out
    doc = json.loads((tmp_path / "p.json").read_text("utf-8"))
    assert len(doc["rounds"]) >= 2 and doc["shortfall_s"] == 0
    assert f"phần đẹp {doc['beauty_count']} clip, {len(doc['rounds'])} lượt trộn" in out
    assert "footage thiếu" not in out


def test_score_stores_scores_and_warns_about_clips_it_could_not_read(tmp_path, monkeypatch, capsys):
    # review 3 and 16: scores are saved for the chosen folder only; failures are told
    from dataclasses import replace

    from pianoflow import cli, techscore

    cfg = _cfg(tmp_path)
    _fake_catalog(tmp_path, n=3)
    cat = Catalog(tmp_path / "cache" / "pf.db")
    rows = cat.all()
    for r in rows:
        cat.upsert(replace(r, tech_score=None))
    cat.upsert(replace(rows[0], clip_id="other", rel_path="Bali/x.mov", topic="Bali",
                       tech_score=None))
    cat.close()
    bad = Path(rows[0].rel_path).name

    def frames(ff, path, d, *a, **k):
        if Path(path).name == bad:
            raise RuntimeError("mất mạng")
        return "frames"

    monkeypatch.setattr(techscore, "sample_frames", frames)
    monkeypatch.setattr(techscore, "measure", lambda f: techscore.TechMetrics(
        sharpness=60.0, noise=1.0, mean_luma=0.5, dark_clip=0.0, bright_clip=0.0, shake=0.0,
        black_ratio=0.0, mean_u=0.5, mean_v=0.5))
    assert cli.main(["score", "--only", rows[0].topic, "--config", cfg]) == 0
    out = capsys.readouterr().out
    assert "Xong chấm điểm: 2/3 clip" in out
    assert "CẢNH BÁO: không chấm được 1/3 clip" in out
    cat = Catalog(tmp_path / "cache" / "pf.db")
    scored = {r.clip_id for r in cat.all() if r.tech_score is not None}
    cat.close()
    assert scored == {r.clip_id for r in rows[1:]}        # Bali and the unreadable clip: none
    # nothing left to do: no error, no warning
    assert cli.main(["score", "--only", "Bali", "--config", cfg]) in (0, 1)
    assert cli.main(["score", "--only", "Khong co", "--config", cfg]) == 0
    assert "CẢNH BÁO" not in capsys.readouterr().out.split("Cần chấm điểm 0 clip")[-1]


def test_plan_without_a_beauty_part(tmp_path, monkeypatch, capsys):
    from pianoflow import cli, music

    cfg = _cfg(tmp_path)
    _fake_catalog(tmp_path)
    monkeypatch.setattr(music, "prepare_music", lambda *a, **k: music.MusicPlan([], 0.0, 0.0))
    assert cli.main(_plan_args(cfg, tmp_path, "--duration", "0:02:00", "--no-beauty")) in (0, 2)
    doc = json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))
    assert doc["request"]["beauty"] is False and doc["beauty_count"] == 0
    assert doc["beauty_source"] == "none" and doc["rounds"][0] == 0
    assert "không có phần đẹp" in capsys.readouterr().out
    # without the switch: version 1, as before
    assert cli.main(_plan_args(cfg, tmp_path, "--duration", "0:02:00")) in (0, 2)
    doc = json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))
    assert doc["request"]["beauty"] is True and doc["beauty_count"] >= 1
