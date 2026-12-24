"""Slot length and alignment, state parsing and the restore of times and numbers.

Pure: no Home Assistant, no I/O (ADR-000 §3).
"""

from __future__ import annotations
from datetime import datetime, timedelta
from typing import Any


def _parse_energy_state(state: str) -> float | None:
    """Parse a raw recorder state string as a float, or None if invalid.

    None covers "unavailable", "unknown", and any other non-numeric
    string — used by trapezoidal_slot_contributions to detect offline
    gaps, which is why the caller must pass the *unfiltered* raw state
    history (including non-numeric entries), not a numeric-only series.
    """
    try:
        return float(state)
    except (TypeError, ValueError):
        return None


def _slot_aligned(ts: datetime, slot_width: timedelta) -> datetime:
    """Round a timestamp down to its containing slot's start."""
    return ts - timedelta(seconds=ts.timestamp() % slot_width.total_seconds())


_DRAIN_SLOT = timedelta(minutes=5)


def _restore_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _restore_number(value: Any, *, minimum: float = 0.0) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if number == number and number >= minimum and number != float("inf") else None
