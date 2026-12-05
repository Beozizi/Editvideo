# PianoFlow – Phase 1: Render Engine + CLI – Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Python package + CLI that scans the 4K Piano library, builds light HEVC clones, scores clips technically, plans a ≥3 h no-repeat video, builds the music bed, renders it on the GPU (Vulkan + libplacebo LUT), verifies it, and exports a Premiere-importable FCP7 XML.

**Architecture:** Pure-Python orchestration around the ffmpeg 9.1 *full* build (subprocess). A local SQLite catalog caches probe/score data; team-shared ratings and usage live in per-machine JSONL files in a shared folder. Rendering splits the plan into ~10-min segments (each one ffmpeg process, ≤ ~12 inputs, Vulkan decode → libplacebo → xfade_vulkan → hevc_vulkan), then concatenates by stream copy and muxes audio.

**Tech Stack:** Python 3.13, numpy, pytest, stdlib (sqlite3, tomllib, xml.etree, argparse, fractions). ffmpeg/ffprobe 9.1 full (gyan.dev) located via settings.

**Spec:** `docs/design/2026-12-05-4k-piano-render-design.md` (approved 2026-12-05). Read it before any task.

**Out of scope for Phase 1 (later plans):**
- Phase 2: clone-server service & nightly scheduling daemon; CLIP aesthetic/theme scoring and related-folder suggestions. The planner already accepts optional embeddings but works without them.
- Phase 3: desktop GUI (4 screens, opening-review strip with swap/drag), optional local SSD cache, packaging.

## Global Constraints

- Language/runtime: Python 3.13 on Windows 10/11; package name `pianoflow`, src layout `src/pianoflow/`.
- All pinned numbers live in `src/pianoflow/spec.py` (Task 1) and are imported, never re-typed:
  - `CLONE_BITRATE = "60M"`, clone = HEVC Main10 4K, original fps, no audio, `CLONE_MIN_PSNR = 40.0`
  - `OUT_BITRATE = "40M"`, `OUT_MAXRATE = "45M"`, output = 3840×2160 HEVC Main10 (p010le), VBR
  - `TRIM_HEAD_S = 0.5`, `TRIM_TAIL_S = 0.5`, `DISSOLVE_S = 1.0`, `MIN_CLIP_S = 4.0`
  - `OPENING_S = 900` (first 15 min), `DEFAULT_DURATION_S = 10800`, `SEGMENT_TARGET_S = 600`
  - `MUSIC_LUFS = -14.0`, `MUSIC_TRUE_PEAK = -1.0`, `MUSIC_XFADE_S = 3.0`, `FADE_IN_S = 2.0`, `FADE_OUT_S = 5.0`, audio AAC 320k 48 kHz stereo
  - `DURATION_TOL_S = 1.0`, `BLACK_MAX_S = 0.5`, `VMAF_MIN = 95.0`, `COLOR_UV_TOL = 2.0` (10-bit units)
  - `NIGHT_START_H = 22`, `NIGHT_END_H = 7`, `READ_WARN_MBPS = 60`
  - Normalisation clamps: `NORM_BRIGHTNESS_MAX = 0.08`, `NORM_TEMP_MAX_K = 600`
- **Every video frame on the Vulkan path must pass through `libplacebo`** (direct vulkan-decode→hevc_vulkan showed a chroma offset). LUT always `lut_type=normalized`.
- Clips with missing colour tags are treated as BT.709; P3-tagged clips are converted to BT.709 by libplacebo.
- A clip appears at most once per video. Never loop footage; report shortfall instead.
- Render machines never read the NAS for footage; they read `clone_root` (clone server share) only.
- Every user-facing message (CLI output, report text) is Vietnamese.
- Paths may contain non-ASCII (é, ô, Vietnamese), spaces and apostrophes.

## Review Focus

1. **Clone share drops mid-render** (clone server rebooted / SMB glitch) → render stops with a Vietnamese error naming the missing file; re-running resumes from the first unfinished segment. Test in Task 9.
2. **Broken or in-progress source files** (`.crdownload`, zero-byte, truncated mov, Premiere auto-save folders) → scan/clone skip them, log, continue with the rest. Tests in Task 3 and Task 5.
3. **Another machine is writing a shared JSONL line while we read** (partial last line) → reader ignores malformed lines, never crashes. Test in Task 6.
4. **Non-ASCII / apostrophe paths** (`Québec`, `Montréal`, `O'Hare view.mov`) → ffmpeg args, concat lists and XML `pathurl` all correct. Tests in Tasks 3, 9, 11.
5. **Not enough free disk for the output** (~54 GB for 3 h + segment temp) → render refuses up front with required vs free GB. Test in Task 9.

---

## File Structure

```
pyproject.toml                    # package, deps, pytest markers (gpu, slow)
.gitignore                        # vendor/, *.mp4 outputs, .venv, __pycache__
config.example.toml               # documented settings
src/pianoflow/__init__.py
src/pianoflow/spec.py             # pinned constants (Global Constraints)
src/pianoflow/config.py           # Settings, Weights, load_settings
src/pianoflow/ffmpeg.py           # FFmpeg wrapper: probe, run(progress, cancel), has_filter
src/pianoflow/catalog.py          # source discovery + SQLite Catalog + ClipRecord
src/pianoflow/techscore.py        # frame sampling, TechMetrics, tech_score
src/pianoflow/clone.py            # clone_args, build_clone, ReadThrottle, in_night_window, clone_all
src/pianoflow/shared.py           # SharedStore (per-machine JSONL ratings/usage)
src/pianoflow/planner.py          # PlanRequest, Plan, PlanItem, build_plan, (de)serialise
src/pianoflow/music.py            # Track, MusicPlan, measure/plan/build_audio
src/pianoflow/render.py           # Segment split, filter graphs, backends, render_plan
src/pianoflow/verify.py           # VerifyReport, color_selftest, verify_output, write_report
src/pianoflow/xmlexport.py        # export_xmeml
src/pianoflow/cli.py              # argparse entry: scan/clone/score/plan/render
tests/conftest.py                 # ff fixture, synthetic media factory, markers
tests/test_*.py                   # one per module
tools/bench_render.py             # real-4K throughput benchmark
```

---

### Task 1: Project scaffold, spec constants, settings, test fixtures

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `config.example.toml`, `src/pianoflow/__init__.py`, `src/pianoflow/spec.py`, `src/pianoflow/config.py`, `tests/conftest.py`, `tests/test_config.py`

**Interfaces:**
- Produces:
  - `spec.py`: every constant listed in Global Constraints, plus `VIDEO_EXT = {".mp4", ".mov", ".mxf"}`, `AUDIO_EXT = {".mp3", ".wav", ".flac", ".m4a"}`, `JUNK_SUFFIXES = {".crdownload", ".part", ".tmp"}`, `JUNK_DIR_NAMES = {"Adobe Premiere Pro Auto-Save"}`.
  - `config.py`:
    - `@dataclass(frozen=True) class Weights: tech: float = 1.0; aesthetic: float = 1.0; theme: float = 1.0; stars: float = 1.0; recency_half_life_days: float = 30.0; recency_floor: float = 0.3; min_tech_score: float = 40.0; same_fps_bonus: float = 1.05`
    - `@dataclass(frozen=True) class Settings: ffmpeg_dir: Path; library_root: Path; clone_root: Path; shared_dir: Path; cache_db: Path; output_root: Path; machine_name: str; nas_read_limit_mbps: float; weights: Weights`
    - `load_settings(path: Path) -> Settings` (tomllib; `machine_name` defaults to `socket.gethostname()`; relative paths resolved against the TOML's folder).
  - `tests/conftest.py`:
    - fixture `ff` (session): `FFmpeg(Path(os.environ["PIANOFLOW_FFMPEG_DIR"]))`; `pytest.skip` if unset or `ffmpeg.exe` missing.
    - fixture `make_clip(tmp_path)` → `(name: str, seconds: float, fps: str = "30000/1001", size: str = "640x360", pattern: str = "testsrc2", color: str | None = None) -> Path` generating a 10-bit HEVC (CPU `libx265`, `-pix_fmt yuv420p10le`) file with `-color_primaries/-color_trc/-colorspace bt709` tags; `pattern="black"` makes `color=black`.
    - fixture `make_tone(tmp_path)` → `(name: str, seconds: float, freq: int = 440, volume_db: float = -20) -> Path` (mp3).
    - markers registered in pyproject: `gpu` (needs NVIDIA Vulkan video), `slow`.

- [ ] **Step 1: `git init`, create venv with Python 3.13, `pip install -e .[dev]` (deps: numpy; dev: pytest).**
- [ ] **Step 2: Write failing test `tests/test_config.py::test_load_settings_resolves_relative_paths_and_defaults`** – writes a TOML with `clone_root = "clones"` and no `machine_name`/`[weights]`; asserts `s.clone_root == toml_dir / "clones"`, `s.machine_name == socket.gethostname()`, `s.weights.min_tech_score == 40.0`.
- [ ] **Step 3: Run `pytest tests/test_config.py -v`** → FAIL (module missing).
- [ ] **Step 4: Implement `spec.py`, `config.py`, `conftest.py`, `config.example.toml`** (example documents every key in Vietnamese comments; `nas_read_limit_mbps = 60`).
- [ ] **Step 5: Run `pytest -v`** → PASS.
- [ ] **Step 6: Commit** `git commit -m "chore: scaffold pianoflow package, spec constants, settings"`

---

### Task 2: ffmpeg wrapper

**Files:**
- Create: `src/pianoflow/ffmpeg.py`, `tests/test_ffmpeg.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class ProbeInfo: duration: float; fps: Fraction; width: int; height: int; codec: str; pix_fmt: str; transfer: str | None; primaries: str | None; bitrate: int | None; has_audio: bool`
  - `class FFmpegError(RuntimeError)` with `.stderr_tail: str` (last 40 lines).
  - `class Cancelled(Exception)`.
  - `class FFmpeg: def __init__(self, bin_dir: Path); ffmpeg: Path; ffprobe: Path; def probe(self, path: Path) -> ProbeInfo; def run(self, args: list[str], *, duration_s: float | None = None, on_progress: Callable[[float], None] | None = None, cancel: threading.Event | None = None) -> str` (returns stderr; prepends `-hide_banner -nostdin -y -progress pipe:1`; reports progress 0..1 from `out_time_us`/duration; on `cancel.set()` kills process and raises `Cancelled`; non-zero exit → `FFmpegError`); `def has_filter(self, name: str) -> bool` (cached `-filters` parse); `def has_encoder(self, name: str) -> bool`.
  - `"unknown"`/missing colour tags map to `None`. `fps` from `r_frame_rate`.

- [ ] **Step 1: Failing tests:**
  - `test_probe_reads_fps_size_duration(ff, make_clip)`: clip 3 s @ `"25/1"` 640x360 → `fps == Fraction(25)`, `width == 640`, `abs(duration-3) < 0.1`, `transfer == "bt709"`.
  - `test_run_reports_progress_and_raises_on_error(ff, tmp_path)`: generate 2 s testsrc to null with `duration_s=2` collects progress values ending ≥ 0.95; running with a non-existent input raises `FFmpegError` whose `stderr_tail` is non-empty.
  - `test_run_cancel(ff)`: 60 s testsrc encode; set event after 0.5 s from a timer thread → `Cancelled` raised within 3 s.
  - `test_has_filter(ff)`: `has_filter("libplacebo")` and `has_filter("xfade_vulkan")` True; `has_filter("nope")` False.
- [ ] **Step 2: Run `pytest tests/test_ffmpeg.py -v`** → FAIL.
- [ ] **Step 3: Implement `ffmpeg.py`** (subprocess with `creationflags=CREATE_NO_WINDOW`, UTF-8 decoding with `errors="replace"`, args passed as list – never `shell=True`).
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: ffmpeg wrapper with probe, progress, cancel`

---

### Task 3: Library discovery + SQLite catalog

**Files:**
- Create: `src/pianoflow/catalog.py`, `tests/test_catalog.py`

**Interfaces:**
- Consumes: `FFmpeg.probe`, `spec.VIDEO_EXT/JUNK_*`.
- Produces:
  - `iter_source_files(root: Path) -> Iterator[Path]` – recursive (max depth 3 below a topic folder), yields video files only; skips junk suffixes, zero-byte files, hidden files, any path containing a `JUNK_DIR_NAMES` folder.
  - `topic_of(path: Path, root: Path) -> str` – first folder under root.
  - `keywords_of(path: Path) -> list[str]` – lowercase tokens from the stem split on `-_ .`, dropping tokens that are digits, `4k`, `utc`, `hd`, `uhd`, `fps`, tokens ≤ 2 chars, and the trailing stock timestamp (`\d{4}(-\d{2}){5}`).
  - `clip_id_for(rel_path: str) -> str` – sha1 hex of the POSIX-style relative path, first 16 chars.
  - `@dataclass class ClipRecord: clip_id: str; rel_path: str; topic: str; size: int; mtime: float; duration: float; fps: Fraction; width: int; height: int; transfer: str | None; primaries: str | None; keywords: list[str]; tech_score: float | None = None; mean_luma: float | None = None; mean_u: float | None = None; mean_v: float | None = None; clone_rel: str | None = None; clone_failed: str | None = None; embedding: bytes | None = None`
  - `class Catalog: def __init__(self, db_path: Path); upsert(rec: ClipRecord) -> None; get(clip_id: str) -> ClipRecord | None; all() -> list[ClipRecord]; by_topics(topics: list[str]) -> list[ClipRecord]; topics() -> list[str]; needs_clone() -> list[ClipRecord]; needs_score() -> list[ClipRecord]`
  - `scan_library(ff: FFmpeg, root: Path, catalog: Catalog, log: Callable[[str], None]) -> ScanStats` (`@dataclass ScanStats: added: int; updated: int; unchanged: int; skipped: int`) – re-probes only when size/mtime changed; a probe failure logs `"Bỏ qua (không đọc được): <rel>"` and counts `skipped`.

- [ ] **Step 1: Failing tests:**
  - `test_iter_skips_junk(tmp_path)`: tree with `A/x.mp4`, `A/y.mov.crdownload`, `A/Adobe Premiere Pro Auto-Save/z.mp4`, `A/empty.mp4` (0 bytes), `A/proj.prproj`, `B/C/D/E/deep.mp4` → yields only `A/x.mp4`.
  - `test_keywords_of`: `"aerial-journey-toward-the-iconic-the-matterhorn-fr-2026-01-21-13-28-42-utc.mov"` → contains `"aerial"`, `"matterhorn"`, not `"utc"`, not `"2026"`.
  - `test_scan_handles_unicode_and_broken(ff, make_clip, tmp_path)`: library with `Québec/O'Hare view.mp4` (real clip) and `Québec/broken.mov` (random bytes) → `stats.added == 1`, `stats.skipped == 1`, `catalog.topics() == ["Québec"]`; second scan → `unchanged == 1`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** (SQLite: one `clips` table, `keywords` as JSON text, `fps` stored as `fps_num/fps_den`; WAL mode; local file only).
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: library scan and SQLite clip catalog`

---

### Task 4: Technical scoring

**Files:**
- Create: `src/pianoflow/techscore.py`, `tests/test_techscore.py`

**Interfaces:**
- Consumes: `FFmpeg.run`, `Catalog`.
- Produces:
  - `sample_frames(ff: FFmpeg, path: Path, duration: float, n: int = 8, size: tuple[int, int] = (480, 270)) -> np.ndarray` – shape `(n, h, w, 3)` uint8 RGB, frames at evenly spaced times inside `[TRIM_HEAD_S, duration - TRIM_TAIL_S]`, via one ffmpeg call per frame (`-ss t -frames:v 1 -f rawvideo -pix_fmt rgb24`).
  - `@dataclass(frozen=True) class TechMetrics: sharpness: float; noise: float; mean_luma: float; dark_clip: float; bright_clip: float; shake: float; black_ratio: float; mean_u: float; mean_v: float` (luma/u/v as BT.709 YUV in 0..1).
  - `measure(frames: np.ndarray) -> TechMetrics` – sharpness = mean Laplacian variance; noise = median abs of (frame − 3×3 box blur) on flat regions; dark/bright_clip = fraction of luma < 0.03 / > 0.97; shake = mean abs luma difference between consecutive samples after 8×8 downscale; black_ratio = fraction of samples with mean luma < 0.05.
  - `tech_score(m: TechMetrics) -> float` in 0..100 – starts at 100; subtracts penalties for low sharpness, high noise, clipping, shake, black frames; any `black_ratio > 0.5` caps at 10. Penalty curves are the builder's call; the tests pin ordering.
  - `score_catalog(ff: FFmpeg, catalog: Catalog, root: Path, log) -> int` – fills `tech_score`, `mean_luma`, `mean_u`, `mean_v` for `needs_score()`; reads the **clone** if `clone_rel` is set, else the source.

- [ ] **Step 1: Failing tests (pure numpy, no ffmpeg):**
  - `test_sharp_beats_blurred`: checkerboard 8-px frames vs same after 15×15 box blur → `tech_score(sharp) > tech_score(blur) + 15`.
  - `test_black_clip_scores_low`: all-zero frames → `tech_score < 15` and `black_ratio == 1.0`.
  - `test_overexposed_penalised`: frames at 250/255 → score < score of mid-grey textured frames.
  - `test_color_means`: frames filled RGB (200, 100, 50) → `mean_v > 0.5 > mean_u`.
  - `test_sample_frames_shape(ff, make_clip)`: 6 s clip → shape `(8, 270, 480, 3)`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: technical clip scoring`

---

### Task 5: Clone builder (NAS → light HEVC clone)

**Files:**
- Create: `src/pianoflow/clone.py`, `tests/test_clone.py`

**Interfaces:**
- Consumes: `FFmpeg`, `ProbeInfo`, `Catalog`, `spec.CLONE_*`, `Settings.nas_read_limit_mbps`.
- Produces:
  - `clone_rel_for(rel_path: str) -> str` – same relative path with suffix `.mp4` (mirror tree).
  - `clone_args(src: Path, dst: Path, info: ProbeInfo) -> list[str]` – H.264/HEVC sources: `-hwaccel cuda -hwaccel_output_format cuda` + `scale_cuda=format=p010le`; ProRes/others: CPU decode + `-pix_fmt p010le`; encoder `hevc_nvenc -preset p5 -profile:v main10 -rc vbr -b:v 60M -maxrate 80M -bufsize 120M -g <2×fps>`; `-an`; keeps source fps (`-fps_mode passthrough`); copies colour tags; container `.mp4` with `-tag:v hvc1 -movflags +faststart`.
  - `@dataclass class CloneResult: psnr: float; seconds: float`
  - `class CloneQualityError(RuntimeError)`
  - `build_clone(ff: FFmpeg, src: Path, dst: Path, info: ProbeInfo) -> CloneResult` – writes `dst.with_suffix(".part.mp4")`, measures PSNR (Y) vs source on 3 one-second excerpts, renames on success, deletes part and raises `CloneQualityError` if `< CLONE_MIN_PSNR`.
  - `in_night_window(now: datetime) -> bool` (22:00–07:00 inclusive start).
  - `class ReadThrottle: def __init__(self, limit_mbps: float, sleep=time.sleep); def after_file(self, nbytes: int, elapsed_s: float) -> None` – sleeps so average rate ≤ limit.
  - `clone_all(ff, settings, catalog, *, night_only: bool, limit: int | None, log, cancel) -> CloneStats` (`added, failed, skipped_outside_window`) – processes `needs_clone()` largest-topic-first; failures recorded in `clone_failed` with the error text and skipped next time unless source mtime changes.

- [ ] **Step 1: Failing tests:**
  - `test_clone_args_prores_uses_cpu_decode`: `ProbeInfo(codec="prores", …)` → no `"-hwaccel"` in args, contains `"hevc_nvenc"`, `"60M"`, `"main10"`.
  - `test_throttle_sleeps_to_limit`: limit 50 MB/s, file 100 MB took 1 s → injected sleep called with ≈1.0 s (±0.05).
  - `test_night_window`: 23:00 True, 06:59 True, 07:00 False, 12:00 False.
  - `@gpu test_build_clone_roundtrip(ff, make_clip)`: 4 s 640x360 clip → result `psnr >= 40`, dst exists, no `.part.mp4` left, probe of dst `codec == "hevc"`, `pix_fmt == "yuv420p10le"`.
  - `@gpu test_clone_all_continues_after_broken_file(...)`: catalog with one good + one truncated source → `added == 1, failed == 1`, failed record has `clone_failed` text, second run does not retry it.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run `pytest tests/test_clone.py -v`** → PASS (gpu tests run on the RTX 5060 machine).
- [ ] **Step 5: Commit** `feat: mezzanine clone builder with throttle and night window`

---

### Task 6: Shared store (team ratings + usage history)

**Files:**
- Create: `src/pianoflow/shared.py`, `tests/test_shared.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class Rating: clip_id: str; stars: int | None; rejected: bool; at: datetime; machine: str`
  - `class SharedStore: def __init__(self, shared_dir: Path, machine: str); add_rating(self, clip_id: str, *, stars: int | None = None, rejected: bool = False, at: datetime | None = None) -> None; add_usage(self, video_name: str, clip_ids: list[str], at: datetime | None = None) -> None; ratings(self) -> dict[str, Rating]; last_used(self) -> dict[str, datetime]`
  - File format: `shared_dir/<machine>.jsonl`, one JSON object per line: `{"t":"rating","clip":…,"stars":…,"rejected":…,"at":ISO8601}` or `{"t":"usage","video":…,"clips":[…],"at":…}`. Writes append + flush + `os.fsync`. Readers merge **all** `*.jsonl`; latest `at` wins per clip for ratings; `last_used` = max `at`.

- [ ] **Step 1: Failing tests:**
  - `test_latest_rating_wins_across_machines`: machine A rates clip 3★ at t1, machine B rates 5★ at t2>t1 → `ratings()["c"].stars == 5`.
  - `test_partial_line_ignored`: append `'{"t":"rating","clip":"x","sta'` (no newline) to a file → `ratings()` still returns valid entries, no exception.
  - `test_last_used_max`: two usages of clip at different times → returns later.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: shared per-machine JSONL store for ratings and usage`

---

### Task 7: Planner

**Files:**
- Create: `src/pianoflow/planner.py`, `tests/test_planner.py`

**Interfaces:**
- Consumes: `ClipRecord`, `Rating`, `Weights`, `spec` constants.
- Produces:
  - `@dataclass class PlanRequest: name: str; topics: list[str]; theme_text: str; duration_s: float = DEFAULT_DURATION_S; lut: str | None = None; music_dir: str | None = None`
  - `@dataclass class PlanItem: clip_id: str; rel_path: str; clone_rel: str; src_in: float; src_out: float; src_fps: Fraction; score: float; topic: str; norm_brightness: float; norm_temperature_k: float`
  - `@dataclass class Plan: request: PlanRequest; fps: Fraction; items: list[PlanItem]; total_s: float; shortfall_s: float; opening_count: int; created: datetime` with `to_json(self) -> str` and `@staticmethod from_json(s: str) -> Plan` (Fractions as `"num/den"`).
  - `timeline_length(items: list[PlanItem]) -> float` = Σ(src_out − src_in) − DISSOLVE_S × (len − 1).
  - `clip_score(rec, rating, last_used, now, weights, theme_sim: float | None, plan_fps: Fraction | None) -> float` = `(tech/100)^w.tech × aesthetic_term × theme_term × stars_term × recency_term × fps_term`, where without embeddings `aesthetic_term = theme_term = 1.0`; `stars_term = 1 + 0.1×(stars−3)×w.stars` (stars None → 1); `recency_term = 1 − (1 − w.recency_floor) × 0.5^(days_since_use / w.recency_half_life_days)` (never used → 1); `fps_term = w.same_fps_bonus` if `rec.fps == plan_fps` else 1.
  - `choose_fps(recs: list[ClipRecord]) -> Fraction` – fps with the largest total usable duration.
  - `normalisation(rec, video_mean_luma, video_mean_u, video_mean_v) -> tuple[float, float]` – brightness delta = clamp(video_mean_luma − rec.mean_luma, ±NORM_BRIGHTNESS_MAX); temperature offset K = clamp(k × ((rec.mean_v − rec.mean_u) − (video_v − video_u)), ±NORM_TEMP_MAX_K) with k = 4000 (warmer clip → negative offset). Missing metrics → (0, 0).
  - `build_plan(req: PlanRequest, clips: list[ClipRecord], ratings: dict[str, Rating], last_used: dict[str, datetime], weights: Weights, now: datetime, embeddings: dict[str, np.ndarray] | None = None, theme_vec: np.ndarray | None = None) -> Plan`

  Algorithm (the part signatures don't determine):
  ```
  eligible = clips in req.topics with clone_rel, not rejected, tech_score >= w.min_tech_score,
             duration - TRIM_HEAD_S - TRIM_TAIL_S >= MIN_CLIP_S
  fps = choose_fps(eligible); score every eligible clip
  ranked = eligible sorted by score desc
  opening: greedily take from ranked while timeline_length(opening) < OPENING_S,
           skipping a candidate if it is "similar" to the previous pick
           (similar := cosine(emb) >= 0.92 if embeddings else
                        same topic AND keyword Jaccard >= 0.5); skipped ones stay available
  rest: take next ranked clips (excluding opening) until timeline_length(all) >= duration_s
  order rest: greedy max-dissimilarity walk starting from the last opening clip
  if total < duration_s: shortfall_s = duration_s - total (no repetition)
  else: shorten last item's src_out so timeline_length == duration_s exactly
        (if that would drop it below MIN_CLIP_S, drop it and shorten the previous one)
  src_in = TRIM_HEAD_S, src_out = duration - TRIM_TAIL_S
  ```
- [ ] **Step 1: Failing tests** (pure, synthetic `ClipRecord`s – helper `rec(id, topic, dur, fps="30000/1001", tech=80, kw=[...])`):
  - `test_no_clip_repeats_and_exact_duration`: 700 clips × 20 s, duration 10800 → ids unique, `abs(plan.total_s - 10800) < 0.01`, `shortfall_s == 0`.
  - `test_shortfall_reported_not_looped`: 50 clips × 20 s, duration 10800 → `shortfall_s > 0`, ids unique, `len(items) == 50`.
  - `test_opening_has_top_scores`: clips with tech 95 and tech 50 mixed → every opening item (cumulative start < 900 s) has tech ≥ 90 when enough exist.
  - `test_rejected_and_low_tech_excluded`.
  - `test_recency_penalty`: identical clips, one used yesterday → it ranks lower than one never used; one used 200 days ago ranks within 1 % of never-used.
  - `test_fps_majority_and_bonus`: 60 % of usable duration at 29.97 → `plan.fps == Fraction(30000, 1001)`.
  - `test_adjacent_similar_avoided_in_opening`: alternate topic/keyword duplicates → no two consecutive opening items with Jaccard ≥ 0.5 in same topic.
  - `test_plan_json_roundtrip`.
  - `test_normalisation_clamped`: luma gap 0.3 → brightness == 0.08.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: video planner (no-repeat fill, opening selection, recency)`

---

### Task 8: Music bed

**Files:**
- Create: `src/pianoflow/music.py`, `tests/test_music.py`

**Interfaces:**
- Consumes: `FFmpeg`, `spec.MUSIC_*`, `FADE_*`, `AUDIO_EXT`.
- Produces:
  - `list_tracks(music_dir: Path) -> list[Path]` (non-recursive, AUDIO_EXT, sorted).
  - `@dataclass(frozen=True) class Track: path: Path; duration: float; lufs: float`
  - `measure_track(ff: FFmpeg, path: Path) -> Track` (ebur128 integrated loudness).
  - `@dataclass class MusicPlan: tracks: list[Track]; total_s: float; shortfall_s: float`
  - `plan_music(tracks: list[Track], duration_s: float, seed: int) -> MusicPlan` – shuffled with `random.Random(seed)`, no repeats, total = Σdur − MUSIC_XFADE_S×(n−1).
  - `prepare_music(ff, music_dir, duration_s, seed, log) -> MusicPlan` – measures each track, logs and skips unreadable ones (`"Bỏ qua bài nhạc lỗi: <name>"`).
  - `build_audio(ff: FFmpeg, plan: MusicPlan, duration_s: float, out: Path, *, cancel=None, on_progress=None) -> None` – per-track `volume=(MUSIC_LUFS − lufs)dB`, chained `acrossfade=d=3`, `alimiter` to keep true peak ≤ −1 dBTP, `afade=in:d=2`, `afade=out:st=duration−5:d=5`, `atrim=0:duration`, `aresample=48000`, AAC 320k stereo `.m4a`.

- [ ] **Step 1: Failing tests:**
  - `test_plan_music_no_repeat_and_shortfall`: 10 tracks × 300 s, need 10800 → `shortfall_s > 0`, unique paths.
  - `test_build_audio_loudness(ff, make_tone)`: 4 tones (60 s, volumes −30/−10/−20/−25 dB) → output duration 200 s ±0.1, integrated loudness −14 ±1 LU, true peak ≤ −0.9 dBTP (measure with `ebur128=peak=true`).
  - `test_bad_track_skipped(ff, make_tone, tmp_path)`: a `.mp3` of random bytes → excluded, log called once.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: music bed planning and loudness-normalised audio`

---

### Task 9: Render engine

**Files:**
- Create: `src/pianoflow/render.py`, `tests/test_render.py`

**Interfaces:**
- Consumes: `Plan`, `PlanItem`, `FFmpeg`, `spec` output constants, `Settings.clone_root`.
- Produces:
  - `@dataclass class SegPiece: item_index: int; clone_path: Path; src_in: float; src_out: float; dissolve_in: bool`
  - `@dataclass class Segment: index: int; pieces: list[SegPiece]; duration_s: float`
  - `split_segments(plan: Plan, clone_root: Path, target_s: float = SEGMENT_TARGET_S) -> list[Segment]` – walks the timeline; when a segment reaches ≥ target_s, it ends **in the middle of the current clip's non-dissolve body** (the clip is split into two pieces at the same source time, `dissolve_in=False` for the continuation). Σ segment durations == plan.total_s (±1 frame).
  - `Backend = Literal["vulkan", "cuda_cpu"]`
  - `piece_filter(piece: SegPiece, item: PlanItem, fps: Fraction, lut: Path | None, backend: Backend) -> str` – vulkan: `libplacebo=w=3840:h=2160:fps=<fps>:format=p010le:colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv:brightness=<b>:temperature=<6500+k>[:lut='<escaped>':lut_type=normalized]` (after `trim`/`setpts` on input side via `-ss/-t`); cuda_cpu: `scale_cuda` → `hwdownload` → `zscale`(to bt709) → `eq=brightness` → `colortemperature` → `lut3d=interp=tetrahedral` → `format=p010le` → `hwupload_cuda`.
  - `segment_args(seg: Segment, plan: Plan, lut: Path | None, backend: Backend, out: Path) -> list[str]` – one `-ss/-t` input per piece (vulkan: `-hwaccel vulkan -hwaccel_output_format vulkan`), per-piece filter, consecutive pieces joined with `xfade_vulkan=transition=fade:duration=1:offset=<o>` (cuda_cpu: `xfade` in CPU before upload) when `dissolve_in`, plain `concat` otherwise; encoder vulkan: `hevc_vulkan -rc_mode vbr -b:v 40M -maxrate 45M -profile:v main10 -g <2×fps> -forced-idr 1`; cuda_cpu: `hevc_nvenc -preset p5 -rc vbr -b:v 40M -maxrate 45M -profile:v main10`; always `-an`, `-r <fps>`, BT.709 tags.
  - `detect_backend(ff: FFmpeg, sample: Path) -> Backend` – 1-second vulkan test render; falls back to `cuda_cpu` (logs Vietnamese warning).
  - `estimate_output_bytes(duration_s: float) -> int` = duration × 45 Mbit/8 × 1.05.
  - `measure_read_speed(paths: list[Path], max_bytes: int = 256 * 2**20) -> float` – MB/s reading up to `max_bytes` sequentially from the first clone files of the plan (spec §7.1). `render_plan` calls it first; below `READ_WARN_MBPS = 60` it reports a Vietnamese warning through `on_progress` with the re-estimated render time (does not abort).
  - In `piece_filter`, when `item.src_fps` ≠ `plan.fps` and the ratio is not an exact 2:1 drop, add libplacebo `frame_mixer=mitchell_clamp` (frame interpolation, spec §7.3); 59.94→29.97 uses plain fps drop.
  - `class RenderError(RuntimeError)`
  - `render_plan(ff, plan, clone_root, lut, audio: Path, out_mp4: Path, workdir: Path, backend: Backend, *, on_progress: Callable[[float, str], None] | None = None, cancel: threading.Event | None = None) -> None`:
    1. Pre-check free space on `out_mp4.parent` ≥ 2.2 × `estimate_output_bytes` (segments + final) → else `RenderError("Không đủ dung lượng: cần … GB, còn … GB")`.
    2. Before each segment: every piece's clone file must exist → else `RenderError("Không đọc được file clone: <path>. Kiểm tra máy chủ clone rồi chạy lại để tiếp tục.")`.
    3. Segment `workdir/seg_0007.mp4` is skipped if it exists **and** its probed frame count == round(duration × fps) (resume). Writes go to `.part.mp4` then rename.
    4. Concat all segments with the concat demuxer (`-f concat -safe 0`, list file UTF-8, paths quoted with `'` escaped as `'\''`) `-c copy`, then mux `audio` with `-c:a copy -shortest` → `out_mp4` (`+faststart`).
  - Progress callback receives overall fraction and a Vietnamese stage label.

- [ ] **Step 1: Failing tests:**
  - `test_split_segments_conserves_duration_and_cuts_in_body`: plan of 100 × 20 s items at 29.97 → each segment except last ≥ 600 s; Σ durations == total ±1/fps; every segment boundary falls ≥ DISSOLVE_S from either end of its clip.
  - `test_piece_filter_vulkan_has_libplacebo_lut_normalized`: contains `libplacebo`, `lut_type=normalized`, `fps=30000/1001`, apostrophe in LUT path escaped.
  - `test_segment_args_uses_xfade_vulkan_and_bitrate`.
  - `test_read_speed_warning(monkeypatch)`: `measure_read_speed` patched to 20.0 → `on_progress` receives a message containing `"chậm"`; render continues.
  - `test_piece_filter_frame_mixer_only_for_odd_ratio`: 25→29.97 contains `frame_mixer`; 59.94→29.97 does not.
  - `test_disk_precheck(monkeypatch)`: `shutil.disk_usage` returns 10 GB free for a 3 h plan → `RenderError` mentioning `"GB"`.
  - `@gpu test_render_small_plan_end_to_end(ff, make_clip, make_tone, tmp_path)`: 6 clips × 8 s (two at 25 fps, rest 29.97; one in folder `Québec`, one named `O'Hare view`), plan duration 40 s, segment target 15 s, LUT = generated warm `.cube` → output exists, duration 40 ±1/fps s, width 3840, `pix_fmt yuv420p10le`, has audio stream.
  - `@gpu test_resume_after_missing_clone`: delete a clone used by segment 2 → `RenderError` naming it; seg_0000 exists; restore file, rerun → seg_0000 mtime unchanged (skipped), output produced.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS (gpu tests on the RTX machine).
- [ ] **Step 5: Commit** `feat: segmented GPU render engine with resume`

---

### Task 10: Verification and report

**Files:**
- Create: `src/pianoflow/verify.py`, `tests/test_verify.py`

**Interfaces:**
- Consumes: `FFmpeg`, `Plan`, `render.piece_filter`, `spec.DURATION_TOL_S/BLACK_MAX_S/VMAF_MIN/COLOR_UV_TOL`.
- Produces:
  - `color_selftest(ff, plan: Plan, clone_root: Path, lut: Path | None, backend: Backend, workdir: Path, n: int = 5) -> list[float]` – for `n` plan items: render one frame through the real backend filter (normalisation params forced to 0) and one through the CPU reference (`zscale` → `lut3d` tetrahedral), return max(|ΔUavg|, |ΔVavg|) per frame in 10-bit units. Runs **before** the main render; any value > COLOR_UV_TOL aborts the render with a Vietnamese message.
  - `@dataclass class VerifyReport: ok: bool; duration_s: float; expected_s: float; frames: int; expected_frames: int; black_intervals: list[tuple[float, float]]; color_deltas: list[float]; vmaf: float | None; messages: list[str]`
  - `verify_output(ff, out_mp4: Path, plan: Plan, color_deltas: list[float], vmaf_reference: tuple[Path, float] | None) -> VerifyReport` – checks duration ±DURATION_TOL_S, frame count, `blackdetect=d=0.5:pix_th=0.05` (any interval ≥ BLACK_MAX_S fails), carries color deltas, VMAF (if `has_filter("libvmaf")`) of a 10 s excerpt vs a near-lossless reference excerpt rendered with the same graph (`-qp 4`), fail if < VMAF_MIN; missing libvmaf → `vmaf=None` + message, not a failure.
  - `write_report(report: VerifyReport, path: Path) -> None` – Vietnamese text: ĐẠT/KHÔNG ĐẠT line first, then each check.

- [ ] **Step 1: Failing tests:**
  - `@gpu test_color_selftest_within_tolerance(ff, make_clip)`: warm LUT → all deltas ≤ 2.0.
  - `test_verify_detects_black_gap(ff, make_clip)`: concat of 4 s testsrc + 2 s black + 4 s testsrc → report `ok is False`, one black interval ≈ (4, 6).
  - `test_verify_duration_mismatch(ff, make_clip)`: 10 s file vs plan expecting 12 s → `ok is False`, message mentions `"thời lượng"`.
  - `test_write_report_vietnamese(tmp_path)`: first line starts with `"KẾT QUẢ: ĐẠT"` for ok report.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: output verification, color self-test, report`

---

### Task 11: FCP7 XML export for Premiere

**Files:**
- Create: `src/pianoflow/xmlexport.py`, `tests/test_xmlexport.py`

**Interfaces:**
- Consumes: `Plan`, `MusicPlan`.
- Produces:
  - `pathurl_for(path: Path) -> str` – UNC `\\172.10.10.3\Team_Trung\4K Piano\Québec\O'Hare view.mov` → `file://172.10.10.3/Team_Trung/4K%20Piano/Qu%C3%A9bec/O%27Hare%20view.mov`; drive path `D:\x\y.mp3` → `file://localhost/D:/x/y.mp3`.
  - `export_xmeml(plan: Plan, music: MusicPlan, library_root: Path, out: Path) -> None` – `<xmeml version="4">` with one `<sequence>`: rate `timebase` 24/25/30/60 + `ntsc` TRUE for 1001-denominator fps; 3840×2160; V1 clipitems pointing to **original NAS files** (`library_root / rel_path`), `in/out` in source frames, `start/end` in sequence frames, `<transitionitem>` "Cross Dissolve" (`<effectid>Cross Dissolve</effectid>`) of DISSOLVE_S between consecutive items; A1 music clipitems with "Cross Fade (+3dB)" transitions of MUSIC_XFADE_S; sequence `<description>` = `"LUT: <lut file name>"`.
- [ ] **Step 1: Failing tests:**
  - `test_pathurl_unc_and_unicode`.
  - `test_xmeml_structure`: 5-item plan at 29.97 → parse with ElementTree: 5 video `clipitem`, 4 `transitionitem` on V1, `timebase == "30"`, `ntsc == "TRUE"`, last clipitem `end` == round(total_s × 30000/1001).
  - `test_xmeml_points_to_originals`: `pathurl` contains the library share, never the clone root.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Manual check (once, on a machine with Premiere):** import the XML from the e2e test of Task 12; confirm clips relink to NAS originals and dissolves appear. Record result in the PR description.
- [ ] **Step 6: Commit** `feat: FCP7 XML export for Premiere`

---

### Task 12: CLI, end-to-end run, real-4K benchmark

**Files:**
- Create: `src/pianoflow/cli.py`, `src/pianoflow/__main__.py`, `tests/test_cli.py`, `tools/bench_render.py`, `README.md`
- Modify: `pyproject.toml` (console script `pianoflow = "pianoflow.cli:main"`)

**Interfaces:**
- Consumes: everything above.
- Produces CLI (`--config PATH` on every command; all output Vietnamese):
  - `pianoflow scan` → `scan_library`; prints ScanStats.
  - `pianoflow clone [--night-only] [--limit N]` → `clone_all`.
  - `pianoflow score` → `score_catalog`.
  - `pianoflow plan --name NAME --topics "A,B" --theme TEXT [--duration H:MM:SS] [--lut PATH] --music DIR -o plan.json` → `build_plan` + `prepare_music`; prints item count, opening count, total, fps, and **shortfall warnings (video and music) with exit code 2**.
  - `pianoflow render plan.json [--backend auto|vulkan|cuda_cpu]` → `detect_backend` → `color_selftest` → `build_audio` → `render_plan` → `verify_output` → `write_report` → `export_xmeml` → `SharedStore.add_usage`; outputs to `output_root/<name>/` (`<name>.mp4`, `<name>.xml`, `<name>_baocao.txt`); Ctrl+C sets cancel and exits leaving resumable segments; exit 0 only if report ok.
- `main(argv: list[str] | None = None) -> int`.
- `tools/bench_render.py --config cfg.toml --clips N` → renders the first N real clones as a plan (no audio) and prints fps; **acceptance on RTX 5060: ≥ 150 fps**. If lower, record the number and the bottleneck (VRAM, decoder count) in the PR description; do not change the design in this task.

- [ ] **Step 1: Failing test `@gpu test_cli_full_flow(ff, make_clip, make_tone, tmp_path)`:** builds a temp library (12 clips × 8 s across `Zermatt` and `Québec`, music dir with 3 tones), config TOML, runs `main(["scan",…])`, `clone`, `score`, `plan --duration 0:01:00`, `render` → returns 0; output folder has `.mp4`, `.xml`, `_baocao.txt` starting with `"KẾT QUẢ: ĐẠT"`; a second `plan` for a new video ranks the just-used clips lower (first opening clip differs).
- [ ] **Step 2: Failing test `test_cli_plan_shortfall_exit_code`:** library too small for 3 h → exit code 2, stdout contains `"thiếu"`.
- [ ] **Step 3: Run** → FAIL. **Step 4: Implement `cli.py`, `README.md`** (Vietnamese: install ffmpeg full, config, the five commands). **Step 5: Run `pytest -v`** → all PASS.
- [ ] **Step 6: Run benchmark on real library:** `python tools/bench_render.py --config config.toml --clips 30` on the RTX 5060 → record fps.
- [ ] **Step 7: Commit** `feat: CLI commands, e2e flow, 4K benchmark`
