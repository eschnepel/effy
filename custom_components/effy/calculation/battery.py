"""Capacity and efficiency bands of the battery, SoC and counter steps (ADR-023).

Pure: no Home Assistant, no I/O (ADR-000 §3).
"""

from __future__ import annotations
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any
from .common import (
    _DRAIN_SLOT,
    _restore_number,
    _restore_time,
)
from .drain import (
    DrainState,
)
from .efficiency import (
    DecayedRatio,
    EFF_DECAY_PER_KWH,
    EFF_KIND_CHARGE,
    EFF_KIND_DISCHARGE,
    EFF_VALIDATION_DELAY,
    RunState,
    decay_add,
    ratio_value,
)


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
