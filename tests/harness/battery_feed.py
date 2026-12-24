"""Moved from ``test_battery_feed.py``."""

from __future__ import annotations
import math
from bisect import bisect_left, bisect_right
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
import pytest
from tests.support import role_options
from tests.harness.history_recent_equivalence import (
    _energy_world,
    _history,
    _install,
    _World,
)
from tests.harness.battery_bands import (
    when,
)

__all__ = [
    "CH",
    "DAYS",
    "DELAY",
    "DIS",
    "ETA",
    "MINUTE",
    "PER_DAY",
    "SLOT",
    "SOC",
    "_Rig",
    "_Slot",
    "_install_rig",
    "_now_of",
    "_opts",
    "_sim_slots",
]

SLOT = timedelta(minutes=5)
MINUTE = timedelta(minutes=1)
CH, DIS = "sensor.charge", "sensor.discharge"
SOC = "sensor.soc"
DELAY = timedelta(minutes=125)


def _opts(**extra: Any) -> dict[str, Any]:
    options: dict[str, Any] = role_options([], [], [CH], discharge_sensor=DIS)
    options.update(soc_sensor=SOC, max_history_days=5)
    options.update(extra)
    return options


@dataclass(frozen=True)
class _Slot:
    """A slot of the simulated battery: its mean SoC (``None`` for a slot without one) and the
    energy the two counters count in it."""

    start: datetime
    soc: float | None
    charge_kwh: float = 1.0
    discharge_kwh: float = 0.5


@dataclass
class _Rig:
    """The faked recorder and a log of what was asked of it."""

    world: _World
    stat_calls: list[tuple[list[str], datetime, datetime]] = field(default_factory=list)


def _install_rig(
    monkeypatch: pytest.MonkeyPatch,
    slots: list[_Slot],
    *,
    without_soc: Collection[int] = (),
    empty_soc: Collection[int] = (),
) -> _Rig:
    """What the recorder would hold for ``slots``, minus the indexes left out.

    The raw states are those of ``_expected``: the SoC steps to a slot's mean a minute into it
    (``unavailable`` from its start when it has none), and each counter, cumulative, ticks half
    of the slot's energy a minute into it and the rest four minutes into it. The statistics
    hold the SoC's mean per slot."""
    world = _energy_world(**{CH: [], DIS: [], SOC: []})
    soc_times: list[datetime] = []
    soc_means: list[float | None] = []
    charged = discharged = 0.0
    for i, slot in enumerate(slots):
        if slot.soc is not None and i not in without_soc:
            soc_times.append(slot.start)
            # a row the recorder compiled without a mean (a sensor that was unavailable)
            soc_means.append(None if i in empty_soc else float(slot.soc))
        # the raw states: the level of the slot a minute into it, or ``unavailable`` from its start
        missing = slot.soc is None or i in without_soc or i in empty_soc
        if missing:
            world.energy[SOC].append((slot.start, "unavailable"))
        else:
            world.energy[SOC].append((slot.start + MINUTE, repr(float(slot.soc or 0.0))))
        for counter, total, kwh in (
            (CH, charged, slot.charge_kwh),
            (DIS, discharged, slot.discharge_kwh),
        ):
            world.energy[counter] += [
                (slot.start + MINUTE, repr(total + kwh / 2)),
                (slot.start + 4 * MINUTE, repr(total + kwh)),
            ]
        charged += slot.charge_kwh
        discharged += slot.discharge_kwh
    rig = _Rig(world=world)
    _install(monkeypatch, world)

    def fetch_stats(
        _hass: Any, eids: list[str], start: datetime, end: datetime
    ) -> dict[str, list[dict[str, Any]]]:
        rig.stat_calls.append((list(eids), start, end))
        lo, hi = bisect_left(soc_times, start), bisect_right(soc_times, end - SLOT)
        rows = [{"start": t, "mean": v} for t, v in zip(soc_times[lo:hi], soc_means[lo:hi])]
        return {eid: rows if eid == SOC else [] for eid in eids}

    monkeypatch.setattr(_history, "_fetch_statistics", fetch_stats)
    return rig


def _now_of(index: int) -> datetime:
    """The ``now`` at which slot ``index`` is the last one the machine may take."""
    return when(index) + DELAY


# ---------------------------------------------------------------------------
# A simulated battery: restart, catch-up, episodes that are lost
# ---------------------------------------------------------------------------

ETA = 0.92
CAPACITY = 10.0
DAYS = 10
PER_DAY = 288


def _sim_slots() -> list[_Slot]:
    """A battery of known efficiency whose SoC (a whole number of points) goes up and down
    through the bands, a day cycle and a faster one: charging counts the energy stored, and
    discharging ``ETA`` of what is taken out of the store."""
    slots = []
    previous: float | None = None
    for i in range(DAYS * PER_DAY):
        wave = 30 * math.sin(2 * math.pi * i / PER_DAY) + 12 * math.sin(2 * math.pi * i / 97)
        soc = float(round(min(95.0, max(5.0, 50.0 + wave))))
        stored = 0.0 if previous is None else (soc - previous) * CAPACITY / 100
        slots.append(_Slot(when(i), soc, max(stored, 0.0), max(-stored, 0.0) * ETA))
        previous = soc
    return slots
