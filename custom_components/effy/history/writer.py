"""Writing statistics, and comparing with what is stored (ADR-004, ADR-024)."""

from __future__ import annotations
import logging
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any
from homeassistant.components.recorder import get_instance as get_recorder
from homeassistant.components.recorder.db_schema import Statistics, StatisticsShortTerm
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.core import HomeAssistant
from ..sensor_utils import (
    SLOT_MINUTES,
)
from ..calculation import (
    pv_delta,
    weighted_share,
)
from ..const import (
    HOUSEHOLD_CONSUMPTION_ENTITY_ID,
)
from ..debug_export import ExportRecord
from ..storage import Storage
from ..inputs import (
    household_import_id,
    pv_input_ids,
)
from . import timings
from .ids import (
    _effy_entity_id,
)
from .timings import (
    _PhaseTimings,
    _active_timings,
)
from ..recorder_storage import (
    _storage_or_default,
)

_LOGGER = logging.getLogger(__package__)  # one logger name for the whole of ``history``

try:
    # StatisticMeanType / unit_class were introduced in newer HA core
    # releases (≈2025.10+) and are required there; older cores (this was
    # originally developed/tested against 2025.1.4) don't have this enum
    # and derive everything from has_mean/has_sum instead. Import
    # defensively so the same history.py works across both API shapes.
    from homeassistant.components.recorder.models import StatisticMeanType

    _HAS_STATISTIC_MEAN_TYPE = True
except ImportError:
    StatisticMeanType = None
    _HAS_STATISTIC_MEAN_TYPE = False

# What a recalculation returns: (short-term rows written, recalculated_from, touched entity
# IDs, last values, the deltas). The deltas (ADR-027 decision 2, ADR-029 decision 5) map the
# entity ID of each PV input, and the statistic ID of the household consumption series, to
# ``(delta, unit)`` with the unit "Wh" (series unit W) or "kWh" (kW); ``None`` if the stored
# rows could not be read: no delta, which is not 0. The name keeps the PV case it began as.
_PvDeltas = dict[str, tuple[float, str]]

# The debug export's record of the run in progress (TASK-0037): the writer tells it what it
# schedules, so the writer's signature stays as it is. ``None`` outside an exported run.
_active_export: ContextVar[ExportRecord | None] = ContextVar("effy_active_export", default=None)


def _build_statistic_metadata(
    statistic_id: str, unit: str, *, has_sum: bool = False
) -> StatisticMetaData:
    """Build StatisticMetaData compatible with both old and new HA core APIs.

    HA core ≈2025.10+ requires (or strongly deprecates not specifying)
    `unit_class` and `mean_type` on the metadata passed to
    `async_import_statistics`/`async_add_external_statistics`, replacing
    the older `has_mean`/`has_sum` boolean flags. Older cores (this
    integration was originally developed/tested against 2025.1.4) only
    understand `has_mean`/`has_sum` and have no `unit_class` concept at
    all. Sending the new fields to an old core that doesn't expect them
    has not been observed to cause problems (extra TypedDict keys are
    ignored), so we always include both the old flags (for older cores)
    and, when available, the new fields (required by newer cores) —
    this matches the dict actually seen in a real recorder error log,
    where the core had already derived `mean_type` from `has_mean` but
    still required `unit_class` to be present explicitly.

    `unit_class` is set to ``None``: Effy intentionally never asks the
    recorder to perform unit conversion (ADR-002 normalizes units inside
    `distribute_loss` itself, before writing), so there is no compatible
    unit converter class to point to here.
    """
    metadata: StatisticMetaData = {
        "has_mean": not has_sum,
        "has_sum": has_sum,
        "name": None,
        "source": "recorder",
        "statistic_id": statistic_id,
        "unit_of_measurement": unit,
    }
    if _HAS_STATISTIC_MEAN_TYPE:
        # A running total has no mean. Its unit class is ``energy`` (the PV delta integrals,
        # Wh or kWh), the one the recorder gives the same series when it compiles the live
        # sensor later, so the two writers agree on the metadata (ADR-027 decision 5).
        metadata["mean_type"] = StatisticMeanType.NONE if has_sum else StatisticMeanType.ARITHMETIC
        metadata["unit_class"] = "energy" if has_sum else None
    return metadata


async def _write_and_forget(
    hass: HomeAssistant,
    storage: Storage,
    series: dict[str, dict[str, Any]],
    **options: Any,
) -> int:
    """Write the series, then tell the storage what is stale (ADR-025 decision 11).

    The standby and efficiency readers read back what Effy wrote, so whatever a cache
    holds for these statistics is out of date the moment the writer returns.
    """
    written = await _write_recorder_statistics(hass, series, **options)
    slots = [ts for info in series.values() for ts, _value in info["slot_values"]]
    if slots:
        storage.written(list(series), min(slots), max(slots) + timedelta(minutes=SLOT_MINUTES))
    return written


def _hourly_rows(
    slot_values: list[tuple[datetime, float]],
    weights: Mapping[datetime, float] | None = None,
) -> dict[datetime, tuple[float, float]]:
    """The hourly rows of a series' slots: hour -> (mean, state).

    ``mean`` is the average of every slot in the hour, ``state`` the last one
    (``slot_values`` ascend). The single derivation behind both the writer and the
    comparison with what is stored (TASK-0030), so they cannot drift apart.

    A series with ``weights`` (the PV share, TASK-0046: slot -> the slot's denominator) is
    averaged **energy-weighted**, ``100 x sum(numerators) / sum(denominators)`` of the hour, and
    0 for an hour whose weights add up to nothing; its ``state`` is still the last slot's value.
    """
    hourly: dict[datetime, list[tuple[float, float]]] = {}
    for ts, val in slot_values:
        weight = 1.0 if weights is None else weights.get(ts, 0.0)
        hourly.setdefault(ts.replace(minute=0, second=0, microsecond=0), []).append((val, weight))
    return {
        hour: (
            (sum(v for v, _w in rows) / len(rows))
            if weights is None
            else weighted_share([v for v, _w in rows], [w for _v, w in rows]),
            rows[-1][0],
        )
        for hour, rows in hourly.items()
    }


def _unchanged_hours(
    slot_values: list[tuple[datetime, float]], unchanged_short: frozenset[datetime]
) -> frozenset[datetime]:
    """The hours of a history run in which no change was written.

    The hourly rows of a history run are not read: an hour is rewritten only if a
    change was written in it, i.e. at least one of its slots is not an unchanged
    5-minute row (ADR-024 Amendment 2026-10-26). A slot older than the short-term
    cutoff has no stored 5-minute row to compare, so it counts as not unchanged.
    """
    hour = {ts: ts.replace(minute=0, second=0, microsecond=0) for ts, _val in slot_values}
    touched = {hour[ts] for ts in hour if ts not in unchanged_short}
    return frozenset(set(hour.values()) - touched)


def _unchanged_weighted_hours(
    info: dict[str, Any], all_series: tuple[dict[str, dict[str, Any]], ...]
) -> frozenset[datetime]:
    """The hours of a history run in which a weighted series (the PV share) has no change.

    The hour of the PV share is energy-weighted: it depends on the numerators and the
    denominators of its slots, so "none of its own 5-minute rows changed" is not enough (a slot
    whose share stays 0 while its weight changes changes the hour). It is unchanged only if
    also the 5-minute rows of every effective series it is computed from (``info["sources"]``)
    are unchanged in that hour, which fixes the numerator and the denominator of every slot.
    The exception is an hour in which every slot has the same share (a system without a
    battery or grid input is at 100 % all day): its weighted mean is that value whatever the
    weights are, so only the share's own rows count there. A series that has no row in a slot
    adds nothing to it; a row older than the short-term cutoff, which has no stored 5-minute row
    to compare, counts as changed. No hourly row is read: a history run does not read them
    (ADR-024 Amendment 2026-10-26).
    """

    def hour_of(ts: datetime) -> datetime:
        return ts.replace(minute=0, second=0, microsecond=0)

    unchanged: frozenset[datetime] = info.get("unchanged_short", frozenset())
    values_of: dict[datetime, set[float]] = {}
    for ts, value in info["slot_values"]:
        values_of.setdefault(hour_of(ts), set()).add(value)
    touched = {hour_of(ts) for ts, _value in info["slot_values"] if ts not in unchanged}
    for series in all_series:
        for source_id in info.get("sources", ()):
            source = series.get(source_id)
            if source is None:
                continue
            source_unchanged: frozenset[datetime] = source.get("unchanged_short", frozenset())
            touched.update(
                hour_of(ts)
                for ts, _value in source["slot_values"]
                if ts not in source_unchanged and len(values_of.get(hour_of(ts), ())) != 1
            )
    return frozenset(set(values_of) - touched)


async def _mark_unchanged(
    hass: HomeAssistant,
    all_series: tuple[dict[str, dict[str, Any]], ...],
    *,
    short_term_cutoff: datetime | None,
    include_long_term: bool,
    include_short_term: bool = True,
    phases: _PhaseTimings,
    storage: Storage | None = None,
    delta_series: frozenset[str] = frozenset(),
) -> bool:
    """Add ``unchanged_short`` and ``unchanged_hourly`` to every series entry (in place).

    The series in ``delta_series`` (the effective series of the PV inputs, ADR-027
    decision 2) also get ``stored_short``: the stored 5-minute values of the rows to write,
    for the PV delta. Returns whether those values were read: ``False`` if a read failed or
    a storage did not return them (an older snapshot), in which case the run has no delta.

    ``all_series`` are the series of one recalculation (effective, derived power,
    smoothed): one pass, one series per executor job, one warning at most.

    The writer then skips those rows. If the stored rows cannot be read, no entry is
    marked from then on (everything is written, as before this feature), and one
    warning says so: a failed read never fails a recalculation (ADR-024 Decision 3).
    """
    storage = _storage_or_default(hass, storage, phases)
    notes: dict[str, str] = {}
    values_read = True
    for series in all_series:
        for statistic_id, info in series.items():
            slot_values: list[tuple[datetime, float]] = info["slot_values"]
            short = (
                [
                    (ts, val)
                    for ts, val in slot_values
                    if short_term_cutoff is None or ts >= short_term_cutoff
                ]
                if include_short_term
                else []
            )
            # The hour rewrite (no 5-minute rows to go by) compares the stored hourly
            # rows; a history run derives its hours from its 5-minute result below.
            weights: Mapping[datetime, float] | None = info.get("weights")
            hourly = (
                _hourly_rows(slot_values, weights)
                if include_long_term and not include_short_term
                else {}
            )
            if not short and not hourly:
                continue
            wants_values = statistic_id in delta_series
            try:
                found: dict[str, Any] = (
                    await storage.unchanged_rows(
                        statistic_id, info["unit"], short, hourly, notes, values=True
                    )
                    if wants_values
                    else await storage.unchanged_rows(
                        statistic_id, info["unit"], short, hourly, notes
                    )
                )
            except Exception as err:  # a failed read must never fail the recalculation
                _LOGGER.warning(
                    "Effy: could not read the stored statistics (%s: %s); writing every row",
                    type(err).__name__,
                    err,
                )
                for done_series in all_series:
                    for done in done_series.values():
                        done.pop("unchanged_short", None)
                        done.pop("unchanged_hourly", None)
                        done.pop("stored_short", None)
                return False
            if wants_values:
                if "stored" not in found:  # a storage that cannot say: no delta
                    values_read = False
                else:
                    info["stored_short"] = found["stored"]
            info["unchanged_short"] = found["short"]
            info["unchanged_hourly"] = (
                _unchanged_hours(slot_values, found["short"])
                if include_long_term and include_short_term
                else found["hourly"]
            )
    if include_long_term and include_short_term:
        for series in all_series:
            for info in series.values():
                if "weights" in info:
                    info["unchanged_hourly"] = _unchanged_weighted_hours(info, all_series)
    phases.note_stored_checks(notes)
    return values_read


def _delta_series(entry_options: dict[str, Any], delta_skip: frozenset[str]) -> frozenset[str]:
    """The statistic IDs of the series that need their stored values (the delta).

    Those of the PV inputs' effective series (the EPS sensor and the BMS inputs have no delta)
    and the household consumption series (ADR-029 decision 5), except the ones the caller marks
    as having no delta base yet (``delta_skip``: the source entity ID of a PV input, the
    statistic ID of the consumption series).
    """
    series = {
        _effy_entity_id(entity_id)
        for entity_id in pv_input_ids(entry_options)
        if entity_id not in delta_skip
    }
    if household_import_id(entry_options) is not None and (
        HOUSEHOLD_CONSUMPTION_ENTITY_ID not in delta_skip
    ):
        series.add(HOUSEHOLD_CONSUMPTION_ENTITY_ID)
    return frozenset(series)


def _series_deltas(
    per_sensor: dict[str, dict[str, Any]],
    entry_options: dict[str, Any],
    delta_skip: frozenset[str],
    *,
    short_term_cutoff: datetime | None,
    values_read: bool,
) -> _PvDeltas | None:
    """The delta of this run per series (ADR-027 decision 2, ADR-029 decision 5).

    The energy the run changed in the stored rows of a series: the added-up
    ``(new - stored) * 5/60`` over the 5-minute rows it wrote, in Wh if the series is in W and
    in kWh if kW (``calculation.pv_delta``, glossary "PV delta" for a PV input's effective
    series, "delta" for any series). Two users: the effective series of each PV input, keyed by
    the input's entity ID, and the household consumption series, keyed by its statistic ID.
    A row counts if it is at or after the short-term cutoff and before ``settled_before``: a
    slot left to the recorder is not written (ADR-024), so it is no change. An unchanged row
    adds 0 and the hourly rows do not count. A series without rows this run is not reported,
    and neither is one in ``delta_skip``. ``None`` if the stored values could not be read: no
    delta for any series, which is not 0.
    """
    if not values_read:
        return None
    keyed = [(entity_id, _effy_entity_id(entity_id)) for entity_id in pv_input_ids(entry_options)]
    if household_import_id(entry_options) is not None:
        keyed.append((HOUSEHOLD_CONSUMPTION_ENTITY_ID, HOUSEHOLD_CONSUMPTION_ENTITY_ID))
    deltas: _PvDeltas = {}
    for key, statistic_id in keyed:
        info = per_sensor.get(statistic_id)
        if key in delta_skip or info is None:
            continue
        settled: datetime | None = info.get("settled_before")
        written = [
            (ts, value)
            for ts, value in info["slot_values"]
            if (short_term_cutoff is None or ts >= short_term_cutoff)
            and (settled is None or ts < settled)
        ]
        stored: dict[datetime, float] = info.get("stored_short", {})
        deltas[key] = (
            pv_delta(written, stored, SLOT_MINUTES),
            "Wh" if info["unit"] == "W" else "kWh",
        )
    return deltas


def _count_hourly_left(all_series: tuple[dict[str, dict[str, Any]], ...], settled: datetime) -> int:
    """Hourly rows a history run computes but leaves to the slot job (TASK-0035).

    One per statistic and hour that is not settled: the hour has a slot the recorder has
    not surely compiled, so its roll-up may still be ahead (``settled_before``).
    """
    return sum(
        1
        for series in all_series
        for info in series.values()
        for hour in _hourly_rows(info["slot_values"])
        if hour + timedelta(hours=1) > settled
    )


def _count_unchanged(all_series: tuple[dict[str, dict[str, Any]], ...]) -> int:
    """Short-term rows the stored rows already had (marked by ``_mark_unchanged``)."""
    return sum(
        len(info.get("unchanged_short", ())) for series in all_series for info in series.values()
    )


def _earliest_change(
    series: dict[str, dict[str, Any]],
    *,
    short_term_cutoff: datetime | None,
    include_long_term: bool,
) -> datetime | None:
    """The earliest slot of ``series`` whose stored row is written (ADR-012 Amendment 2026-10-25).

    A short-term slot at or after the cutoff that is not marked unchanged, or, for a
    changed hourly row, the first slot of that hour in the series (only for a run
    that writes hourly rows: ``include_long_term``). ``None`` if nothing is written.
    """
    earliest: datetime | None = None
    for info in series.values():
        slot_values: list[tuple[datetime, float]] = info["slot_values"]
        unchanged_short: frozenset[datetime] = info.get("unchanged_short", frozenset())
        unchanged_hourly: frozenset[datetime] = info.get("unchanged_hourly", frozenset())
        settled: datetime | None = info.get("settled_before")
        seen_hours: set[datetime] = set()
        for ts, _val in slot_values:  # ascending
            hour = ts.replace(minute=0, second=0, microsecond=0)
            written = (
                (short_term_cutoff is None or ts >= short_term_cutoff)
                and ts not in unchanged_short
                and (settled is None or ts < settled)  # a slot left to the recorder is no change
            )
            first_of_hour = hour not in seen_hours
            seen_hours.add(hour)
            hour_written = (
                include_long_term
                and first_of_hour
                and hour not in unchanged_hourly
                and (settled is None or hour + timedelta(hours=1) <= settled)
            )
            if written or hour_written:
                if earliest is None or ts < earliest:
                    earliest = ts
                break
    return earliest


async def _write_recorder_statistics(
    hass: HomeAssistant,
    per_sensor: dict[str, dict[str, Any]],
    short_term_cutoff: datetime | None = None,
    include_long_term: bool = True,
    include_short_term: bool = True,
) -> int:
    """Write 5-min (+ optionally hourly) statistics into the recorder DB.

    *** INTERNAL RECORDER API – see module docstring WARNING above ***

    Runs directly on the EVENT LOOP (not an executor thread). For each
    sensor in ``per_sensor``, calls the recorder instance's public
    ``async_import_statistics(metadata, stats, table)`` @callback once for
    the short-term (5-minute) table and — if ``include_long_term`` — once
    for the long-term (hourly) table. This schedules internal
    ``ImportStatisticsTask`` jobs on the recorder's own task queue, which
    handles metadata resolution/creation and per-timestamp update-or-insert
    itself (ADR-004 overwrite semantics), exactly as it does for HA's
    built-in `async_add_external_statistics` calls – we are simply passing
    a different `table` argument (`StatisticsShortTerm`) than that public
    wrapper allows.

    ``short_term_cutoff``: if given, only slot values at or after this
    timestamp are written short-term (matches the recorder's own purge
    retention — see ``_get_short_term_retention_days``). If ``None``, all
    given slot values are written unfiltered — the single-slot caller
    (``async_recalculate_slot``) always operates on a slot recent enough
    that a cutoff would never exclude it, so it doesn't bother computing one.

    ``include_long_term``: the hourly aggregate's ``mean`` is the average of
    *every* slot_value in that hour (see below) — this is only correct when
    ``per_sensor`` actually contains every slot of the hour, i.e. for a
    multi-slot range like ``async_recalculate_history``'s. A single-slot
    call (``async_recalculate_slot``, ADR-011) must pass
    ``include_long_term=False``: writing it from just one slot would
    overwrite the correct multi-slot hourly mean with that one slot's value,
    silently degrading long-term data every time it runs.

    ``include_short_term=False`` writes only the hourly rows (the slot job's
    hourly rewrite, ``async_rewrite_hourly``, whose slot values were just read
    back from the short-term table); it then returns 0.

    Every row carries exactly ``start``, ``mean`` and ``state``, never
    ``min``/``max``/``sum``: the recorder's update of an existing row replaces
    every column, so an update of a row the recorder inserted natively leaves
    ``min``/``max`` NULL (TASK-0007a).

    Because ``async_import_statistics`` only schedules the work
    (fire-and-forget), this function awaits
    ``instance.async_block_till_done()`` once at the end so every queued
    task has actually been processed by the recorder thread before we
    return a row count to the caller.

    Returns the number of short-term (5-minute) rows scheduled for write.
    """
    phases = _active_timings.get()  # TASK-0010 patch 1; the disabled one outside a history run
    export_record = _active_export.get()  # TASK-0037; ``None`` unless this run is exported
    timed = phases.detail
    began = timings._clock() if timed else 0.0
    instance = get_recorder(hass)
    short_term_written = 0
    hourly_written = 0

    for statistic_id, info in per_sensor.items():
        unit = info["unit"]
        slot_values: list[tuple[datetime, float]] = info["slot_values"]
        # Rows already stored exactly as they would be written (TASK-0030); absent
        # unless the caller read the stored rows.
        unchanged_short: frozenset[datetime] = info.get("unchanged_short", frozenset())
        unchanged_hourly: frozenset[datetime] = info.get("unchanged_hourly", frozenset())
        # Slots from here on, and the hours that contain one, are left to the recorder
        # (TASK-0035); absent for the slot job's own writes, whose slots it has compiled.
        settled: datetime | None = info.get("settled_before")

        metadata = _build_statistic_metadata(statistic_id, unit)

        # ---- Short-term (5-minute) – ADR-003 requirement ----
        # state == mean here: there is exactly one effective reading per
        # 5-minute slot, so the "last/only value in the interval" that
        # `state` represents is the same number as the interval mean.
        short_term_slots = (
            [(ts, val) for ts, val in slot_values if ts >= short_term_cutoff]
            if short_term_cutoff is not None
            else slot_values
        )
        short_term_stats: list[StatisticData] = [
            {"start": ts, "mean": val, "state": val}
            for ts, val in short_term_slots
            if ts not in unchanged_short and (settled is None or ts < settled)
        ]
        if include_short_term and short_term_stats:
            instance.async_import_statistics(metadata, short_term_stats, StatisticsShortTerm)
            short_term_written += len(short_term_stats)
            if export_record is not None:
                export_record.note_written(statistic_id, unit, "5minute", short_term_stats)

        # ---- Long-term (hourly) – persists beyond the 10-day purge ----
        # `state` is the chronologically last 5-minute value within the
        # hour (the closest analogue to "raw state at end of period"),
        # distinct from `mean`, which averages all slots in that hour.
        # `slot_values` is iterated in ascending slot order (see `slots`
        # above), so the last-appended value per hour is the last one.
        # See the include_long_term docstring above for why this branch
        # must not run for a single-slot call.
        if not include_long_term:
            continue

        long_term_stats: list[StatisticData] = [
            {"start": hour_ts, "mean": mean, "state": state}
            for hour_ts, (mean, state) in _hourly_rows(slot_values, info.get("weights")).items()
            if hour_ts not in unchanged_hourly
            and (settled is None or hour_ts + timedelta(hours=1) <= settled)
        ]
        if long_term_stats:
            instance.async_import_statistics(metadata, long_term_stats, Statistics)
            hourly_written += len(long_term_stats)
            if export_record is not None:
                export_record.note_written(statistic_id, unit, "hour", long_term_stats)

    # All async_import_statistics calls above only *scheduled* tasks on the
    # recorder's queue – wait for the recorder thread to actually process
    # them before reporting a row count back to the caller.
    waited = timings._clock() if timed else 0.0
    phases.before_await()
    await instance.async_block_till_done()
    phases.after_await()
    if timed:
        phases.note_write(
            short_term_written, hourly_written, waited - began, timings._clock() - waited
        )

    return short_term_written
