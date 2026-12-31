"""Noise level learning, noise-deducted series and offset scoring slots."""

from __future__ import annotations
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any
from homeassistant.core import HomeAssistant
from ..sensor_utils import (
    SLOT_MINUTES,
    settled_before,
)
from ..calculation import (
    OffsetScoreSlot,
    DrainState,
    NoiseLevels,
    NOISE_WINDOW_TOLERANCE,
    drain_burst_slots,
    noise_deducted_slot_means,
    noise_input_slots,
    noise_levels,
    noise_silent_slots,
    noise_window_complete,
)
from ..const import (
    CONF_MAX_HISTORY_DAYS,
    DEFAULT_MAX_HISTORY_DAYS,
)
from ..storage import Storage
from ..inputs import (
    bms_input_ids,
    eps_id,
    noise_offset_percentile,
    pv_input_ids,
)
from ..inputs import output_ids as configured_output_ids
from .ids import (
    _effy_noise_deducted_entity_id,
)
from .timings import (
    _NO_TIMINGS,
)
from ..recorder_storage import (
    _storage_or_default,
)
from .writer import (
    _mark_unchanged,
    _write_and_forget,
)
from .common import (
    RECENT_RECALC_WINDOW,
    _last_slot_values,
    _slot_floor,
    _stat_field_for,
    efficiency_rebuild_window,
)
from .standby import (
    async_read_drain_activity,
    async_update_standby,
)
from .loss import (
    _read_fit_slots,
    async_read_pv_scales,
    loss_enabled,
)


async def _read_noise_silent_slots(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    now: datetime,
    reference: float | None,
    storage: Storage,
    bursts: Collection[datetime] | None = None,
) -> tuple[datetime, datetime, frozenset[datetime], frozenset[datetime]]:
    """The history window up to the last completed slot as of ``now`` and the slots in it that
    are silent for the noise logic, with the heating bursts that were left out (ADR-030
    decisions 2, 3). Shared by the learning of the levels and the scoring of the offset
    percentile candidates, so that both find the same slots: raw activity, whatever the switch
    says, because the silent slots are found on the readings the levels are for (decision 10
    leaves the learning alone). Only the burst list the standby machine keeps is judged on its
    noise-deducted activity with the switch on (ADR-018 Amendment 2026-12-23). ``bursts`` is
    that list; only without one (``None``, no machine) is it replayed
    here, judged against ``reference``."""
    end = _slot_floor(now)
    history_days = int(entry_options.get(CONF_MAX_HISTORY_DAYS, DEFAULT_MAX_HISTORY_DAYS))
    start = end - timedelta(days=history_days)
    activity = await async_read_drain_activity(hass, entry_options, start, end, storage=storage)
    if bursts is None:
        replayed = await async_update_standby(
            hass,
            entry_options,
            DrainState(reference=reference),
            now,
            storage=storage,
            window=efficiency_rebuild_window(entry_options, storage.retention_days()),
        )
        bursts = drain_burst_slots(replayed)
    bursts = frozenset(bursts)
    silent = noise_silent_slots(
        activity,
        bms_input_ids(entry_options),
        configured_output_ids(entry_options),
        eps_id(entry_options),
        bursts,
    )
    return start, end, silent, bursts


async def async_learn_noise_levels(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    now: datetime,
    storage: Storage | None = None,
    reference: float | None = None,
    bursts: Collection[datetime] | None = None,
) -> tuple[dict[str, NoiseLevels | None], bool]:
    """The noise levels of every PV input, learned from the recorder (ADR-030 decisions 2, 3).

    Reads the recorder's ``max`` and ``mean`` of each PV sensor for the history days up to the
    last completed slot as of ``now``, takes the slots that are silent for the noise logic
    (derived series Effy wrote; heating bursts left out, the ``bursts`` the standby machine
    keeps, see ``_read_noise_silent_slots``)
    and gives ``noise_levels`` of them: ``None`` for an input with no awake silent slot. There
    is no minimum number of readings. Also says whether the recorder reaches back to the history
    days, the window being full. Reads only; the caller holds the recalculation lock.
    """
    storage = _storage_or_default(hass, storage, _NO_TIMINGS, pv_input_ids(entry_options))
    pv_ids = pv_input_ids(entry_options)
    if not pv_ids:
        return {}, False
    start, end, silent, _bursts = await _read_noise_silent_slots(
        hass, entry_options, now, reference, storage, bursts
    )
    rows = await storage.statistics(pv_ids, start, end)
    d = noise_offset_percentile(entry_options)
    scales = await async_read_pv_scales(hass, entry_options, storage=storage)
    levels = {
        pv_id: noise_levels(
            noise_input_slots(silent, rows.get(pv_id, [])), d, scales.get(pv_id, 1.0)
        )
        for pv_id in pv_ids
    }
    earliest = min((row["start"] for pv_rows in rows.values() for row in pv_rows), default=None)
    return levels, noise_window_complete(earliest, start)


async def async_read_offset_scoring_slots(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    now: datetime,
    storage: Storage | None = None,
    reference: float | None = None,
    bursts: Collection[datetime] | None = None,
) -> list[OffsetScoreSlot]:
    """The slots the walk-forward scoring of the offset percentile candidates works on
    (ADR-030 decision 6, Amendment 2026-12-18, TASK-0063).

    The history window up to the last completed slot as of ``now``, every slot of it that the
    loss fit can work on (``_read_fit_slots``, the loss feed's own rule), and every other
    silent slot with a PV reading, marked ``fit=False``: it teaches the noise levels, so that
    they are those ``async_learn_noise_levels`` learns, and nothing else. Each with the raw
    ``mean`` and ``max`` of each power-family PV
    input in the unit of its sensor (the levels are learned and deducted there, like
    ``async_learn_noise_levels`` and ``async_read_loss_pv`` do) and ``pv_scale`` taking that unit
    to W (1000 for a kW sensor), the charge and export in W, the standby in W, whether it is
    silent for the noise logic (the same slots the levels are learned from,
    ``_read_noise_silent_slots``) and the grid import and the discharge in W. An energy-family PV
    input has no noise levels and no maximum, so it is not part of the scoring. Reads only; the
    caller holds the recalculation lock. Nothing without a PV input, a BMS input or an output
    role.
    """
    pv_ids = pv_input_ids(entry_options)
    if not pv_ids or not loss_enabled(entry_options):
        return []
    storage = _storage_or_default(hass, storage, _NO_TIMINGS, pv_ids)
    start, end, silent, burst_slots = await _read_noise_silent_slots(
        hass, entry_options, now, reference, storage, bursts
    )
    # the power-family inputs only: an energy-family one has no levels and no maximum
    scale = await async_read_pv_scales(hass, entry_options, storage=storage)
    if not scale:
        return []
    rows = await storage.statistics(list(scale), start, end)
    readings: dict[datetime, dict[str, tuple[float, float]]] = {}
    for eid, pv_rows in rows.items():
        for row in pv_rows:
            mean, peak = row.get("mean"), row.get("max")
            if mean is None:
                continue
            readings.setdefault(row["start"], {})[eid] = (
                float(mean),
                float(peak if peak is not None else 0.0),
            )
    slots: list[OffsetScoreSlot] = []

    def add(
        slot: datetime,
        bms_inputs: Mapping[str, float],
        outputs: Mapping[str, float],
        standby_w: float,
        *,
        fit: bool,
    ) -> None:
        pv_slot = readings.get(slot, {})
        slots.append(
            OffsetScoreSlot(
                start=slot,
                silent=slot in silent,
                bms_inputs=bms_inputs,
                pv_means={eid: values[0] for eid, values in pv_slot.items()},
                pv_maxima={eid: values[1] for eid, values in pv_slot.items()},
                outputs=outputs,
                standby=standby_w,
                pv_scale=scale,
                fit=fit,
            )
        )

    for slot, bms_inputs, outputs, standby_w in await _read_fit_slots(
        hass,
        entry_options,
        start,
        end,
        bursts=burst_slots,
        standby_estimate=reference,
        storage=storage,
    ):
        add(slot, bms_inputs, outputs, standby_w, fit=True)
    # the levels learn from every silent reading, so the scoring needs those the fit leaves out
    for slot in sorted((silent & readings.keys()) - {slot.start for slot in slots}):
        add(slot, {}, {}, 0.0, fit=False)
    slots.sort(key=lambda slot: slot.start)
    return slots


async def _noise_deducted_series(
    storage: Storage,
    pv_ids: list[str],
    levels: Mapping[str, NoiseLevels],
    start: datetime,
    end: datetime,
) -> dict[str, dict[str, Any]]:
    """The noise-deducted series of ``pv_ids`` over the slots of ``[start, end)``, from their raw
    states (``noise_deducted_slot_means``, the one function of the live slot and of the past).
    An input that is an energy counter, or has no state in the range, has no series."""
    stats_units = await storage.statistics_units(pv_ids)
    series: dict[str, dict[str, Any]] = {}
    for pv_id in pv_ids:
        live_unit = storage.unit(pv_id)
        unit = stats_units.get(pv_id) or live_unit
        if _stat_field_for(storage.state_class(pv_id), unit) == "change":
            continue
        states = await storage.raw_states(pv_id, start, end)
        means = noise_deducted_slot_means(states, levels.get(pv_id), start, end, SLOT_MINUTES)
        if means:
            series[_effy_noise_deducted_entity_id(pv_id)] = {
                "unit": unit,
                "slot_values": sorted(means.items()),
            }
    return series


async def async_update_noise_deducted(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    levels: Mapping[str, NoiseLevels],
    now: datetime,
    storage: Storage | None = None,
) -> dict[str, tuple[float, str]]:
    """Write the live slots of the noise-deducted series of every PV input (ADR-030 decision 7).

    For the completed slots of the recent window Effy reads the PV sensor's raw states (its own
    cache, ``Storage.raw_states``) and calculates the 5-minute means itself with
    ``noise_deducted_slot_means``, whatever the switch says and without waiting for the recorder's
    compilation; an input with no levels yet has its source reading. Writes only
    ``sensor.effy_<slug>_noise_deducted`` (short-term rows, the unchanged ones skipped, ADR-024)
    and returns each entity's ``(value, unit)`` of the last slot, for the live state (ADR-016).
    An input that is an energy counter, or has no state in the window, has no series. The caller
    holds the recalculation lock.
    """
    pv_ids = pv_input_ids(entry_options)
    if not pv_ids:
        return {}
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    end = _slot_floor(now)
    start = _slot_floor(end - RECENT_RECALC_WINDOW)
    series = await _noise_deducted_series(storage, pv_ids, levels, start, end)
    if not series:
        return {}
    await _mark_unchanged(
        hass,
        (series,),
        short_term_cutoff=None,
        include_long_term=False,
        phases=_NO_TIMINGS,
        storage=storage,
    )
    await _write_and_forget(hass, storage, series, include_long_term=False)
    return _last_slot_values(series)


async def async_push_noise_deducted_history(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    levels: Mapping[str, NoiseLevels],
    now: datetime,
    storage: Storage | None = None,
    *,
    force: bool = False,
) -> int:
    """Fill the past of the noise-deducted series from the recorder's raw states (ADR-030
    decisions 3 and 7, TASK-0056); returns the number of 5-minute rows scheduled for write.

    The window is the history days, but never earlier than the recorder's retention (nothing
    older is read: the smoothed series stand), from the first whole hour on, so that no hour
    is averaged from part of its slots, to the last completed slot. Without ``force`` an input
    whose stored series already reaches the start of the window is used as it is and not read.
    ``force`` (a refit or a recalculation changed the levels, so the stored series is out of
    date) reads and writes every input. Every reading is gated and deducted and averaged per
    slot with ``noise_deducted_slot_means``; the rows, 5-minute and hourly, are written as a
    one-time write, those already stored and equal skipped (ADR-024). Slots the recorder has
    not surely compiled are left to the slot job. Only ``sensor.effy_<slug>_noise_deducted``
    is written: nothing else Effy stores or shows changes. The caller holds the recalculation
    lock.
    """
    pv_ids = pv_input_ids(entry_options)
    if not pv_ids:
        return 0
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    end = _slot_floor(now)
    window = efficiency_rebuild_window(entry_options, storage.retention_days())
    hour_epoch = (int((end - window).timestamp()) + 3599) // 3600 * 3600
    start = datetime.fromtimestamp(hour_epoch, tz=timezone.utc)
    if start >= end:
        return 0
    if not force:
        ids = {_effy_noise_deducted_entity_id(pv_id): pv_id for pv_id in pv_ids}
        head = await storage.statistics(
            list(ids), start, start + NOISE_WINDOW_TOLERANCE + timedelta(minutes=SLOT_MINUTES)
        )
        pv_ids = [pv_id for entity_id, pv_id in ids.items() if not head.get(entity_id)]
        if not pv_ids:
            return 0
    series = await _noise_deducted_series(storage, pv_ids, levels, start, end)
    if not series:
        return 0
    settled = settled_before(now)
    for info in series.values():
        info["settled_before"] = settled
    await _mark_unchanged(
        hass,
        (series,),
        short_term_cutoff=None,
        include_long_term=True,
        phases=_NO_TIMINGS,
        storage=storage,
    )
    return await _write_and_forget(hass, storage, series, include_long_term=True)
