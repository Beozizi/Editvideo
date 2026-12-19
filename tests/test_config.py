import socket
from pathlib import Path

from pianoflow.config import Settings, Weights, load_settings


def test_load_settings_resolves_relative_paths_and_defaults(tmp_path):
    toml = tmp_path / "config.toml"
    toml.write_text(
        'ffmpeg_dir = "ff"\n'
        'library_root = "D:/lib"\n'
        'clone_root = "clones"\n'
        'shared_dir = "shared"\n'
        'cache_db = "cache.db"\n'
        'output_root = "out"\n'
        "nas_read_limit_mbps = 60\n",
        encoding="utf-8",
    )
    s = load_settings(toml)
    assert isinstance(s, Settings)
    # keys of the server days are ignored: nothing of this machine points at a server
    assert not hasattr(s, "clone_root") and not hasattr(s, "shared_dir")
    assert s.history_dir == tmp_path / "lich-su"
    assert s.ffmpeg_dir == tmp_path / "ff"
    assert s.library_root == Path("D:/lib")
    assert s.machine_name == socket.gethostname()
    assert s.weights == Weights()
    assert s.weights.min_tech_score == 40.0
    assert s.source_cache is None
    toml.write_text(toml.read_text(encoding="utf-8") + 'source_cache = "E:/nguon"\n',
                    encoding="utf-8")
    assert load_settings(toml).source_cache == Path("E:/nguon")
    toml.write_text(toml.read_text(encoding="utf-8") + 'history_dir = "ls"\n', encoding="utf-8")
    assert load_settings(toml).history_dir == tmp_path / "ls"


def test_weights_override(tmp_path):
    toml = tmp_path / "c.toml"
    toml.write_text(
        'ffmpeg_dir="a"\nlibrary_root="b"\nclone_root="c"\nshared_dir="d"\n'
        'cache_db="e"\noutput_root="f"\nmachine_name="M1"\nnas_read_limit_mbps=30\n'
        "[weights]\nmin_tech_score = 55.0\n",
        encoding="utf-8",
    )
    s = load_settings(toml)
    assert s.machine_name == "M1"
    assert s.weights.min_tech_score == 55.0
    assert s.weights.tech == 1.0


def test_make_clip_fixture(make_clip, ffprobe_json):
    p = make_clip("c1", 1.0)
    st = ffprobe_json(p)["streams"][0]
    assert st["codec_name"] == "hevc"
    assert st["pix_fmt"] == "yuv420p10le"
    assert (st["width"], st["height"]) == (640, 360)


def test_make_clip_black(make_clip, ffprobe_json):
    p = make_clip("b1", 1.0, pattern="black")
    assert ffprobe_json(p)["streams"][0]["codec_name"] == "hevc"


def test_make_tone_fixture(make_tone, ffprobe_json):
    p = make_tone("t1", 1.5)
    d = ffprobe_json(p)
    assert d["streams"][0]["codec_type"] == "audio"
    assert abs(float(d["format"]["duration"]) - 1.5) < 0.3


def test_example_config_loads_and_has_no_server_keys():
    example = Path(__file__).parent.parent / "config.example.toml"
    text = example.read_text(encoding="utf-8")
    for old in ("clone_root", "shared_dir", "nas_read_limit_mbps"):
        assert old not in text
    s = load_settings(example)
    assert s.history_dir == example.parent / "cache" / "lich-su"


def test_example_config_and_gitignore_wording():
    root = Path(__file__).parent.parent
    text = (root / "config.example.toml").read_text(encoding="utf-8")
    assert "lịch sử dùng clip" in text and ".jsonl" in text
    assert "hàng đợi" not in text
    assert "fps trùng fps của video" in text
    ignored = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    for line in ("config.toml", "cache/", "output/", "clones/", "shared/"):
        assert line in ignored
