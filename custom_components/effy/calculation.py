"""
Core loss calculation engine for Effy.

Pure logic, no Home Assistant imports — see ADR-000 §3 for why this module
boundary is enforced and how it is exploited for zero-mock unit testing.

Algorithm (full rationale in ADR-001):
  total_loss = max(0, sum(inputs_W) - sum(outputs_W))
  The EPS/UPS sensor (ADR-026) is signed: ``split_signed_reading`` turns it
  into an input half and an output half, which are plain members of the two
  lists, so the formula reads
  max(0, sum(inputs) + eps_in - sum(outputs) - eps_out).

  Waterfall distribution (ascending order by value, only non-zero inputs):
    1. Sort active (non-zero) inputs ascending by value.
    2. equal_share = remaining_loss / count_remaining_active
    3. For each sensor (ascending):
       - If sensor_value >= equal_share  → deduct equal_share, continue
       - If sensor_value <  equal_share  → deduct sensor_value (goes to 0),
         redistribute remaining_loss over remaining sensors.
"""

from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray


@dataclass
class SensorReading:
    """A single sensor reading in its original unit (not yet normalized).

    Normalization happens once, inside ``distribute_loss`` — see ADR-002 for
    why no pre-normalization is done here (avoids double-scaling kW/kWh).
    """

    entity_id: str
    raw_value: float  # value as reported by the sensor (W, kW, Wh, or kWh)
    original_unit: str  # original unit string


@dataclass
class LossDistribution:
    """Result of the loss distribution calculation."""

    total_loss_w: float
    shares: dict[str, float]  # entity_id -> loss share in W
    effective_values_w: dict[str, float]  # entity_id -> (value - share) in W


def _to_w(value: float, unit: str) -> float:
    """Normalize a sensor value to Watts (or Wh, treated identically per ADR-002)."""
    if unit in ("kW", "kWh"):
        return value * 1000.0
    return value


def _from_w(value_w: float, unit: str) -> float:
    """Convert an internal W value back to the sensor's original unit."""
    if unit in ("kW", "kWh"):
        return value_w / 1000.0
    return value_w


def convert_unit(value: float, from_unit: str, to_unit: str) -> float:
    """Convert a power value between W and kW (the units of the effective series).

    The same unit returns the value untouched: a multiplication and a division by 1000
    would change the last digit of a stored value that is equal to the new one, and an
    unchanged row must add no delta (ADR-027 decision 2).
    """
    if from_unit == to_unit:
        return value
    return _from_w(_to_w(value, from_unit), to_unit)


def pv_delta(
    new_rows: Iterable[tuple[datetime, float]],
    stored: Mapping[datetime, float],
    slot_minutes: int = 5,
) -> float:
    """The energy a run changed in the stored rows of one series (ADR-027 decision 2).

    The *delta* of any series: of a PV input's effective series (the PV delta, whose name this
    keeps) and, since ADR-029 (TASK-0050), of the household consumption power series. The
    function knows nothing of either.

    ``sum((new - stored) * slot_minutes / 60)`` over the rows the run wrote, with
    ``stored`` the value of the row before the run in the same unit as ``new_rows``;
    a slot without a stored row counts with its new value alone. The result is in Wh
    for rows in W and in kWh for rows in kW. A stored row that is not among the new
    rows is not counted, and an unchanged row adds exactly 0.
    """
    hours = slot_minutes / 60
    return sum((value - stored.get(start, 0.0)) * hours for start, value in new_rows)


@dataclass(frozen=True)
class IntegralStep:
    """The energy of one step of an integral's history (ADR-027 decision 5).

    ``start`` is the start of the 5-minute slot, or of the hour for a step that comes from an
    hourly row. ``energy`` is in the unit the caller keeps (Wh or kWh). ``short`` says whether
    a 5-minute row exists for the step; an hourly-only step has no 5-minute row of its own.
    """

    start: datetime
    energy: float
    short: bool = True


@dataclass(frozen=True)
class IntegralRow:
    """One row of an integral's history: what the recorder stores for ``start``.

    ``state`` is the energy since the local midnight of the row's day (the *today* integral)
    or the running total (the *total* integral); ``total`` is the running total, the
    recorder's ``sum`` column; ``last_reset`` is that midnight, ``None`` for the total.
    """

    start: datetime
    state: float
    total: float
    last_reset: datetime | None
    short: bool = True


def local_midnight(ts: datetime, tz: tzinfo) -> datetime:
    """The local midnight that starts the day ``ts`` falls in (a day may last 23 or 25 hours)."""
    local = ts.astimezone(tz)
    return datetime.combine(local.date(), time.min, tzinfo=tz)


def next_local_midnight(ts: datetime, tz: tzinfo) -> datetime:
    """The first local midnight after ``ts`` (wall clock: daylight saving is included).

    At exactly a midnight it is the next one, never the same: the timer that resets the
    *today* integrals (ADR-027 decision 3) is scheduled for it and must not fire at once.
    """
    local = ts.astimezone(tz)
    return datetime.combine(local.date() + timedelta(days=1), time.min, tzinfo=tz)


def slot_energy_steps(
    rows_5min: Mapping[datetime, float],
    rows_hourly: Mapping[datetime, float],
    slot_minutes: int = 5,
) -> list[IntegralStep]:
    """The energy of every slot of one effective series, from its stored rows (ADR-027 decision 5).

    A 5-minute row is its power times ``slot_minutes / 60`` h. An hourly row (its mean times
    1 h) is used for the hours older than the 5-minute rows, which the recorder purges by
    time: an hour that ends at or before the oldest 5-minute row. The hour that contains the
    oldest 5-minute row is usually only half there; its hourly row holds the whole hour, so
    what the 5-minute rows lack is carried as an hourly-only step at the start of the hour, so
    that the energy of the hour is neither lost nor counted twice. An hourly row after the
    oldest 5-minute row without 5-minute rows of its own is not made up into energy.
    """
    slot_hours = slot_minutes / 60
    five = sorted(rows_5min.items())
    steps = [IntegralStep(start, power * slot_hours, True) for start, power in five]
    if not rows_hourly:
        return steps
    first = five[0][0] if five else None
    seen: dict[datetime, float] = {}
    for step in steps:
        hour = step.start.replace(minute=0, second=0, microsecond=0)
        seen[hour] = seen.get(hour, 0.0) + step.energy
    hour_width = timedelta(hours=1)
    for hour, mean in rows_hourly.items():
        if first is None or hour + hour_width <= first:
            steps.append(IntegralStep(hour, mean, False))
        elif hour < first < hour + hour_width:
            carried = max(0.0, mean - seen.get(hour, 0.0))
            if carried > 0.0:
                steps.append(IntegralStep(hour, carried, False))
    steps.sort(key=lambda step: step.start)
    return steps


def steps_from_running_totals(
    rows_5min: Mapping[datetime, float],
    rows_hourly: Mapping[datetime, float],
    slot_minutes: int = 5,
) -> list[IntegralStep]:
    """The energy of every slot of an integral, from its stored running totals (ADR-027 decision 9).

    The inverse of ``integral_rows``: the per-slot energy of an input is the change of its
    running total (the recorder's ``sum``), which is what the combined integrals are made of
    when the PV inputs change (Q27 = A). A row's total is the total *after* its slot or hour.

    The totals are read as checkpoints in time order: every 5-minute row, and every hourly row
    that ends at or before the oldest 5-minute row (the recorder purges the 5-minute rows by
    time; a later hourly row is the coarser reading of what the 5-minute rows hold). The energy
    of a step is the change since the checkpoint before it, so what a gap in the rows holds is
    not lost but lands in the step after the gap, and the first checkpoint only fixes the
    starting point: it has no step of its own. A step may be negative (a correction that took
    energy away lowers the total); it is kept. A 5-minute step is ``short``, an hourly one not.
    """
    five = sorted(rows_5min.items())
    first_short = five[0][0] if five else None
    slot = timedelta(minutes=slot_minutes)
    hour = timedelta(hours=1)
    checkpoints: list[tuple[datetime, datetime, float, bool]] = [
        (start + slot, start, total, True) for start, total in five
    ]
    for start, total in rows_hourly.items():
        if first_short is None or start + hour <= first_short:
            checkpoints.append((start + hour, start, total, False))
    checkpoints.sort(key=lambda checkpoint: checkpoint[0])
    steps: list[IntegralStep] = []
    previous: float | None = None
    for _end, start, total, short in checkpoints:
        if previous is not None:
            steps.append(IntegralStep(start, total - previous, short))
        previous = total
    return steps


def integral_rows(steps: Iterable[IntegralStep], tz: tzinfo, *, today: bool) -> list[IntegralRow]:
    """The rows of one integral, accumulated from the oldest step (ADR-027 decision 5).

    ``today``: ``state`` is the energy since the local midnight of the step's day and
    ``last_reset`` that midnight; the running total goes on across the days. Otherwise
    (*total*) ``state`` is the running total and there is no ``last_reset``. ``steps`` ascend.
    """
    rows: list[IntegralRow] = []
    total = 0.0
    since_midnight = 0.0
    day: datetime | None = None
    for step in steps:
        total += step.energy
        if not today:
            rows.append(IntegralRow(step.start, total, total, None, step.short))
            continue
        midnight = local_midnight(step.start, tz)
        if midnight != day:
            day, since_midnight = midnight, 0.0
        since_midnight += step.energy
        rows.append(IntegralRow(step.start, since_midnight, total, midnight, step.short))
    return rows


def combined_integral_rows(
    per_input: Iterable[tuple[Iterable[IntegralStep], str]], tz: tzinfo
) -> tuple[list[IntegralRow], list[IntegralRow]]:
    """The *today* and the *total* rows of the combined integral (ADR-027 decision 5).

    Per slot the energies of the inputs are added up, each given with its unit (``Wh`` or
    ``kWh``) and converted to kWh; an input without a step in a slot adds 0. A combined step
    has a 5-minute row if any input's step has one.
    """
    energy: dict[datetime, float] = {}
    short: dict[datetime, bool] = {}
    for steps, unit in per_input:
        factor = 0.001 if unit == "Wh" else 1.0
        for step in steps:
            energy[step.start] = energy.get(step.start, 0.0) + step.energy * factor
            short[step.start] = short.get(step.start, False) or step.short
    combined = [IntegralStep(start, energy[start], short[start]) for start in sorted(energy)]
    return integral_rows(combined, tz, today=True), integral_rows(combined, tz, today=False)


def pv_share(numerator_w: float, denominator_w: float) -> float:
    """The PV share of one slot in %: ``100 x numerator / denominator`` (ADR-027 amendment).

    ``numerator_w`` is the effective PV plus the effective EPS input, ``denominator_w`` all
    effective inputs, both in W. Nothing fed (a denominator that is not positive) is 0, not an
    error and not a missing value. Because the effective inputs add up to the outputs
    (ADR-001), the result lies in 0..100; float noise at either end is snapped to it.
    """
    if denominator_w <= 0.0:
        return 0.0
    ratio = numerator_w / denominator_w
    # float noise of the waterfall must not turn "all PV" into 99.99999999999999 %: a ratio
    # within 1e-12 of an end of the range is that end (this also keeps it inside 0..100)
    if ratio >= 1.0 - 1e-12:
        return 100.0
    if ratio <= 1e-12:
        return 0.0
    return 100.0 * ratio


def weighted_share(shares: Sequence[float], weights: Sequence[float]) -> float:
    """The PV share of several slots, energy-weighted (the hourly row).

    ``weights`` are the slots' denominators (all effective inputs, in W); a slot's share times
    its weight is ``100 x`` its numerator, so this is ``100 x sum(numerators) / sum(denominators)``
    and **not** the mean of the slot shares. 0 when the weights add up to nothing.
    """
    total = sum(weights)
    if total <= 0.0:
        return 0.0
    return min(100.0, max(0.0, sum(s * w for s, w in zip(shares, weights, strict=True)) / total))


def distribute_loss(
    inputs: list[SensorReading],
    outputs: list[SensorReading],
) -> LossDistribution:
    """
    Calculate and distribute the total loss across input sensors.

    Parameters
    ----------
    inputs:  List of input sensor readings (PV sources, battery/grid import).
    outputs: List of output sensor readings (battery/grid export).

    Returns
    -------
    LossDistribution with per-sensor loss shares and effective values,
    all expressed in W internally.  Use ``effective_in_original_unit`` to
    retrieve values in the sensor's own unit.
    """
    # --- 1. Normalize all raw values to W (ADR-002: single normalization point) ---
    inputs_w = {r.entity_id: _to_w(r.raw_value, r.original_unit) for r in inputs}
    outputs_w = {r.entity_id: _to_w(r.raw_value, r.original_unit) for r in outputs}

    sum_in = sum(inputs_w.values())
    sum_out = sum(outputs_w.values())

    # Cap at 0 – negative loss (measurement noise) is ignored (ADR-005)
    total_loss = max(0.0, sum_in - sum_out)

    # --- 2. Waterfall distribution (ADR-001) ---
    shares: dict[str, float] = {r.entity_id: 0.0 for r in inputs}

    # Only non-zero inputs participate
    active = {eid: v for eid, v in inputs_w.items() if v > 0.0}
    remaining_loss = total_loss

    # Sort ascending by value so smallest sensors are processed first
    sorted_active = sorted(active.items(), key=lambda kv: kv[1])

    for idx, (eid, value) in enumerate(sorted_active):
        count_remaining = len(sorted_active) - idx
        if count_remaining == 0 or remaining_loss <= 0.0:
            break

        equal_share = remaining_loss / count_remaining

        if value >= equal_share:
            shares[eid] = equal_share
            remaining_loss -= equal_share
        else:
            # Sensor is too small for its equal share → absorbs its full value
            shares[eid] = value
            remaining_loss -= value

    # Floating-point safety: absorb any residual onto the largest active sensor
    if remaining_loss > 1e-6 and sorted_active:
        largest_eid = sorted_active[-1][0]
        shares[largest_eid] += remaining_loss

    # --- 3. Effective values (in W) ---
    effective_values_w: dict[str, float] = {
        r.entity_id: max(0.0, inputs_w[r.entity_id] - shares[r.entity_id]) for r in inputs
    }

    return LossDistribution(
        total_loss_w=total_loss,
        shares=shares,
        effective_values_w=effective_values_w,
    )


def split_signed_reading(reading: SensorReading) -> tuple[SensorReading, SensorReading]:
    """
    Split the signed reading of the EPS/UPS sensor into its two halves (ADR-026).

    The EPS sensor is positive while energy leaves the system through the port
    and negative while it enters. A signed value must not go into ``distribute_loss``
    as it is: in the outputs a negative value would be subtracted from their sum
    and raise the loss, and it would never take a loss share.

    Returns ``(input_half, output_half)``: the input half carries the absolute
    value of a negative reading, the output half carries a positive one; at most
    one of them is not zero. Both keep the entity ID and the unit of the reading
    (ADR-002: the single normalisation point stays inside ``distribute_loss``).
    The input half is returned even when it is 0, so that the sensor keeps a row in
    the effective series; a 0 takes no loss share.
    """
    value = reading.raw_value
    # Explicit branches, not max(): they cannot produce a negative zero.
    input_value = -value if value < 0.0 else 0.0
    output_value = value if value > 0.0 else 0.0
    return (
        replace(reading, raw_value=input_value),
        replace(reading, raw_value=output_value),
    )


def split_eps_readings(
    eps_entity_id: str,
    input_readings: list[SensorReading],
    output_readings: list[SensorReading],
) -> tuple[list[SensorReading], list[SensorReading]]:
    """
    Apply ``split_signed_reading`` to one slot's readings (ADR-026 decision 2).

    The EPS sensor sits in the *input* readings with its signed value (it is a member of the
    input list, so it is fetched and smoothed once). Its input half replaces that reading
    in place, even when 0, so that the sensor keeps a row in the effective series; its output
    half is appended to the output readings when it is not zero. Nothing else is touched, and
    when the slot has no reading of the EPS sensor neither half exists (as for any sensor
    without a reading). The given lists are not mutated.
    """
    split_inputs: list[SensorReading] = []
    split_outputs = list(output_readings)
    for reading in input_readings:
        if reading.entity_id != eps_entity_id:
            split_inputs.append(reading)
            continue
        input_half, output_half = split_signed_reading(reading)
        split_inputs.append(input_half)
        if output_half.raw_value > 0.0:
            split_outputs.append(output_half)
    return split_inputs, split_outputs


def household_consumption(
    household_import: SensorReading | None,
    household_export: SensorReading | None,
    system_exports: Sequence[SensorReading],
    system_imports: Sequence[SensorReading],
    *,
    signed_import: bool,
) -> float | None:
    """The household's power in one slot, in W (ADR-029 decision 3, TASK-0049).

    ``max(0, hi - he + sys_export + eps_out - sys_import)``, where ``hi`` and ``he`` are the
    household import and export, ``sys_export`` and ``eps_out`` the readings of the system's
    export side (the grid export counter and the positive part of the EPS sensor, which the
    caller selects out of ``split_eps_readings``) and ``sys_import`` those of the system's grid
    import counter. All are the readings *before* the loss is distributed. Every reading is
    normalised to W here (ADR-002), so a reading in kW and one in W add up. The EPS input and
    every other input and output of the system are not in it: the balance is at the system's
    AC port.

    ``None`` when there is no household import reading: the slot has no row, and no other
    term can make one. Any other missing term (``household_export`` is ``None``, a list is
    empty) counts as 0.

    ``signed_import`` is the signed series of a power-family household import sensor with no
    household export sensor (ADR-029 decision 2): its positive part is the import, its
    negative part the export (the split of ``split_signed_reading``, ADR-026); a
    ``household_export`` reading is then not used, so that the export is never counted twice.
    Otherwise each of the two is taken as it is and a negative reading counts as 0.

    The result is clamped at 0: meter noise and the timing offset between the household meter
    and the system's counters can make the sum negative (ADR-005's rule for the loss).
    """
    if household_import is None:
        return None
    if signed_import:
        export_half, import_half = split_signed_reading(household_import)
        import_w = _to_w(import_half.raw_value, import_half.original_unit)
        export_w = _to_w(export_half.raw_value, export_half.original_unit)
    else:
        import_w = max(0.0, _to_w(household_import.raw_value, household_import.original_unit))
        export_w = (
            max(0.0, _to_w(household_export.raw_value, household_export.original_unit))
            if household_export is not None
            else 0.0
        )
    exported_w = sum(_to_w(r.raw_value, r.original_unit) for r in system_exports)
    imported_w = sum(_to_w(r.raw_value, r.original_unit) for r in system_imports)
    return max(0.0, import_w - export_w + exported_w - imported_w)


# Maximum distribution window for a normal (non-offline) counter jump — see
# trapezoidal_slot_contributions. Not user-configurable: unlike ADR-009's
# smoothing, which this replaces, the window width here isn't a tunable
# heuristic, it's a fixed rule. Raised from 15 to 120 minutes (ADR-014):
# 15 minutes was too tight for real low-resolution energy meters that only
# tick every 20-90 minutes — every such tick got compressed into the last
# 15 minutes, producing a visibly oscillating "0, then a spike, then 0
# again" derived-power curve instead of a smooth one, even though the
# meter's actual behaviour was almost certainly closer to a steady rate
# the whole time. 120 minutes comfortably covers realistic low-resolution
# reporting intervals while still being a firm cap, not "however long it
# takes" — see the offline branch just below for genuinely unknown-shape
# gaps, which remain uncapped regardless of this value.
TRAPEZOID_MAX_MINUTES = 120


def _parse_energy_state(state: str) -> float | None:
    """Parse a raw recorder state string as a float, or None if invalid.

    None covers "unavailable", "unknown", and any other non-numeric
    string — used by trapezoidal_slot_contributions to detect offline
    gaps, which is why the caller must pass the *unfiltered* raw state
    history (including non-numeric entries), not a numeric-only series.
    """
    try:
        return float(state)
    except (TypeError, ValueError):
        return None


def _slot_aligned(ts: datetime, slot_width: timedelta) -> datetime:
    """Round a timestamp down to its containing slot's start."""
    return ts - timedelta(seconds=ts.timestamp() % slot_width.total_seconds())


def _fill_zero_slots(
    contributions: dict[datetime, float],
    range_start: datetime,
    range_end: datetime,
    slot_width: timedelta,
) -> None:
    """Ensure every slot boundary in [range_start, range_end) has an
    explicit entry in ``contributions``, defaulting to 0.0.

    Uses ``setdefault`` — never overwrites a slot that already has a real
    (possibly nonzero) contribution from some other transition. The caller
    is responsible for choosing range_end so it doesn't include the slot
    that a subsequent windowed distribution will itself write to (see
    trapezoidal_slot_contributions below) — that slot must be left for the
    real overlap computation, even though part of it falls in the zero
    prefix.
    """
    cursor = _slot_aligned(range_start, slot_width)
    end_aligned = _slot_aligned(range_end, slot_width)
    while cursor < end_aligned:
        contributions.setdefault(cursor, 0.0)
        cursor += slot_width


# One valid-reading -> next-valid-reading step of an energy counter:
# (t1, v1, t2, v2, was_offline). ``was_offline`` is True when the raw entry
# immediately preceding (t2, v2) was invalid (unavailable/unknown/non-numeric).
_Transition = tuple[datetime, float, datetime, float, bool]


def _find_transitions(
    raw_states: list[tuple[datetime, str]],
    now: datetime | None = None,
) -> list[_Transition]:
    """Find valid-numeric-reading transitions in a raw state history,
    tracking whether the entry immediately preceding each one was invalid
    (offline gap detection). Shared by ``trapezoidal_slot_contributions``
    and ``trapezoidal_jump_windows`` so both always agree on what a
    "transition" is (ADR-014 Amendment 2026-10-05, item 5).

    If ``now`` is given and the last known reading is still valid (not
    currently unavailable) but predates ``now``, a final synthetic
    zero-delta transition from that last reading up to ``now`` is appended
    (ADR-013).
    """
    transitions: list[_Transition] = []
    last_valid: tuple[datetime, float] | None = None
    prev_was_invalid = False

    for ts, state in raw_states:
        value = _parse_energy_state(state)
        if value is None:
            prev_was_invalid = True
            continue
        if last_valid is not None:
            t1, v1 = last_valid
            transitions.append((t1, v1, ts, value, prev_was_invalid))
        last_valid = (ts, value)
        prev_was_invalid = False

    # Synthetic zero-delta continuation up to `now`.
    if now is not None and last_valid is not None and not prev_was_invalid:
        last_ts, last_value = last_valid
        if now > last_ts:
            transitions.append((last_ts, last_value, now, last_value, False))

    return transitions


def _distribution_window_start(
    t1: datetime,
    t2: datetime,
    delta: float,
    was_offline: bool,
    max_window: timedelta,
) -> datetime:
    """Start of the window over which a transition's ``delta`` is spread.

    An offline-recovery transition or a zero-delta one uses the entire
    uncapped [t1, t2) span; a normal positive-delta step uses at most the
    last ``max_window`` before ``t2`` (ADR-012/013/014).
    """
    if was_offline or delta == 0.0:
        return t1
    return max(t1, t2 - max_window)


def trapezoidal_slot_contributions(
    raw_states: list[tuple[datetime, str]],
    slot_minutes: int = 5,
    max_minutes: int = TRAPEZOID_MAX_MINUTES,
    now: datetime | None = None,
) -> dict[datetime, float]:
    """Redistribute a TOTAL_INCREASING energy counter's raw jumps across
    5-minute slots using the trapezoidal rule (ADR-012, replaces ADR-009's
    neighbor-steal smoothing; zero-fill behaviour added in ADR-013).

    Some energy meters only report their cumulative counter every so often
    — sometimes because the true delta is smaller than the counter's
    display resolution and simply hasn't ticked yet, sometimes because the
    sensor was genuinely offline. Reading the counter's raw ``change`` per
    fixed 5-minute statistics slot (the original approach, pre-ADR-012)
    attributes the *entire* jump to whichever slot happened to contain the
    next reading, leaving every slot in between at a spurious 0 — even
    though real, continuous power was very likely flowing throughout. This
    function instead spreads each jump evenly across the time it actually
    took to accumulate, using the trapezoidal rule — and, per ADR-013,
    explicitly writes 0 (rather than nothing at all) for a genuinely idle
    stretch, so e.g. an empty battery's 0 discharge or several zero-import
    days shows up as 0 in the statistic instead of "no data".

    ``raw_states`` is the entity's raw state history, chronologically
    ordered, as (timestamp, state_string) pairs — including any
    "unavailable"/"unknown"/other non-numeric entries. This is what makes
    offline-gap detection possible; a pre-filtered, numeric-only series
    can't distinguish "the counter genuinely didn't move for 20 minutes"
    from "the sensor was offline for 20 minutes and only reported the
    accumulated delta once it came back".

    For each transition from one valid numeric reading (t1, v1) to the
    next valid numeric reading (t2, v2):
      - delta = max(0, v2 - v1) — a decrease is treated as a counter
        reset, exactly like the live/history clamping elsewhere; no
        negative contribution is ever distributed, and (t2, v2) simply
        becomes the new baseline for the following transition.
      - if the raw entry immediately preceding (t2, v2) was itself
        invalid (unavailable/unknown/non-numeric), OR delta == 0 (the
        counter genuinely didn't move at all, however long that took):
        the distribution window is the *entire* uncapped [t1, t2) span.
        For the offline case this is because it's genuinely unknown how
        consumption/production was distributed while offline. For the
        zero-delta case it doesn't actually matter how wide the window
        is — the rate is 0 either way — but using the full span is what
        produces an explicit 0 entry for every slot in the gap, however
        long, instead of silently producing nothing.
      - otherwise (a normal, direct v1->v2 step with a positive delta, no
        gap in between): delta is spread evenly across at most the last
        ``max_minutes`` minutes before t2, i.e.
        [max(t1, t2 - max_minutes), t2) — same as before ADR-013. Unlike
        before, the *prefix* this cap leaves uncovered (t1 up to the start
        of that window, whenever the gap is longer than max_minutes) is no
        longer left with no entry at all: the counter was still sitting at
        v1 with no jump yet throughout that prefix, i.e. it genuinely
        contributed 0, so it is filled with explicit 0.0 entries too.

    If ``now`` is given and the sensor's last known reading is still valid
    (not currently unavailable) but predates ``now``, a final synthetic
    zero-delta transition from that last reading up to ``now`` is
    considered as well — this is what lets a sensor that simply hasn't
    reported anything new *yet* (as opposed to one whose latest jump was
    already processed above) still get explicit 0 entries for the slots
    since its last real reading, following the exact same zero-delta rule
    as above. Without this, an idle sensor with fewer than 2 readings in
    the queried range would produce no contributions at all, even though
    "no new reading" and "reading changed by exactly 0" mean the same
    thing physically.

    Each 5-minute slot boundary that overlaps a transition's distribution
    window receives a share proportional to the overlap duration. A slot
    can receive contributions from more than one transition if two jumps
    happen close together; contributions are summed, not overwritten.

    Returns {slot_start: contribution}, in the same unit as the raw
    values (Wh or kWh) — this only replaces *where* a per-slot energy
    delta series comes from; the caller still runs the result through the
    same Wh/kWh → W-equivalent conversion (to_power_equivalent) as before.

    An input with fewer than 2 valid numeric readings, and no ``now``
    (or a ``now`` that isn't after the single reading, or a currently-
    invalid last reading), produces no contributions (nothing to form a
    transition from).
    """
    slot_width = timedelta(minutes=slot_minutes)
    max_window = timedelta(minutes=max_minutes)

    transitions = _find_transitions(raw_states, now)

    contributions: dict[datetime, float] = {}

    for t1, v1, t2, v2, was_offline in transitions:
        delta = max(0.0, v2 - v1)
        if t2 <= t1:
            continue

        window_start = _distribution_window_start(t1, t2, delta, was_offline, max_window)
        if window_start > t1:
            _fill_zero_slots(contributions, t1, window_start, slot_width)

        window_seconds = (t2 - window_start).total_seconds()
        if window_seconds <= 0:
            continue
        rate_per_second = delta / window_seconds

        # Walk every 5-minute slot overlapping [window_start, t2).
        slot_cursor = _slot_aligned(window_start, slot_width)
        while slot_cursor < t2:
            slot_end = slot_cursor + slot_width
            overlap_start = max(window_start, slot_cursor)
            overlap_end = min(t2, slot_end)
            overlap_seconds = (overlap_end - overlap_start).total_seconds()
            if overlap_seconds > 0:
                contributions[slot_cursor] = (
                    contributions.get(slot_cursor, 0.0) + rate_per_second * overlap_seconds
                )
            slot_cursor = slot_end

    return contributions


def trapezoidal_jump_windows(
    raw_states: list[tuple[datetime, str]],
    max_minutes: int = TRAPEZOID_MAX_MINUTES,
) -> list[tuple[datetime, datetime]]:
    """Return ``(t2, window_start)`` for every rewrite-triggering event in an
    energy sensor's raw state history, in chronological order (ADR-014
    Amendment 2026-10-05, items 2 and 5; extended by Amendment 2026-10-06).

    A trigger is either a *real jump* — a transition between two valid
    numeric readings with a positive delta — or an *offline recovery*, i.e.
    the first valid reading after an offline stretch, **whatever its
    delta** (Amendment 2026-10-06: a full recalc zero-fills the whole
    outage, ADR-013 Decision 4, so the slot-timer path must rewrite back to
    it even when the counter did not move, otherwise the outage stays
    "no data" instead of 0). Zero-delta and counter-reset transitions
    between two directly consecutive valid readings, and the synthetic
    "now" continuation of ADR-013 (this function has no ``now`` parameter),
    are not triggers and never appear.

    ``window_start`` is the start of the window over which that jump's
    energy is distributed by ``trapezoidal_slot_contributions``:
    ``max(t1, t2 - max_minutes)`` for a normal jump, ``t1`` (uncapped) for
    an offline-recovery jump. The slot-timer path uses it to know how far
    back a newly arrived jump changes already-written slots. The values
    are exact timestamps, not slot-aligned.
    """
    max_window = timedelta(minutes=max_minutes)
    windows: list[tuple[datetime, datetime]] = []
    for t1, v1, t2, v2, was_offline in _find_transitions(raw_states):
        delta = max(0.0, v2 - v1)
        if t2 <= t1 or (delta == 0.0 and not was_offline):
            continue
        windows.append((t2, _distribution_window_start(t1, t2, delta, was_offline, max_window)))
    return windows


def recent_trigger_from(
    now: datetime,
    window: timedelta,
    max_lookback: timedelta,
    trigger_since: datetime | None = None,
) -> datetime:
    """Earliest ``t2`` that may still trigger an extension of the slot-timer
    rewrite range (the start of the *trigger window*, ADR-014 Amendment
    2026-10-06).

    Default ``now - window``: a trigger is applied by the ~4 consecutive
    cycles that run while it is inside that window. If ``trigger_since`` is
    given — the end time of the last cycle that completed, or ``now -
    max_lookback`` for the first cycle of a session — the window reaches back
    that far, so a trigger that arrived while no cycle was running is still
    caught. Never earlier than ``now - max_lookback`` (nothing older can
    change anything inside the bounded range) and never later than
    ``now - window`` (a recent or future ``trigger_since`` changes nothing).
    The raw-history fetch in history.py must reach at least this far back,
    which is why this is shared rather than recomputed there.
    """
    base = now - window
    if trigger_since is None:
        return base
    return min(base, max(trigger_since, now - max_lookback))


def recent_rewrite_start(
    jump_windows: list[tuple[datetime, datetime]],
    now: datetime,
    window: timedelta,
    max_lookback: timedelta,
    slot_minutes: int = 5,
    trigger_since: datetime | None = None,
) -> datetime:
    """Start of the slot-timer path's rewrite range (ADR-014 Amendment
    2026-10-05, items 1-4; trigger window made dynamic by Amendment
    2026-10-06).

    ``jump_windows`` is the concatenation of ``trapezoidal_jump_windows``
    over *all* energy-family sensors, so the result is a single global
    start applied to every sensor and series (item 3).

    - With no qualifying trigger (idle cycle, item 1) the result is exactly
      ``now - window`` — the pre-amendment behaviour, unaligned on purpose
      (the 15-vs-20-minute effect of that is a separate, undecided finding).
    - A trigger qualifies when it arrived inside the *trigger window*
      (``trigger_from <= t2 <= now``) and its distribution window starts
      before ``now - window``. Triggers older than that were already
      applied by earlier cycles and never extend the range (item 2).
      ``trigger_from`` is ``now - window`` by default. If ``trigger_since``
      is given — the end time of the last cycle that *completed*, or, for
      the first cycle of a session, ``now - max_lookback`` (a one-off
      catch-up) — the trigger window reaches back that far instead, so a
      trigger that arrived while the timer was not running (HA restart,
      suspended host, a failed cycle) is still applied. It never reaches
      back further than ``now - max_lookback`` (nothing older can change
      anything inside the bounded range) and is never later than
      ``now - window``, so a ``trigger_since`` that is recent (the normal
      5-minute cadence) or in the future leaves the default untouched.
    - The result is the earliest qualifying ``window_start``, rounded down
      to its slot start, so the whole first slot of the window is rewritten.
    - It is clamped to the slot-aligned ``now - max_lookback`` (item 4; an
      older gap is left to a full history recalc) and is never later than
      ``now - window``.
    """
    slot_width = timedelta(minutes=slot_minutes)
    base = now - window
    trigger_from = recent_trigger_from(now, window, max_lookback, trigger_since)
    start = base
    for t2, window_start in jump_windows:
        if not trigger_from <= t2 <= now or window_start >= base:
            continue
        start = min(start, _slot_aligned(window_start, slot_width))
    floor = min(_slot_aligned(now - max_lookback, slot_width), base)
    return max(start, floor)


def drop_open_slot(
    slot_values: list[tuple[datetime, float]],
    now: datetime,
    slot_minutes: int = 5,
) -> list[tuple[datetime, float]]:
    """Remove the still-open slot: Effy writes no statistic for it.

    ADR-016 Amendment 2026-10-16 (TASK-0007a; supersedes the provisional value
    of the 2026-10-06 amendment). The slot that contains ``now`` has only
    seconds of data behind it, and the recorder inserts its own row for every
    slot when the slot ends (``sensor.effy_*`` is recorded, ADR-017
    superseded). A row Effy inserted first would make that insert fail with
    a UNIQUE constraint error. Effy therefore only ever *updates* a row after
    the recorder's compile. The live state keeps carrying the last completed
    slot's value, because the live push uses the last slot written.

    ``slot_values`` is one entity's ``(slot_start, value)`` list in ascending
    slot order; the entry of the slot containing ``now`` is dropped, every
    other entry is kept as it is. Returns a new list; the input is never
    mutated.
    """
    open_slot = _slot_aligned(now, timedelta(minutes=slot_minutes))
    return [(slot, value) for slot, value in slot_values if slot != open_slot]


# Maximum number of consecutive missing slots that get bridged by linear
# interpolation (EffySmoothedSensor / history.py's `effy_*_smoothed`
# series, power-family INPUT sensors only). Not user-configurable — a
# fixed rule, same spirit as TRAPEZOID_MAX_MINUTES above. Two slots (10
# minutes at the default 5-minute slot width) is short enough that a
# straight line between the surrounding readings is still a reasonable
# estimate; a longer silence is left as a genuine gap rather than
# extrapolated across.
INTERPOLATION_MAX_GAP_SLOTS = 2


def interpolate_slot_gaps(
    slot_values: dict[datetime, float],
    slot_minutes: int = 5,
    max_gap_slots: int = INTERPOLATION_MAX_GAP_SLOTS,
) -> dict[datetime, float]:
    """Linearly interpolate short gaps in a sparse per-slot value series.

    ``slot_values`` is a sparse ``{slot_start: value}`` mapping — e.g. a
    MEASUREMENT/TOTAL-as-power sensor's compiled 5-minute ``mean`` values,
    which occasionally has a missing slot where the recorder simply never
    compiled a reading (a short connectivity blip, a slow-polling source,
    etc.). A *missing* slot is represented by its key being entirely
    absent, not by an explicit ``None``/NaN value — callers must drop
    None entries before calling this, the same convention
    trapezoidal_slot_contributions uses for offline detection above.

    For every pair of consecutive *known* slots (t1, v1) -> (t2, v2), if
    the number of missing slots strictly between them is between 1 and
    ``max_gap_slots`` (inclusive), each missing slot in between is filled
    with a linearly-interpolated value along the straight line from v1 to
    v2. A gap longer than ``max_gap_slots`` is left untouched entirely —
    bridging it would mean extrapolating a straight line across too long
    a silence to still be a reasonable guess, so it's better reported as
    genuinely missing than smoothed over.

    Returns a new dict containing every original entry plus the
    interpolated ones; ``slot_values`` itself is never mutated. Leading or
    trailing gaps (before the first, or after the last, known slot) are
    never filled — there is no second point to interpolate against.
    """
    if len(slot_values) < 2:
        return dict(slot_values)

    slot_width = timedelta(minutes=slot_minutes)
    known = sorted(slot_values.items())
    result: dict[datetime, float] = dict(slot_values)

    for (t1, v1), (t2, v2) in zip(known, known[1:]):
        steps = round((t2 - t1) / slot_width)
        gap_slots = steps - 1
        if gap_slots <= 0 or gap_slots > max_gap_slots:
            continue
        for i in range(1, steps):
            result[t1 + slot_width * i] = v1 + (v2 - v1) * (i / steps)

    return result


def effective_in_original_unit(
    entity_id: str,
    distribution: LossDistribution,
    original_unit: str,
) -> float:
    """Return the effective value for a sensor converted back to its original unit."""
    return _from_w(distribution.effective_values_w[entity_id], original_unit)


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

_DRAIN_SLOT = timedelta(minutes=5)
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


def _restore_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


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
        reading = _parse_energy_state(state)
        if reading is None or not math.isfinite(reading):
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


# ---------------------------------------------------------------------------
# Charge and discharge efficiency (ADR-023 decisions 3, 4, 5 and 7)
# ---------------------------------------------------------------------------
# The machine measures how much of the energy that enters the BMS on one side comes
# out on the other, in *pure* slots: slots in which only the two counters of one
# process flow (grid import and charge, or discharge and grid export). It is fed
# time-ordered slots of kWh and the sensors with flow in each slot; it reads no
# statistics and has no clock. ``run_feed`` is given ``now`` so that only slots old
# enough to be settled enter.

# A slot enters the machine only when it is this old (ADR-023 decision 3, ADR-018 D3):
# a late counter jump has redistributed its energy into earlier slots by then. The
# neighbours of a slot are settled too, because they enter before it is counted ◇.
EFF_VALIDATION_DELAY = DRAIN_VALIDATION_DELAY
# 5 % per kWh of gross input (ADR-023 decision 7): a measurement of x kWh multiplies
# what was there before by ``0.95 ** x``.
EFF_DECAY_PER_KWH = 0.95
# A counter whose energy in a slot is below this share of the slot's largest counter does not
# count as flowing in it.
EFF_SIGNIFICANT_SHARE = 0.05
# How many quiet slots in a row (see ``_quiet_slot``) a run bridges: a charge that stops and
# starts again within 15 minutes is one run (ADR-023 decision 4).
EFF_BRIDGE_MAX_SLOTS = 3

# The process of a pure slot. Not the published ``function`` of a source (ADR-021): that is
# a property of a counter, this is what the whole slot is doing.
EFF_KIND_CHARGE: Literal["charging"] = "charging"
EFF_KIND_DISCHARGE: Literal["discharging"] = "discharging"
EffKind = Literal["charging", "discharging"]


@dataclass(frozen=True)
class EffRoles:
    """The source entity IDs of the four counters; a role that is not set is ``None``."""

    grid_import: str | None = None
    discharge: str | None = None
    charge: str | None = None
    grid_export: str | None = None


@dataclass(frozen=True)
class EffSlot:
    """One slot of statistics, in kWh. ``active`` are the source entity IDs with flow in
    it, PV inputs included (ADR-018's reading). ``standby_kwh`` is the recorded standby
    power of the slot × 5 min, ``None`` when the slot has no standby statistic."""

    start: datetime
    active: frozenset[str]
    grid_import_kwh: float = 0.0
    discharge_kwh: float = 0.0
    charge_kwh: float = 0.0
    grid_export_kwh: float = 0.0
    standby_kwh: float | None = None


@dataclass(frozen=True)
class DecayedRatio:
    """A numerator and a denominator that fade at 5 % per kWh of gross input."""

    num: float = 0.0
    den: float = 0.0


def decay_add(ratio: DecayedRatio, gross_kwh: float, out: float, inp: float) -> DecayedRatio:
    """Add one measurement: ``f = 0.95 ** x``, ``N <- f*N + out``, ``D <- f*D + in``.

    ``gross_kwh`` (x) is the gross input energy that weighs the measurement; ``inp`` is
    the denominator's own addend (the gross input less standby for charge and
    discharge efficiency). The first measurement seeds the ratio (it fades 0).
    """
    f = EFF_DECAY_PER_KWH**gross_kwh
    return DecayedRatio(num=f * ratio.num + out, den=f * ratio.den + inp)


def ratio_value(ratio: DecayedRatio) -> float | None:
    """The estimate N / D as a fraction, or ``None`` before the first measurement."""
    return ratio.num / ratio.den if ratio.den > 0 else None


@dataclass(frozen=True)
class EffEstimate:
    """One efficiency: the decayed sums and what the sensor shows as attributes."""

    ratio: DecayedRatio = field(default_factory=DecayedRatio)
    # Σ gross input of the counted slots since the estimate began (ADR-023 decision 2).
    counted_kwh: float = 0.0
    # Pure runs that have counted at least one slot.
    counted_runs: int = 0
    # The last counted slot's own ratio (not the estimate) and where it ended.
    last_value: float | None = None
    last_end: datetime | None = None

    @property
    def value(self) -> float | None:
        return ratio_value(self.ratio)


@dataclass(frozen=True)
class EffRecord:
    """A processed slot, kept for two slots: its kind and what counting it needs.
    ``energy_in`` is the grid import (charge) or the discharge (discharge); ``energy_out``
    the charge or the grid export. Both are 0 for a slot that is not pure."""

    start: datetime
    kind: EffKind | None
    energy_in: float
    energy_out: float
    standby_kwh: float | None


@dataclass(frozen=True)
class RunState:
    """The whole state of the machine; every field is plain data (ADR-023 decision 9)."""

    charge: EffEstimate = field(default_factory=EffEstimate)
    discharge: EffEstimate = field(default_factory=EffEstimate)
    prev1: EffRecord | None = None  # the slot before the one being processed
    prev2: EffRecord | None = None  # and the one before that
    # The current pure run has already counted a slot (so ``counted_runs`` counts it once).
    run_counted: bool = False
    last_slot: datetime | None = None
    # The first slot this machine took since its state began; kept, saved and restored.
    first_slot: datetime | None = None
    # The smallest step of each counter in kWh (source entity ID -> step), learned from the
    # counters' own jumps. A slot whose input is not larger than the step is not a
    # measurement: it is one tick of the counter, or less, spread over a gap.
    resolution: Mapping[str, float] = field(default_factory=dict)
    # How many slots in a row, up to the last one, the run has bridged as quiet, and the
    # energy each counter moved in them (at most one resolution step, see ``_quiet_slot``).
    bridged: int = 0
    bridge_kwh: Mapping[str, float] = field(default_factory=dict)


def run_keep_estimates(rebuilt: RunState, previous: RunState | None) -> RunState:
    """``rebuilt``, with the charge or discharge estimate of ``previous`` where the replay
    counted nothing for it, and the resolution of each counter that the replay learned none for
    (ADR-023 decisions 9 and 15: the battery's crossings need it, and it is the value from
    before the recalculation or nothing)."""
    if previous is None:
        return rebuilt
    charge, discharge = rebuilt.charge, rebuilt.discharge
    if charge.value is None and previous.charge.value is not None:
        charge = previous.charge
    if discharge.value is None and previous.discharge.value is not None:
        discharge = previous.discharge
    resolution = {**previous.resolution, **rebuilt.resolution}
    if (
        charge is rebuilt.charge
        and discharge is rebuilt.discharge
        and resolution == dict(rebuilt.resolution)
    ):
        return rebuilt
    return replace(rebuilt, charge=charge, discharge=discharge, resolution=resolution)


def run_learn_resolution(state: RunState, steps: Mapping[str, float]) -> RunState:
    """The state with the smaller of each known and each newly seen counter step."""
    merged = dict(state.resolution)
    for source, step in steps.items():
        if step > 0.0:
            merged[source] = min(step, merged.get(source, step))
    return state if merged == dict(state.resolution) else replace(state, resolution=merged)


def _significant_flow(slot: EffSlot, roles: EffRoles) -> frozenset[str]:
    """The sensors with flow in ``slot``, without a counter whose energy is a small share of
    the slot's largest counter: that is a late tick of the counter redistributed over a
    gap (ADR-023 decision 4), not a flow. Other sensors (PV inputs) stay."""
    energies = {
        roles.grid_import: slot.grid_import_kwh,
        roles.discharge: slot.discharge_kwh,
        roles.charge: slot.charge_kwh,
        roles.grid_export: slot.grid_export_kwh,
    }
    top = max(energies.values())
    if top <= 0.0:
        return slot.active
    return frozenset(
        eid
        for eid in slot.active
        if eid not in energies or energies[eid] >= EFF_SIGNIFICANT_SHARE * top
    )


def classify_slot(active: Iterable[str], roles: EffRoles) -> EffKind | None:
    """``charging`` only when exactly the grid import and charge counters are active,
    ``discharging`` only when exactly the discharge and grid export counters are;
    anything else (a PV input, another counter, nothing, an unset role) is ``None``."""
    flow = frozenset(active)
    if roles.grid_import and roles.charge and flow == {roles.grid_import, roles.charge}:
        return EFF_KIND_CHARGE
    if roles.discharge and roles.grid_export and flow == {roles.discharge, roles.grid_export}:
        return EFF_KIND_DISCHARGE
    return None


def _eff_record(slot: EffSlot, kind: EffKind | None) -> EffRecord:
    if kind == EFF_KIND_CHARGE:
        return EffRecord(slot.start, kind, slot.grid_import_kwh, slot.charge_kwh, slot.standby_kwh)
    if kind == EFF_KIND_DISCHARGE:
        return EffRecord(
            slot.start, kind, slot.discharge_kwh, slot.grid_export_kwh, slot.standby_kwh
        )
    return EffRecord(slot.start, None, 0.0, 0.0, slot.standby_kwh)


def _eff_count(
    estimate: EffEstimate, record: EffRecord, new_run: bool, resolution: float = 0.0
) -> EffEstimate | None:
    """The estimate with ``record`` counted, or ``None`` when it does not count: no
    standby statistic, an input not larger than the standby energy (decision 5), or an
    input not larger than the counter's resolution (less than one tick measures nothing)."""
    standby = record.standby_kwh
    if standby is None or record.energy_in <= standby or record.energy_in <= resolution:
        return None
    net = record.energy_in - standby
    return EffEstimate(
        ratio=decay_add(estimate.ratio, record.energy_in, record.energy_out, net),
        counted_kwh=estimate.counted_kwh + record.energy_in,
        counted_runs=estimate.counted_runs + (1 if new_run else 0),
        last_value=record.energy_out / net,
        last_end=record.start + _DRAIN_SLOT,
    )


def _quiet_slot(
    slot: EffSlot,
    flow: frozenset[str],
    roles: EffRoles,
    resolution: Mapping[str, float],
    spent: Mapping[str, float],
) -> Mapping[str, float] | None:
    """The energy each counter has moved in the bridge once ``slot`` is in it, or ``None``
    when the slot cannot be bridged (ADR-023 decision 4).

    A bridged slot is one in which a counter moved and nothing else flows, and all of the
    bridge (this slot and the ones bridged before it, ``spent``) holds at most one
    resolution step of each counter: the end or the start of a burst, as the counters
    only tick, not a charge. A counter whose resolution is unknown must not have moved at
    all, so without it nothing is bridged; a slot in which nothing moves is idle and ends
    the run.
    """
    counters = {
        eid: energy
        for eid, energy in (
            (roles.grid_import, slot.grid_import_kwh),
            (roles.discharge, slot.discharge_kwh),
            (roles.charge, slot.charge_kwh),
            (roles.grid_export, slot.grid_export_kwh),
        )
        if eid is not None
    }
    if not flow or any(eid not in counters for eid in flow):
        return None  # nothing moves at all, or a PV input or an EPS sensor flows
    total = {eid: spent.get(eid, 0.0) + energy for eid, energy in counters.items()}
    if any(energy > resolution.get(eid, 0.0) for eid, energy in total.items()):
        return None
    return total


def run_step(state: RunState, slot: EffSlot, roles: EffRoles) -> RunState:
    """The one transition of the machine: a slot that has settled enters.

    Slots must arrive in time order; one at or before the last processed slot is
    ignored (each slot counts once). A slot that does not directly follow the last one
    ends the run (an offline gap or a slot without statistics). The slot *before* the
    new one is counted when it and both its neighbours are of one kind, which is what
    leaves the first and the last slot of a run out (decision 4). A quiet slot inside a
    run (at most ``EFF_BRIDGE_MAX_SLOTS`` in a row, see ``_quiet_slot``) takes the kind of
    the run, so a charge that stops and starts again within minutes stays one run; it
    counts nothing itself.
    """
    if state.last_slot is not None and slot.start <= state.last_slot:
        return state
    prev1, prev2, run_counted = state.prev1, state.prev2, state.run_counted
    bridged, bridge_kwh = state.bridged, state.bridge_kwh
    if state.last_slot is None or slot.start != state.last_slot + _DRAIN_SLOT:
        prev1 = prev2 = None
        run_counted = False
        bridged, bridge_kwh = 0, {}
    flow = _significant_flow(slot, roles)
    kind = classify_slot(flow, roles)
    spent = (
        _quiet_slot(slot, flow, roles, state.resolution, bridge_kwh)
        if kind is None
        and prev1 is not None
        and prev1.kind is not None
        and bridged < EFF_BRIDGE_MAX_SLOTS
        else None
    )
    if spent is not None and prev1 is not None:
        kind = prev1.kind
        bridged, bridge_kwh = bridged + 1, spent
    else:
        bridged, bridge_kwh = 0, {}
    charge, discharge = state.charge, state.discharge
    if kind is None or prev1 is None or prev1.kind != kind:
        run_counted = False  # no run, or a new one begins
    if kind is not None and prev1 is not None and prev2 is not None:
        if prev1.kind == kind and prev2.kind == kind:
            current = charge if kind == EFF_KIND_CHARGE else discharge
            source = roles.grid_import if kind == EFF_KIND_CHARGE else roles.discharge
            counted = _eff_count(
                current,
                prev1,
                new_run=not run_counted,
                resolution=state.resolution.get(source or "", 0.0),
            )
            if counted is not None:
                run_counted = True
                if kind == EFF_KIND_CHARGE:
                    charge = counted
                else:
                    discharge = counted
    return RunState(
        charge=charge,
        discharge=discharge,
        prev1=_eff_record(slot, kind),
        prev2=prev1,
        run_counted=run_counted,
        last_slot=slot.start,
        first_slot=state.first_slot if state.first_slot is not None else slot.start,
        resolution=state.resolution,
        bridged=bridged,
        bridge_kwh=bridge_kwh,
    )


def run_feed(
    state: RunState,
    slots: Iterable[EffSlot],
    roles: EffRoles,
    now: datetime,
    delay: timedelta = EFF_VALIDATION_DELAY,
) -> RunState:
    """Feed time-ordered slots; only those at least ``delay`` old at ``now`` enter.

    A slot that is too young stops the feed (every later one is younger): it enters
    at a later call, so feeding slot by slot or in batches gives the same result.
    """
    cutoff = now - delay
    for slot in sorted(slots, key=lambda s: s.start):
        if slot.start > cutoff:
            break
        state = run_step(state, slot, roles)
    return state


def _estimate_data(estimate: EffEstimate) -> dict[str, Any]:
    return {
        "num": estimate.ratio.num,
        "den": estimate.ratio.den,
        "counted_kwh": estimate.counted_kwh,
        "counted_runs": estimate.counted_runs,
        "last_value": estimate.last_value,
        "last_end": estimate.last_end.isoformat() if estimate.last_end else None,
    }


def _record_data(record: EffRecord | None) -> dict[str, Any] | None:
    if record is None:
        return None
    return {
        "start": record.start.isoformat(),
        "kind": record.kind,
        "energy_in": record.energy_in,
        "energy_out": record.energy_out,
        "standby_kwh": record.standby_kwh,
    }


def run_restore_data(state: RunState) -> dict[str, Any]:
    """The whole state as plain JSON types: decayed sums and attributes of both
    estimates, the classification of the last two slots and the run flag."""
    return {
        EFF_KIND_CHARGE: _estimate_data(state.charge),
        EFF_KIND_DISCHARGE: _estimate_data(state.discharge),
        "prev1": _record_data(state.prev1),
        "prev2": _record_data(state.prev2),
        "run_counted": state.run_counted,
        "last_slot": state.last_slot.isoformat() if state.last_slot else None,
        "first_slot": state.first_slot.isoformat() if state.first_slot else None,
        "resolution": dict(state.resolution),
        "bridged": state.bridged,
        "bridge_kwh": dict(state.bridge_kwh),
    }


def _restore_number(value: Any, *, minimum: float = 0.0) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if number == number and number >= minimum and number != float("inf") else None


def _estimate_from_data(data: Any) -> EffEstimate | None:
    if not isinstance(data, Mapping):
        return None
    num, den = _restore_number(data.get("num")), _restore_number(data.get("den"))
    kwh = _restore_number(data.get("counted_kwh"))
    runs = data.get("counted_runs")
    if num is None or den is None or kwh is None:
        return None
    if isinstance(runs, bool) or not isinstance(runs, int) or runs < 0:
        return None
    last_value = data.get("last_value")
    return EffEstimate(
        ratio=DecayedRatio(num, den),
        counted_kwh=kwh,
        counted_runs=runs,
        last_value=_restore_number(last_value, minimum=-float("inf")),
        last_end=_restore_time(data.get("last_end")),
    )


def _record_from_data(data: Any) -> EffRecord | None | Literal[False]:
    """The record, ``None`` for no record, ``False`` for unusable data."""
    if data is None:
        return None
    if not isinstance(data, Mapping):
        return False
    start = _restore_time(data.get("start"))
    kind = data.get("kind")
    energy_in, energy_out = (
        _restore_number(data.get("energy_in")),
        _restore_number(data.get("energy_out")),
    )
    standby = data.get("standby_kwh")
    if start is None or kind not in (EFF_KIND_CHARGE, EFF_KIND_DISCHARGE, None):
        return False
    if energy_in is None or energy_out is None:
        return False
    if standby is not None and _restore_number(standby) is None:
        return False
    return EffRecord(
        start, kind, energy_in, energy_out, None if standby is None else float(standby)
    )


def run_state_from_restore(data: Mapping[str, Any]) -> RunState | None:
    """The state to continue from, or ``None`` when ``data`` is unusable (the caller
    then starts from nothing, which is correct: nothing was counted yet)."""
    charge = _estimate_from_data(data.get(EFF_KIND_CHARGE))
    discharge = _estimate_from_data(data.get(EFF_KIND_DISCHARGE))
    prev1, prev2 = _record_from_data(data.get("prev1")), _record_from_data(data.get("prev2"))
    last_slot = _restore_time(data.get("last_slot"))
    run_counted = data.get("run_counted")
    if charge is None or discharge is None or last_slot is None:
        return None
    if prev1 is False or prev2 is False or not isinstance(run_counted, bool):
        return None
    if prev1 is None and prev2 is not None:
        return None  # the two records are the last two slots: a hole in them is nonsense
    raw_resolution = data.get("resolution")
    resolution: dict[str, float] = {}
    if isinstance(raw_resolution, Mapping):
        for source, step in raw_resolution.items():
            number = _restore_number(step)
            if isinstance(source, str) and number is not None and number > 0.0:
                resolution[source] = number
    # Absent in data saved before ADR-023 decision 4; unusable data is no bridge.
    raw_bridged, raw_spent = data.get("bridged", 0), data.get("bridge_kwh")
    bridged, bridge_kwh = 0, {}
    if isinstance(raw_bridged, int) and not isinstance(raw_bridged, bool) and raw_bridged > 0:
        spent = {
            source: number
            for source, value in (raw_spent.items() if isinstance(raw_spent, Mapping) else ())
            if isinstance(source, str) and (number := _restore_number(value)) is not None
        }
        bridged, bridge_kwh = min(raw_bridged, EFF_BRIDGE_MAX_SLOTS), spent
    return RunState(
        resolution=resolution,
        charge=charge,
        discharge=discharge,
        prev1=prev1,
        prev2=prev2,
        run_counted=run_counted,
        last_slot=last_slot,
        first_slot=_restore_time(data.get("first_slot")),
        bridged=bridged,
        bridge_kwh=bridge_kwh,
    )


# ---------------------------------------------------------------------------
# Loss fit (ADR-030 decision 5)
# ---------------------------------------------------------------------------
# Per input (each PV string, grid import, battery discharge) and per output (charge, export) a
# loss factor ``a`` and a constant loss ``c`` of the balance
#   sum_i (a_i x_i - c_i) = sum_o (y_o / a_o + c_o) + standby
# which, with b_o = 1 / a_o, is linear in the unknowns. The machine accumulates the normal
# equations X'X and X'z of the slots with decay (ADR-023 decision 7) and per day, solves the
# bounded least squares on them with numpy (``loss_bounded_solve``, a bounded-variable active
# set) and bootstraps whole days for the intervals. The fits are measured, never applied.
# Pure: no clock, no reading of statistics; the slot rows are the caller's to supply.
#
# Two stages (ADR-030 Amendment 2026-12-21, TASK-0065). Each slot goes to one stage by its PV
# activity: a slot in which no PV input is above 0 W (after the noise cut-off) is a stage 1 slot,
# one with at least one PV input above 0 W a stage 2 slot. Stage 1 fits the elements that are
# not PV inputs on the stage 1 slots alone; its result is pinned. Stage 2 accumulates the
# normal equations of all columns of its slots and fits the PV inputs with the pinned columns
# substituted as known constants: ``G_FF x_F = m_F - G_FP x_P``. A PV input has a loss factor
# ``a`` and no constant loss ``c``: stage 2 optimises its noise offset instead
# (``_LossProblem``, Amendment 2026-12-21). An element that stage 1 has no fit for is not pinned
# and is fitted in stage 2 with the PV inputs, so a state without any stage 1 slot gives the
# joint fit of all slots (PV constants aside).

# A slot is 5 minutes of the powers it carries.
_LOSS_SLOT_HOURS = _DRAIN_SLOT.total_seconds() / 3600.0
# Fades at 5 % per kWh of gross input, like ``EFF_DECAY_PER_KWH`` (ADR-023 decision 7).
LOSS_DECAY_PER_KWH = 0.95
# Resamples of the day bootstrap and the share of them the interval keeps.
LOSS_RESAMPLES = 200
LOSS_INTERVAL_LEVEL = 0.95
# A value this close to its bound counts as sitting at it.
_LOSS_BOUND_TOLERANCE = 1e-9
_LOSS_STATE_VERSION = 2
# The stored state of the single joint fit (before the two stages) cannot be split by stage.
_LOSS_STATE_VERSION_JOINT = 1
LOSS_STAGE_NON_PV = 1
LOSS_STAGE_PV = 2

FloatArray = NDArray[np.float64]
LossPair = tuple[str, str]


@dataclass(frozen=True)
class LossSlot:
    """One slot of the balance, every value a mean power in W of the slot (the caller has
    left heating bursts out). ``inputs`` are the noise-deducted PV strings, the grid import
    and the battery discharge by entity ID, ``outputs`` the charge and the export, and
    ``standby`` the virtual output (ADR-018). An element is active in the slot above 0 W.
    ``pv`` names the PV inputs among ``inputs``; the slot has a PV contribution, and is a
    stage 2 slot, when one of them is above 0 W. Without ``pv`` every slot is a stage 1 slot."""

    start: datetime
    inputs: Mapping[str, float]
    outputs: Mapping[str, float]
    standby: float
    pv: frozenset[str] = frozenset()

    @property
    def pv_contribution(self) -> bool:
        return any(self.inputs.get(name, 0.0) > 0.0 for name in self.pv)


@dataclass(frozen=True)
class LossDay:
    """The sufficient statistics of one day, faded by the slots after them inside the day.
    ``end_gross`` is the gross input energy (kWh) the machine had taken when the day last
    changed; what came after it fades the day further."""

    date: str
    gram: Mapping[LossPair, float]
    moment: Mapping[str, float]
    slots: int
    end_gross: float


@dataclass(frozen=True)
class LossStage:
    """The accumulated sums of one stage: X'X (``gram``, pairs in sorted order, upper
    triangle), X'z (``moment``) and z'z (``zz``) of its decayed slots; ``counts`` the slots each
    element was active in; ``gross`` the gross input energy (kWh) it has taken; ``days`` the
    same sums per day, undecayed across days. The fade of a stage runs on its own gross."""

    gram: Mapping[LossPair, float] = field(default_factory=dict)
    moment: Mapping[str, float] = field(default_factory=dict)
    zz: float = 0.0
    counts: Mapping[str, int] = field(default_factory=dict)
    gross: float = 0.0
    days: tuple[LossDay, ...] = ()


@dataclass(frozen=True)
class LossState:
    """The whole state of the machine; every field is plain data. Columns are named
    ``a:<id>`` and ``c:<id>`` for an input, ``b:<id>`` (``1 / a``) and ``c:<id>`` for an
    output. ``gram``, ``moment``, ``zz``, ``counts``, ``gross`` and ``days`` are the sums of
    stage 1 (the slots without a PV contribution); the ``pv_`` fields are the same sums of
    stage 2 (the slots with one), over all columns of those slots. ``decay`` is the factor per
    kWh of gross input (1 fades nothing)."""

    gram: Mapping[LossPair, float] = field(default_factory=dict)
    moment: Mapping[str, float] = field(default_factory=dict)
    zz: float = 0.0
    counts: Mapping[str, int] = field(default_factory=dict)
    gross: float = 0.0
    days: tuple[LossDay, ...] = ()
    last_slot: datetime | None = None
    decay: float = LOSS_DECAY_PER_KWH
    pv_gram: Mapping[LossPair, float] = field(default_factory=dict)
    pv_moment: Mapping[str, float] = field(default_factory=dict)
    pv_zz: float = 0.0
    pv_counts: Mapping[str, int] = field(default_factory=dict)
    pv_gross: float = 0.0
    pv_days: tuple[LossDay, ...] = ()
    pv_inputs: tuple[str, ...] = ()


@dataclass(frozen=True)
class LossFit:
    """A fit: ``parameters`` by ``a:<id>`` and ``c:<id>`` for every element that has one (a PV
    input has an ``a`` and no ``c``), the parameters ``at_bound``, the ``residual`` sum of
    squares in W² (both stages added) and the slots each element rests on. An output's ``a`` is
    ``1 / b``; an unconstrained ``b`` of 0 or less is NaN. ``stages`` says by element which
    stage its parameters come from: 1 for an element fitted on the slots without a PV
    contribution (and pinned in stage 2), 2 for a PV input and for an element that stage 1 has
    no fit for. ``offsets`` is the fitted noise offset in W of each PV input that stage 2 has
    optimised one for (``o:<id>`` in ``at_bound`` says it sits at 0 or at the gate)."""

    parameters: Mapping[str, float]
    at_bound: frozenset[str]
    residual: float
    slots: Mapping[str, int]
    stages: Mapping[str, int] = field(default_factory=dict)
    offsets: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class LossInterval:
    """The percentile interval of one parameter over the resamples, and the share of the
    resamples in which it sat at its bound."""

    low: float
    high: float
    bound_share: float


def loss_bounded_solve(
    gram: FloatArray, moment: FloatArray, lower: FloatArray, upper: FloatArray
) -> FloatArray:
    """Minimise ``|z - Xx|²`` for ``lower <= x <= upper`` given only ``gram = X'X`` and
    ``moment = X'z``: the bounded-variable active set of Stark and Parker. A lower bound of
    ``-inf`` makes the variable free from the start, an upper bound may be infinite. A
    singular problem solves to the minimum norm on the free variables."""
    n = len(moment)
    x = np.where(np.isfinite(lower), lower, 0.0).astype(np.float64)
    at_upper = np.zeros(n, dtype=bool)
    free = ~np.isfinite(lower)
    if free.any():
        x = _loss_free_steps(gram, moment, lower, upper, x, free, at_upper)
    tolerance = 1e-9 * max(1.0, float(np.abs(gram).max(initial=0.0)))
    stuck = np.zeros(n, dtype=bool)
    for _ in range(50 * n + 50):
        slope = moment - gram @ x
        wanted = np.where(~free & ~at_upper, slope, np.where(at_upper, -slope, 0.0))
        wanted[stuck] = 0.0
        entering = int(np.argmax(wanted))
        if wanted[entering] <= tolerance:
            break
        before = x.copy()
        was_upper = bool(at_upper[entering])
        free[entering] = True
        at_upper[entering] = False
        x = _loss_free_steps(gram, moment, lower, upper, x, free, at_upper)
        if np.array_equal(x, before):
            # No progress (a singular problem): leave the variable where it is.
            free[entering] = False
            at_upper[entering] = was_upper
            stuck[entering] = True
        else:
            stuck[:] = False
    return x


def _loss_free_steps(
    gram: FloatArray,
    moment: FloatArray,
    lower: FloatArray,
    upper: FloatArray,
    x: FloatArray,
    free: NDArray[np.bool_],
    at_upper: NDArray[np.bool_],
) -> FloatArray:
    """Solve on the free variables, walking back to the first bound a variable crosses and
    fixing it there, until the solution is inside the bounds."""
    for _ in range(4 * len(x) + 4):
        fixed = ~free
        target = x.copy()
        if free.any():
            rhs = moment[free] - gram[np.ix_(free, fixed)] @ x[fixed]
            target[free] = np.linalg.lstsq(gram[np.ix_(free, free)], rhs, rcond=None)[0]
        below = free & (target < lower)
        above = free & (target > upper)
        if not (below | above).any():
            return target
        crossing = np.flatnonzero(below | above)
        bound = np.where(below, lower, upper)
        fractions = (bound[crossing] - x[crossing]) / (target[crossing] - x[crossing])
        step = float(np.clip(fractions.min(), 0.0, 1.0))
        x = x + step * (target - x)
        for j, fraction in zip(crossing, fractions, strict=True):
            if fraction <= step + 1e-12:
                x[j] = bound[j]
                free[j] = False
                at_upper[j] = bool(above[j])
    return x


def _loss_element(column: str) -> str:
    return column.split(":", 1)[1]


def _loss_columns(slot: LossSlot) -> dict[str, float]:
    """The row of the design matrix of a slot: an element's constant counts as ``-1`` in the
    slots where it is active (above 0 W), an input's factor as ``x``, an output's as ``-y``."""
    row: dict[str, float] = {}
    for name, power in slot.inputs.items():
        if power > 0.0:
            row[f"a:{name}"] = power
            row[f"c:{name}"] = -1.0
    for name, power in slot.outputs.items():
        if power > 0.0:
            row[f"b:{name}"] = -power
            row[f"c:{name}"] = -1.0
    return row


def _loss_add(
    gram: Mapping[LossPair, float],
    moment: Mapping[str, float],
    fade: float,
    row: Mapping[str, float],
    target: float,
) -> tuple[dict[LossPair, float], dict[str, float]]:
    """``fade`` times the sums, plus the row's outer product and its product with ``target``."""
    new_gram = {pair: fade * value for pair, value in gram.items()}
    new_moment = {name: fade * value for name, value in moment.items()}
    names = sorted(row)
    for i, p in enumerate(names):
        new_moment[p] = new_moment.get(p, 0.0) + row[p] * target
        for q in names[i:]:
            new_gram[(p, q)] = new_gram.get((p, q), 0.0) + row[p] * row[q]
    return new_gram, new_moment


def loss_step(state: LossState, slot: LossSlot) -> LossState:
    """Take one slot (ADR-030 decision 5): slots must come in time order, and one that is
    not after the last one taken is ignored, so a replay is harmless. A slot with no input
    active is not part of the balance. The sums fade by ``0.95 ** x`` for the ``x`` kWh of
    gross input of the slot (ADR-023 decision 7), those of the slot's day with them."""
    if state.last_slot is not None and slot.start <= state.last_slot:
        return state
    if not slot.pv <= set(state.pv_inputs):
        state = replace(state, pv_inputs=tuple(sorted(set(state.pv_inputs) | slot.pv)))
    row = _loss_columns(slot)
    if not any(column.startswith("a:") for column in row):
        return replace(state, last_slot=slot.start)
    if slot.pv_contribution:
        stage = _loss_stage_add(_loss_stage_two(state), state.decay, slot, row)
        return replace(
            state,
            pv_gram=stage.gram,
            pv_moment=stage.moment,
            pv_zz=stage.zz,
            pv_counts=stage.counts,
            pv_gross=stage.gross,
            pv_days=stage.days,
            last_slot=slot.start,
        )
    stage = _loss_stage_add(_loss_stage_one(state), state.decay, slot, row)
    return replace(
        state,
        gram=stage.gram,
        moment=stage.moment,
        zz=stage.zz,
        counts=stage.counts,
        gross=stage.gross,
        days=stage.days,
        last_slot=slot.start,
    )


def _loss_stage_one(state: LossState) -> LossStage:
    return LossStage(state.gram, state.moment, state.zz, state.counts, state.gross, state.days)


def _loss_stage_two(state: LossState) -> LossStage:
    return LossStage(
        state.pv_gram,
        state.pv_moment,
        state.pv_zz,
        state.pv_counts,
        state.pv_gross,
        state.pv_days,
    )


def _loss_stage_add(
    stage: LossStage, decay: float, slot: LossSlot, row: Mapping[str, float]
) -> LossStage:
    """``stage`` with the slot taken: its sums fade by ``decay ** x`` for the ``x`` kWh of gross
    input of the slot, those of the slot's day with them."""
    gross_kwh = sum(p for p in slot.inputs.values() if p > 0.0) * _LOSS_SLOT_HOURS / 1000.0
    fade = decay**gross_kwh
    gram, moment = _loss_add(stage.gram, stage.moment, fade, row, slot.standby)
    counts = dict(stage.counts)
    for element in {_loss_element(column) for column in row}:
        counts[element] = counts.get(element, 0) + 1
    gross = stage.gross + gross_kwh
    date = slot.start.date().isoformat()
    days = list(stage.days)
    if days and days[-1].date == date:
        today = days.pop()
        day_gram, day_moment = _loss_add(today.gram, today.moment, fade, row, slot.standby)
        days.append(LossDay(date, day_gram, day_moment, today.slots + 1, gross))
    else:
        day_gram, day_moment = _loss_add({}, {}, 1.0, row, slot.standby)
        days.append(LossDay(date, day_gram, day_moment, 1, gross))
    return LossStage(gram, moment, fade * stage.zz + slot.standby**2, counts, gross, tuple(days))


def loss_feed(state: LossState, slots: Iterable[LossSlot]) -> LossState:
    """Feed slots in time order; chunks give the same state as one go."""
    for slot in slots:
        state = loss_step(state, slot)
    return state


def loss_prune(state: LossState, max_days: int) -> LossState:
    """``state`` with the sums per day of at most the newest ``max_days`` days of each stage, so
    that the saved state does not grow without end; only the intervals read them, the
    accumulated sums keep every slot. Days are counted per stage, not by the calendar: a
    stage that got no slot for a while keeps its days."""
    keep = max(max_days, 1)
    if len(state.days) <= keep and len(state.pv_days) <= keep:
        return state
    return replace(state, days=state.days[-keep:], pv_days=state.pv_days[-keep:])


def _loss_system(
    gram: Mapping[LossPair, float],
    moment: Mapping[str, float],
    columns: Sequence[str],
) -> tuple[FloatArray, FloatArray]:
    """The dense ``X'X`` and ``X'z`` of the given columns."""
    size = len(columns)
    matrix = np.zeros((size, size))
    vector = np.zeros(size)
    for i, p in enumerate(columns):
        vector[i] = moment.get(p, 0.0)
        for j in range(i, size):
            matrix[i, j] = matrix[j, i] = gram.get((p, columns[j]), 0.0)
    return matrix, vector


def _loss_bounds(columns: Sequence[str], bounded: bool = True) -> tuple[FloatArray, FloatArray]:
    """``0 <= a <= 1``, ``c >= 0`` and ``b = 1 / a >= 1``. Unbounded, the factors and constants
    of every element are free but ``b`` keeps its bound: free, every factor shrinks towards 0
    (the standby is the only fixed term and is a few watts) and the fit says nothing."""
    lower = np.array(
        [1.0 if column.startswith("b:") else (0.0 if bounded else -np.inf) for column in columns]
    )
    upper = np.array([1.0 if bounded and column.startswith("a:") else np.inf for column in columns])
    return lower, upper


def _loss_public(column: str) -> str:
    return "a:" + _loss_element(column) if column.startswith("b:") else column


def _loss_value(column: str, value: float) -> float:
    if not column.startswith("b:"):
        return value
    return 1.0 / value if value > 0.0 else math.nan


def _loss_at_bound(column: str, value: float) -> bool:
    lower, upper = _loss_bounds([column])
    return bool(
        abs(value - lower[0]) <= _LOSS_BOUND_TOLERANCE
        or abs(value - upper[0]) <= _LOSS_BOUND_TOLERANCE
    )


def _loss_columns_of(stage: LossStage | LossState) -> list[str]:
    """The columns that have a fit: those of the elements that were ever active. A state gives
    those of stage 1."""
    gram = stage.gram
    return sorted({column for pair in gram for column in pair})


# What the optimisation of a PV input's noise offset in stage 2 looks at: the points of the grid
# over the range of the shift, the steps of the golden-section search around the best of them,
# and the sweeps over all searched inputs (the offsets of two inputs are coupled through the
# balance, so each is searched in turn with the others held).
LOSS_OFFSET_GRID = 17
LOSS_OFFSET_REFINE = 14
LOSS_OFFSET_SWEEPS = 3
# A shift of an offset must lower the residual by this share of the residual at the learned offset
# to count: the offsets of strings that are active together are only weakly told apart, and a
# search that took any gain would wander along that ridge.
LOSS_OFFSET_MIN_GAIN = 1e-3
# The same for a resample of the bootstrap, around the point estimate (the shift of an offset is
# searched in the window ``LOSS_OFFSET_WINDOW`` of its range on both sides of the estimate).
_LOSS_RESAMPLE_GRID = 7
_LOSS_RESAMPLE_REFINE = 8
_LOSS_RESAMPLE_SWEEPS = 1
_LOSS_RESAMPLE_WINDOW = 0.5
# An offset this close (W) to 0 or to the gate counts as sitting at it.
_LOSS_OFFSET_TOLERANCE = 1e-3
_GOLDEN = (math.sqrt(5.0) - 1.0) / 2.0


class _LossProblem:
    """One stage's bounded least squares on its normal equations, with the pinned columns
    substituted as constants and, for the PV inputs, the noise offset as a parameter.

    A PV input's column is ``x(o) = max(0, r - o)`` above its gate, which is linear in the offset
    for ``o <= gate``: with the sums taken at the offset ``o0`` the slots were deducted with,
    ``x(o) = x(o0) + shift * (-active)`` where ``shift = o - o0`` and ``-active`` is the ``c``
    column of the input (``-1`` in the slots it is active in). So the ``c`` column of a PV input
    is not a parameter (a constant loss ``c >= 0`` cannot take the sign of a too low offset or
    the place of a too high one): it only carries the shift, and the PV input's ``a`` column
    is ``a:<id>`` plus ``shift`` times ``c:<id>``. ``solve(shifts)`` is the bounded problem for
    given shifts, ``search`` the shifts that minimise its residual. ``zz`` may be ``0`` (a
    resample has no ``z'z``): only differences of the objective are looked at then."""

    def __init__(
        self,
        columns: Sequence[str],
        gram: FloatArray,
        moment: FloatArray,
        zz: float,
        pinned: Mapping[str, float],
        pv_inputs: Collection[str],
        ranges: Mapping[str, tuple[float, float]],
        bounded: bool,
    ) -> None:
        self.columns = list(columns)
        index = {column: i for i, column in enumerate(self.columns)}
        self.gram, self.moment, self.zz = gram, moment, zz
        self.fixed = np.zeros(len(self.columns))
        for column, value in pinned.items():
            if column in index:
                self.fixed[index[column]] = value
        held = {column for column in pinned if column in index}
        dropped = {f"c:{pv}" for pv in pv_inputs}
        self.free = [c for c in self.columns if c not in held and c not in dropped]
        self.lower, self.upper = _loss_bounds(self.free, bounded)
        self.index = index
        # the searched inputs: both columns present and a range of shifts to look in
        self.ranges = {
            pv: bounds
            for pv, bounds in ranges.items()
            if bounded and f"a:{pv}" in self.free and f"c:{pv}" in index and bounds[0] < bounds[1]
        }

    def _design(self, shifts: Mapping[str, float]) -> FloatArray:
        transform = np.zeros((len(self.columns), len(self.free)))
        for j, column in enumerate(self.free):
            transform[self.index[column], j] = 1.0
            pv = column[2:] if column.startswith("a:") else None
            if pv is not None and pv in self.ranges and shifts.get(pv):
                transform[self.index[f"c:{pv}"], j] = shifts[pv]
        return transform

    def solve(self, shifts: Mapping[str, float]) -> tuple[FloatArray, float]:
        """The solution on the free columns and the unclamped ``z'z - 2 m'x + x'Gx``."""
        if not self.free:
            x = self.fixed
            return np.zeros(0), self.zz - 2.0 * float(self.moment @ x) + float(x @ self.gram @ x)
        transform = self._design(shifts)
        rhs = transform.T @ (self.moment - self.gram @ self.fixed)
        theta = loss_bounded_solve(transform.T @ self.gram @ transform, rhs, self.lower, self.upper)
        x = transform @ theta + self.fixed
        objective = self.zz - 2.0 * float(self.moment @ x) + float(x @ self.gram @ x)
        return theta, objective

    def search(
        self,
        start: Mapping[str, float] | None = None,
        window: float | None = None,
        grid: int = LOSS_OFFSET_GRID,
        refine: int = LOSS_OFFSET_REFINE,
        sweeps: int = LOSS_OFFSET_SWEEPS,
        gain: float | None = None,
    ) -> dict[str, float]:
        """Coordinate descent over the searched inputs: for each, the best of a grid over its
        range (the whole range, or ``window`` of it on both sides of ``start``), then a golden
        section search between the neighbours of that point. A shift counts only when it lowers
        the objective by ``gain`` (by default ``LOSS_OFFSET_MIN_GAIN`` of the residual at the
        start): the start (0, the learned offset, unless given) stays unless the data place the
        offset elsewhere, so an input they cannot place keeps its learned offset."""
        shifts = {pv: (start or {}).get(pv, 0.0) for pv in self.ranges}
        best = self.solve(shifts)[1]
        if gain is None:
            gain = LOSS_OFFSET_MIN_GAIN * max(best, 0.0)
        for _ in range(sweeps):
            before = best
            for pv, (low, high) in self.ranges.items():
                if window is not None:
                    reach = window * (high - low)
                    low, high = max(low, shifts[pv] - reach), min(high, shifts[pv] + reach)
                shifts[pv], best = self._line(shifts, pv, low, high, best, grid, refine, gain)
            if before - best <= gain:
                break
        return shifts

    def _line(
        self,
        shifts: dict[str, float],
        pv: str,
        low: float,
        high: float,
        best: float,
        grid: int,
        refine: int,
        gain: float,
    ) -> tuple[float, float]:
        def objective(shift: float) -> float:
            return self.solve({**shifts, pv: shift})[1]

        current = shifts[pv]
        points = sorted({*np.linspace(low, high, grid).tolist(), current})
        values = [objective(point) for point in points]
        pick = min(range(len(points)), key=lambda i: (values[i], abs(points[i] - current)))
        winner, score = points[pick], values[pick]
        left, right = points[max(pick - 1, 0)], points[min(pick + 1, len(points) - 1)]
        first = right - _GOLDEN * (right - left)
        second = left + _GOLDEN * (right - left)
        at_first, at_second = objective(first), objective(second)
        for _ in range(refine):
            if at_first < at_second:
                right, second, at_second = second, first, at_first
                first = right - _GOLDEN * (right - left)
                at_first = objective(first)
            else:
                left, first, at_first = first, second, at_second
                second = left + _GOLDEN * (right - left)
                at_second = objective(second)
        found, middle = min((at_first, first), (at_second, second))
        if found < score:
            winner, score = middle, found
        if score < best - gain - 1e-12 * max(1.0, abs(best)):
            return winner, score
        return current, best


@dataclass(frozen=True)
class _LossSolution:
    """The values of the free columns of a solved problem (internal columns, ``b`` not ``a``),
    the clamped residual and the searched shifts of the noise offsets (W)."""

    values: Mapping[str, float]
    residual: float
    shifts: Mapping[str, float]


def _loss_problem(
    stage: LossStage,
    pinned: Mapping[str, float],
    pv_inputs: Collection[str],
    levels: Mapping[str, NoiseLevels],
    bounded: bool,
) -> _LossProblem:
    columns = _loss_columns_of(stage)
    gram, moment = _loss_system(stage.gram, stage.moment, columns)
    ranges = {
        pv: (-levels[pv].offset, max(levels[pv].gate - levels[pv].offset, 0.0))
        for pv in pv_inputs
        if pv in levels
    }
    return _LossProblem(columns, gram, moment, stage.zz, pinned, pv_inputs, ranges, bounded)


def _loss_solution(problem: _LossProblem, shifts: Mapping[str, float]) -> _LossSolution:
    theta, objective = problem.solve(shifts)
    return _LossSolution(
        values={column: float(v) for column, v in zip(problem.free, theta, strict=True)},
        residual=max(objective, 0.0),
        shifts=dict(shifts),
    )


def loss_fit(
    state: LossState,
    *,
    bounded: bool = True,
    levels: Mapping[str, NoiseLevels] | None = None,
) -> LossFit | None:
    """The two-stage fit on the accumulated normal equations, with no minimum amount of
    evidence: ``None`` only when no element was ever active.

    Stage 1 fits every element that is not a PV input on the slots without a PV contribution.
    Stage 2 fits the PV inputs on the others with the stage 1 columns pinned as constants. A
    PV input has a loss factor ``a`` and no constant loss; instead stage 2 optimises its noise
    offset (see ``_LossProblem``) when ``levels`` has the input's levels in W (gate and offset
    the slots were deducted with), within ``0`` and the gate; an input without levels keeps the
    offset it was deducted with. An element that stage 1 has no fit for is not pinned and is
    fitted in stage 2 with the PV inputs. ``bounded=False`` is the unconstrained fit: the same
    equations, no bounds and no offset search. An element that was never active has no fit."""
    first_stage, second_stage = _loss_stage_one(state), _loss_stage_two(state)
    parameters: dict[str, float] = {}
    at_bound: set[str] = set()
    slots: dict[str, int] = {}
    stages: dict[str, int] = {}
    residual = 0.0
    pinned: dict[str, float] = {}
    if first_stage.gram:
        first = _loss_solution(_loss_problem(first_stage, {}, (), {}, bounded), {})
        pinned = dict(first.values)
        residual += first.residual
        _loss_collect(
            first, first_stage, LOSS_STAGE_NON_PV, parameters, at_bound, slots, stages, bounded
        )
    offsets: dict[str, float] = {}
    if second_stage.gram:
        problem = _loss_problem(second_stage, pinned, state.pv_inputs, levels or {}, bounded)
        shifts = problem.search()
        second = _loss_solution(problem, shifts)
        residual += second.residual
        _loss_collect(
            second, second_stage, LOSS_STAGE_PV, parameters, at_bound, slots, stages, bounded
        )
        for pv, shift in shifts.items():
            assert levels is not None
            offsets[pv] = levels[pv].offset + shift
            if _loss_offset_at_bound(offsets[pv], levels[pv].gate):
                at_bound.add(f"o:{pv}")
    if not parameters:
        return None
    return LossFit(
        parameters=parameters,
        at_bound=frozenset(at_bound),
        residual=residual,
        slots=slots,
        stages=stages,
        offsets=offsets,
    )


def _loss_offset_at_bound(offset: float, gate: float) -> bool:
    return abs(offset) <= _LOSS_OFFSET_TOLERANCE or abs(offset - gate) <= _LOSS_OFFSET_TOLERANCE


def _loss_collect(
    solution: _LossSolution,
    stage: LossStage,
    number: int,
    parameters: dict[str, float],
    at_bound: set[str],
    slots: dict[str, int],
    stages: dict[str, int],
    bounded: bool,
) -> None:
    for column, value in solution.values.items():
        public = _loss_public(column)
        parameters[public] = _loss_value(column, value)
        if bounded and _loss_at_bound(column, value):
            at_bound.add(public)
        element = _loss_element(column)
        slots[element] = stage.counts.get(element, 0)
        stages[element] = number


def loss_intervals(
    state: LossState,
    date: str,
    resamples: int = LOSS_RESAMPLES,
    level: float = LOSS_INTERVAL_LEVEL,
    levels: Mapping[str, NoiseLevels] | None = None,
) -> dict[str, LossInterval]:
    """The percentile interval of each parameter of the bounded fit: a bootstrap over whole
    days (ADR-030 decision 5). Each resample draws as many days as there are, with
    replacement, from the per-day sums, each day weighing what it weighs in the accumulated
    sums (the fade of what came after it), and solves the bounded problem. The random seed is
    a hash of ``date``, the date string of the run, so the same date gives the same intervals.
    A parameter of an element with no flow in a resample has no value in it.

    The stages are resampled on their own days. The intervals of stage 2 (the PV inputs, and
    ``o:<id>``, the noise offset in W) are **conditional on the pinned stage 1 values**: they
    stay at the point estimate of the whole data in every resample, so the stage 2 intervals
    show what the PV slots leave open given them, not the uncertainty of stage 1 passed on. An
    offset is searched again in each resample, near its estimate."""
    first_stage, second_stage = _loss_stage_one(state), _loss_stage_two(state)
    samples: dict[str, list[float]] = {}
    bounds: dict[str, int] = {}
    pinned: dict[str, float] = {}
    if first_stage.gram:
        first = _loss_solution(_loss_problem(first_stage, {}, (), {}, True), {})
        pinned = dict(first.values)
        _loss_bootstrap(
            first_stage,
            state.decay,
            date,
            resamples,
            _LossBootstrap({}, (), {}, {}),
            samples,
            bounds,
        )
    if second_stage.gram:
        problem = _loss_problem(second_stage, pinned, state.pv_inputs, levels or {}, True)
        gain = LOSS_OFFSET_MIN_GAIN * max(problem.solve(dict.fromkeys(problem.ranges, 0.0))[1], 0.0)
        shifts = problem.search(gain=gain)
        _loss_bootstrap(
            second_stage,
            state.decay,
            date + "/pv",
            resamples,
            _LossBootstrap(pinned, state.pv_inputs, levels or {}, shifts, gain),
            samples,
            bounds,
        )
    tail = (1.0 - level) / 2.0 * 100.0
    result: dict[str, LossInterval] = {}
    for public, values in samples.items():
        low, high = percentile(values, tail), percentile(values, 100.0 - tail)
        if low is not None and high is not None:
            result[public] = LossInterval(low, high, bounds[public] / len(values))
    return result


@dataclass(frozen=True)
class _LossBootstrap:
    """What a stage's bootstrap holds fixed: the pinned columns, the PV inputs, their levels (W),
    the point estimate of the offset shifts it searches again from and the gain a shift must
    bring (``_LossProblem.search``)."""

    pinned: Mapping[str, float]
    pv_inputs: Collection[str]
    levels: Mapping[str, NoiseLevels]
    shifts: Mapping[str, float]
    gain: float = 0.0


def _loss_bootstrap(
    stage: LossStage,
    decay: float,
    seed: str,
    resamples: int,
    fixed: _LossBootstrap,
    samples: dict[str, list[float]],
    bounds: dict[str, int],
) -> None:
    """Add the values of the resamples of ``stage`` to ``samples`` (by public name) and the
    number of them at a bound to ``bounds``."""
    columns = _loss_columns_of(stage)
    if not columns or not stage.days:
        return
    systems = [_loss_system(day.gram, day.moment, columns) for day in stage.days]
    grams = np.array([system[0] for system in systems])
    moments = np.array([system[1] for system in systems])
    weights = np.array([decay ** (stage.gross - day.end_gross) for day in stage.days])
    rng = random.Random(int.from_bytes(hashlib.sha256(seed.encode()).digest()[:8], "big"))
    size = len(stage.days)
    ranges = {
        pv: (-fixed.levels[pv].offset, max(fixed.levels[pv].gate - fixed.levels[pv].offset, 0.0))
        for pv in fixed.pv_inputs
        if pv in fixed.levels
    }
    for _ in range(resamples):
        drawn = np.bincount([rng.randrange(size) for _ in range(size)], minlength=size) * weights
        gram = np.tensordot(drawn, grams, axes=1)
        moment = drawn @ moments
        used = [i for i in range(len(columns)) if gram[i, i] > 0.0]
        problem = _LossProblem(
            [columns[i] for i in used],
            gram[np.ix_(used, used)],
            moment[used],
            0.0,
            fixed.pinned,
            fixed.pv_inputs,
            ranges,
            True,
        )
        shifts = (
            problem.search(
                fixed.shifts,
                window=_LOSS_RESAMPLE_WINDOW,
                grid=_LOSS_RESAMPLE_GRID,
                refine=_LOSS_RESAMPLE_REFINE,
                sweeps=_LOSS_RESAMPLE_SWEEPS,
                gain=fixed.gain,
            )
            if problem.ranges
            else {}
        )
        solution, _objective = problem.solve(shifts)
        for column, value in zip(problem.free, solution, strict=True):
            public = _loss_public(column)
            samples.setdefault(public, []).append(_loss_value(column, float(value)))
            bounds[public] = bounds.get(public, 0) + _loss_at_bound(column, float(value))
        for pv, shift in shifts.items():
            offset = fixed.levels[pv].offset + shift
            samples.setdefault(f"o:{pv}", []).append(offset)
            bounds[f"o:{pv}"] = bounds.get(f"o:{pv}", 0) + _loss_offset_at_bound(
                offset, fixed.levels[pv].gate
            )


@dataclass(frozen=True)
class LossPublished:
    """What the loss fit diagnostic sensor shows: the number of elements with a fit and the
    attributes (plain JSON types)."""

    count: int
    attributes: dict[str, Any]


def _loss_rounded(value: float | None, digits: int) -> float | None:
    return None if value is None or math.isnan(value) else round(value, digits)


def _loss_parameter(
    fit: LossFit,
    intervals: Mapping[str, LossInterval],
    name: str,
    key: str,
    digits: int,
) -> dict[str, Any]:
    """The value, interval and bound flag of parameter ``name`` (``a:<id>`` or ``c:<id>``),
    under ``key``; the interval is ``None`` where no resample had the element."""
    interval = intervals.get(name)
    return {
        key: _loss_rounded(fit.parameters[name], digits),
        f"{key}_interval": None
        if interval is None
        else [_loss_rounded(interval.low, digits), _loss_rounded(interval.high, digits)],
        f"{key}_at_bound": name in fit.at_bound,
    }


def loss_published(
    state: LossState,
    levels: Mapping[str, NoiseLevels],
    outputs: Collection[str],
    date: str,
    resamples: int = LOSS_RESAMPLES,
    scales: Mapping[str, float] | None = None,
) -> LossPublished:
    """The attributes of the loss fit diagnostic sensor (ADR-030 decision 5, Amendment
    2026-12-21): per input its ``a``, ``c`` (not for a PV string: it has none), the slots it
    rests on, the interval of each, whether it sits at its bound and ``stage`` (1: fitted on the
    slots without a PV contribution and pinned in stage 2; 2: a PV string, or an element that
    stage 1 has no fit for); per output the same for ``a``; for a PV string also its noise level
    gate and offset (the learned ones) and the histogram its gate was read from, and, where
    stage 2 optimised it, ``noise_offset_fitted`` with its interval and bound flag: a
    recommendation, shown next to the learned offset, never applied. Stage 2 values and
    intervals are conditional on the pinned stage 1 values. ``stage_1_slots`` and
    ``stage_2_slots`` count the slots of each stage, ``stage_2_pinned`` lists the elements stage 2
    held at their stage 1 values. Only the bounded fit is ever shown. The state is the number of
    elements with a fit. ``date`` seeds the bootstrap, so the same date gives the same
    intervals. ``levels`` are in the unit of each PV input, ``scales`` the W per unit of it
    (1000 for a kW sensor, an input without one has 1)."""
    scale = scales or {}
    levels_w = {
        pv: NoiseLevels(noise.gate * scale.get(pv, 1.0), noise.offset * scale.get(pv, 1.0))
        for pv, noise in levels.items()
    }
    fit = loss_fit(state, levels=levels_w)
    intervals = {} if fit is None else loss_intervals(state, date, resamples, levels=levels_w)
    inputs: dict[str, dict[str, Any]] = {}
    output_attributes: dict[str, dict[str, Any]] = {}
    count = 0
    if fit is not None:
        for name in sorted(fit.parameters):
            if not name.startswith("a:"):
                continue
            element = _loss_element(name)
            count += 1
            entry: dict[str, Any] = _loss_parameter(fit, intervals, name, "a", 4)
            entry["slots"] = fit.slots.get(element, 0)
            entry["stage"] = fit.stages.get(element)
            if element in outputs:
                output_attributes[element] = {
                    "a": entry["a"],
                    "slots": entry["slots"],
                    "stage": entry["stage"],
                    "a_interval": entry["a_interval"],
                    "a_at_bound": entry["a_at_bound"],
                }
                continue
            if f"c:{element}" in fit.parameters:
                entry.update(_loss_parameter(fit, intervals, f"c:{element}", "c", 2))
            if element in fit.offsets:
                entry.update(_loss_offset(fit, intervals, element, scale.get(element, 1.0)))
            inputs[element] = entry
    for element, noise in levels.items():
        inputs.setdefault(element, {}).update(
            noise_level_gate=noise.gate,
            noise_level_offset=noise.offset,
            noise_histogram=list(noise.histogram),
        )
    first, second = _loss_stage_one(state), _loss_stage_two(state)
    return LossPublished(
        count=count,
        attributes={
            "fitted_on": date,
            "stage_1_slots": sum(day.slots for day in first.days),
            "stage_2_slots": sum(day.slots for day in second.days),
            "stage_2_pinned": sorted(
                element
                for element, stage in (fit.stages if fit else {}).items()
                if stage == LOSS_STAGE_NON_PV and second.gram
            ),
            "inputs": inputs,
            "outputs": output_attributes,
        },
    )


def _loss_offset(
    fit: LossFit, intervals: Mapping[str, LossInterval], element: str, scale: float
) -> dict[str, Any]:
    """The fitted noise offset of a PV input in the unit of the sensor (``scale`` is the W per
    unit), its interval and whether it sits at 0 or at the gate."""
    interval = intervals.get(f"o:{element}")
    return {
        "noise_offset_fitted": _loss_rounded(fit.offsets[element] / scale, 4),
        "noise_offset_fitted_interval": None
        if interval is None
        else [_loss_rounded(interval.low / scale, 4), _loss_rounded(interval.high / scale, 4)],
        "noise_offset_fitted_at_bound": f"o:{element}" in fit.at_bound,
    }


def _loss_sums_data(gram: Mapping[LossPair, float], moment: Mapping[str, float]) -> dict[str, Any]:
    return {
        "gram": [[p, q, value] for (p, q), value in sorted(gram.items())],
        "moment": dict(moment),
    }


def _loss_stage_data(stage: LossStage) -> dict[str, Any]:
    return {
        **_loss_sums_data(stage.gram, stage.moment),
        "zz": stage.zz,
        "counts": dict(stage.counts),
        "gross": stage.gross,
        "days": [
            {
                "date": day.date,
                **_loss_sums_data(day.gram, day.moment),
                "slots": day.slots,
                "end_gross": day.end_gross,
            }
            for day in stage.days
        ],
    }


def loss_restore_data(state: LossState) -> dict[str, Any]:
    """What survives a restart (plain JSON types): the accumulated sums and the sums per day of
    stage 1 (at the top level, as the single fit before the two stages stored them) and of stage
    2 (under ``pv``)."""
    return {
        "version": _LOSS_STATE_VERSION,
        **_loss_stage_data(_loss_stage_one(state)),
        "decay": state.decay,
        "last_slot": state.last_slot.isoformat() if state.last_slot is not None else None,
        "pv": _loss_stage_data(_loss_stage_two(state)),
        "pv_inputs": list(state.pv_inputs),
    }


def _loss_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _loss_sums_from_data(
    data: Any,
) -> tuple[dict[LossPair, float], dict[str, float]] | None:
    if not isinstance(data, Mapping):
        return None
    raw_gram, raw_moment = data.get("gram"), data.get("moment")
    if not isinstance(raw_gram, list) or not isinstance(raw_moment, Mapping):
        return None
    gram: dict[LossPair, float] = {}
    for entry in raw_gram:
        if not (isinstance(entry, list) and len(entry) == 3):
            return None
        p, q, value = entry
        number = _loss_number(value)
        if not isinstance(p, str) or not isinstance(q, str) or number is None:
            return None
        gram[(p, q)] = number
    moment: dict[str, float] = {}
    for name, value in raw_moment.items():
        number = _loss_number(value)
        if not isinstance(name, str) or number is None:
            return None
        moment[name] = number
    return gram, moment


def loss_state_is_joint(data: Mapping[str, Any]) -> bool:
    """Whether ``data`` is the state of the single joint fit that came before the two stages:
    its sums mix the slots of both stages and cannot be split, so it is not restored (the
    caller replays the history window instead)."""
    return data.get("version") == _LOSS_STATE_VERSION_JOINT


def _loss_stage_from_data(data: Any) -> LossStage | None:
    """One stage's sums as ``_loss_stage_data`` writes them, or ``None`` when malformed."""
    if not isinstance(data, Mapping):
        return None
    sums = _loss_sums_from_data(data)
    zz, gross = _loss_number(data.get("zz")), _loss_number(data.get("gross"))
    raw_counts, raw_days = data.get("counts"), data.get("days")
    if (
        sums is None
        or zz is None
        or gross is None
        or not isinstance(raw_counts, Mapping)
        or not isinstance(raw_days, list)
    ):
        return None
    counts: dict[str, int] = {}
    for element, count in raw_counts.items():
        if not isinstance(element, str) or isinstance(count, bool) or not isinstance(count, int):
            return None
        counts[element] = count
    days: list[LossDay] = []
    for raw in raw_days:
        day_sums = _loss_sums_from_data(raw)
        day_gross = _loss_number(raw.get("end_gross")) if isinstance(raw, Mapping) else None
        date, slots = (
            (raw.get("date"), raw.get("slots")) if isinstance(raw, Mapping) else (None, None)
        )
        if (
            day_sums is None
            or day_gross is None
            or not isinstance(date, str)
            or isinstance(slots, bool)
            or not isinstance(slots, int)
        ):
            return None
        days.append(LossDay(date, day_sums[0], day_sums[1], slots, day_gross))
    return LossStage(sums[0], sums[1], zz, counts, gross, tuple(days))


def loss_state_from_restore(data: Mapping[str, Any]) -> LossState | None:
    """The state saved by ``loss_restore_data``, or ``None`` for malformed or unknown data
    (the state of the joint fit before the two stages included, ``loss_state_is_joint``): the
    machine then starts from nothing and is fed again."""
    if data.get("version") != _LOSS_STATE_VERSION:
        return None
    first, second = _loss_stage_from_data(data), _loss_stage_from_data(data.get("pv"))
    decay = _loss_number(data.get("decay"))
    last_slot = _restore_time(data.get("last_slot"))
    pv_inputs = data.get("pv_inputs")
    if (
        first is None
        or second is None
        or decay is None
        or not 0.0 < decay <= 1.0
        or not isinstance(pv_inputs, list)
        or not all(isinstance(pv, str) for pv in pv_inputs)
    ):
        return None
    return LossState(
        gram=first.gram,
        moment=first.moment,
        zz=first.zz,
        counts=first.counts,
        gross=first.gross,
        days=first.days,
        last_slot=last_slot,
        decay=decay,
        pv_gram=second.gram,
        pv_moment=second.moment,
        pv_zz=second.zz,
        pv_counts=second.counts,
        pv_gross=second.gross,
        pv_days=second.days,
        pv_inputs=tuple(sorted(pv_inputs)),
    )


def loss_keep_state(rebuilt: LossState, previous: LossState | None) -> LossState:
    """``rebuilt``, or ``previous`` when the replay took no slot with an input active: a window
    with nothing to fit says nothing about the losses, so what was measured before stays and
    is fed on from where it stopped (like ``run_keep_estimates``)."""
    if rebuilt.gram or rebuilt.pv_gram or previous is None:
        return rebuilt
    return previous


# --- Charge and discharge efficiency from the pinned loss factors (Amendment 2026-12-21) -----

EFF_BASIS_MEASURED = "measured"
EFF_BASIS_LOSS_FIT = "loss_fit"


@dataclass(frozen=True)
class EfficiencyReading:
    """The charge or discharge efficiency a sensor shows (a fraction) and where it comes from:
    ``basis`` is ``measured`` (the pure runs, ADR-023) or ``loss_fit`` (the product of the
    stage 1 loss factors of the path). ``measured`` is the pure-run estimate whichever basis is
    in use; ``factors`` the loss factors by element of a ``loss_fit`` reading, ``slots`` the
    fewest stage 1 slots one of them rests on."""

    value: float | None
    basis: str
    measured: float | None
    factors: Mapping[str, float] = field(default_factory=dict)
    slots: int = 0


def loss_pinned_fit(state: LossState | None) -> LossFit | None:
    """The stage 1 fit alone: the loss factors and constants of the elements that are not PV
    inputs, as stage 2 pins them. ``None`` without a stage 1 slot with an input active."""
    if state is None or not state.gram:
        return None
    return loss_fit(
        replace(state, pv_gram={}, pv_moment={}, pv_zz=0.0, pv_counts={}, pv_gross=0.0, pv_days=())
    )


def efficiency_reading(
    estimate: EffEstimate | None,
    pinned: LossFit | None,
    path: Sequence[str | None],
    switch_on: bool,
) -> EfficiencyReading:
    """The efficiency of one direction. With the PV noise switch off, the pure-run measurement
    ``estimate``. With it on, the product of the stage 1 loss factors of the elements of
    ``path`` (the grid import and the charge counter for the charge, the discharge counter and
    the grid export for the discharge): the energy path without PV, standby and constant
    losses not part of it. When ``pinned`` lacks one of the factors the measurement stays."""
    measured = estimate.value if estimate is not None else None
    factors: dict[str, float] = {}
    if switch_on and pinned is not None and path and all(path):
        for element in path:
            value = pinned.parameters.get(f"a:{element}") if element else None
            if value is None or not math.isfinite(value):
                factors = {}
                break
            factors[str(element)] = value
    if factors:
        return EfficiencyReading(
            value=math.prod(factors.values()),
            basis=EFF_BASIS_LOSS_FIT,
            measured=measured,
            factors=factors,
            slots=min(pinned.slots.get(element, 0) for element in factors) if pinned else 0,
        )
    return EfficiencyReading(value=measured, basis=EFF_BASIS_MEASURED, measured=measured)


# --- Walk-forward scoring of the offset percentile (ADR-030 decision 6, TASK-0063) -------------

# The first day that is scored has this many days before it (day 8 on the curated fixture).
OFFSET_SCORE_MIN_DAYS = 7
# The first candidates of every search, in this order (whole percentiles from then on).
OFFSET_SEARCH_SEEDS = (0, 50, 100)
OFFSET_SEARCH_WIDER_GAP = "wider_gap"
OFFSET_SEARCH_TWO_BEST = "two_best"
OFFSET_SEARCH_ALGORITHMS = (OFFSET_SEARCH_WIDER_GAP, OFFSET_SEARCH_TWO_BEST)
OFFSET_SEARCH_DEFAULT = OFFSET_SEARCH_WIDER_GAP
# Which slots the score fits and measures on (ADR-030 decision 6, Amendment 2026-12-19):
# "pv_slots" (variant B, default): slots with a PV reading and no BMS input flow, where only PV
# feeds the outputs; "all_slots" (variant A): every slot with a PV reading or a BMS input.
OFFSET_SCORE_PV_SLOTS = "pv_slots"
OFFSET_SCORE_ALL_SLOTS = "all_slots"
OFFSET_SCORE_VARIANTS = (OFFSET_SCORE_PV_SLOTS, OFFSET_SCORE_ALL_SLOTS)
OFFSET_SCORE_DEFAULT = OFFSET_SCORE_PV_SLOTS
# At most this many of the most recent days are scored (the levels and the fit still learn from
# every day before a scored day): the cost of a candidate is linear in the history, not quadratic.
OFFSET_SCORE_MAX_DAYS = 60


@dataclass(frozen=True)
class OffsetScoreSlot:
    """One slot of the scoring window, with the raw readings the noise levels are learned from.

    ``pv_means`` and ``pv_maxima`` are the recorder's raw ``mean`` and ``max`` per power-family PV
    input in the input's own unit (an input without a row is absent), ``pv_scale`` the factor that
    takes that unit to W (1000 for a kW sensor, an input without one has 1), the same in every
    slot. The levels are learned and deducted in the own unit, like the live path does, and
    scaled afterwards. ``bms_inputs`` is the grid import and the battery discharge in W,
    ``outputs`` the charge and the export in W, ``standby`` the virtual output in W. ``silent``
    says whether the slot is silent for the noise logic (``noise_silent_slot``, heating bursts
    excluded by the caller, who also leaves bursts out of the slots altogether)."""

    start: datetime
    silent: bool
    bms_inputs: Mapping[str, float]
    pv_means: Mapping[str, float]
    pv_maxima: Mapping[str, float]
    outputs: Mapping[str, float]
    standby: float
    pv_scale: Mapping[str, float] = field(default_factory=dict)

    @property
    def bms_flow(self) -> bool:
        """Whether grid import or battery discharge flows in the slot."""
        return any(power > 0.0 for power in self.bms_inputs.values())


@dataclass(frozen=True)
class OffsetScore:
    """The score of one candidate ``d``: the sum of squares (W²) of the residual over the scored
    days, the slots and the days it rests on."""

    d: int
    score: float
    slots: int
    days: int


@dataclass(frozen=True)
class OffsetDayScore:
    """One scored day of a candidate: the sum of squares (W²) of the residual of the day's scored
    slots, from the fit of the days before it."""

    day: date
    score: float
    slots: int


@dataclass(frozen=True)
class OffsetSearch:
    """What a search scored, in the order of ``d``, and the best of it (lowest score, the lower
    ``d`` on a tie); ``best`` is ``None`` when nothing could be scored."""

    algorithm: str
    candidates: tuple[OffsetScore, ...]
    best: int | None


class OffsetScorer:
    """The walk-forward score of a candidate ``d`` (ADR-030 decision 6, Amendments 2026-12-18
    and 2026-12-19).

    For every scored day: the noise levels of each PV input come
    from the silent awake slots of the days before (gate: modal bin of the maxima, offset:
    percentile ``d`` of the means, ``noise_levels``; an input with none keeps its reading), both
    in the unit of the input like the live path, the bounded fit of ``loss_fit`` (``a <= 1``,
    ``c >= 0``, ``b >= 1``) is made on the days before
    from the slots in which an input is active after the deduction, and the residual of that
    fit is measured on the day. Nothing fades and the training days are all days before. Each
    day is scored with what the days before it show, never with itself or later days. The
    deducted readings are taken to W (``OffsetScoreSlot.pv_scale``) for the fit.

    The days scored are the first after ``min_days`` days, but at most the ``max_days`` most
    recent ones: the levels and the fit of a day still use every day before it, so the cost of
    a candidate grows linearly with the history. The levels change from day to day and so does
    the design of every earlier slot; the fit cannot be accumulated across days and give the
    same figures, so it is made again for each scored day.

    ``variant`` chooses the slots of the fit and of the score. ``pv_slots`` (default, variant
    B): only slots with no BMS input flow, scored where a PV reading (a raw mean above 0 W)
    exists, noise-only slots included; only PV feeds the outputs there, so a level error cannot
    hide in the large grid and battery slots. ``all_slots`` (variant A): every slot, the grid
    import and the discharge are inputs of the fit too, scored where a PV reading or a BMS
    input exists. An unknown variant is ``pv_slots``.

    Calling it with ``d`` (0 to 100) gives the ``OffsetScore``, ``None`` when no day could
    be scored (too few days or no scorable slot). ``day_scores`` gives the score of every scored
    day, ``levels`` the noise levels learned from the days before a day. The slots are prepared
    once."""

    def __init__(
        self,
        slots: Iterable[OffsetScoreSlot],
        min_days: int = OFFSET_SCORE_MIN_DAYS,
        variant: str = OFFSET_SCORE_DEFAULT,
        max_days: int = OFFSET_SCORE_MAX_DAYS,
    ) -> None:
        every_slot = variant == OFFSET_SCORE_ALL_SLOTS
        ordered = sorted(slots, key=lambda slot: slot.start)
        self._dates = sorted({slot.start.date() for slot in ordered})
        day_of = {day: index for index, day in enumerate(self._dates)}
        count = len(ordered)
        days = len(self._dates)
        day_index = np.array([day_of[slot.start.date()] for slot in ordered], dtype=np.int64)
        self._first = np.searchsorted(day_index, np.arange(days + 1))  # first slot of each day
        self._first_scored = max(min(min_days, days), days - max(max_days, 0))
        self._pv_ids = sorted({pv for slot in ordered for pv in slot.pv_means})
        bms_ids = sorted({bms for slot in ordered for bms in slot.bms_inputs})
        out_ids = sorted({out for slot in ordered for out in slot.outputs})
        self._mean = {
            pv: np.array([slot.pv_means.get(pv, 0.0) for slot in ordered]) for pv in self._pv_ids
        }
        peak = {
            pv: np.array([slot.pv_maxima.get(pv, 0.0) for slot in ordered]) for pv in self._pv_ids
        }
        self._scale = {
            pv: next((slot.pv_scale[pv] for slot in ordered if pv in slot.pv_scale), 1.0)
            for pv in self._pv_ids
        }
        bms = {
            bid: np.array([slot.bms_inputs.get(bid, 0.0) for slot in ordered]) for bid in bms_ids
        }
        out = {oid: np.array([slot.outputs.get(oid, 0.0) for slot in ordered]) for oid in out_ids}
        self._standby = np.array([slot.standby for slot in ordered])
        silent = np.array([slot.silent for slot in ordered], dtype=bool)
        self._bms_flow = np.zeros(count, dtype=bool)
        for bid in bms_ids:
            self._bms_flow |= bms[bid] > 0.0
        reading = np.zeros(count, dtype=bool)
        for pv in self._pv_ids:
            reading |= self._mean[pv] > 0.0
        self._usable = np.ones(count, dtype=bool) if every_slot else ~self._bms_flow
        self._scored_rows = reading | self._bms_flow if every_slot else self._usable & reading
        self._columns = (
            [f"{kind}:{pv}" for pv in self._pv_ids for kind in ("a", "c")]
            + [f"{kind}:{bid}" for bid in bms_ids for kind in ("a", "c")]
            + [f"{kind}:{oid}" for oid in out_ids for kind in ("b", "c")]
        )
        self._start_value = np.array(
            [1.0 if column.startswith(("a:", "b:")) else 0.0 for column in self._columns]
        )
        # the columns of the BMS inputs and the outputs do not depend on d or on the day
        self._static = np.zeros((count, 2 * (len(bms_ids) + len(out_ids))))
        column = 0
        for power, sign in [(bms[bid], 1.0) for bid in bms_ids] + [
            (out[oid], -1.0) for oid in out_ids
        ]:
            self._static[:, column] = sign * power
            self._static[:, column + 1] = -(power > 0.0).astype(np.float64)
            column += 2
        # what the levels need of the days: the gate (it does not depend on d) before every day
        # and the means of each day's awake silent slots
        self._gates: dict[str, list[float | None]] = {}
        self._awake_means: dict[str, list[NDArray[np.float64]]] = {}
        for pv in self._pv_ids:
            counts = np.zeros(NOISE_HISTOGRAM_MAX_W + 2, dtype=np.int64)
            gates: list[float | None] = []
            means: list[NDArray[np.float64]] = []
            scale = self._scale[pv]
            for day in range(days):
                gates.append(noise_gate(counts.tolist()))
                rows = slice(int(self._first[day]), int(self._first[day + 1]))
                awake = silent[rows] & (peak[pv][rows] > 0.0)
                peak_w = np.round(peak[pv][rows][awake] * scale, 6)
                bins = np.minimum(np.ceil(peak_w), NOISE_HISTOGRAM_MAX_W + 1)
                counts += np.bincount(bins.astype(np.int64), minlength=NOISE_HISTOGRAM_MAX_W + 2)
                means.append(self._mean[pv][rows][awake])
            gates.append(noise_gate(counts.tolist()))
            self._gates[pv] = [None if gate is None else gate / scale for gate in gates]
            self._awake_means[pv] = means

    def _walk(
        self, d: int, start: int, stop: int
    ) -> Iterator[tuple[int, dict[str, NoiseLevels | None]]]:
        """The noise levels of every PV input for the days ``start`` to ``stop - 1``, each from
        the awake silent slots of the days before it only (day ``len(days)`` stands for all)."""
        known = {
            pv: np.sort(np.concatenate([np.empty(0), *self._awake_means[pv][:start]]))
            for pv in self._pv_ids
        }
        for day in range(start, stop):
            levels: dict[str, NoiseLevels | None] = {}
            for pv in self._pv_ids:
                gate = self._gates[pv][day]
                levels[pv] = (
                    None if gate is None else NoiseLevels(gate, percentile_of_sorted(known[pv], d))
                )
            yield day, levels
            if day < len(self._dates):
                for pv in self._pv_ids:
                    new = np.sort(self._awake_means[pv][day])
                    known[pv] = np.insert(known[pv], np.searchsorted(known[pv], new), new)

    def levels(self, d: int, day: int | None = None) -> dict[str, NoiseLevels | None]:
        """The noise levels of each PV input for candidate ``d`` as the days before the ``day``-th
        day (counted from 0 over the days with slots) show them; all days when ``day`` is
        ``None``. In the unit of the input, histograms left out."""
        at = len(self._dates) if day is None else day
        return next(levels for _day, levels in self._walk(d, at, at + 1))

    def day_scores(self, d: int) -> list[OffsetDayScore]:
        """The score of candidate ``d`` for each scored day, in the order of the days; a day with
        no scorable slot has none."""
        scored: list[OffsetDayScore] = []
        for day, levels in self._walk(d, self._first_scored, len(self._dates)):
            result = self._score_day(day, levels)
            if result is not None:
                scored.append(result)
        return scored

    def __call__(self, d: int) -> OffsetScore | None:
        days = self.day_scores(d)
        if not days:
            return None
        total = 0.0
        for scored in days:
            total += scored.score
        return OffsetScore(d, total, sum(scored.slots for scored in days), len(days))

    def _design(
        self, rows: NDArray[np.int64], deducted: Mapping[str, NDArray[np.float64]]
    ) -> NDArray[np.float64]:
        design = np.empty((len(rows), len(self._columns)))
        column = 0
        for pv in self._pv_ids:
            value = deducted[pv][rows]
            design[:, column] = value * self._scale[pv] if self._scale[pv] != 1.0 else value
            design[:, column + 1] = -(value > 0.0).astype(np.float64)
            column += 2
        design[:, column:] = self._static[rows]
        return design

    def _score_day(
        self, day: int, levels: Mapping[str, NoiseLevels | None]
    ) -> OffsetDayScore | None:
        lo, hi = int(self._first[day]), int(self._first[day + 1])
        test = np.nonzero(self._scored_rows[lo:hi])[0] + lo
        if not len(test):
            return None
        deducted: dict[str, NDArray[np.float64]] = {}
        active = self._bms_flow[:lo].copy()
        for pv in self._pv_ids:
            reading = self._mean[pv][:hi]
            found = levels[pv]
            value = (
                reading
                if found is None
                else np.where(reading <= found.gate, 0.0, np.maximum(0.0, reading - found.offset))
            )
            deducted[pv] = value
            active |= value[:lo] > 0.0
        train = np.nonzero(self._usable[:lo] & active)[0]
        fitted = self._design(train, deducted)
        gram = fitted.T @ fitted
        used = [i for i in range(len(self._columns)) if gram[i, i] > 0.0]
        parameters = self._start_value.copy()
        if used:
            lower, upper = _loss_bounds([self._columns[i] for i in used])
            parameters[used] = loss_bounded_solve(
                gram[np.ix_(used, used)], (fitted.T @ self._standby[train])[used], lower, upper
            )
        residual = self._standby[test] - self._design(test, deducted) @ parameters
        return OffsetDayScore(self._dates[day], float(residual @ residual), len(test))


def offset_scorer(
    slots: Iterable[OffsetScoreSlot],
    min_days: int = OFFSET_SCORE_MIN_DAYS,
    variant: str = OFFSET_SCORE_DEFAULT,
    max_days: int = OFFSET_SCORE_MAX_DAYS,
) -> OffsetScorer:
    """The ``OffsetScorer`` of ``slots``: a function from a candidate ``d`` (0 to 100) to its
    ``OffsetScore``."""
    return OffsetScorer(slots, min_days, variant, max_days)


def _offset_best(seen: Mapping[int, OffsetScore]) -> int:
    return min(seen, key=lambda d: (seen[d].score, d))


def _wider_gap_next(seen: Mapping[int, OffsetScore]) -> int | None:
    """The middle of the wider gap beside the best candidate (the upper gap on a tie), ``None``
    when both gaps are one percentile wide."""
    best = _offset_best(seen)
    points = sorted(seen)
    at = points.index(best)
    gaps: list[tuple[int, int]] = []
    if at > 0:
        gaps.append((best - points[at - 1], (points[at - 1] + best) // 2))
    if at < len(points) - 1:
        gaps.append((points[at + 1] - best, (best + points[at + 1]) // 2))
    wide = [gap for gap in gaps if gap[0] > 1]
    return max(wide)[1] if wide else None


def _two_best_next(seen: Mapping[int, OffsetScore]) -> int | None:
    """The middle between the two best candidates, ``None`` when it is scored already."""
    two = sorted(seen, key=lambda d: (seen[d].score, d))[:2]
    middle = (min(two) + max(two)) // 2
    return None if middle in seen else middle


def offset_search(
    score: Callable[[int], OffsetScore | None],
    algorithm: str = OFFSET_SEARCH_DEFAULT,
    also: Iterable[int] = (),
) -> OffsetSearch:
    """Search the offset percentile ``d`` that scores best (ADR-030 decision 6, Amendment
    2026-12-18). Scores 0, 50 and 100, then whole percentiles by ``algorithm``: *wider gap*
    scores the middle of the wider gap beside the best candidate and ends when both gaps are
    one percentile wide, *two best* the middle between the two best and ends when that is
    scored already (an unknown algorithm is *wider gap*). Every ``d`` of ``also`` (the one in
    use) is scored afterwards when the search has not scored it and never changes the search.
    Nothing is scored when the first candidate cannot be scored."""
    seen: dict[int, OffsetScore] = {}

    def add(d: int) -> bool:
        if d not in seen:
            scored = score(d)
            if scored is None:
                return False
            seen[d] = scored
        return True

    if not all(add(d) for d in OFFSET_SEARCH_SEEDS):
        return OffsetSearch(algorithm, (), None)
    pick = _two_best_next if algorithm == OFFSET_SEARCH_TWO_BEST else _wider_gap_next
    # Ends by itself: each step scores a whole number that lies strictly between two scored
    # ones (or ends the search), so there are at most 101 steps whatever the scores are.
    while (following := pick(seen)) is not None and add(following):
        pass
    for d in also:
        add(min(max(int(d), 0), 100))
    return OffsetSearch(algorithm, tuple(seen[d] for d in sorted(seen)), _offset_best(seen))


def noise_offset_published(
    slots: Iterable[OffsetScoreSlot],
    algorithm: str,
    in_use: int,
    date: str,
    variant: str = OFFSET_SCORE_DEFAULT,
) -> dict[str, Any]:
    """The attribute ``noise_offset_search`` of the loss fit diagnostic sensor (ADR-030
    decision 6, Amendments 2026-12-18 and 2026-12-19): the search of ``algorithm`` over ``slots``
    scored by ``variant``, the ``d`` in use scored as well, as plain JSON.

    ``candidates`` holds a ``[percentile, score]`` pair for every candidate scored, in the order
    of the percentile (x and y of a diagram; the score is the sum of squares of the residual in
    W²), ``best`` the percentile with the lowest score, ``in_use`` the setting, ``days`` and
    ``slots`` what each score rests on. Without a scorable day ``candidates`` is empty and
    ``best`` ``None``. Reported only: nothing is applied."""
    search = offset_search(offset_scorer(slots, variant=variant), algorithm, also=(in_use,))
    first = search.candidates[0] if search.candidates else None
    return {
        "algorithm": search.algorithm,
        "score_slots": variant if variant in OFFSET_SCORE_VARIANTS else OFFSET_SCORE_DEFAULT,
        "scored_on": date,
        "in_use": in_use,
        "best": search.best,
        "days": 0 if first is None else first.days,
        "slots": 0 if first is None else first.slots,
        "candidates": [[c.d, round(c.score, 1)] for c in search.candidates],
    }


def rebuild_summary(state: DrainState | RunState | BatteryState) -> dict[str, Any]:
    """What a rebuilt machine holds, as plain JSON: where it began and ended and what it
    counted. The debug export records it (TASK-0037) and its fixture replay compares it."""

    def iso(moment: datetime | None) -> str | None:
        return moment.astimezone(timezone.utc).isoformat() if moment is not None else None

    def percent(value: float | None) -> float | None:
        return None if value is None else round(value * 100.0, 6)

    summary: dict[str, Any] = {
        "first_slot": iso(state.first_slot),
        "last_slot": iso(state.last_slot),
    }
    if isinstance(state, DrainState):
        summary["count"] = state.count
        summary["estimate_w"] = state.estimate
    elif isinstance(state, RunState):
        for kind, estimate in (
            (EFF_KIND_CHARGE, state.charge),
            (EFF_KIND_DISCHARGE, state.discharge),
        ):
            summary[f"{kind}_percent"] = percent(estimate.value)
            summary[f"{kind}_counted_kwh"] = round(estimate.counted_kwh, 9)
            summary[f"{kind}_counted_runs"] = estimate.counted_runs
        summary["resolution_kwh"] = {k: round(v, 9) for k, v in sorted(state.resolution.items())}
    else:
        summary["percent"] = percent(band_efficiency(state.bands))
        summary["episodes"] = sum(band.episodes for band in state.bands)
        capacity = capacity_result(state.capacity)
        summary["capacity_kwh"] = None if capacity is None else round(capacity.capacity, 6)
        summary["capacity_crossings"] = sum(band.rises + band.falls for band in state.capacity)
        summary["capacity_loss_per_kwh"] = percent(capacity.loss) if capacity is not None else None
    return summary


# ---------------------------------------------------------------------------
# Battery efficiency per band of the state of charge (ADR-023 decision 6)
# ---------------------------------------------------------------------------
# The machine measures how much of the energy that went into the battery it gave back, in
# *episodes* of each band of the state of charge (see ``_band_step``). It reads the raw states
# of the SoC sensor and of the charge and discharge counters; the slot's mean SoC only tells
# whether the slot has a SoC at all. The global efficiency is the combination of the bands
# (``band_efficiency``), limited to those inside the BMS's minimum and maximum SoC.

# The efficiency per band of the state of charge: twenty bands of 5 points (the last one holds 100).
EFFICIENCY_BAND_WIDTH = 5.0
EFFICIENCY_BAND_COUNT = 20
# A band from this many points on closes its episode when the state of charge falls below its
# low bar; a lower band when it rises to its upper bar.
EFFICIENCY_BAND_HIGH_FROM = 50.0
# A run of states of a sensor (the state of charge, a counter) that are not numbers and last no
# longer than this is dropped, as if it had not happened.
OUTAGE_BRIDGE = timedelta(minutes=5)
# A crossing of a band (ADR-023 decision 15) opens and closes within this many points of the
# bar, so the sensor's steps of 41 -> 2 -> 5 -> 42 open nothing.
CROSSING_TOLERANCE = 1.0
# A band has a rated capacity with at least this many rises and as many falls.
CAPACITY_MIN_CROSSINGS = 2
# A counter's rise over a crossing is "a single resolution step" up to this much above it
# (kWh): the difference of two readings is not exactly the resolution.
_RESOLUTION_SLACK_KWH = 1e-6
# The fit of a band is refused when its two regressors are this close to collinear
# (1 - r² of the sums is not larger than this).
_FIT_MIN_DET = 1e-6


@dataclass(frozen=True)
class BatSlot:
    """One slot of the battery's statistics. ``soc`` is the mean state of charge in points,
    ``None`` when the slot has none (the episodes of the bands then begin again).
    ``soc_level`` is the state of charge in effect at the start of the slot and ``soc_events``
    the changes of it inside the slot (after its start, before its end), as the raw states of
    the SoC sensor show them: ``(time, points)``, ``None`` for a state that is not a number.
    ``charge_level``, ``charge_events``, ``discharge_level`` and ``discharge_events`` are the
    same for the raw states of the charge and discharge counters, in kWh (cumulative).
    ``installed_level`` is the BMS's installed capacity in effect at the start of the slot, in
    any unit (only its changes are used, ADR-023 decision 15), ``None`` when there is none.
    """

    start: datetime
    soc: float | None
    soc_level: float | None = None
    soc_events: tuple[tuple[datetime, float | None], ...] = ()
    charge_level: float | None = None
    charge_events: tuple[tuple[datetime, float | None], ...] = ()
    discharge_level: float | None = None
    discharge_events: tuple[tuple[datetime, float | None], ...] = ()
    installed_level: float | None = None


@dataclass(frozen=True)
class BatteryContext:
    """What the battery machine needs besides the slots (ADR-023 decision 15): the resolution of
    the charge and discharge counters in kWh (``None`` while it is not known, which counts as 0:
    any reading from the other side then invalidates a crossing) and the entity of the
    installed-capacity sensor (``None`` when there is none)."""

    charge_resolution: float | None = None
    discharge_resolution: float | None = None
    installed_entity: str | None = None


@dataclass(frozen=True)
class BandEstimate:
    """The battery efficiency within one band of the state of charge: the decayed sums, the
    energy in (Σ kWh in of the committed episodes) they stand for and how many there were."""

    ratio: DecayedRatio = field(default_factory=DecayedRatio)
    counted_kwh: float = 0.0
    episodes: int = 0

    @property
    def value(self) -> float | None:
        return ratio_value(self.ratio)


@dataclass(frozen=True)
class BandRun:
    """The episode of one band of the state of charge. ``armed``: the state of charge has been
    beyond the band's bar, so an episode can open when it comes back. ``open``: the energy in
    and out (``kwh_in``, ``kwh_out``) is being counted. ``tainted``: a piece of it could not be
    determined, so the episode is not counted."""

    armed: bool = False
    open: bool = False
    kwh_in: float = 0.0
    kwh_out: float = 0.0
    tainted: bool = False


@dataclass(frozen=True)
class CrossingRun:
    """One crossing of one band while it is open (ADR-023 decision 15): the level it opened at
    (``start_soc``), the energy the charge and discharge counters counted since, and whether a
    piece of it could not be determined (``tainted``)."""

    open: bool = False
    start_soc: float = 0.0
    charge: float = 0.0
    discharge: float = 0.0
    tainted: bool = False


@dataclass(frozen=True)
class CapacityBand:
    """The rated capacity of one band: the decayed normal equations of
    ``charge - discharge = C * x1 + k * (charge + discharge)`` over its crossings (x1 is the
    change of the SoC in units of 100 points; the sums are of x1², x1·x2, x2², x1·y and x2·y
    with x2 the kWh moved and y the net energy), the decayed sums of the two bounds (the
    charge of the rises and their x1, the discharge of the falls and their |x1|), the kWh
    moved by the counted crossings and their number, rises and falls."""

    s11: float = 0.0
    s12: float = 0.0
    s22: float = 0.0
    s1y: float = 0.0
    s2y: float = 0.0
    rise_charge: float = 0.0
    rise_points: float = 0.0
    fall_discharge: float = 0.0
    fall_points: float = 0.0
    counted_kwh: float = 0.0
    rises: int = 0
    falls: int = 0


def _empty_bands() -> tuple[BandEstimate, ...]:
    return (BandEstimate(),) * EFFICIENCY_BAND_COUNT


def _empty_crossings() -> tuple[CrossingRun, ...]:
    return (CrossingRun(),) * EFFICIENCY_BAND_COUNT


def _empty_capacity() -> tuple[CapacityBand, ...]:
    return (CapacityBand(),) * EFFICIENCY_BAND_COUNT


def _empty_runs() -> tuple[BandRun, ...]:
    return (BandRun(),) * EFFICIENCY_BAND_COUNT


def band_label(index: int) -> str:
    """The name of the state-of-charge band ``index``, e.g. ``"20-30"``."""
    low = int(index * EFFICIENCY_BAND_WIDTH)
    return f"{low}-{low + int(EFFICIENCY_BAND_WIDTH)}"


def band_efficiency(
    bands: Sequence[BandEstimate], low: float | None = None, high: float | None = None
) -> float | None:
    """The efficiency (a fraction) over the bands that lie wholly inside ``low`` to ``high``
    points (``None`` is no limit): their decayed sums added. ``None`` when none of them has a
    measurement."""
    floor = 0.0 if low is None else low
    ceiling = 100.0 if high is None else high
    total = DecayedRatio()
    for index, band in enumerate(bands):
        band_high = min(_band_high_bar(index), 100.0)
        if _band_low_bar(index) >= floor and band_high <= ceiling:
            total = DecayedRatio(num=total.num + band.ratio.num, den=total.den + band.ratio.den)
    return ratio_value(total)


@dataclass(frozen=True)
class BatteryState:
    """The whole state of the battery machine; every field is plain data (ADR-023 decision 9).

    ``bands`` are the efficiency per band of the state of charge, measured over episodes,
    ``band_runs`` the episodes still open and ``band_soc`` the last level of the state of
    charge they saw (``None`` after a gap). ``capacity`` is the rated capacity per band, over
    crossings (``rises`` and ``falls`` the ones still open), in the terms of the BMS's
    ``installed`` capacity sensor ``installed_entity`` (ADR-023 decision 15)."""

    last_slot: datetime | None = None
    # The first slot this machine took since its state began; kept, saved and restored.
    first_slot: datetime | None = None
    bands: tuple[BandEstimate, ...] = field(default_factory=_empty_bands)
    band_runs: tuple[BandRun, ...] = field(default_factory=_empty_runs)
    band_soc: float | None = None
    capacity: tuple[CapacityBand, ...] = field(default_factory=_empty_capacity)
    rises: tuple[CrossingRun, ...] = field(default_factory=_empty_crossings)
    falls: tuple[CrossingRun, ...] = field(default_factory=_empty_crossings)
    installed: float | None = None
    installed_entity: str | None = None


_NO_CONTEXT = BatteryContext()


def _seed_ratio(fraction: float) -> DecayedRatio:
    """A ratio worth about the steady-state weight of a running estimate: 1 / (1 - 0.95) kWh."""
    weight = 1.0 / (1.0 - EFF_DECAY_PER_KWH)
    return DecayedRatio(num=fraction * weight, den=weight)


def drain_seed_estimate(state: DrainState, watts: float | None) -> DrainState:
    """``state`` with the last recorded standby power as its estimate, if it has none."""
    if state.estimate is not None or watts is None or watts <= 0.0:
        return state
    return replace(state, estimate=watts)


def run_seed_estimates(
    state: RunState, charge_percent: float | None, discharge_percent: float | None
) -> RunState:
    """``state`` with the last recorded efficiencies (%) for the estimates it has none of."""
    charge, discharge = state.charge, state.discharge
    if charge.value is None and charge_percent is not None and charge_percent > 0.0:
        charge = replace(charge, ratio=_seed_ratio(charge_percent / 100.0))
    if discharge.value is None and discharge_percent is not None and discharge_percent > 0.0:
        discharge = replace(discharge, ratio=_seed_ratio(discharge_percent / 100.0))
    if charge is state.charge and discharge is state.discharge:
        return state
    return replace(state, charge=charge, discharge=discharge)


def battery_keep_estimate(rebuilt: BatteryState, previous: BatteryState | None) -> BatteryState:
    """``rebuilt``, with each band of ``previous`` that the replay measured nothing in
    (ADR-023 decision 9): for the efficiency a band without a value, for the capacity a band
    without a rated capacity. The kept capacity sums are put into the terms of the installed
    capacity the replay ended with, and the replay's ``installed`` is the previous one when it
    saw none (ADR-023 decision 15)."""
    if previous is None:
        return rebuilt
    bands = tuple(
        old if new.value is None and old.value is not None else new
        for new, old in zip(rebuilt.bands, previous.bands, strict=True)
    )
    installed, entity = rebuilt.installed, rebuilt.installed_entity
    ratio = 1.0
    if installed is None:
        installed, entity = previous.installed, previous.installed_entity
    elif (
        previous.installed is not None
        and previous.installed_entity == entity
        and previous.installed > 0.0
    ):
        ratio = installed / previous.installed
    capacity = tuple(
        _rescale_capacity(old, ratio)
        if band_fit(new) is None and band_fit(old) is not None
        else new
        for new, old in zip(rebuilt.capacity, previous.capacity, strict=True)
    )
    if (
        bands == rebuilt.bands
        and capacity == rebuilt.capacity
        and (installed, entity) == (rebuilt.installed, rebuilt.installed_entity)
    ):
        return rebuilt
    return replace(
        rebuilt, bands=bands, capacity=capacity, installed=installed, installed_entity=entity
    )


def battery_step(
    state: BatteryState, slot: BatSlot, context: BatteryContext = _NO_CONTEXT
) -> BatteryState:
    """The one transition of the machine: a slot that has settled enters.

    Slots must arrive in time order; one at or before the last processed slot is ignored.
    A slot that does not directly follow the last one (a gap), and a slot without a state of
    charge, begin all episodes and crossings again (never the estimates of the bands, nor the
    installed capacity). A change of the installed capacity is applied before the slot's steps.
    """
    if state.last_slot is not None and slot.start <= state.last_slot:
        return state
    if state.first_slot is None:
        state = replace(state, first_slot=slot.start)
    if state.last_slot is None or slot.start != state.last_slot + _DRAIN_SLOT or slot.soc is None:
        state = BatteryState(
            first_slot=state.first_slot,
            bands=state.bands,
            capacity=state.capacity,
            installed=state.installed,
            installed_entity=state.installed_entity,
        )
    state = _apply_installed(state, slot.installed_level, context)
    if slot.soc is None:
        return replace(state, last_slot=slot.start)
    return replace(_band_step(state, slot, context), last_slot=slot.start)


def _band_step(state: BatteryState, slot: BatSlot, context: BatteryContext) -> BatteryState:
    """Count the energy of the episodes and crossings of the bands and close them, for one slot.

    A band measures episodes (``BandRun``): the energy that the charge and discharge counters
    count while the state of charge is inside the band, from when it comes back to the band's
    side of the band's bar until it passes the bar the other way (a band from 50 points on
    closes at its low bar, a lower one at its upper bar). Closed, an episode is one
    measurement of the band, Σ discharge ÷ Σ charge: it starts and ends at the same bar, so
    the energy stored has changed by one point at most, whatever the capacity. It also
    measures crossings (``CrossingRun``, ADR-023 decision 15): the energy while the state of
    charge goes once through the whole band, which shows how much energy its points hold.

    The slot's pieces run from the slot's start to the steps of the state of charge and from
    one to the next; the energy of a piece is the rise of the counters over it. A step applies
    to every band (it can pass several bars at once). A level that is not the one the state
    saw last (something was missed), and one that is not a number, begin all episodes and
    crossings again, never the estimates."""
    level = slot.soc_level
    runs, estimates = state.band_runs, state.bands
    rises, falls, capacity = state.rises, state.falls, state.capacity
    if level != state.band_soc:
        runs = _begin_runs(level)
        rises = falls = _empty_crossings()
    cursor = slot.start
    for at, new in slot.soc_events:
        runs = _count_energy(runs, level, slot, cursor, at)
        rises, falls = _count_crossing_energy(rises, falls, slot, cursor, at)
        runs, estimates = _band_transition(runs, estimates, level, new)
        rises, falls, capacity = _crossing_transition(rises, falls, capacity, level, new, context)
        level, cursor = new, at
    end = slot.start + _DRAIN_SLOT
    runs = _count_energy(runs, level, slot, cursor, end)
    rises, falls = _count_crossing_energy(rises, falls, slot, cursor, end)
    return replace(
        state,
        bands=estimates,
        band_runs=runs,
        band_soc=level,
        capacity=capacity,
        rises=rises,
        falls=falls,
    )


def _band_low_bar(index: int) -> float:
    return index * EFFICIENCY_BAND_WIDTH


def _band_high_bar(index: int) -> float:
    """The upper bar of a band; the last band has none (it holds 100)."""
    if index == EFFICIENCY_BAND_COUNT - 1:
        return float("inf")
    return (index + 1) * EFFICIENCY_BAND_WIDTH


def _beyond_bar(index: int, level: float) -> bool:
    """Whether ``level`` is beyond the bar that closes the episode of band ``index``."""
    if _band_low_bar(index) >= EFFICIENCY_BAND_HIGH_FROM:
        return level < _band_low_bar(index)
    return level >= _band_high_bar(index)


def _begin_runs(level: float | None) -> tuple[BandRun, ...]:
    """Episodes that begin at ``level``: none open, a band armed if the level is beyond its bar."""
    if level is None:
        return _empty_runs()
    return tuple(BandRun(armed=_beyond_bar(i, level)) for i in range(EFFICIENCY_BAND_COUNT))


def _band_transition(
    runs: tuple[BandRun, ...],
    estimates: tuple[BandEstimate, ...],
    previous: float | None,
    new: float | None,
) -> tuple[tuple[BandRun, ...], tuple[BandEstimate, ...]]:
    """The episodes and estimates after the state of charge steps from ``previous`` to ``new``."""
    if previous is None or new is None:
        return _begin_runs(new), estimates
    updated_runs, updated_estimates = list(runs), list(estimates)
    for index, run in enumerate(runs):
        low, high = _band_low_bar(index), _band_high_bar(index)
        if low >= EFFICIENCY_BAND_HIGH_FROM:
            closes, opens = previous >= low and new < low, previous < low and new >= low
        else:
            closes, opens = previous < high and new >= high, previous >= high and new < high
        if closes:
            updated_estimates[index] = _commit_episode(estimates[index], run)
            updated_runs[index] = BandRun(armed=True)
        else:
            updated_runs[index] = replace(
                run,
                open=run.open or (opens and run.armed),
                armed=run.armed or _beyond_bar(index, new),
            )
    return tuple(updated_runs), tuple(updated_estimates)


def _commit_episode(estimate: BandEstimate, run: BandRun) -> BandEstimate:
    """``estimate`` with the closed episode ``run`` counted, if it is to be."""
    if not run.open or run.tainted or run.kwh_in <= 0.0:
        return estimate
    return BandEstimate(
        ratio=decay_add(estimate.ratio, run.kwh_in, run.kwh_out, run.kwh_in),
        counted_kwh=estimate.counted_kwh + run.kwh_in,
        episodes=estimate.episodes + 1,
    )


def _count_energy(
    runs: tuple[BandRun, ...], level: float | None, slot: BatSlot, begin: datetime, end: datetime
) -> tuple[BandRun, ...]:
    """``runs`` with the energy of the piece ``[begin, end)`` of ``slot``, over which the state
    of charge is ``level``, added to the open episodes of the band that ``level`` is in."""
    if level is None or end <= begin:
        return runs
    counting = [
        i
        for i, run in enumerate(runs)
        if run.open and _band_low_bar(i) <= level < _band_high_bar(i)
    ]
    if not counting:
        return runs
    energy = _piece_energy(slot, begin, end)
    kwh_in, kwh_out = energy or (0.0, 0.0)
    updated = list(runs)
    for index in counting:
        run = runs[index]
        updated[index] = replace(
            run,
            kwh_in=run.kwh_in + kwh_in,
            kwh_out=run.kwh_out + kwh_out,
            tainted=run.tainted or energy is None,
        )
    return tuple(updated)


def _piece_energy(slot: BatSlot, begin: datetime, end: datetime) -> tuple[float, float] | None:
    """The energy in and out (kWh) over the piece ``[begin, end)`` of ``slot``, from the raw
    states of the counters, or ``None`` when it cannot be told."""
    charge = _counter_rise(slot.charge_level, slot.charge_events, begin, end)
    discharge = _counter_rise(slot.discharge_level, slot.discharge_events, begin, end)
    if charge is None or discharge is None:
        return None
    return charge, discharge


def _counter_rise(
    level: float | None,
    events: tuple[tuple[datetime, float | None], ...],
    begin: datetime,
    end: datetime,
) -> float | None:
    """The rise of a counter from ``begin`` to ``end``: its last numeric value at or before
    ``end`` less the one at or before ``begin``. ``None`` when it cannot be told: the counter
    has no value at ``begin``, is not a number anywhere inside the piece, or went down."""
    start = level
    for at, value in events:
        if at <= begin:
            start = value
    if start is None:
        return None
    last = start
    for at, value in events:
        if begin < at <= end:
            if value is not None:
                last = value
            elif at < end:
                return None
    return last - start if last >= start else None


def _crossing_high_bar(index: int) -> float:
    """The upper bar of a band for its crossings: the last band's is 100."""
    return min(_band_high_bar(index), 100.0)


def _count_crossing_energy(
    rises: tuple[CrossingRun, ...],
    falls: tuple[CrossingRun, ...],
    slot: BatSlot,
    begin: datetime,
    end: datetime,
) -> tuple[tuple[CrossingRun, ...], tuple[CrossingRun, ...]]:
    """The open crossings with the energy of the piece ``[begin, end)`` of ``slot`` added: an
    open crossing counts whatever the level is, since it ends when the level leaves the band
    (ADR-023 decision 15)."""
    if end <= begin or not any(run.open for run in (*rises, *falls)):
        return rises, falls
    energy = _piece_energy(slot, begin, end)
    charge, discharge = energy or (0.0, 0.0)

    def counted(runs: tuple[CrossingRun, ...]) -> tuple[CrossingRun, ...]:
        return tuple(
            replace(
                run,
                charge=run.charge + charge,
                discharge=run.discharge + discharge,
                tainted=run.tainted or energy is None,
            )
            if run.open
            else run
            for run in runs
        )

    return counted(rises), counted(falls)


def _crossing_transition(
    rises: tuple[CrossingRun, ...],
    falls: tuple[CrossingRun, ...],
    capacity: tuple[CapacityBand, ...],
    previous: float | None,
    new: float | None,
    context: BatteryContext,
) -> tuple[tuple[CrossingRun, ...], tuple[CrossingRun, ...], tuple[CapacityBand, ...]]:
    """The crossings and the rated capacities after the state of charge steps from
    ``previous`` to ``new`` (ADR-023 decision 15).

    A rise opens when the level steps into the band from below its low bar, to at most
    ``CROSSING_TOLERANCE`` above it; it closes when a step reaches the upper bar or above, at
    most the tolerance above it; it is cancelled if the level falls below the low bar first
    (or beyond the tolerance above the bar). A fall is the mirror image. Band 0 has none."""
    if previous is None or new is None:
        return _empty_crossings(), _empty_crossings(), capacity
    new_rises, new_falls, new_capacity = list(rises), list(falls), list(capacity)
    for index in range(1, EFFICIENCY_BAND_COUNT):
        low, high = _band_low_bar(index), _crossing_high_bar(index)
        rise, fall = rises[index], falls[index]
        if rise.open:
            if new < low:
                new_rises[index] = CrossingRun()
            elif new >= high:
                if new <= high + CROSSING_TOLERANCE:
                    new_capacity[index] = _commit_crossing(capacity[index], rise, new, context)
                new_rises[index] = CrossingRun()
        elif previous < low and low <= new <= low + CROSSING_TOLERANCE:
            new_rises[index] = CrossingRun(open=True, start_soc=new)
        if fall.open:
            if new >= high:
                new_falls[index] = CrossingRun()
            elif new < low:
                if new >= low - CROSSING_TOLERANCE:
                    new_capacity[index] = _commit_crossing(new_capacity[index], fall, new, context)
                new_falls[index] = CrossingRun()
        elif previous >= high and high - CROSSING_TOLERANCE <= new < high:
            new_falls[index] = CrossingRun(open=True, start_soc=new)
    return tuple(new_rises), tuple(new_falls), tuple(new_capacity)


def _commit_crossing(
    band: CapacityBand, run: CrossingRun, end: float, context: BatteryContext
) -> CapacityBand:
    """``band`` with the closed crossing ``run`` (ending at the level ``end``) counted, if it
    is to be: not tainted, and **pure** (ADR-023 decision 15): a rise whose discharge counter
    rose by at most one resolution step, a fall whose charge counter rose by at most one. A
    resolution that is not known yet (a fresh install) is 0: any reading of the other counter
    then invalidates the crossing."""
    if run.tainted:
        return band
    change = end - run.start_soc
    if change == 0.0:
        return band
    other, resolution = (
        (run.discharge, context.discharge_resolution)
        if change > 0.0
        else (run.charge, context.charge_resolution)
    )
    if other > (resolution or 0.0) + _RESOLUTION_SLACK_KWH:
        return band
    if run.charge + run.discharge <= 0.0:
        return band
    return _add_crossing(band, change / 100.0, run.charge, run.discharge)


def _add_crossing(band: CapacityBand, x1: float, charge: float, discharge: float) -> CapacityBand:
    """``band`` with one measurement: the SoC changed by ``x1`` (in units of 100 points) while
    the counters counted ``charge`` and ``discharge``. The sums decay at 5 % per kWh moved."""
    x2 = charge + discharge
    y = charge - discharge
    decay = EFF_DECAY_PER_KWH**x2
    rise = x1 > 0.0
    return CapacityBand(
        s11=decay * band.s11 + x1 * x1,
        s12=decay * band.s12 + x1 * x2,
        s22=decay * band.s22 + x2 * x2,
        s1y=decay * band.s1y + x1 * y,
        s2y=decay * band.s2y + x2 * y,
        rise_charge=decay * band.rise_charge + (charge if rise else 0.0),
        rise_points=decay * band.rise_points + (x1 if rise else 0.0),
        fall_discharge=decay * band.fall_discharge + (0.0 if rise else discharge),
        fall_points=decay * band.fall_points + (0.0 if rise else -x1),
        counted_kwh=band.counted_kwh + x2,
        rises=band.rises + (1 if rise else 0),
        falls=band.falls + (0 if rise else 1),
    )


def _rescale_capacity(band: CapacityBand, ratio: float) -> CapacityBand:
    """``band`` as the battery would have measured it with ``ratio`` times the capacity
    (ADR-023 decision 15): the energy x2 and y scale by ``ratio`` and x1 does not, so the fit
    gives ``ratio`` times the capacity and the same loss per kWh moved."""
    if ratio == 1.0:
        return band
    return replace(
        band,
        s12=band.s12 * ratio,
        s22=band.s22 * ratio * ratio,
        s1y=band.s1y * ratio,
        s2y=band.s2y * ratio * ratio,
        rise_charge=band.rise_charge * ratio,
        fall_discharge=band.fall_discharge * ratio,
        counted_kwh=band.counted_kwh * ratio,
    )


def _apply_installed(
    state: BatteryState, level: float | None, context: BatteryContext
) -> BatteryState:
    """The state after the installed capacity ``level`` is seen at a slot's start (ADR-023
    decision 15). Any change of it from the one the state knows, of the same sensor, is a
    stack change: the open crossings are cancelled and the rated capacities are rewritten
    into the terms of the new level. A first level, a level of another sensor and a slot
    without a level only record or change nothing; without a sensor nothing happens."""
    entity = context.installed_entity
    if entity is None or level is None or not math.isfinite(level) or level <= 0.0:
        return state
    if state.installed_entity != entity or state.installed is None or state.installed <= 0.0:
        return replace(state, installed=level, installed_entity=entity)
    if level == state.installed:
        return state
    ratio = level / state.installed
    return replace(
        state,
        capacity=tuple(_rescale_capacity(band, ratio) for band in state.capacity),
        rises=_empty_crossings(),
        falls=_empty_crossings(),
        installed=level,
    )


def band_fit(band: CapacityBand) -> tuple[float, float] | None:
    """The rated capacity ``C`` (kWh per 100 points) and the loss per kWh moved ``k`` (a
    fraction) of one band: the solution of its 2×2 normal equations. ``None`` without
    ``CAPACITY_MIN_CROSSINGS`` rises and as many falls, with a badly conditioned fit, and
    when ``C`` is not positive (ADR-023 decision 15)."""
    if band.rises < CAPACITY_MIN_CROSSINGS or band.falls < CAPACITY_MIN_CROSSINGS:
        return None
    scale = band.s11 * band.s22
    det = scale - band.s12 * band.s12
    if scale <= 0.0 or det <= _FIT_MIN_DET * scale:
        return None
    capacity = (band.s1y * band.s22 - band.s12 * band.s2y) / det
    loss = (band.s11 * band.s2y - band.s12 * band.s1y) / det
    if not (math.isfinite(capacity) and math.isfinite(loss)) or capacity <= 0.0:
        return None
    return capacity, loss


def _band_bound_discharge(band: CapacityBand) -> float | None:
    """The lower bound of the capacity: what the falls gave out per 100 points."""
    return band.fall_discharge / band.fall_points if band.fall_points > 0.0 else None


def _band_bound_charge(band: CapacityBand) -> float | None:
    """The upper bound of the capacity: what the rises took in per 100 points."""
    return band.rise_charge / band.rise_points if band.rise_points > 0.0 else None


def _band_in_range(index: int, low: float | None, high: float | None) -> bool:
    """Whether band ``index`` lies wholly inside ``low`` to ``high`` points (``None`` is no
    limit), the rule of ``band_efficiency``."""
    floor = 0.0 if low is None else low
    ceiling = 100.0 if high is None else high
    return _band_low_bar(index) >= floor and min(_band_high_bar(index), 100.0) <= ceiling


@dataclass(frozen=True)
class CapacityResult:
    """The calculated battery capacity (kWh), the loss per kWh moved (a fraction) and the two
    bounds, each the mean over the bands in range weighted by their counted kWh moved, with the
    number of crossings and the kWh moved of those bands."""

    capacity: float
    loss: float | None
    from_discharge: float | None
    from_charge: float | None
    crossings: int
    counted_kwh: float


def capacity_result(
    bands: Sequence[CapacityBand], low: float | None = None, high: float | None = None
) -> CapacityResult | None:
    """The overall capacity over the bands that lie wholly inside ``low`` to ``high`` points,
    weighted by each band's counted kWh moved. ``None`` while no band in range has a rated
    capacity (ADR-023 decision 15)."""
    in_range = [band for index, band in enumerate(bands) if _band_in_range(index, low, high)]

    def weighted(pick: Callable[[CapacityBand], float | None]) -> float | None:
        total = weight = 0.0
        for band in in_range:
            value = pick(band)
            if value is not None and band.counted_kwh > 0.0:
                total += band.counted_kwh * value
                weight += band.counted_kwh
        return total / weight if weight > 0.0 else None

    capacity = weighted(lambda band: (fit := band_fit(band)) and fit[0])
    if capacity is None:
        return None
    return CapacityResult(
        capacity=capacity,
        loss=weighted(lambda band: (fit := band_fit(band)) and fit[1]),
        from_discharge=weighted(_band_bound_discharge),
        from_charge=weighted(_band_bound_charge),
        crossings=sum(band.rises + band.falls for band in in_range),
        counted_kwh=sum(band.counted_kwh for band in in_range),
    )


def battery_feed(
    state: BatteryState,
    slots: Iterable[BatSlot],
    now: datetime,
    delay: timedelta = EFF_VALIDATION_DELAY,
    context: BatteryContext = _NO_CONTEXT,
) -> BatteryState:
    """Feed time-ordered slots; only those at least ``delay`` old at ``now`` enter.

    A slot that is too young stops the feed (every later one is younger): it enters at a
    later call, so feeding slot by slot or in batches gives the same result.
    """
    cutoff = now - delay
    for slot in sorted(slots, key=lambda s: s.start):
        if slot.start > cutoff:
            break
        state = battery_step(state, slot, context)
    return state


def battery_restore_data(state: BatteryState) -> dict[str, Any]:
    """The whole state as plain JSON types."""
    return {
        "last_slot": state.last_slot.isoformat() if state.last_slot else None,
        "first_slot": state.first_slot.isoformat() if state.first_slot else None,
        "bands": [
            {
                "num": b.ratio.num,
                "den": b.ratio.den,
                "counted_kwh": b.counted_kwh,
                "episodes": b.episodes,
            }
            for b in state.bands
        ],
        "band_runs": [
            {
                "armed": r.armed,
                "open": r.open,
                "kwh_in": r.kwh_in,
                "kwh_out": r.kwh_out,
                "tainted": r.tainted,
            }
            for r in state.band_runs
        ],
        "band_soc": state.band_soc,
        "capacity": [
            {
                "s11": b.s11,
                "s12": b.s12,
                "s22": b.s22,
                "s1y": b.s1y,
                "s2y": b.s2y,
                "rise_charge": b.rise_charge,
                "rise_points": b.rise_points,
                "fall_discharge": b.fall_discharge,
                "fall_points": b.fall_points,
                "counted_kwh": b.counted_kwh,
                "rises": b.rises,
                "falls": b.falls,
            }
            for b in state.capacity
        ],
        "rises": [_crossing_data(run) for run in state.rises],
        "falls": [_crossing_data(run) for run in state.falls],
        "installed": state.installed,
        "installed_entity": state.installed_entity,
    }


def _crossing_data(run: CrossingRun) -> dict[str, Any]:
    return {
        "open": run.open,
        "start_soc": run.start_soc,
        "charge_kwh": run.charge,
        "discharge_kwh": run.discharge,
        "tainted": run.tainted,
    }


_CAPACITY_SUMS = (
    "s11",
    "s12",
    "s22",
    "s1y",
    "s2y",
    "rise_charge",
    "rise_points",
    "fall_discharge",
    "fall_points",
    "counted_kwh",
)


def _capacity_from_data(data: Any) -> tuple[CapacityBand, ...]:
    """The stored rated capacities; any that is unusable (or all of them, for data from before
    they existed) starts empty, which a replay of the last days fills again."""
    bands = list(_empty_capacity())
    if not isinstance(data, list) or len(data) != EFFICIENCY_BAND_COUNT:
        return tuple(bands)
    for index, item in enumerate(data):
        if not isinstance(item, Mapping):
            continue
        sums = {
            key: _restore_number(item.get(key), minimum=-float("inf")) for key in _CAPACITY_SUMS
        }
        rises, falls = item.get("rises"), item.get("falls")
        counts_ok = all(
            isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in (rises, falls)
        )
        if counts_ok and all(value is not None for value in sums.values()):
            bands[index] = CapacityBand(**sums, rises=rises, falls=falls)  # type: ignore[arg-type]
    return tuple(bands)


def _crossings_from_data(data: Any, level: float | None) -> tuple[CrossingRun, ...]:
    """The stored open crossings. They need the last level of the state of charge: unusable
    ones (any of the twenty) and an unusable level give none, which only means that they
    begin again."""
    if level is None or not isinstance(data, list) or len(data) != EFFICIENCY_BAND_COUNT:
        return _empty_crossings()
    runs: list[CrossingRun] = []
    for item in data:
        if not isinstance(item, Mapping):
            return _empty_crossings()
        start = _restore_number(item.get("start_soc"), minimum=-float("inf"))
        charge = _restore_number(item.get("charge_kwh"))
        discharge = _restore_number(item.get("discharge_kwh"))
        is_open, tainted = item.get("open"), item.get("tainted")
        if (
            start is None
            or charge is None
            or discharge is None
            or not isinstance(is_open, bool)
            or not isinstance(tainted, bool)
        ):
            return _empty_crossings()
        runs.append(CrossingRun(is_open, start, charge, discharge, tainted))
    return tuple(runs)


def _bands_from_data(data: Any) -> tuple[BandEstimate, ...]:
    """The stored bands; any that is unusable (or all of them, for data from before they
    existed) starts empty, which a replay of the last days fills again."""
    bands = list(_empty_bands())
    if not isinstance(data, list) or len(data) != EFFICIENCY_BAND_COUNT:
        return tuple(bands)
    for index, item in enumerate(data):
        if not isinstance(item, Mapping):
            continue
        num = _restore_number(item.get("num"), minimum=-float("inf"))
        den = _restore_number(item.get("den"), minimum=-float("inf"))
        kwh = _restore_number(item.get("counted_kwh"), minimum=-float("inf"))
        episodes = item.get("episodes", 0)  # data from before the episodes had none
        if isinstance(episodes, bool) or not isinstance(episodes, int) or episodes < 0:
            continue
        if num is not None and den is not None and kwh is not None:
            bands[index] = BandEstimate(
                ratio=DecayedRatio(num, den), counted_kwh=kwh, episodes=episodes
            )
    return tuple(bands)


def _band_runs_from_data(data: Any, soc: Any) -> tuple[tuple[BandRun, ...], float | None]:
    """The stored episodes and the last state of charge they saw. Episodes need that level:
    unusable ones (any of the ten) and unusable levels give none, which only means that
    they begin again."""
    level = _restore_number(soc, minimum=-float("inf"))
    if level is None or not isinstance(data, list) or len(data) != EFFICIENCY_BAND_COUNT:
        return _empty_runs(), None
    runs: list[BandRun] = []
    for item in data:
        if not isinstance(item, Mapping):
            return _empty_runs(), None
        kwh_in = _restore_number(item.get("kwh_in"))
        kwh_out = _restore_number(item.get("kwh_out"))
        armed, is_open, tainted = item.get("armed"), item.get("open"), item.get("tainted")
        if (
            kwh_in is None
            or kwh_out is None
            or not isinstance(armed, bool)
            or not isinstance(is_open, bool)
            or not isinstance(tainted, bool)
        ):
            return _empty_runs(), None
        runs.append(BandRun(armed, is_open, kwh_in, kwh_out, tainted))
    return tuple(runs), level


def battery_state_from_restore(data: Mapping[str, Any]) -> BatteryState | None:
    """The state to continue from, or ``None`` when ``data`` is unusable (the caller then
    starts from nothing, which is correct: a replay of the last days measures the bands again).
    Data of the earlier method (valley spans, with a hysteresis) is read for what it still
    holds: the slots and the bands."""
    last_slot = _restore_time(data.get("last_slot"))
    if last_slot is None:
        return None
    band_runs, band_soc = _band_runs_from_data(data.get("band_runs"), data.get("band_soc"))
    installed = _restore_number(data.get("installed"))
    entity = data.get("installed_entity")
    if installed is None or installed <= 0.0 or not isinstance(entity, str) or not entity:
        installed, entity = None, None
    return BatteryState(
        last_slot=last_slot,
        first_slot=_restore_time(data.get("first_slot")),
        bands=_bands_from_data(data.get("bands")),
        band_runs=band_runs,
        band_soc=band_soc,
        capacity=_capacity_from_data(data.get("capacity")),
        rises=_crossings_from_data(data.get("rises"), band_soc),
        falls=_crossings_from_data(data.get("falls"), band_soc),
        installed=installed,
        installed_entity=entity,
    )


# ---------------------------------------------------------------------------
# The raw states of the SoC sensor and of the counters as the steps of each slot
# ---------------------------------------------------------------------------
LevelSteps = tuple[float | None, tuple[tuple[datetime, float | None], ...]]


def soc_steps_by_slot(
    rows: Iterable[tuple[datetime, str]], slots: Iterable[datetime]
) -> dict[datetime, LevelSteps]:
    """The state-of-charge steps of each slot from the sensor's raw states ``(time, state)``.

    For each slot start: the level in effect at it (the last state at or before it; ``None``
    when there is none or it is not a number) and the changes after it and before the slot's
    end, ``(time, points)``, ``None`` for a state that is not a number. A state that repeats
    the level is no change and is left out. A run of states that are not numbers that lasts no
    longer than ``OUTAGE_BRIDGE`` (from its first state to the next number) is dropped; one
    that lasts longer, or is still open at the end of the rows, stays a ``None``.
    """
    return _steps_by_slot([(at, _soc_points(state)) for at, state in rows], slots)


def counter_steps_by_slot(
    rows: Iterable[tuple[datetime, str]], slots: Iterable[datetime], unit: str
) -> dict[datetime, LevelSteps]:
    """Like ``soc_steps_by_slot`` for a cumulative energy counter, in kWh. A counter in ``unit``
    ``kWh`` is read as it is, any other as Wh (the convention of the energy counters)."""
    per_kwh = 1.0 if unit == "kWh" else 1000.0
    values = [(at, _soc_points(state)) for at, state in rows]
    return _steps_by_slot([(at, None if v is None else v / per_kwh) for at, v in values], slots)


def _bridge_outages(
    values: list[tuple[datetime, float | None]],
) -> list[tuple[datetime, float | None]]:
    """``values`` without the runs of ``None`` that last no longer than ``OUTAGE_BRIDGE`` and
    follow a number: the value before them holds."""
    bridged: list[tuple[datetime, float | None]] = []
    index = 0
    while index < len(values):
        at, value = values[index]
        if value is not None:
            bridged.append((at, value))
            index += 1
            continue
        stop = index
        while stop < len(values) and values[stop][1] is None:
            stop += 1
        short = stop < len(values) and values[stop][0] - at <= OUTAGE_BRIDGE
        if not (short and bridged):
            bridged.extend(values[index:stop])
        index = stop
    return bridged


def _steps_by_slot(
    rows: list[tuple[datetime, float | None]], slots: Iterable[datetime]
) -> dict[datetime, LevelSteps]:
    values = _bridge_outages(sorted(rows, key=lambda r: r[0]))
    result: dict[datetime, LevelSteps] = {}
    index, level = 0, None
    for slot in sorted(slots):
        while index < len(values) and values[index][0] <= slot:
            level = values[index][1]
            index += 1
        events: list[tuple[datetime, float | None]] = []
        held = level
        position = index
        while position < len(values) and values[position][0] < slot + _DRAIN_SLOT:
            at, value = values[position]
            if value != held:
                events.append((at, value))
                held = value
            position += 1
        result[slot] = (level, tuple(events))
    return result


def _soc_points(state: str) -> float | None:
    """A raw state of the SoC sensor (or of a counter) as a number, ``None`` when it is not a
    finite number."""
    try:
        value = float(state)
    except ValueError:
        return None
    return value if value == value and abs(value) != float("inf") else None
