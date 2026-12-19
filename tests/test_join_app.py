import subprocess
import time
from pathlib import Path

import pytest

from pianoflow import join
from pianoflow.app.core import UserError
from pianoflow.app.join_app import JoinApp


@pytest.fixture
def app(ff, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PIANOFLOW_HOME", str(home))
    monkeypatch.setenv("PIANOFLOW_FFMPEG_DIR", str(ff.ffmpeg.parent))
    monkeypatch.setenv("PIANOFLOW_JOIN_BACKEND", "cpu")   # the tests must not need a GPU
    return JoinApp()


def _wait(app):
    for _ in range(600):
        if not app.job.snapshot()["running"]:
            return app.job.snapshot()
        time.sleep(0.05)
    raise AssertionError("the join did not end")


def _sound(ff, path: Path, seconds: float) -> Path:
    subprocess.run([str(ff.ffmpeg), "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"smptebars=s=320x180:r=25:d={seconds}", "-f", "lavfi", "-i",
                    f"sine=frequency=500:sample_rate=44100:duration={seconds}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(path)], check=True)
    return path


def test_check_says_what_happens_to_every_video_then_start_joins(app, ff, make_clip, tmp_path):
    a, b = make_clip("phan-dep", 2), make_clip("phan-chinh", 4)
    c = _sound(ff, tmp_path / "khac.mp4", 2)
    out = tmp_path / "ra" / "ghep"
    out.parent.mkdir()
    got = app.post("check", {"files": [str(a), str(b), str(c)]})
    assert [r["name"] for r in got["rows"]] == ["phan-dep.mp4", "phan-chinh.mp4", "khac.mp4"]
    assert all(r["action"] and r["why"] for r in got["rows"])      # nothing fits yet
    assert got["target"].startswith("640×360") and abs(got["total_s"] - 8) < 0.3
    assert got["encode_s"] > 0 and got["out_gb"] >= 0 and got["backend"]

    assert app.post("start", {"files": [str(a), str(b), str(c)], "out": str(out)}) == {}
    snap = _wait(app)
    assert snap["result"] == "ok", snap
    made = out.with_suffix(".mp4")                                  # ".mp4" is added
    assert abs(join.probe(ff, made).duration - 8) < 0.4 and "ghep.mp4" in snap["message"]
    assert any("phan-dep.mp4" in ln for ln in snap["log"])
    assert app.state()["form"]["out"].endswith("ghep.mp4") and app.state()["last_out"]
    # the same name again: asked first, nothing is started
    assert app.post("start", {"files": [str(a), str(b)], "out": str(made)}) == {"exists": True}
    assert app.job.snapshot()["running"] is False
    # the joined file is now in the tool's format: it is kept as it is
    got = app.post("check", {"files": [str(made), str(c)]})
    assert (got["rows"][0]["action"], got["rows"][0]["why"]) == ("Giữ nguyên", "")


def test_what_cannot_be_joined_is_refused_in_plain_words(app, make_clip, tmp_path):
    a = make_clip("a", 2)
    for files, out, expect in [
            ([str(a)], str(tmp_path / "o.mp4"), "ít nhất hai"),
            ([str(a), str(tmp_path / "missing.mp4")], str(tmp_path / "o.mp4"), "Không mở được"),
            ([str(a), str(a)], "", "Chưa chọn nơi lưu"),
            ([str(a), str(a)], str(tmp_path / "nope" / "o.mp4"), "Thư mục lưu không tồn tại"),
            ([str(a), str(a)], str(a), "trùng với một video nguồn")]:
        with pytest.raises(UserError, match=expect):
            app.post("start", {"files": files, "out": out})
    assert app.job.snapshot()["running"] is False
