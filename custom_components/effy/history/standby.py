"""Standby power: drain events, update, rebuild and bursts."""

from __future__ import annotations
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
from homeassistant.components.recorder import get_instance as get_recorder
from homeassistant.core import HomeAssistant
from ..sensor_utils import (
    SLOT_MINUTES,
)
from ..calculation import (
    DRAIN_LOOKBACK,
    DrainBreak,
    DrainPeak,
    DrainSeen,
    DrainState,
    NoiseLevels,
    drain_activity_start,
    drain_feed,
    drain_merge_bursts,
    drain_prune_bursts,
    energy_drain_events,
    noise_deducted,
    power_drain_events,
)
from ..const import (
    CONF_MAX_HISTORY_DAYS,
    DEFAULT_MAX_HISTORY_DAYS,
)
from ..storage import Storage
from ..inputs import (
    all_input_ids,
    bms_input_ids,
    pv_input_ids,
)
from ..inputs import output_ids as configured_output_ids
from .ids import (
    _effy_power_entity_id,
    _effy_smoothed_entity_id,
)
from .timings import (
    _NO_TIMINGS,
)
from ..recorder_storage import (
    _storage_or_default,
)
from ..storage import StatRow
from .common import (
    _classify_sensors,
    _levels_to_deduct,
    _slot_floor,
    efficiency_rebuild_window,
)


# How far back one standby replay may reach (ADR-018 §5, "the replay cost must be
# bounded"): a restart replays DRAIN_LOOKBACK before the last processed slot, but
# never more than this before the last completed slot. A longer downtime loses
# the intervals that would have been confirmed in the gap, nothing else.
STANDBY_REPLAY_MAX = timedelta(days=3)


async def async_read_drain_events(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    armed_since: dict[str, datetime],
    since: datetime,
    until: datetime,
    storage: Storage | None = None,
) -> list[DrainPeak | DrainBreak | DrainSeen]:
    """Peaks, breaks and seen readings of every BMS input in ``[since, until)`` (ADR-018 §1).

    Read from the raw state history, one bounded read per BMS input. A source
    that has an armed turn is read from one minute before the turn's peak, so
    the link between that peak and the next one is intact (the first row of a
    read carries the start time, not the real time of its state); all other
    sources from one minute before ``since``. Events before ``since`` are left out.
    Nothing is read without a BMS input.
    """
    bms_ids = bms_input_ids(entry_options)
    if not bms_ids:
        return []
    recorder = get_recorder(hass)
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    classes = await _classify_sensors(hass, recorder, bms_ids, storage)
    margin = timedelta(minutes=1)
    events: list[DrainPeak | DrainBreak | DrainSeen] = []
    for eid in bms_ids:
        unit, is_energy = classes[eid]
        start = min(armed_since.get(eid, since), since) - margin
        raw: list[tuple[datetime, str]] = await storage.raw_states(eid, start, until)
        if is_energy:
            found = energy_drain_events(eid, raw, 1000.0 if unit == "kWh" else 1.0)
            events.extend(e for e in found if since <= e.t < until)
        else:
            found_power = power_drain_events(eid, raw, 1000.0 if unit == "kW" else 1.0)
            events.extend(e for e in found_power if since <= e.t < until)
    return events


async def async_read_drain_activity(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    start: datetime,
    end: datetime,
    storage: Storage | None = None,
    noise: Mapping[str, NoiseLevels] | None = None,
) -> dict[datetime, frozenset[str]]:
    """Which sensors show flow in which slot of ``[start, end)`` (ADR-018 §3).

    Read from the short-term statistics Effy itself writes, so a counter that
    redistributes late is seen as the waterfall sees it: ``effy_*_power`` for an
    energy-family sensor (input or output), ``effy_*_smoothed`` for a
    power-family input, the source's own ``mean`` for a power-family output.
    The result maps a slot to the *source* entity IDs with a value that is not
    zero. A slot in which no sensor has a statistic at all is left out: it is
    unknown, which the machine never treats as quiet. One read for all sensors.

    ``noise`` (ADR-030 decision 10, TASK-0058) is the noise levels per PV input. With the noise
    switch of ``entry_options`` on, a PV input's value is gated and deducted
    (``noise_deducted``) before it is tested, so a string that only toggles at or below its
    gate is not active, exactly as the waterfall reads it; an input without levels keeps its
    reading. Without ``noise``, or with the switch off, every value is tested as it is: any
    non-zero PV reading is flow, no tolerance. The learning of the noise levels passes none: it
    finds the silent slots on the readings the levels are for.
    """
    input_ids = all_input_ids(entry_options)
    output_ids: list[str] = configured_output_ids(entry_options)
    all_ids = input_ids + output_ids
    if not all_ids:
        return {}
    recorder = get_recorder(hass)
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    classes = await _classify_sensors(hass, recorder, all_ids, storage)
    statistic_ids: dict[str, str] = {}  # statistic id -> source entity id
    for eid in all_ids:
        _unit, is_energy = classes[eid]
        if is_energy:
            statistic_ids[_effy_power_entity_id(eid)] = eid
        elif eid in input_ids:
            statistic_ids[_effy_smoothed_entity_id(eid)] = eid
        else:
            statistic_ids[eid] = eid
    rows: dict[str, list[StatRow]] = await storage.statistics(list(statistic_ids), start, end)
    # ADR-030 decision 10: with the switch on, the PV inputs are tested on their noise-deducted
    # value, the rule the waterfall applies to the same smoothed value (TASK-0057)
    deduct = _levels_to_deduct(entry_options, noise)
    pv_ids = set(pv_input_ids(entry_options)) if deduct else set()
    active: dict[datetime, set[str]] = {}
    for statistic_id, stat_rows in rows.items():
        source = statistic_ids.get(statistic_id)
        if source is None:
            continue
        for row in stat_rows:
            slot = row["start"]
            value = row.get("mean")
            if value is None or not start <= slot < end:
                continue
            if source in pv_ids:
                value = noise_deducted(value, deduct.get(source))
            members = active.setdefault(slot, set())
            if value != 0.0:
                members.add(source)
    return {slot: frozenset(members) for slot, members in active.items()}


async def async_update_standby(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    state: DrainState,
    now: datetime,
    storage: Storage | None = None,
    window: timedelta | None = None,
    noise: Mapping[str, NoiseLevels] | None = None,
) -> DrainState:
    """Feed the standby machine every slot that completed since it last ran (ADR-018 §3, §5).

    Call after the recent recalculation, under the same lock: the statistics it
    just wrote are what the machine reads. The slots are those after
    ``state.last_slot`` up to the last completed slot of ``now``. A fresh state
    (no processed slot) is a *replay*: it starts DRAIN_LOOKBACK before the last
    slot the restored state processed (or before ``now`` without one), at most
    STANDBY_REPLAY_MAX back, and feeds the same peaks and slots live operation
    would have seen; ``state.suppress_until`` keeps what the restored estimate
    already holds from counting twice. The open slot is never fed.

    ``window`` is the history button's rebuild (ADR-018 Amendment 2026-11-01): a fresh
    state is fed from ``window`` before the last completed slot, the way
    ``async_rebuild_efficiency`` does, instead of from the restart replay's start, and
    nothing is suppressed because nothing was restored.

    ``noise`` (ADR-030 decision 10) is the noise levels per PV input: with the noise switch on,
    the activity test reads a PV input's noise-deducted value (``async_read_drain_activity``),
    so a toggling string no longer breaks a drain interval. Live feed, restart replay and
    rebuild all pass the same levels.
    """
    if not bms_input_ids(entry_options):
        return state  # the sensor only exists with a BMS input (ADR-018 D4)
    slot_seconds = SLOT_MINUTES * 60
    slot_width = timedelta(seconds=slot_seconds)
    epoch = now.timestamp()
    last = datetime.fromtimestamp(epoch - (epoch % slot_seconds) - slot_seconds, tz=timezone.utc)
    if state.last_slot is not None:
        first = state.last_slot + slot_width
    else:
        if window is not None:
            first = last - window
        else:
            anchor = state.suppress_until if state.suppress_until is not None else last
            first = max(anchor - DRAIN_LOOKBACK, last - STANDBY_REPLAY_MAX)
        first = datetime.fromtimestamp(
            first.timestamp() - (first.timestamp() % slot_seconds), tz=timezone.utc
        )
    first = max(first, last - (window if window is not None else STANDBY_REPLAY_MAX))
    if first > last:
        return state
    if state.last_slot is None:
        if window is not None:
            state = replace(state, bursts_since=first)  # a rebuild: complete from here
        elif state.suppress_until is not None and first > state.suppress_until + slot_width:
            state = replace(state, bursts_since=None)  # the replay leaves a gap
    slots: list[datetime] = []
    cursor = first
    while cursor <= last:
        slots.append(cursor)
        cursor += slot_width
    end = last + slot_width
    events = await async_read_drain_events(
        hass,
        entry_options,
        {state.armed.source: state.armed.t} if state.armed is not None else {},
        first,
        end,
        storage=storage,
    )
    needed = drain_activity_start(state)
    activity_start = min(needed, first - slot_width) if needed is not None else first - slot_width
    activity = await async_read_drain_activity(
        hass, entry_options, activity_start, end, storage=storage, noise=noise
    )
    history_days = int(entry_options.get(CONF_MAX_HISTORY_DAYS, DEFAULT_MAX_HISTORY_DAYS))
    return drain_prune_bursts(
        drain_feed(state, events, slots, activity), last - timedelta(days=history_days)
    )


async def async_rebuild_standby(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    now: datetime,
    storage: Storage | None = None,
    reference: float | None = None,
    noise: Mapping[str, NoiseLevels] | None = None,
) -> DrainState:
    """The standby machine as a history recalculation would leave it (ADR-018 Amendment).

    Called by the history button after the statistics were rewritten, with the
    recalculation lock held: a fresh machine replays the whole rebuild window (the
    same ``min(max_history_days, keep_days)`` the efficiency rebuild uses), so what it
    counts is what the rewritten statistics and the recorded counters say now. It is not
    the restart replay: nothing is restored, so nothing is suppressed. ``reference`` is the
    estimate held before: until the replay has an estimate of its own, the intervals are
    judged against it (ADR-018 Amendment 2026-12-09); it is not part of the result. ``noise`` is
    what ``async_update_standby`` takes: the rebuild reads activity by the rule of the live feed.
    """
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    window = efficiency_rebuild_window(entry_options, storage.retention_days())
    rebuilt = await async_update_standby(
        hass,
        entry_options,
        DrainState(reference=reference),
        now,
        storage=storage,
        window=window,
        noise=noise,
    )
    return replace(rebuilt, reference=None)


async def async_fill_bursts(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    state: DrainState,
    now: datetime,
    storage: Storage | None = None,
    noise: Mapping[str, NoiseLevels] | None = None,
) -> DrainState:
    """``state`` with a burst list that covers the history window: ``state`` itself when it
    does, else with the bursts of one replay of the window added (a first start, the state of an
    earlier Effy, a longer history setting). Nothing else of ``state`` changes. ``noise`` is what
    ``async_update_standby`` takes."""
    if not bms_input_ids(entry_options):
        return state
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    last = _slot_floor(now) - timedelta(minutes=SLOT_MINUTES)
    start = last - efficiency_rebuild_window(entry_options, storage.retention_days())
    if state.bursts_since is not None and state.bursts_since <= start:
        return state
    replayed = await async_rebuild_standby(
        hass,
        entry_options,
        now,
        storage=storage,
        reference=state.estimate,
        noise=noise,
    )
    return replace(
        state,
        bursts=drain_merge_bursts((*state.bursts, *replayed.bursts)),
        bursts_since=replayed.bursts_since,
    )
