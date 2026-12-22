"""PianoFlow - Dựng video: the app editors use on a render machine.

Fill in one form and press "Lập timeline": the app scans and scores the chosen footage
folders (only what is new) and lays out clips and music. The editor reviews that timeline (order of the clips,
order of the tracks, every join between two tracks), then presses "Dựng video" to render
and check it. Start with ``python -m pianoflow.app.render_app``.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import intro, lighting, sources, update
from ..planner import validate_dissolve
from . import APP_VERSION, intro_ui
from ..catalog import list_folders, loose_topic, topic_stats
from ..cli import parse_duration
from ..config import load_settings
from ..music import list_tracks
from ..names import validate_video_name
from ..spec import AUDIO_EXT
from .core import (Job, StateFile, UserError, error_text, fmt_time, home, launch_app,
                   norm_path, open_in_explorer, pick_path, read_raw_config, run_app, run_cli,
                   running_instance, write_config)
from .join_app import PORT as JOIN_PORT
from .review_api import ReviewMixin, plan_file, render_workers_of

PORT = 47831
PORT_V2 = 47832              # legacy standalone edition
IDLE_EXIT_S = 120.0          # no page open and nothing running -> the app closes itself
UPDATE_FIRST_S = 8.0         # the first look for a newer version, after the window is up
UPDATE_EVERY_S = 30 * 60.0   # and then every half hour
VIDEO_LIST_MAX = 50
FOLDERS_TTL_S = 60.0         # the folders of the footage folder are listed again after this
_REQUIRED = ("library_root", "output_root")


def _inside(path: str, other: str, same_only: bool = False) -> bool:
    """path is other, or (unless same_only) lies below it. Both are norm_path texts."""
    a, b = path.rstrip("/").lower(), other.rstrip("/").lower()
    return a == b or (not same_only and a.startswith(b + "/"))


def env_variant() -> int:
    """Legacy shortcut: select a profile and its initial default for new timelines."""
    return 2 if os.environ.get("PIANOFLOW_VARIANT", "").strip() == "2" else 1


def port_of(variant: int) -> int:
    return PORT_V2 if variant == 2 else PORT


class RenderApp(ReviewMixin):
    app_id = "pianoflow-render"
    page = "render.html"

    def __init__(self, folder: Path | None = None, variant: int | None = None) -> None:
        self._home = (folder or home()).resolve()
        self._config = self._home / "config.toml"
        self.variant = variant or env_variant()
        if self.variant == 2:
            self.app_id = "pianoflow-render-v2"
        self.job = Job()
        self.memory = StateFile(self._home / "app_state.json")
        self.last_seen = time.time()
        self.quit = False
        self.last_name = ""
        # topics = folders of the footage folder; read by a background thread (the NAS can
        # be slow or gone, and the page asks for the state every second)
        self._folders_lock = threading.Lock()
        self._folders: list[str] | None = None    # None: not read yet
        self._folders_root: tuple[sources.Library, ...] = ()
        self._unavailable: list[str] = []
        self._folders_generation = 0
        self._folders_at = 0.0
        self._folders_ok = True
        self._listing = False
        self._from_folders = False                # the topic list is the real folder list
        self._videos: tuple[float, list[dict]] = (0.0, [])
        self._review_init()
        self.intro_files = intro_ui.IntroFiles()
        # self-update: the last check (what the page shows) and the apply in progress
        self._update_lock = threading.Lock()
        self._update: dict = {}
        self._update_stage = ""              # text while downloading / applying, else ""
        self._update_error = ""
        self._update_when_idle = ""          # version to put in once nothing runs
        self._update_thread: threading.Thread | None = None
        self._update_wake = threading.Event()
        if self._update_url().lower() != "off":
            threading.Thread(target=self._update_loop, daemon=True).start()

    # ---------------------------------------------------------------- settings

    def _raw(self) -> dict:
        return read_raw_config(self._config)

    def configured(self) -> bool:
        raw = self._raw()
        return all(raw.get(k) for k in _REQUIRED)

    def _settings_view(self) -> dict:
        raw = self._raw()
        ok = self.configured()
        return {"library_root": norm_path(raw.get("library_root", "")) if ok else "",
                **({"library_roots": [norm_path(r) for r in
                                      (raw["library_root"], *raw["additional_library_roots"])]}
                   if ok and raw.get("additional_library_roots") else {}),
                "output_root": norm_path(raw.get("output_root", "")) if ok else "",
                "source_cache": norm_path(raw.get("source_cache", "")),
                "render_workers": render_workers_of(raw),
                **({"work_root": norm_path(raw["work_root"])} if raw.get("work_root") else {})}

    def _save_settings(self, data: dict) -> dict:
        raw = self._raw()
        roots = data.get("library_roots", [data.get("library_root", "")])
        if not isinstance(roots, list) or not all(isinstance(r, str) for r in roots):
            raise UserError("Danh sách nguồn footage không hợp lệ.")
        previous = [norm_path(r) for r in
                    (raw.get("library_root"), *raw.get("additional_library_roots", [])) if r]
        spelling = {sources.library_key(Path(r)): r for r in previous}
        roots = [norm_path(r) for r in roots if norm_path(r)]
        output_root = norm_path(data.get("output_root", ""))
        source_cache = norm_path(data.get("source_cache", ""))
        work_root = norm_path(data.get("work_root", raw.get("work_root", "")))
        workers = data.get("render_workers", render_workers_of(raw))
        if type(workers) is not int or not 1 <= workers <= 8:
            raise UserError("Số cụm dựng song song phải từ 1 đến 8.")
        if not roots:
            raise UserError("Chưa chọn thư mục footage.")
        if not output_root:
            raise UserError("Chưa chọn thư mục xuất video.")
        for folder in (*roots, output_root, source_cache, work_root):
            if folder and (not Path(folder).is_absolute() or any(c in folder for c in '"|\r\n\t\0')):
                raise UserError("Hãy bấm Chọn hoặc nhập đường dẫn đầy đủ cho từng thư mục.")
        if self.is_busy():
            raise UserError("Đang có việc chạy, chưa đổi cài đặt được. Hãy dừng trước.")
        # Preserve the spelling used by existing topics on case-insensitive drives.
        roots = [spelling.get(sources.library_key(Path(r)), norm_path(os.path.normpath(r))) for r in roots]
        try:
            resolved = [Path(r).resolve() for r in roots]
            for i, folder in enumerate(resolved):
                for other in resolved[:i]:
                    if folder == other:
                        raise UserError(f"Nguồn footage bị trùng: {roots[i]}. Hãy bỏ dòng trùng.")
                    if folder.is_relative_to(other) or other.is_relative_to(folder):
                        raise UserError(f"Hai nguồn footage lồng nhau: {other} và {folder}. "
                                        "Chỉ chọn thư mục cha để tránh quét lặp clip.")
            out = Path(output_root).resolve()
            cache = Path(source_cache).resolve() if source_cache else None
            work = Path(work_root).resolve() if work_root else None
        except (OSError, ValueError) as exc:
            raise UserError(f"Không kiểm tra được đường dẫn: {exc}") from exc
        # Validate every destination before creating anything, including aliases.
        if any(out.is_relative_to(r) for r in resolved):
            raise UserError("Thư mục xuất video không được là thư mục footage (hoặc nằm trong "
                            f"đó): {output_root}. Hãy chọn một thư mục trên máy này.")
        if cache and (cache == out or any(cache.is_relative_to(r) for r in resolved)):
            raise UserError("Thư mục chứa nguồn tạm không được là thư mục xuất video "
                            "hoặc nằm trong thư mục footage.")
        if work and (work in (out, cache) or any(work.is_relative_to(r) for r in resolved)):
            raise UserError("Chọn thư mục lưu đoạn tạm riêng trên máy, ngoài thư mục footage.")
        for folder in (output_root, source_cache, work_root):
            if folder:
                try:
                    Path(folder).mkdir(parents=True, exist_ok=True)
                except OSError as e:
                    raise UserError(f"Không tạo được thư mục {folder}: {e}") from e
        paths = {
            "ffmpeg_dir": norm_path(raw.get("ffmpeg_dir", "")) or "ffmpeg",
            "library_root": roots[0],
            "cache_db": norm_path(raw.get("cache_db", "")) or "cache/pianoflow.db",
            "output_root": output_root,
        }
        # Persist which root owns the untagged (pre-multi-source) clips once a second
        # source exists, so removing or reordering libraries never relinks a saved
        # timeline to a namesake. With a single root and no binding yet, a changed path
        # is a move of the same library (a new drive letter, a renamed share): the
        # catalog and the timelines keep following it, as before multi-source.
        original = raw.get("legacy_library_key", "")
        if original or len(roots) > 1:
            paths["legacy_library_key"] = original or sources.library_key(Path((previous or roots)[0]))
        for key, value in (("source_cache", source_cache),
                           ("work_root", work_root),
                           ("history_dir", norm_path(raw.get("history_dir", ""))),
                           ("update_url", str(raw.get("update_url") or "").strip()),
                           ("render_workers", str(workers) if workers > 1 else "")):
            if value:
                paths[key] = value
        try:
            write_config(self._config, paths, additional_library_roots=tuple(roots[1:]),
                         machine_name=raw.get("machine_name"))
        except OSError as e:
            raise UserError("Không lưu được cài đặt. Hãy giải nén ứng dụng vào một thư mục "
                            "riêng mà bạn có quyền ghi trên máy này.") from e
        self._videos = (0.0, [])
        self._read_folders(sources.libraries(load_settings(self._config)))
        if self._unavailable:
            return {"warning": self._folder_warning()}
        return {}

    # ---------------------------------------------------------------- footage folders

    def _folder_warning(self) -> str:
        missing = ", ".join(self._unavailable)
        return (f"Máy này chưa mở được thư mục footage {missing}. "
                "Kiểm tra ổ đĩa hoặc NAS rồi cập nhật danh sách thư mục.")

    @staticmethod
    def _list_one(lib: sources.Library) -> list[str] | None:
        try:
            dirs, loose = list_folders(lib.root)
            if loose and loose_topic(lib.root) not in dirs:
                dirs.append(loose_topic(lib.root))
            return [lib.topic(name) for name in dirs]
        except OSError:
            return None

    def _read_folders(self, root: Path | tuple[sources.Library, ...], own_root: bool = True) -> bool:
        """List the topics of the footage folder now (may take long on a slow NAS).
        own_root False (the background thread): the answer is dropped when the footage
        folder was changed meanwhile."""
        libs = (sources.Library(root),) if isinstance(root, Path) else root
        with self._folders_lock:
            if own_root:
                self._folders_generation += 1
                if self._folders_root != libs:   # nothing of the old folder may show
                    self._folders, self._folders_at = None, 0.0
                    self._unavailable = []
                self._folders_root, self._listing = libs, True
            generation = self._folders_generation
        if len(libs) == 1:
            results = [self._list_one(libs[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(len(libs), 8)) as pool:
                results = list(pool.map(self._list_one, libs))
        unavailable = [str(lib.root) for lib, result in zip(libs, results) if result is None]
        readable = len(unavailable) < len(libs)
        with self._folders_lock:
            if self._folders_root == libs and self._folders_generation == generation:
                if readable:
                    self._folders = [name for result in results if result for name in result]
                elif len(libs) > 1:
                    self._folders = None
                self._unavailable = unavailable
                self._folders_ok, self._folders_at, self._listing = (
                    not unavailable, time.time(), False)
        return readable

    def _folder_names(self, root: tuple[sources.Library, ...]) -> list[str] | None:
        """The topics as last read; a background thread reads them again when they are old.
        None: not read yet (or never readable)."""
        with self._folders_lock:
            if self._folders_root != root:
                self._folders_generation += 1
                self._folders, self._folders_root, self._folders_at = None, root, 0.0
                self._unavailable = []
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
        libs = sources.libraries(settings)
        names = self._folder_names(libs)
        self._from_folders = names is not None
        if names is None:
            names = sorted(stats, key=str.lower)
        rows = []
        for n in names:
            owner = next((lib for lib in libs if lib.raw_topic(n) is not None), None)
            if not owner:
                continue
            row = {"topic": n, "scanned": n in stats,
                   "known": stats[n].known if n in stats else 0,
                   "clips": stats[n].clips if n in stats else 0,
                   "seconds": stats[n].seconds if n in stats else 0.0}
            if len(libs) > 1 or owner.key:
                row["source"] = str(owner.root)
            rows.append(row)
        return rows

    def _video_list(self, output_root: Path, work_root: Path | None = None) -> list[dict]:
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
                    if not work_root:
                        continue
                    from ..config import scratch_path
                    try:
                        if not scratch_path(work_root, mp4, "render", None).is_dir():
                            continue
                    except (ValueError, OSError):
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
                s = load_settings(self._config)
            except (OSError, ValueError, KeyError):
                return out
            out["topics"] = self._topic_list(s)
            out["library_ok"] = self._folders_ok
            out["unavailable_roots"] = self._unavailable
            out["folders_read"] = self._from_folders
            out["videos"] = self._video_list(Path(s.output_root), s.work_root)
        out["update"] = self._update_view()
        if self._update_when_idle and not self._working():
            self._start_update(self._update_when_idle)
        return out

    # ---------------------------------------------------------------- actions

    def post(self, action: str, data: dict) -> dict:
        self.last_seen = time.time()
        if action == "update_check":
            self._update_check()
            return {"update": self._update_view()}
        if action == "update_later":
            if data.get("cancel"):
                self._update_when_idle = ""       # the editor changed their mind about "when idle"
            self.memory.set("update_later", str(data.get("version") or self._update.get("version") or ""))
            return {}
        if action == "update_apply":
            return self._update_apply(data)
        if action == "update_rollback":
            return self._update_rollback()
        if action == "intro_fonts":
            return {"fonts": intro_ui.installed_fonts()}
        if action == "intro_file":
            return self.intro_files.choose(data)
        if action == "settings":
            return self._save_settings(data)
        if action == "pick":
            return {"path": pick_path(str(data.get("kind", "folder")), str(data.get("initial", "")))}
        if action == "quit":
            self.quit = True
            return {}
        if action == "open_join":   # the join tool is an app of its own, in its own window
            launch_app("pianoflow.app.join_app", self._home)
            return {}
        if action == "stop":   # which: the render, or the laying out of a timeline
            (self.render_job if data.get("which") == "render" else self.job).stop()
            return {}
        if not self.configured():
            raise UserError("Chưa cài đặt. Hãy mở phần Cài đặt trước.")
        if action == "refresh":
            libs = sources.libraries(load_settings(self._config))
            if not self._read_folders(libs):
                raise UserError(f"Không mở được thư mục footage {', '.join(self._unavailable)}. Kiểm tra ổ mạng và ô "
                                "“Thư mục footage” trong phần Cài đặt.")
            return {"folders": len(self._folders or []),
                    **({"warning": self._folder_warning()} if self._unavailable else {})}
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
        root = Path(load_settings(self._config).output_root)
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
        beauty = data.get("beauty", self.variant != 2)
        if not isinstance(beauty, bool):
            raise UserError("Lựa chọn Phần đẹp phải là bật hoặc tắt.")
        try:
            light = lighting.controls(data.get("lighting"))
            dissolve = validate_dissolve(data.get("dissolve_s", 1.0))
        except ValueError as e:
            raise UserError(str(e)) from e
        form = {"name": name, "beauty": beauty, "theme": str(data.get("theme", "")).strip(), "duration": duration,
                "dissolve_s": dissolve, "lighting": light,
                "music": music, "lut": lut, "topics": topics}
        # a timeline of this name may already carry the editor's changes: ask before redoing it
        settings = load_settings(self._config)
        if plan_file(settings, name).is_file() and not data.get("replan"):
            status = self._music_status(name, music)
            if not data.get("remusic"):
                if "beauty" not in data:  # older clients expect their original response
                    status.pop("saved_beauty", None)
                return {"exists": True, **status}
            form["beauty"] = status.get("saved_beauty", self.variant != 2)
            saved = self._read_plan(name)[1].request
            form.update(intro=intro.public(saved.intro), lighting=saved.lighting, dissolve_s=saved.dissolve_s)
            if self.render_job.running and self._rendering == name:
                raise UserError(f"“{name}” đang được dựng, chưa đổi nhạc được.")
            # the saved clip order stays; only the music is taken again, from this folder
            if not self.job.begin(f"Lấy nhạc cho “{name}”"):
                raise UserError("Đang có một việc chạy. Hãy chờ xong hoặc bấm Dừng.")
            self.memory.set("form", form)
            self.last_name = self._preparing = name
            threading.Thread(target=self._run_music, args=(name, music), daemon=True).start()
            return {}
        if self.render_job.running and self._rendering == name:
            raise UserError(f"“{name}” đang được dựng, chưa lập lại timeline được.")
        if beauty and data.get("intro") is not None:
            form["intro"] = intro_ui.prepare(settings, data)
        if not self.job.begin(f"Lập timeline “{name}”"):
            raise UserError("Đang có một việc chạy. Hãy chờ xong hoặc bấm Dừng.")
        self.memory.set("form", {**form, "intro": intro.public(form.get("intro"))})
        self.last_name = self._preparing = name
        self._undo.pop(name, None)
        threading.Thread(target=self._run, args=(form,), daemon=True).start()
        return {}

    def _run(self, form: dict) -> None:
        """Scan and score the chosen folders (only what is new), then lay out the timeline;
        the editor then reviews it."""
        job, cfg = self.job, self._config
        try:
            settings = load_settings(cfg)
            only = [f"--only={t}" for t in form["topics"]]   # a name may start with "-"
            carried: list[str] = []                           # warnings of scan and score
            for stage, cmd, failed in (
                    ("Đang quét thư mục footage ...", "scan", "Không quét được thư mục footage."),
                    ("Đang chấm điểm clip mới ...", "score", "Không chấm điểm được clip.")):
                job.set_stage(stage)
                started = time.perf_counter()
                rc, lines = run_cli(job, [cmd, *only], cfg)
                job.log(f"{stage.rstrip(' .')} · {time.perf_counter()-started:.1f} giây")
                if rc == -1:
                    job.finish("cancelled", "Đã dừng. Các clip đã chấm điểm được giữ lại; bấm "
                                            "“Lập timeline” để làm tiếp.")
                    return
                if rc != 0:
                    job.finish("fail", error_text(lines, failed))
                    return
                carried += [ln.strip() for ln in lines if ln.strip().startswith("CẢNH BÁO")]
            plan_path = plan_file(settings, form["name"])
            args = ["plan", "--name", form["name"], "--topics-json", json.dumps(form["topics"], ensure_ascii=False),
                    "--theme", form["theme"], "--duration", form["duration"],
                    "--music", form["music"], "-o", str(plan_path)]
            if form["lut"]:
                args += ["--lut", form["lut"]]
            if form.get("lighting"):
                args.extend(["--lighting-json", json.dumps(form["lighting"])])
            if form.get("dissolve_s", 1.) != 1.:
                args.extend(["--dissolve", str(form["dissolve_s"])])
            if not form.get("beauty", self.variant != 2):
                args.append("--no-beauty")
            elif form.get("intro"):
                args.extend(["--intro-json", json.dumps(form["intro"], ensure_ascii=False)])
            job.set_stage("Đang xếp clip và đo nhạc ...")
            started = time.perf_counter()
            rc, lines = run_cli(job, args, cfg)
            job.log(f"Xếp clip và đo nhạc · {time.perf_counter()-started:.1f} giây")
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

    # ---------------------------------------------------------------- self-update

    def _update_url(self) -> str:
        """HM_UPDATE_URL, else update_url of config.toml, else the GitHub release.
        "off" disables the check (tests, a machine without internet)."""
        return (os.environ.get("HM_UPDATE_URL", "").strip()
                or str(self._raw().get("update_url") or "").strip() or update.DEFAULT_URL)

    def _update_loop(self) -> None:
        self._update_wake.wait(UPDATE_FIRST_S)
        while not self.quit:
            self._update_check()
            self._update_wake.wait(UPDATE_EVERY_S)

    def _update_check(self) -> None:
        url = self._update_url()
        if url.lower() == "off":
            return
        try:
            info = update.check(APP_VERSION, url)
        except update.UpdateError as e:
            info = {"error": str(e), "checked": time.time()}
        with self._update_lock:
            self._update = info

    def _update_view(self) -> dict:
        with self._update_lock:
            info = dict(self._update)
            info.update(stage=self._update_stage, error=self._update_error or info.get("error", ""),
                        when_idle=self._update_when_idle)
        info["dismissed"] = bool(info.get("version")) and self.memory.get("update_later") == info["version"]
        info["previous"] = update.has_previous(update.package_dir().parent)
        info["current"] = APP_VERSION
        return info

    def _working(self) -> bool:
        """Something that an update must not interrupt: a job, a render, videos waiting."""
        with self._queue_lock:
            waiting = bool(self._queue) and not self._queue_paused
        return self.is_busy() or waiting

    def _update_apply(self, data: dict) -> dict:
        if self._update_url().lower() == "off":
            raise UserError("Cập nhật đang tắt trên máy này.")
        with self._update_lock:
            info = dict(self._update)
        version = str(data.get("version") or info.get("version") or "")
        if not version or not info.get("available") or version != info.get("version"):
            raise UserError("Chưa có bản mới để cập nhật. Hãy bấm Kiểm tra bản mới.")
        if info.get("needs_full"):
            raise UserError(f"Bản {version} cần gói đầy đủ (Python hoặc ffmpeg mới). "
                            f"Tải gói tại {info.get('full_url', update.RELEASES_PAGE)}.")
        if self._update_thread is not None and self._update_thread.is_alive():
            return {"started": True}
        if self._working():
            self._update_when_idle = version
            return {"deferred": True}
        other = running_instance(JOIN_PORT, "pianoflow-join")
        if other and other.get("busy"):
            raise UserError("Join Video HM đang ghép video. Chờ ghép xong rồi cập nhật.")
        self._start_update(version)
        return {"started": True}

    def _start_update(self, version: str) -> None:
        if self._update_thread is not None and self._update_thread.is_alive():
            return
        self._update_when_idle = ""
        self._update_error = ""
        self._update_stage = "Đang tải bản mới ..."
        self._update_thread = threading.Thread(target=self._run_update, args=(version,), daemon=True)
        self._update_thread.start()

    def _run_update(self, version: str) -> None:
        try:
            rel = update.fetch_manifest(self._update_url())
            if rel.version != version:
                raise update.UpdateError("Bản phát hành vừa thay đổi. Hãy kiểm tra lại rồi bấm Cập nhật.")
            zip_path = update.download(rel, self._home / "cache" / "capnhat")
            self._update_stage = "Đang thay chương trình ..."
            update.apply(zip_path, update.package_dir().parent, expect_version=rel.version)
            self._update_stage = "Đang khởi động lại ..."
            self.memory.set("update_last", {"from": APP_VERSION, "to": rel.version, "at": time.time()})
            self._restart()
        except (update.UpdateError, UserError, OSError) as e:
            self._update_error, self._update_stage = str(e), ""
        except Exception as e:  # noqa: BLE001 - the page must learn why
            self._update_error, self._update_stage = f"Lỗi không mong muốn: {type(e).__name__}: {e}", ""

    def _update_rollback(self) -> dict:
        if self._working():
            raise UserError("Đang có việc chạy. Chờ xong rồi khôi phục bản trước.")
        try:
            version = update.rollback(update.package_dir().parent)
        except update.UpdateError as e:
            raise UserError(str(e)) from e
        except OSError as e:
            raise UserError(f"Không khôi phục được bản trước: {e}") from e
        self._restart()
        return {"version": version}

    def _restart(self) -> None:
        """A new process of the (now different) package takes the port; the page reloads
        itself when it sees the other version. This one leaves once its answer is out."""
        launch_app("pianoflow.app.render_app", self._home, "--no-window")

        def bye() -> None:
            time.sleep(2.0)
            self.quit = True

        threading.Thread(target=bye, daemon=True).start()

    def on_started(self, _server) -> None:
        pass

    def should_exit(self) -> bool:
        return self.quit or (not self.is_busy() and time.time() - self.last_seen > IDLE_EXIT_S)


def main(argv: list[str] | None = None) -> int:
    """The team package has one independent configuration wherever it is extracted."""
    argv = sys.argv[1:] if argv is None else argv
    return run_app(lambda: RenderApp(folder=home(), variant=1), PORT, argv)


if __name__ == "__main__":
    sys.exit(main())
