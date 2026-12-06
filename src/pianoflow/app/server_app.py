"""PianoFlow - Máy chủ: the app that runs on the clone server.

Prepares footage for everyone: scan the NAS library, build the light clones, score them and
publish the clip list to render machines. Can do this by itself every night.
Start with ``python -m pianoflow.app.server_app``.
"""
from __future__ import annotations

import shutil
import socket
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from ..catalog import Catalog, list_folders, loose_topic
from ..catalogsync import catalog_stats, published_path
from ..clone import NIGHT_END_H, NIGHT_START_H, in_night_window
from ..config import DEFAULT_NAS_READ_LIMIT_MB_S, load_settings
from .core import (Job, StateFile, UserError, config_path, error_text, fmt_time, home,
                   norm_path, open_in_explorer, pick_path, read_raw_config, run_app, run_cli,
                   write_config)

PORT = 47822
SCHEDULER_TICK_S = 30.0
FOLDER_LIST_TTL_S = 60.0        # how often the folder list is read from the NAS
_REQUIRED = ("library_root", "clone_root", "shared_dir", "cache_db")


def night_key(now: datetime) -> str:
    """One key per night window: the date the window started (22h) on."""
    return (now - timedelta(days=1) if now.hour < NIGHT_END_H else now).strftime("%Y-%m-%d")


class ServerApp:
    app_id = "pianoflow-server"
    page = "server.html"

    def __init__(self) -> None:
        self.job = Job()
        self.memory = StateFile(home() / "app_state.json")
        self._folder_cache: tuple = (0.0, "", [], False, "")
        self.quit = False

    # ---------------------------------------------------------------- settings

    def _raw(self) -> dict:
        return read_raw_config(config_path())

    def configured(self) -> bool:
        raw = self._raw()
        return all(raw.get(k) for k in _REQUIRED)

    def _settings_view(self) -> dict:
        raw = self._raw()
        clone_root = norm_path(raw.get("clone_root", ""))
        data_dir = clone_root.rsplit("/", 1)[0] if clone_root.endswith("/clones") else clone_root
        ok = self.configured()
        return {"library_root": norm_path(raw.get("library_root", "")) or "Y:/4K Piano",
                "data_dir": data_dir if ok else "",
                "nas_limit": float(raw.get("nas_read_limit_mbps", DEFAULT_NAS_READ_LIMIT_MB_S))}

    def _save_settings(self, data: dict) -> dict:
        library_root = norm_path(data.get("library_root", ""))
        data_dir = norm_path(data.get("data_dir", ""))
        if not library_root:
            raise UserError("Chưa nhập thư mục footage gốc trên NAS.")
        if not data_dir:
            raise UserError("Chưa chọn thư mục dữ liệu của máy chủ.")
        try:
            limit = float(data.get("nas_limit") or DEFAULT_NAS_READ_LIMIT_MB_S)
        except (TypeError, ValueError):
            raise UserError("Giới hạn tốc độ đọc NAS phải là một con số (MB/giây).") from None
        if limit <= 0:
            raise UserError("Giới hạn tốc độ đọc NAS phải lớn hơn 0.")
        if self.job.running:
            raise UserError("Đang chạy, chưa đổi cài đặt được. Hãy bấm Dừng trước.")
        try:
            for sub in ("clones", "shared", "cache"):
                (Path(data_dir) / sub).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise UserError(f"Không tạo được thư mục dữ liệu {data_dir}: {e}") from e
        raw = self._raw()
        write_config(config_path(), {
            "ffmpeg_dir": norm_path(raw.get("ffmpeg_dir", "")) or "ffmpeg",
            "library_root": library_root,
            "clone_root": data_dir + "/clones",
            "shared_dir": data_dir + "/shared",
            "cache_db": data_dir + "/cache/pianoflow.db",
            "output_root": norm_path(raw.get("output_root", "")) or data_dir + "/output",
        }, nas_read_limit=limit, machine_name=raw.get("machine_name"))
        warning = ""
        if not Path(library_root).is_dir():
            warning = (f"Đã lưu, nhưng máy này chưa mở được thư mục footage {library_root}. "
                       "Kiểm tra ổ mạng trước khi chạy.")
        return {"warning": warning} if warning else {}

    # ---------------------------------------------------------------- state

    def state(self) -> dict:
        out = {"app": "server", "machine": socket.gethostname(), "configured": self.configured(),
               "settings": self._settings_view(), "job": self.job.snapshot(),
               "auto_night": bool(self.memory.get("auto_night", False)),
               "night": {"start": NIGHT_START_H, "end": NIGHT_END_H,
                         "now_in_window": in_night_window(datetime.now())},
               "last_run": self.memory.get("last_run", {}),
               "stats": None, "free_gb": None, "published": ""}
        if not out["configured"]:
            return out
        try:
            s = load_settings(config_path())
        except (OSError, ValueError, KeyError):
            return out
        st = catalog_stats(Path(s.cache_db))
        if st:
            out["stats"] = {"total": st.total, "cloned": st.cloned, "failed": st.clone_failed,
                            "scored": st.scored, "waiting": st.waiting_clone}
        try:
            out["free_gb"] = round(shutil.disk_usage(s.clone_root).free / 1e9)
        except OSError:
            pass
        try:
            out["published"] = fmt_time(published_path(s.shared_dir).stat().st_mtime)
        except OSError:
            pass
        out["folders"], out["folders_error"] = self._folders(s)
        return out

    def _folders(self, s) -> tuple[list[dict], str]:
        """First-level folders of the library (read from the NAS at most once a minute), each
        with what the catalog knows about it and whether it is ticked for cloning."""
        root = Path(s.library_root)
        if time.time() - self._folder_cache[0] > FOLDER_LIST_TTL_S or self._folder_cache[1] != str(root):
            try:
                dirs, loose = list_folders(root)
                names = ([loose_topic(root)] if loose else []) + dirs
                self._folder_cache = (time.time(), str(root), names, loose, "")
            except OSError as e:
                self._folder_cache = (time.time(), str(root), [], False,
                                      f"Không đọc được thư mục footage {root}: {e}")
        _when, _root, names, loose, error = self._folder_cache
        counts: dict[str, tuple[int, int]] = {}
        if Path(s.cache_db).is_file():
            try:
                cat = Catalog(s.cache_db)
                try:
                    counts = cat.topic_counts()
                finally:
                    cat.close()
            except Exception:  # noqa: BLE001 - the list is still useful without the counts
                counts = {}
        chosen = set(self.memory.get("folders", []))
        rows = []
        for k, name in enumerate(names):
            total, cloned = counts.get(name, (0, 0))
            rows.append({"name": name, "selected": name in chosen, "total": total,
                         "cloned": cloned, "loose": bool(loose and k == 0)})
        return rows, error

    # ---------------------------------------------------------------- actions

    def post(self, action: str, data: dict) -> dict:
        if action == "settings":
            return self._save_settings(data)
        if action == "pick":
            return {"path": pick_path("folder", str(data.get("initial", "")))}
        if action == "quit":
            self.quit = True
            return {}
        if action == "stop":
            self.job.stop()
            return {}
        if action == "auto":
            self.memory.set("auto_night", bool(data.get("enabled")))
            return {}
        if action == "folders":
            if self.job.running:
                raise UserError("Đang chạy, chưa đổi danh sách thư mục được. Hãy bấm Dừng trước.")
            self.memory.set("folders", sorted({str(n) for n in data.get("names", []) if str(n)}))
            return {}
        if action == "refresh_folders":
            self._folder_cache = (0.0, "", [], False, "")
            return {}
        if not self.configured():
            raise UserError("Chưa cài đặt. Hãy mở phần Cài đặt trước.")
        if action == "start":
            self.start(night_only=False, retry_failed=bool(data.get("retry_failed")))
            return {}
        if action == "open":
            open_in_explorer(Path(self._settings_view()["data_dir"]))
            return {}
        raise UserError(f"Không có thao tác: {action}")

    def start(self, *, night_only: bool, retry_failed: bool = False) -> None:
        title = "Chạy tự động ban đêm" if night_only else "Chuẩn bị footage"
        folders = list(self.memory.get("folders", []))
        if not folders:
            raise UserError("Chưa chọn thư mục nào để clone. Hãy tích các thư mục cần làm ở "
                            "trang Tổng quan.")
        if not self.job.begin(title):
            raise UserError("Máy chủ đang chạy rồi.")
        threading.Thread(target=self._run, args=(night_only, retry_failed, folders),
                         daemon=True).start()

    def _run(self, night_only: bool, retry_failed: bool, folders: list[str]) -> None:
        job, cfg = self.job, config_path()
        stopped = "Đã dừng. Lần chạy sau sẽ làm tiếp từ chỗ đã xong."
        problems: list[str] = []
        try:
            job.set_stage("Đang quét thư viện footage ...")
            only = [x for name in folders for x in ("--only", name)]
            rc, lines = run_cli(job, ["scan", *only], cfg)
            if rc == -1:
                self._done("cancelled", stopped)
                return
            if rc != 0:
                self._done("fail", error_text(lines, "Không quét được thư viện footage."))
                return
            job.set_stage("Đang tạo bản clone ...")
            args = ["clone", *only] + (["--night-only"] if night_only else []) \
                + (["--retry-failed"] if retry_failed else [])
            rc, lines = run_cli(job, args, cfg)
            if rc == -1:
                self._done("cancelled", stopped)
                return
            if rc != 0:
                problems.append(error_text(lines, "Bước tạo bản clone gặp lỗi."))
            job.set_stage("Đang chấm điểm clip ...")
            rc, lines = run_cli(job, ["score"], cfg)
            if rc == -1:
                self._done("cancelled", stopped)
                return
            if rc != 0:
                problems.append(error_text(lines, "Bước chấm điểm gặp lỗi."))
            job.set_stage("Đang gửi danh sách clip cho các máy render ...")
            rc, lines = run_cli(job, ["publish"], cfg)
            if rc == -1:
                self._done("cancelled", stopped)
                return
            if rc != 0:
                problems.append(error_text(lines, "Không gửi được danh sách clip."))
            if problems:
                self._done("fail", "\n".join(problems))
            else:
                self._done("ok", "Đã chạy xong một lượt và gửi danh sách clip cho các máy render.")
        except Exception as e:  # noqa: BLE001 - the page must always get a result
            self._done("fail", f"Lỗi không mong muốn: {type(e).__name__}: {e}")

    def _done(self, result: str, message: str) -> None:
        self.job.finish(result, message)
        self.memory.set("last_run", {"result": result, "message": message,
                                     "when": fmt_time(time.time())})

    # ---------------------------------------------------------------- lifetime

    def _scheduler(self) -> None:
        while not self.quit:
            time.sleep(SCHEDULER_TICK_S)
            try:
                self.tick(datetime.now())
            except Exception:  # noqa: BLE001 - the scheduler must survive anything
                pass

    def tick(self, now: datetime) -> bool:
        """Start the nightly run once per night window. Returns True when it started one."""
        if not self.memory.get("auto_night", False) or self.job.running:
            return False
        if not in_night_window(now) or not self.configured():
            return False
        if not self.memory.get("folders", []):
            return False  # nothing ticked: there is nothing to do tonight
        key = night_key(now)
        if self.memory.get("last_night") == key:
            return False
        self.memory.set("last_night", key)
        self.start(night_only=True)
        return True

    def on_started(self, _server) -> None:
        threading.Thread(target=self._scheduler, daemon=True).start()

    def should_exit(self) -> bool:
        # the server app keeps working with its window closed; only "Thoát" ends it
        return self.quit


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    return run_app(ServerApp, PORT, argv)


if __name__ == "__main__":
    sys.exit(main())
