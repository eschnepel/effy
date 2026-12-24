"""PV noise levels, noise deduction and learning (ADR-030 decisions 1 to 4).

Pure: no Home Assistant, no I/O (ADR-000 §3).
"""

from __future__ import annotations
import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
import numpy as np
from numpy.typing import NDArray
from .common import (
    _parse_energy_state,
    _slot_aligned,
)
from .drain import (
    DrainActivity,
)


# ---------------------------------------------------------------------------
# PV noise levels (ADR-030 decisions 1, 2 and 4)
# ---------------------------------------------------------------------------
# A PV string with no real power toggles between 0 W and a raw ceiling. Per string two
# noise levels are learned from the raw readings of the awake silent slots: the gate (the
# ceiling) and the offset (what the toggling averages to). Pure functions, no clock; the
# per-slot maximum and mean of the raw readings are the caller's to supply.

# Percentile ``d`` of the noise level offset when the setting does not say (ADR-030 D2).
NOISE_DEFAULT_PERCENTILE = 20.0
# 1 W bins, the first one (0, 1] W, up to this edge; a maximum above it is in the overflow bin.
NOISE_HISTOGRAM_MAX_W = 60


@dataclass(frozen=True)
class NoiseLevels:
    """The two noise levels of one PV input, in its own unit, and the histogram of the per-slot
    maxima (``noise_histogram``) the gate was read from; it is a diagnostic and no part of the
    levels' identity (two levels with the same gate and offset are equal)."""

    gate: float
    offset: float
    histogram: tuple[int, ...] = field(default=(), compare=False)


def noise_silent_slot(
    active: frozenset[str] | None,
    bms_inputs: Collection[str],
    outputs: Collection[str],
    eps_sensor: str | None,
) -> bool:
    """Whether a slot is silent for the noise logic (glossary: silent slot), judged on the
    derived series: no output has flow, the EPS sensor is silent and at most one BMS input
    has flow. ``active`` holds the source entity IDs with flow in the slot (the PV inputs
    are the ones examined, so they are not asked); ``None`` is a slot that is not known,
    which is never silent. The standby logic's test (exactly one BMS input, no PV input
    active) is a different one."""
    if active is None:
        return False
    if any(source in active for source in outputs) or (
        eps_sensor is not None and eps_sensor in active
    ):
        return False
    return sum(1 for source in bms_inputs if source in active) <= 1


def noise_silent_slots(
    activity: DrainActivity,
    bms_inputs: Collection[str],
    outputs: Collection[str],
    eps_sensor: str | None,
    bursts: Collection[datetime] = (),
) -> frozenset[datetime]:
    """The slots of ``activity`` that are silent for the noise logic and not covered by a
    heating burst (``drain_burst_slots`` of the replayed standby machine, ADR-018)."""
    excluded = frozenset(bursts)
    return frozenset(
        slot
        for slot, active in activity.items()
        if slot not in excluded and noise_silent_slot(active, bms_inputs, outputs, eps_sensor)
    )


def noise_histogram(maxima: Iterable[float]) -> tuple[int, ...]:
    """The counts of the per-slot maxima (of the awake silent slots) in 1 W bins: index ``k``
    holds the maxima in ``(k - 1, k]`` W for ``k`` from 1 to ``NOISE_HISTOGRAM_MAX_W``, index
    0 a maximum of exactly 0 W (the string was asleep, so it has none when the caller filters),
    and the last index the maxima above ``NOISE_HISTOGRAM_MAX_W``."""
    counts = [0] * (NOISE_HISTOGRAM_MAX_W + 2)
    for value in maxima:
        # rounded first: 0.057 kW is 57.00000000000001 W, not the 58 W bin
        index = min(max(math.ceil(round(value, 6)), 0), NOISE_HISTOGRAM_MAX_W + 1)
        counts[index] += 1
    return tuple(counts)


def noise_gate(histogram: Sequence[int]) -> float | None:
    """The noise level gate: the upper edge of the 1 W bin with the highest count, a tie
    going to the higher bin. The overflow bin has no edge and is not a candidate; ``None``
    when no other bin holds a count."""
    best: int | None = None
    for index in range(1, NOISE_HISTOGRAM_MAX_W + 1):
        if histogram[index] > 0 and (best is None or histogram[index] >= histogram[best]):
            best = index
    return None if best is None else float(best)


def percentile(values: Sequence[float], d: float) -> float | None:
    """The ``d``-th percentile (0 to 100) of ``values`` by linear interpolation between the
    closest ranks; ``None`` for no values."""
    if not values:
        return None
    return percentile_of_sorted(sorted(values), d)


def percentile_of_sorted(ordered: Sequence[float] | NDArray[np.float64], d: float) -> float:
    """``percentile`` of values that are sorted already, and not empty."""
    position = (len(ordered) - 1) * min(max(d, 0.0), 100.0) / 100.0
    below = math.floor(position)
    above = min(below + 1, len(ordered) - 1)
    low = float(ordered[below])
    return low + (float(ordered[above]) - low) * (position - below)


def noise_levels(
    slots: Iterable[tuple[float, float]], d: float = NOISE_DEFAULT_PERCENTILE, scale: float = 1.0
) -> NoiseLevels | None:
    """The noise levels of one PV input from its silent slots, heating bursts already
    excluded by the caller: ``(maximum, mean)`` of its raw readings per slot. A slot with a
    maximum of 0 or less is a slot where the string is asleep and does not count. The gate is
    read from the histogram of the maxima, the offset is the ``d``-th percentile of the means.
    ``None`` when no awake slot is left: there is no minimum number of readings.

    The readings and the levels are in the unit of the sensor, the histogram in W: ``scale`` is
    the W per unit (1000 for a kW sensor), so that the gate's bin is 1 W wide for any sensor."""
    awake = [(maximum, mean) for maximum, mean in slots if maximum > 0.0]
    histogram = noise_histogram(maximum * scale for maximum, _mean in awake)
    gate = noise_gate(histogram)
    offset = percentile([mean for _maximum, mean in awake], d)
    if gate is None or offset is None:
        return None
    return NoiseLevels(gate / scale, offset, histogram)


def noise_deducted(reading: float, levels: NoiseLevels | None) -> float:
    """The noise-deducted value of a raw reading: exactly 0 at or below the gate, the reading
    less the offset above it, never below 0 (the offset can exceed a reading just above the
    gate). An input with no levels yet keeps its source reading."""
    if levels is None:
        return reading
    return 0.0 if reading <= levels.gate else max(0.0, reading - levels.offset)


def _noise_deducted_array(
    readings: NDArray[np.float64], levels: NoiseLevels
) -> NDArray[np.float64]:
    """``noise_deducted`` of an array of readings."""
    return np.where(readings <= levels.gate, 0.0, np.maximum(0.0, readings - levels.offset))


def parse_reading(state: str) -> float | None:
    """The finite number of a state string, ``None`` for anything else."""
    value = _parse_energy_state(state)
    return value if value is not None and math.isfinite(value) else None


def noise_deducted_slot_means(
    states: Sequence[tuple[datetime, str]],
    levels: NoiseLevels | None,
    start: datetime,
    end: datetime,
    slot_minutes: int,
) -> dict[datetime, float]:
    """The 5-minute means of the noise-deducted series from the raw states of a PV sensor
    (ADR-030 decision 7), one function for the live slot and for the past.

    ``states`` are change events as the recorder returns them, oldest first: a state holds
    until the next one, the last one until ``end``. Every reading is gated and deducted
    (``noise_deducted``) first and then averaged per slot, weighted by the time it held, so a
    string that toggles between 0 W and its ceiling averages 0, not the ceiling's share. Time
    with no finite number (``unavailable``, ``unknown``, before the first state) has no weight;
    a slot without any has no row. Only the slots in ``[start, end)`` get one; ``start`` and
    ``end`` are slot boundaries.
    """
    width = timedelta(minutes=slot_minutes)
    weights: dict[datetime, float] = {}
    sums: dict[datetime, float] = {}
    for index, (begin, state) in enumerate(states):
        reading = parse_reading(state)
        if reading is None:
            continue
        value = noise_deducted(reading, levels)
        held_until = states[index + 1][0] if index + 1 < len(states) else end
        cursor, stop = max(begin, start), min(held_until, end)
        while cursor < stop:
            slot = _slot_aligned(cursor, width)
            piece_end = min(stop, slot + width)
            seconds = (piece_end - cursor).total_seconds()
            weights[slot] = weights.get(slot, 0.0) + seconds
            sums[slot] = sums.get(slot, 0.0) + value * seconds
            cursor = piece_end
    return {slot: sums[slot] / weights[slot] for slot in sorted(weights)}


# ---------------------------------------------------------------------------
# Keeping the noise levels (ADR-030 decisions 2 and 3)
# ---------------------------------------------------------------------------
# The levels are learned per config entry from the recorder's per-slot ``max`` and ``mean`` of the
# PV sensor, refitted once a day while the switch is off and the recorder holds fewer days than
# the history days, and frozen once the switch is on. What is kept and when it is due are pure.

# The oldest row may lie this far after the start of the window and the window still counts as
# reaching the history days (a restart or a gap in the statistics).
NOISE_WINDOW_TOLERANCE = timedelta(hours=1)


@dataclass(frozen=True)
class NoiseLearned:
    """What is kept of the noise levels of one config entry: the levels per PV input (an input
    that has none yet is absent), the date of the last discovery and whether that discovery
    found the window full (the daily refit then stops)."""

    levels: Mapping[str, NoiseLevels] = field(default_factory=dict)
    discovered: date | None = None
    complete: bool = False


def noise_input_slots(
    silent: Collection[datetime], rows: Iterable[Mapping[str, Any]]
) -> list[tuple[float, float]]:
    """``(maximum, mean)`` of the raw readings of one PV input per silent slot, from the
    recorder's rows; a row without a maximum or a mean is no reading."""
    slots: list[tuple[float, float]] = []
    for row in rows:
        maximum, mean = row.get("max"), row.get("mean")
        if row["start"] in silent and maximum is not None and mean is not None:
            slots.append((float(maximum), float(mean)))
    return slots


def noise_window_complete(earliest: datetime | None, window_start: datetime) -> bool:
    """Whether the recorder reaches back to the start of the window of the history days:
    ``earliest`` is the oldest row it returned (``None`` for none)."""
    return earliest is not None and earliest <= window_start + NOISE_WINDOW_TOLERANCE


def noise_levels_frozen(learned: NoiseLearned, switch_on: bool) -> bool:
    """Whether the daily refit leaves the levels held alone: the switch is on, or the last
    discovery found the window full."""
    return switch_on or learned.complete


def noise_refit_due(
    learned: NoiseLearned, switch_on: bool, today: date, pv_inputs: Collection[str] = ()
) -> bool:
    """Whether a discovery runs now: none was made today, and either the levels are not frozen
    or one of ``pv_inputs`` has none yet (a fresh install with the switch on, an added or a
    renamed input). Frozen levels stay as they are; only the missing ones are added."""
    if learned.discovered == today:
        return False
    missing = any(pv not in learned.levels for pv in pv_inputs)
    return missing or not noise_levels_frozen(learned, switch_on)


def noise_learned_to_data(learned: NoiseLearned) -> dict[str, Any]:
    """The noise levels as plain data for the entry's data."""
    return {
        "discovered": None if learned.discovered is None else learned.discovered.isoformat(),
        "complete": learned.complete,
        "levels": {
            entity_id: {"gate": levels.gate, "offset": levels.offset}
            | ({"histogram": list(levels.histogram)} if levels.histogram else {})
            for entity_id, levels in learned.levels.items()
        },
    }


def _noise_histogram_from_data(pair: Mapping[str, Any]) -> tuple[int, ...]:
    """The kept histogram of a pair of levels; one that is missing or malformed is empty."""
    stored = pair.get("histogram")
    if not isinstance(stored, list) or len(stored) != NOISE_HISTOGRAM_MAX_W + 2:
        return ()
    try:
        return tuple(int(count) for count in stored)
    except (TypeError, ValueError):
        return ()


def noise_learned_from_data(data: Any) -> NoiseLearned:
    """What ``noise_learned_to_data`` produced; whatever in ``data`` is unusable is left out."""
    if not isinstance(data, Mapping):
        return NoiseLearned()
    discovered: date | None = None
    try:
        discovered = date.fromisoformat(str(data["discovered"]))
    except (KeyError, ValueError):
        discovered = None
    levels: dict[str, NoiseLevels] = {}
    stored = data.get("levels")
    for entity_id, pair in stored.items() if isinstance(stored, Mapping) else ():
        try:
            levels[str(entity_id)] = NoiseLevels(
                float(pair["gate"]), float(pair["offset"]), _noise_histogram_from_data(pair)
            )
        except (KeyError, TypeError, ValueError):
            continue
    return NoiseLearned(levels=levels, discovered=discovered, complete=data.get("complete") is True)
