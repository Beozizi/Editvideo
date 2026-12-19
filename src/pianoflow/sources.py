"""Where the picture of a clip is: on the NAS, and in the local copy on this machine.

A video is rendered from the original files. The catalog of this machine holds clip paths
relative to its footage folder. Before a render the originals are copied into a folder of
this machine, one short file name per clip.
"""
from __future__ import annotations

from pathlib import Path, PurePath
from typing import Callable

CACHE_SUBDIR = "_nguon-tam"
PART_SUFFIX = ".part"


def resolver(settings) -> Callable[[str], Path]:
    """rel_path of the catalog -> path of the original as this machine reads it."""
    root = Path(settings.library_root)
    return lambda rel_path: root / rel_path


def footage_root(settings) -> Path:
    """The footage folder of this machine."""
    return Path(settings.library_root)


def local_name(item) -> str:
    """File name of a clip's copy on this machine (short: long paths break ffmpeg lists)."""
    return f"{item.clip_id}{PurePath(item.rel_path.replace('\\', '/')).suffix.lower()}"


def cache_dir(settings, name: str) -> Path:
    """Folder holding the local copies of one video's originals."""
    root = settings.source_cache or Path(settings.output_root) / CACHE_SUBDIR
    return Path(root) / name


def remove_cache(settings, name: str, items) -> None:
    """Delete the local copies of one video (after it passed).

    Only the files this tool put there are removed: the copy of each clip of the timeline
    and unfinished ``.part`` files, directly inside that video's folder. The folder itself
    goes only when that leaves it empty, so a folder the editor pointed the setting at by
    mistake (the output folder, a project folder) keeps everything else it holds."""
    d = cache_dir(settings, name)
    if not name or d.name != name or not d.is_dir():
        return
    own = {local_name(it) for it in items}
    own |= {n + PART_SUFFIX for n in own}
    for n in own:
        f = d / n
        try:
            if f.is_file():
                f.unlink()
        except OSError:
            pass
    try:
        d.rmdir()   # refuses a folder that still holds anything
    except OSError:
        pass
