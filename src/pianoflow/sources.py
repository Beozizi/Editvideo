"""Where the picture of a clip is: on the NAS, and in the local copy on this machine.

A video is rendered from the original files. The catalog of this machine holds clip paths
relative to its footage folder. Before a render the originals are copied into one shared
folder of this machine (the pool), one short file name per clip, and kept there: the next
video that uses the same clips does not transfer them again. The pool only shrinks when the
drive needs the room (fetch evicts the copies used longest ago).
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Callable

CACHE_SUBDIR = "_nguon-tam"
POOL_SUBDIR = "dung-chung"   # the shared pool below the cache root
PART_SUFFIX = ".part"

# "|" cannot occur in a Windows filename. Untagged records remain bound to
# the original library, even when it is removed or moved down in the list.
_TAG = "@hm|"
_SEP = " | "


def library_key(root: Path) -> str:
    # Do not resolve here: a mapped drive's UNC path may be unavailable while
    # offline. A saved timeline must keep its identity across restarts.
    normalized = os.path.normcase(os.path.normpath(str(root)))
    return hashlib.sha256(normalized.encode("utf8")).hexdigest()[:24]


def _split(rel_path: str) -> tuple[str, str]:
    rel = rel_path.replace("\\", "/")
    if not rel.startswith(_TAG):
        return "", rel
    key, sep, rest = rel[len(_TAG):].partition("/")
    if not key or not sep or not rest:
        raise ValueError("Thông tin nguồn footage không hợp lệ.")
    return key, rest


@dataclass(frozen=True)
class Library:
    root: Path
    key: str = ""

    def rel(self, relative: str) -> str:
        return f"{_TAG}{self.key}/{relative}" if self.key else relative

    def owns(self, rel_path: str) -> bool:
        return _split(rel_path)[0] == self.key

    def topic(self, raw: str) -> str:
        return f"{raw}{_SEP}{self.root}" if self.key else raw

    def raw_topic(self, topic: str) -> str | None:
        raw, sep, path = topic.partition(_SEP)
        if not self.key:
            return None if sep else topic
        return raw if sep and path == str(self.root) else None


def libraries(settings) -> tuple[Library, ...]:
    roots = getattr(settings, "library_roots", ()) or (settings.library_root,)
    original = getattr(settings, "legacy_library_key", "") or library_key(roots[0])
    return tuple(Library(Path(root), "" if key == original else key)
                 for root in roots for key in (library_key(root),))


def active_clips(settings, clips) -> list:
    keys = {lib.key for lib in libraries(settings)}
    return [rec for rec in clips if _split(rec.rel_path)[0] in keys]


def receipt_path(dst: Path) -> Path:
    """Keep a project's source folder limited to actual footage, even between retries."""
    folder = os.path.normcase(dst.parent.name)
    key = hashlib.sha256(os.fsencode(folder)).hexdigest()[:24]
    return dst.parent.parent / f".hm-fetch-v1-{key}" / (dst.name + ".json")


def resolver(settings) -> Callable[[str], Path]:
    """rel_path of the catalog -> path of the original as this machine reads it."""
    roots = {lib.key: lib.root for lib in libraries(settings)}

    def locate(rel_path: str) -> Path:
        key, relative = _split(rel_path)
        if key not in roots:
            raise ValueError(f"Nguồn footage của “{relative}” đã bị gỡ. "
                             "Hãy thêm lại đúng thư mục trong Cài đặt.")
        path = Path(relative)
        if path.anchor or ".." in path.parts or "|" in relative or ":" in relative:
            raise ValueError(f"Đường dẫn clip không hợp lệ: {relative}")
        return roots[key] / path
    return locate


def footage_root(settings) -> Path:
    """The footage folder of this machine."""
    return Path(settings.library_root)


def local_name(item) -> str:
    """File name of a clip's copy on this machine (short: long paths break ffmpeg lists)."""
    return f"{item.clip_id}{PurePath(item.rel_path.replace('\\', '/')).suffix.lower()}"


def cache_root(settings) -> Path:
    """The folder of the setting (or ``_nguon-tam`` below the output folder)."""
    return Path(settings.source_cache or Path(settings.output_root) / CACHE_SUBDIR)


def pool_dir(settings) -> Path:
    """Folder holding the local copies of the originals, shared by every video."""
    return cache_root(settings) / POOL_SUBDIR


def legacy_dir(settings, name: str) -> Path | None:
    """Where versions before 0.13.4 kept the copies of one video (None for an unsafe name)."""
    if not name or Path(name).name != name or name == POOL_SUBDIR:
        return None
    return cache_root(settings) / name
