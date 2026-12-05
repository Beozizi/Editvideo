import importlib.util
from fractions import Fraction
from pathlib import Path

import pytest

from pianoflow.catalog import ClipRecord
from pianoflow.planner import timeline_length


def _tool():
    path = Path(__file__).parent.parent / "tools" / "dryrun_3h.py"
    spec = importlib.util.spec_from_file_location("dryrun_3h", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rec(i, dur=12.0):
    return ClipRecord(f"c{i}", f"T/c{i}.mov", "T", 1, 0.0, dur, Fraction(30000, 1001), 3840,
                      2160, "bt709", "bt709", [], 80.0, clone_rel=f"T/c{i}.mov.mp4")


@pytest.mark.parametrize("target", [30.0, 200.0, 1234.5])
def test_cycled_plan_repeats_with_distinct_ids_and_exact_length(target):
    plan = _tool().build_cycled_plan([_rec(i) for i in range(4)], "thu", target, None, "m")
    assert timeline_length(plan.items) == pytest.approx(target)
    assert plan.shortfall_s == 0.0
    ids = [it.clip_id for it in plan.items]
    assert len(ids) == len(set(ids))
    if target > 100:
        assert any("#r" in i for i in ids)
    assert all(it.src_out - it.src_in >= 4.0 - 1e-9 for it in plan.items)
