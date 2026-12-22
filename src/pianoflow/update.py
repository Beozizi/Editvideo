"""Self-update of the ``pianoflow`` package from a published release.

The package is pure Python plus the pages of the app, so a new version is a zip of about
1 MB. A release carries ``latest.json`` (version, package file, SHA-256, notes, limits) and
that zip; by default both are read from the latest GitHub release of the repository. The
app downloads the zip, checks the hash, unpacks it beside the live package, swaps the two
folders by renaming (the old one stays as ``pianoflow.prev`` for a rollback), proves that
the new package imports in a fresh interpreter, and then starts a new process which takes
the port over (core.serve asks an idle older instance to quit).

Only the package is replaced: the Python runtime, NumPy and ffmpeg of the portable folder
stay. A release that needs new ones says so (``needs_full``) and the app only points at
the full package instead of updating itself.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin

REPO = "Beozizi/Editvideo"
DEFAULT_URL = f"https://github.com/{REPO}/releases/latest/download/latest.json"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
MANIFEST_NAME = "latest.json"
PACKAGE_NAME = "pianoflow"
PREV_NAME = "pianoflow.prev"
NEW_NAME = "pianoflow.new"
BAD_NAME = "pianoflow.bad"
MAX_MANIFEST = 64 * 1024
MAX_PACKAGE = 64 * 1024 * 1024
TIMEOUT_S = 20
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_VERSION_RE = re.compile(r'^APP_VERSION\s*=\s*"([^"]+)"', re.M)
# what the launcher's own check imports before it opens the app
IMPORT_CHECK = ("import numpy, tkinter; from pianoflow.app import render_app, join_app; "
                "from pianoflow import cli")


class UpdateError(Exception):
    """A message (Vietnamese) for the person using the app."""


def parse_version(text: str) -> tuple[int, ...]:
    parts = str(text).strip().lstrip("vV").split(".")
    if not parts or not all(p.isdigit() for p in parts):
        raise ValueError(f"số phiên bản không hợp lệ: {text!r}")
    return tuple(int(p) for p in parts)


def newer(a: str, b: str) -> bool:
    """True when version a is newer than version b."""
    return parse_version(a) > parse_version(b)


@dataclass(frozen=True)
class Release:
    version: str
    package_url: str
    sha256: str
    notes: str = ""
    published: str = ""
    min_version: str = ""      # an install older than this must take the full package
    needs_full: bool = False   # the runtime (Python, ffmpeg) changed: no self-update
    full_url: str = ""         # where the full package is


def _fetch(url: str, limit: int) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "RenderVideoHM-update",
                                               "Accept": "application/octet-stream, */*"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            data = r.read(limit + 1)
    except urllib.error.HTTPError as e:
        raise UpdateError(f"Nơi cập nhật trả lỗi {e.code} cho {url}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise UpdateError(f"Không kết nối được tới nơi cập nhật ({e}).") from e
    if len(data) > limit:
        raise UpdateError("Tệp cập nhật lớn hơn mức cho phép, bỏ qua.")
    return data


def fetch_manifest(url: str = DEFAULT_URL) -> Release:
    try:
        doc = json.loads(_fetch(url, MAX_MANIFEST).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise UpdateError("Thông tin bản mới không đọc được.") from e
    if not isinstance(doc, dict):
        raise UpdateError("Thông tin bản mới không đọc được.")
    try:
        version = str(doc["version"]).strip()
        parse_version(version)
        package = str(doc.get("package_url") or doc["package"]).strip()
        sha = str(doc["sha256"]).strip().lower()
    except (KeyError, ValueError, TypeError) as e:
        raise UpdateError("Thông tin bản mới thiếu trường bắt buộc.") from e
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise UpdateError("Mã kiểm tra của bản mới không hợp lệ.")
    if not re.fullmatch(r"https?://.*", package):
        if "/" in package or "\\" in package:
            raise UpdateError("Tên tệp của bản mới không hợp lệ.")
        package = urljoin(url, package)
    full = str(doc.get("full_url") or "")
    if doc.get("full_package") and not full:
        full = urljoin(url, str(doc["full_package"]))
    return Release(version=version, package_url=package, sha256=sha,
                   notes=str(doc.get("notes") or ""), published=str(doc.get("published") or ""),
                   min_version=str(doc.get("min_version") or ""),
                   needs_full=bool(doc.get("needs_full")), full_url=full or RELEASES_PAGE)


def check(current: str, url: str = DEFAULT_URL) -> dict:
    """What the page shows: whether a newer version exists and whether this install may
    take it as a small update. Raises UpdateError when the release cannot be read."""
    rel = fetch_manifest(url)
    available = newer(rel.version, current)
    too_old = bool(rel.min_version) and newer(rel.min_version, current)
    return {"available": available, "version": rel.version, "notes": rel.notes,
            "published": rel.published, "needs_full": rel.needs_full or too_old,
            "full_url": rel.full_url, "checked": time.time()}


# ------------------------------------------------------------------ files

def package_dir() -> Path:
    """The live package folder (…/site-packages/pianoflow)."""
    return Path(__file__).resolve().parent


def version_of(pkg: Path) -> str:
    try:
        m = _VERSION_RE.search((pkg / "app" / "__init__.py").read_text(encoding="utf-8"))
    except OSError:
        return ""
    return m.group(1) if m else ""


def download(rel: Release, dest_dir: Path) -> Path:
    """The package zip, verified against the manifest's SHA-256."""
    data = _fetch(rel.package_url, MAX_PACKAGE)
    if hashlib.sha256(data).hexdigest() != rel.sha256:
        raise UpdateError("Tệp tải về không khớp mã kiểm tra. Không cập nhật.")
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / f"pianoflow-{rel.version}.zip"
    tmp = out.with_suffix(".part")
    tmp.write_bytes(data)
    os.replace(tmp, out)
    return out


def _members(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """The files of the package inside the zip (under a top-level ``pianoflow/``)."""
    infos = []
    seen_init = seen_app = False
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        if name.endswith("/"):
            continue
        parts = name.split("/")
        if (parts[0] != PACKAGE_NAME or len(parts) < 2 or any(p in ("", ".", "..") for p in parts)
                or name.startswith("/") or ":" in name):
            raise UpdateError(f"Gói cập nhật chứa đường dẫn lạ: {name}")
        if "__pycache__" in parts:
            continue
        seen_init |= name == "pianoflow/__init__.py"
        seen_app |= name == "pianoflow/app/__init__.py"
        infos.append(info)
    if not (seen_init and seen_app):
        raise UpdateError("Gói cập nhật không phải package Render Video HM.")
    return infos


def _rename(src: Path, dst: Path) -> None:
    """os.rename with a few retries: a scanner may hold a file for a moment on Windows."""
    for attempt in range(20):
        try:
            os.rename(src, dst)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.25)


def _import_check(site: Path, python: str) -> None:
    r = subprocess.run([python, "-I", "-B", "-X", "utf8", "-c", IMPORT_CHECK],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       cwd=str(site.parent), timeout=180, creationflags=_NO_WINDOW)
    if r.returncode != 0:
        tail = (r.stderr.strip().splitlines() or ["?"])[-1]
        raise UpdateError(f"Bản mới không chạy được trên máy này ({tail}).")


def apply(zip_path: Path, site: Path, *, expect_version: str | None = None,
          python: str | None = None,
          verify: Callable[[Path], None] | None = None) -> str:
    """Put the package of ``zip_path`` in place of ``site/pianoflow``.

    The old package becomes ``pianoflow.prev``. verify(site) runs with the new package in
    place (default: import it in a fresh interpreter); when it raises, the old package is
    put back and the error re-raised. Returns the new version."""
    site = Path(site)
    cur, new, prev, bad = (site / n for n in (PACKAGE_NAME, NEW_NAME, PREV_NAME, BAD_NAME))
    for stale in (new, bad):
        shutil.rmtree(stale, ignore_errors=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            members = _members(zf)
            if sum(i.file_size for i in members) > 4 * MAX_PACKAGE:
                raise UpdateError("Gói cập nhật lớn bất thường, bỏ qua.")
            for info in members:
                target = new / Path(info.filename.replace("\\", "/")).relative_to(PACKAGE_NAME)
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
    except zipfile.BadZipFile as e:
        raise UpdateError("Gói cập nhật bị hỏng.") from e
    got = version_of(new)
    if expect_version and got != expect_version:
        shutil.rmtree(new, ignore_errors=True)
        raise UpdateError(f"Gói tải về là bản {got or '?'}, không phải {expect_version}.")
    shutil.rmtree(prev, ignore_errors=True)
    _rename(cur, prev)
    try:
        _rename(new, cur)
    except OSError:
        _rename(prev, cur)
        raise
    try:
        (verify or (lambda s: _import_check(s, python or _python())))(site)
    except Exception:
        # back to the old package; the broken one stays for a look, never runs
        _rename(cur, bad)
        _rename(prev, cur)
        raise
    return got


def rollback(site: Path, *, verify: Callable[[Path], None] | None = None,
             python: str | None = None) -> str:
    """Put ``pianoflow.prev`` back as the live package. Returns its version."""
    site = Path(site)
    cur, prev, bad = (site / n for n in (PACKAGE_NAME, PREV_NAME, BAD_NAME))
    if not prev.is_dir():
        raise UpdateError("Không có bản trước để khôi phục.")
    shutil.rmtree(bad, ignore_errors=True)
    _rename(cur, bad)
    try:
        _rename(prev, cur)
    except OSError:
        _rename(bad, cur)
        raise
    try:
        (verify or (lambda s: _import_check(s, python or _python())))(site)
    except Exception:
        _rename(cur, prev)
        _rename(bad, cur)
        raise
    shutil.rmtree(bad, ignore_errors=True)
    return version_of(cur)


def has_previous(site: Path) -> str:
    """Version kept as pianoflow.prev ('' when none)."""
    prev = Path(site) / PREV_NAME
    return version_of(prev) if prev.is_dir() else ""


def _python() -> str:
    import sys
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        return str(exe.with_name("python.exe"))
    return str(exe)
