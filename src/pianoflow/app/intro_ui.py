"""Native file selection and short-lived, read-only preview URLs on loopback."""
from __future__ import annotations

import functools
import os
import threading
from pathlib import Path

from .. import intro
from .core import UserError, norm_path, pick_path


@functools.lru_cache(maxsize=1)
def installed_fonts() -> list[str]:
    """Use GDI family names, not filenames or a list of a particular PC's fonts."""
    import ctypes as ct
    from ctypes import wintypes as win
    names = set()
    if os.name == "nt":
        class LogFont(ct.Structure):
            _fields_ = [("metrics", win.LONG * 5), ("flags", win.BYTE * 8),
                        ("face", win.WCHAR * 32)]

        enum_proc = ct.WINFUNCTYPE(ct.c_int, ct.POINTER(LogFont), ct.c_void_p, win.DWORD, win.LPARAM)

        @enum_proc
        def add(font, metrics, flags, arg):
            family = font.contents.face.strip()
            if family and not family.startswith("@") and flags & 4:  # TRUETYPE_FONTTYPE
                names.add(family)
            return 1

        u, g = ct.windll.user32, ct.windll.gdi32
        u.GetDC.argtypes, u.GetDC.restype = [win.HWND], win.HDC
        u.ReleaseDC.argtypes = [win.HWND, win.HDC]
        g.EnumFontFamiliesExW.argtypes = [win.HDC, ct.POINTER(LogFont), enum_proc, win.LPARAM, win.DWORD]
        hdc = u.GetDC(None)
        if hdc:
            try:
                spec = LogFont()
                spec.flags[3] = 1  # DEFAULT_CHARSET
                g.EnumFontFamiliesExW(hdc, ct.byref(spec), add, 0, 0)
            finally:
                u.ReleaseDC(None, hdc)
    return sorted(names or {"Segoe UI", "Arial", "Calibri", "Times New Roman"}, key=str.casefold)


class IntroFiles:
    def __init__(self):
        self._assets: dict[str, tuple[Path, str, tuple[int,int]]] = {}
        self._lock = threading.Lock()

    def choose(self, data):
        kind = data.get("kind")
        if kind not in ("font", "png", "video"):
            raise UserError("Chọn font, PNG hoặc video intro.")
        raw = data.get("path") or pick_path(kind, str(data.get("initial") or ""))
        if not raw:
            return {"path": "", "url": ""}
        path = Path(norm_path(raw))
        allowed = {"video": intro.VIDEOS, "font": {".ttf", ".otf"}, "png": {".png"}}
        if not path.is_absolute() or path.suffix.lower() not in allowed[kind] or not path.is_file():
            raise UserError(f"Không tìm thấy hoặc sai định dạng tệp {path.name}. Hãy chọn lại.")
        if kind == "video":
            return {"path": norm_path(path), "url": ""}
        st = path.stat()
        if not 0 < st.st_size <= 48 * 1024 * 1024:
            raise UserError("Tệp font hoặc PNG phải có dữ liệu và tối đa 48 MB.")
        with path.open("rb") as f:
            magic = f.read(8)
        if kind == "png":
            if magic != intro.PNG_MAGIC:
                raise UserError("Không đọc được PNG. Vui lòng chọn lại.")
            mime = "image/png"
        else:
            if magic[:4] not in (b"OTTO", b"\x00\x01\x00\x00", b"true"):
                raise UserError("Không đọc được font. Hãy chọn tệp .ttf hoặc .otf.")
            mime = "font/otf" if magic[:4] == b"OTTO" else "font/ttf"
        url = "/intro-assets/" + os.urandom(18).hex()
        with self._lock:
            if len(self._assets) >= 64:
                self._assets.pop(next(iter(self._assets)))
            self._assets[url] = path, mime, (st.st_size, st.st_mtime_ns)
        return {"path": norm_path(path), "url": url}

    def get(self, path):
        with self._lock:
            entry = self._assets.get(path)
        if entry:
            file, mime, stamp = entry
            try:
                st = file.stat()
                if (st.st_size, st.st_mtime_ns) == stamp:
                    return file.read_bytes(), mime, "no-store"
            except OSError:
                pass
        return None


def prepare(settings, data):
    try:
        return intro.prepare(settings, data)
    except (ValueError, OSError) as e:
        raise UserError(str(e)) from e


def check(plan):
    try:
        intro.validate_saved(plan.request.intro, plan.request.beauty and plan.beauty_count > 0)
    except (ValueError, OSError) as e:
        raise UserError(str(e)) from e
