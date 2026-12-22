"""Publish a Render Video HM update: the package zip + latest.json as a GitHub release.

    python tools/publish_update.py --notes "Sửa ..." [--full dist/RenderVideoHM-Team-X.zip]
                                   [--min-version 0.13.0] [--needs-full] [--draft]
                                   [--out dist/update] [--no-release]

What it does:
  1. zips src/pianoflow (no __pycache__) as pianoflow-<version>.zip, <version> being
     APP_VERSION of src/pianoflow/app/__init__.py;
  2. writes latest.json beside it: version, package, sha256, notes, published, min_version,
     needs_full, full_package;
  3. creates the GitHub release v<version> with both files (and the full package when
     given) through the ``gh`` command line, or uploads to it when it exists already.
The apps read https://github.com/<repo>/releases/latest/download/latest.json, so the
release must not be a draft or a pre-release when it is meant for the team.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "pianoflow"
sys.path.insert(0, str(ROOT / "src"))
from pianoflow.update import MANIFEST_NAME, REPO, parse_version  # noqa: E402

SKIP_DIRS = {"__pycache__"}
SKIP_FILES = {"README.txt"}


def version() -> str:
    text = (PACKAGE / "app" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', text, re.M)
    if not m:
        sys.exit("APP_VERSION not found in src/pianoflow/app/__init__.py")
    parse_version(m.group(1))
    return m.group(1)


def build_zip(out: Path) -> Path:
    path = out / f"pianoflow-{version()}.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in sorted(PACKAGE.rglob("*")):
            if not p.is_file() or SKIP_DIRS & set(p.parts) or p.name in SKIP_FILES:
                continue
            z.write(p, (Path("pianoflow") / p.relative_to(PACKAGE)).as_posix())
    return path


def write_manifest(out: Path, package: Path, a) -> Path:
    doc = {
        "version": version(),
        "package": package.name,
        "sha256": hashlib.sha256(package.read_bytes()).hexdigest(),
        "notes": a.notes.strip(),
        "published": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "min_version": a.min_version or "",
        "needs_full": bool(a.needs_full),
    }
    if a.full:
        doc["full_package"] = Path(a.full).name
    elif a.full_url:
        doc["full_url"] = a.full_url      # the full package of an earlier release
    path = out / MANIFEST_NAME
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def git_state() -> str:
    dirty = subprocess.run(["git", "status", "--porcelain", "--", "src/pianoflow"], cwd=ROOT,
                           capture_output=True, text=True).stdout.strip()
    rev = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                         capture_output=True, text=True).stdout.strip()
    return f"{rev}{' (src/pianoflow has uncommitted changes!)' if dirty else ''}"


def release(tag: str, files: list[Path], a) -> None:
    gh = shutil.which("gh")
    if not gh:
        print("\n`gh` (GitHub CLI) không có trên máy này. Hai cách:\n"
              "  - cài gh (winget install GitHub.cli), chạy `gh auth login`, rồi chạy lại lệnh này;\n"
              f"  - hoặc tạo release {tag} tại https://github.com/{REPO}/releases/new và kéo thả\n"
              f"    các tệp trong {files[0].parent} vào (bắt buộc có {MANIFEST_NAME} và tệp zip).")
        return
    exists = subprocess.run([gh, "release", "view", tag, "--repo", REPO],
                            capture_output=True, text=True).returncode == 0
    names = [str(f) for f in files]
    if exists:
        cmd = [gh, "release", "upload", tag, *names, "--repo", REPO, "--clobber"]
    else:
        cmd = [gh, "release", "create", tag, *names, "--repo", REPO,
               "--title", f"Render Video HM {tag[1:]}", "--notes", a.notes.strip() or tag]
        if a.draft:
            cmd.append("--draft")
    print("$", " ".join(cmd))
    subprocess.run(cmd, check=True)
    print(f"Đã phát hành: https://github.com/{REPO}/releases/tag/{tag}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--notes", default="", help="ghi chú ngắn hiện trong app (một dòng)")
    ap.add_argument("--full", default=None, help="gói đầy đủ (zip) đính kèm cùng release")
    ap.add_argument("--full-url", default="",
                    help="đường dẫn gói đầy đủ của một release trước (khi không đính kèm lại)")
    ap.add_argument("--min-version", default="", help="bản cũ hơn mức này phải lấy gói đầy đủ")
    ap.add_argument("--needs-full", action="store_true",
                    help="Python/ffmpeg đổi: app chỉ chỉ tới gói đầy đủ, không tự cập nhật")
    ap.add_argument("--draft", action="store_true", help="tạo release nháp (app chưa thấy)")
    ap.add_argument("--out", default=str(ROOT / "dist" / "update"))
    ap.add_argument("--no-release", action="store_true", help="chỉ tạo tệp, không đẩy lên GitHub")
    a = ap.parse_args(argv)
    if a.min_version:
        parse_version(a.min_version)
    if a.full and not Path(a.full).is_file():
        sys.exit(f"Không thấy gói đầy đủ: {a.full}")
    out = Path(a.out) / version()
    out.mkdir(parents=True, exist_ok=True)
    package = build_zip(out)
    manifest = write_manifest(out, package, a)
    print(f"Bản {version()} từ commit {git_state()}")
    print(f"  {package.name}: {package.stat().st_size / 1e6:.2f} MB")
    print(f"  {manifest.name}: {manifest.read_text(encoding='utf-8').strip()}")
    files = [package, manifest] + ([Path(a.full)] if a.full else [])
    if not a.no_release:
        release(f"v{version()}", files, a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
