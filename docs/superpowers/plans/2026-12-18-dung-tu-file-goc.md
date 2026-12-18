# Dựng từ file gốc Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove the clone (mezzanine) step: render machines copy the original footage of a video from the NAS to a local folder and render from those copies.

**Architecture:** The catalog no longer needs `clone_rel`. A new `sources` module maps a clip to its NAS path (with a per-machine prefix remap) and to its local file name; a new `fetch` module copies the files. `cmd_render` fetches first, then every picture reader (`render`, `verify`) takes the local folder. Decoding is chosen per file from a probe (GPU for 4:2:0 H.264 8-bit / HEVC, CPU otherwise).

**Tech Stack:** Python 3.13, ffmpeg (Vulkan / CUDA), pytest. Tests: `.venv/Scripts/python.exe -m pytest -q` with `PIANOFLOW_FFMPEG_DIR="D:/Tool rend video/dist/PianoFlow-DungVideo-0.6.0/ffmpeg"`.

**Spec:** `docs/design/2026-12-18-dung-tu-file-goc.md`

## Global Constraints

- The NAS is read-only for the app: never write, delete or rename a source file.
- User-facing text is Vietnamese and never says "clone".
- `clone_root` stays a required key of `config.toml`; columns `clone_rel`, `clone_failed` stay in the catalog schema; `PlanItem.clone_rel` stays in the plan JSON (may be "").
- Output settings unchanged (4K HEVC Main10, 40M / 45M).
- Deletion happens only inside `<source_cache>/<video name>/`.

## Review Focus

- A copy interrupted mid-file must never be taken for a finished file (`.part` + size check).
- Disk-space refusal must come before any copying, with both needs counted when cache and output share a drive.
- Sub-store clips (absolute server paths `Y:/…`) on a machine that sees the NAS as `W:/…`.
- A segment mixing CPU-decoded and GPU-decoded inputs, on both backends.
- A timeline saved by 0.6.0 (items with `clone_rel`, clips maybe gone from the catalog).

---

### Task 1: Catalog, planner and server without clones

**Files:** Modify `planner.py`, `catalog.py`, `catalogsync.py`, `techscore.py`, `premiere.py`, `cli.py`, `app/server_app.py`, `app/static/server.html`; delete `clone.py`, `tests/test_clone.py`; tests in `test_planner.py`, `test_catalog.py`, `test_catalogsync.py`, `test_techscore.py`, `test_premiere.py`, `test_cli.py`, `test_app.py`.

**Interfaces — Produces:**
- `planner.eligible_clips`: no `clone_rel` condition; `item_for` stores `rec.clone_rel or ""`.
- `Catalog.remove_missing(seen, topics)`: drops every unseen row; `Catalog.topic_counts() -> {topic: (known, scored)}`; `needs_clone`, `clear_clone_failed` removed.
- `catalogsync.topic_stats`: rows `WHERE tech_score IS NOT NULL`; `CatalogStats(total, scored)` with `waiting = total - scored`; `_merged_rows` keeps the first copy of a duplicate file unless only the later one is scored.
- `techscore.score_catalog(ff, catalog, root, log) -> int`: always reads `root / rel_path`.
- CLI: `clone` command and `score --from-source` removed.
- `server_app`: run = scan → score → publish; `NIGHT_START_H`, `NIGHT_END_H`, `in_night_window` live in `server_app`; state `stats = {total, scored, waiting}`; folder rows carry `scored` instead of `cloned`.

- [ ] Step 1: tests first — `test_planner`: a scored clip with `clone_rel=None` is eligible; `test_catalog`: `remove_missing` drops an unseen row that has `clone_rel`; `test_techscore`: `score_catalog` scores a clip with no clone from `root`; `test_catalogsync`: `topic_stats` counts a scored clip without clone, `catalog_stats` returns `(total, scored)`; `test_premiere`: a record without `clone_rel` imports without problem; `test_cli`: `main(["clone", …])` exits with argparse error (SystemExit 2); `test_app`: server run calls exactly `scan`, `score`, `publish`.
- [ ] Step 2: run, expect failures. Step 3: implement. Step 4: full suite green. Step 5: commit `feat(catalog): clips are usable without a clone; the server only scans and scores`.

### Task 2: Source paths

**Files:** Create `src/pianoflow/sources.py`, `tests/test_sources.py`; modify `config.py`, `cli.py`, `app/review_api.py`, `tests/test_config.py`.

**Interfaces — Produces:**
- `Settings.source_cache: Path | None` (optional key `source_cache`).
- `sources.nas_path(rel_path: str, server_root: Path, local_root: Path | None) -> Path`: `full = server_root / rel_path` (an absolute `rel_path` stays itself). With `local_root` whose last folder name occurs (case-insensitive) among the folders of `full`: `local_root / <the part after the last such folder>`. Otherwise, relative `rel_path` → `local_root / rel_path`; absolute → unchanged. `local_root=None` → `full`.
- `sources.footage_root(settings) -> Path`: `nas_path("", server_root, settings.library_root)` where `server_root = catalogsync.source_root(settings.shared_dir, settings.library_root)`; used for XML export and Premiere import instead of `source_root(...)`.
- `sources.local_name(item) -> str`: `f"{item.clip_id}{suffix of rel_path, lower-case}"`.
- `sources.cache_dir(settings, name) -> Path`: `(settings.source_cache or settings.output_root / "_nguon-tam") / name`.

- [ ] Tests: `nas_path("Bavaria/a.mp4", Path("Y:/4K Piano"), Path("W:/4K Piano")) == Path("W:/4K Piano/Bavaria/a.mp4")`; `nas_path("Y:/4K Piano/Alps/Alps/b.mov", Path("Y:/4K Piano"), Path("W:/4K Piano")) == Path("W:/4K Piano/Alps/Alps/b.mov")`; `nas_path("Y:/Khac/b.mov", …, Path("W:/4K Piano")) == Path("Y:/Khac/b.mov")`; `nas_path("a.mp4", Path("Y:/Lib"), Path("W:/Kho")) == Path("W:/Kho/a.mp4")`; `nas_path("a.mp4", Path("Y:/Lib"), None) == Path("Y:/Lib/a.mp4")`; `local_name` of `rel_path="T/Clip A.MOV"`, `clip_id="ab12"` is `"ab12.mov"`; `cache_dir` default and with `source_cache`.
- [ ] Implement, suite green, commit `feat(sources): NAS path of a clip per machine, local cache names`.

### Task 3: Fetch step

**Files:** Create `src/pianoflow/fetch.py`, `tests/test_fetch.py`; modify `cli.py` (`cmd_render`), `tests/test_cli.py`.

**Interfaces — Produces:**
- `class FetchError(RuntimeError)` (Vietnamese message).
- `@dataclass FetchJob: src: Path; dst: Path; size: int | None` (`size` = catalog size, None when unknown).
- `fetch.jobs(plan, cache: Path, nas_of: Callable[[PlanItem], Path], sizes: dict[str, int]) -> list[FetchJob]`: one per distinct `clip_id`, in timeline order.
- `fetch.fetch(jobs, *, reserve: dict[Path, int] | None = None, on_progress: Callable[[float, str], None] | None = None, cancel: threading.Event | None = None, copy_chunk: int = 8 * 2**20) -> FetchStats(copied: int, reused: int, bytes_copied: int)`.
  - Pre-check, before any copy: every `src` is a file (else FetchError naming up to 5 missing files and their count; when no source at all is reachable: "Không truy cập được thư mục footage trên NAS: …"); `src` size ≠ `job.size` (when not None) → FetchError "… đã thay đổi so với danh mục. Hãy quét lại ở máy chủ rồi lập lại timeline."; free space on the cache drive < bytes still to copy + `reserve` for that drive + `MARGIN_BYTES = 10 * 10**9` → FetchError "Không đủ dung lượng …: cần X GB, còn Y GB".
  - A `dst` whose size equals the source size is reused. Copy goes to `dst.name + ".part"`, then `os.replace`. On cancel: remove the `.part`, raise `ffmpeg.Cancelled`. On OSError mid-copy: remove the `.part`, FetchError "Mất kết nối tới NAS hoặc lỗi đĩa khi chép …; các file đã chép xong được giữ lại."
  - Progress label: `"Đang tải nguồn {done_gb:.1f}/{total_gb:.1f} GB ({speed:.0f} MB/s, còn khoảng {eta})"`.
  - `reserve` maps a folder to bytes other steps need there; only folders on the same drive as the cache are added to the need.
- `cmd_render`: after the music check and before backend detection: `cache = sources.cache_dir(settings, req.name)`; fetch with `reserve={out_dir: DISK_FACTOR * estimate_output_bytes(total)}`, progress printed through `_Progress`; FetchError → `say("Lỗi: …")`, `EXIT_ERR`; every later step gets `cache` in place of `clone_root`. After a passed report (both ĐẠT branches): remove `cache` (only when it is a direct child of the cache root). Kept on failure or cancel.

- [ ] Tests (`test_fetch.py`, plain files, no ffmpeg): copies and returns stats; reuses a same-size file; re-copies a wrong-size file; a leftover `.part` is overwritten; missing source → FetchError listing the name, nothing copied; catalog size mismatch → FetchError; not enough space (monkeypatch `shutil.disk_usage`) → FetchError before any copy; cancel mid-copy leaves no `.part` and no `dst`; a clip used twice in the plan → one job. `test_cli`: render fetches into `<output>/_nguon-tam/<name>` and removes it after ĐẠT; keeps it when the report fails.
- [ ] Implement, suite green, commit `feat(fetch): copy the originals of a video from the NAS before rendering`.

### Task 4: Render and verify from the local originals

**Files:** Modify `render.py`, `verify.py`, `cli.py`, `spec.py`; tests `test_render.py`, `test_verify.py`, `test_dryrun.py`.

**Interfaces — Produces:**
- `SegPiece.path` (renamed from `clone_path`); `split_segments(plan, src_root, …)`, `render_plan(ff, plan, src_root, …)`, `verify.color_selftest(ff, plan, src_root, …)`, `verify.render_vmaf_reference(ff, plan, src_root, …)`: the file of an item is `Path(src_root) / sources.local_name(item)`.
- `render.gpu_decodable(codec: str, pix_fmt: str) -> bool`: True for `h264` with `yuv420p`/`yuvj420p`, and `hevc` with `yuv420p`/`yuvj420p`/`yuv420p10le`; else False.
- `render.probe_decode(ff, path) -> bool` (gpu_decodable of the file; False when the probe fails), cached per path during a render.
- `segment_args(seg, plan, lut, backend, out, tags=None, encoder_args=None, gpu: dict[Path, bool] | None = None)`: an input whose `gpu[path]` is False gets no `-hwaccel` and no `-threads 1` (missing key = GPU, as today). Vulkan: the filter chain is unchanged (libplacebo uploads the frames). cuda_cpu: a CPU input skips `scale_cuda`/`hwdownload` and scales on the CPU to 3840x2160 p010le before the colour `zscale`, whose `rangein` comes from the file (`full` for `yuvj*` or `color_range=pc`, else `limited`).
- `_render_segment`: on FFmpegError with at least one GPU input, retry once with every input CPU-decoded; error only if that fails too.
- `RENDER_VERSION = 4`. Messages say "file nguồn" (`"Không đọc được file nguồn: {path}. Bấm dựng lại để tải lại nguồn."`).
- The read-speed warning in `render_plan` and the `CLONE_*` constants in `spec.py` are removed.
- `cmd_render`: `detect_backend` gets the first local file that is GPU-decodable; none → `detect_backend(ff, None)` tests filters + encoder on a `lavfi` colour source.

- [ ] Tests: `gpu_decodable` table (h264/yuv420p True, h264/yuv420p10le False, prores/yuv422p10le False, hevc/yuv420p10le True, hevc/yuv422p10le False); `segment_args` with one CPU and one GPU piece: `-hwaccel` appears once and `-threads 1` only before the GPU input (vulkan); e2e (ffmpeg): a plan mixing a ProRes 4:2:2 clip (`prores_ks`) and an H.264 8-bit clip renders on `vulkan` and on `cuda_cpu` with the right frame count; existing render/verify tests pass with files named `local_name(item)`; missing local file → message starts with `"Không đọc được file nguồn: "`.
- [ ] Measure `MAX_PIECES_PER_SEGMENT` with four `dist/_thu-goc/src` clips per segment (4× h264 376 Mbps, 4× ProRes); lower it if it fails; ledger the result.
- [ ] Suite green, commit `feat(render): render and verify from the original files, CPU decode where the GPU cannot`.

### Task 5: App, texts, guide

**Files:** Modify `app/review_api.py`, `app/render_app.py`, `app/static/render.html`, `app/static/review.js` (only where text says clone), `app/static/server.html`, `tools/portable/render/HUONG-DAN.txt`, `tools/portable/server/HUONG-DAN.txt`, `tools/portable/cli/*`, version files; tests `test_app.py`.

**Interfaces:**
- `_thumb` and `_open_clip`: local file `cache_dir(settings, name) / local_name(item)` when present (open clip), else `sources.nas_path(rel_path, server_root, settings.library_root)`; no clone lookups. Thumb unavailable → None as today.
- Render settings: fields `server_dir`, `output_root`, `library_root` ("Thư mục footage trên NAS (theo máy này)"), `source_cache` ("Thư mục chứa nguồn tạm", empty = default); `_save_settings` writes `source_cache` only when given.
- Version `0.7.0`.

- [ ] Tests: settings round trip with `source_cache`; `_thumb` reads from the NAS path (ffmpeg faked); no file under `app/static/` and no `HUONG-DAN*.txt` contains the word "clone" (case-insensitive).
- [ ] Implement, suite green, commit `feat(app): settings and texts for rendering from the originals; release 0.7.0`.

### Task 6: Real run and packages

- [ ] Real GPU render through the CLI from `W:/4K Piano` originals (test home `dist/_thu-0.7.0`): scan + score a small folder, plan 10 minutes, render; expect report ĐẠT and the cache folder removed. Record speeds.
- [ ] Build both packages 0.7.0 (`tools/build_portable.py`), check the packaged Python reports 0.7.0.
