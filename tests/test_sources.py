from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

from pianoflow import sources
from pianoflow.planner import PlanItem
from pianoflow.sources import nas_path

SERVER = Path("Y:/4K Piano")
LOCAL = Path("W:/4K Piano")


def _item(clip_id: str, rel: str) -> PlanItem:
    return PlanItem(clip_id=clip_id, rel_path=rel, clone_rel="", src_in=0.5, src_out=5.5,
                    src_fps=Fraction(25), score=1.0, topic="T", norm_brightness=0.0,
                    norm_temperature_k=0.0)


def test_nas_path_follows_the_folder_this_machine_sees():
    assert nas_path("Bavaria/a.mp4", SERVER, LOCAL) == Path("W:/4K Piano/Bavaria/a.mp4")
    # a clip of a sub-store carries the server's full path
    assert nas_path("Y:/4K Piano/Alps/Alps/b.mov", SERVER, LOCAL) == Path("W:/4K Piano/Alps/Alps/b.mov")
    # the outer folder of that name is the library, not an inner one
    assert nas_path("Y:/4K Piano/4K Piano/c.mov", SERVER, LOCAL) == Path("W:/4K Piano/4K Piano/c.mov")
    assert nas_path("Y:/4k piano/Alps/b.mov", SERVER, LOCAL) == Path("W:/4K Piano/Alps/b.mov")


def test_nas_path_without_a_matching_folder():
    assert nas_path("Y:/Khac/b.mov", SERVER, LOCAL) == Path("Y:/Khac/b.mov")
    assert nas_path("a.mp4", Path("Y:/Lib"), Path("W:/Kho")) == Path("W:/Kho/a.mp4")
    assert nas_path("a.mp4", Path("Y:/Lib"), None) == Path("Y:/Lib/a.mp4")
    assert nas_path("", SERVER, LOCAL) == LOCAL


def test_local_name_is_short_and_keeps_the_file_type():
    assert sources.local_name(_item("ab12", "T/Clip A.MOV")) == "ab12.mov"
    assert sources.local_name(_item("cd34", "Y:/4K Piano/Alps/x.y.mp4")) == "cd34.mp4"


def test_cache_dir_default_and_setting(tmp_path):
    s = SimpleNamespace(source_cache=None, output_root=tmp_path / "out")
    assert sources.cache_dir(s, "Video 1") == tmp_path / "out" / "_nguon-tam" / "Video 1"
    s.source_cache = tmp_path / "ssd"
    assert sources.cache_dir(s, "Video 1") == tmp_path / "ssd" / "Video 1"


def test_resolver_uses_the_server_note_and_the_local_folder(tmp_path):
    shared = tmp_path / "shared"
    (shared / "danh-muc").mkdir(parents=True)
    (shared / "danh-muc" / "thu-vien.txt").write_text("Y:\\4K Piano", encoding="utf-8")
    s = SimpleNamespace(shared_dir=shared, library_root=LOCAL)
    path_of = sources.resolver(s)
    assert path_of("Bavaria/a.mp4") == Path("W:/4K Piano/Bavaria/a.mp4")
    assert sources.footage_root(s) == LOCAL


def test_nas_path_maps_the_server_folder_onto_a_differently_named_local_folder():
    # review I1: the local folder need not carry the server folder's name
    assert nas_path("Y:/4K Piano/Bavaria/b.mov", SERVER, Path("W:/Footage")) == Path("W:/Footage/Bavaria/b.mov")
    assert nas_path("Bavaria/b.mov", SERVER, Path("W:/Footage")) == Path("W:/Footage/Bavaria/b.mov")
    assert nas_path("Y:/4K Piano/Alps/b.mov", SERVER, Path("W:/")) == Path("W:/Alps/b.mov")
    # a topic folder named like the local folder is not the library
    assert nas_path("Piano/a.mov", Path("Y:/Footage"), Path("W:/Piano")) == Path("W:/Piano/Piano/a.mov")
    # the local folder is the parent of what the server scanned
    england = Path("Y:/4K Piano/England")
    assert nas_path("c.mp4", england, LOCAL) == Path("W:/4K Piano/England/c.mp4")
    assert nas_path("Y:/4K Piano/Alps/x.mov", england, LOCAL) == Path("W:/4K Piano/Alps/x.mov")


def test_remove_cache_deletes_only_the_copies_of_this_video(tmp_path):
    # review C2: the folder may be one the editor pointed at by mistake
    s = SimpleNamespace(source_cache=tmp_path / "ssd", output_root=tmp_path / "out")
    d = tmp_path / "ssd" / "Video 1"
    (d / "keep").mkdir(parents=True)
    for name in ("ab12.mov", "cd34.mp4.part", "Video 1.mp4", "keep/x.mov"):
        (d / name).write_bytes(b"x")
    items = [_item("ab12", "T/a.MOV"), _item("cd34", "T/b.mp4")]
    sources.remove_cache(s, "Video 1", items)
    assert sorted(p.name for p in d.iterdir()) == ["Video 1.mp4", "keep"]
    assert (d / "keep" / "x.mov").is_file()
    (d / "Video 1.mp4").unlink()
    (d / "keep" / "x.mov").unlink()
    (d / "keep").rmdir()
    (d / "ab12.mov").write_bytes(b"x")
    sources.remove_cache(s, "Video 1", items)
    assert not d.exists() and (tmp_path / "ssd").is_dir()
    sources.remove_cache(s, "", items)      # no name: nothing happens
    assert (tmp_path / "ssd").is_dir()
