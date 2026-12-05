"""Video name validation shared by `plan` and `render` (ruling R21).

The name becomes a folder and file names under output_root, so it must be a single,
portable Windows path component.
"""
from __future__ import annotations

import re

_BAD_CHARS = set('<>:"/|?*') | {"\\"}
_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?$", re.IGNORECASE)


def validate_video_name(name: str) -> str:
    """Return name unchanged when usable as a folder/file name, else raise ValueError
    with a Vietnamese message."""
    def bad(why: str) -> ValueError:
        return ValueError(f"Tên video không dùng được làm tên thư mục: {name!r} ({why}).")

    if not isinstance(name, str) or not name.strip():
        raise bad("tên trống")
    if set(name) & _BAD_CHARS:
        raise bad('không được chứa < > : " / \\ | ? *')
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise bad("không được chứa ký tự điều khiển")
    if ".." in name:
        raise bad("không được chứa '..'")
    if name.endswith((".", " ")):
        raise bad("không được kết thúc bằng dấu chấm hoặc dấu cách")
    if _RESERVED.match(name):
        raise bad("trùng tên thiết bị dành riêng của Windows như CON, PRN, AUX, NUL, COM1, LPT1")
    return name
