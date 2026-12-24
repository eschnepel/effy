"""Standby power: drain intervals (ADR-018).

Pure: no Home Assistant, no I/O (ADR-000 §3).
"""

from __future__ import annotations
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any
from .common import (
    _DRAIN_SLOT,
    _parse_energy_state,
    _restore_time,
    _slot_aligned,
)
from .smoothing import (
    TRAPEZOID_MAX_MINUTES,
    _find_transitions,
)


# ---------------------------------------------------------------------------
# Standby power: drain intervals (ADR-018, TASK-0005 Stage 2)
# ---------------------------------------------------------------------------
#
# Standby power stays inside the loss (ADR-001/005, nothing above changes). It is
# read separately from the *peaks* of the BMS inputs: the span between two
# consecutive peaks of one input that have the same height, while no other
# sensor is active, is a *drain interval*; its power equivalent is one value of
# the standby power. Everything here is pure: the adapters turn raw readings into
# events, ``drain_step`` is the one transition ``(state, event) -> state``.

# Redistribution cap (TRAPEZOID_MAX_MINUTES) plus one slot of margin: a lagging
# counter has redistributed its energy into earlier slots by then (ADR-018 §3).
DRAIN_VALIDATION_DELAY = timedelta(minutes=TRAPEZOID_MAX_MINUTES + 5)
# Weight of one counted interval in the live estimate (ADR-018 §3).
DRAIN_ESTIMATE_WEIGHT = 0.05
# A confirmed interval counts only if its power equivalent lies within this share of the
# estimate above or below it; otherwise it is a burst (a battery heater, for example) and
# the estimate stays as it is (ADR-018 Amendment 2026-12-08).
DRAIN_PLAUSIBLE_BAND = 0.5
# An armed turn or pending interval whose first peak is older than this before
# the slot being processed is dropped. It is the replay lookback of ADR-018 §5:
# what the live machine may still hold is exactly what a restart can rebuild.
DRAIN_LOOKBACK = timedelta(hours=24)
# Activity marker for a slot with no statistics at all: "known" is a condition
# of ADR-018 §3, so an unknown slot is never quiet.
DRAIN_UNKNOWN = "?"
_UNKNOWN_ACTIVITY: frozenset[str] = frozenset({DRAIN_UNKNOWN})

# slot start -> source entity IDs of the sensors with flow in it
DrainActivity = Mapping[datetime, frozenset[str]]


@dataclass(frozen=True)
class DrainPeak:
    """A peak of a BMS input. ``height`` is its first derivation: the energy of the
    jump (Wh) for an energy-family sensor, the reading (W) for a power-family one.
    ``power_w`` is its power equivalent and ``t_prev`` the time of the directly
    preceding peak; both are ``None`` when no peak precedes it directly."""

    t: datetime
    source: str
    t_prev: datetime | None
    power_w: float | None
    height: float
    is_energy: bool


@dataclass(frozen=True)
class DrainBreak:
    """Offline, counter reset, or sustained power: nothing spans across it."""

    t: datetime
    source: str


@dataclass(frozen=True)
class DrainSeen:
    """A non-zero reading of a power-family sensor, seen only to learn its resolution."""

    t: datetime
    source: str
    value: float


@dataclass(frozen=True)
class DrainSlot:
    """Slot ``slot`` has completed (at ``slot`` + 5 min)."""

    slot: datetime


DrainEvent = DrainPeak | DrainBreak | DrainSeen | DrainSlot


@dataclass(frozen=True)
class DrainArmed:
    """The peak a turn starts from: the next peak of ``source`` closes an interval."""

    source: str
    t: datetime
    height: float
    is_energy: bool


@dataclass(frozen=True)
class DrainInterval:
    """A span between two consecutive peaks of one source, waiting to be confirmed."""

    source: str
    t1: datetime
    t2: datetime
    power_w: float
    start_height: float
    end_height: float
    is_energy: bool


@dataclass(frozen=True)
class DrainState:
    """The whole state of the machine; every field is plain data."""

    resolution: Mapping[str, float] = field(default_factory=dict)
    last_nonzero: Mapping[str, float] = field(default_factory=dict)
    armed: DrainArmed | None = None
    pending: tuple[DrainInterval, ...] = ()
    last_slot: datetime | None = None
    last_slot_active: frozenset[str] = frozenset()
    estimate: float | None = None
    count: int = 0
    last_value: float | None = None
    last_end: datetime | None = None
    last_source: str | None = None
    # Intervals confirmed (quiet and old enough), counted or not, and the last one.
    confirmed: int = 0
    last_confirmed: DrainInterval | None = None
    # Replay after a restart: a confirmation at a slot up to here is already in the
    # restored estimate and must not count again.
    suppress_until: datetime | None = None
    # The first slot this machine took since its state began (a reset or a first start):
    # what the estimate can contain reaches back to here. Kept for good, saved and restored.
    first_slot: datetime | None = None
    # The estimate held before a history rebuild. Until the replay has an estimate of its own
    # it judges the intervals instead (ADR-018 Amendment 2026-12-09). Never saved or restored.
    reference: float | None = None
    # The slots of the intervals ADR-018 discarded as a burst, as merged (first, last) slot
    # ranges, saved and restored: the readers that leave them out (the loss fit, the noise
    # levels, the offset scoring, ADR-030) take them from here with ``drain_burst_slots``.
    bursts: tuple[tuple[datetime, datetime], ...] = ()
    # The slot from which ``bursts`` is complete; ``None`` while it is not known to be.
    bursts_since: datetime | None = None


def drain_merge_bursts(
    ranges: Iterable[tuple[datetime, datetime]],
) -> tuple[tuple[datetime, datetime], ...]:
    """The slot ranges in order, overlapping and adjacent ones as one."""
    merged: list[tuple[datetime, datetime]] = []
    for first, last in sorted(ranges):
        if merged and first <= merged[-1][1] + _DRAIN_SLOT:
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    return tuple(merged)


def drain_burst_slots(state: DrainState) -> frozenset[datetime]:
    """The starts of the slots covered by an interval that was discarded as a burst: every
    slot from the one of its first peak to the one of its second peak."""
    slots: set[datetime] = set()
    for current, last in state.bursts:
        while current <= last:
            slots.add(current)
            current += _DRAIN_SLOT
    return frozenset(slots)


def drain_prune_bursts(state: DrainState, horizon: datetime) -> DrainState:
    """``state`` without the bursts that ended before ``horizon``; the list is then complete
    from there at the earliest."""
    since = state.bursts_since
    return replace(
        state,
        bursts=tuple(span for span in state.bursts if span[1] >= horizon),
        bursts_since=None if since is None else max(since, horizon),
    )


def standby_plausible(power_w: float, estimate: float | None) -> bool:
    """Whether a recorded standby power (W) is one the standby machine holds: within
    ``DRAIN_PLAUSIBLE_BAND`` of its ``estimate``, the band ADR-018 judges an interval by and so
    the widest the estimate can have moved from. Without an estimate, or one of 0 W or less,
    nothing judges it. The recorder keeps what an earlier Effy wrote: a statistic far outside
    the band is a leftover of a burst that was counted (2026-12-06, 1.8 W to 233 W), not a
    measurement of the slot."""
    if estimate is None or estimate <= 0.0:
        return True
    return abs(power_w - estimate) <= DRAIN_PLAUSIBLE_BAND * estimate


def energy_drain_events(
    source: str,
    raw_states: list[tuple[datetime, str]],
    wh_per_unit: float,
) -> list[DrainPeak | DrainBreak]:
    """Peaks and breaks of an energy-family BMS input from its raw state history.

    A jump becomes a peak: its height is the energy of the jump in Wh
    (``wh_per_unit`` converts the counter's unit), its power equivalent that
    energy divided by the time since the previous jump — only when the transition
    right before it was a jump too. An offline recovery or a counter reset is a
    break; an unchanged reading is neither and ends the chain. Pass the
    *unfiltered* raw history (offline entries included), like
    ``trapezoidal_slot_contributions``.
    """
    events: list[DrainPeak | DrainBreak] = []
    previous_jump: datetime | None = None
    for t1, v1, t2, v2, was_offline in _find_transitions(raw_states):
        delta_wh = (v2 - v1) * wh_per_unit
        if was_offline or delta_wh < 0.0:
            events.append(DrainBreak(t2, source))
            previous_jump = None
        elif delta_wh == 0.0:
            previous_jump = None
        else:
            hours = (t2 - previous_jump).total_seconds() / 3600.0 if previous_jump else None
            events.append(
                DrainPeak(
                    t2,
                    source,
                    previous_jump,
                    delta_wh / hours if hours else None,
                    delta_wh,
                    True,
                )
            )
            previous_jump = t2
    return events


def power_drain_events(
    source: str,
    raw_states: list[tuple[datetime, str]],
    w_per_unit: float,
) -> list[DrainPeak | DrainBreak | DrainSeen]:
    """Peaks, breaks and seen readings of a power-family BMS input.

    A reading above 0 with no reading above 0 directly before or after it is a
    peak; its height and power equivalent are the reading (in W, ``w_per_unit``
    converts the sensor's unit). Two consecutive readings above 0 are sustained
    power: no peak, a break. An offline entry is a break. Every reading above 0 is
    also reported as seen, so the resolution can be learned from steps between
    distinct readings. A reading that stays unchanged for long is a single entry
    in a state history: it looks isolated until its successor arrives.
    """
    values: list[tuple[datetime, float | None]] = []
    for t, state in raw_states:
        parsed = _parse_energy_state(state)
        values.append((t, None if parsed is None else parsed * w_per_unit))
    events: list[DrainPeak | DrainBreak | DrainSeen] = []
    previous_peak: datetime | None = None
    for i, (t, value) in enumerate(values):
        if value is None:
            events.append(DrainBreak(t, source))
            previous_peak = None
        elif value > 0.0:
            events.append(DrainSeen(t, source, value))
            before = values[i - 1][1] if i > 0 else 0.0
            after = values[i + 1][1] if i + 1 < len(values) else 0.0
            if (before or 0.0) > 0.0 or (after or 0.0) > 0.0:
                events.append(DrainBreak(t, source))
                previous_peak = None
            else:
                events.append(DrainPeak(t, source, previous_peak, value, value, False))
                previous_peak = t
    return events


def drain_unconfirmed_from(state: DrainState) -> datetime | None:
    """The first slot an interval that is not yet confirmed could cover: the one of the first
    peak of the armed turn or of any pending interval (``None`` if neither). Whether a slot
    from here on lies in a burst is not known yet."""
    starts = [_slot_aligned(p.t1, _DRAIN_SLOT) for p in state.pending]
    if state.armed is not None:
        starts.append(_slot_aligned(state.armed.t, _DRAIN_SLOT))
    return min(starts) if starts else None


def drain_activity_start(state: DrainState) -> datetime | None:
    """The oldest slot whose activity the machine still needs: the slot before the
    first peak of the armed turn or of any pending interval (``None`` if neither)."""
    unconfirmed = drain_unconfirmed_from(state)
    return None if unconfirmed is None else unconfirmed - _DRAIN_SLOT


def _drain_disturbed(activity: DrainActivity, source: str, t1: datetime, slot: datetime) -> bool:
    """True if any sensor other than ``source`` is active (or a slot is unknown)
    in any slot from the slot before ``t1`` up to ``slot``."""
    current = _slot_aligned(t1, _DRAIN_SLOT) - _DRAIN_SLOT
    while current <= slot:
        if activity.get(current, _UNKNOWN_ACTIVITY) - {source}:
            return True
        current += _DRAIN_SLOT
    return False


def _drain_peak(state: DrainState, peak: DrainPeak) -> DrainState:
    resolution = state.resolution
    if peak.is_energy:
        known = resolution.get(peak.source)
        resolution = {
            **resolution,
            peak.source: peak.height if known is None else min(known, peak.height),
        }
    turn = DrainArmed(peak.source, peak.t, peak.height, peak.is_energy)
    armed = state.armed
    if (
        armed is not None
        and armed.source == peak.source
        and peak.t_prev == armed.t
        and peak.power_w is not None
    ):
        interval = DrainInterval(
            peak.source, armed.t, peak.t, peak.power_w, armed.height, peak.height, peak.is_energy
        )
        return replace(state, resolution=resolution, pending=(*state.pending, interval), armed=turn)
    quiet_before = state.last_slot == _slot_aligned(peak.t, _DRAIN_SLOT) - _DRAIN_SLOT and not (
        state.last_slot_active - {peak.source}
    )
    return replace(state, resolution=resolution, armed=turn if quiet_before else None)


def _drain_seen(state: DrainState, seen: DrainSeen) -> DrainState:
    before = state.last_nonzero.get(seen.source)
    resolution = state.resolution
    if before is not None and before != seen.value:
        step = abs(before - seen.value)
        known = resolution.get(seen.source)
        resolution = {**resolution, seen.source: step if known is None else min(known, step)}
    return replace(
        state, resolution=resolution, last_nonzero={**state.last_nonzero, seen.source: seen.value}
    )


def _drain_confirm(state: DrainState, interval: DrainInterval, slot: datetime) -> DrainState:
    """Quiet over its span and old enough. It counts only if its peaks have the same
    height (they differ by less than the learned resolution) and, for an
    energy-family sensor, both are exactly one step (ADR-018 §3, D1/D2). An interval more than
    ``DRAIN_PLAUSIBLE_BAND`` away from the estimate, above or below, is discarded and leaves
    the estimate unchanged; where the replay has no estimate yet, the ``reference`` (the
    estimate held before a rebuild) takes its place for the judgement only."""
    state = replace(state, confirmed=state.confirmed + 1, last_confirmed=interval)
    resolution = state.resolution.get(interval.source)
    if resolution is None:
        return state  # no resolution learned yet: nothing can be validated
    same = abs(interval.start_height - interval.end_height) < resolution
    if interval.is_energy:
        same = (
            same
            and interval.start_height < 1.5 * resolution
            and interval.end_height < 1.5 * resolution
        )
    if not same:
        return state
    basis = state.estimate if state.estimate is not None else state.reference
    if basis is not None and abs(interval.power_w - basis) > DRAIN_PLAUSIBLE_BAND * basis:
        # also one the restored estimate has already seen: a replay after a restart must find
        # the bursts again, the loss fit leaves their slots out (ADR-030 decision 5)
        span = (_slot_aligned(interval.t1, _DRAIN_SLOT), _slot_aligned(interval.t2, _DRAIN_SLOT))
        return replace(state, bursts=drain_merge_bursts((*state.bursts, span)))
    if state.suppress_until is not None and slot <= state.suppress_until:
        return state
    estimate = (
        interval.power_w
        if state.estimate is None
        else (1.0 - DRAIN_ESTIMATE_WEIGHT) * state.estimate
        + DRAIN_ESTIMATE_WEIGHT * interval.power_w
    )
    return replace(
        state,
        estimate=estimate,
        count=state.count + 1,
        last_value=interval.power_w,
        last_end=interval.t2,
        last_source=interval.source,
    )


def _drain_slot(
    state: DrainState,
    event: DrainSlot,
    activity: DrainActivity,
    validation_delay: timedelta,
) -> DrainState:
    slot = event.slot
    horizon = slot - DRAIN_LOOKBACK
    armed = state.armed
    if armed is not None and (
        armed.t < horizon or _drain_disturbed(activity, armed.source, armed.t, slot)
    ):
        armed = None
    pending = [
        p
        for p in state.pending
        if p.t1 >= horizon and not _drain_disturbed(activity, p.source, p.t1, slot)
    ]
    ready = [
        p
        for p in pending
        if slot >= _slot_aligned(p.t2, _DRAIN_SLOT) + _DRAIN_SLOT + validation_delay
    ]
    state = replace(
        state,
        armed=armed,
        pending=tuple(p for p in pending if p not in ready),
        last_slot=slot,
        last_slot_active=activity.get(slot, _UNKNOWN_ACTIVITY),
        first_slot=state.first_slot if state.first_slot is not None else slot,
    )
    for interval in ready:
        state = _drain_confirm(state, interval, slot)
    return state


def drain_step(
    state: DrainState,
    event: DrainEvent,
    activity: DrainActivity,
    validation_delay: timedelta = DRAIN_VALIDATION_DELAY,
) -> DrainState:
    """The one transition of the machine (ADR-018 §3): ``(state, event) -> state``.

    Events must arrive in time order, a slot completion before a peak at the
    same instant. ``activity`` is only read for a ``DrainSlot``: the sensors with
    flow per slot as the statistics know them now; a slot missing from it is
    unknown, which is never quiet.
    """
    if isinstance(event, DrainSlot):
        return _drain_slot(state, event, activity, validation_delay)
    if isinstance(event, DrainPeak):
        return _drain_peak(state, event)
    if isinstance(event, DrainSeen):
        return _drain_seen(state, event)
    return replace(state, armed=None, pending=())


def drain_feed(
    state: DrainState,
    events: Iterable[DrainPeak | DrainBreak | DrainSeen],
    slots: Iterable[datetime],
    activity: DrainActivity,
    validation_delay: timedelta = DRAIN_VALIDATION_DELAY,
) -> DrainState:
    """Feed peaks/breaks/seen readings and completed slots in time order.

    ``slots`` are the starts of the slots that have completed; events at or after
    the end of the last of them belong to a slot that is still open and are left
    out. A slot completion sorts before an event at the same instant.
    """
    slot_list = sorted(slots)
    if not slot_list:
        return state
    until = slot_list[-1] + _DRAIN_SLOT
    timeline: list[tuple[datetime, int, int, DrainEvent]] = [
        (slot + _DRAIN_SLOT, 0, i, DrainSlot(slot)) for i, slot in enumerate(slot_list)
    ]
    timeline.extend((e.t, 1, i, e) for i, e in enumerate(events) if e.t < until)
    timeline.sort(key=lambda item: item[:3])
    for _when, _kind, _index, event in timeline:
        state = drain_step(state, event, activity, validation_delay)
    return state


def drain_restore_data(state: DrainState) -> dict[str, Any]:
    """What survives a restart (plain JSON types): the aggregates and the learned
    resolution. The armed turn and pending intervals are rebuilt by replay.

    ``last_slot`` is the slot the aggregates are valid up to. A state restored but
    not yet fed still carries it as ``suppress_until``, which is what a second
    restart needs."""
    processed = state.last_slot or state.suppress_until
    return {
        "estimate": state.estimate,
        "count": state.count,
        "last_value": state.last_value,
        "last_end": state.last_end.isoformat() if state.last_end else None,
        "last_source": state.last_source,
        "last_slot": processed.isoformat() if processed is not None else None,
        "first_slot": state.first_slot.isoformat() if state.first_slot is not None else None,
        "resolution": dict(state.resolution),
        "bursts": [[first.isoformat(), last.isoformat()] for first, last in state.bursts],
        "bursts_since": state.bursts_since.isoformat() if state.bursts_since else None,
    }


def _restore_bursts(value: Any) -> tuple[tuple[datetime, datetime], ...] | None:
    """The saved burst ranges, or ``None`` when ``value`` is not a whole list of them."""
    if not isinstance(value, list):
        return None
    ranges: list[tuple[datetime, datetime]] = []
    for item in value:
        if not isinstance(item, list) or len(item) != 2:
            return None
        first, last = _restore_time(item[0]), _restore_time(item[1])
        if first is None or last is None:
            return None
        ranges.append((first, last))
    return drain_merge_bursts(ranges)


def drain_state_from_restore(data: Mapping[str, Any]) -> DrainState | None:
    """The state to start a replay from, or ``None`` when ``data`` holds no estimate.

    The result has no processed slot (the replay feeds them again) and
    ``suppress_until`` set to the last processed slot, so intervals confirmed up to
    then are not counted twice. Malformed data gives ``None``: the replay then
    starts from nothing, which is correct because without an estimate nothing
    was counted yet.
    """
    estimate = data.get("estimate")
    count = data.get("count")
    last_slot = _restore_time(data.get("last_slot"))
    if (
        isinstance(estimate, bool)
        or not isinstance(estimate, int | float)
        or isinstance(count, bool)
        or not isinstance(count, int)
        or last_slot is None
    ):
        return None
    last_value = data.get("last_value")
    last_source = data.get("last_source")
    raw_resolution = data.get("resolution")
    resolution: dict[str, float] = {}
    if isinstance(raw_resolution, Mapping):
        resolution = {
            str(k): float(v)
            for k, v in raw_resolution.items()
            if isinstance(v, int | float) and not isinstance(v, bool)
        }
    bursts = _restore_bursts(data.get("bursts"))
    return DrainState(
        bursts=bursts or (),
        bursts_since=None if bursts is None else _restore_time(data.get("bursts_since")),
        resolution=resolution,
        estimate=float(estimate),
        count=count,
        last_value=float(last_value) if isinstance(last_value, int | float) else None,
        last_end=_restore_time(data.get("last_end")),
        last_source=last_source if isinstance(last_source, str) else None,
        suppress_until=last_slot,
        first_slot=_restore_time(data.get("first_slot")),
    )


def drain_keep_estimate(rebuilt: DrainState, previous: DrainState | None) -> DrainState:
    """``rebuilt``, with the estimate of ``previous`` when the replay counted nothing.

    A window that holds no confirmed interval says nothing about the standby power, so the
    estimate learned before stays (ADR-018 Amendment 2026-11-29); it still adapts at 5 % per
    interval counted from here on.
    """
    if rebuilt.estimate is not None or previous is None or previous.estimate is None:
        return rebuilt
    return replace(
        rebuilt,
        estimate=previous.estimate,
        count=previous.count,
        last_value=previous.last_value,
        last_end=previous.last_end,
        last_source=previous.last_source,
    )
