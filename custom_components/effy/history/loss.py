"""The loss fit's slots, PV scales, update and rebuild."""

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
    DrainState,
    LossSlot,
    LossState,
    NoiseLevels,
    drain_burst_slots,
    drain_unconfirmed_from,
    loss_feed,
    loss_prune,
    noise_deducted,
)
from ..const import (
    CONF_MAX_HISTORY_DAYS,
    DEFAULT_MAX_HISTORY_DAYS,
)
from ..storage import Storage
from ..inputs import (
    bms_input_ids,
    eps_id,
    pv_input_ids,
)
from .ids import (
    _effy_power_entity_id,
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
from .efficiency import (
    EFFICIENCY_CATCHUP_MAX,
    async_read_efficiency_energy,
    efficiency_roles,
)


async def _read_fit_slots(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    start: datetime,
    end: datetime,
    *,
    bursts: Collection[datetime],
    standby_estimate: float | None,
    storage: Storage | None,
) -> list[tuple[datetime, dict[str, float], dict[str, float], float]]:
    """The slots of ``[start, end)`` a loss fit can work on, in time order, each with the power
    (W) of its BMS inputs and of its outputs and its standby (W): the one rule of the loss fit
    and of the offset scoring. A slot needs the statistic of every configured counter and a
    standby statistic plausible for ``standby_estimate`` (``async_read_efficiency_energy``), is
    none of the heating ``bursts`` and has no flow at the EPS port: the fit has no term for
    that energy and would take it for a loss (ADR-030 Amendment 2026-12-23)."""
    energy, standby = await async_read_efficiency_energy(
        hass, entry_options, start, end, standby_estimate=standby_estimate, storage=storage
    )
    left_out = set(bursts)
    eps = eps_id(entry_options)
    if eps is not None:
        activity = await async_read_drain_activity(hass, entry_options, start, end, storage=storage)
        left_out.update(slot for slot, active in activity.items() if eps in active)
    roles = efficiency_roles(entry_options)
    bms_inputs = [eid for eid in (roles.grid_import, roles.discharge) if eid]
    outputs = [eid for eid in (roles.charge, roles.grid_export) if eid]
    slots: list[tuple[datetime, dict[str, float], dict[str, float], float]] = []
    for slot in sorted(standby):
        known = energy.get(slot, {})
        if slot in left_out or any(eid not in known for eid in [*bms_inputs, *outputs]):
            continue
        slots.append(
            (
                slot,
                {eid: _slot_watts(known[eid]) for eid in bms_inputs},
                {eid: _slot_watts(known[eid]) for eid in outputs},
                _slot_watts(standby[slot]),
            )
        )
    return slots


# How far back the loss fit catches up after a first start or a restart (ADR-023 decision 9).
LOSS_CATCHUP_MAX = EFFICIENCY_CATCHUP_MAX


def loss_enabled(entry_options: dict[str, Any]) -> bool:
    """The loss fit runs with a BMS input: its virtual output is the standby of ADR-018, which
    exists only then (ADR-030 decision 5)."""
    return bool(bms_input_ids(entry_options))


def _slot_watts(kwh: float) -> float:
    """The mean power (W) of the energy of one slot (kWh)."""
    return kwh * 1000.0 * 60.0 / SLOT_MINUTES


async def async_read_loss_pv(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    start: datetime,
    end: datetime,
    levels: Mapping[str, NoiseLevels],
    storage: Storage | None = None,
) -> dict[datetime, dict[str, float]]:
    """The noise-deducted PV series per slot of ``[start, end)`` in W (ADR-030 decision 5).

    Each power-family PV input's recorded ``mean`` is gated and deducted with its own noise
    levels (``noise_deducted``, whatever the switch says; an input without levels keeps its
    reading); an energy-family one is read from its derived power series, which has no levels.
    A slot in which an input has no statistic lacks that input in the result: a string that has
    reported nothing has no power (an inverter that sleeps at night records no row). One read
    for all of them.
    """
    pv_ids = pv_input_ids(entry_options)
    if not pv_ids:
        return {}
    recorder = get_recorder(hass)
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    classes = await _classify_sensors(hass, recorder, pv_ids, storage)
    source_of: dict[str, str] = {}  # statistic id -> PV input entity id
    kilowatts: set[str] = set()  # the PV inputs whose statistic is in kW
    for eid in pv_ids:
        unit, is_energy = classes[eid]
        statistic_id = _effy_power_entity_id(eid) if is_energy else eid
        source_of[statistic_id] = eid
        if (effective_unit_for(unit) if is_energy else unit) == "kW":
            kilowatts.add(eid)
    rows: dict[str, list[StatRow]] = await storage.statistics(list(source_of), start, end)
    series: dict[datetime, dict[str, float]] = {}
    for statistic_id, stat_rows in rows.items():
        eid = source_of[statistic_id]
        for row in stat_rows:
            slot, mean = row["start"], row.get("mean")
            if mean is None or not start <= slot < end:
                continue
            value = mean if classes[eid][1] else noise_deducted(mean, levels.get(eid))
            series.setdefault(slot, {})[eid] = value * 1000.0 if eid in kilowatts else value
    return series


async def async_update_loss(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    state: LossState,
    now: datetime,
    standby: DrainState,
    levels: Mapping[str, NoiseLevels],
    window: timedelta = LOSS_CATCHUP_MAX,
    storage: Storage | None = None,
) -> LossState:
    """Feed the loss fit the slots it has not seen (ADR-030 decision 5, ADR-023 decision 9).

    Call after the standby update, under the same lock: the statistics it and the recent
    recalculation wrote are what the fit reads. A slot is taken when it is 125 min old, like the
    efficiency machine takes it: the ones after ``state.last_slot``, and for a fresh state at
    most ``window`` back (3 days unless a rebuild asks for more). A slot an interval that the
    standby has not confirmed yet could still cover waits (``drain_unconfirmed_from``).

    Every slot in which at least one input is active counts, silent or not, with the means of
    the derived series, the noise-deducted PV series and the standby of the slot; a slot
    below the counter resolution counts too. A slot that ``standby`` discarded as a burst
    (``drain_burst_slots``) does not. A slot that lacks the statistic of a configured counter
    or the standby statistic is unknown and is left out; a PV input without a statistic has no
    power. A recorded standby outside the plausible band of the standby estimate ``standby``
    holds (``standby_plausible``) is no standby statistic: the slot is left out too, and so is
    a slot with flow at the EPS port. The additional sensors are not read. Nothing is read
    without a BMS input or without new slots.
    """
    if not loss_enabled(entry_options):
        return state
    slot_range = _unseen_settled_slots(state.last_slot, now, window)
    if slot_range is None:
        return state
    first, last = slot_range
    slot_width = timedelta(minutes=SLOT_MINUTES)
    held = drain_unconfirmed_from(standby)
    if held is not None:
        last = min(last, held - slot_width)
    if first > last:
        return state
    end = last + slot_width
    fit_slots = await _read_fit_slots(
        hass,
        entry_options,
        first,
        end,
        bursts=drain_burst_slots(standby),
        standby_estimate=standby.estimate,
        storage=storage,
    )
    pv = await async_read_loss_pv(hass, entry_options, first, end, levels, storage)
    pv_ids = pv_input_ids(entry_options)
    slots: list[LossSlot] = []
    for slot, bms_inputs, outputs, standby_w in fit_slots:
        pv_known = pv.get(slot, {})
        inputs = {eid: pv_known.get(eid, 0.0) for eid in pv_ids}
        inputs.update(bms_inputs)
        slots.append(LossSlot(slot, inputs, outputs, standby_w, frozenset(pv_ids)))
    history_days = int(entry_options.get(CONF_MAX_HISTORY_DAYS, DEFAULT_MAX_HISTORY_DAYS))

    def feed() -> LossState:
        # one day more: a window of N days starts and ends within a day
        return loss_prune(loss_feed(state, slots), history_days + 1)

    # seconds of work for a whole window, so not on the event loop; the state is immutable
    fed: LossState = await hass.async_add_executor_job(feed)
    return fed


async def async_read_pv_scales(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    storage: Storage | None = None,
) -> dict[str, float]:
    """The W per unit of each power-family PV input (1000 for a kW sensor, 1 otherwise): the
    noise levels are in the unit of the sensor, the loss fit in W (ADR-030 Amendment
    2026-12-20 and 2026-12-21). An energy-family PV input has no levels and no entry."""
    pv_ids = pv_input_ids(entry_options)
    if not pv_ids:
        return {}
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    classes = await _classify_sensors(hass, get_recorder(hass), pv_ids, storage)
    return {
        eid: 1000.0 if classes[eid][0] == "kW" else 1.0 for eid in pv_ids if not classes[eid][1]
    }


async def async_rebuild_loss(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    now: datetime,
    standby: DrainState,
    levels: Mapping[str, NoiseLevels],
    storage: Storage | None = None,
) -> LossState:
    """Replay the loss fit from empty over the history window (ADR-030 decision 5, ADR-023
    decision 9).

    Called after a history recalculation, like ``async_rebuild_efficiency`` and with the same
    window: ``min(max_history_days, recorder retention)``, and after the standby rebuild whose
    state (``standby``) holds the bursts of the whole window. The result is what a first start
    with this window would catch up; the slot job then continues from its ``last_slot``.
    """
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    window = efficiency_rebuild_window(entry_options, storage.retention_days())
    return await async_update_loss(
        hass, entry_options, LossState(), now, standby, levels, window=window, storage=storage
    )
