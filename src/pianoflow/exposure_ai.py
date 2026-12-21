"""Small supervised exposure regressor. Inference stays on the render machine.

Input N x H x W x 3, uint8 RGB. The multilayer perceptron was trained with
paired synthetic lighting distributions and their exposure perturbations.
This estimates a photographic correction, not scene labels or artistic intent.
Output is an absolute gamma at full strength. Aggregate in log space so each
source, including repeats and both sides of a dissolve, has a stable curve.
"""
from functools import lru_cache
import numpy as np

MODEL_VERSION = "hm-exposure-1"
LOW, HIGH = .80, 1.42


def _features(rgb):
    """Vectorized robust statistics, ordering identical at training and inference."""
    r, g, b = rgb.transpose(3, 0, 1, 2)
    y = .2126 * r + .7152 * g + .0722 * b
    n, h, w = y.shape
    flat = y.reshape(n, -1)
    vals = np.quantile(flat, (.005,.03,.10,.25,.5,.75,.90,.97,.995), axis=1).T
    # Keep coarse lighting layout, highlight colour, and occupancy separate.
    # A skyline and a backlit foreground can share one global average.
    axes = (1, 2)
    mean = lambda a: np.mean(a, axis=axes)
    tint = r - b
    spread = rgb.max(axis=-1) - rgb.min(axis=-1)
    high = y >= vals[:, 6, None, None]
    other = [
        mean(y), np.std(y, axis=axes), mean(y < .045), mean(y < .18),
        mean(y > .82), mean(y > .96), mean(rgb.max(axis=3) > .988),
        mean(y[:, :h//3]), mean(y[:, 2*h//3:]), mean(y[:, h//4:3*h//4, w//4:3*w//4]),
        mean(spread), mean(tint), mean(high*tint) / np.maximum(mean(high), .01),
        mean(high*spread) / np.maximum(mean(high), .01),
    ]
    return np.column_stack((vals, *other)).astype(np.float32)


@lru_cache(maxsize=1)
def _weights():
    from ._exposure_weights import COEFFICIENTS, VERSION
    if VERSION != MODEL_VERSION:
        raise ValueError("Phiên bản mô hình không khớp.")
    return tuple(np.asarray(k, dtype=np.float32) for k in COEFFICIENTS)


def _predict(x):
    center, scale, w1, b1, w2, b2, w3, b3 = _weights()
    h = np.tanh(np.clip((x - center) / scale, -4, 4) @ w1 + b1)
    h = np.tanh(h @ w2 + b2)
    return (h @ w3 + b3).ravel() * .25


def estimate(frames):
    """Return full-strength gamma or None if the source cannot be measured."""
    a = np.asarray(frames)
    if a.dtype != np.uint8 or a.ndim != 4 or not len(a) or min(a.shape[1:3]) < 8 or a.shape[3] != 3:
        return None
    # Fixed, low-memory subsets of the existing quality analysis frames.
    sy, sx = max(1, a.shape[1]//90), max(1, a.shape[2]//160)
    f = _features(a[:, sy//2::sy, sx//2::sx].astype(np.float32) / 255)
    # Ignore fades, blank frames and flat graphics. Never stretch a black frame.
    valid = (f[:, 8]-f[:, 0] > .055) & (f[:, 9] > .028) & (f[:, 9] < .982)
    if not valid.any():
        return 1.
    f = f[valid]
    pred = _predict(f)
    if not np.isfinite(pred).all():
        return None
    # Veto an adjustment if the majority of the frame already leans the
    # other way. This matters when extreme highlights dominate the scene.
    pred = np.where((f[:,4] < .37) & (f[:,9] < .43), np.maximum(pred,0.), pred)
    pred = np.where((f[:,4] > .48) | (f[:,9] > .48), np.minimum(pred,0.), pred)
    # The original values are closer to correct than a speculative change
    # when middle grey and the distribution's centre are both balanced.
    normal = (f[:,4] > .38) & (f[:,4] < .54) & (f[:,9] > .38) & (f[:,9] < .54)
    pred = np.where(normal, np.clip(pred*.55,-.11,.11), pred)
    # Conservative protection for low-key frames with isolated light and warm
    # silhouettes, as well as for high-key scenes retaining dark detail.
    pred = np.where((f[:,4]<.16) & (f[:,8]>.61), 0., pred)
    pred = np.where((f[:,4]<.38) & (f[:,21]>.22) & (f[:,8]>.68), 0., pred)
    pred = np.where((f[:,4]>.67) & (f[:,1]<.22), np.maximum(pred,-.055), pred)
    q1, middle, q3 = np.quantile(pred, [.25,.5,.75])
    if q1 < -.05 and q3 > .05:
        return 1.  # conflicting parts of a shot: prefer the original
    # A small deadband removes barely visible edits on well-exposed footage.
    log_g = np.sign(middle) * max(0., abs(middle)-.043)
    return round(float(np.clip(np.exp(log_g), LOW, HIGH)), 6)
