"""Moved from ``test_efficiency_feed.py``."""

from __future__ import annotations
from datetime import datetime, timedelta
from typing import Any
from tests.harness.history_recent_equivalence import (
    _MODULES,
    _energy_world,
    _history,
    _options,
    _World,
)
from tests.harness.standby import T0

__all__ = [
    "CH",
    "DIS",
    "ETA_C",
    "ETA_D",
    "FIRST",
    "GE",
    "GI",
    "LAST",
    "POLL_SECONDS",
    "RunState",
    "SLOT",
    "STANDBY_ID",
    "STANDBY_W",
    "_calc",
    "_counter",
    "_cycles",
    "_opts",
    "_world",
    "run_restore_data",
]

SLOT = timedelta(minutes=5)
GI, DIS, CH, GE = "sensor.grid_in", "sensor.discharge", "sensor.charge", "sensor.grid_out"
STANDBY_ID = "sensor.effy_standby_power"
STANDBY_W = 20
ETA_C, ETA_D = 0.95, 0.90

_calc = vars(_MODULES["calculation"])
RunState = _calc["RunState"]
run_restore_data = _calc["run_restore_data"]
DrainState = _history.DrainState


POLL_SECONDS = 30  # a real integration reports every few seconds to a minute, not on every Wh


def _counter(
    segments: list[tuple[datetime, datetime, int]], start: datetime, end: datetime
) -> list[tuple[datetime, str]]:
    """Raw states of a kWh counter that ticks in 1 Wh (three decimals) and is *polled*
    every ``POLL_SECONDS``: a state exists only when a poll sees a new value, as with a
    real integration (at 3 kW a bare 1 Wh counter would change every 1.2 s, 60 times
    denser than anything Home Assistant records, and the simulation would spend its time
    in the redistribution of those readings). The segments' powers add up. A coarser
    *resolution* would tick so rarely at the standby power that its next tick is spread
    back over a whole charge, and an idle counter would then look active in every slot
    (the glossary's activity has no tolerance, ADR-023 decision 3). Integer arithmetic:
    the times of the polls are exact."""
    total = int((end - start).total_seconds())
    watts = [0] * total
    for seg_start, seg_end, w in segments:
        first = max(int((seg_start - start).total_seconds()), 0)
        last = min(int((seg_end - start).total_seconds()), total)
        for i in range(first, last):
            watts[i] += w
    states = [(start, "12.300")]
    energy_ws, reported, quantum = 0, 0, 3600  # 1 Wh in watt-seconds
    for i in range(total):
        energy_ws += watts[i]
        if (i + 1) % POLL_SECONDS == 0 and energy_ws // quantum > reported:
            reported = energy_ws // quantum
            states.append((start + timedelta(seconds=i + 1), f"{12.3 + reported / 1000:.3f}"))
    return states


def _hours(a: float, b: float) -> tuple[datetime, datetime]:
    return T0 + timedelta(hours=a), T0 + timedelta(hours=b)


# (from hour, to hour, power in W): charging takes the power from the grid, discharging
# gives it from the battery; the standby power is part of both counters that feed it.
# The runs are hours long on purpose: a counter that does not tick is redistributed back
# over up to 120 min when it ticks next (ADR-012), so the idle counters of a short run
# all look active in it and no slot of it is pure; a long run keeps pure slots.
CHARGES = [(0.5, 3.5, 3000)]
DISCHARGES = [(4.0, 7.0, 2500)]


def _segments() -> dict[str, list[tuple[datetime, datetime, int]]]:
    segments: dict[str, list[tuple[datetime, datetime, int]]] = {GI: [], DIS: [], CH: [], GE: []}
    for a, b, watts in CHARGES:
        start, end = _hours(a, b)
        segments[GI].append((start, end, watts))
        segments[CH].append((start, end, round((watts - STANDBY_W) * ETA_C)))
    for a, b, watts in DISCHARGES:
        start, end = _hours(a, b)
        segments[DIS].append((start, end, watts))
        segments[GE].append((start, end, round((watts - STANDBY_W) * ETA_D)))
    # the battery feeds the standby power whenever the grid does not (ADR-018 A1)
    cursor = T0
    for a, b, _w in sorted(CHARGES):
        start, end = _hours(a, b)
        if start > cursor:
            segments[DIS].append((cursor, start, STANDBY_W))
        cursor = end
    segments[DIS].append((cursor, T0 + timedelta(hours=10), STANDBY_W))
    return segments


def _world(hours: int = 10) -> _World:
    end = T0 + timedelta(hours=hours)
    segments = _segments()
    world = _energy_world(**{eid: _counter(segs, T0, end) for eid, segs in segments.items()})
    standby: dict[datetime, float] = {}
    slot = T0
    while slot < end:
        standby[slot] = float(STANDBY_W)
        slot += SLOT
    world.store[STANDBY_ID] = standby
    return world


def _opts() -> dict[str, Any]:
    return _options([], [CH, GE], [GI, DIS])


FIRST = T0 + timedelta(minutes=10, seconds=5)
LAST = T0 + timedelta(hours=9, minutes=10, seconds=5)


async def _cycles(
    world: _World,
    options: dict[str, Any],
    first: datetime,
    last: datetime,
    *,
    efficiency: Any = None,
    standby: Any = None,
    use_efficiency: bool = True,
    history: dict[str, Any] | None = None,
) -> tuple[Any, Any]:
    """Recent recalculation, standby update and efficiency update every 5 minutes at
    HH:MM:05, as the coordinator's slot job does, under one reading cache. Returns the
    efficiency and standby states."""
    cache: dict[str, tuple[datetime, str]] = {}
    previous: datetime | None = None
    efficiency = RunState() if efficiency is None else efficiency
    standby = DrainState() if standby is None else standby
    now = first
    while now <= last:
        await _history.async_recalculate_recent(
            object(),
            options,
            now,
            energy_reading_cache=cache,
            trigger_since=_history.recent_trigger_since(previous, now),
        )
        previous = now
        standby = await _history.async_update_standby(object(), options, standby, now)
        if use_efficiency:
            efficiency = await _history.async_update_efficiency(object(), options, efficiency, now)
            if history is not None:
                history[now.isoformat()] = run_restore_data(efficiency)
        now += SLOT
    return efficiency, standby
