"""Build a portable PianoFlow folder (Python runtime + numpy + pianoflow + ffmpeg).

Usage:
  python tools/build_portable.py --role render --python-home <Python 3.13 dir> --out dist/X
Roles: "render" (app for editors), "cli" (command line only). The output folder must not exist yet; nothing is ever deleted.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PORTABLE = ROOT / "tools" / "portable"
VERSION = "0.11.0"
ROLE_TITLES = {"render": "Dung video", "render2": "Dung video V2 (khong phan dep)",
               "cli": "dong lenh"}

RUNTIME_FILES = ("python.exe", "pythonw.exe", "python3.dll", "python313.dll",
                 "vcruntime140.dll", "vcruntime140_1.dll", "LICENSE.txt")
# stdlib parts the tool never needs (tkinter stays: the apps use its folder chooser)
LIB_SKIP = {"site-packages", "test", "idlelib", "ensurepip", "turtledemo", "venv",
            "pydoc_data", "__pycache__"}
TCL_SKIP_SUFFIX = (".lib", ".sh")
NUMPY_PARTS = ("numpy", "numpy.libs")


def _ignore_lib(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n in LIB_SKIP}


def _ignore_pycache(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n == "__pycache__"}


def _ignore_tcl(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n.endswith(TCL_SKIP_SUFFIX) or n in ("demos", "__pycache__")}


def build(role: str, python_home: Path, site_packages: Path, ffmpeg_dir: Path, out: Path) -> None:
    if out.exists():
        sys.exit(f"Output folder already exists, pick another name: {out}")
    py = out / "python"
    py.mkdir(parents=True)
    for name in RUNTIME_FILES:
        shutil.copy2(python_home / name, py / name)
    shutil.copytree(python_home / "DLLs", py / "DLLs", ignore=_ignore_pycache)
    shutil.copytree(python_home / "Lib", py / "Lib", ignore=_ignore_lib)
    shutil.copytree(python_home / "tcl", py / "tcl", ignore=_ignore_tcl)

    sp = py / "Lib" / "site-packages"
    sp.mkdir()
    for part in NUMPY_PARTS:
        shutil.copytree(site_packages / part, sp / part, ignore=_ignore_pycache)
    shutil.copytree(ROOT / "src" / "pianoflow", sp / "pianoflow", ignore=_ignore_pycache)

    (out / "ffmpeg").mkdir()
    for exe in ("ffmpeg.exe", "ffprobe.exe"):
        shutil.copy2(ffmpeg_dir / exe, out / "ffmpeg" / exe)

    rev = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                         capture_output=True, text=True).stdout.strip()
    (out / "VERSION.txt").write_text(
        f"Render Video HM {VERSION} - {ROLE_TITLES[role]} ({rev or 'unknown'})\n", encoding="utf-8")

    for folder in (PORTABLE / "common", PORTABLE / role):
        for extra in sorted(folder.iterdir()):
            shutil.copy2(extra, out / extra.name)
    if role == "cli":
        shutil.copy2(ROOT / "README.md", out / "README.md")


def make_zip(folder: Path, zip_path: Path) -> None:
    if zip_path.exists():
        sys.exit(f"Zip already exists, pick another name: {zip_path}")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in sorted(folder.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                z.write(p, Path(folder.name) / p.relative_to(folder))
    with zipfile.ZipFile(zip_path) as z:
        bad = z.testzip()
    if bad:
        sys.exit(f"Zip is corrupt at {bad}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--role", choices=sorted(ROLE_TITLES), required=True)
    ap.add_argument("--python-home", required=True, type=Path)
    ap.add_argument("--site-packages", type=Path, default=ROOT / ".venv" / "Lib" / "site-packages")
    ap.add_argument("--ffmpeg-dir", type=Path, default=ROOT / "vendor" / "ffmpeg")
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--zip", action="store_true", help="also write <out>.zip")
    a = ap.parse_args()
    out = a.out.resolve()
    build(a.role, a.python_home, a.site_packages, a.ffmpeg_dir, out)
    print(f"Built: {out}")
    if a.zip:
        zip_path = out.with_name(out.name + ".zip")
        make_zip(out, zip_path)
        print(f"Zipped: {zip_path} ({zip_path.stat().st_size / 1e6:.0f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
