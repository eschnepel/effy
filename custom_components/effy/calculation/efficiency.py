"""Charge and discharge efficiency from pure runs (ADR-023).

Pure: no Home Assistant, no I/O (ADR-000 §3).
"""

from __future__ import annotations
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal
from .common import (
    _DRAIN_SLOT,
    _restore_number,
    _restore_time,
)
from .drain import (
    DRAIN_VALIDATION_DELAY,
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
