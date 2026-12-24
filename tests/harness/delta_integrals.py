"""Moved from ``test_delta_integrals.py``."""

from __future__ import annotations
from datetime import datetime, timezone
from types import ModuleType
from typing import Any
from zoneinfo import ZoneInfo
from tests.harness.loader import load, new_package

__all__ = [
    "BERLIN",
    "COMBINED_TODAY",
    "COMBINED_TOTAL",
    "MIDNIGHT",
    "NOW",
    "PV_A",
    "PV_B",
    "TODAY_A",
    "TODAY_B",
    "UTC",
    "YESTERDAY",
    "_all",
    "_calc",
    "_di",
    "_restore",
]
_PKG = "effy_delta_integrals_under_test"


def _load() -> tuple[ModuleType, ModuleType]:
    new_package(_PKG)
    loaded: dict[str, ModuleType] = {}
    for name in ("calculation", "delta_integrals"):
        mod = load(_PKG, name)
        loaded[name] = mod
    return loaded["calculation"], loaded["delta_integrals"]


_calc, _di = _load()

UTC = timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")

PV_A = "sensor.pv_a"
PV_B = "sensor.pv_b"
TODAY_A = "sensor.effy_pv_a_delta_integral_today"
TODAY_B = "sensor.effy_pv_b_delta_integral_today"
COMBINED_TODAY = "sensor.effy_pv_deltasum_integral_today"
COMBINED_TOTAL = "sensor.effy_pv_deltasum_integral_total"

NOW = datetime(2026, 11, 10, 12, 30, tzinfo=UTC)  # 13:30 in Berlin
MIDNIGHT = datetime(2026, 11, 10, 0, 0, tzinfo=BERLIN)
YESTERDAY = datetime(2026, 11, 9, 0, 0, tzinfo=BERLIN)


def _restore(
    integrals: Any,
    entity_id: str,
    kind: str,
    source: str | None,
    value: float | None,
    last_reset: datetime | None = MIDNIGHT,
    unit: str = "kWh",
    now: datetime = NOW,
) -> Any:
    return integrals.restore(
        entity_id=entity_id,
        kind=kind,
        source=source,
        unit=unit,
        value=value,
        last_reset=last_reset,
        now=now,
        tz=BERLIN,
    )


def _all(values: dict[str, float | None] | None = None) -> Any:
    """All four sensors of two PV inputs, restored with ``values`` (None: nothing restored)."""
    values = values or {}
    integrals = _di.DeltaIntegrals()
    _restore(integrals, TODAY_A, "today", PV_A, values.get(TODAY_A), unit="Wh")
    _restore(integrals, TODAY_B, "today", PV_B, values.get(TODAY_B), unit="kWh")
    _restore(integrals, COMBINED_TODAY, "today", None, values.get(COMBINED_TODAY))
    _restore(integrals, COMBINED_TOTAL, "total", None, values.get(COMBINED_TOTAL), last_reset=None)
    return integrals
