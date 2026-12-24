"""Units, reading types, the waterfall loss distribution, shares, consumption and integral rows.

Pure: no Home Assistant, no I/O (ADR-000 §3).
"""

from __future__ import annotations
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, tzinfo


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


def effective_in_original_unit(
    entity_id: str,
    distribution: LossDistribution,
    original_unit: str,
) -> float:
    """Return the effective value for a sensor converted back to its original unit."""
    return _from_w(distribution.effective_values_w[entity_id], original_unit)
