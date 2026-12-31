"""Efficiency and battery machines over the recorder."""

from __future__ import annotations
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from typing import Any
from homeassistant.components.recorder import get_instance as get_recorder
from homeassistant.core import HomeAssistant
from ..sensor_utils import (
    SLOT_MINUTES,
    effective_unit_for,
)
from ..calculation import (
    OUTAGE_BRIDGE,
    BatSlot,
    EffRoles,
    EffSlot,
    LevelSteps,
    RunState,
    BatteryState,
    DrainPeak,
    NoiseLevels,
    counter_steps_by_slot,
    soc_steps_by_slot,
    energy_drain_events,
    run_feed,
    run_learn_resolution,
    standby_plausible,
    battery_feed,
    BatteryContext,
)
from ..effy_exports import (
    EFFY_STANDBY_POWER_ENTITY_ID,
)
from ..storage import Storage
from ..inputs import (
    all_input_ids,
    charge_id,
    discharge_id,
    grid_export_id,
    grid_import_id,
    installed_capacity_id,
    soc_id,
)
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
    _unseen_settled_slots,
    efficiency_rebuild_window,
)
from .standby import (
    async_read_drain_activity,
)


# How far back the efficiency feed catches up after a first start or a restart
# (ADR-023 decision 9): the slots after the restored ``last_slot``, at most this many.
EFFICIENCY_CATCHUP_MAX = timedelta(days=3)


def efficiency_roles(entry_options: dict[str, Any]) -> EffRoles:
    """The four counters of the entry as the machine wants them (ADR-023)."""
    return EffRoles(
        grid_import=grid_import_id(entry_options),
        discharge=discharge_id(entry_options),
        charge=charge_id(entry_options),
        grid_export=grid_export_id(entry_options),
    )


def efficiency_enabled(entry_options: dict[str, Any]) -> bool:
    """The machine runs only with a complete pair: grid import and charge, or
    discharge and grid export (ADR-023 decision 1)."""
    roles = efficiency_roles(entry_options)
    return bool(roles.grid_import and roles.charge) or bool(roles.discharge and roles.grid_export)


def _slot_kwh(power: float, unit: str) -> float:
    """The energy of one slot (kWh) of an average power in ``unit`` (W or kW)."""
    kilowatts = power if unit == "kW" else power / 1000.0
    return kilowatts * SLOT_MINUTES / 60.0


async def async_read_efficiency_energy(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    start: datetime,
    end: datetime,
    *,
    only: Collection[str] | None = None,
    with_standby: bool = True,
    standby_estimate: float | None = None,
    storage: Storage | None = None,
) -> tuple[dict[datetime, dict[str, float]], dict[datetime, float]]:
    """The energy of each configured counter and the standby energy per slot of
    ``[start, end)``, in kWh (ADR-023 decision 3).

    A counter's energy is its derived power series (``effy_*_power``, before the loss is
    distributed) times 5 min; a power-family input is read from its smoothed series and
    a power-family output from its own ``mean``, as ``async_read_drain_activity`` reads
    them. The standby energy is the recorded ``mean`` of ``sensor.effy_standby_power``
    (W) times 5 min. A statistic that does not exist for a slot is absent from the
    result: unknown is never zero. One read for all of them. ``only`` limits the counters
    (the battery machine takes charge and discharge), ``with_standby=False`` leaves the
    standby statistic unread and the second result empty. ``standby_estimate`` is the standby
    power (W) the standby machine holds: a recorded standby outside its plausible band
    (``standby_plausible``) is not a standby the machine could have held, so that slot's
    standby is unknown too (ADR-018 Amendment 2026-12-21).
    """
    roles = efficiency_roles(entry_options)
    counters = [
        eid
        for eid in (roles.grid_import, roles.discharge, roles.charge, roles.grid_export)
        if eid and (only is None or eid in only)
    ]
    if not counters:
        return {}, {}
    recorder = get_recorder(hass)
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    classes = await _classify_sensors(hass, recorder, counters, storage)
    inputs = all_input_ids(entry_options)
    source_of: dict[str, str] = {}  # statistic id -> counter entity id
    unit_of: dict[str, str] = {}  # statistic id -> the unit its mean is in
    for eid in counters:
        unit, is_energy = classes[eid]
        if is_energy:
            statistic_id, unit = _effy_power_entity_id(eid), effective_unit_for(unit)
        elif eid in inputs:
            statistic_id = _effy_smoothed_entity_id(eid)
        else:
            statistic_id = eid
        source_of[statistic_id], unit_of[statistic_id] = eid, unit
    standby_ids = [EFFY_STANDBY_POWER_ENTITY_ID] if with_standby else []
    stored: dict[str, str] = await storage.statistics_units(standby_ids) if with_standby else {}
    rows: dict[str, list[StatRow]] = await storage.statistics(
        [*source_of, *standby_ids], start, end
    )
    energy: dict[datetime, dict[str, float]] = {}
    standby: dict[datetime, float] = {}
    standby_unit = stored.get(EFFY_STANDBY_POWER_ENTITY_ID) or "W"
    for statistic_id, stat_rows in rows.items():
        for row in stat_rows:
            slot, value = row["start"], row.get("mean")
            if value is None or not start <= slot < end:
                continue
            if statistic_id == EFFY_STANDBY_POWER_ENTITY_ID:
                watts = value * 1000.0 if standby_unit == "kW" else value
                if standby_plausible(watts, standby_estimate):
                    standby[slot] = _slot_kwh(value, standby_unit)
            elif statistic_id in source_of:
                energy.setdefault(slot, {})[source_of[statistic_id]] = _slot_kwh(
                    value, unit_of[statistic_id]
                )
    return energy, standby


async def async_read_counter_resolution(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    start: datetime,
    end: datetime,
    storage: Storage | None = None,
) -> dict[str, float]:
    """The smallest jump (kWh) of each energy-family counter of the efficiency machine in
    ``[start, end)`` (ADR-023 decision 4). A counter that did not jump, or a
    power-family one, is absent: its resolution is not known."""
    roles = efficiency_roles(entry_options)
    counters = [
        eid for eid in (roles.grid_import, roles.discharge, roles.charge, roles.grid_export) if eid
    ]
    if not counters:
        return {}
    recorder = get_recorder(hass)
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    classes = await _classify_sensors(hass, recorder, counters, storage)
    steps: dict[str, float] = {}
    for eid in counters:
        unit, is_energy = classes[eid]
        if not is_energy:
            continue
        raw: list[tuple[datetime, str]] = await storage.raw_states(eid, start, end)
        wh_per_unit = 1000.0 if unit == "kWh" else 1.0
        heights = [
            peak.height
            for peak in energy_drain_events(eid, raw, wh_per_unit)
            if isinstance(peak, DrainPeak)
        ]
        if heights:
            steps[eid] = min(heights) / 1000.0
    return steps


async def async_update_efficiency(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    state: RunState,
    now: datetime,
    window: timedelta = EFFICIENCY_CATCHUP_MAX,
    storage: Storage | None = None,
    noise: Mapping[str, NoiseLevels] | None = None,
    standby_estimate: float | None = None,
) -> RunState:
    """Feed the efficiency machine the slots it has not seen (ADR-023 decisions 3, 9).

    Call after the recent recalculation and the standby update, under the same lock: the
    statistics they just wrote are what the machine reads. The machine takes a slot only
    when it is 125 min old, so only the slots up to ``now - 125 min`` are read: the ones
    after ``state.last_slot``, and for a fresh state at most ``window`` back (3 days
    unless a rebuild asks for more). Nothing is read without a complete counter pair or
    without new slots. A slot that lacks a statistic of its activity or of a configured
    counter reaches the machine as a missing slot, never as zero; one that lacks the
    standby statistic reaches it
    without standby energy and does not count. A recorded standby outside the plausible band of
    ``standby_estimate`` (the standby power in W the standby machine holds) is no standby
    statistic of the slot: the slot does not count (``async_read_efficiency_energy``).

    ``noise`` (ADR-030 decision 10, amending ADR-023 decision 4) is the noise levels per PV
    input: with the noise switch on, a PV input is active in the pure-slot test only when its
    noise-deducted value is not zero (``async_read_drain_activity``); with it off, any non-zero
    PV reading disqualifies the slot.
    """
    if not efficiency_enabled(entry_options):
        return state
    slot_range = _unseen_settled_slots(state.last_slot, now, window)
    if slot_range is None:
        return state
    first, last = slot_range
    end = last + timedelta(minutes=SLOT_MINUTES)
    activity = await async_read_drain_activity(
        hass, entry_options, first, end, storage=storage, noise=noise
    )
    energy, standby = await async_read_efficiency_energy(
        hass, entry_options, first, end, standby_estimate=standby_estimate, storage=storage
    )
    roles = efficiency_roles(entry_options)
    configured = [
        eid for eid in (roles.grid_import, roles.discharge, roles.charge, roles.grid_export) if eid
    ]
    slots: list[EffSlot] = []
    for slot in sorted(activity):
        known = energy.get(slot, {})
        if any(eid not in known for eid in configured):
            continue  # a counter without a statistic: the slot is unknown, not zero
        slots.append(
            EffSlot(
                start=slot,
                active=activity[slot],
                grid_import_kwh=known.get(roles.grid_import or "", 0.0),
                discharge_kwh=known.get(roles.discharge or "", 0.0),
                charge_kwh=known.get(roles.charge or "", 0.0),
                grid_export_kwh=known.get(roles.grid_export or "", 0.0),
                standby_kwh=standby.get(slot),
            )
        )
    state = run_learn_resolution(
        state, await async_read_counter_resolution(hass, entry_options, first, end, storage)
    )
    return run_feed(state, slots, roles, now)


async def async_rebuild_efficiency(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    now: datetime,
    storage: Storage | None = None,
    noise: Mapping[str, NoiseLevels] | None = None,
    standby_estimate: float | None = None,
) -> RunState:
    """Replay the efficiency machine from empty over the history window (ADR-023 decision 9).

    Called after a history recalculation (by its caller, not inside it), when the
    statistics it rewrote are what the machine reads: a reconfigured system gets values
    at once instead of after weeks. The result is exactly what a first start with this
    window would catch up; the slot job then continues from its ``last_slot``. Slots
    without a standby statistic do not count and are no failure. ``noise`` and
    ``standby_estimate`` are what ``async_update_efficiency`` takes: the rebuild applies the
    rule of the live feed.
    """
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    window = efficiency_rebuild_window(entry_options, storage.retention_days())
    return await async_update_efficiency(
        hass,
        entry_options,
        RunState(),
        now,
        window=window,
        storage=storage,
        noise=noise,
        standby_estimate=standby_estimate,
    )


def battery_enabled(entry_options: dict[str, Any]) -> bool:
    """The battery machine runs with the charge and discharge counters and the SoC sensor
    (ADR-023 decision 2); the standby sensor and the other counters are not needed (battery
    efficiency does not wait for standby)."""
    return bool(charge_id(entry_options) and discharge_id(entry_options) and soc_id(entry_options))


async def async_update_battery(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    state: BatteryState,
    now: datetime,
    window: timedelta = EFFICIENCY_CATCHUP_MAX,
    storage: Storage | None = None,
    resolution: Mapping[str, float] | None = None,
) -> BatteryState:
    """Feed the battery machine the slots it has not seen (ADR-023 decisions 6, 9, 15).

    Call after the efficiency update, under the same lock. The machine takes a slot only when
    it is 125 min old, so only the slots up to ``now - 125 min`` are read: the ones after
    ``state.last_slot``, and for a fresh state, or one that is further back than ``window``,
    at most ``window`` back. Episodes that were open when the state is further back than that
    are lost (the first slot after the gap is not the one after ``last_slot``, so the machine
    begins them again), never counted wrongly; what was measured stays. Nothing is read
    without a complete battery configuration or without new slots.

    Every slot of the range reaches the machine, with what the recorder has of it: a SoC
    that is missing is a missing slot (episodes begin again). The raw states of the SoC sensor
    and of the two counters give the efficiency per band its steps and energy
    (``soc_steps_by_slot``, ``counter_steps_by_slot``).

    ``resolution`` maps the charge and discharge counters to the resolution the efficiency
    machine has learned (``RunState.resolution``); the capacity crossings need it for their
    purity rule, and without it none counts. The raw states of the installed-capacity sensor,
    if one is configured, give each slot its ``installed_level`` (a stack change).
    """
    if not battery_enabled(entry_options):
        return state
    slot_range = _unseen_settled_slots(state.last_slot, now, window)
    if slot_range is None:
        return state
    first, last = slot_range
    slot_width = timedelta(minutes=SLOT_MINUTES)
    end = last + slot_width
    # The raw states are read from a little before the first slot and to a little beyond the last
    # one, to see whether an outage at their edges is a short one that is bridged: the state
    # that begins a read is stamped with its start, however long it has held. A first read has
    # nothing before it that the machine could continue from.
    raw_start = first if state.last_slot is None else first - OUTAGE_BRIDGE
    raw_end = end + OUTAGE_BRIDGE
    soc_entity = soc_id(entry_options)
    charge_entity, discharge_entity = charge_id(entry_options), discharge_id(entry_options)
    assert soc_entity and charge_entity and discharge_entity
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    soc_rows: dict[str, list[StatRow]] = await storage.statistics([soc_entity], first, end)
    # A slot the recorder has no row for, or one without a mean, has no SoC: ``None``.
    soc: dict[datetime, float | None] = {
        row["start"]: row["mean"] for row in soc_rows.get(soc_entity, [])
    }
    starts: list[datetime] = []
    cursor = first
    while cursor <= last:
        starts.append(cursor)
        cursor += slot_width
    soc_raw: list[tuple[datetime, str]] = await storage.raw_states(soc_entity, raw_start, raw_end)
    steps = soc_steps_by_slot(soc_raw, starts)
    classes = await _classify_sensors(
        hass, get_recorder(hass), [charge_entity, discharge_entity], storage
    )
    counter_steps: dict[str, dict[datetime, LevelSteps]] = {}
    for entity in (charge_entity, discharge_entity):
        unit, is_energy = classes[entity]
        # a power-family sensor has no counter: its slots have no counter states, so no
        # episode of a band is counted
        counter_raw: list[tuple[datetime, str]] = (
            await storage.raw_states(entity, raw_start, raw_end) if is_energy else []
        )
        counter_steps[entity] = counter_steps_by_slot(counter_raw, starts, unit)
    installed_entity = installed_capacity_id(entry_options)
    installed_steps: dict[datetime, tuple[float | None, Any]] = {}
    if installed_entity:
        installed_raw: list[tuple[datetime, str]] = await storage.raw_states(
            installed_entity, raw_start, raw_end
        )
        installed_steps = soc_steps_by_slot(installed_raw, starts)
    known = resolution or {}
    context = BatteryContext(
        charge_resolution=known.get(charge_entity),
        discharge_resolution=known.get(discharge_entity),
        installed_entity=installed_entity,
    )
    slots = [
        BatSlot(
            start=slot,
            soc=soc.get(slot),
            soc_level=steps[slot][0],
            soc_events=steps[slot][1],
            charge_level=counter_steps[charge_entity][slot][0],
            charge_events=counter_steps[charge_entity][slot][1],
            discharge_level=counter_steps[discharge_entity][slot][0],
            discharge_events=counter_steps[discharge_entity][slot][1],
            installed_level=installed_steps[slot][0] if installed_entity else None,
        )
        for slot in starts
    ]
    return battery_feed(state, slots, now, context=context)


async def async_rebuild_battery(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    now: datetime,
    storage: Storage | None = None,
    resolution: Mapping[str, float] | None = None,
) -> BatteryState:
    """Replay the battery machine from empty over the history window (ADR-023 decision 9).

    Called after a history recalculation, like ``async_rebuild_efficiency`` and with the same
    window: ``min(max_history_days, recorder retention)``. The result is what a first start with
    this window would catch up; the slot job then continues from its ``last_slot``.
    """
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    window = efficiency_rebuild_window(entry_options, storage.retention_days())
    return await async_update_battery(
        hass,
        entry_options,
        BatteryState(),
        now,
        window=window,
        storage=storage,
        resolution=resolution,
    )
