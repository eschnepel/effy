"""Moved from ``test_coordinator_offset_scores.py``."""

from __future__ import annotations
from typing import Any
from tests.harness.coordinator_slot import (
    EffyCoordinator,
    _calc_mod,
    _FakeEntry,
    _FakeHass,
    _lock_probe,
    fresh_slot_job,  # noqa: F401
)

__all__ = ["_coordinator"]
PV = "sensor.pv"
DrainState = _calc_mod.DrainState
NoiseLevels = _calc_mod.NoiseLevels
STANDBY = DrainState(estimate=2.0, count=3)


def _coordinator(
    *, bms: list[str] | None = None, pv: list[str] | None = None, **options: Any
) -> EffyCoordinator:
    entry = _FakeEntry(
        [PV] if pv is None else pv, ["sensor.export"], ["sensor.grid"] if bms is None else bms
    )
    entry.options.update(options)
    coord = EffyCoordinator(_FakeHass(), entry)
    coord.estimates.preset(standby=STANDBY)
    coord.noise.preset(_calc_mod.NoiseLearned(levels={PV: NoiseLevels(17.0, 12.0)}))
    _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
    return coord
