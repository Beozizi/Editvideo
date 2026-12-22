"""Review screen backend of the render app: load a plan, apply the editor's changes to the
clip order and the music, serve thumbnails and join previews, start the render."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import zlib
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from . import intro_ui
from .. import intro, light_cache, lighting, music, premiere, review, sources, xmlexport
from ..catalog import Catalog
from ..cli import _fmt_hms
from ..config import Settings, load_settings
from ..ffmpeg import FFmpeg, FFmpegError
from ..names import validate_video_name
from ..planner import (BEAUTY_NONE, BEAUTY_PREMIERE, Plan, _usable, eligible_clips, pick_beauty,
                       rebuild_rounds)
from ..shared import SharedStore
from .core import Job, UserError, error_text, norm_path, read_raw_config, run_cli

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
UNDO_KEEP = 30
QUEUE_DONE_KEEP = 20          # finished renders listed under the queue
CANDIDATES_MAX = 80
HISTORY_TTL_S = 20.0
THUMB_WIDTH = 320
_THUMB_RE = re.compile(r"/thumb/([A-Za-z0-9_-]{1,80})\.jpg")
_JOIN_RE = re.compile(r"/media/join/([0-9a-f]{16})\.m4a")


def plan_file(settings: Settings, name: str) -> Path:
    return Path(settings.output_root) / "_kehoach" / f"{name}.json"


def _music_seed(name: str) -> int:
    return zlib.crc32(name.encode("utf-8"))  # the same rule as the plan command


def _same_dir(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def render_workers_of(raw: dict) -> int:
    """Segments rendered at the same time, from config.toml's render_workers (1 to 8; 1 when
    absent or odd). The app writes it as a string, like every value of write_config."""
    try:
        value = int(str(raw.get("render_workers", 1)).strip() or 1)
    except ValueError:
        return 1
    return value if 1 <= value <= 8 else 1


def _multiple_sources(settings: Settings) -> bool:
    # The binding stays after removing a root. Never relink its files to a namesake.
    return bool(settings.legacy_library_key or len(settings.library_roots) > 1)


def _name(data: dict) -> str:
    try:
        return validate_video_name(str(data.get("name", "")).strip())
    except ValueError as e:
        raise UserError(str(e)) from e


def _report_passed(path: Path) -> bool:
    try:
        with open(path, encoding="utf-8") as f:
            return f.readline().strip() == "KẾT QUẢ: ĐẠT"
    except OSError:
        return False


class ReviewMixin:
    """Mixed into RenderApp (uses its ``job`` and ``last_name``)."""

    def _review_init(self) -> None:
        self._undo: dict[str, list[str]] = {}
        self._hist: tuple[float, list] = (0.0, [])
        self._previews: dict[str, float] = {}
        self._thumb_gate = threading.Semaphore(3)
        # clip_id -> the footage-source configuration under which its original resolved,
        # so a cached JPEG is served without opening the catalog on every request
        self._thumb_ok: dict[str, tuple] = {}
        self._edit_lock = threading.Lock()
        # Rendering is a job of its own, so that the next videos can be laid out and
        # reviewed meanwhile. Videos sent to render while one runs wait in a queue, which
        # is kept on disk; a queue found at start waits for the editor ("paused").
        self.render_job = Job()
        self._rendering = ""                      # the video render_job is (or was) about
        self._preparing = ""                      # the video self.job is (or was) about
        self._queue_lock = threading.RLock()
        self._queue: list[dict] = [q for q in self.memory.get("queue", []) or []
                                   if isinstance(q, dict) and q.get("name")]
        self._queue_paused = bool(self._queue)
        self._queue_done: list[dict] = []

    def is_busy(self) -> bool:
        with self._queue_lock:
            return self.job.running or self.render_job.running

    def _busy_with(self, name: str) -> str:
        """Why the timeline of ``name`` may not be changed right now ('' = it may)."""
        if self.render_job.running and self._rendering == name:
            return f"“{name}” đang được dựng"
        if self.job.running and self._preparing == name:
            return f"“{name}” đang được lập timeline"
        return ""

    # ---------------------------------------------------------------- plan file

    def _read_plan(self, name: str) -> tuple[Settings, Plan, music.MusicPlan, str]:
        settings = load_settings(self._config)
        path = plan_file(settings, name)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            raise UserError(f"Chưa có timeline cho video “{name}”. Hãy bấm Lập timeline.") from None
        try:
            plan = Plan.from_json(text)
            if plan.beauty_source == BEAUTY_NONE and plan.request.beauty:
                plan = replace(plan, request=replace(plan.request, beauty=False))
            mp = music.plan_from_dict(json.loads(text)["music"])
        except (ValueError, KeyError, TypeError) as e:
            raise UserError(f"File timeline của “{name}” bị hỏng ({e}). Hãy lập lại.") from e
        return settings, plan, mp, text

    @staticmethod
    def _write_plan(path: Path, plan: Plan, mp: music.MusicPlan) -> None:
        doc = json.loads(plan.to_json())
        doc["music"] = music.plan_to_dict(mp)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _history(self, settings: Settings, name: str) -> list:
        """Finished videos of this machine, without this video itself."""
        if time.time() - self._hist[0] > HISTORY_TTL_S:
            try:
                rows = SharedStore(settings.history_dir, settings.machine_name).usages()
            except OSError:
                rows = []
            self._hist = (time.time(), rows)
        return [u for u in self._hist[1] if u[0] != name]

    def _view(self, settings: Settings, name: str, plan: Plan, mp: music.MusicPlan) -> dict:
        eligible = self._eligible(settings, plan)
        pool = {r.clip_id: Path(r.rel_path.replace("\\", "/")).name for r in eligible}
        out = review.view(plan, mp, self._history(settings, name), pool)
        levels = {r.clip_id: r.mean_luma for r in eligible}
        selected = {i.clip_id for i in plan.items}
        predictions = light_cache.lookup(settings, (r for r in eligible if r.clip_id in selected))
        for item, src in zip(out["items"], plan.items):
            item["ai_gamma"] = predictions.get(src.clip_id)
            level = src.source_luma if lighting.valid_luma(src.source_luma) else levels.get(src.clip_id)
            item["luma"] = level if lighting.valid_luma(level) else None
        out["lighting"] = plan.request.lighting
        # Keep the editor's cuts intact even when a source has been removed.
        active = {i.clip_id for i in sources.active_clips(settings, plan.items)}
        for item in out["items"]:
            if item["id"] not in active:
                item["topic"] = "Thiếu nguồn · " + item["topic"]
        out["intro"] = intro.public(plan.request.intro)
        out["can_undo"] = bool(self._undo.get(name))
        folder = Path(settings.output_root) / name
        out["done"] = (folder / f"{name}.mp4").is_file() and _report_passed(
            folder / f"{name}_baocao.txt")
        return out

    # ---------------------------------------------------------------- music of a saved timeline

    def _music_status(self, name: str, folder: str) -> dict:
        """The music of the saved timeline against the folder chosen on the form."""
        try:
            _settings, plan, mp, _text = self._read_plan(name)
        except UserError:
            return {"music_changed": False, "old_music": "", "tracks": 0}
        old = plan.request.music_dir or ""
        # a timeline that does not say where its music came from is taken as it is
        moved = bool(old) and not _same_dir(old, folder)
        return {"music_changed": moved or not mp.tracks, "old_music": norm_path(old) if old else "",
                "tracks": len(mp.tracks), "saved_beauty": plan.request.beauty}

    def _run_music(self, name: str, folder: str) -> None:
        """Measure the tracks of another music folder and lay them under the saved timeline;
        the clips stay as the editor left them."""
        job = self.job
        try:
            settings, _plan, _mp, _text = self._read_plan(name)
            ff = FFmpeg(settings.ffmpeg_dir)
            paths = music.list_tracks(Path(folder))
            good: list[music.Track] = []
            for k, p in enumerate(paths):
                if job.cancelled:
                    job.finish("cancelled", "Đã dừng. Nhạc của timeline giữ nguyên như cũ.")
                    return
                job.set_stage(f"Đang đo bài nhạc {k + 1}/{len(paths)}", round(100 * k / len(paths)))
                try:
                    good.append(music.measure_track(ff, p))
                except FFmpegError:
                    job.log(f"Bỏ qua bài nhạc lỗi: {p.name}")
            if not good:
                job.finish("fail", f"Thư mục nhạc không đọc được bài nào: {folder}\n"
                                   "Nhạc của timeline giữ nguyên như cũ.")
                return
            with self._edit_lock:
                settings, plan, _mp, text = self._read_plan(name)
                mp = music.plan_music(good, review.music_need(plan), _music_seed(name))
                plan = replace(plan, request=replace(plan.request, music_dir=str(Path(folder))))
                stack = self._undo.setdefault(name, [])
                stack.append(text)
                del stack[:-UNDO_KEEP]
                self._write_plan(plan_file(settings, name), plan, mp)
            job.log(f"Nhạc: {len(mp.tracks)} bài, tổng {_fmt_hms(mp.total_s)}.")
            job.finish("review", f"Đã lấy nhạc từ thư mục mới: {len(mp.tracks)} bài, tổng "
                                 f"{_fmt_hms(mp.total_s)}. Thứ tự clip giữ nguyên. Hãy duyệt nhạc "
                                 "rồi bấm Dựng video.")
        except UserError as e:
            job.finish("fail", str(e))
        except Exception as e:  # noqa: BLE001 - the page must always get a result
            job.finish("fail", f"Lỗi không mong muốn: {type(e).__name__}: {e}")

    # ---------------------------------------------------------------- actions

    def review_post(self, action: str, data: dict) -> dict | None:
        """Handle a review action; None when the action is not a review action."""
        if action == "plan_view":
            name = _name(data)
            settings, plan, mp, _ = self._read_plan(name)
            return {"view": self._view(settings, name, plan, mp)}
        if action == "plan_light":
            settings, plan, _, _ = self._read_plan(_name(data))
            idx = data.get("index")
            if type(idx) is not int or not 0 <= idx < len(plan.items):
                raise UserError("Hãy chọn clip cần xem ánh sáng.")
            item = plan.items[idx]
            if data.get("clip_id", item.clip_id) != item.clip_id:
                raise UserError("Thứ tự clip đã thay đổi. Hãy mở lại timeline.")
            cat = Catalog(settings.cache_db)
            try:
                record = cat.get(item.clip_id)
            finally:
                cat.close()
            if record is None or record.rel_path != item.rel_path:
                return {"ai_gamma": None}
            try:
                path = sources.resolver(settings)(record.rel_path)
            except (ValueError, OSError):
                return {"ai_gamma": None}
            with self._thumb_gate:
                value = light_cache.analyze(FFmpeg(settings.ffmpeg_dir), settings, record, path)
            return {"ai_gamma": value}
        if action == "plan_edit":
            return self._edit(data)
        if action == "plan_candidates":
            return self._candidates(data)
        if action == "plan_sources":
            return self._sources(data)
        if action == "plan_join_preview":
            return self._join_preview(data)
        if action == "plan_open_clip":
            return self._open_clip(data)
        if action == "plan_render":
            return self._render_start(data)
        if action == "plan_export_xml":
            return self._export_xml(data)
        if action == "plan_import":
            return self._import_premiere(data)
        if action == "plan_export_beauty":
            return self._export_beauty(data)
        if action == "plan_import_beauty":
            return self._import_beauty(data)
        return None

    # ---------------------------------------------------------------- Premiere round trip

    def _export_xml(self, data: dict) -> dict:
        """Write the timeline as it is now for Premiere (File > Import)."""
        name = _name(data)
        settings, plan, mp, _ = self._read_plan(name)
        out = Path(settings.output_root) / name / f"{name}.xml"
        try:
            xmlexport.export_xmeml(plan, mp, sources.footage_root(settings), out,
                                   path_of=sources.resolver(settings))
        except (OSError, ValueError) as e:
            raise UserError(f"Không xuất được file XML: {e}") from e
        subprocess.Popen(["explorer", "/select,", str(out)], creationflags=_NO_WINDOW)
        return {"path": str(out)}

    def _import_premiere(self, data: dict) -> dict:
        """Replace the timeline by the one the editor exported from Premiere."""
        name = _name(data)
        if self._busy_with(name):
            raise UserError(f"{self._busy_with(name)}, chưa nhập timeline được. Hãy chờ xong "
                            "hoặc bấm Dừng.")
        xml = Path(norm_path(data.get("path", "")))
        if not xml.is_file():
            raise UserError("Chưa chọn file XML, hoặc file không còn ở đó.")
        with self._edit_lock:
            settings, plan, mp, text = self._read_plan(name)
            cat = Catalog(settings.cache_db)
            try:
                clips = sources.active_clips(settings, cat.all())
            finally:
                cat.close()
            ff = FFmpeg(settings.ffmpeg_dir)
            have = [*mp.tracks, *mp.pool]
            known = {str(t.path).replace("\\", "/").lower(): t for t in have}
            try:
                tl = premiere.read_timeline(xml)
                new_plan, notes = premiere.build_plan(
                    tl, clips, sources.footage_root(settings), plan.request,
                    sources.resolver(settings), exact_paths=_multiple_sources(settings))
                frames = round(new_plan.total_s * new_plan.fps)
                new_mp, more = premiere.build_music(
                    tl, known, lambda p: music.measure_track(ff, p), frames, have)
            except premiere.ImportProblems as e:
                raise UserError("Chưa dựng được từ file Premiere này. Hãy sửa trong Premiere "
                                f"rồi xuất lại:\n{e}") from e
            # a timeline made by hand is one block: no beauty part, one round
            if new_plan.request.intro:
                new_plan = replace(new_plan, request=replace(new_plan.request, intro=None))
                notes = list(notes) + ["Nhập cả timeline đã thay phần mở đầu. Dùng Hoàn tác để lấy lại intro cũ."]
            new_plan = replace(new_plan, beauty_source=BEAUTY_PREMIERE,
                               rounds=[0] if new_plan.items else [])
            need = review.music_need(new_plan)
            if not new_mp.tracks:
                new_mp = music.fill(music.recount(mp, need), need, _music_seed(name))
            new_mp = music.recount(new_mp, need)
            stack = self._undo.setdefault(name, [])
            stack.append(text)
            del stack[:-UNDO_KEEP]
            self._write_plan(plan_file(settings, name), new_plan, new_mp)
            self._remember_intro(name, new_plan)
        return {"view": self._view(settings, name, new_plan, new_mp),
                "notes": [*tl.notes, *notes, *more],
                "summary": f"{len(new_plan.items)} clip, {len(new_mp.tracks)} bài nhạc"}

    @staticmethod
    def _require_beauty(plan: Plan) -> None:
        if not plan.request.beauty:
            raise UserError("Timeline này đã tắt Phần đẹp. Bật Phần đẹp và lập lại timeline "
                            "nếu muốn thay đổi phần mở đầu.")

    def _export_beauty(self, data: dict) -> dict:
        """Write only the beauty part for Premiere; the editor cuts it there."""
        name = _name(data)
        settings, plan, _mp, _ = self._read_plan(name)
        self._require_beauty(plan)
        if not plan.beauty_count:
            raise UserError("Timeline này chưa có phần đẹp (nó được nhập nguyên từ Premiere). "
                            "Hãy lập lại timeline, hoặc dùng “Xuất XML cho Premiere”.")
        head = review.refresh(replace(plan, items=plan.items[:plan.beauty_count], rounds=[]))
        out = Path(settings.output_root) / name / f"{name}_phan-dep.xml"
        try:
            xmlexport.export_xmeml(head, music.MusicPlan([], 0.0, 0.0),
                                   sources.footage_root(settings), out,
                                   path_of=sources.resolver(settings))
        except (OSError, ValueError) as e:
            raise UserError(f"Không xuất được file XML: {e}") from e
        subprocess.Popen(["explorer", "/select,", str(out)], creationflags=_NO_WINDOW)
        return {"path": str(out)}

    def _import_beauty(self, data: dict) -> dict:
        """Put the beauty part the editor made in Premiere at the head of the video and lay
        out the rounds after it anew."""
        name = _name(data)
        if self._busy_with(name):
            raise UserError(f"{self._busy_with(name)}, chưa nhập phần đẹp được. Hãy chờ xong "
                            "hoặc bấm Dừng.")
        xml = Path(norm_path(data.get("path", "")))
        if not xml.is_file():
            raise UserError("Chưa chọn file XML, hoặc file không còn ở đó.")
        with self._edit_lock:
            settings, plan, mp, text = self._read_plan(name)
            self._require_beauty(plan)
            cat = Catalog(settings.cache_db)
            try:
                clips = sources.active_clips(settings, cat.all())
                topics = set(plan.request.topics)
                footage = [c for c in clips if c.topic in topics]
            finally:
                cat.close()
            try:
                tl = premiere.read_timeline(xml)
                head, notes = premiere.build_plan(
                    tl, clips, sources.footage_root(settings), plan.request,
                    sources.resolver(settings), exact_paths=_multiple_sources(settings))
            except premiere.ImportProblems as e:
                raise UserError("Chưa dựng được phần đẹp từ file Premiere này. Hãy sửa trong "
                                f"Premiere rồi xuất lại:\n{e}") from e
            if not head.items:
                raise UserError("File Premiere này không có clip hình nào.")
            if tl.fps != plan.fps:
                raise UserError(f"Phần đẹp phải giữ tốc độ khung hình của video "
                                f"({float(plan.fps):.3f} fps); file này là {float(tl.fps):.3f} fps.")
            notes = [*tl.notes, *notes]
            if tl.music:
                notes.append("Nhạc trong file phần đẹp không được dùng; nhạc của video vẫn xếp "
                             "ở phần Nhạc bên dưới.")
            try:
                shared = SharedStore(settings.history_dir, settings.machine_name)
                ratings, last_used = shared.ratings(), shared.last_used()
            except OSError:
                ratings, last_used = {}, {}
            pairs = set(review.past_pairs(self._history(settings, name)))
            base = replace(plan, items=list(head.items), beauty_count=len(head.items),
                           beauty_source=BEAUTY_PREMIERE, rounds=[])
            new_plan = rebuild_rounds(base, footage, ratings, last_used, settings.weights,
                                      datetime.now(timezone.utc), past_pairs=pairs)
            if not new_plan.rounds:
                notes.append("Phần đẹp dài hơn thời lượng video nên video chỉ gồm phần đẹp, "
                             "không có lượt trộn nào.")
            need = review.music_need(new_plan)
            new_mp = music.fill(music.recount(mp, need), need, _music_seed(name))
            stack = self._undo.setdefault(name, [])
            stack.append(text)
            del stack[:-UNDO_KEEP]
            self._write_plan(plan_file(settings, name), new_plan, new_mp)
        return {"view": self._view(settings, name, new_plan, new_mp), "notes": notes,
                "summary": f"Phần đẹp {len(head.items)} clip, sau đó {len(new_plan.rounds)} "
                           "lượt trộn"}

    def _remember_intro(self, name: str, plan: Plan) -> None:
        form = self.memory.get("form", {})
        if form.get("name") == name:
            self.memory.set("form", {**form, "intro": intro.public(plan.request.intro),
                                     "lighting": plan.request.lighting,
                                     "dissolve_s": plan.request.dissolve_s})

    def _edit(self, data: dict) -> dict:
        name = _name(data)
        if self._busy_with(name):
            raise UserError(f"{self._busy_with(name)}, chưa sửa timeline được. Hãy chờ xong "
                            "hoặc bấm Dừng.")
        op = str(data.get("op", ""))
        with self._edit_lock:
            settings, plan, mp, text = self._read_plan(name)
            path = plan_file(settings, name)
            stack = self._undo.setdefault(name, [])
            selected: list[int] = []
            if op == "undo":
                if not stack:
                    raise UserError("Không còn thao tác nào để hoàn tác.")
                path.write_text(stack.pop(), encoding="utf-8")
                settings, plan, mp, _ = self._read_plan(name)
                self._remember_intro(name, plan)
                return {"view": self._view(settings, name, plan, mp), "selected": []}
            try:
                plan, mp, selected = self._apply(op, data, settings, name, plan, mp)
            except review.EditError as e:
                raise UserError(str(e)) from e
            stack.append(text)
            del stack[:-UNDO_KEEP]
            self._write_plan(path, plan, mp)
            if op in ("intro", "lighting"):
                self._remember_intro(name, plan)
        return {"view": self._view(settings, name, plan, mp), "selected": selected}

    def _apply(self, op: str, data: dict, settings: Settings, name: str, plan: Plan,
               mp: music.MusicPlan) -> tuple[Plan, music.MusicPlan, list[int]]:
        selected: list[int] = []
        indices = data.get("indices") or []
        if op == "lighting":
            try:
                value = lighting.controls(data.get("lighting"))
            except ValueError as e:
                raise UserError(str(e)) from e
            items = plan.items
            if value and value["mode"] == "ai" and value.get("skip"):
                active = {i.clip_id for i in items}
                kept = [k for k in value["skip"] if k in active]
                if kept:
                    value["skip"] = kept
                else:
                    value.pop("skip")
            if value and value["mode"] == "auto" and any(not lighting.valid_luma(i.source_luma) for i in items):
                levels = {r.clip_id: r.mean_luma for r in self._eligible(settings, plan)}
                items = [i if lighting.valid_luma(i.source_luma)
                         else replace(i, source_luma=levels.get(i.clip_id)) for i in items]
            return replace(plan, items=items, request=replace(plan.request, lighting=value)), mp, []
        if op == "intro":
            self._require_beauty(plan)
            if not plan.beauty_count:
                raise UserError("Chưa có clip trong Phần đẹp để thêm intro.")
            options = intro_ui.prepare(settings, data)
            return replace(plan, request=replace(plan.request, intro=options)), mp, []
        if op == "move":
            to = int(data.get("to", -1))
            plan = review.move_items(plan, indices, to)
            chosen = sorted({int(i) for i in indices})
            first = sum(1 for i in range(to) if i not in set(chosen))
            selected = list(range(first, first + len(chosen)))
        elif op == "shuffle":
            pairs = review.past_pairs(self._history(settings, name))
            plan = review.shuffle_items(plan, indices, int(time.time() * 1000) % 2**31, pairs)
            selected = sorted({int(i) for i in indices})
        elif op == "replace":
            index = int(data.get("index", -1))
            plan = self._replace(settings, plan, index, str(data.get("clip", "")))
            selected = [index]
        elif op == "beauty":
            self._require_beauty(plan)
            plan = self._pick_beauty(settings, name, plan, data.get("clips") or [])
            need = review.music_need(plan)   # the video may have got longer
            mp = music.fill(music.recount(mp, need), need, _music_seed(name))
        elif op == "m_move":
            mp = review.move_track(mp, data.get("i"), int(data.get("to", -1)), 0.0)
        elif op == "m_remove":
            mp = review.remove_track(mp, data.get("i"), 0.0)
        elif op == "m_add":
            mp = review.add_track(mp, data.get("pool"), 0.0)
        elif op == "m_join":
            mp = review.set_join(mp, data.get("i"), 0.0, cut_tail=data.get("cut_tail"),
                                 xfade=data.get("xfade"), cut_head=data.get("cut_head"))
        else:
            raise UserError(f"Không có thao tác sửa: {op}")
        # the video length may have changed (a shorter replacement clip)
        return plan, music.recount(mp, review.music_need(plan)), selected

    def _eligible(self, settings: Settings, plan: Plan) -> list:
        """The usable sources of the plan's folders (scored, 4K, not rejected)."""
        try:
            cat = Catalog(settings.cache_db)
            try:
                clips = sources.active_clips(settings, cat.by_topics(plan.request.topics))
            finally:
                cat.close()
        except (OSError, ValueError, sqlite3.Error):
            return []
        try:
            ratings = SharedStore(settings.history_dir, settings.machine_name).ratings()
        except OSError:
            ratings = {}
        return eligible_clips(plan.request.topics, clips, ratings, settings.weights)

    def _pool(self, settings: Settings, plan: Plan) -> dict[str, str]:
        """id -> file name of every usable source (for the count of repeats)."""
        return {r.clip_id: Path(r.rel_path.replace("\\", "/")).name
                for r in self._eligible(settings, plan)}

    def _eligible_unused(self, settings: Settings, plan: Plan, index: int) -> list:
        """Clips that may replace item ``index``: not yet in its beauty part or round."""
        have = review.section_ids(plan, index)
        return [r for r in self._eligible(settings, plan) if r.clip_id not in have]

    def _sources(self, data: dict) -> dict:
        """Every usable source once, and the ones that now open the video (in order)."""
        name = _name(data)
        settings, plan, _mp, _ = self._read_plan(name)
        self._require_beauty(plan)
        used = review.used_in(self._history(settings, name))
        rows = sorted(self._eligible(settings, plan),
                      key=lambda r: (r.topic.lower(), r.rel_path.lower()))
        known = {r.clip_id for r in rows}
        head = [it.clip_id for it in plan.items[:plan.beauty_count]]
        return {"picked": [c for c in dict.fromkeys(head) if c in known],
                "source": plan.beauty_source, "want_s": float(plan.request.duration_s),
                "clips": [{"id": r.clip_id, "file": Path(r.rel_path.replace("\\", "/")).name,
                           "topic": r.topic, "usable": _usable(r),
                           "used": used.get(r.clip_id, [])} for r in rows]}

    def _pick_beauty(self, settings: Settings, name: str, plan: Plan, clip_ids) -> Plan:
        """The plan with the ticked sources as its opening and the rounds laid out anew."""
        if not isinstance(clip_ids, list):
            raise UserError("Danh sách nguồn đã tích không hợp lệ.")
        cat = Catalog(settings.cache_db)
        try:
            footage = sources.active_clips(settings, cat.by_topics(plan.request.topics))
        finally:
            cat.close()
        try:
            shared = SharedStore(settings.history_dir, settings.machine_name)
            ratings, last_used = shared.ratings(), shared.last_used()
        except OSError:
            ratings, last_used = {}, {}
        pairs = set(review.past_pairs(self._history(settings, name)))
        try:
            return pick_beauty(plan, [str(c) for c in clip_ids], footage, ratings, last_used,
                               settings.weights, datetime.now(timezone.utc), past_pairs=pairs)
        except ValueError as e:
            raise UserError(f"Có nguồn đã tích không còn dùng được ({e}). Hãy mở lại bảng "
                            "chọn nguồn rồi tích lại.") from e

    def _candidates(self, data: dict) -> dict:
        name = _name(data)
        settings, plan, _mp, _ = self._read_plan(name)
        used = review.used_in(self._history(settings, name))
        try:
            index = int(data.get("index", 0))
        except (TypeError, ValueError):
            index = 0
        rows = self._eligible_unused(settings, plan, index)
        rows.sort(key=lambda r: (len(used.get(r.clip_id, [])), -(r.tech_score or 0.0), r.clip_id))
        note = ""
        if not rows and index >= plan.beauty_count:
            note = "Lượt này đã có đủ mọi clip của footage, không còn clip nào để đổi."
        return {"total": len(rows), "note": note, "clips": [
            {"id": r.clip_id, "file": Path(r.rel_path.replace("\\", "/")).name, "topic": r.topic,
             "usable": _usable(r), "used": used.get(r.clip_id, [])}
            for r in rows[:CANDIDATES_MAX]]}

    def _replace(self, settings: Settings, plan: Plan, index: int, clip_id: str) -> Plan:
        rec = next((r for r in self._eligible_unused(settings, plan, index)
                    if r.clip_id == clip_id), None)
        if rec is None:
            raise UserError("Clip thay thế không dùng được (đã có trong phần này của video "
                            "hoặc không còn trong danh sách clip).")
        return review.replace_item(plan, index, rec, (rec.tech_score or 0.0) / 100.0)

    def _join_preview(self, data: dict) -> dict:
        name = _name(data)
        settings, _plan, mp, _ = self._read_plan(name)
        try:
            i = int(data.get("i", -1))
        except (TypeError, ValueError):
            i = -1
        if not 0 <= i < len(mp.tracks) - 1:
            raise UserError("Không có chỗ nối này.")
        a, b = mp.tracks[i], mp.tracks[i + 1]
        key = hashlib.sha1(json.dumps([music.track_to_dict(a), music.track_to_dict(b)],
                                      ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
        out = self._home / "cache" / "preview" / f"{key}.m4a"
        if key not in self._previews or not out.is_file():
            try:
                self._previews[key] = music.build_join_preview(FFmpeg(settings.ffmpeg_dir), a, b, out)
            except FFmpegError as e:
                raise UserError(f"Không tạo được đoạn nghe thử: {e}. Kiểm tra hai file nhạc "
                                f"còn ở chỗ cũ không: {a.path.name}, {b.path.name}") from e
        return {"url": f"/media/join/{key}.m4a", "at": self._previews[key],
                "from": a.path.name, "to": b.path.name}

    def _open_clip(self, data: dict) -> dict:
        name = _name(data)
        settings, plan, _mp, _ = self._read_plan(name)
        if data.get("clip"):   # a source of the picker: it need not be in the timeline
            item = next((r for r in self._eligible(settings, plan)
                         if r.clip_id == str(data["clip"])), None)
            if item is None:
                raise UserError("Nguồn này không còn trong danh sách clip.")
        else:
            try:
                item = plan.items[int(data.get("index", -1))]
            except (IndexError, TypeError, ValueError):
                raise UserError("Clip không còn trong timeline.") from None
        # Validate the binding even if a previous render left a local copy.
        try:
            original = sources.resolver(settings)(item.rel_path)
        except ValueError as e:
            raise UserError(str(e)) from e
        src = sources.cache_dir(settings, name) / sources.local_name(item)
        if not src.is_file():
            src = original
        if not src.is_file():
            raise UserError(f"Không đọc được file nguồn: {src}. Kiểm tra ổ đĩa, kết nối mạng và "
                            "danh sách thư mục footage trong Cài đặt.")
        os.startfile(str(src))  # noqa: S606 - a footage file of the library, opened in the player
        return {}

    def _render_args(self, name: str, data: dict) -> list[str] | dict:
        """The checks before a render: the command line, or the question the page asks first."""
        settings, plan, mp, _ = self._read_plan(name)
        if not plan.items:
            raise UserError("Timeline không có clip nào.")
        resolve = sources.resolver(settings)
        try:
            for rel in {it.rel_path for it in plan.items}:
                resolve(rel)
        except ValueError as e:
            raise UserError(str(e)) from e
        intro_ui.check(plan)
        need = review.music_need(plan)
        if mp.total_s + 1e-6 < need:
            raise UserError(f"Nhạc còn thiếu {need - mp.total_s:.0f} giây so với video. Hãy thêm "
                            "bài nhạc ở phần Nhạc rồi dựng lại.")
        # the rule of a video: no source is shown more than one time more often than another
        bal = review.balance(plan, self._pool(settings, plan))
        if not bal["even"] and not data.get("uneven_ok"):
            return {"uneven": True, "balance": bal}
        folder = Path(settings.output_root) / name
        done = (folder / f"{name}.mp4").is_file() and _report_passed(folder / f"{name}_baocao.txt")
        if done and not data.get("overwrite"):
            return {"exists": True}
        args = ["render", str(plan_file(settings, name))]
        if plan.shortfall_s > 0:
            args.append("--allow-short")
        if done:
            args.append("--overwrite")
        workers = render_workers_of(read_raw_config(self._config))
        if workers > 1:
            args += ["--workers", str(workers)]
        return args

    def _render_start(self, data: dict) -> dict:
        """Render now, or (a render is running) wait in the queue."""
        name = _name(data)
        with self._queue_lock:
            if self.render_job.running and self._rendering == name:
                raise UserError(f"“{name}” đang được dựng.")
            if any(q["name"] == name for q in self._queue):
                raise UserError(f"“{name}” đã có trong hàng chờ.")
            got = self._render_args(name, data)
            if isinstance(got, dict):
                return got
            if self.render_job.running:
                self._queue.append({"name": name, "overwrite": bool(data.get("overwrite")),
                                    "uneven_ok": bool(data.get("uneven_ok"))})
                self._save_queue()
                return {"queued": True, "position": len(self._queue)}
            self._begin_render(name, got)
        return {}

    def _save_queue(self) -> None:
        self.memory.set("queue", [dict(q) for q in self._queue])

    def _begin_render(self, name: str, args: list[str]) -> None:
        if not self.render_job.begin(f"Dựng video “{name}”"):
            raise UserError("Đang dựng một video khác.")
        self._rendering = name
        self._queue_paused = False
        threading.Thread(target=self._run_render, args=(name, args), daemon=True).start()

    def _run_render(self, name: str, args: list[str]) -> None:
        job = self.render_job
        try:
            job.set_stage("Đang chuẩn bị dựng ...")
            rc, lines = run_cli(job, args, self._config)
            self._videos = (0.0, [])
            if rc == 0:
                result, message = "ok", "Video đã dựng xong và ĐẠT kiểm tra."
            elif rc == -1:
                result = "cancelled"
                message = ("Đã dừng. Mở lại màn hình Duyệt và bấm “Dựng video” "
                           "để làm tiếp từ chỗ đã xong.")
            else:
                result, message = "fail", error_text(lines, "Dựng video không thành công.")
        except Exception as e:  # noqa: BLE001 - the page must always get a result
            result, message = "fail", f"Lỗi không mong muốn: {type(e).__name__}: {e}"
        # Record completion and hand off to the next job as one transition. A
        # quick successor must never overwrite the finished job's status.
        with self._queue_lock:
            job.finish(result, message)
            self._note_done(name, result, message)
            self._next_in_queue(stopped=result == "cancelled")

    def _note_done(self, name: str, result: str, message: str) -> None:
        with self._queue_lock:
            self._queue_done.append({"name": name, "result": result, "message": message,
                                     "when": time.time()})
            del self._queue_done[:-QUEUE_DONE_KEEP]

    def _next_in_queue(self, stopped: bool = False) -> None:
        """Start the first waiting video that can be rendered. A render the editor stopped
        holds the queue; a failed one does not: the videos after it are still made."""
        with self._queue_lock:
            if stopped:
                self._queue_paused = bool(self._queue)
                return
            while self._queue and not self.render_job.running:
                nxt = self._queue.pop(0)
                self._save_queue()
                try:
                    got = self._render_args(nxt["name"], nxt)
                except UserError as e:
                    self._note_done(nxt["name"], "fail", str(e))
                    continue
                if isinstance(got, dict):   # the timeline was changed while it waited
                    self._note_done(nxt["name"], "fail", "Timeline đã đổi trong lúc chờ và cần "
                                    "xác nhận lại. Mở màn hình Duyệt rồi bấm Dựng video.")
                    continue
                self._begin_render(nxt["name"], got)
            self._queue_paused = False

    def _queue_post(self, action: str, data: dict) -> dict | None:
        if action not in ("queue_remove", "queue_move", "queue_resume"):
            return None
        with self._queue_lock:
            if action == "queue_resume":
                self._next_in_queue()
                return {}
            name = str(data.get("name", ""))
            at = next((i for i, q in enumerate(self._queue) if q["name"] == name), None)
            if at is None:
                raise UserError(f"“{name}” không còn trong hàng chờ.")
            item = self._queue.pop(at)
            if action == "queue_move":
                try:
                    to = max(0, min(len(self._queue), int(data.get("to", 0))))
                except (TypeError, ValueError):
                    to = at
                self._queue.insert(to, item)
            self._queue_paused = self._queue_paused and bool(self._queue)
            self._save_queue()
        return {}

    def queue_state(self) -> dict:
        with self._queue_lock:
            return {"render": self.render_job.snapshot(), "rendering": self._rendering,
                    "queue": [{"name": q["name"]} for q in self._queue],
                    "queue_paused": self._queue_paused, "queue_done": list(self._queue_done)}

    # ---------------------------------------------------------------- files for the page

    def get(self, path: str) -> tuple[bytes, str, str] | None:
        """Extra GET routes: (body, content type, Cache-Control) or None for 404."""
        if path.startswith("/intro-assets/"):
            return self.intro_files.get(path)
        m = _THUMB_RE.fullmatch(path)
        if m:
            try:
                settings = load_settings(self._config)
            except (OSError, KeyError, ValueError):
                return None
            body = self._thumb(m.group(1), settings)
            # several sources: a clip whose source was removed must stop showing soon
            policy = "max-age=3600" if _multiple_sources(settings) else "max-age=86400"
            return (body, "image/jpeg", policy) if body else None
        m = _JOIN_RE.fullmatch(path)
        if m:
            try:
                return ((self._home / "cache" / "preview" / f"{m.group(1)}.m4a").read_bytes(),
                        "audio/mp4", "no-store")
            except OSError:
                return None
        return None

    def _thumb(self, clip_id: str, settings: Settings | None = None) -> bytes | None:
        """Small still of a clip, taken once from its original on the NAS (one frame is
        read) and kept in the app folder."""
        f = self._home / "cache" / "thumbs" / f"{clip_id}.jpg"
        try:
            settings = settings or load_settings(self._config)
            config = tuple((str(lib.root), lib.key) for lib in sources.libraries(settings))
            # An old JPEG must not survive a source removal in the picker: with several
            # sources the clip is checked against the catalog once per configuration.
            if not _multiple_sources(settings) or self._thumb_ok.get(clip_id) == config:
                try:
                    return f.read_bytes()
                except OSError:
                    pass
            cat = Catalog(settings.cache_db)
            try:
                rec = cat.get(clip_id)
            finally:
                cat.close()
            if rec is None:
                return None
            clone = sources.resolver(settings)(rec.rel_path)
            self._thumb_ok[clip_id] = config
            try:
                return f.read_bytes()
            except OSError:
                pass
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f"{clip_id}.{threading.get_ident()}.tmp.jpg")
            at = max(0.0, min(rec.duration / 2, rec.duration - 1.0))
            with self._thumb_gate:
                r = subprocess.run(
                    [str(FFmpeg(settings.ffmpeg_dir).ffmpeg), "-hide_banner", "-loglevel", "error",
                     "-nostdin", "-y", "-ss", f"{at:.3f}", "-i", str(clone), "-frames:v", "1",
                     "-vf", f"scale={THUMB_WIDTH}:-2", "-q:v", "5", str(tmp)],
                    capture_output=True, creationflags=_NO_WINDOW, timeout=90)
            if r.returncode != 0 or not tmp.is_file():
                tmp.unlink(missing_ok=True)
                return None
            os.replace(tmp, f)
            return f.read_bytes()
        except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.TimeoutExpired):
            return None
