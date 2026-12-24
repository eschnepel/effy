"""Moved from ``test_standby.py``."""

from __future__ import annotations
from datetime import datetime, timedelta, timezone

__all__ = ["RawStates", "T0", "UTC", "_simulate_counter"]

UTC = timezone.utc
T0 = datetime(2026, 1, 10, 22, 0, 0, tzinfo=UTC)

RawStates = list[tuple[datetime, str]]


def _simulate_counter(
    segments: list[tuple[datetime, datetime, int]],
    start: datetime,
    end: datetime,
    resolution_wh: int = 10,
    base_kwh: float = 12.30,
    jitter_s: int = 0,
) -> RawStates:
    """Raw state history of a kWh counter with ``resolution_wh`` resolution fed by
    piecewise-constant power ``segments`` (overlapping segments add up). Integer
    arithmetic only — jump times are exact."""
    total_s = int((end - start).total_seconds())
    watts = [0] * total_s
    for seg_start, seg_end, w in segments:
        for i in range(
            int((seg_start - start).total_seconds()), int((seg_end - start).total_seconds())
        ):
            if 0 <= i < total_s:
                watts[i] += w
    states: RawStates = [(start, f"{base_kwh:.2f}")]
    energy_ws = 0
    quantum_ws = resolution_wh * 3600
    jumps_seen = 0
    for i in range(total_s):
        energy_ws += watts[i]
        steps = energy_ws // quantum_ws
        if steps > jumps_seen:
            jumps_seen = steps
            delay = (len(states) * 7) % (jitter_s + 1) if jitter_s else 0
            value = base_kwh + steps * resolution_wh / 1000.0
            states.append((start + timedelta(seconds=i + 1 + delay), f"{value:.2f}"))
    return states
