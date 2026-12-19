import re
import subprocess

from pianoflow.music import (
    MusicPlan, Track, bed_length, build_audio, fill, list_tracks, measure_track, plan_music,
    prepare_music, recount,
)


def _probe_duration(ff, path) -> float:
    out = subprocess.run(
        [str(ff.ffprobe), "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True).stdout
    return float(out.strip())


def _t(tmp_path, name, dur=100.0):
    return Track(tmp_path / f"{name}.mp3", dur, -20.0)


def test_music_loops_when_the_folder_is_short(tmp_path):
    tracks = [Track(tmp_path / f"t{i}.mp3", 300.0, -20.0) for i in range(10)]
    plan = plan_music(tracks, 10800.0, seed=1)
    assert plan.shortfall_s == 0 and bed_length(plan.tracks) >= 10800.0 and plan.pool == []
    assert abs(plan.total_s - bed_length(plan.tracks)) < 1e-6
    names = [t.path.name for t in plan.tracks]
    assert names[:10] != names[10:20] and sorted(names[:10]) == sorted(names[10:20])
    assert all(x != y for x, y in zip(names, names[1:]))
    # no more than is needed, and deterministic per seed
    assert bed_length(plan.tracks[:-1]) < 10800.0
    assert [t.path for t in plan_music(tracks, 10800.0, 1).tracks] == [t.path for t in plan.tracks]


def test_single_track_repeats(tmp_path):
    plan = plan_music([_t(tmp_path, "a")], 450.0, seed=1)
    assert plan.shortfall_s == 0 and len(plan.tracks) >= 5


def test_no_music_stays_short(tmp_path):
    plan = plan_music([], 450.0, seed=1)
    assert plan.tracks == [] and plan.shortfall_s == 450.0


def test_fill_uses_the_pool_before_repeating(tmp_path):
    a, b = _t(tmp_path, "a"), _t(tmp_path, "b")
    short = recount(MusicPlan([a], 0.0, 0.0, [b]), 350.0)
    got = fill(short, 350.0, seed=3)
    assert got.shortfall_s == 0 and got.tracks[:2] == [a, b] and got.pool == []
    assert fill(got, 350.0, seed=3).tracks == got.tracks  # long enough: unchanged


def test_plan_music_stops_when_covered(tmp_path):
    tracks = [Track(tmp_path / f"t{i}.mp3", 300.0, -20.0) for i in range(10)]
    plan = plan_music(tracks, 700.0, seed=2)
    assert plan.shortfall_s == 0
    assert plan.total_s >= 700.0
    assert len(plan.tracks) == 3


def test_list_tracks_sorted_with_sub_folders(tmp_path):
    # a music folder that only holds album folders must not look empty
    (tmp_path / "b.mp3").write_bytes(b"x")
    (tmp_path / "a.WAV").write_bytes(b"x")
    (tmp_path / "c.txt").write_bytes(b"x")
    (tmp_path / "Album 2" / "deep").mkdir(parents=True)
    (tmp_path / "Album 2" / "deep" / "e.flac").write_bytes(b"x")
    (tmp_path / "album 1").mkdir()
    (tmp_path / "album 1" / "d.mp3").write_bytes(b"x")
    (tmp_path / "album 1" / "cover.jpg").write_bytes(b"x")
    got = [p.relative_to(tmp_path).as_posix() for p in list_tracks(tmp_path)]
    assert got == ["a.WAV", "album 1/d.mp3", "Album 2/deep/e.flac", "b.mp3"]


def test_build_audio_loudness(ff, make_tone, tmp_path):
    vols = [-30, -10, -20, -25]
    tones = [make_tone(f"t{i}", 60, 220 + 110 * i, v) for i, v in enumerate(vols)]
    tracks = [measure_track(ff, p) for p in tones]
    assert abs(tracks[0].duration - 60) < 0.2
    plan = plan_music(tracks, 200.0, seed=3)
    out = tmp_path / "bed.m4a"
    progress = []
    build_audio(ff, plan, 200.0, out, on_progress=progress.append)
    assert abs(_probe_duration(ff, out) - 200.0) < 0.1
    assert progress and progress[-1] == 1.0
    err = ff.run(["-i", out, "-af", "ebur128=peak=true", "-f", "null", "-"])
    summary = err[err.rindex("Summary:"):]
    i = float(re.search(r"I:\s+(-?[\d.]+) LUFS", summary).group(1))
    peak = float(re.search(r"Peak:\s+(-?[\d.]+) dBFS", summary).group(1))
    assert abs(i - (-14.0)) <= 1.0
    assert peak <= -0.9


def test_build_audio_repeats_a_single_track(ff, make_tone, tmp_path):
    t = measure_track(ff, make_tone("solo", 20, 330, -20))
    plan = plan_music([t], 100.0, seed=0)
    assert len(plan.tracks) >= 5 and plan.shortfall_s == 0
    out = tmp_path / "looped.m4a"
    build_audio(ff, plan, 100.0, out)
    assert abs(_probe_duration(ff, out) - 100.0) < 0.15


def test_build_audio_of_a_bed_that_is_too_short(ff, make_tone, tmp_path):
    t = measure_track(ff, make_tone("solo", 20, 330, -20))
    plan = recount(MusicPlan([t], 0.0, 0.0), 100.0)   # an editor removed tracks by hand
    out = tmp_path / "short.m4a"
    build_audio(ff, plan, 100.0, out)
    assert abs(_probe_duration(ff, out) - 20.0) < 0.15


def test_bad_track_skipped(ff, make_tone, tmp_path):
    make_tone("good", 10)
    (tmp_path / "bad.mp3").write_bytes(bytes(range(256)) * 40)
    logs = []
    plan = prepare_music(ff, tmp_path, 10.0, seed=1, log=logs.append)
    assert [t.path.name for t in plan.tracks] == ["good.mp3"]
    assert len(logs) == 1 and "Bỏ qua bài nhạc lỗi: bad.mp3" in logs[0]


def test_build_audio_uses_filter_script_for_long_commands(ff, make_tone, tmp_path, monkeypatch):
    import pianoflow.music as music

    monkeypatch.setattr(music, "_CMD_LIMIT", 100)
    ts = [measure_track(ff, make_tone(f"s{i}", 8, 300 + 50 * i)) for i in range(3)]
    plan = plan_music(ts, 20.0, seed=0)
    out = tmp_path / "o.m4a"
    build_audio(ff, plan, 20.0, out)
    assert abs(_probe_duration(ff, out) - 20.0) < 0.15   # 3 x 8 s loop into a fourth track
    assert not out.with_suffix(".filter.txt").exists()


def test_fade_out_ends_at_video_end_and_pad_is_silent(ff, make_tone, tmp_path):
    """M1: the 5 s fade must END at the video end; the +0.5 s pad after it is silent."""
    import re
    import subprocess

    t = measure_track(ff, make_tone("a", 20, volume_db=-6))
    plan = plan_music([t], 10.5, seed=1)
    out = tmp_path / "bed.m4a"
    build_audio(ff, plan, 10.5, out, fade_end_s=10.0)

    def max_db(ss, dur):
        r = subprocess.run([str(ff.ffmpeg), "-hide_banner", "-nostats", "-ss", str(ss), "-t",
                            str(dur), "-i", str(out), "-af", "volumedetect", "-f", "null", "-"],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        m = re.search(r"max_volume:\s*(-?inf|-?[0-9.]+) dB", r.stderr)
        return float(m.group(1)) if m and m.group(1) not in ("-inf", "inf") else -200.0

    assert max_db(9.7, 0.3) <= -50.0
    assert max_db(10.05, 0.4) <= -50.0
    assert max_db(4.0, 0.5) > -30.0  # still audible before the fade
    from pianoflow.music import _audio_duration
    assert abs(_audio_duration(ff, out) - 10.5) < 0.1
