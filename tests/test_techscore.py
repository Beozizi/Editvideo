import numpy as np

from pianoflow.techscore import measure, sample_frames, tech_score


def _checker(n=4, h=270, w=480, cell=8, lo=60, hi=200):
    yy, xx = np.indices((h, w))
    base = np.where(((yy // cell) + (xx // cell)) % 2 == 0, hi, lo).astype(np.uint8)
    return np.stack([np.stack([base] * 3, axis=-1)] * n)


def _box_blur(frames, k=15):
    out = []
    for f in frames.astype(np.float32):
        pad = k // 2
        p = np.pad(f, ((pad, pad), (pad, pad), (0, 0)), mode="edge")
        c = p.cumsum(0).cumsum(1)
        c = np.pad(c, ((1, 0), (1, 0), (0, 0)))
        s = c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]
        out.append(s / (k * k))
    return np.clip(np.round(out), 0, 255).astype(np.uint8)


def test_sharp_beats_blurred():
    sharp = _checker(lo=40, hi=215)
    blur = _box_blur(sharp)
    assert tech_score(measure(sharp)) > tech_score(measure(blur)) + 15


def test_black_clip_scores_low():
    m = measure(np.zeros((4, 270, 480, 3), np.uint8))
    assert m.black_ratio == 1.0
    assert tech_score(m) < 15


def test_overexposed_penalised():
    over = np.full((4, 270, 480, 3), 250, np.uint8)
    assert tech_score(measure(over)) < tech_score(measure(_checker()))


def test_color_means():
    f = np.zeros((4, 270, 480, 3), np.uint8)
    f[..., 0], f[..., 1], f[..., 2] = 200, 100, 50
    m = measure(f)
    assert m.mean_v > 0.5 > m.mean_u


def test_sample_frames_shape(ff, make_clip):
    clip = make_clip("six", 6)
    fr = sample_frames(ff, clip, 6.0)
    assert fr.shape == (8, 270, 480, 3) and fr.dtype == np.uint8
