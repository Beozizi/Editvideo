"""Self-update: manifest, download, package swap and rollback (no network: a local server)."""
import functools
import hashlib
import json
import threading
import zipfile
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from pianoflow import update


def _package(root: Path, version: str, extra: str = "") -> Path:
    pkg = root / "pianoflow"
    (pkg / "app").mkdir(parents=True)
    (pkg / "__init__.py").write_text(f'"""fake"""\nVERSION = "{version}"\n{extra}', encoding="utf-8")
    (pkg / "app" / "__init__.py").write_text(f'APP_VERSION = "{version}"\n', encoding="utf-8")
    (pkg / "app" / "static").mkdir()
    (pkg / "app" / "static" / "render.html").write_text(version, encoding="utf-8")
    return pkg


def _zip_of(pkg: Path, out: Path, prefix: str = "pianoflow") -> Path:
    with zipfile.ZipFile(out, "w") as z:
        for p in sorted(pkg.rglob("*")):
            if p.is_file():
                z.write(p, f"{prefix}/{p.relative_to(pkg).as_posix()}")
    return out


@pytest.fixture
def served(tmp_path):
    """A release folder served over HTTP: (base url, folder)."""
    folder = tmp_path / "release"
    folder.mkdir()
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(folder))
    handler.log_message = lambda *a: None
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/", folder
    finally:
        srv.shutdown()


def _publish(folder: Path, version: str, **extra) -> Path:
    src = folder / f"src-{version}"
    pkg = _package(src, version)
    zip_path = _zip_of(pkg, folder / f"pianoflow-{version}.zip")
    doc = {"version": version, "package": zip_path.name,
           "sha256": hashlib.sha256(zip_path.read_bytes()).hexdigest(),
           "notes": "ghi chú", "published": "2026-12-22T09:00:00+00:00", **extra}
    (folder / "latest.json").write_text(json.dumps(doc), encoding="utf-8")
    return zip_path


def test_versions():
    assert update.parse_version("0.12.7") == (0, 12, 7)
    assert update.newer("0.13.0", "0.12.9") and not update.newer("0.12.7", "0.12.7")
    with pytest.raises(ValueError):
        update.parse_version("0.12.x")


def test_check_reads_the_manifest_next_to_the_package(served):
    url, folder = served
    _publish(folder, "0.13.0")
    info = update.check("0.12.7", url + "latest.json")
    assert info["available"] is True and info["version"] == "0.13.0" and info["notes"] == "ghi chú"
    assert info["needs_full"] is False and info["full_url"] == update.RELEASES_PAGE
    assert update.check("0.13.0", url + "latest.json")["available"] is False
    rel = update.fetch_manifest(url + "latest.json")
    assert rel.package_url == url + "pianoflow-0.13.0.zip"


def test_check_sends_old_installs_to_the_full_package(served):
    url, folder = served
    _publish(folder, "0.13.0", min_version="0.12.5", full_package="RenderVideoHM-Team-0.13.0.zip")
    info = update.check("0.12.2", url + "latest.json")
    assert info["available"] and info["needs_full"] is True
    assert info["full_url"] == url + "RenderVideoHM-Team-0.13.0.zip"
    assert update.check("0.12.6", url + "latest.json")["needs_full"] is False
    _publish(folder, "0.13.1", needs_full=True)
    assert update.check("0.13.0", url + "latest.json")["needs_full"] is True


def test_check_errors_are_user_messages(served):
    url, folder = served
    with pytest.raises(update.UpdateError, match="404"):
        update.check("0.12.7", url + "latest.json")
    (folder / "latest.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(update.UpdateError, match="không đọc được"):
        update.check("0.12.7", url + "latest.json")
    with pytest.raises(update.UpdateError, match="Không kết nối"):
        update.check("0.12.7", "http://127.0.0.1:1/latest.json")


def test_download_checks_the_hash(served, tmp_path):
    url, folder = served
    zip_path = _publish(folder, "0.13.0")
    rel = update.fetch_manifest(url + "latest.json")
    got = update.download(rel, tmp_path / "dl")
    assert got.read_bytes() == zip_path.read_bytes()
    zip_path.write_bytes(zip_path.read_bytes() + b"x")   # replaced after the manifest was made
    with pytest.raises(update.UpdateError, match="mã kiểm tra"):
        update.download(rel, tmp_path / "dl")


def test_apply_swaps_the_package_and_rollback_restores_it(tmp_path):
    site = tmp_path / "site"
    _package(site, "0.12.7")
    new_zip = _zip_of(_package(tmp_path / "new", "0.13.0"), tmp_path / "new.zip")
    seen = []
    assert update.apply(new_zip, site, expect_version="0.13.0", verify=seen.append) == "0.13.0"
    assert seen == [site]
    assert update.version_of(site / "pianoflow") == "0.13.0"
    assert (site / "pianoflow" / "app" / "static" / "render.html").read_text(encoding="utf-8") == "0.13.0"
    assert update.has_previous(site) == "0.12.7"
    assert update.rollback(site, verify=lambda s: None) == "0.12.7"
    assert update.version_of(site / "pianoflow") == "0.12.7" and update.has_previous(site) == ""


def test_apply_puts_the_old_package_back_when_the_new_one_does_not_run(tmp_path):
    site = tmp_path / "site"
    _package(site, "0.12.7")
    new_zip = _zip_of(_package(tmp_path / "new", "0.13.0"), tmp_path / "new.zip")

    def broken(_site):
        raise update.UpdateError("Bản mới không chạy được trên máy này (ImportError).")

    with pytest.raises(update.UpdateError, match="không chạy được"):
        update.apply(new_zip, site, verify=broken)
    assert update.version_of(site / "pianoflow") == "0.12.7"
    assert update.version_of(site / update.BAD_NAME) == "0.13.0" and update.has_previous(site) == ""


def test_apply_refuses_a_wrong_or_foreign_zip(tmp_path):
    site = tmp_path / "site"
    _package(site, "0.12.7")
    other = _zip_of(_package(tmp_path / "o", "0.13.0"), tmp_path / "o.zip")
    with pytest.raises(update.UpdateError, match="không phải 0.14.0"):
        update.apply(other, site, expect_version="0.14.0", verify=lambda s: None)
    assert update.version_of(site / "pianoflow") == "0.12.7"
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("pianoflow/__init__.py", "")
        z.writestr("pianoflow/app/__init__.py", 'APP_VERSION = "9.9.9"\n')
        z.writestr("pianoflow/../python.exe", "x")
    with pytest.raises(update.UpdateError, match="đường dẫn lạ"):
        update.apply(evil, site, verify=lambda s: None)
    stray = _zip_of(_package(tmp_path / "s", "0.13.0"), tmp_path / "s.zip", prefix="other")
    with pytest.raises(update.UpdateError, match="đường dẫn lạ"):
        update.apply(stray, site, verify=lambda s: None)
    assert update.version_of(site / "pianoflow") == "0.12.7"
