"""A rebuild that counts nothing keeps the estimate held before (ADR-018 and ADR-023,
Amendments 2026-11-29); ``calculation.py`` only, no mocks."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

_path = Path(__file__).resolve().parent.parent / "custom_components" / "effy" / "calculation.py"
_spec = importlib.util.spec_from_file_location("effy_calculation_keep_estimates", _path)
assert _spec is not None and _spec.loader is not None
calc: Any = importlib.util.module_from_spec(_spec)
sys.modules["effy_calculation_keep_estimates"] = calc
_spec.loader.exec_module(calc)

SLOT = datetime(2026, 11, 29, 6, 15, tzinfo=timezone.utc)


def _estimate(value: float) -> Any:
    return calc.EffEstimate(ratio=calc.DecayedRatio(num=value, den=1.0), counted_runs=3)


def test_standby_keeps_the_old_estimate_and_survives_a_restart() -> None:
    old = calc.DrainState(estimate=12.5, count=40, last_value=11.0, last_source="sensor.a")
    kept = calc.drain_keep_estimate(calc.DrainState(last_slot=SLOT, first_slot=SLOT), old)
    assert (kept.estimate, kept.count, kept.last_value) == (12.5, 40, 11.0)
    assert kept.last_slot == SLOT
    restored = calc.drain_state_from_restore(calc.drain_restore_data(kept))
    assert restored is not None and restored.estimate == 12.5 and restored.count == 40


def test_standby_takes_the_replays_estimate_when_it_has_one() -> None:
    old = calc.DrainState(estimate=12.5, count=40)
    new = calc.DrainState(estimate=9.0, count=2)
    assert calc.drain_keep_estimate(new, old) is new
    assert calc.drain_keep_estimate(calc.DrainState(), None).estimate is None


def test_efficiency_keeps_each_kind_the_replay_did_not_count() -> None:
    old = calc.RunState(charge=_estimate(0.9), discharge=_estimate(0.95))
    rebuilt = calc.RunState(discharge=_estimate(0.97), last_slot=SLOT)
    kept = calc.run_keep_estimates(rebuilt, old)
    assert kept.charge is old.charge and kept.discharge is rebuilt.discharge
    assert kept.last_slot == SLOT
    restored = calc.run_state_from_restore(calc.run_restore_data(kept))
    assert restored is not None and restored.charge.value == 0.9


def test_efficiency_without_an_earlier_state_or_estimate_stays_empty() -> None:
    rebuilt = calc.RunState()
    assert calc.run_keep_estimates(rebuilt, None) is rebuilt
    assert calc.run_keep_estimates(rebuilt, calc.RunState()) is rebuilt


def test_the_last_recorded_values_seed_only_what_is_missing() -> None:
    seeded = calc.drain_seed_estimate(calc.DrainState(), 1.7)
    assert seeded.estimate == 1.7
    assert calc.drain_seed_estimate(calc.DrainState(estimate=5.0), 1.7).estimate == 5.0
    assert calc.drain_seed_estimate(calc.DrainState(), None).estimate is None

    run = calc.run_seed_estimates(
        calc.RunState(discharge=_estimate(0.97), last_slot=SLOT), 93.0, 98.3
    )
    assert run.charge.value == pytest.approx(0.93) and run.discharge.value == 0.97
    assert calc.run_seed_estimates(calc.RunState(), None, 0.0) == calc.RunState()

    valley = calc.valley_seed_estimate(calc.ValleyState(), 89.2)
    assert valley.estimate.value == pytest.approx(0.892)
    restored = calc.run_state_from_restore(calc.run_restore_data(run))
    assert restored is not None and restored.charge.value == pytest.approx(0.93)


def test_the_battery_keeps_the_old_estimate_only_when_the_replay_has_none() -> None:
    old = calc.ValleyState(
        estimate=calc.ValleyEstimate(ratio=calc.DecayedRatio(num=0.9, den=1.0), counted_spans=2)
    )
    empty = calc.ValleyState(last_slot=SLOT)
    assert calc.valley_keep_estimate(empty, old).estimate is old.estimate
    assert calc.valley_keep_estimate(empty, old).last_slot == SLOT
    own = calc.ValleyState(
        estimate=calc.ValleyEstimate(ratio=calc.DecayedRatio(num=0.8, den=1.0), counted_spans=1)
    )
    assert calc.valley_keep_estimate(own, old) is own
    assert calc.valley_keep_estimate(empty, None) is empty
