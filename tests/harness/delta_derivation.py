"""Moved from ``test_delta_derivation.py``."""

from __future__ import annotations
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
import pytest
from tests.harness.history_recent_equivalence import _reads, patch_get_recorder, _options
from tests.harness.history_write_only_changed import (
    REAL_UNITS,
    StoredRecorder,
    _install_ha_api,
)

__all__ = [
    "COMBINED_TODAY",
    "COMBINED_TOTAL",
    "EFF_A",
    "NOW",
    "OPTIONS",
    "OUT",
    "PV_A",
    "TODAY_A",
    "TODAY_B",
    "UTC",
    "_Recorder",
    "_hass",
    "_store",
    "_u",
    "_world",
]

UTC = timezone.utc
PV_A = "sensor.pv_a"  # effective series in W
PV_B = "sensor.pv_b"  # effective series in kW
OUT = "sensor.out"
EFF_A = "sensor.effy_pv_a"
EFF_B = "sensor.effy_pv_b"
TODAY_A = "sensor.effy_pv_a_delta_integral_today"
TODAY_B = "sensor.effy_pv_b_delta_integral_today"
COMBINED_TODAY = "sensor.effy_pv_deltasum_integral_today"
COMBINED_TOTAL = "sensor.effy_pv_deltasum_integral_total"


def _u(day: int, hour: int, minute: int = 0, month: int = 11) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


# ---------------------------------------------------------------------------
# The reader, the writer and the orchestration
# ---------------------------------------------------------------------------


class _Recorder(StoredRecorder):
    """The stateful recorder, and the metadata of every import."""

    def __init__(self) -> None:
        super().__init__()
        self.metadata: list[dict[str, Any]] = []

    def async_import_statistics(self, metadata: Any, stats: Any, table: Any) -> None:
        self.metadata.append(dict(metadata))
        super().async_import_statistics(metadata, stats, table)

    def has_sum_rows(self, sid: str, table: str) -> dict[datetime, dict[str, Any]]:
        return {ts: row for (t, s, ts), row in self.rows.items() if t == table and s == sid}


def _hass() -> Any:
    return SimpleNamespace(config=SimpleNamespace(time_zone="Europe/Berlin"))


def _store(
    recorder: _Recorder,
    statistic_id: str,
    unit: str,
    five: dict[datetime, float] | None = None,
    hourly: dict[datetime, float] | None = None,
) -> None:
    """Rows of an effective series, as an earlier run of Effy wrote them."""
    recorder.units[statistic_id] = unit
    for table, rows in (("5minute", five or {}), ("hour", hourly or {})):
        for ts, mean in rows.items():
            recorder.rows[(table, statistic_id, ts)] = {
                "mean": mean,
                "state": mean,
                "min": None,
                "max": None,
                "sum": None,
                "last_reset": None,
            }


def _world(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    recorder = _Recorder()
    _install_ha_api(monkeypatch, recorder)
    patch_get_recorder(monkeypatch, lambda _hass: recorder)
    monkeypatch.setattr(_reads, "_get_statistics_units", REAL_UNITS)
    # A (W): an hour of the day before, two older hours, two 5-minute rows
    _store(
        recorder,
        EFF_A,
        "W",
        five={_u(10, 10): 120.0, _u(10, 10, 5): 120.0, _u(10, 10, 10): 240.0},
        hourly={_u(9, 20): 60.0, _u(10, 8): 600.0, _u(10, 9): 300.0},
    )
    # B (kW): two 5-minute rows
    _store(recorder, EFF_B, "kW", five={_u(10, 10): 0.6, _u(10, 10, 5): 0.6, _u(10, 10, 10): 0.6})
    return recorder


NOW = _u(
    10, 10, 12
)  # settled_before: 10:10, so the slots at 10:00 and 10:05 are the last completed
OPTIONS = _options([PV_A, PV_B], [OUT])
