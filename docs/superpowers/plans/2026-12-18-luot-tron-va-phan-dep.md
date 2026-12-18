# Mix rounds and a Premiere-made "beauty part" Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A video of any length is built from the chosen footage: a "beauty part" first (auto draft, or made in Premiere and imported), then reshuffled rounds that each use every clip once; music loops the same way.

**Architecture:** `planner.py` gains a round builder used both by `build_plan` and by a new `rebuild_rounds` (keeps the beauty items, rebuilds the rest). The plan file records where the beauty part ends and where each round starts. `review.py` and `review_api.py` respect those boundaries; two new review actions export/import only the beauty part through the existing Premiere XML code.

**Tech Stack:** Python 3.13, pytest, ffmpeg (unchanged), plain JS/HTML in `src/pianoflow/app/static`.

**Spec:** `docs/design/2026-12-18-luot-tron-va-phan-dep.md`

## Global Constraints

- Run tests with `.venv/Scripts/python.exe -m pytest -q` (system `python` has no pytest). Tests needing ffmpeg skip when its env is not set; that is expected.
- All text shown to the editor is Vietnamese; code, comments and commit messages are English, in the style of the surrounding file.
- Plan files written before this change must still load, show and render.
- Same inputs give the same plan: no `random` without an explicit seed, no wall-clock in `planner.py`.
- One clip per round, whole usable length (`duration - TRIM_HEAD_S - TRIM_TAIL_S`); only the last round is cut.
- Do not change scoring, the render pipeline, the LUT path or the clone server.
- Never execute, copy from, or open the analysed EditAutoPremiere program.

## Review Focus

1. Footage of 1–2 clips: a round cannot avoid repeated neighbours; the plan must still be produced, reaching the target length (Task 1 test).
2. Beauty part that already contains every clip: round 1 is empty and must not appear as an empty round in `rounds` (Task 1 test).
3. Beauty part longer than the requested duration: no rounds, video = beauty part, no crash, the review screen says so (Task 4 test).
4. Music folder with a single track: it repeats back to back; the bed still reaches the needed length (Task 2 test).
5. A plan file from before this change (no `beauty_count`/`rounds`): loads, edits and keeps its old opening marker (Task 1 and Task 3 tests).

---

### Task 1: Round planning in `planner.py`

**Files:**
- Modify: `src/pianoflow/spec.py` (add `BEAUTY_MAX_FOOTAGE_FRACTION = 0.25`)
- Modify: `src/pianoflow/planner.py`
- Test: `tests/test_planner.py`

**Interfaces:**
- Produces, on `Plan`: `beauty_count: int = 0`, `beauty_source: str = "auto"` (`"auto"` | `"premiere"`), `rounds: list[int]` (item index where each round starts, ascending, first one == `beauty_count`; empty when there is no round). `opening_count` stays in the file and always equals `beauty_count`.
- Produces: `rebuild_rounds(plan: Plan, clips, ratings, last_used, weights, now, embeddings=None, theme_vec=None, past_pairs=None) -> Plan` — keeps `plan.items[:plan.beauty_count]` and `beauty_source`, rebuilds everything after it for `plan.request.duration_s`.
- Produces: `round_of(plan: Plan, index: int) -> int` — `-1` for a beauty item, else the 0-based round number.
- `build_plan(...)` keeps its signature.

- [ ] **Step 1: Write failing tests** in `tests/test_planner.py` (reuse the file's record helper; clips of 20 s unless stated):

```python
def test_rounds_repeat_the_footage_until_the_target():
    # 12 clips, target 3x one round + beauty
    plan = build_plan(req(duration_s=900), clips12, {}, {}, W, NOW)
    assert plan.shortfall_s == 0 and abs(plan.total_s - 900) < 1e-6
    assert plan.rounds[0] == plan.beauty_count and len(plan.rounds) >= 3
    ids = [it.clip_id for it in plan.items]
    beauty = set(ids[:plan.beauty_count])
    bounds = [*plan.rounds, len(ids)]
    for k, (a, b) in enumerate(zip(bounds, bounds[1:])):
        assert len(set(ids[a:b])) == b - a                       # once per round
        if 0 < k < len(plan.rounds) - 1:
            assert set(ids[a:b]) == {c.clip_id for c in clips12}  # full middle rounds
    assert not beauty & set(ids[bounds[0]:bounds[1]])             # round 1 skips beauty clips
    pairs = list(zip(ids, ids[1:]))
    assert len(pairs) == len(set(pairs))                          # no neighbour pair twice
    assert all(a != b for a, b in pairs)                          # no clip twice in a row

def test_rounds_are_deterministic():
    assert build_plan(req(duration_s=900), clips12, {}, {}, W, NOW).to_json() == \
           build_plan(req(duration_s=900), clips12, {}, {}, W, NOW).to_json()

def test_two_clips_still_reach_the_target():          # Review Focus 1
    plan = build_plan(req(duration_s=300), clips2, {}, {}, W, NOW)
    assert plan.shortfall_s == 0 and abs(plan.total_s - 300) < 1e-6

def test_auto_beauty_is_at_most_a_quarter_of_the_footage():
    plan = build_plan(req(duration_s=900), clips12, {}, {}, W, NOW)
    footage = timeline_length_of_all(clips12)
    assert beauty_length(plan) <= 0.25 * footage + 20  # one clip of slack

def test_footage_longer_than_the_video_keeps_the_best_clips():
    # 100 clips with distinct tech scores, target fits ~30
    plan = build_plan(req(duration_s=600), clips100, {}, {}, W, NOW)
    assert len(plan.rounds) == 1
    kept = {it.clip_id for it in plan.items}
    assert kept == {c.clip_id for c in sorted(clips100, key=score_desc)[:len(kept)]}

def test_rebuild_rounds_keeps_the_beauty_items():
    plan = build_plan(req(duration_s=900), clips12, {}, {}, W, NOW)
    custom = replace(plan, items=plan.items[:2], beauty_count=2, beauty_source="premiere")
    out = rebuild_rounds(custom, clips12, {}, {}, W, NOW)
    assert out.items[:2] == custom.items[:2] and out.beauty_source == "premiere"
    assert out.rounds[0] == 2 and abs(out.total_s - 900) < 1e-6

def test_beauty_holding_every_clip_leaves_no_empty_round():   # Review Focus 2
    ...  # beauty = all 12 clips; rounds[0] starts a FULL round, no zero-length round

def test_old_plan_file_loads():                                # Review Focus 5
    d = json.loads(plan.to_json()); [d.pop(k) for k in ("beauty_count", "beauty_source", "rounds")]
    old = Plan.from_json(json.dumps(d))
    assert old.beauty_count == old.opening_count and old.beauty_source == "auto"
    assert old.rounds == ([old.beauty_count] if len(old.items) > old.beauty_count else [])
```

- [ ] **Step 2: Run** `.venv/Scripts/python.exe -m pytest tests/test_planner.py -q` — the new tests fail (unknown attribute / shortfall > 0).

- [ ] **Step 3: Implement.**
  - `Plan`: the three fields, written by `to_json`, read with `d.get` defaults as the last test states.
  - Auto beauty: the existing opening loop, with `opening_goal = min(OPENING_S, target, BEAUTY_MAX_FOOTAGE_FRACTION * footage_length)`.
  - Rounds, in a helper `_rounds(beauty_ids, ranked, scores, sim, past, remaining_target, name) -> (list[(rec, length)], list[int])`:
    - Round `k` pool: all eligible clips; round 0 minus the beauty clip ids (skip the round entirely when that leaves nothing).
    - If the pool is longer than what is still needed, this is the last round: keep clips in `ranked` order until the length is reached, then order them, then `_fit_to_duration` on that round only.
    - Order inside a round is a walk from the previous item; next clip = minimum of the key
      `(pair in this video, pair in past, sim.similar(prev, c), rng.random())` where `rng = random.Random(f"{name}/{k}")` and "pair in this video" covers beauty pairs and all earlier rounds. A candidate equal to `prev` sorts last.
    - Lengths: `_usable(rec)` for every item; the walk's running length uses the same `net()` identity as the opening.
  - `build_plan` = eligible → scores → auto beauty → `_rounds` → items via `item_for` with `video_means` over all distinct clips used. `rebuild_rounds` = same from "scores" on, with the given beauty items kept verbatim (their `src_in/src_out` untouched).
  - `shortfall_s` is non-zero only when there is no eligible clip.

- [ ] **Step 4: Run** `.venv/Scripts/python.exe -m pytest tests/test_planner.py -q` — all pass. Then the whole suite; fix tests that asserted the old no-repeat shortfall by asserting the new behaviour (do not delete coverage of `_fit_to_duration`).

- [ ] **Step 5: Commit** `feat(planner): repeat the footage in reshuffled rounds after the beauty part`

---

### Task 2: Music loops

**Files:**
- Modify: `src/pianoflow/music.py`
- Test: `tests/test_music.py`

**Interfaces:**
- Produces: `fill(mp: MusicPlan, need_s: float, seed: int) -> MusicPlan` — appends tracks until `bed_length >= need_s`: first from `mp.pool` in order, then repeats of the distinct tracks in a new shuffle per pass (`random.Random(seed + pass_no)`), never placing a track right after itself when another track exists. Returns totals as `recount` does. No tracks and no pool: returned unchanged (still short).
- `plan_music(tracks, duration_s, seed)` keeps its signature and ends with `fill`.

- [ ] **Step 1: Failing tests**

```python
def test_music_loops_when_the_folder_is_short():
    mp = plan_music([T("a", 100), T("b", 100), T("c", 100)], 1000, seed=1)
    assert mp.shortfall_s == 0 and bed_length(mp.tracks) >= 1000
    names = [t.path.name for t in mp.tracks]
    assert all(x != y for x, y in zip(names, names[1:]))

def test_single_track_repeats():                       # Review Focus 4
    mp = plan_music([T("a", 100)], 450, seed=1)
    assert mp.shortfall_s == 0 and len(mp.tracks) >= 5

def test_enough_music_is_not_looped():
    mp = plan_music([T("a", 300), T("b", 300), T("c", 300)], 400, seed=1)
    assert len({t.path for t in mp.tracks}) == len(mp.tracks) and len(mp.pool) == 1

def test_fill_extends_an_edited_plan():
    short = recount(MusicPlan([T("a", 100)], 0, 0, [T("b", 100)]), 350)
    assert fill(short, 350, seed=3).shortfall_s == 0
```

- [ ] **Step 2: Run** `tests/test_music.py` — the new tests fail.
- [ ] **Step 3: Implement `fill`** and call it from `plan_music`. A repeated track is a copy of the same `Track` (same cuts and crossfade).
- [ ] **Step 4: Run** the music tests and the whole suite — pass. Confirm by reading `build_audio`/`_filter_graph` that the same path may be an input several times (inputs are addressed by index); if a de-duplication by path exists, make it index-based and add a test.
- [ ] **Step 5: Commit** `feat(music): loop the music folder in reshuffled passes for long videos`

---

### Task 3: Review edits respect the beauty part and the rounds

**Files:**
- Modify: `src/pianoflow/review.py`, `src/pianoflow/app/review_api.py` (`_eligible_unused`/`_candidates`, `_replace`)
- Test: `tests/test_review.py`, `tests/test_app.py`

**Interfaces:**
- Consumes: `Plan.beauty_count`, `Plan.rounds`, `planner.round_of`.
- Produces in `review.view(...)`: `"beauty_count"`, `"beauty_source"`, `"beauty_s"` (timeline start of the first non-beauty item, or `total_s`), `"sections"`: `[{"at": item_index, "label": "Phần đẹp" | "Lượt N", "len_s": float}]`, and per item `"repeat"` = the earlier video's name, or `"video này"` when the neighbour pair occurs earlier in this same video. `"repeats"` counts both. `"opening_count"`/`"opening_s"` stay for old clients.

- [ ] **Step 1: Failing tests**

```python
def test_refresh_keeps_beauty_and_rounds():
    p = refresh(replace(plan3rounds, items=list(reversed(plan3rounds.items))))
    assert (p.beauty_count, p.rounds, p.opening_count) == \
           (plan3rounds.beauty_count, plan3rounds.rounds, plan3rounds.beauty_count)

def test_shuffle_without_selection_shuffles_inside_each_round():
    out = shuffle_items(plan3rounds, [], seed=5)
    b = [*plan3rounds.rounds, len(plan3rounds.items)]
    assert out.items[:b[0]] == plan3rounds.items[:b[0]]                  # beauty untouched
    for a, e in zip(b, b[1:]):
        assert sorted(i.clip_id for i in out.items[a:e]) == sorted(i.clip_id for i in plan3rounds.items[a:e])

def test_replace_is_refused_only_inside_the_same_round():
    # clip X is in round 2 but not in the (cut) last round: allowed there, refused in round 2
    ...

def test_view_marks_sections_and_repeats_inside_the_video():
    v = view(plan_with_inner_repeat, mp, [])
    assert [s["label"] for s in v["sections"]][:2] == ["Phần đẹp", "Lượt 1"]
    assert any(it["repeat"] == "video này" for it in v["items"])

def test_old_plan_view_has_one_round():                # Review Focus 5
    ...  # plan loaded without the new fields: sections == ["Phần đẹp", "Lượt 1"], edits work
```

In `tests/test_app.py`: `plan_candidates` for an item of a full round returns an empty list and a message `"Lượt này đã có đủ mọi clip của footage, không còn clip nào để đổi."`

- [ ] **Step 2: Run** — fail.
- [ ] **Step 3: Implement.** `refresh` no longer derives `opening_count` from `OPENING_S`; it copies `beauty_count`. `shuffle_items` with no selection loops over rounds (seed varied per round, same "fewest repeated pairs" choice). `replace_item` takes the round's item range instead of the whole plan for its duplicate check. Candidates = eligible clips not in the item's round (beauty items: not in the beauty part).
- [ ] **Step 4: Run** the whole suite — pass.
- [ ] **Step 5: Commit** `feat(review): edits keep the beauty part and the round boundaries`

---

### Task 4: Export and import only the beauty part (Premiere)

**Files:**
- Modify: `src/pianoflow/premiere.py` (`build_plan`), `src/pianoflow/app/review_api.py`
- Test: `tests/test_premiere.py`, `tests/test_app.py`

**Interfaces:**
- Consumes: `planner.rebuild_rounds`, `music.fill`, `xmlexport.export_xmeml`, `premiere.read_timeline`.
- Produces: review actions `plan_export_beauty` → `{"path": "<output_root>/<name>/<name>_phan-dep.xml"}` and `plan_import_beauty` (`{"name", "path"}`) → `{"view", "notes", "summary"}`.
- `premiere.build_plan`: the "same clip, overlapping pieces" case becomes a note (`"N clip xuất hiện nhiều lần với cùng đoạn hình (video lặp footage có chủ đích)."`), no longer a problem.

- [ ] **Step 1: Failing tests**

```python
def test_overlapping_reuse_is_a_note_not_a_problem():      # test_premiere.py
    plan, notes = build_plan(timeline_with_same_piece_twice, clips, root, request)
    assert len(plan.items) == 2 and any("nhiều lần" in n for n in notes)

# test_app.py, with a planned 3-round video and a small exported XML reordered by hand
def test_export_beauty_writes_only_the_beauty_items(app): ...
    # read_timeline(path).video has exactly beauty_count clips

def test_import_beauty_replaces_the_head_and_rebuilds_rounds(app):
    r = post("plan_import_beauty", name=N, path=xml)
    v = r["view"]
    assert v["beauty_source"] == "premiere" and v["beauty_count"] == clips_in_xml
    assert abs(v["total_s"] - v["want_s"]) < 0.1 and v["music"]["short_s"] == 0
    assert post("plan_edit", name=N, op="undo")["view"]["beauty_source"] == "auto"

def test_beauty_longer_than_the_video(app):                # Review Focus 3
    ...  # want 60 s, beauty XML 90 s: sections == ["Phần đẹp"], no error,
         # notes contain "Phần đẹp dài hơn thời lượng video"
```

- [ ] **Step 2: Run** — fail.
- [ ] **Step 3: Implement.**
  - Export: `export_xmeml` on `replace(plan, items=plan.items[:plan.beauty_count])` with an empty `MusicPlan`; if `export_xmeml` cannot take an empty music plan, make it skip the audio tracks then (add a test in `tests/test_xmlexport.py`).
  - Import: same guards as `_import_premiere` (job running, file exists, `_edit_lock`, undo stack). `premiere.build_plan` gives the beauty items; music clips in the XML are ignored with the note `"Nhạc trong file phần đẹp không được dùng; nhạc của video vẫn xếp ở phần Nhạc bên dưới."` Then `rebuild_rounds` with `request.duration_s` unchanged, ratings/last_used from `SharedStore(settings.shared_dir, settings.machine_name)`, `settings.weights`, `Catalog.by_topics(plan.request.topics)`, `past_pairs` of the history without this video; then `music.fill(mp, review.music_need(new_plan), seed)` with the same seed rule the CLI uses for the video name.
  - Whole-timeline import (`_import_premiere`) sets `beauty_count=0`, `rounds=[0]`, `beauty_source="premiere"` and also calls `music.fill` when it kept the old music plan.
- [ ] **Step 4: Run** the whole suite — pass.
- [ ] **Step 5: Commit** `feat(premiere): make the beauty part in Premiere, the app rebuilds the rounds after it`

---

### Task 5: Review screen, CLI messages, long-video verification

**Files:**
- Modify: `src/pianoflow/app/static/render.html`, `src/pianoflow/app/static/review.js` (+ its CSS if section marks need a class), `src/pianoflow/cli.py`, `src/pianoflow/verify.py`
- Test: `tests/test_verify.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: the `view` fields of Task 3 and the two actions of Task 4.
- Produces: `verify.black_timeout_s(duration_s: float) -> float` = `max(4 * 3600, 1.5 * duration_s)`; `detect_black(ff, path, duration_s: float = 0.0)` uses it for both the GPU and the CPU run; its caller in `cli.py` passes `plan.total_s`.

- [ ] **Step 1: Failing tests**: `black_timeout_s(3 * 3600) == 4 * 3600`, `black_timeout_s(12 * 3600) == 18 * 3600`; `cmd_plan` on 12 short clips with `--duration 0:10:00` exits `EXIT_OK` and prints a line containing `"lượt"`.
- [ ] **Step 2: Run** — fail.
- [ ] **Step 3: Implement.**
  - `review.js` `renderTiles`: draw a `grid-mark` before each `sections[k].at` with `"<label> · <mm:ss>"`; drop the 15-minute marker. Summary note: `"Phần đẹp <clock> (<do app tự chọn | dựng trong Premiere>) · <N> lượt trộn, mỗi lượt đủ khoảng <clock>."` The repeat note text covers `"video này"`.
  - `render.html`: next to the two existing Premiere buttons add `Xuất phần đẹp cho Premiere` (`#rv-export-beauty`) and `Nhập phần đẹp từ Premiere…` (`#rv-import-beauty`), wired like the existing pair (same file picker, disabled while a job runs); update the help list item to describe both ways in two sentences.
  - `cli.py` `cmd_plan`: summary line `"… phần đẹp X clip, N lượt trộn, tổng …"`.
- [ ] **Step 4: Run** the suite; then open the render app from the repo, plan a video and check by eye: section marks, both new buttons, shuffle, undo. Record what was checked.
- [ ] **Step 5: Commit** `feat(app): show the beauty part and the rounds; verification scales with the length`

---

### Task 6: Real run and release 0.6.0

**Files:**
- Modify: `src/pianoflow/app/__init__.py` (`APP_VERSION = "0.6.0"`), `tools/build_portable.py` (`VERSION = "0.6.0"`), the portable render guide if it describes "không lặp footage".

- [ ] **Step 1:** With the real catalog (`G:\Video clone`), plan a 10-minute video from one small topic (Iceland, about 3 minutes of footage) and render it on the GPU. Expected: the verification report passes, the file is 10:00, clips visibly repeat in a different order.
- [ ] **Step 2:** Export the beauty part, reorder two clips by editing the XML (or in Premiere if available), import, render again. Expected: the head follows the XML.
- [ ] **Step 3:** Bump the version, build both packages with `tools/build_portable.py` (see the repo's build notes), copy `config.toml`/`app_state.json` from the 0.5.1 folders.
- [ ] **Step 4:** Commit `release: 0.6.0 — rounds, beauty part, looping music` and report what was and was not verified (a 12-hour render is not part of this plan).
