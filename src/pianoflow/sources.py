"""Where the picture of a clip is: on the NAS as this machine sees it, and in the local copy.

A video is rendered from the original files. The server writes clip paths the way it sees
the NAS (``Y:/4K Piano/...``); a render machine may see the same share under another drive
or folder, so its own footage folder replaces the head of every path. Before a render the
originals are copied into a folder of this machine, one short file name per clip.
"""
from __future__ import annotations

import shutil
from pathlib import Path, PurePath
from typing import Callable

from .catalogsync import source_root

CACHE_SUBDIR = "_nguon-tam"


def nas_path(rel_path: str, server_root: Path, local_root: Path | None) -> Path:
    """Path of an original as this machine reads it.

    rel_path is relative to server_root, or the server's full path (clip of a sub-store).
    When the name of local_root is a folder of that path, everything up to the first such
    folder is replaced by local_root; a relative path with no such folder is taken below
    local_root; any other path is left as it is."""
    full = Path(server_root) / rel_path
    if local_root is None:
        return full
    local_root = Path(local_root)
    name = local_root.name.lower()
    folders = full.parts if not rel_path else full.parts[:-1]
    if name:
        for i, part in enumerate(folders):
            if part.lower() == name:
                return local_root.joinpath(*full.parts[i + 1:])
    if not PurePath(rel_path).is_absolute():
        return local_root / rel_path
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


def remove_cache(settings, name: str) -> None:
    """Delete the local copies of one video (after it passed). Only that video's folder,
    directly below the cache folder, is ever removed."""
    d = cache_dir(settings, name)
    if not name or d.name != name or not d.is_dir():
        return
    shutil.rmtree(d, ignore_errors=True)
