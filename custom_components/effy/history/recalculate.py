"""Full, recent and hourly recalculation and the readiness probe."""

from __future__ import annotations
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any
from homeassistant.core import HomeAssistant
from ..sensor_utils import (
    SLOT_MINUTES,
    settled_before,
)
from ..calculation import (
    NoiseLevels,
)
from ..const import (
    CONF_MAX_HISTORY_DAYS,
    DEFAULT_MAX_HISTORY_DAYS,
    PV_SHARE_ENTITY_ID,
)
from ..debug_export import ExportRecord
from ..effy_exports import (
    EFFY_BATTERY_EFFICIENCY_ENTITY_ID,
    EFFY_CHARGE_EFFICIENCY_ENTITY_ID,
    EFFY_DISCHARGE_EFFICIENCY_ENTITY_ID,
    EFFY_STANDBY_POWER_ENTITY_ID,
)
from ..storage import Storage
from ..inputs import (
    all_input_ids,
)
from ..inputs import output_ids as configured_output_ids
from . import timings
from .timings import (
    _NO_TIMINGS,
    _PhaseTimings,
    _environment_summary,
)
from ..recorder_storage import (
    _storage_or_default,
)
from .writer import (
    _active_export,
    _count_hourly_left,
    _count_unchanged,
    _delta_series,
    _earliest_change,
    _mark_unchanged,
    _series_deltas,
    _write_and_forget,
)
from ..storage import StatRow
from .common import (
    ExportHook,
    RECENT_RECALC_WINDOW,
    _RecalcResult,
    _drop_open_slot,
    _last_slot_values,
    _stat_field_for,
)
from .compute import (
    _compute_effective_slots,
)

_LOGGER = logging.getLogger(__package__)  # one logger name for the whole of ``history``


def _cache_counters(storage: Storage) -> tuple[int, int] | None:
    """``(hits, misses)`` of a storage that counts them (the cache), else ``None``."""
    counters = getattr(storage, "counters", None)
    if counters is None:
        return None
    reads = counters()
    return int(reads["hits"]), int(reads["misses"])


def _note_cache_reads(
    phases: _PhaseTimings, storage: Storage, before: tuple[int, int] | None
) -> None:
    after = _cache_counters(storage)
    if before is not None and after is not None:
        phases.note_cache(after[0] - before[0], after[1] - before[1])


async def async_recalculate_history(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    energy_reading_cache: dict[str, tuple[datetime, str]] | None = None,
    storage: Storage | None = None,
    export: ExportHook | None = None,
    delta_skip: frozenset[str] = frozenset(),
    noise: Mapping[str, NoiseLevels] | None = None,
) -> _RecalcResult:
    """
    Recalculate and overwrite effy statistics for up to max_history_days.

    Existing statistics for the same statistic_id + timestamp are
    overwritten, not appended to — see ADR-004 for why this is intentional
    (stale rows from a previous sensor configuration must not survive a
    recalculation).

    Energy-family sensors' per-slot values are computed via the
    trapezoidal rule (ADR-012, calculation.trapezoidal_slot_contributions)
    applied to raw state history, replacing ADR-009's neighbor-steal
    smoothing. A genuinely idle stretch (the counter simply didn't move,
    online or not) now gets explicit 0 entries rather than none at all
    (ADR-013) — this is where that shows up most: a full recalc walks the
    entire max_history_days window, so any long-idle period within it (an
    empty battery's 0 discharge, several zero-import days, …) gets fully
    zero-filled here, not just the last 15 minutes of it. Also writes the
    raw, pre-loss-distribution derived-power statistic (effy_*_power) for
    every energy-family sensor, input and output alike (ADR-012) — new in
    addition to the existing "effective" (post-waterfall, input-only)
    statistic. Power-family *input* sensors additionally get
    gap-interpolated values (calculation.interpolate_slot_gaps) merged
    into distribute_loss's own input and written out as a third
    effy_*_smoothed statistic.

    Writes both short-term (5-minute) and long-term (hourly) statistics for
    all three series — see ADR-011 for why the hourly aggregate specifically
    requires a full multi-slot range like this one, and must not be
    written from the slot-timer-driven recent recalculation.

    Returns (short_term_rows_written, recalculated_from, touched_entity_ids,
    last_values, deltas); ``deltas`` is the PV delta of every PV input (see
    ``_series_deltas``), or ``None`` if the stored rows could not be read.
    A full recalc recomputes every slot in [start, end) but, since TASK-0030
    (ADR-024), writes only the rows that are new or differ from what is
    stored. recalculated_from is the earliest slot whose row was written (a
    changed hourly row counts from the first slot of its hour), or None if
    nothing was — ADR-012 Amendment 2026-10-25, and the "recalculated from"
    sensor. If the stored rows cannot be read, every row is written (warning).
    touched_entity_ids is every effy_* entity_id that was computed this run,
    across all three series, changed row or not — callers (button.py)
    push it, together with last_values, through
    EffyCoordinator.notify_updated() so those entities' dashboard cards
    see a state_changed event and refetch. last_values maps each touched
    entity_id to the ``(value, unit)`` of the *last* (most recent) slot
    written for it this run (``_last_slot_values``, ADR-016) — pushed as
    that entity's live state so a dashboard shows a real number instead
    of "unknown" between recalculations, even though the live path itself
    stays disabled; see ADR-016 (the open slot is never written, so this is
    the last completed slot's value). See the module WARNING docstring above
    for how (and why) this writes to internal recorder tables instead of
    using the public statistics import API.

    ``energy_reading_cache``, if given, is EffyCoordinator's volatile
    last-known-valid-reading cache (ADR-015) — passed straight through to
    _compute_effective_slots so an offline-anchor lookback that would
    otherwise hit the recorder can often be answered from memory instead.
    Safe to omit (defaults to None, meaning always query the recorder
    when a lookback is actually needed) — callers without access to a
    coordinator (e.g. tests) don't need to provide one.

    ``export``, if given, is the debug export (TASK-0037): once the run has written, it
    is called with a record of what the cache does not hold (what the run took for "now",
    the reading cache it started with, the rows the writer scheduled) and writes the
    file. Its time and its outcome are part of the timing record; its failure is logged
    and never changes the result of the run.

    ``noise`` is the noise levels per PV input (ADR-030 decision 8); see
    ``_compute_effective_slots``. They count only with the noise switch of ``entry_options`` on.
    """
    phases = _PhaseTimings("history", logging.INFO, parse_probe=True)
    storage = _storage_or_default(hass, storage, phases)
    storage.set_timing(phases)  # the recorder reads of this run, and only this run, are timed
    record = ExportRecord() if export is not None else None
    token = _active_export.set(record)
    try:
        return await _recalculate_history(
            hass,
            entry_options,
            energy_reading_cache,
            storage,
            phases,
            export,
            record,
            delta_skip,
            noise,
        )
    finally:
        _active_export.reset(token)
        storage.set_timing(_NO_TIMINGS)


async def _run_export(export: ExportHook, record: ExportRecord, phases: _PhaseTimings) -> None:
    """Call the export hook; whatever it does, the recalculation's result is unchanged."""
    began = timings._clock()
    phases.enter(None)
    try:
        outcome = await export(record)
    except Exception as err:  # never fails the recalculation (ADR-000 §8)
        _LOGGER.warning(
            "Effy: the debug export failed (%s: %s); the recalculation is not affected",
            type(err).__name__,
            err,
        )
        phases.note_export(timings._clock() - began, None, f"{type(err).__name__}: {err}")
        return
    if outcome is not None:
        phases.note_export(timings._clock() - began, outcome)


async def _recalculate_history(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    energy_reading_cache: dict[str, tuple[datetime, str]] | None,
    storage: Storage,
    phases: _PhaseTimings,
    export: ExportHook | None = None,
    record: ExportRecord | None = None,
    delta_skip: frozenset[str] = frozenset(),
    noise: Mapping[str, NoiseLevels] | None = None,
) -> _RecalcResult:
    max_days: int = entry_options.get(CONF_MAX_HISTORY_DAYS, DEFAULT_MAX_HISTORY_DAYS)
    phases.detail_on(_environment_summary(hass, max_days))
    end = datetime.now(tz=timezone.utc)
    start = end - timedelta(days=max_days)
    if record is not None:
        record.ran_at, record.window_start = end, start
        record.note_reading_cache(energy_reading_cache)
    cache_before = _cache_counters(storage)
    short_term_retention_days = storage.retention_days()
    short_term_cutoff = end - timedelta(days=short_term_retention_days)

    per_sensor, per_sensor_power, per_sensor_smoothed = await _compute_effective_slots(
        hass,
        entry_options,
        start,
        end,
        energy_reading_cache=energy_reading_cache,
        phases=phases,
        storage=storage,
        noise=noise,
    )
    # No statistic for the open slot (ADR-016 Amendment 2026-10-16): the
    # recorder inserts that row itself; the live push below is then the last
    # completed slot's value, not a ~0 sliver.
    per_sensor = _drop_open_slot(per_sensor, end)
    per_sensor_power = _drop_open_slot(per_sensor_power, end)
    per_sensor_smoothed = _drop_open_slot(per_sensor_smoothed, end)
    if not per_sensor and not per_sensor_power and not per_sensor_smoothed:
        _LOGGER.warning("Effy history recalc: no statistics found in the requested period.")
        phases.finish(0)
        return 0, None, set(), {}, {}

    # Nothing Effy inserts first (TASK-0035, ADR-020 Amendment): the rows of a slot the
    # recorder has not surely compiled, and the hourly row of an hour it has not surely
    # rolled up, are left to the slot job, which updates them after the recorder's
    # compile. Every slot is still computed, so the live push below is unchanged.
    settled = settled_before(end)
    all_series = (per_sensor, per_sensor_power, per_sensor_smoothed)
    for series in all_series:
        for info in series.values():
            info["settled_before"] = settled
    hourly_left = _count_hourly_left(all_series, settled)

    # Read what is stored and mark the rows that are already right (ADR-024); the
    # writer skips them. The reads are recorder jobs, so they count as fetch.
    stored_values_read = await _mark_unchanged(
        hass,
        all_series,
        short_term_cutoff=short_term_cutoff,
        include_long_term=True,
        phases=phases,
        storage=storage,
        delta_series=_delta_series(entry_options, delta_skip),
    )

    short_term_written = 0
    phases.enter("write")
    if per_sensor:
        with phases.write_call("effective"):
            short_term_written += await _write_and_forget(
                hass,
                storage,
                per_sensor,
                short_term_cutoff=short_term_cutoff,
                include_long_term=True,
            )
    if per_sensor_power:
        with phases.write_call("derived power"):
            short_term_written += await _write_and_forget(
                hass,
                storage,
                per_sensor_power,
                short_term_cutoff=short_term_cutoff,
                include_long_term=True,
            )
    if per_sensor_smoothed:
        with phases.write_call("smoothed"):
            short_term_written += await _write_and_forget(
                hass,
                storage,
                per_sensor_smoothed,
                short_term_cutoff=short_term_cutoff,
                include_long_term=True,
            )
    phases.enter(None)

    touched_entity_ids: set[str] = (
        set(per_sensor) | set(per_sensor_power) | set(per_sensor_smoothed)
    )
    last_values = _last_slot_values(per_sensor, per_sensor_power, per_sensor_smoothed)

    changes = [
        _earliest_change(series, short_term_cutoff=short_term_cutoff, include_long_term=True)
        for series in (per_sensor, per_sensor_power, per_sensor_smoothed)
    ]
    earliest = min((ts for ts in changes if ts is not None), default=None)
    unchanged = _count_unchanged((per_sensor, per_sensor_power, per_sensor_smoothed))

    _LOGGER.debug(
        "Effy: history recalculation wrote %d short-term slots (%d already up to date) "
        "across %d effective + %d derived-power + %d smoothed sensors, earliest change %s",
        short_term_written,
        unchanged,
        len(per_sensor),
        len(per_sensor_power),
        len(per_sensor_smoothed),
        earliest,
    )
    phases.note_unchanged(unchanged)
    phases.note_hourly_left(hourly_left)
    _note_cache_reads(phases, storage, cache_before)
    if export is not None and record is not None:
        record.result = {
            "rows_written": short_term_written,
            "recalculated_from": earliest.astimezone(timezone.utc).isoformat()
            if earliest is not None
            else None,
        }
        await _run_export(export, record, phases)
    phases.finish(short_term_written)
    deltas = _series_deltas(
        per_sensor,
        entry_options,
        delta_skip,
        short_term_cutoff=short_term_cutoff,
        values_read=stored_values_read,
    )
    return short_term_written, earliest, touched_entity_ids, last_values, deltas


async def async_recalculate_recent(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    now: datetime,
    energy_reading_cache: dict[str, tuple[datetime, str]] | None = None,
    trigger_since: datetime | None = None,
    storage: Storage | None = None,
    delta_skip: frozenset[str] = frozenset(),
    noise: Mapping[str, NoiseLevels] | None = None,
) -> _RecalcResult:
    """
    Recalculate and write effy statistics for whatever recent slots need it.

    Intended to be called shortly after a slot closes (EffyCoordinator's
    slot timer, ADR-011). Unlike the original fixed single-slot design,
    the exact range recomputed is dynamic (ADR-012, ADR-014 Amendment
    2026-10-05): an idle cycle rewrites every slot within
    RECENT_RECALC_WINDOW of ``now`` for *any* sensor, but a trapezoidal-
    redistributed energy jump can touch many more slots than that — up to
    24 for a normal (120-minute-capped, ADR-014) jump, more for an
    offline-recovery jump — so when a real counter jump arrived inside
    RECENT_RECALC_WINDOW, the range is extended back (for all sensors and
    all three series at once) to where that jump's own distribution window
    starts, bounded by RECENT_REWRITE_MAX_LOOKBACK. That keeps the
    slot-timer output equal to what a full history recalc would write —
    including conserving the jump's energy — instead of leaving the older
    part of the jump's window at stale 0s until the next full recalc.
    RECENT_RECALC_WINDOW itself stays small and decoupled from
    TRAPEZOID_MAX_MINUTES (just enough to cover a missed timer tick or
    two — see its own comment for why it doesn't grow with the cap), so
    idle cycles cost what they always did. A sensor that comes back online
    from a genuinely long offline gap is handled via
    _compute_effective_slots' staged _fetch_last_valid_state_before
    lookback (30 min → 1 day → the full configured max_history_days,
    ADR-014) plus the extension above (up to RECENT_REWRITE_MAX_LOOKBACK);
    a gap older than that, or HA itself being down for that long, is still
    corrected by the next full history recalc.

    Deliberately writes ONLY the short-term (5-minute) statistic, never the
    long-term (hourly) one, for the "effective", "derived power", and
    "smoothed" series alike — see ADR-011 Decision 2 (unchanged by
    ADR-012 or the gap-interpolation feature).

    Returns (short_term_rows_written, recalculated_from, touched_entity_ids,
    last_values, deltas); ``deltas`` as in ``async_recalculate_history``.
    recalculated_from is the earliest slot whose stored row this run wrote
    across all three series, or None if nothing was written (every row
    already equalled what is stored, TASK-0031, ADR-024) — see ADR-012
    Amendment 2026-10-25 for how this feeds the "recalculated from" sensor.
    A counter jump extends the range that is recomputed (up to ~2 hours back
    for a normal jump, further for an offline-recovery jump, bounded by
    RECENT_REWRITE_MAX_LOOKBACK, ADR-014 Amendment), but only the rows that
    differ are written, and only they move this value.
    touched_entity_ids is every effy_* entity_id that was computed this run,
    changed row or not, so every live state is pushed (ADR-016) — the caller
    (EffyCoordinator's slot timer) pushes it, together with last_values,
    through notify_updated() so those entities' dashboard cards see a
    state_changed event and refetch. last_values maps each touched
    entity_id to the ``(value, unit)`` of the last (most recent) slot
    written for it this run (``_last_slot_values``) — pushed as that
    entity's live state instead of "unknown" (ADR-016, revisiting ADR-011
    Decision 4: still no backdating into the closed slot itself, just an
    ordinary *live* state update timestamped "now", additive to the
    statistics write, exactly as ADR-011 anticipated).

    ``trigger_since`` (ADR-014 Amendment 2026-10-06) is how far back a jump
    may have arrived without any cycle having applied it yet — see
    ``recent_trigger_since``, which EffyCoordinator uses to derive it from
    the end time of the last completed cycle (one-off catch-up window of
    RECENT_REWRITE_MAX_LOOKBACK on the first cycle of a session). It widens
    the window in which a jump triggers the extension, so a jump that
    arrived while the timer was not running (HA restart, suspended host)
    is no longer left half-written. ``None`` (the default) keeps the
    pre-amendment trigger window of exactly RECENT_RECALC_WINDOW.

    The slot that contains ``now`` is still open — only seconds of data
    stand behind it. **No statistic is written for it** in any series
    (``calculation.drop_open_slot``, ADR-016 Amendment 2026-10-16, TASK-0007a;
    supersedes the provisional value of the 2026-10-06 amendment): the
    recorder inserts that row itself when the slot ends, and Effy updates it
    in the next cycle. ADR-016's live push (the last slot written) therefore
    carries the last *completed* slot's value, as the provisional value did.
    The full history recalc does the same.

    ``energy_reading_cache``, if given, is EffyCoordinator's volatile
    last-known-valid-reading cache (ADR-015) — passed straight through to
    _compute_effective_slots so a sensor whose last valid reading was
    already seen in some earlier cycle this session can have its
    offline-anchor lookback (when one is even needed — see
    _compute_effective_slots' docstring) answered from memory, without a
    single recorder query. Safe to omit (defaults to None); the slot timer
    always provides one in practice.

    ``noise`` is the noise levels per PV input (ADR-030 decision 8); see
    ``_compute_effective_slots``. A slot computed with the switch on is written noise-deducted.
    """
    phases = _PhaseTimings("recent", logging.DEBUG)
    storage = _storage_or_default(hass, storage, phases)
    storage.set_timing(phases)
    try:
        return await _recalculate_recent(
            hass,
            entry_options,
            now,
            energy_reading_cache,
            trigger_since,
            storage,
            phases,
            delta_skip,
            noise,
        )
    finally:
        storage.set_timing(_NO_TIMINGS)


async def _recalculate_recent(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    now: datetime,
    energy_reading_cache: dict[str, tuple[datetime, str]] | None,
    trigger_since: datetime | None,
    storage: Storage,
    phases: _PhaseTimings,
    delta_skip: frozenset[str] = frozenset(),
    noise: Mapping[str, NoiseLevels] | None = None,
) -> _RecalcResult:
    start = now - RECENT_RECALC_WINDOW
    per_sensor, per_sensor_power, per_sensor_smoothed = await _compute_effective_slots(
        hass,
        entry_options,
        start,
        now,
        energy_reading_cache=energy_reading_cache,
        extend_for_jumps=True,
        trigger_since=trigger_since,
        phases=phases,
        storage=storage,
        noise=noise,
    )
    # No statistic for the open slot (ADR-016 Amendment 2026-10-16): the
    # recorder inserts that row itself, Effy only updates it afterwards.
    per_sensor = _drop_open_slot(per_sensor, now)
    per_sensor_power = _drop_open_slot(per_sensor_power, now)
    per_sensor_smoothed = _drop_open_slot(per_sensor_smoothed, now)
    if not per_sensor and not per_sensor_power and not per_sensor_smoothed:
        _LOGGER.debug(
            "Effy recent recalc: nothing to recompute in the %s before %s",
            RECENT_RECALC_WINDOW,
            now,
        )
        phases.finish(0)
        return 0, None, set(), {}, {}

    # Read what is stored and mark the rows that are already right (ADR-024); the
    # writer skips them. ``touched``/``last_values`` below stay "every entity computed":
    # the live states of ADR-016 go out for all of them, changed row or not.
    all_series = (per_sensor, per_sensor_power, per_sensor_smoothed)
    stored_values_read = await _mark_unchanged(
        hass,
        all_series,
        short_term_cutoff=None,
        include_long_term=False,
        phases=phases,
        storage=storage,
        delta_series=_delta_series(entry_options, delta_skip),
    )

    written = 0
    for series in all_series:
        if not series:
            continue
        phases.enter("write")
        written += await _write_and_forget(hass, storage, series, include_long_term=False)
        phases.enter(None)
    earliest = min(
        (
            ts
            for ts in (
                _earliest_change(series, short_term_cutoff=None, include_long_term=False)
                for series in all_series
            )
            if ts is not None
        ),
        default=None,
    )
    unchanged = _count_unchanged(all_series)

    touched_entity_ids: set[str] = (
        set(per_sensor) | set(per_sensor_power) | set(per_sensor_smoothed)
    )
    last_values = _last_slot_values(per_sensor, per_sensor_power, per_sensor_smoothed)

    _LOGGER.debug(
        "Effy: recent recalculation wrote %d short-term rows (%d already up to date) across "
        "%d effective + %d derived-power + %d smoothed sensors, earliest changed slot %s",
        written,
        unchanged,
        len(per_sensor),
        len(per_sensor_power),
        len(per_sensor_smoothed),
        earliest,
    )
    phases.note_unchanged(unchanged)
    phases.finish(written)
    deltas = _series_deltas(
        per_sensor,
        entry_options,
        delta_skip,
        short_term_cutoff=None,
        values_read=stored_values_read,
    )
    return written, earliest, touched_entity_ids, last_values, deltas


async def async_rewrite_hourly(
    hass: HomeAssistant,
    units: dict[str, str],
    hour_start: datetime,
    storage: Storage | None = None,
    entry_options: dict[str, Any] | None = None,
    noise: Mapping[str, NoiseLevels] | None = None,
) -> int:
    """Rewrite one hour's long-term statistic from its 12 short-term rows (TASK-0007a).

    The recorder rolls an hour up in the same compile that inserts the hour's
    last slot, before the 5-minute event fires, so that slot enters the roll-up
    with the recorder's native value and Effy's update of it comes too late
    (ADR-011 Amendment 2026-10-16). The slot job calls this once, after its
    recent recalculation (so the just-updated last slot is included), when the
    last completed slot is the last of its hour.

    ``units`` maps every statistic_id to rewrite to its unit (the recent
    recalculation's ``last_values`` carry both). Reads the short-term ``mean``
    rows in ``[hour_start, hour_start + 1 hour)`` in one call and writes the
    hourly rows with the same writer, and so the same mean/state semantics, as
    the full history recalculation (``include_short_term=False``). A statistic
    without any row in the hour is skipped. Returns the number of statistics
    rewritten.

    The PV share (``PV_SHARE_ENTITY_ID``, TASK-0046) is the exception: its hourly row is
    energy-weighted and the stored 5-minute shares cannot give the weights back, so its hour
    is recomputed over the whole hour with ``_compute_effective_slots``, the code of the full
    recalculation, from ``entry_options``. Without them the share is left out (its hour is
    corrected by the next history recalculation) rather than written as the mean of its slots.
    ``noise`` (ADR-030 decision 8) is what ``_compute_effective_slots`` takes, so that the hour
    follows the same noise-deducted values as the slots.

    Exceptions propagate; the caller logs them and does not retry — the next history
    recalculation corrects the hour.
    """
    statistic_ids = sorted(sid for sid in units if sid != PV_SHARE_ENTITY_ID)
    share_wanted = PV_SHARE_ENTITY_ID in units and entry_options is not None
    if not statistic_ids and not share_wanted:
        return 0
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    hour_end = hour_start + timedelta(hours=1)
    rows: dict[str, list[StatRow]] = (
        await storage.statistics(statistic_ids, hour_start, hour_end) if statistic_ids else {}
    )
    series: dict[str, dict[str, Any]] = {}
    for statistic_id in statistic_ids:
        slot_values = sorted(
            (row["start"], float(row["mean"]))
            for row in rows.get(statistic_id, [])
            if row.get("mean") is not None
        )
        if slot_values:
            series[statistic_id] = {"unit": units[statistic_id], "slot_values": slot_values}
    if share_wanted and entry_options is not None:
        per_sensor, _power, _smoothed = await _compute_effective_slots(
            hass, entry_options, hour_start, hour_end, storage=storage, noise=noise
        )
        if PV_SHARE_ENTITY_ID in per_sensor:
            series[PV_SHARE_ENTITY_ID] = per_sensor[PV_SHARE_ENTITY_ID]
    if not series:
        return 0
    # An hourly row that is already what the writer would write is not written again.
    await _mark_unchanged(
        hass,
        (series,),
        short_term_cutoff=None,
        include_long_term=True,
        include_short_term=False,
        phases=_NO_TIMINGS,
        storage=storage,
    )
    await _write_and_forget(hass, storage, series, include_long_term=True, include_short_term=False)
    return len(series)


async def async_probe_last_slot_ready(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    now: datetime,
    storage: Storage | None = None,
) -> bool:
    """Whether the recorder has compiled the last completed slot (TASK-0006).

    The slot job's probe. The recorder fires its 5-minute statistics event from
    *inside* the compile, before the session commits, so right after the event
    the last completed slot's power-family ``mean`` may not be readable yet.
    Returns ``False`` only while some power-family sensor (input or output) is
    demonstrably still being compiled: the slot *before* the last completed one
    has a ``mean`` and the last completed one has none. A sensor with no data
    at all, or that had no value in the slot before, is not pending — so it
    never delays the job. Energy-family sensors are not probed: their values
    come from raw states (ADR-012/013), not from the compiled slot.

    One two-slot ``statistics_during_period`` read for all power-family
    sensors; nothing is read when there are none.
    """
    input_ids: list[str] = all_input_ids(entry_options)
    output_ids: list[str] = configured_output_ids(entry_options)
    all_ids: list[str] = input_ids + output_ids
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    stats_units: dict[str, str] = await storage.statistics_units(all_ids)
    power_ids = [
        eid
        for eid in all_ids
        if _stat_field_for(storage.state_class(eid), stats_units.get(eid) or storage.unit(eid))
        == "mean"
    ]
    if not power_ids:
        return True

    slot_seconds = SLOT_MINUTES * 60
    epoch = now.timestamp()
    last = datetime.fromtimestamp(epoch - (epoch % slot_seconds) - slot_seconds, tz=timezone.utc)
    previous = last - timedelta(seconds=slot_seconds)
    end = last + timedelta(seconds=slot_seconds)
    rows: dict[str, list[StatRow]] = await storage.statistics(power_ids, previous, end)
    for eid in power_ids:
        means = {row["start"]: row.get("mean") for row in rows.get(eid, [])}
        if means.get(previous) is not None and means.get(last) is None:
            return False
    return True


RECOVERABLE_ENTITY_IDS = {
    "standby": EFFY_STANDBY_POWER_ENTITY_ID,
    "charging": EFFY_CHARGE_EFFICIENCY_ENTITY_ID,
    "discharging": EFFY_DISCHARGE_EFFICIENCY_ENTITY_ID,
    "battery": EFFY_BATTERY_EFFICIENCY_ENTITY_ID,
}


async def async_read_last_recorded_means(
    hass: HomeAssistant,
    now: datetime,
    storage: Storage | None = None,
) -> dict[str, float]:
    """The last recorded 5-minute ``mean`` of each of Effy's estimate sensors, by role
    (``standby``, ``charging``, ``discharging``, ``battery``).

    The sensors are recorded (ADR-020), so the recorder still holds the value that a lost
    restore state or an empty rebuild took from the sensor itself. Reads the recorder's
    retention window; a sensor without a row is absent.
    """
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    start = now - timedelta(days=storage.retention_days())
    rows = await storage.statistics(list(RECOVERABLE_ENTITY_IDS.values()), start, now)
    last: dict[str, float] = {}
    for role, entity_id in RECOVERABLE_ENTITY_IDS.items():
        means = [r for r in rows.get(entity_id, []) if r.get("mean") is not None]
        if means:
            last[role] = float(max(means, key=lambda r: r["start"])["mean"])
    return last
