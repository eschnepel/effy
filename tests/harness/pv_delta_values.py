"""Moved from ``test_pv_delta_values.py``."""

from __future__ import annotations
from datetime import datetime
from typing import Any
from tests.harness.history_phase_timing import PV, PW
from tests.harness.history_recent_equivalence import _history
from tests.harness.history_write_only_changed import (
    StoredRecorder,
)

__all__ = ["EFF_PV", "EFF_PW", "_deltas", "_energy", "_rows"]
EFF_PV = _history._effy_entity_id(PV)  # energy family: effective series in kW
EFF_PW = _history._effy_entity_id(PW)  # power family: effective series in W


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def _deltas(result: Any) -> dict[str, tuple[float, str]] | None:
    assert len(result) == 5  # written, recalculated_from, touched, last_values, deltas
    deltas: dict[str, tuple[float, str]] | None = result[4]
    return deltas


def _rows(recorder: StoredRecorder, statistic_id: str) -> dict[datetime, float]:
    return {ts: row["mean"] for ts, row in recorder.short(statistic_id).items()}


def _energy(new: dict[datetime, float], stored: dict[datetime, float]) -> float:
    return sum((value - stored.get(ts, 0.0)) * 5 / 60 for ts, value in new.items())
