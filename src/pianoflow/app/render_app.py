"""PianoFlow - Dựng video: the app editors use on a render machine.

Fill in one form and press "Lập timeline": the app scans and scores the chosen footage
folders (only what is new) and lays out clips and music. The editor reviews that timeline (order of the clips,
order of the tracks, every join between two tracks), then presses "Dựng video" to render
and check it. Start with ``python -m pianoflow.app.render_app``.
"""
from __future__ import annotations

import os
import socket
import sys
import threading
import time
from pathlib import Path

from ..catalog import list_folders, loose_topic, topic_stats
from ..cli import parse_duration
from ..config import load_settings
from ..music import list_tracks
from ..names import validate_video_name
from ..spec import AUDIO_EXT
from .core import (Job, StateFile, UserError, config_path, error_text, fmt_time, home, launch_app,
                   norm_path, open_in_explorer, pick_path, read_raw_config, run_app, run_cli,
                   write_config)
from .review_api import ReviewMixin, plan_file

PORT = 47821
PORT_V2 = 47822              # version 2 is an app of its own: both may be open at once
IDLE_EXIT_S = 120.0          # no page open and nothing running -> the app closes itself
VIDEO_LIST_MAX = 50
FOLDERS_TTL_S = 60.0         # the folders of the footage folder are listed again after this
_REQUIRED = ("library_root", "output_root")


def _inside(path: str, other: str, same_only: bool = False) -> bool:
    """path is other, or (unless same_only) lies below it. Both are norm_path texts."""
    a, b = path.rstrip("/").lower(), other.rstrip("/").lower()
    return a == b or (not same_only and a.startswith(b + "/"))


def env_variant() -> int:
    """2 for the package without a beauty part (its launcher sets PIANOFLOW_VARIANT), else 1."""
    return 2 if os.environ.get("PIANOFLOW_VARIANT", "").strip() == "2" else 1


def port_of(variant: int) -> int:
    return PORT_V2 if variant == 2 else PORT


class RenderApp(ReviewMixin):
    app_id = "pianoflow-render"
    page = "render.html"

    def __init__(self) -> None:
        self.variant = env_variant()
        if self.variant == 2:
            self.app_id = "pianoflow-render-v2"
        self.job = Job()
        self.memory = StateFile(home() / "app_state.json")
        self.last_seen = time.time()
        self.quit = False
        self.last_name = ""
        # topics = folders of the footage folder; read by a background thread (the NAS can
        # be slow or gone, and the page asks for the state every second)
        self._folders_lock = threading.Lock()
        self._folders: list[str] | None = None    # None: not read yet
        self._folders_root = ""
        self._folders_at = 0.0
        self._folders_ok = True
        self._listing = False
        self._from_folders = False                # the topic list is the real folder list
        self._videos: tuple[float, list[dict]] = (0.0, [])
        self._review_init()

    # ---------------------------------------------------------------- settings

    def _raw(self) -> dict:
        return read_raw_config(config_path())

    def configured(self) -> bool:
        raw = self._raw()
        return all(raw.get(k) for k in _REQUIRED)

    def _settings_view(self) -> dict:
        raw = self._raw()
        ok = self.configured()
        return {"library_root": norm_path(raw.get("library_root", "")) if ok else "",
                "output_root": norm_path(raw.get("output_root", "")) if ok else "",
                "source_cache": norm_path(raw.get("source_cache", ""))}

    def _save_settings(self, data: dict) -> dict:
        library_root = norm_path(data.get("library_root", ""))
        output_root = norm_path(data.get("output_root", ""))
        source_cache = norm_path(data.get("source_cache", ""))
        if not library_root:
            raise UserError("Chưa chọn thư mục footage trên NAS.")
        if not output_root:
            raise UserError("Chưa chọn thư mục xuất video.")
        if self.is_busy():
            raise UserError("Đang có việc chạy, chưa đổi cài đặt được. Hãy dừng trước.")
        # the footage folder is only read: nothing of this app may be written into it
        if _inside(output_root, library_root):
            raise UserError("Thư mục xuất video không được là thư mục footage (hoặc nằm trong "
                            f"đó): {output_root}. Hãy chọn một thư mục trên máy này.")
        try:
            Path(output_root).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise UserError(f"Không tạo được thư mục xuất video {output_root}: {e}") from e
        if source_cache:
            # copies are deleted after a video passed: the folder must be one of its own
            taken = {"thư mục xuất video": output_root, "thư mục footage": library_root}
            for what, other in taken.items():
                if _inside(source_cache, other, same_only=what == "thư mục xuất video"):
                    raise UserError(f"Thư mục chứa nguồn tạm không được là {what} (hoặc nằm "
                                    f"trong đó): {source_cache}. Hãy chọn một thư mục riêng.")
            try:
                Path(source_cache).mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise UserError(f"Không tạo được thư mục chứa nguồn tạm {source_cache}: {e}") from e
        raw = self._raw()
        paths = {
            "ffmpeg_dir": norm_path(raw.get("ffmpeg_dir", "")) or "ffmpeg",
            "library_root": library_root,
            "cache_db": norm_path(raw.get("cache_db", "")) or "cache/pianoflow.db",
            "output_root": output_root,
        }
        for key, value in (("source_cache", source_cache),   # empty: below the output folder
                           ("history_dir", norm_path(raw.get("history_dir", "")))):
            if value:
                paths[key] = value
        write_config(config_path(), paths, machine_name=raw.get("machine_name"))
        self._videos = (0.0, [])
        if not self._read_folders(Path(library_root)):
            return {"warning": f"máy này chưa mở được thư mục footage {library_root}. Kiểm tra ổ "
                               "mạng và ô “Thư mục footage trên NAS”."}
        return {}

    # ---------------------------------------------------------------- footage folders

    def _read_folders(self, root: Path, own_root: bool = True) -> bool:
        """List the topics of the footage folder now (may take long on a slow NAS).
        own_root False (the background thread): the answer is dropped when the footage
        folder was changed meanwhile."""
        with self._folders_lock:
            if own_root:
                if self._folders_root != str(root):   # nothing of the old folder may show
                    self._folders, self._folders_at = None, 0.0
                self._folders_root, self._listing = str(root), True
        try:
            dirs, loose = list_folders(root)
            names = dirs + ([loose_topic(root)] if loose and loose_topic(root) not in dirs else [])
        except OSError:
            names = None
        with self._folders_lock:
            if self._folders_root == str(root):   # the setting did not change meanwhile
                if names is not None:
                    self._folders = names
                self._folders_ok, self._folders_at, self._listing = (
                    names is not None, time.time(), False)
        return names is not None

    def _folder_names(self, root: Path) -> list[str] | None:
        """The topics as last read; a background thread reads them again when they are old.
        None: not read yet (or never readable)."""
        with self._folders_lock:
            if self._folders_root != str(root):
                self._folders, self._folders_root, self._folders_at = None, str(root), 0.0
                self._listing = False
            start = not self._listing and time.time() - self._folders_at > FOLDERS_TTL_S
            if start:
                self._listing = True
            names = self._folders
        if start:
            threading.Thread(target=self._read_folders, args=(root, False), daemon=True).start()
        return names

    # ---------------------------------------------------------------- state

    def _topic_list(self, settings) -> list[dict]:
        """Every folder of the footage folder with what this machine knows about it. While
        the folders are not readable: the topics of the catalog."""
        stats = {t.topic: t for t in topic_stats(Path(settings.cache_db))}
        names = self._folder_names(Path(settings.library_root))
        self._from_folders = names is not None
        if names is None:
            names = sorted(stats, key=str.lower)
        return [{"topic": n, "scanned": n in stats,
                 "known": stats[n].known if n in stats else 0,
                 "clips": stats[n].clips if n in stats else 0,
                 "seconds": stats[n].seconds if n in stats else 0.0} for n in names]

    def _video_list(self, output_root: Path) -> list[dict]:
        if time.time() - self._videos[0] < 5.0:
            return self._videos[1]
        rows = []
        try:
            dirs = [d for d in output_root.iterdir() if d.is_dir() and not d.name.startswith("_")]
        except OSError:
            dirs = []
        try:
            plans = {p.stem: p for p in (output_root / "_kehoach").glob("*.json")}
        except OSError:
            plans = {}
        seen = set()
        for d in dirs:
            mp4, report = d / f"{d.name}.mp4", d / f"{d.name}_baocao.txt"
            status = ""
            try:
                first = report.read_text(encoding="utf-8").splitlines()[0]
                status = "fail" if "KHÔNG ĐẠT" in first else ("ok" if "ĐẠT" in first else "")
            except (OSError, IndexError):
                pass
            if not status:
                if not (d / "_work").is_dir() and not mp4.is_file():
                    continue
                status = "partial"
            try:
                when = (mp4 if mp4.is_file() else d).stat().st_mtime
                size = mp4.stat().st_size if mp4.is_file() else 0
            except OSError:
                when, size = 0.0, 0
            seen.add(d.name)
            rows.append({"name": d.name, "status": status, "when": when,
                         "when_text": fmt_time(when), "size_gb": round(size / 1e9, 1),
                         "has_report": report.is_file(), "has_plan": d.name in plans})
        for name, p in plans.items():  # timelines waiting for review, nothing rendered yet
            if name in seen:
                continue
            try:
                when = p.stat().st_mtime
            except OSError:
                continue
            rows.append({"name": name, "status": "draft", "when": when,
                         "when_text": fmt_time(when), "size_gb": 0, "has_report": False,
                         "has_plan": True})
        rows.sort(key=lambda r: r["when"], reverse=True)
        self._videos = (time.time(), rows[:VIDEO_LIST_MAX])
        return self._videos[1]

    def state(self) -> dict:
        self.last_seen = time.time()
        out = {"app": "render", "machine": socket.gethostname(), "configured": self.configured(),
               "settings": self._settings_view(), "form": self.memory.get("form", {}),
               "job": self.job.snapshot(), "last_name": self.last_name,
               "variant": self.variant, **self.queue_state(),
               "topics": [], "library_ok": True, "folders_read": False, "videos": []}
        if out["configured"]:
            try:
                s = load_settings(config_path())
            except (OSError, ValueError, KeyError):
                return out
            out["topics"] = self._topic_list(s)
            out["library_ok"] = self._folders_ok
            out["folders_read"] = self._from_folders
            out["videos"] = self._video_list(Path(s.output_root))
        return out

    # ---------------------------------------------------------------- actions

    def post(self, action: str, data: dict) -> dict:
        self.last_seen = time.time()
        if action == "settings":
            return self._save_settings(data)
        if action == "pick":
            return {"path": pick_path(str(data.get("kind", "folder")), str(data.get("initial", "")))}
        if action == "quit":
            self.quit = True
            return {}
        if action == "open_join":   # the join tool is an app of its own, in its own window
            launch_app("pianoflow.app.join_app")
            return {}
        if action == "stop":   # which: the render, or the laying out of a timeline
            (self.render_job if data.get("which") == "render" else self.job).stop()
            return {}
        if not self.configured():
            raise UserError("Chưa cài đặt. Hãy mở phần Cài đặt trước.")
        if action == "refresh":
            root = Path(load_settings(config_path()).library_root)
            if not self._read_folders(root):
                raise UserError(f"Không mở được thư mục footage {root}. Kiểm tra ổ mạng và ô "
                                "“Thư mục footage trên NAS” trong phần Cài đặt.")
            return {"folders": len(self._folders or [])}
        if action == "start":
            return self._start(data)
        handled = self._queue_post(action, data)
        if handled is None:
            handled = self.review_post(action, data)
        if handled is not None:
            self._videos = (0.0, [])
            return handled
        if action == "open":
            return self._open(data)
        raise UserError(f"Không có thao tác: {action}")

    def _open(self, data: dict) -> dict:
        root = Path(load_settings(config_path()).output_root)
        what = data.get("what")
        if what == "output":
            open_in_explorer(root)
            return {}
        try:
            name = validate_video_name(str(data.get("name", "")))
        except ValueError as e:
            raise UserError(str(e)) from e
        folder = root / name
        open_in_explorer(folder / f"{name}_baocao.txt" if what == "report" else folder)
        return {}

    def _start(self, data: dict) -> dict:
        name = str(data.get("name", "")).strip()
        try:
            name = validate_video_name(name)
        except ValueError as e:
            raise UserError(str(e)) from e
        topics = [str(t) for t in data.get("topics", []) if str(t).strip()]
        if not topics:
            raise UserError("Chưa chọn thư mục footage nào.")
        duration = str(data.get("duration", "")).strip() or "3:00:00"
        try:
            parse_duration(duration)
        except ValueError as e:
            raise UserError(str(e)) from e
        music = norm_path(data.get("music", ""))
        if not music or not Path(music).is_dir():
            raise UserError("Chưa chọn thư mục nhạc, hoặc thư mục không tồn tại.")
        if not list_tracks(Path(music)):
            raise UserError(f"Thư mục nhạc không có file nhạc nào (kể cả trong thư mục con): {music}\n"
                            f"App nhận các đuôi {', '.join(sorted(AUDIO_EXT))}.")
        lut = norm_path(data.get("lut", ""))
        if lut and not Path(lut).is_file():
            raise UserError(f"Không tìm thấy file LUT: {lut}")
        form = {"name": name, "theme": str(data.get("theme", "")).strip(), "duration": duration,
                "music": music, "lut": lut, "topics": topics}
        self.memory.set("form", form)
        # a timeline of this name may already carry the editor's changes: ask before redoing it
        if plan_file(load_settings(config_path()), name).is_file() and not data.get("replan"):
            if not data.get("remusic"):
                return {"exists": True, **self._music_status(name, music)}
            if self.render_job.running and self._rendering == name:
                raise UserError(f"“{name}” đang được dựng, chưa đổi nhạc được.")
            # the saved clip order stays; only the music is taken again, from this folder
            if not self.job.begin(f"Lấy nhạc cho “{name}”"):
                raise UserError("Đang có một việc chạy. Hãy chờ xong hoặc bấm Dừng.")
            self.last_name = self._preparing = name
            threading.Thread(target=self._run_music, args=(name, music), daemon=True).start()
            return {}
        if self.render_job.running and self._rendering == name:
            raise UserError(f"“{name}” đang được dựng, chưa lập lại timeline được.")
        if not self.job.begin(f"Lập timeline “{name}”"):
            raise UserError("Đang có một việc chạy. Hãy chờ xong hoặc bấm Dừng.")
        self.last_name = self._preparing = name
        self._undo.pop(name, None)
        threading.Thread(target=self._run, args=(form,), daemon=True).start()
        return {}

    def _run(self, form: dict) -> None:
        """Scan and score the chosen folders (only what is new), then lay out the timeline;
        the editor then reviews it."""
        job, cfg = self.job, config_path()
        try:
            settings = load_settings(cfg)
            only = [f"--only={t}" for t in form["topics"]]   # a name may start with "-"
            carried: list[str] = []                           # warnings of scan and score
            for stage, cmd, failed in (
                    ("Đang quét thư mục footage ...", "scan", "Không quét được thư mục footage."),
                    ("Đang chấm điểm clip mới ...", "score", "Không chấm điểm được clip.")):
                job.set_stage(stage)
                rc, lines = run_cli(job, [cmd, *only], cfg)
                if rc == -1:
                    job.finish("cancelled", "Đã dừng. Các clip đã chấm điểm được giữ lại; bấm "
                                            "“Lập timeline” để làm tiếp.")
                    return
                if rc != 0:
                    job.finish("fail", error_text(lines, failed))
                    return
                carried += [ln.strip() for ln in lines if ln.strip().startswith("CẢNH BÁO")]
            plan_path = plan_file(settings, form["name"])
            args = ["plan", "--name", form["name"], "--topics", ",".join(form["topics"]),
                    "--theme", form["theme"], "--duration", form["duration"],
                    "--music", form["music"], "-o", str(plan_path)]
            if form["lut"]:
                args += ["--lut", form["lut"]]
            if self.variant == 2:
                args.append("--no-beauty")
            job.set_stage("Đang xếp clip và đo nhạc ...")
            rc, lines = run_cli(job, args, cfg)
            self._videos = (0.0, [])
            if rc == -1:
                job.finish("cancelled", "Đã dừng. Bấm “Lập timeline” để làm lại.")
            elif rc in (0, 2):  # 2: footage or music is short; the review screen shows it
                warns = [ln.strip() for ln in lines if ln.strip().startswith("CẢNH BÁO")]
                done = "Đã lập timeline. Hãy duyệt thứ tự clip và nhạc rồi bấm Dựng video."
                job.finish("review", "\n".join([done, *carried, *warns]))
            else:
                job.finish("fail", error_text(lines, "Không lập được timeline."))
        except Exception as e:  # noqa: BLE001 - the page must always get a result
            job.finish("fail", f"Lỗi không mong muốn: {type(e).__name__}: {e}")

    # ---------------------------------------------------------------- lifetime

    def on_started(self, _server) -> None:
        pass

    def should_exit(self) -> bool:
        return self.quit or (not self.is_busy() and time.time() - self.last_seen > IDLE_EXIT_S)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    return run_app(RenderApp, port_of(env_variant()), argv)


if __name__ == "__main__":
    sys.exit(main())
