"""Moved from ``test_loss_feed.py``."""

from __future__ import annotations
import random
from datetime import datetime, timedelta, timezone
from typing import Any
from tests.support import FakeClock, FakeStorage, role_options
from tests.harness.history_recent_equivalence import _history

__all__ = [
    "CHARGE",
    "DISCHARGE",
    "EXPORT",
    "FIRST",
    "GRID",
    "NOW",
    "OPTIONS",
    "PV",
    "SLOT",
    "STANDBY_ID",
    "STANDBY_W",
    "UTC",
    "_span",
    "_storage",
    "_values",
]

UTC = timezone.utc
SLOT = timedelta(minutes=5)
NOW = datetime(2026, 12, 16, 12, 0, 30, tzinfo=UTC)
FIRST = datetime(2026, 12, 16, 6, 0, tzinfo=UTC)
PV, GRID, DISCHARGE, CHARGE, EXPORT = (
    "sensor.pv",
    "sensor.grid",
    "sensor.discharge",
    "sensor.charge",
    "sensor.export",
)
STANDBY_ID = "sensor.effy_standby_power"
STANDBY_W = 2.0
OPTIONS = role_options([PV], [GRID, DISCHARGE], [CHARGE, EXPORT], max_history_days=2)


def _values(start: datetime) -> dict[str, float]:
    """What a slot carries: the raw PV mean, the derived powers (W) closing the balance."""
    rng = random.Random(int(start.timestamp()))
    raw = rng.choice([0.0, 12.0, 17.0, rng.uniform(30.0, 300.0)])
    grid = rng.choice([0.0, rng.uniform(30.0, 300.0)])
    discharge = rng.choice([0.0, 0.0, rng.uniform(30.0, 300.0)])
    pv = 0.0 if raw <= 17.0 else raw - 12.0
    charge = max(pv + 0.9 * grid + 0.95 * discharge - STANDBY_W, 0.0)
    return {"raw": raw, "pv": pv, "grid": grid, "discharge": discharge, "charge": charge}


def _span(first: datetime, last: datetime) -> list[datetime]:
    return [first + i * SLOT for i in range(int((last - first) / SLOT) + 1)]


def _storage(first: datetime = FIRST, last: datetime = NOW - SLOT) -> Any:
    """The faked recorder with the rows of every slot from ``first`` to ``last``."""
    storage = FakeStorage(FakeClock(NOW))
    for sid in (PV, GRID, DISCHARGE, CHARGE, EXPORT):
        storage.state_classes[sid] = "measurement"
    for start in _span(first, last):
        v = _values(start)
        storage.add_row(PV, start, v["raw"])
        storage.add_row(_history._effy_smoothed_entity_id(GRID), start, v["grid"])
        storage.add_row(_history._effy_smoothed_entity_id(DISCHARGE), start, v["discharge"])
        storage.add_row(CHARGE, start, v["charge"])
        storage.add_row(EXPORT, start, 0.0)
        storage.add_row(STANDBY_ID, start, STANDBY_W)
    return storage
