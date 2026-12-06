"""Build a portable PianoFlow folder (Python runtime + numpy + pianoflow + ffmpeg) for test machines.

Usage: python tools/build_portable.py --python-home <dir of a Python 3.13 install> --out dist/PianoFlow-x
The output folder must not exist yet; nothing is ever deleted.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

RUNTIME_FILES = ("python.exe", "pythonw.exe", "python3.dll", "python313.dll",
                 "vcruntime140.dll", "vcruntime140_1.dll", "LICENSE.txt")
# stdlib parts a command-line tool never needs
LIB_SKIP = {"site-packages", "test", "tkinter", "idlelib", "ensurepip", "turtledemo",
            "venv", "pydoc_data", "__pycache__"}
DLL_SKIP_PREFIX = ("tcl", "tk", "_tkinter")
NUMPY_PARTS = ("numpy", "numpy.libs")


def _ignore_lib(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n in LIB_SKIP}


def _ignore_dlls(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n.lower().startswith(DLL_SKIP_PREFIX) or n == "__pycache__"}


def _ignore_pycache(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n == "__pycache__"}


def build(python_home: Path, site_packages: Path, ffmpeg_dir: Path, out: Path) -> None:
    if out.exists():
        sys.exit(f"Output folder already exists, pick another name: {out}")
    py = out / "python"
    py.mkdir(parents=True)
    for name in RUNTIME_FILES:
        shutil.copy2(python_home / name, py / name)
    shutil.copytree(python_home / "DLLs", py / "DLLs", ignore=_ignore_dlls)
    shutil.copytree(python_home / "Lib", py / "Lib", ignore=_ignore_lib)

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
    (out / "VERSION.txt").write_text(f"PianoFlow 0.1.0 ({rev or 'unknown'})\n", encoding="utf-8")

    for extra in sorted((ROOT / "tools" / "portable").iterdir()):
        shutil.copy2(extra, out / extra.name)
    shutil.copy2(ROOT / "README.md", out / "README.md")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--python-home", required=True, type=Path)
    ap.add_argument("--site-packages", type=Path, default=ROOT / ".venv" / "Lib" / "site-packages")
    ap.add_argument("--ffmpeg-dir", type=Path, default=ROOT / "vendor" / "ffmpeg")
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args()
    build(a.python_home, a.site_packages, a.ffmpeg_dir, a.out.resolve())
    print(f"Built: {a.out.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
