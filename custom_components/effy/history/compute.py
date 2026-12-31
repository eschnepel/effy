"""Effective slots and the additional and household series."""

from __future__ import annotations
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from homeassistant.components.recorder import get_instance as get_recorder
from homeassistant.core import HomeAssistant
from ..sensor_utils import (
    SLOT_MINUTES,
    effective_unit_for,
)
from ..calculation import (
    NoiseLevels,
    SensorReading,
    TRAPEZOID_MAX_MINUTES,
    _parse_energy_state,
    distribute_loss,
    effective_in_original_unit,
    household_consumption,
    interpolate_slot_gaps,
    noise_deducted,
    pv_share,
    recent_rewrite_start,
    recent_trigger_from,
    split_eps_readings,
    trapezoidal_jump_windows,
    trapezoidal_slot_contributions,
)
from ..const import (
    CONF_MAX_HISTORY_DAYS,
    DEFAULT_MAX_HISTORY_DAYS,
    HOUSEHOLD_CONSUMPTION_ENTITY_ID,
    PV_SHARE_ENTITY_ID,
    PV_SUM_ENTITY_ID,
)
from ..storage import Storage
from ..inputs import (
    all_input_ids,
    eps_id,
    grid_export_id,
    grid_import_id,
    household_export_id,
    household_import_id,
    household_import_is_signed,
    pv_input_ids,
    series_only_ids,
)
from ..inputs import output_ids as configured_output_ids
from .ids import (
    _effy_entity_id,
    _effy_power_entity_id,
    _effy_smoothed_entity_id,
)
from .timings import (
    _NO_TIMINGS,
    _PhaseTimings,
)
from ..recorder_storage import (
    _storage_or_default,
)
from ..storage import StatRow
from .common import (
    RECENT_REWRITE_MAX_LOOKBACK,
    _levels_to_deduct,
    _readings_for_slot,
    _stat_field_for,
)

_LOGGER = logging.getLogger(__package__)  # one logger name for the whole of ``history``

# Small, fixed extra lookback before any requested [start, end) range, so a
# transition whose *end* falls right at the start of the range still has
# its *start* visible to trapezoidal_slot_contributions — without this,
# the first few slots in any range could silently under-count. Tied to
# TRAPEZOID_MAX_MINUTES (ADR-014 raised that to 120 minutes) since that's
# exactly how far back a normal, non-offline transition's own window can
# now legitimately reach — this margin is what lets that transition's
# *start* stay visible even when it falls before whatever range a caller
# below is recomputing. This is NOT what makes offline-gap detection work
# across an arbitrarily long outage — that's _fetch_last_valid_state_before's
# job (ADR-013/014) — offline gaps are handled separately, regardless of
# this margin's size. A single bounded per-entity range read (not the
# unbounded, descending search _fetch_last_valid_state_before does) --
# ~2 hours of raw history for one entity is a cheap, indexed query, not
# the kind of cost that caused ADR-014's bootstrap-timeout incident. Not
# verified against a real HA instance — see the module WARNING docstring's
# general caveat on this file's internal-API-adjacent code.
_RAW_HISTORY_BOUNDARY_MARGIN = timedelta(minutes=TRAPEZOID_MAX_MINUTES + 5)


async def _fetch_energy_raw_with_anchor(
    hass: HomeAssistant,
    recorder: Any,
    eid: str,
    raw_history_start: datetime,
    end: datetime,
    max_history_days: int,
    energy_reading_cache: dict[str, tuple[datetime, str]] | None,
    phases: _PhaseTimings = _NO_TIMINGS,
    storage: Storage | None = None,
) -> list[tuple[datetime, str]]:
    """Raw state history for one energy-family sensor over
    [raw_history_start, end], with the offline-anchor lookback applied and
    the ADR-015 last-valid-reading cache kept warm.

    Extracted from _compute_effective_slots so the slot-timer path's
    first (base-window) fetch and its jump-extended second fetch share
    exactly one implementation of the anchor logic (ADR-014 Amendment
    2026-10-05) — an offline-recovery jump's pre-outage reading must be
    visible in *both*.
    """
    storage = _storage_or_default(hass, storage, phases)
    raw_states: list[tuple[datetime, str]] = await storage.raw_states(eid, raw_history_start, end)
    # RECENT_RECALC_WINDOW is deliberately small (ADR-013) — if the
    # sensor was already offline when this window's own fetch starts,
    # the window contains no valid baseline to redistribute the
    # eventual return-to-online jump against. Detected cheaply: the
    # chronologically-first fetched entry is itself invalid.
    #
    # Only worth searching for an anchor if this window also contains
    # an actual *recovery* — at least one valid reading somewhere in
    # it. If the sensor is invalid for the *entire* window (still
    # offline throughout, e.g. a battery empty all night with an
    # integration that reports its discharge sensor as
    # unavailable/unknown rather than 0), an anchor wouldn't be used
    # for anything anyway: trapezoidal_slot_contributions only forms a
    # transition once a valid reading follows the invalid stretch, and
    # only adds the synthetic now-continuation when the sensor is
    # *currently* valid (ADR-013) — neither applies here, so finding
    # the anchor would be wasted work, repeated on every single cycle
    # for as long as the outage lasts (amends ADR-014 Decision 3).
    # Skipping it here means: no search at all while nothing has
    # changed, and exactly one search on the cycle a real reading
    # finally arrives.
    first_is_invalid = raw_states and _parse_energy_state(raw_states[0][1]) is None
    has_recovery_in_window = any(_parse_energy_state(state) is not None for _, state in raw_states)
    if first_is_invalid and has_recovery_in_window:
        # Check the volatile last-known-valid-reading cache (ADR-015)
        # before touching the recorder at all — if some earlier cycle
        # this session already saw this entity in a valid state, that
        # cached (timestamp, state) *is* the answer
        # _fetch_last_valid_state_before would otherwise have to query
        # the recorder for, at zero cost. Only genuinely falls back to
        # the recorder for a sensor whose outage predates this
        # coordinator's own runtime (e.g. right after a Home Assistant
        # restart, before any cycle has had a chance to observe it).
        cached = (energy_reading_cache or {}).get(eid)
        anchor = (
            cached
            if cached is not None and cached[0] < raw_history_start
            else await storage.last_valid_state_before(eid, raw_history_start, max_history_days)
        )
        if anchor is not None:
            raw_states = [anchor, *raw_states]

    # Keep the cache warm regardless of whether it was used above:
    # remember the most recent *valid* reading seen this cycle (which
    # may be the just-fetched anchor itself, if raw_states was
    # entirely invalid otherwise), so a *future* outage for this same
    # entity can skip the recorder query entirely too.
    if energy_reading_cache is not None:
        latest_valid: tuple[datetime, str] | None = None
        with phases.stage("cache pass", eid, items=len(raw_states)):
            for ts, state in raw_states:
                if _parse_energy_state(state) is not None:
                    latest_valid = (ts, state)
        if latest_valid is not None:
            cached = energy_reading_cache.get(eid)
            if cached is None or latest_valid[0] > cached[0]:
                energy_reading_cache[eid] = latest_valid
    return raw_states


def _derived_rate_unit(unit: str) -> str:
    """The unit of a derived series: W or kW for a Wh or kWh counter, ``<unit>/h`` otherwise."""
    return effective_unit_for(unit) if unit in ("Wh", "kWh") else f"{unit}/h"


def _additional_series(
    extra_ids: list[str],
    energy_ids: list[str],
    indexed: dict[str, dict[datetime, StatRow]],
    state_classes: dict[str, str | None],
    units: dict[str, str],
    smoothed_series: dict[str, dict[datetime, float]],
    start: datetime,
    end: datetime,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """The series of the additional sensors (ADR-028): ``(derived power, smoothed)``.

    An energy-family sensor gets the derived power series an energy-family input gets: the
    trapezoidal redistribution already in ``indexed`` (with the explicit zeros of an idle
    counter, ADR-013) turned into a power the way ``_readings_for_slot`` does for the waterfall.
    A power-family sensor gets the gap-interpolated series in ``smoothed_series``. Neither is
    handed to the waterfall: the caller keeps these sensors out of its slot loop, so no
    effective, loss or share value depends on them.
    """
    energy = set(energy_ids)
    power_results: dict[str, list[tuple[datetime, float]]] = {
        eid: [] for eid in extra_ids if eid in energy
    }
    for slot in sorted({slot for eid in power_results for slot in indexed.get(eid, {})}):
        for reading in _readings_for_slot(
            slot, SLOT_MINUTES, list(power_results), indexed, state_classes, units
        ):
            value = reading.raw_value
            if units[reading.entity_id] not in ("Wh", "kWh"):
                # a counter in any other unit (an additional sensor accepts any): the step of
                # the slot as a rate per hour, like the Wh to W conversion
                value *= 60.0 / SLOT_MINUTES
            power_results[reading.entity_id].append((slot, value))
    per_sensor_power: dict[str, dict[str, Any]] = {
        _effy_power_entity_id(eid): {
            "unit": _derived_rate_unit(units[eid]),
            "slot_values": slot_values,
        }
        for eid, slot_values in power_results.items()
        if slot_values
    }
    per_sensor_smoothed: dict[str, dict[str, Any]] = {}
    for eid in extra_ids:
        slot_values = sorted(
            (ts, val) for ts, val in smoothed_series.get(eid, {}).items() if start <= ts < end
        )
        if slot_values:
            per_sensor_smoothed[_effy_smoothed_entity_id(eid)] = {
                "unit": units[eid],
                "slot_values": slot_values,
            }
    return per_sensor_power, per_sensor_smoothed


def _household_consumption_series(
    entry_options: dict[str, Any],
    indexed: dict[str, dict[datetime, StatRow]],
    state_classes: dict[str, str | None],
    units: dict[str, str],
    energy_ids: list[str],
    start: datetime,
    end: datetime,
    system_terms: dict[datetime, tuple[list[SensorReading], list[SensorReading]]],
) -> list[tuple[datetime, float]]:
    """The household consumption series, per slot in W (ADR-029 decision 3, TASK-0049).

    One row for every slot in ``[start, end)`` in which the household import sensor has a value
    (a counter's idle slots have an explicit 0, a power sensor's gap of up to two slots is
    bridged, a longer one stays a gap): such a slot may be one that no other sensor has, so
    the slots here are the household import's own, not the waterfall's. The other terms are
    the readings before the loss that the slot loop kept in ``system_terms`` (the system's
    grid export counter and the EPS output half, the system's grid import counter); a slot the
    loop did not visit has none, and a term that is missing counts as 0. ``[]`` without a
    household import. The formula and the units are ``calculation.household_consumption``.
    """
    import_id = household_import_id(entry_options)
    if import_id is None:
        return []
    export_id = household_export_id(entry_options)
    # a counter is never read with a sign: its negative step would be no export (ADR-029)
    signed = household_import_is_signed(entry_options) and import_id not in energy_ids
    series: list[tuple[datetime, float]] = []
    for slot in sorted(ts for ts in indexed.get(import_id, {}) if start <= ts < end):
        import_readings = _readings_for_slot(
            slot, SLOT_MINUTES, [import_id], indexed, state_classes, units
        )
        export_readings = (
            _readings_for_slot(slot, SLOT_MINUTES, [export_id], indexed, state_classes, units)
            if export_id is not None
            else []
        )
        system_exports, system_imports = system_terms.get(slot, ([], []))
        value = household_consumption(
            import_readings[0] if import_readings else None,
            export_readings[0] if export_readings else None,
            system_exports,
            system_imports,
            signed_import=signed,
        )
        if value is not None:
            series.append((slot, value))
    return series


async def _compute_effective_slots(
    hass: HomeAssistant,
    entry_options: dict[str, Any],
    start: datetime,
    end: datetime,
    energy_reading_cache: dict[str, tuple[datetime, str]] | None = None,
    extend_for_jumps: bool = False,
    trigger_since: datetime | None = None,
    phases: _PhaseTimings = _NO_TIMINGS,
    storage: Storage | None = None,
    noise: Mapping[str, NoiseLevels] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Core computation shared by async_recalculate_history and async_recalculate_recent.

    ``extend_for_jumps`` is the slot-timer path's switch (ADR-014 Amendment
    2026-10-05): ``[start, end)`` is then only the *base* window
    (``end - start`` == RECENT_RECALC_WINDOW), and if any energy-family
    sensor saw a real counter jump inside it, the range is moved back —
    for *all* sensors and all three series at once, never per sensor,
    because distribute_loss needs every sensor's reading for a slot — to
    where that jump's own distribution window starts
    (``calculation.recent_rewrite_start``, bounded by
    RECENT_REWRITE_MAX_LOOKBACK). Without this a jump spread over more than
    RECENT_RECALC_WINDOW would be only partly written, leaving stale 0s
    behind and losing energy. Raw history is then fetched a second time
    from the new, earlier start — only on such cycles; an idle cycle makes
    exactly the one fetch per sensor it always did. Full history recalc
    leaves this False and is unchanged. ``trigger_since`` (only meaningful
    with ``extend_for_jumps``; ADR-014 Amendment 2026-10-06) widens the
    window in which a jump counts as a trigger back to the last completed
    cycle (``calculation.recent_trigger_from``); the *first* raw fetch then
    has to reach back that far too, or a jump older than the base window
    would not even be visible. Without it (the default) nothing changes.

    Resolves units (preferring statistics metadata over the live entity's
    current unit — see _get_statistics_units), builds each entity's
    per-slot series for [start, end), and runs distribute_loss per slot
    exactly as the live path does per event (ADR-008).

    Energy-family (TOTAL_INCREASING / TOTAL-as-energy) sensors' per-slot
    values come from trapezoidal_slot_contributions (ADR-012) applied to
    raw state history — not statistics_during_period's ``change`` field
    (that field is still fetched, unchanged, for MEASUREMENT/TOTAL-as-power
    sensors' ``mean``). Raw history is fetched starting
    _RAW_HISTORY_BOUNDARY_MARGIN before ``start`` so a jump whose
    distribution window begins before ``start`` is still correctly
    accounted for in the first slots of the requested range; any resulting
    contribution for a slot before ``start`` is then discarded (it belongs
    to a range some *other* call is responsible for). ``now=end`` is
    passed through to trapezoidal_slot_contributions so a sensor that
    simply hasn't reported a new value yet still gets explicit 0 entries
    for the slots since its last reading (ADR-013), and if the fetched raw
    history itself starts mid-outage (its first entry is already invalid),
    a staged lookback (_fetch_last_valid_state_before, 30 min → 1 day →
    the full configured max_history_days, ADR-014) finds the real
    pre-outage baseline regardless of how far back it is, without every
    such sensor paying the cost of an unbounded search.

    Power-family (MEASUREMENT / TOTAL-as-power) *input* sensors' compiled
    ``mean`` occasionally has short gaps (a slot the recorder never
    compiled a reading for). Gaps of up to interpolate_slot_gaps's
    ``INTERPOLATION_MAX_GAP_SLOTS`` are bridged via linear interpolation
    and merged straight into this same per-slot series *before*
    distribute_loss runs — the waterfall sees the smoothed values, not the
    gappy raw ones, so a short blip in one input no longer misattributes
    loss for that slot. Output sensors and energy-family sensors are
    untouched (out of scope for this feature; energy-family sensors don't
    have this problem in the same way — see trapezoidal_slot_contributions
    instead).

    Returns (per_sensor, per_sensor_power, per_sensor_smoothed):
      - per_sensor: effy_entity_id → {"unit", "slot_values"} — the
        post-waterfall "effective" value, input sensors only (unchanged
        concept from before ADR-012). Already reflects the interpolated
        input series described above, since that's merged in before this
        is computed.
      - per_sensor_power: effy_*_power entity_id → {"unit", "slot_values"}
        — the raw, pre-waterfall trapezoidal power for every energy-family
        sensor, inputs *and* outputs (new in ADR-012) — this is exactly
        the value already computed for distribute_loss's input, so no
        extra computation is needed, just capturing it before the
        waterfall step consumes it.
      - per_sensor_smoothed: effy_*_smoothed entity_id →
        {"unit", "slot_values"} — the gap-interpolated series for every
        power-family *input* sensor that had at least one reading in
        range; a plain copy of what was merged into distribute_loss's own
        input above, exposed as its own statistic so the smoothing is
        visible, not just an invisible internal correction.
    All three are ready for _write_recorder_statistics. Nothing is written here.

    The PV combined series (ADR-027 decision 1, TASK-0045a) is one more member of
    ``per_sensor``, under the statistic ID ``const.PV_SUM_ENTITY_ID``: per slot the
    addition of the effective values of all PV inputs, in W whatever their units are.
    A PV input without a value in a slot adds nothing, a slot in which no PV input has
    a value has no row, and neither the EPS sensor nor a BMS input is in it. It is
    computed in the same slot loop as the effective series, so the slot job, the
    recent recalculation and the button write it the same way, and a full
    recalculation and the recent recalculation give identical rows.

    The household consumption series (ADR-029 decision 3, TASK-0049) is one more member of
    ``per_sensor``, under ``const.HOUSEHOLD_CONSUMPTION_ENTITY_ID``, written like the PV
    combined series (``_household_consumption_series``): a row for every slot in which the
    household import has a value, in W, from the series before the loss, never effective values,
    and in no loss, share or waterfall calculation. It exists for an entry with a household
    import sensor, also when no input or output has a row at all.

    The additional sensors (ADR-028) and the household meter sensors (ADR-029), together
    ``series_only_ids``, are fetched, converted and smoothed with the inputs, and their derived
    power or smoothed series is added to the second and third result. A power-family one is
    smoothed as measured, a negative reading is not clamped (the signed household import of
    ADR-029 decision 2 relies on it). They are never in the slot union or the slot loop below,
    so the effective rows are the same with and without them; the rewrite range of the slot job
    stays global, so a jump of such a counter extends it for every series, like any other jump.

    ``phases`` (TASK-0010) books the time of this call to the fetch and compute
    phases; the default does nothing.

    ``noise`` (ADR-030 decisions 8 and 9, TASK-0057) is the noise levels per PV input. With the
    noise switch of ``entry_options`` on, the slot loop gates and deducts each PV input's
    smoothed value with its own levels before the waterfall, so the effective series, the PV
    combined series, the PV share and, through the stored rows, the PV delta follow the
    noise-deducted values; an input without levels is used as it is. With the switch off the
    argument is ignored, and nothing changes. The derived power and the smoothed series stay raw.
    """
    phases.enter("compute")
    input_ids: list[str] = all_input_ids(entry_options)
    output_ids: list[str] = configured_output_ids(entry_options)
    all_ids: list[str] = input_ids + output_ids
    # the additional sensors (ADR-028) and the household meter sensors (ADR-029): they only get a
    # series, they are in no formula
    extra_ids: list[str] = series_only_ids(entry_options)
    # every sensor Effy reads; the extra ones only get a series
    read_ids: list[str] = all_ids + extra_ids
    max_history_days: int = entry_options.get(CONF_MAX_HISTORY_DAYS, DEFAULT_MAX_HISTORY_DAYS)

    storage = _storage_or_default(hass, storage, phases)

    # Gather per-sensor metadata (event loop – states are in memory)
    live_units: dict[str, str] = {eid: storage.unit(eid) for eid in read_ids}
    state_classes: dict[str, str | None] = {eid: storage.state_class(eid) for eid in read_ids}

    recorder = get_recorder(hass)

    # The unit `change`/`mean` values from statistics_during_period are
    # actually expressed in can differ from the live entity's current unit
    # (see _get_statistics_units) — read it from statistics_meta instead of
    # assuming it matches the live state, to avoid interpreting e.g. an
    # already-Wh value as if it were kWh (or vice versa), which would throw
    # off every downstream Wh/kWh → W conversion by a further factor of 1000.
    stats_units: dict[str, str] = await storage.statistics_units(read_ids)
    units: dict[str, str] = {}
    for eid in read_ids:
        stat_unit = stats_units.get(eid)
        live_unit = live_units[eid]
        if stat_unit and stat_unit != live_unit:
            _LOGGER.warning(
                "Effy: %s's compiled statistics are stored in '%s' but the live "
                "entity currently reports '%s'; using '%s' (the statistics unit) "
                "to interpret change/mean values, since that is what those "
                "values are actually expressed in",
                eid,
                stat_unit,
                live_unit,
                stat_unit,
            )
        units[eid] = stat_unit or live_unit

    energy_ids = [
        eid for eid in read_ids if _stat_field_for(state_classes.get(eid), units[eid]) == "change"
    ]
    power_ids = [eid for eid in read_ids if eid not in energy_ids]
    phases.note_sources(len(energy_ids), len(power_ids))

    indexed: dict[str, dict[datetime, StatRow]] = {}

    # ---- Energy-family sensors: trapezoidal-redistributed raw history (ADR-012, ADR-013) ----
    # Raw history is fetched first (before the power-family statistics) so
    # that, on the slot-timer path, a jump-extended start (ADR-014
    # Amendment) is known before anything is fetched or filtered by `start`.
    raw_history_start = start - _RAW_HISTORY_BOUNDARY_MARGIN
    if extend_for_jumps and trigger_since is not None:
        # Catch-up (ADR-014 Amendment 2026-10-06): jumps since `trigger_since`
        # can predate the base window, so the first fetch must see them. A
        # no-op for the normal cadence (trigger_from == start there).
        trigger_from = recent_trigger_from(
            end, end - start, RECENT_REWRITE_MAX_LOOKBACK, trigger_since
        )
        raw_history_start = min(start, trigger_from) - _RAW_HISTORY_BOUNDARY_MARGIN
    energy_raw: dict[str, list[tuple[datetime, str]]] = {}
    for eid in energy_ids:
        energy_raw[eid] = await _fetch_energy_raw_with_anchor(
            hass,
            recorder,
            eid,
            raw_history_start,
            end,
            max_history_days,
            energy_reading_cache,
            phases,
            storage,
        )

    if extend_for_jumps and energy_ids:
        jump_windows = [w for raw in energy_raw.values() for w in trapezoidal_jump_windows(raw)]
        extended_start = recent_rewrite_start(
            jump_windows,
            end,
            end - start,
            RECENT_REWRITE_MAX_LOOKBACK,
            SLOT_MINUTES,
            trigger_since=trigger_since,
        )
        if extended_start < start:
            _LOGGER.debug(
                "Effy recent recalc: counter jump(s) in the last %s extend the rewrite range "
                "from %s back to %s",
                end - start,
                start,
                extended_start,
            )
            start = extended_start
            raw_history_start = start - _RAW_HISTORY_BOUNDARY_MARGIN
            for eid in energy_ids:
                energy_raw[eid] = await _fetch_energy_raw_with_anchor(
                    hass,
                    recorder,
                    eid,
                    raw_history_start,
                    end,
                    max_history_days,
                    energy_reading_cache,
                    phases,
                    storage,
                )

    phases.note_raw_states(energy_raw)
    for eid in energy_ids:
        with phases.stage("trapezoid", eid, items=len(energy_raw[eid])) as trapezoid:
            contributions = trapezoidal_slot_contributions(
                energy_raw[eid], slot_minutes=SLOT_MINUTES, now=end
            )
            trapezoid.out = len(contributions)
        indexed[eid] = {
            slot: {"start": slot, "change": value}
            for slot, value in contributions.items()
            if start <= slot < end
        }
    phases.probe_parse(energy_raw)

    # ---- Power-family sensors: unchanged, statistics `mean` per slot ----
    # Fetched from the (possibly jump-extended) `start`, so every sensor
    # covers the same range.
    if power_ids:
        raw_stats: dict[str, list[StatRow]] = await storage.statistics(power_ids, start, end)
        for eid, rows in raw_stats.items():
            indexed[eid] = {row["start"]: row for row in rows}

    # ---- Smoothed power-family INPUT sensors: gap interpolation ----
    # Bridges short (<= INTERPOLATION_MAX_GAP_SLOTS) runs of missing slots
    # in a power-family input sensor's `mean` and merges the interpolated
    # values straight into `indexed[eid]` — using setdefault so an actual
    # recorder row for a slot is never overwritten, only genuinely missing
    # slots get a synthetic one. This runs *before* `slots`/distribute_loss
    # below, so the waterfall calculation itself sees the smoothed series.
    # Output sensors are deliberately left untouched (out of scope). The additional sensors are
    # smoothed like inputs (ADR-028) but, never being in the slot union below, no waterfall slot
    # comes of their filled values. The one exception is the
    # EPS sensor (ADR-026 decision 3): it is a member of ``input_ids``, so its *signed* series
    # is interpolated here, before the slot loop splits it into an EPS input and an EPS output,
    # and both halves see the same filled value.
    smoothed_series: dict[str, dict[datetime, float]] = {}
    for eid in input_ids + extra_ids:
        if eid not in power_ids:
            continue
        entity_rows = indexed.setdefault(eid, {})
        raw_means = {
            ts: row["mean"] for ts, row in entity_rows.items() if row.get("mean") is not None
        }
        if not raw_means:
            continue
        with phases.stage("interpolation", eid, items=len(raw_means)) as interpolation:
            filled = interpolate_slot_gaps(raw_means, slot_minutes=SLOT_MINUTES)
            interpolation.out = len(filled)
        smoothed_series[eid] = filled
        for ts, value in filled.items():
            entity_rows.setdefault(ts, {"start": ts, "mean": value})

    # Union of all slot timestamps actually present, sorted. The additional sensors are left
    # out: the waterfall runs for the slots of the inputs and outputs only (ADR-028 decision 2).
    slot_set: set[datetime] = set()
    for eid, entity_rows in indexed.items():
        if eid not in extra_ids:
            slot_set.update(entity_rows.keys())
    slots: list[datetime] = sorted(slot_set)
    phases.slots = len(slots)

    extra_power, extra_smoothed = _additional_series(
        extra_ids, energy_ids, indexed, state_classes, units, smoothed_series, start, end
    )

    # the system's readings before the loss for the household consumption: the grid export
    # counter and the EPS output half (the system's export side), the grid import counter
    household_wanted = household_import_id(entry_options) is not None
    system_export_ids = {i for i in (grid_export_id(entry_options), eps_id(entry_options)) if i}
    system_import_id = grid_import_id(entry_options)
    system_terms: dict[datetime, tuple[list[SensorReading], list[SensorReading]]] = {}

    if not slots:
        phases.enter(None)
        no_slots: dict[str, dict[str, Any]] = {}
        consumption = _household_consumption_series(
            entry_options, indexed, state_classes, units, energy_ids, start, end, system_terms
        )
        if consumption:
            no_slots[HOUSEHOLD_CONSUMPTION_ENTITY_ID] = {"unit": "W", "slot_values": consumption}
        return no_slots, extra_power, extra_smoothed

    # results: effective (post-waterfall) values per slot, input sensors only
    results: dict[str, list[tuple[datetime, float]]] = {eid: [] for eid in input_ids}
    # power_results: raw (pre-waterfall) derived power per slot, energy-family only
    power_results: dict[str, list[tuple[datetime, float]]] = {
        eid: [] for eid in energy_ids if eid in all_ids
    }
    # pv_sum_results: the PV combined series (ADR-027 decision 1): per slot the effective
    # values of all PV inputs added up, in W (``effective_values_w`` is W for every input)
    pv_ids: set[str] = set(pv_input_ids(entry_options))
    pv_sum_results: list[tuple[datetime, float]] = []
    # pv_share_results: the PV share (ADR-027 amendment 2026-11-09): per slot 100 x (the effective
    # PV + the effective EPS input) / (all effective inputs), and the denominator of the slot,
    # the weight of the hourly row. It exists for an entry with a PV input or an EPS sensor.
    pv_share_results: list[tuple[datetime, float]] = []
    pv_share_weights: dict[datetime, float] = {}

    readings_for_slot = phases.wrap("readings", _readings_for_slot)
    waterfall = phases.wrap("waterfall", distribute_loss)
    to_original_unit = phases.wrap("conversion", effective_in_original_unit)
    eps = eps_id(entry_options)
    deduct = _levels_to_deduct(entry_options, noise)
    with phases.stage("slot loop", items=len(slots)):
        for slot in slots:
            input_readings = readings_for_slot(
                slot, SLOT_MINUTES, input_ids, indexed, state_classes, units
            )
            output_readings = readings_for_slot(
                slot, SLOT_MINUTES, output_ids, indexed, state_classes, units
            )
            if eps is not None:
                # ADR-026: the signed EPS value becomes an input half (in the waterfall's
                # pool) and an output half; total_loss = max(0, in + eps_in - out - eps_out)
                input_readings, output_readings = split_eps_readings(
                    eps, input_readings, output_readings
                )

            if household_wanted:
                # before the loss and before the ``continue`` below: a slot with outputs only
                # has a household consumption all the same
                system_terms[slot] = (
                    [r for r in output_readings if r.entity_id in system_export_ids],
                    [r for r in input_readings if r.entity_id == system_import_id],
                )

            for reading in input_readings + output_readings:
                if reading.entity_id in power_results:
                    power_results[reading.entity_id].append((slot, reading.raw_value))

            if not input_readings:
                continue

            if deduct:
                # ADR-030 decision 8: the rule of decision 4 on the smoothed value of the slot,
                # before the waterfall; an input without levels keeps its reading
                input_readings = [
                    replace(r, raw_value=noise_deducted(r.raw_value, deduct.get(r.entity_id)))
                    if r.entity_id in pv_ids
                    else r
                    for r in input_readings
                ]

            distribution = waterfall(input_readings, output_readings)

            for reading in input_readings:
                eff = to_original_unit(reading.entity_id, distribution, reading.original_unit)
                results[reading.entity_id].append((slot, eff))

            pv_values = [
                distribution.effective_values_w[reading.entity_id]
                for reading in input_readings
                if reading.entity_id in pv_ids
            ]
            if pv_values:
                pv_sum_results.append((slot, sum(pv_values)))

            if pv_ids or eps is not None:
                # the effective values are in W for every input (ADR-008); the EPS input half is
                # the EPS sensor's entry in ``input_readings`` (``split_eps_readings``)
                pv_side = sum(
                    distribution.effective_values_w[reading.entity_id]
                    for reading in input_readings
                    if reading.entity_id in pv_ids or reading.entity_id == eps
                )
                all_inputs = sum(
                    distribution.effective_values_w[reading.entity_id] for reading in input_readings
                )
                pv_share_results.append((slot, pv_share(pv_side, all_inputs)))
                pv_share_weights[slot] = all_inputs

    per_sensor: dict[str, dict[str, Any]] = {}
    for eid in input_ids:
        if not results[eid]:
            continue
        per_sensor[_effy_entity_id(eid)] = {
            # results[eid] holds effective_in_original_unit() output, which
            # for an energy-family source is already a W/kW-equivalent power
            # reading (to_power_equivalent converts before distribute_loss
            # ever runs — ADR-008), never a genuine Wh/kWh energy figure.
            # Writing units[eid] (the source's raw unit) here would label
            # those W/kW numbers as Wh/kWh — a category error, not just a
            # scale error. See the bug this fixed.
            "unit": effective_unit_for(units[eid]),
            "slot_values": results[eid],
        }

    if pv_sum_results:
        per_sensor[PV_SUM_ENTITY_ID] = {"unit": "W", "slot_values": pv_sum_results}
    consumption_results = _household_consumption_series(
        entry_options, indexed, state_classes, units, energy_ids, start, end, system_terms
    )
    if consumption_results:
        per_sensor[HOUSEHOLD_CONSUMPTION_ENTITY_ID] = {
            "unit": "W",
            "slot_values": consumption_results,
        }
    if pv_share_results:
        per_sensor[PV_SHARE_ENTITY_ID] = {
            "unit": "%",
            "slot_values": pv_share_results,
            "weights": pv_share_weights,
            # the effective series it is computed from: an hour of a history run is unchanged
            # only if their 5-minute rows are too (``_unchanged_weighted_hours``)
            "sources": [_effy_entity_id(eid) for eid in input_ids],
        }

    per_sensor_power: dict[str, dict[str, Any]] = {}
    for eid in power_results:
        if not power_results[eid]:
            continue
        per_sensor_power[_effy_power_entity_id(eid)] = {
            "unit": effective_unit_for(units[eid]),
            "slot_values": power_results[eid],
        }

    per_sensor_smoothed: dict[str, dict[str, Any]] = {}
    for eid, filled in smoothed_series.items():
        if eid in extra_ids:
            continue
        slot_values = sorted((ts, val) for ts, val in filled.items() if start <= ts < end)
        if not slot_values:
            continue
        per_sensor_smoothed[_effy_smoothed_entity_id(eid)] = {
            # Power-family sensors are already in W/kW — no to_power_equivalent
            # conversion applies here (that's Wh/kWh → W only), so the raw
            # units[eid] is the correct unit to write, unlike per_sensor above.
            "unit": units[eid],
            "slot_values": slot_values,
        }

    per_sensor_power.update(extra_power)
    per_sensor_smoothed.update(extra_smoothed)

    phases.enter(None)
    return per_sensor, per_sensor_power, per_sensor_smoothed
