"""PV and household delta integrals, their bases and the PV re-derivation."""

from __future__ import annotations
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from homeassistant.components.recorder import get_instance as get_recorder
from homeassistant.components.recorder.db_schema import Statistics, StatisticsShortTerm
from homeassistant.components.recorder.models import StatisticData
from homeassistant.core import HomeAssistant
from ..sensor_utils import (
    SLOT_MINUTES,
    settled_before,
)
from ..calculation import (
    IntegralRow,
    IntegralStep,
    combined_integral_rows,
    integral_rows,
    slot_energy_steps,
    steps_from_running_totals,
)
from ..const import (
    CONF_MAX_HISTORY_DAYS,
    DEFAULT_MAX_HISTORY_DAYS,
    HOUSEHOLD_CONSUMPTION_ENTITY_ID,
    HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID,
    HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID,
    PV_DELTA_INTEGRAL_TODAY_SUFFIX,
    PV_DELTA_TODAY_ENTITY_ID,
    PV_DELTA_TOTAL_ENTITY_ID,
)
from ..storage import IntegralStat, Storage
from ..inputs import (
    household_import_id,
    pv_input_ids,
)
from .ids import (
    _effy_entity_id,
)
from .timings import (
    _NO_TIMINGS,
)
from ..recorder_storage import (
    _storage_or_default,
)
from .writer import (
    _build_statistic_metadata,
)

_LOGGER = logging.getLogger(__package__)  # one logger name for the whole of ``history``


@dataclass(frozen=True)
class DeltaBase:
    """Where a PV delta integral's live sensor continues (ADR-027 decision 5).

    The ``state``, the ``last_reset`` and the running total of the last row the derivation
    wrote; ``0`` and no ``last_reset`` when there was nothing to derive.
    """

    state: float
    last_reset: datetime | None
    total: float


def _pv_delta_integral_id(entity_id: str) -> str:
    """The statistic ID of one PV input's *today* integral (ADR-027 decision 3)."""
    return _effy_entity_id(entity_id) + PV_DELTA_INTEGRAL_TODAY_SUFFIX


def _local_tz(hass: HomeAssistant) -> tzinfo:
    """Home Assistant's time zone; UTC, with a warning, if it is not known."""
    name = getattr(getattr(hass, "config", None), "time_zone", None)
    if not name:
        return timezone.utc
    try:
        return ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError):
        _LOGGER.warning("Effy: unknown time zone %r; the PV delta integrals use UTC days", name)
        return timezone.utc


def _integral_statistics(
    rows: list[IntegralRow], settled: datetime
) -> tuple[list[StatisticData], list[StatisticData]]:
    """The 5-minute and the hourly rows to write for one integral (ADR-027 decision 5).

    5-minute rows only for slots that start before ``settled`` and only where a 5-minute row
    exists; hourly rows only for closed hours (``hour + 1 h <= settled``), taking the values of
    the last row of the hour, like the recorder does. The settled rule of ADR-024: a slot or an
    hour the recorder has not surely compiled is never written, so the recorder never inserts a
    row first that Effy then overwrites.
    """

    def stat(row: IntegralRow, start: datetime) -> StatisticData:
        data: StatisticData = {"start": start, "state": row.state, "sum": row.total}
        if row.last_reset is not None:
            data["last_reset"] = row.last_reset
        return data

    short = [stat(row, row.start) for row in rows if row.short and row.start < settled]
    last_of_hour: dict[datetime, IntegralRow] = {}
    for row in rows:
        hour = row.start.replace(minute=0, second=0, microsecond=0)
        if hour + timedelta(hours=1) <= settled:
            last_of_hour[hour] = row
    hourly = [stat(row, hour) for hour, row in last_of_hour.items()]
    return short, hourly


def _import_integral_series(
    instance: Any,
    series: Mapping[str, tuple[str, list[IntegralRow]]],
    settled: datetime,
) -> dict[str, DeltaBase]:
    """Queue the running-total rows of delta integrals and return the base of each (ADR-027).

    ``series`` maps a statistic ID to ``(unit, rows)``. Each is written in both tables with
    ``has_sum`` and no ``has_mean`` (``_integral_statistics`` keeps 5-minute rows to the last
    completed slot and hourly rows to closed hours). The base is the last row written, or zero
    if there was nothing to write. The imports are only queued: the caller waits for the
    recorder. The one writer of every delta integral's history: the derivation of the PV
    inputs, the derivation again of the combined ones and the household consumption's.
    """
    bases: dict[str, DeltaBase] = {}
    for statistic_id, (unit, rows) in series.items():
        short_stats, hourly_stats = _integral_statistics(rows, settled)
        metadata = _build_statistic_metadata(statistic_id, unit, has_sum=True)
        if short_stats:
            instance.async_import_statistics(metadata, short_stats, StatisticsShortTerm)
        if hourly_stats:
            instance.async_import_statistics(metadata, hourly_stats, Statistics)
        last = (short_stats or hourly_stats or [None])[-1]
        bases[statistic_id] = (
            DeltaBase(last["state"], last.get("last_reset"), last["sum"])
            if last is not None
            else DeltaBase(0.0, None, 0.0)
        )
    return bases


async def async_derive_pv_delta_integrals(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    *,
    now: datetime | None = None,
    storage: Storage | None = None,
) -> dict[str, DeltaBase]:
    """Derive, once, the history of the PV delta integrals (ADR-027 decision 5).

    For every PV input whose *today* integral has no statistics, and for the combined *today*
    and *total* integrals if they have none, the history is derived from the stored effective
    rows (``calculation.slot_energy_steps``, ``integral_rows``, ``combined_integral_rows``) and
    written in both tables as running-total rows (metadata ``has_sum``, no ``has_mean``). A
    series that already has statistics is skipped and writes nothing, so a second run does
    nothing. The combined integrals add up *all* PV inputs, those that were skipped too.

    Returns the delta base of every series it derived, keyed by its statistic ID; the last
    written row, or zero if there was nothing to derive (nothing is then written). A series that
    was skipped has no entry. Nothing calls this yet: the button never does (ADR-027
    decision 4), the implicit full recalculation will (TASK-0045e).
    """
    pv_inputs = list(pv_input_ids(entry_options))
    if not pv_inputs:
        return {}
    now = now if now is not None else datetime.now(tz=timezone.utc)
    settled = settled_before(now)
    tz = _local_tz(hass)
    instance = get_recorder(hass)
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)

    per_input_ids = {entity_id: _pv_delta_integral_id(entity_id) for entity_id in pv_inputs}
    combined_ids = (PV_DELTA_TODAY_ENTITY_ID, PV_DELTA_TOTAL_ENTITY_ID)
    targets = [*per_input_ids.values(), *combined_ids]
    existing = await storage.statistics_units(targets)
    missing = [statistic_id for statistic_id in targets if statistic_id not in existing]
    if not missing:
        return {}

    effective_ids = {entity_id: _effy_entity_id(entity_id) for entity_id in pv_inputs}
    effective_units = await storage.statistics_units(list(effective_ids.values()))
    max_days: int = entry_options.get(CONF_MAX_HISTORY_DAYS, DEFAULT_MAX_HISTORY_DAYS)
    start = now - timedelta(days=max_days)
    steps: dict[str, list[IntegralStep]] = {}
    units: dict[str, str] = {}
    for entity_id, effective_id in effective_ids.items():
        five, hourly = await storage.stored_means(effective_id, start, now)
        steps[entity_id] = slot_energy_steps(five, hourly, SLOT_MINUTES)
        # the effective series is in W (energy in Wh) or kW (energy in kWh)
        units[entity_id] = "kWh" if effective_units.get(effective_id) == "kW" else "Wh"

    series: dict[str, tuple[str, list[IntegralRow]]] = {}
    for entity_id, statistic_id in per_input_ids.items():
        if statistic_id in missing:
            rows = integral_rows(steps[entity_id], tz, today=True)
            series[statistic_id] = (units[entity_id], rows)
    if any(statistic_id in missing for statistic_id in combined_ids):
        today_rows, total_rows = combined_integral_rows(
            [(steps[entity_id], units[entity_id]) for entity_id in pv_inputs], tz
        )
        for statistic_id, rows in zip(combined_ids, (today_rows, total_rows), strict=True):
            if statistic_id in missing:
                series[statistic_id] = ("kWh", rows)

    bases = _import_integral_series(instance, series, settled)
    # the imports above only queued the work: the rows are in when this returns
    await instance.async_block_till_done()
    return bases


async def async_derive_household_integrals(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    *,
    rewrite: bool = False,
    now: datetime | None = None,
    storage: Storage | None = None,
) -> dict[str, DeltaBase]:
    """Derive the history of the household consumption energy sensors (ADR-029 decision 5).

    The same derivation as ``async_derive_pv_delta_integrals`` (ADR-027 decision 5) with the
    stored household consumption power rows as its source: 5-minute rows where they exist,
    hourly rows further back (``calculation.slot_energy_steps``), the energy of a slot converted
    from Wh to kWh (``combined_integral_rows`` with one series), written as running-total rows
    in both tables (``_import_integral_series``). ``sensor.effy_household_consumption_today``
    and ``..._total`` that already have statistics are skipped, so a second run writes nothing.

    ``rewrite``: the Q27 = A of ADR-027 for the household sensors (ADR-029 decision 5). Both
    series are cleared (the recorder drops their rows and metadata, so that no row of the
    earlier composition is left and the running total stays continuous) and derived again from
    the rows now stored, as the formula changed. The clear comes after the read: a read that
    fails clears nothing.

    Returns the delta base of every series it wrote, keyed by statistic ID; ``{}`` without a
    household import (which leaves the statistics alone) or when nothing was missing.
    """
    if household_import_id(entry_options) is None:
        return {}
    now = now if now is not None else datetime.now(tz=timezone.utc)
    settled = settled_before(now)
    tz = _local_tz(hass)
    instance = get_recorder(hass)
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)

    targets = [HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID, HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID]
    if rewrite:
        missing = targets
    else:
        existing = await storage.statistics_units(targets)
        missing = [statistic_id for statistic_id in targets if statistic_id not in existing]
        if not missing:
            return {}
    max_days: int = entry_options.get(CONF_MAX_HISTORY_DAYS, DEFAULT_MAX_HISTORY_DAYS)
    five, hourly = await storage.stored_means(
        HOUSEHOLD_CONSUMPTION_ENTITY_ID, now - timedelta(days=max_days), now
    )
    # the consumption series is in W, so its energy is in Wh
    steps = slot_energy_steps(five, hourly, SLOT_MINUTES)
    today_rows, total_rows = combined_integral_rows([(steps, "Wh")], tz)
    rows = dict(zip(targets, (today_rows, total_rows), strict=True))
    if rewrite:
        instance.async_clear_statistics(targets)
    bases = _import_integral_series(
        instance, {statistic_id: ("kWh", rows[statistic_id]) for statistic_id in missing}, settled
    )
    # the clear and the imports only queued the work: the rows are in when this returns
    await instance.async_block_till_done()
    return bases


# Older than any statistic Effy holds: the start of a read of a whole running-total series.
_SERIES_START = datetime(2000, 1, 1, tzinfo=timezone.utc)


def _last_integral_row(
    five: Mapping[datetime, IntegralStat], hourly: Mapping[datetime, IntegralStat]
) -> IntegralStat | None:
    """The stored row of a series that ends last: a 5-minute row ends 5 minutes, an hourly one
    1 hour after its start; the 5-minute row wins a tie (it is the finer reading)."""
    best: tuple[datetime, int, IntegralStat] | None = None
    for start, row in five.items():
        candidate = (start + timedelta(minutes=SLOT_MINUTES), 1, row)
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    for start, row in hourly.items():
        candidate = (start + timedelta(hours=1), 0, row)
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    return best[2] if best is not None else None


async def async_read_delta_bases(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    *,
    now: datetime | None = None,
    storage: Storage | None = None,
) -> tuple[dict[str, DeltaBase], dict[str, str]]:
    """The base of every delta integral that already has statistics (ADR-027 decision 6).

    A PV input that is removed and added again still has its statistics: nothing is derived for
    it and its base is its last stored row (``state``, ``last_reset``, running total). The same
    holds for a combined integral that exists and, since ADR-029, for the household consumption
    ones (``today`` and ``total``) while a household import is configured. Returns the bases
    keyed by statistic ID, with the unit each series is stored in; a series without statistics,
    or without rows, is absent. Reads only; writes nothing.
    """
    pv_inputs = list(pv_input_ids(entry_options))
    statistic_ids = (
        [
            *(_pv_delta_integral_id(entity_id) for entity_id in pv_inputs),
            PV_DELTA_TODAY_ENTITY_ID,
            PV_DELTA_TOTAL_ENTITY_ID,
        ]
        if pv_inputs
        else []
    )
    if household_import_id(entry_options) is not None:
        statistic_ids += [
            HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID,
            HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID,
        ]
    if not statistic_ids:
        return {}, {}
    now = now if now is not None else datetime.now(tz=timezone.utc)
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    stored_units = await storage.statistics_units(statistic_ids)
    bases: dict[str, DeltaBase] = {}
    units: dict[str, str] = {}
    for statistic_id in statistic_ids:
        if statistic_id not in stored_units:
            continue
        five, hourly = await storage.stored_integral(
            statistic_id, _SERIES_START, now + timedelta(days=1)
        )
        last = _last_integral_row(five, hourly)
        if last is not None:
            bases[statistic_id] = DeltaBase(last.state, last.last_reset, last.total)
            units[statistic_id] = stored_units[statistic_id]
    return bases, units


async def async_rederive_pv_combined(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    *,
    now: datetime | None = None,
    storage: Storage | None = None,
) -> tuple[dict[str, DeltaBase], dict[str, str]]:
    """Derive the combined integrals again from the per-input statistics (ADR-027 decision 9).

    Q27 = A: when the set of PV inputs changes, the combined *today* and *total* integrals are
    the per-slot addition of the per-input statistics of the configured inputs: the energy of
    an input's slot is the change of its running total (``calculation.steps_from_running_totals``),
    added up in kWh (``combined_integral_rows``). An input that is removed leaves the combined
    history; one that is new comes from its own derivation, which must have run first; one
    without statistics adds nothing.

    A one-time rewrite: the two combined series are cleared (the recorder drops their rows and
    metadata, so that no row of the earlier composition is left and the running total stays
    continuous), then written in both tables like the derivation does (5-minute rows only up to
    the last completed slot, hourly rows only for closed hours). The first row of a series only
    fixes its starting point, so one step at the far end of the history is not counted. The
    clear comes after every read: a read that fails clears nothing.

    Returns the delta base of both combined series (the last written row, or zero if there was
    nothing to write) and their unit; ``({}, {})`` without a PV input, which leaves the
    combined statistics alone.
    """
    pv_inputs = list(pv_input_ids(entry_options))
    if not pv_inputs:
        return {}, {}
    now = now if now is not None else datetime.now(tz=timezone.utc)
    settled = settled_before(now)
    tz = _local_tz(hass)
    instance = get_recorder(hass)
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)

    per_input_ids = [_pv_delta_integral_id(entity_id) for entity_id in pv_inputs]
    stored_units = await storage.statistics_units(per_input_ids)
    per_input: list[tuple[list[IntegralStep], str]] = []
    for statistic_id in per_input_ids:
        if statistic_id not in stored_units:
            continue
        five, hourly = await storage.stored_integral(
            statistic_id, _SERIES_START, now + timedelta(days=1)
        )
        steps = steps_from_running_totals(
            {start: row.total for start, row in five.items()},
            {start: row.total for start, row in hourly.items()},
            SLOT_MINUTES,
        )
        per_input.append((steps, "kWh" if stored_units[statistic_id] == "kWh" else "Wh"))
    today_rows, total_rows = combined_integral_rows(per_input, tz)

    combined_ids = [PV_DELTA_TODAY_ENTITY_ID, PV_DELTA_TOTAL_ENTITY_ID]
    instance.async_clear_statistics(combined_ids)
    bases = _import_integral_series(
        instance,
        {
            statistic_id: ("kWh", rows)
            for statistic_id, rows in zip(combined_ids, (today_rows, total_rows), strict=True)
        },
        settled,
    )
    # the clear and the imports only queued the work: the rows are in when this returns
    await instance.async_block_till_done()
    return bases, dict.fromkeys(combined_ids, "kWh")
