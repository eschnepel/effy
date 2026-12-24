"""Moved from ``test_household_consumption.py``."""

from __future__ import annotations
from datetime import datetime, timedelta
from typing import Any
import pytest
from tests.harness.additional_sensors_series import _slots
from tests.harness.history_recent_equivalence import (
    _reads,
    patch_get_recorder,
    _const,
    _FrozenDatetime,
    _history,
    _install,
    _options,
    _SensorStateClass,
    _ts,
    _World,
)
from tests.harness.history_write_only_changed import (
    REAL_UNITS,
    REAL_WRITE,
    StoredRecorder,
    _install_ha_api,
)

__all__ = [
    "ALL_SLOTS",
    "CHARGE",
    "CONSUMPTION",
    "DISCHARGE",
    "EPS",
    "HI",
    "HI_KEY",
    "MIXED",
    "PV",
    "SYS_EXPORT",
    "SYS_IMPORT",
    "_Rig",
    "_counter",
    "_mixed_world",
    "_options_for",
    "_power_world",
]

HI_KEY = _const.CONF_HOUSEHOLD_IMPORT_SENSOR
CONSUMPTION = _const.HOUSEHOLD_CONSUMPTION_ENTITY_ID

PV = "sensor.pv_w"  # PV input
SYS_IMPORT = "sensor.bms_grid_in"  # the system's grid import counter (a BMS input)
DISCHARGE = "sensor.bms_discharge"  # the other BMS input
CHARGE = "sensor.bms_charge"  # an output
SYS_EXPORT = "sensor.bms_grid_out"  # the system's grid export counter (an output)
EPS = "sensor.eps_w"  # the signed EPS sensor (an input, ADR-026)
HI = "sensor.house_import"

ALL_SLOTS = _slots(0, 48)  # 09:00 .. 12:55, the window of ``_compute``


def _options_for(
    *, household: dict[str, str] | None = None, eps: bool = False, outputs: bool = True
) -> dict[str, Any]:
    options = _options([PV], [CHARGE, SYS_EXPORT] if outputs else [], [SYS_IMPORT, DISCHARGE])
    if eps:
        options[_const.CONF_EPS_SENSOR] = EPS
    options.update(household or {})
    return options


def _power_world(**sensors: Any) -> _World:
    """Power-family sensors: a constant, ``(constant, unit)`` or an explicit ``{slot: value}``."""
    world = _World()
    for eid, spec in sensors.items():
        if isinstance(spec, dict):
            means, unit = spec, "W"
        elif isinstance(spec, tuple):
            means, unit = {slot: spec[0] for slot in ALL_SLOTS}, spec[1]
        else:
            means, unit = {slot: spec for slot in ALL_SLOTS}, "W"
        world.power_means[eid] = means
        world.units[eid] = unit
        world.state_classes[eid] = _SensorStateClass.MEASUREMENT
    return world


def _counter(wh_per_slot: float) -> list[tuple[datetime, str]]:
    """An energy counter in Wh that rises by ``wh_per_slot`` every 5 minutes (08:55 to 14:00)."""
    return [
        (_ts(8, 55) + timedelta(minutes=5 * i), f"{1000.0 + wh_per_slot * i:.1f}")
        for i in range(62)
    ]


def _mixed_world() -> _World:
    """The household import and the system's grid export are counters (300 W and 240 W), the rest
    power sensors: PV 500 W, system import 100 W, EPS output 50 W. Consumption: 490 W."""
    world = _power_world(**{PV: 500.0, SYS_IMPORT: 100.0, DISCHARGE: 0.0, CHARGE: 600.0, EPS: 50.0})
    for sensor, means in world.power_means.items():  # the counters run to 14:00: so do these
        value = next(iter(means.values()))
        world.power_means[sensor] = {slot: value for slot in _slots(0, 64)}
    for sensor, wh in ((HI, 25.0), (SYS_EXPORT, 20.0)):
        world.energy[sensor] = _counter(wh)
        world.units[sensor] = "Wh"
        world.state_classes[sensor] = _SensorStateClass.TOTAL_INCREASING
    return world


MIXED = _options_for(household={HI_KEY: HI}, eps=True)


class _Rig:
    """The real writer against the stateful recorder of ``test_history_write_only_changed``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, world: _World) -> None:
        self.world = world
        _install(monkeypatch, world)
        self.recorder = StoredRecorder()
        _install_ha_api(monkeypatch, self.recorder)
        patch_get_recorder(monkeypatch, lambda _hass: self.recorder)
        monkeypatch.setattr(_history.writer, "_write_recorder_statistics", REAL_WRITE)
        sources = dict(world.units)
        monkeypatch.setattr(
            _reads,
            "_get_statistics_units",
            lambda hass, ids: {**sources, **REAL_UNITS(hass, list(ids))},
        )
        _FrozenDatetime.frozen = _ts(13, 5, 5)

    async def run(self) -> Any:
        return await _history.async_recalculate_history(object(), MIXED)
