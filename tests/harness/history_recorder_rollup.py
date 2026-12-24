"""Moved from ``test_history_recorder_rollup.py``."""

from __future__ import annotations
from datetime import datetime
import pytest
from tests.support import StrictRecorderMixin
from tests.harness.history_phase_timing import _world
from tests.harness.history_recent_equivalence import (
    _reads,
    patch_get_recorder,
    _history,
    _install,
    _ts,
)
from tests.harness.history_write_only_changed import (
    REAL_UNITS,
    REAL_WRITE,
    StoredRecorder,
    _install_ha_api,
)

__all__ = ["EFFY", "OTHER", "StrictRecorder", "_at", "_compiled_through", "_rig"]
EFFY = [
    "sensor.effy_effective_pv_sum_now",  # the PV combined series (TASK-0045a), a recorded sensor
    "sensor.effy_out_power",
    "sensor.effy_pv",
    "sensor.effy_pv_power",
    "sensor.effy_pv_share_now",  # the PV share (TASK-0046), a recorded sensor with a % unit
    "sensor.effy_pv_w",
    "sensor.effy_pv_w_smoothed",
]
SOURCES = ["sensor.pv", "sensor.out", "sensor.pv_w"]
OTHER = "sensor.house_energy"  # an entity of another integration, recorded natively


def _at(hour: int, minute: int, second: int = 0) -> datetime:
    return _ts(hour, minute, second, day=10)


class StrictRecorder(StrictRecorderMixin, StoredRecorder):
    pass


def _rig(
    monkeypatch: pytest.MonkeyPatch, *, effy_recorded: bool = True
) -> tuple[StrictRecorder, dict[str, str]]:
    """The real writer and read over a recorder that rejects a duplicate insert."""
    world = _world()
    _install(monkeypatch, world)
    recorder = StrictRecorder()
    recorder.strict_setup((EFFY if effy_recorded else []) + SOURCES + [OTHER])
    _install_ha_api(monkeypatch, recorder)
    patch_get_recorder(monkeypatch, lambda _hass: recorder)
    monkeypatch.setattr(_history.writer, "_write_recorder_statistics", REAL_WRITE)
    sources = dict(world.units)
    monkeypatch.setattr(
        _reads,
        "_get_statistics_units",
        lambda hass, ids: {**sources, **REAL_UNITS(hass, list(ids))},
    )
    return recorder, sources


def _compiled_through(recorder: StrictRecorder, last: datetime) -> None:
    """The recorder has been running since 10:00 and compiled every period up to ``last``."""
    recorder.compile_through(last, first=_at(10, 0))
