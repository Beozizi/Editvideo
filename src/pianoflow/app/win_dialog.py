"""Standalone Windows picker for machines where Tcl/Tk cannot initialize."""
import ctypes as c
import ntpath

_PTR, _STR, _DWORD, _WORD = c.c_void_p, c.c_wchar_p, c.c_uint32, c.c_uint16
_VIDEO = "*.mp4;*.mov;*.m4v;*.mkv"
_FILTERS = {
    "font": ("Chọn font chữ", "*.ttf;*.otf"),
    "png": ("Chọn ảnh PNG", "*.png"),
    "video": ("Chọn video intro", _VIDEO),
    "videos": ("Chọn các video cần ghép (giữ Ctrl để chọn nhiều)", _VIDEO),
    "file": ("Chọn file LUT", "*.cube"),
    "xml": ("Chọn file XML xuất từ Premiere", "*.xml"),
    "save": ("Lưu video ghép thành", "*.mp4"),
}


class _OpenFile(c.Structure):
    _fields_ = [
        ("size", _DWORD), ("owner", _PTR), ("instance", _PTR), ("filters", _STR),
        ("custom", _PTR), ("custom_size", _DWORD), ("index", _DWORD),
        ("file", _PTR), ("capacity", _DWORD), ("file_title", _PTR), ("title_size", _DWORD),
        ("initial", _STR), ("title", _STR), ("flags", _DWORD), ("offset", _WORD),
        ("extension", _WORD), ("default_ext", _STR), ("data", _PTR), ("hook", _PTR),
        ("template", _STR), ("reserved", _PTR), ("reserved2", _DWORD), ("flags_ex", _DWORD),
    ]


class _BrowseInfo(c.Structure):
    _fields_ = [
        ("owner", _PTR), ("root", _PTR), ("display", _PTR), ("title", _STR),
        ("flags", _DWORD), ("callback", _PTR), ("data", _PTR), ("icon", c.c_int),
    ]


def _selection(raw):
    # Explorer returns either one full path or directory, name, name, ..., empty.
    parts = raw.partition("\0\0")[0].split("\0")
    if len(parts) == 1:
        return parts[0]
    return "\n".join(ntpath.join(parts[0], item) for item in parts[1:])


def _folder(initial):
    shell, ole, user = (c.WinDLL(name) for name in ("shell32", "ole32", "user32"))
    shell.SHBrowseForFolderW.argtypes = [c.POINTER(_BrowseInfo)]
    shell.SHBrowseForFolderW.restype = _PTR
    shell.SHGetPathFromIDListEx.argtypes = [_PTR, _PTR, _DWORD, _DWORD]
    user.SendMessageW.argtypes = [_PTR, _DWORD, c.c_size_t, _STR]
    user.SendMessageW.restype = c.c_ssize_t
    ole.CoTaskMemFree.argtypes = [_PTR]
    ole.CoTaskMemFree.restype = ole.CoUninitialize.restype = None

    @c.WINFUNCTYPE(c.c_int, _PTR, _DWORD, _PTR, _PTR)
    def initialize(hwnd, message, _param, _data):
        if message == 1 and initial:  # BFFM_INITIALIZED, BFFM_SETSELECTIONW
            user.SendMessageW(hwnd, 0x400 + 103, 1, initial)
        return 0

    display = c.create_unicode_buffer(260)
    info = _BrowseInfo(display=c.addressof(display), title="Chọn thư mục",
                       flags=0x51, callback=c.cast(initialize, _PTR))  # filesystem, edit, new UI
    result = ole.CoInitializeEx(None, 2)  # apartment threaded
    if result < 0:
        raise OSError(f"CoInitializeEx: 0x{result & 0xffffffff:08X}")
    try:
        item = shell.SHBrowseForFolderW(c.byref(info))
        if not item:
            return ""
        try:
            path = c.create_unicode_buffer(32768)
            if not shell.SHGetPathFromIDListEx(item, path, len(path), 0):
                raise OSError("Không đọc được đường dẫn thư mục đã chọn.")
            return path.value
        finally:
            ole.CoTaskMemFree(item)
    finally:
        ole.CoUninitialize()


def choose(kind: str, initial: str) -> str:
    """Block in the isolated chooser process. Cancellation returns an empty string."""
    if not hasattr(c, "WinDLL"):
        raise OSError("Hộp chọn này chỉ dùng trên Windows.")
    initial = ntpath.normpath(initial) if initial else None
    if kind == "folder":
        return _folder(initial)
    if kind not in _FILTERS:
        raise OSError(f"Kiểu hộp chọn không hợp lệ: {kind}")
    title, pattern = _FILTERS[kind]
    multi, save = kind == "videos", kind == "save"
    buffer = c.create_unicode_buffer(1048576 if multi else 32768)
    flags = 0x80000 | 0x800 | 0x8 | 0x4  # Explorer, existing path, no chdir, hide readonly
    flags |= 0x2 if save else 0x1000  # confirm overwrite / existing file
    if multi:
        flags |= 0x200
    info = _OpenFile(size=c.sizeof(_OpenFile), title=title, initial=initial, index=1,
                     filters=f"{title} ({pattern})\0{pattern}\0\0", file=c.addressof(buffer),
                     capacity=len(buffer), flags=flags, default_ext="mp4" if save else None)
    dialog = c.WinDLL("comdlg32")
    show = dialog.GetSaveFileNameW if save else dialog.GetOpenFileNameW
    show.argtypes = [c.POINTER(_OpenFile)]
    if show(c.byref(info)):
        return _selection(buffer[:]) if multi else buffer.value
    error = dialog.CommDlgExtendedError()
    if error:
        raise OSError(f"Không mở được hộp chọn (0x{error:04X}).")
    return ""
