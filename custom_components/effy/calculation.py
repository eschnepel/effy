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

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta, timezone, tzinfo
from typing import Any, Literal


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


def drain_activity_start(state: DrainState) -> datetime | None:
    """The oldest slot whose activity the machine still needs: the slot before the
    first peak of the armed turn or of any pending interval (``None`` if neither)."""
    starts = [_slot_aligned(p.t1, _DRAIN_SLOT) for p in state.pending]
    if state.armed is not None:
        starts.append(_slot_aligned(state.armed.t, _DRAIN_SLOT))
    return min(starts) - _DRAIN_SLOT if starts else None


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
    energy-family sensor, both are exactly one step (ADR-018 §3, D1/D2)."""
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
    if not same or (state.suppress_until is not None and slot <= state.suppress_until):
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
    }


def _restore_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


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
    return DrainState(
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
# starts again within 15 minutes is one run (ADR-023 Amendment 2026-12-02).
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
    counted nothing for it (ADR-023 Amendment 2026-11-29)."""
    if previous is None:
        return rebuilt
    charge, discharge = rebuilt.charge, rebuilt.discharge
    if charge.value is None and previous.charge.value is not None:
        charge = previous.charge
    if discharge.value is None and previous.discharge.value is not None:
        discharge = previous.discharge
    if charge is rebuilt.charge and discharge is rebuilt.discharge:
        return rebuilt
    return replace(rebuilt, charge=charge, discharge=discharge)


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
    gap (ADR-023 Amendment 2026-11-04), not a flow. Other sensors (PV inputs) stay."""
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
    when the slot cannot be bridged (ADR-023 Amendment 2026-12-02).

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
    # Absent in data saved before ADR-023 Amendment 2026-12-02; unusable data is no bridge.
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


def rebuild_summary(state: DrainState | RunState | ValleyState) -> dict[str, Any]:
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
        summary["percent"] = percent(state.estimate.value)
        summary["counted_kwh"] = round(state.estimate.counted_kwh, 9)
        summary["counted_spans"] = state.estimate.counted_spans
        summary["dropped_spans"] = state.dropped_spans
    return summary


# ---------------------------------------------------------------------------
# Battery efficiency over valley spans (ADR-023 decision 6)
# ---------------------------------------------------------------------------
# The machine measures how much of the energy that a battery used up (its charge less
# the change in the energy stored) it gave back, between two valleys of the state of
# charge. A *valley* is a zigzag of the SoC with a threshold, the valley hysteresis H:
#
#   seek:  track the lowest point L; every slot at or below L + 10 (the band) is in the
#          valley; when the SoC has risen to L + H the valley is real and ends at the
#          last slot in the band. A *span* opens there.
#   span:  track the peak; after it, the running minima (``records``) of the SoC. The
#          lowest one is L2. When L2 has fallen H below the peak and the SoC then rises to
#          L2 + H, the next valley is real, begins at the first record in the band of L2,
#          and the span closes there: it is measured, and the next span opens at the end
#          of the new valley.
#
# Only the sums are kept, never the slots: the sums since the last slot in the band (the
# next span's start), the sums at each record (the span's end) and the sums since the
# span's start. A slot enters, as for the pure runs, only when it is 125 min old (a late
# counter jump has redistributed its energy by then): so a span can only close on a rise
# whose valley begins long before it is old enough, and the closing "waits until the next
# valley is real and its beginning is 125 min old" (decision 6) without a clock here.

# The band of a valley: the slots within this many points of its lowest point (a constant).
VALLEY_BAND = 10.0
# The efficiency per band of the state of charge: ten bands of 10 points (the last one holds 100).
EFFICIENCY_BAND_WIDTH = 10.0
EFFICIENCY_BAND_COUNT = 10
# A band from this many points on closes its episode when the state of charge falls below its
# low bar; a lower band when it rises to its upper bar.
EFFICIENCY_BAND_HIGH_FROM = 50.0
# A run of states of a sensor (the state of charge, a counter) that are not numbers and last no
# longer than this is dropped, as if it had not happened.
OUTAGE_BRIDGE = timedelta(minutes=5)
# A span is dropped when its capacity differs from the one at its start by more than this.
CAPACITY_TOLERANCE = 0.01

# Why a span was dropped (only the span: the estimate is never reset by one).
SPAN_DROP_MISSING_ENERGY: Literal["missing_energy"] = "missing_energy"
SPAN_DROP_CAPACITY_UNAVAILABLE: Literal["capacity_unavailable"] = "capacity_unavailable"
SPAN_DROP_CAPACITY_CHANGED: Literal["capacity_changed"] = "capacity_changed"
SPAN_DROP_NO_NET_INPUT: Literal["no_net_input"] = "no_net_input"
SpanDrop = Literal["missing_energy", "capacity_unavailable", "capacity_changed", "no_net_input"]
_SPAN_DROPS = (
    SPAN_DROP_MISSING_ENERGY,
    SPAN_DROP_CAPACITY_UNAVAILABLE,
    SPAN_DROP_CAPACITY_CHANGED,
    SPAN_DROP_NO_NET_INPUT,
)


@dataclass(frozen=True)
class BatSlot:
    """One slot of the battery's statistics. ``soc`` is the mean state of charge in points,
    ``None`` when the slot has none; ``charge_kwh`` and ``discharge_kwh`` are the energies of
    the charge and discharge counters, ``None`` when the slot has no statistic of one;
    ``capacity_kwh`` is the battery capacity in effect in the slot, ``None`` when unavailable.
    ``soc_level`` is the state of charge in effect at the start of the slot and ``soc_events``
    the changes of it inside the slot (after its start, before its end), as the raw states of
    the SoC sensor show them: ``(time, points)``, ``None`` for a state that is not a number.
    ``charge_level``, ``charge_events``, ``discharge_level`` and ``discharge_events`` are the
    same for the raw states of the charge and discharge counters, in kWh (cumulative).
    The efficiency per band follows these states; the valley machine itself uses ``soc`` and
    the energies.
    """

    start: datetime
    soc: float | None
    charge_kwh: float | None
    discharge_kwh: float | None
    capacity_kwh: float | None
    soc_level: float | None = None
    soc_events: tuple[tuple[datetime, float | None], ...] = ()
    charge_level: float | None = None
    charge_events: tuple[tuple[datetime, float | None], ...] = ()
    discharge_level: float | None = None
    discharge_events: tuple[tuple[datetime, float | None], ...] = ()


@dataclass(frozen=True)
class SpanSums:
    """The sums from the middle of the slot ``start`` to the end of the last slot processed:
    half of the first slot and all of the others. ``soc`` and ``capacity`` are those of the
    first slot (a capacity that is not a positive number is ``None``); ``problem`` is the
    first reason the span cannot be measured, if any slot since had one."""

    start: datetime
    soc: float
    capacity: float | None
    charge: float
    discharge: float
    problem: SpanDrop | None = None


@dataclass(frozen=True)
class SpanPoint:
    """A candidate for the span's end: the slot ``start`` with its own ``soc`` and
    ``capacity``, and the span's sums from its start to the *middle* of this slot."""

    start: datetime
    soc: float
    capacity: float | None
    charge: float
    discharge: float
    problem: SpanDrop | None = None


@dataclass(frozen=True)
class ValleyEstimate:
    """The battery efficiency: the decayed sums and what the sensor shows as attributes."""

    ratio: DecayedRatio = field(default_factory=DecayedRatio)
    # Σ (charge − Δstored) of the counted spans since the estimate began (ADR-023 decision 2).
    counted_kwh: float = 0.0
    counted_spans: int = 0
    # The last counted span's own ratio (not the estimate), where it began and where it ended
    # (the starts of its boundary slots).
    last_value: float | None = None
    last_span_begin: datetime | None = None
    last_span_end: datetime | None = None

    @property
    def value(self) -> float | None:
        return ratio_value(self.ratio)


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


def _empty_bands() -> tuple[BandEstimate, ...]:
    return (BandEstimate(),) * EFFICIENCY_BAND_COUNT


def _empty_runs() -> tuple[BandRun, ...]:
    return (BandRun(),) * EFFICIENCY_BAND_COUNT


def band_label(index: int) -> str:
    """The name of the state-of-charge band ``index``, e.g. ``"20-30"``."""
    low = int(index * EFFICIENCY_BAND_WIDTH)
    return f"{low}-{low + int(EFFICIENCY_BAND_WIDTH)}"


@dataclass(frozen=True)
class ValleyState:
    """The whole state of the valley machine; every field is plain data (ADR-023 decision 9).

    ``span is None``: seeking the first valley; ``low`` is the lowest point of the valley
    candidate and ``band`` the sums since its last slot in the band. ``span`` is set: the
    span is open since a valley that is real; ``peak`` is the highest SoC since, ``records``
    the running minima after it (only those within the band of the last one) and, when there
    are any, ``low`` the lowest and ``band`` the sums since its last slot in the band."""

    estimate: ValleyEstimate = field(default_factory=ValleyEstimate)
    low: float | None = None
    band: SpanSums | None = None
    span: SpanSums | None = None
    peak: float | None = None
    records: tuple[SpanPoint, ...] = ()
    last_slot: datetime | None = None
    # The first slot this machine took since its state began; kept, saved and restored.
    first_slot: datetime | None = None
    # Spans that could not be measured, and why the last one could not.
    dropped_spans: int = 0
    last_drop: SpanDrop | None = None
    # The efficiency per band of the state of charge, measured over episodes (independent of the
    # spans), the episodes still open and the last level of the state of charge they saw;
    # ``None`` after a gap.
    bands: tuple[BandEstimate, ...] = field(default_factory=_empty_bands)
    band_runs: tuple[BandRun, ...] = field(default_factory=_empty_runs)
    band_soc: float | None = None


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


def valley_seed_estimate(state: ValleyState, percent: float | None) -> ValleyState:
    """``state`` with the last recorded battery efficiency (%) as its estimate, if it has none."""
    if state.estimate.value is not None or percent is None or percent <= 0.0:
        return state
    return replace(state, estimate=replace(state.estimate, ratio=_seed_ratio(percent / 100.0)))


def valley_keep_estimate(rebuilt: ValleyState, previous: ValleyState | None) -> ValleyState:
    """``rebuilt``, with the estimate of ``previous`` when the replay measured no span
    (ADR-023 Amendment 2026-11-29), and likewise each band the replay measured nothing in."""
    if previous is not None:
        bands = tuple(
            old if new.value is None and old.value is not None else new
            for new, old in zip(rebuilt.bands, previous.bands, strict=True)
        )
        if bands != rebuilt.bands:
            rebuilt = replace(rebuilt, bands=bands)
    if rebuilt.estimate.value is not None or previous is None or previous.estimate.value is None:
        return rebuilt
    return replace(rebuilt, estimate=previous.estimate)


def _valid_capacity(capacity: float | None) -> float | None:
    return capacity if capacity is not None and capacity > 0 else None


def _slot_problem(slot: BatSlot, reference: float | None) -> SpanDrop | None:
    """Why ``slot`` spoils a span whose capacity at its start is ``reference``, if it does."""
    if slot.charge_kwh is None or slot.discharge_kwh is None:
        return SPAN_DROP_MISSING_ENERGY
    capacity = _valid_capacity(slot.capacity_kwh)
    if capacity is None or reference is None:
        return SPAN_DROP_CAPACITY_UNAVAILABLE
    if abs(capacity - reference) > CAPACITY_TOLERANCE * reference:
        return SPAN_DROP_CAPACITY_CHANGED
    return None


def _sums_start(slot: BatSlot, soc: float) -> SpanSums:
    """The sums of a span that begins in the middle of ``slot``: half of it."""
    capacity = _valid_capacity(slot.capacity_kwh)
    return SpanSums(
        start=slot.start,
        soc=soc,
        capacity=capacity,
        charge=0.5 * (slot.charge_kwh or 0.0),
        discharge=0.5 * (slot.discharge_kwh or 0.0),
        problem=_slot_problem(slot, capacity),
    )


def _sums_add(sums: SpanSums, slot: BatSlot, soc: float) -> SpanSums:
    """``sums`` with all of ``slot`` added."""
    return SpanSums(
        start=sums.start,
        soc=sums.soc,
        capacity=sums.capacity,
        charge=sums.charge + (slot.charge_kwh or 0.0),
        discharge=sums.discharge + (slot.discharge_kwh or 0.0),
        problem=sums.problem or _slot_problem(slot, sums.capacity),
    )


def _point(sums: SpanSums, slot: BatSlot, soc: float) -> SpanPoint:
    """The span's end candidate at ``slot``: the sums so far and half of ``slot``."""
    return SpanPoint(
        start=slot.start,
        soc=soc,
        capacity=_valid_capacity(slot.capacity_kwh),
        charge=sums.charge + 0.5 * (slot.charge_kwh or 0.0),
        discharge=sums.discharge + 0.5 * (slot.discharge_kwh or 0.0),
        problem=sums.problem or _slot_problem(slot, sums.capacity),
    )


def _measure_span(state: ValleyState, begin: SpanSums, end: SpanPoint) -> ValleyState:
    """The state with the span ``begin`` to ``end`` counted, or counted as dropped."""
    problem = end.problem
    gross = 0.0
    if problem is None:
        # a capacity that is missing is a problem of the slot, so there is none here
        assert begin.capacity is not None and end.capacity is not None
        delta = (end.soc * end.capacity - begin.soc * begin.capacity) / 100
        gross = end.charge - delta
        if gross <= 0:
            problem = SPAN_DROP_NO_NET_INPUT
    if problem is not None:
        return replace(state, dropped_spans=state.dropped_spans + 1, last_drop=problem)
    estimate = state.estimate
    return replace(
        state,
        estimate=ValleyEstimate(
            ratio=decay_add(estimate.ratio, gross, end.discharge, gross),
            counted_kwh=estimate.counted_kwh + gross,
            counted_spans=estimate.counted_spans + 1,
            last_value=end.discharge / gross,
            last_span_begin=begin.start,
            last_span_end=end.start,
        ),
    )


def valley_step(state: ValleyState, slot: BatSlot, hysteresis: float) -> ValleyState:
    """The one transition of the machine: a slot that has settled enters.

    Slots must arrive in time order; one at or before the last processed slot is ignored.
    A slot that does not directly follow the last one (a gap), and a slot without a state of
    charge, reset the detection (never the estimate): a span never contains one. The
    ``hysteresis`` must be above the 10-point band, else a real valley could not be told from
    its own band.
    """
    if hysteresis <= VALLEY_BAND:
        raise ValueError(f"the valley hysteresis must be above {VALLEY_BAND:g} points")
    if state.last_slot is not None and slot.start <= state.last_slot:
        return state
    if state.first_slot is None:
        state = replace(state, first_slot=slot.start)
    if state.last_slot is None or slot.start != state.last_slot + _DRAIN_SLOT or slot.soc is None:
        state = ValleyState(
            estimate=state.estimate,
            first_slot=state.first_slot,
            dropped_spans=state.dropped_spans,
            last_drop=state.last_drop,
            bands=state.bands,
        )
    if slot.soc is None:
        return replace(state, last_slot=slot.start)
    state = _band_step(state, slot)
    if state.span is None:
        return _seek_step(state, slot, slot.soc, hysteresis)
    return _span_step(state, slot, slot.soc, hysteresis)


def _band_step(state: ValleyState, slot: BatSlot) -> ValleyState:
    """Count the energy of the episodes of the bands and close them, for one slot.

    A band measures episodes (``BandRun``): the energy that the charge and discharge counters
    count while the state of charge is inside the band, from when it comes back to the band's
    side of the band's bar until it passes the bar the other way (a band from 50 points on
    closes at its low bar, a lower one at its upper bar). Closed, an episode is one
    measurement of the band, Σ discharge ÷ Σ charge: it starts and ends at the same bar, so
    the energy stored has changed by one point at most, whatever the capacity.

    The slot's pieces run from the slot's start to the steps of the state of charge and from
    one to the next; the energy of a piece is the rise of the counters over it. A step applies
    to every band (it can pass several bars at once). A level that is not the one the state
    saw last (something was missed), and one that is not a number, begin all episodes again,
    never the estimates."""
    level = slot.soc_level
    runs, estimates = state.band_runs, state.bands
    if level != state.band_soc:
        runs = _begin_runs(level)
    cursor = slot.start
    for at, new in slot.soc_events:
        runs = _count_energy(runs, level, slot, cursor, at)
        runs, estimates = _band_transition(runs, estimates, level, new)
        level, cursor = new, at
    runs = _count_energy(runs, level, slot, cursor, slot.start + _DRAIN_SLOT)
    return replace(state, bands=estimates, band_runs=runs, band_soc=level)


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


def _seek_step(state: ValleyState, slot: BatSlot, soc: float, hysteresis: float) -> ValleyState:
    """No span is open: track the valley candidate; when it is real the span opens at its end."""
    low = soc if state.low is None else min(state.low, soc)
    # In the band of the lowest point: the span could begin at this slot. Else it goes on (a
    # valley candidate that has a lowest point has a band: the first slot is in its own).
    if soc <= low + VALLEY_BAND:
        band = _sums_start(slot, soc)
    else:
        assert state.band is not None
        band = _sums_add(state.band, slot, soc)
    if soc >= low + hysteresis:
        return replace(
            state, low=None, band=None, span=band, peak=soc, records=(), last_slot=slot.start
        )
    return replace(state, low=low, band=band, last_slot=slot.start)


def _span_step(state: ValleyState, slot: BatSlot, soc: float, hysteresis: float) -> ValleyState:
    """A span is open: track the peak and the minima after it; close on the next valley."""
    span, peak, records = state.span, state.peak, state.records
    assert span is not None and peak is not None
    if records:
        low = records[-1].soc
        if peak - low >= hysteresis and soc >= low + hysteresis:
            # the next valley is real: it began at the first record in its band
            assert state.band is not None  # the records have a band
            closed = _measure_span(state, span, records[0])
            return replace(
                closed,
                low=None,
                span=_sums_add(state.band, slot, soc),
                band=None,
                peak=soc,
                records=(),
                last_slot=slot.start,
            )
    # A new peak (the latest of equal ones): what came after the old one was a wobble.
    if soc >= peak:
        return replace(
            state,
            low=None,
            band=None,
            span=_sums_add(span, slot, soc),
            peak=soc,
            records=(),
            last_slot=slot.start,
        )
    low = records[-1].soc if records else soc
    if not records or soc < low:
        low = soc
        records = tuple(
            r for r in (*records, _point(span, slot, soc)) if r.soc <= low + VALLEY_BAND
        )
    if soc <= low + VALLEY_BAND:
        band = _sums_start(slot, soc)
    else:
        assert state.band is not None  # not the first slot after the peak: the records have one
        band = _sums_add(state.band, slot, soc)
    return replace(
        state,
        low=low,
        band=band,
        span=_sums_add(span, slot, soc),
        records=records,
        last_slot=slot.start,
    )


def valley_feed(
    state: ValleyState,
    slots: Iterable[BatSlot],
    now: datetime,
    hysteresis: float,
    delay: timedelta = EFF_VALIDATION_DELAY,
) -> ValleyState:
    """Feed time-ordered slots; only those at least ``delay`` old at ``now`` enter.

    A slot that is too young stops the feed (every later one is younger): it enters at a
    later call, so feeding slot by slot or in batches gives the same result.
    """
    cutoff = now - delay
    for slot in sorted(slots, key=lambda s: s.start):
        if slot.start > cutoff:
            break
        state = valley_step(state, slot, hysteresis)
    return state


def _sums_data(sums: SpanSums | SpanPoint | None) -> dict[str, Any] | None:
    if sums is None:
        return None
    return {
        "start": sums.start.isoformat(),
        "soc": sums.soc,
        "capacity": sums.capacity,
        "charge_kwh": sums.charge,
        "discharge_kwh": sums.discharge,
        "problem": sums.problem,
    }


def valley_restore_data(state: ValleyState, hysteresis: float) -> dict[str, Any]:
    """The whole state as plain JSON types, with the hysteresis it was made with (a state
    made with another one is no state to continue from)."""
    estimate = state.estimate
    return {
        "hysteresis": hysteresis,
        "estimate": {
            "num": estimate.ratio.num,
            "den": estimate.ratio.den,
            "counted_kwh": estimate.counted_kwh,
            "counted_spans": estimate.counted_spans,
            "last_value": estimate.last_value,
            "last_span_begin": (
                estimate.last_span_begin.isoformat() if estimate.last_span_begin else None
            ),
            "last_span_end": (
                estimate.last_span_end.isoformat() if estimate.last_span_end else None
            ),
        },
        "low": state.low,
        "band": _sums_data(state.band),
        "span": _sums_data(state.span),
        "peak": state.peak,
        "records": [_sums_data(r) for r in state.records],
        "last_slot": state.last_slot.isoformat() if state.last_slot else None,
        "first_slot": state.first_slot.isoformat() if state.first_slot else None,
        "dropped_spans": state.dropped_spans,
        "last_drop": state.last_drop,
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
    }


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


def _sums_fields(
    data: Any,
) -> tuple[datetime, float, float | None, float, float, SpanDrop | None] | None:
    """The fields of a stored ``SpanSums`` or ``SpanPoint``, or ``None`` when unusable."""
    if not isinstance(data, Mapping):
        return None
    start = _restore_time(data.get("start"))
    soc = _restore_number(data.get("soc"))
    charge = _restore_number(data.get("charge_kwh"), minimum=-float("inf"))
    discharge = _restore_number(data.get("discharge_kwh"), minimum=-float("inf"))
    raw_capacity, problem = data.get("capacity"), data.get("problem")
    capacity = _restore_number(raw_capacity)
    if start is None or soc is None or charge is None or discharge is None:
        return None
    if raw_capacity is not None and (capacity is None or capacity <= 0):
        return None
    if problem is not None and problem not in _SPAN_DROPS:
        return None
    return start, soc, capacity, charge, discharge, problem


def _sums_from_data(data: Any) -> SpanSums | None:
    fields = _sums_fields(data)
    return None if fields is None else SpanSums(*fields)


def _point_from_data(data: Any) -> SpanPoint | None:
    fields = _sums_fields(data)
    return None if fields is None else SpanPoint(*fields)


def _valley_estimate_from_data(data: Any) -> ValleyEstimate | None:
    if not isinstance(data, Mapping):
        return None
    num, den = _restore_number(data.get("num")), _restore_number(data.get("den"))
    kwh, spans = _restore_number(data.get("counted_kwh")), data.get("counted_spans")
    if num is None or den is None or kwh is None:
        return None
    if isinstance(spans, bool) or not isinstance(spans, int) or spans < 0:
        return None
    begin, end = data.get("last_span_begin"), data.get("last_span_end")
    if (begin is not None and _restore_time(begin) is None) or (
        end is not None and _restore_time(end) is None
    ):
        return None
    return ValleyEstimate(
        ratio=DecayedRatio(num, den),
        counted_kwh=kwh,
        counted_spans=spans,
        last_value=_restore_number(data.get("last_value"), minimum=-float("inf")),
        last_span_begin=_restore_time(begin),
        last_span_end=_restore_time(end),
    )


def valley_state_from_restore(data: Mapping[str, Any], hysteresis: float) -> ValleyState | None:
    """The state to continue from, or ``None`` when ``data`` is unusable or was made with
    another hysteresis (the caller then starts from nothing, which is correct: a replay of the
    last days finds the valleys again)."""
    if data.get("hysteresis") != hysteresis or isinstance(data.get("hysteresis"), bool):
        return None
    estimate = _valley_estimate_from_data(data.get("estimate"))
    last_slot = _restore_time(data.get("last_slot"))
    dropped, last_drop = data.get("dropped_spans"), data.get("last_drop")
    if estimate is None or last_slot is None:
        return None
    if isinstance(dropped, bool) or not isinstance(dropped, int) or dropped < 0:
        return None
    if last_drop is not None and last_drop not in _SPAN_DROPS:
        return None
    low, peak = data.get("low"), data.get("peak")
    low = None if low is None else _restore_number(low)
    peak = None if peak is None else _restore_number(peak)
    raw_band, raw_span, raw_records = data.get("band"), data.get("span"), data.get("records")
    band = None if raw_band is None else _sums_from_data(raw_band)
    span = None if raw_span is None else _sums_from_data(raw_span)
    if not isinstance(raw_records, list):
        return None
    records = tuple(_point_from_data(r) for r in raw_records)
    if (
        (data.get("low") is not None and low is None)
        or (data.get("peak") is not None and peak is None)
        or (raw_band is not None and band is None)
        or (raw_span is not None and span is None)
        or any(r is None for r in records)
    ):
        return None
    points = tuple(r for r in records if r is not None)
    # The pieces must belong together: a valley candidate has its lowest point and its band; a
    # span has its peak; the records, the lowest point and the band after the peak go together
    # and the lowest point is the last record, each one lower than the one before.
    if span is None and (peak is not None or points):
        return None
    if span is not None and peak is None:
        return None
    if span is None and (low is None) != (band is None):
        return None
    if span is not None and (
        bool(points) != (low is not None) or bool(points) != (band is not None)
    ):
        return None
    if points and (
        low != points[-1].soc
        or any(a.soc <= b.soc for a, b in zip(points, points[1:], strict=False))
    ):
        return None
    band_runs, band_soc = _band_runs_from_data(data.get("band_runs"), data.get("band_soc"))
    return ValleyState(
        estimate=estimate,
        low=low,
        band=band,
        span=span,
        peak=peak,
        records=points,
        last_slot=last_slot,
        first_slot=_restore_time(data.get("first_slot")),
        dropped_spans=dropped,
        last_drop=last_drop,
        bands=_bands_from_data(data.get("bands")),
        band_runs=band_runs,
        band_soc=band_soc,
    )


# ---------------------------------------------------------------------------
# The capacity entity's history as the machine's capacity per slot (ADR-023 decision 6)
# ---------------------------------------------------------------------------

# The two units the options flow accepts for the capacity entity, as a factor to kWh.
_CAPACITY_TO_KWH = {"Wh": 0.001, "kWh": 1.0}


def capacity_kwh(state: str, unit: str | None) -> float | None:
    """A capacity entity's raw state in kWh, or ``None`` when it is none.

    Only Wh and kWh are known: an entity without a unit is accepted by the options flow (it
    cannot be judged there), but the feed cannot tell Wh from kWh and does not guess. A state
    that is not a positive, finite number (``unavailable``, ``unknown``, text) is none too.
    """
    factor = _CAPACITY_TO_KWH.get(unit) if unit is not None else None
    if factor is None:
        return None
    try:
        value = float(state)
    except ValueError:
        return None
    if not 0 < value < float("inf"):
        return None
    return value * factor


def capacity_by_slot(
    rows: Iterable[tuple[datetime, str, str | None]], slots: Iterable[datetime]
) -> dict[datetime, float | None]:
    """The capacity (kWh) of each slot from the entity's raw states ``(time, state, unit)``.

    The capacity of a slot is the state in effect in its *middle*: the slot's SoC is a mean and
    describes its middle (decision 6), so does its capacity; a state that comes a moment after
    the middle belongs to the next slot. A state is in effect from its time on; a slot before
    the first state has none. A change that lasts less than the slot is not seen (a flicker of
    the BMS is what the 1 % tolerance of the machine is for). ``None`` means unknown.
    """
    ordered = sorted(rows, key=lambda row: row[0])
    result: dict[datetime, float | None] = {}
    index, current = 0, None
    for slot in sorted(slots):
        middle = slot + _DRAIN_SLOT / 2
        while index < len(ordered) and ordered[index][0] <= middle:
            _time, state, unit = ordered[index]
            current = capacity_kwh(state, unit)
            index += 1
        result[slot] = current
    return result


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
