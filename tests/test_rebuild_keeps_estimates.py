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


def test_efficiency_keeps_the_resolution_the_replay_learned_none_for() -> None:
    """ADR-023 decision 15: the battery's crossings need the counters' resolution; after a
    recalculation it is the replay's where it learned one, else the one from before."""
    old = calc.RunState(resolution={"sensor.charge": 0.01, "sensor.discharge": 0.01})
    nothing = calc.RunState(last_slot=SLOT)
    kept = calc.run_keep_estimates(nothing, old)
    assert dict(kept.resolution) == {"sensor.charge": 0.01, "sensor.discharge": 0.01}
    assert kept.last_slot == SLOT
    # the replay's own value wins, the others fall back
    learned = calc.RunState(resolution={"sensor.charge": 0.001})
    mixed = calc.run_keep_estimates(learned, old)
    assert dict(mixed.resolution) == {"sensor.charge": 0.001, "sensor.discharge": 0.01}
    # nothing before, nothing learned: still nothing (a fresh install)
    assert calc.run_keep_estimates(nothing, calc.RunState()) is nothing
    # and it survives a restart with the rest of the state
    restored = calc.run_state_from_restore(calc.run_restore_data(kept))
    assert restored is not None and dict(restored.resolution) == dict(kept.resolution)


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

    restored = calc.run_state_from_restore(calc.run_restore_data(run))
    assert restored is not None and restored.charge.value == pytest.approx(0.93)


def _band(value: float) -> Any:
    return calc.BandEstimate(ratio=calc.DecayedRatio(num=value, den=1.0), episodes=2)


def test_the_battery_keeps_the_old_bands_the_replay_measured_nothing_in() -> None:
    old = calc.BatteryState(bands=(_band(0.9), _band(0.8), *calc.BatteryState().bands[2:]))
    rebuilt = calc.BatteryState(
        last_slot=SLOT, bands=(calc.BandEstimate(), _band(0.7), *calc.BatteryState().bands[2:])
    )
    kept = calc.battery_keep_estimate(rebuilt, old)
    assert kept.bands[0] is old.bands[0] and kept.bands[1] is rebuilt.bands[1]
    assert kept.last_slot == SLOT
    assert calc.battery_keep_estimate(rebuilt, None) is rebuilt
    assert calc.battery_keep_estimate(old, old) is old
