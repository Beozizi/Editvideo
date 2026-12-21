"""Per-shot, editor-selected exposure. Never modify original media or gate exports."""
from __future__ import annotations

import math
from pathlib import Path
import statistics
import subprocess

from .sources import local_name


def controls(raw: dict | None) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or raw.get("mode") not in ("off", "auto", "manual", "ai"):
        raise ValueError("Chọn chế độ ánh sáng hợp lệ.")
    mode = raw["mode"]
    if mode == "off":
        return None
    value = raw.get("strength", {"ai":70, "auto":60, "manual":30}[mode])
    if type(value) is not int or not (-100 if mode == "manual" else 0) <= value <= 100:
        raise ValueError("Mức chỉnh ánh sáng nằm ngoài khoảng cho phép.")
    result = {"mode": mode, "strength": value}
    if mode == "ai":
        skip = raw.get("skip", [])
        if not isinstance(skip, list) or any(not isinstance(k, str) or not 0 < len(k) <= 128 for k in skip):
            raise ValueError("Danh sách clip giữ ánh sáng gốc không hợp lệ.")
        if skip:
            result["skip"] = list(dict.fromkeys(skip))
    return result


def valid_luma(y) -> bool:
    return type(y) in (int, float) and 0.0 <= y <= 1.0


def gamma(settings: dict | None, y: float | None, ai_gamma=None, clip_id=None) -> float:
    """Map channel x to x ** (1/gamma). Endpoints are pinned, no flat lift.

    Apply one stable curve to a whole shot, including its portion in other
    render segments. No matching to a particular shot or external palette.
    """
    if not settings or settings["mode"] == "off":
        return 1.0
    amount = settings["strength"]
    if settings["mode"] == "ai":
        if (clip_id in settings.get("skip", ()) or type(ai_gamma) not in (float, int)
                or not .80 <= ai_gamma <= 1.42):
            return 1.
        return ai_gamma ** (amount/100.)
    if settings["mode"] == "manual":
        return 2.0 ** (amount / 200.0)
    if not valid_luma(y) or y <= .01 or y >= .45:
        return 1.0
    return min(1.45, math.log(y) / math.log(.45)) ** (amount / 100.0)


def _sample(ff, path: Path, item) -> float | None:
    """Older timelines without an analysis cache: use the downloaded copy."""
    samples = []
    for frac in (.2, .5, .8):
        at = item.src_in + frac * (item.src_out - item.src_in)
        try:
            proc = subprocess.run(
                [str(ff.ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin",
                 "-ss", f"{at:.5f}", "-threads", "2", "-i", str(path),
                 "-vf", "scale=96:54:flags=area", "-frames:v", "1",
                 "-pix_fmt", "gray", "-f", "rawvideo", "-"],
                capture_output=True, timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            break
        if not proc.returncode and len(proc.stdout) == 96 * 54:
            samples.append(sum(proc.stdout) / (255.0 * len(proc.stdout)))
    return statistics.median(samples) if samples else None


def _prepare_ai(ff, plan, cache, log, light, settings):
    """Resolve once per source before splitting render segments. Never touch originals."""
    from . import light_cache
    from .catalog import Catalog
    import sqlite3
    skip = set(light.get("skip", ()))
    chosen = {i.clip_id: i for i in plan.items}
    wanted = {k for k in chosen if k not in skip and light["strength"]}
    records = {}
    if wanted and settings and Path(settings.cache_db).is_file():
        try:
            catalog = Catalog(settings.cache_db)
            try:
                for k in wanted:
                    rec = catalog.get(k)
                    if rec and rec.rel_path == chosen[k].rel_path:
                        records[k] = rec
            finally:
                catalog.close()
        except (ValueError, OSError, sqlite3.Error):
            records = {}
    values = light_cache.lookup(settings, records.values()) if records else {}
    todo = [k for k in chosen if k in wanted and k not in values]
    if wanted:
        log(f"AI ánh sáng dùng lại kết quả của {len(values)}/{len(wanted)} clip nguồn.")
    for index, k in enumerate(todo, 1):
        if index == 1 or index % 10 == 0 or index == len(todo):
            log(f"AI đang phân tích nguồn tạm trên máy ({index}/{len(todo)})…")
        path = cache / local_name(chosen[k])
        if k in records:
            values[k] = light_cache.analyze(ff, settings, records[k], path)
        else:
            # A project can outlive its catalog, e.g. when moved to another machine.
            from . import exposure_ai, techscore
            from .ffmpeg import Cancelled
            try:
                length = ff.probe(path).duration
                values[k] = exposure_ai.estimate(techscore.sample_frames(ff, path, length, n=5, size=(160,90)))
            except Cancelled:
                raise
            except Exception:
                values[k] = None
    for i in plan.items:
        i.ai_gamma = values.get(i.clip_id)
    lift = sum(v is not None and v > 1 for v in values.values())
    dim = sum(v is not None and v < 1 for v in values.values())
    log(f"AI theo từng clip ở mức {light['strength']}% · {lift} tăng sáng · {dim} giảm sáng · "
        f"{len(chosen)-lift-dim} giữ nguyên.")
    failed = sum(v is None for v in values.values())
    if failed:
        log(f"AI không đo được {failed} clip. Các clip này giữ ánh sáng gốc.")


def prepare(ff, plan, cache: Path, log, *, settings=None) -> None:
    light = controls(plan.request.lighting)
    if not light:
        return
    if light["mode"] == "ai":
        _prepare_ai(ff, plan, cache, log, light, settings)
        return
    if light["mode"] == "manual":
        log(f"Ánh sáng thủ công {light['strength']:+d} cho toàn bộ footage.")
        return
    levels = {it.clip_id: it.source_luma for it in plan.items if valid_luma(it.source_luma)}
    missing = {it.clip_id for it in plan.items} - levels.keys()
    if missing and light["strength"]:
        log(f"Đang đo ánh sáng cho {len(missing)} clip cũ từ bản tạm trên máy ...")
    for item in plan.items:
        if item.clip_id not in levels:
            levels[item.clip_id] = (_sample(ff, cache / local_name(item), item)
                                    if light["strength"] else None)
        item.source_luma = levels[item.clip_id]
    count = sum(gamma(light, y) > 1.0 for y in levels.values())
    log(f"Tự nâng sáng {count}/{len(levels)} clip nguồn ở mức {light['strength']}%.")
    skipped = sum(y is None for y in levels.values())
    if skipped and light["strength"]:
        log(f"Không đo được {skipped} clip, giữ ánh sáng gốc của các clip này.")
