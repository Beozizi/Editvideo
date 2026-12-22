from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

from pianoflow import sources
from pianoflow.planner import PlanItem

LOCAL = Path("W:/4K Piano")


def _item(clip_id: str, rel: str) -> PlanItem:
    return PlanItem(clip_id=clip_id, rel_path=rel, clone_rel="", src_in=0.5, src_out=5.5,
                    src_fps=Fraction(25), score=1.0, topic="T", norm_brightness=0.0,
                    norm_temperature_k=0.0)


def test_resolver_joins_the_footage_folder_of_this_machine():
    s = SimpleNamespace(library_root=LOCAL)
    path_of = sources.resolver(s)
    assert path_of("Bavaria/a.mp4") == Path("W:/4K Piano/Bavaria/a.mp4")
    assert path_of("") == LOCAL and sources.footage_root(s) == LOCAL
    assert not hasattr(sources, "nas_path")       # no mapping from a server's path


def test_local_name_is_short_and_keeps_the_file_type():
    assert sources.local_name(_item("ab12", "T/Clip A.MOV")) == "ab12.mov"
    assert sources.local_name(_item("cd34", "Y:/4K Piano/Alps/x.y.mp4")) == "cd34.mp4"


def test_pool_dir_is_shared_by_every_video(tmp_path):
    s = SimpleNamespace(source_cache=None, output_root=tmp_path / "out")
    assert sources.pool_dir(s) == tmp_path / "out" / "_nguon-tam" / "dung-chung"
    assert sources.legacy_dir(s, "Video 1") == tmp_path / "out" / "_nguon-tam" / "Video 1"
    s.source_cache = tmp_path / "ssd"
    assert sources.pool_dir(s) == tmp_path / "ssd" / "dung-chung"
    assert sources.legacy_dir(s, "Video 1") == tmp_path / "ssd" / "Video 1"
    for bad in ("", "dung-chung", "../x", "a/b"):
        assert sources.legacy_dir(s, bad) is None
    assert not hasattr(sources, "cache_dir") and not hasattr(sources, "remove_cache")




