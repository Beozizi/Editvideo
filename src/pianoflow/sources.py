"""Where the picture of a clip is: on the NAS as this machine sees it, and in the local copy.

A video is rendered from the original files. The server writes clip paths the way it sees
the NAS (``Y:/4K Piano/...``); a render machine may see the same share under another drive
or folder, so its own footage folder replaces the head of every path. Before a render the
originals are copied into a folder of this machine, one short file name per clip.
"""
from __future__ import annotations

from pathlib import Path, PurePath
from typing import Callable

from .catalogsync import source_root

CACHE_SUBDIR = "_nguon-tam"
PART_SUFFIX = ".part"


def _after_folder(parts: tuple[str, ...], folders: tuple[str, ...], name: str) -> tuple[str, ...] | None:
    """The parts after the first folder called ``name`` (case-insensitive), else None."""
    for i, part in enumerate(folders):
        if part.lower() == name:
            return parts[i + 1:]
    return None


def nas_path(rel_path: str, server_root: Path, local_root: Path | None) -> Path:
    """Path of an original as this machine reads it.

    rel_path is relative to server_root, or the server's full path (clip of a sub-store).
    local_root is the footage folder of this machine. It is taken to be, in this order:
    the folder of the same name on the server's path to its library (the same folder, or a
    parent of what the server scanned); else the server's library folder itself, whatever
    it is called here; else the folder of that name in the clip's own path (a sub-store
    scanned elsewhere). A path that fits none of these is left as it is."""
    server_root = Path(server_root)
    full = server_root / rel_path
    if local_root is None:
        return full
    local_root = Path(local_root)
    name = local_root.name.lower()
    folders = full.parts if not rel_path else full.parts[:-1]
    if name and any(p.lower() == name for p in server_root.parts):
        rest = _after_folder(full.parts, folders, name)
        if rest is not None:
            return local_root.joinpath(*rest)
        return full
    try:
        return local_root / full.relative_to(server_root)
    except ValueError:
        pass
    if name:
        rest = _after_folder(full.parts, folders, name)
        if rest is not None:
            return local_root.joinpath(*rest)
    return full


def resolver(settings) -> Callable[[str], Path]:
    """rel_path -> NAS path on this machine, for the current settings."""
    server = source_root(settings.shared_dir, settings.library_root)
    local = settings.library_root
    return lambda rel_path: nas_path(rel_path, server, local)


def footage_root(settings) -> Path:
    """The library folder as this machine sees it."""
    return resolver(settings)("")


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
