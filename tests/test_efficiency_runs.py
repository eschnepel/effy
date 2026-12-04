"""TASK-0019 — zero-mock tests of the charge/discharge efficiency machine (ADR-023).

``calculation.py`` only (ADR-000 §6, no mocking): the classification of a slot, the
decayed ratio, the run rules (first and last slot of a run do not count), the batch
feed, the restore round trip, and a simulator of a battery system with known
efficiencies and cumulative counters that tick in 10 Wh, to see that the estimate
finds them.
"""

from __future__ import annotations

import importlib.util
import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

_calc_path = (
    Path(__file__).resolve().parent.parent / "custom_components" / "effy" / "calculation.py"
)
_spec = importlib.util.spec_from_file_location("effy_calculation_efficiency_runs", _calc_path)
assert _spec is not None and _spec.loader is not None
_calculation: Any = importlib.util.module_from_spec(_spec)
sys.modules["effy_calculation_efficiency_runs"] = _calculation
_spec.loader.exec_module(_calculation)

EffRoles = _calculation.EffRoles
EffSlot = _calculation.EffSlot
RunState = _calculation.RunState
DecayedRatio = _calculation.DecayedRatio
decay_add = _calculation.decay_add
ratio_value = _calculation.ratio_value
classify_slot = _calculation.classify_slot
run_step = _calculation.run_step
run_feed = _calculation.run_feed
run_restore_data = _calculation.run_restore_data
run_state_from_restore = _calculation.run_state_from_restore
EFF_DECAY_PER_KWH: float = _calculation.EFF_DECAY_PER_KWH
EFF_BRIDGE_MAX_SLOTS: int = _calculation.EFF_BRIDGE_MAX_SLOTS
EFF_VALIDATION_DELAY: timedelta = _calculation.EFF_VALIDATION_DELAY

UTC = timezone.utc
SLOT = timedelta(minutes=5)
T0 = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)
LATE = T0 + timedelta(days=400)  # "now" far enough that every slot has settled

GI, DIS, CH, GE, PV = "sensor.gi", "sensor.dis", "sensor.ch", "sensor.ge", "sensor.pv"
ROLES = EffRoles(grid_import=GI, discharge=DIS, charge=CH, grid_export=GE)
STANDBY = 0.002  # kWh per slot (24 W)


def when(i: int) -> datetime:
    return T0 + SLOT * i


def charge_slot(i: int, grid_in: float = 0.30, out: float = 0.27, **kw: Any) -> Any:
    return EffSlot(
        when(i),
        kw.pop("active", frozenset({GI, CH})),
        grid_import_kwh=grid_in,
        charge_kwh=out,
        standby_kwh=kw.pop("standby", STANDBY),
    )


def discharge_slot(i: int, discharge: float = 0.30, out: float = 0.27, **kw: Any) -> Any:
    return EffSlot(
        when(i),
        kw.pop("active", frozenset({DIS, GE})),
        discharge_kwh=discharge,
        grid_export_kwh=out,
        standby_kwh=kw.pop("standby", STANDBY),
    )


def idle_slot(i: int) -> Any:
    return EffSlot(when(i), frozenset(), standby_kwh=STANDBY)


def feed(slots: list[Any], state: Any = None, now: datetime = LATE) -> Any:
    return run_feed(state or RunState(), slots, ROLES, now)


class TestThePureModule:
    def test_calculation_py_imports_no_home_assistant_module(self) -> None:
        source = _calc_path.read_text(encoding="utf-8")
        imports = [line for line in source.splitlines() if line.startswith(("import ", "from "))]
        assert imports and not any("homeassistant" in line for line in imports)


class TestClassification:
    def test_charge_is_exactly_grid_import_and_charge(self) -> None:
        assert classify_slot({GI, CH}, ROLES) == "charging"
        assert classify_slot([CH, GI], ROLES) == "charging"

    def test_discharge_is_exactly_discharge_and_grid_export(self) -> None:
        assert classify_slot({DIS, GE}, ROLES) == "discharging"

    @pytest.mark.parametrize(
        "active",
        [
            set(),
            {GI},
            {CH},
            {GI, CH, PV},  # PV flows too
            {GI, CH, GE},  # grid export flows too
            {GI, CH, DIS},
            {GI, GE},  # a mix of both processes
            {DIS, CH},
            {DIS},
            {PV},
            {GI, CH, GE, DIS},
        ],
    )
    def test_anything_else_is_not_pure(self, active: set[str]) -> None:
        assert classify_slot(active, ROLES) is None

    def test_a_role_that_is_not_set_makes_its_process_impossible(self) -> None:
        no_charge = EffRoles(grid_import=GI, discharge=DIS, charge=None, grid_export=GE)
        assert classify_slot({GI}, no_charge) is None
        assert classify_slot({DIS, GE}, no_charge) == "discharging"
        assert classify_slot({GI, CH}, EffRoles()) is None


class TestDecayedRatio:
    def test_nothing_measured_has_no_value(self) -> None:
        assert ratio_value(DecayedRatio()) is None

    def test_the_first_measurement_seeds_the_ratio_without_a_cap(self) -> None:
        first = decay_add(DecayedRatio(), 0.30, out=0.27, inp=0.28)
        assert (first.num, first.den) == (0.27, 0.28)
        assert ratio_value(first) == pytest.approx(0.27 / 0.28)
        # a large measurement is not capped: one of 40 kWh dominates what is there
        big = decay_add(first, 40.0, out=36.0, inp=39.9)
        f = EFF_DECAY_PER_KWH**40.0
        assert big.num == pytest.approx(f * 0.27 + 36.0)
        assert big.den == pytest.approx(f * 0.28 + 39.9)

    def test_the_decay_is_five_percent_per_kwh_of_gross_input(self) -> None:
        one = decay_add(DecayedRatio(1.0, 2.0), 1.0, out=0.0, inp=0.0)
        assert (one.num, one.den) == pytest.approx((0.95, 1.9))
        two = decay_add(DecayedRatio(1.0, 2.0), 2.0, out=0.0, inp=0.0)
        assert (two.num, two.den) == pytest.approx((0.9025, 1.805))
        assert EFF_DECAY_PER_KWH == 0.95

    def test_in_a_steady_state_one_kwh_weighs_five_percent(self) -> None:
        ratio = DecayedRatio()
        for _ in range(500):
            ratio = decay_add(ratio, 1.0, out=0.9, inp=1.0)
        assert ratio_value(ratio) == pytest.approx(0.9)
        assert 1.0 / ratio.den == pytest.approx(1 - 0.95)

    def test_in_a_steady_state_three_kwh_weigh_14_point_3_percent(self) -> None:
        ratio = DecayedRatio()
        for _ in range(500):
            ratio = decay_add(ratio, 3.0, out=2.7, inp=3.0)
        assert 3.0 / ratio.den == pytest.approx(1 - 0.95**3)
        assert 3.0 / ratio.den == pytest.approx(0.143, abs=0.0005)

    def test_the_new_measurement_pulls_the_estimate_by_its_weight(self) -> None:
        ratio = DecayedRatio()
        for _ in range(500):
            ratio = decay_add(ratio, 1.0, out=0.9, inp=1.0)
        after = decay_add(ratio, 1.0, out=0.5, inp=1.0)
        # 5 % weight: 0.95 * 0.9 + 0.05 * 0.5 = 0.88
        assert ratio_value(after) == pytest.approx(0.88)


class TestRuns:
    def test_only_the_slots_with_two_pure_neighbours_count(self) -> None:
        for length, counted in [(1, 0), (2, 0), (3, 1), (4, 2), (10, 8)]:
            slots = [charge_slot(i, grid_in=1.0 + 0.1 * i) for i in range(length)]
            state = feed([idle_slot(-1), *slots, idle_slot(length)])
            expected = sum(1.0 + 0.1 * i for i in range(1, length - 1))
            assert state.charge.counted_kwh == pytest.approx(expected), length
            assert (state.charge.counted_runs, state.discharge.counted_runs) == (
                1 if counted else 0,
                0,
            )

    def test_an_impure_neighbour_is_not_a_pure_neighbour(self) -> None:
        pv_slot = charge_slot(3, active=frozenset({GI, CH, PV}))
        slots = [charge_slot(i, grid_in=1.0 + i, out=0.9 * (1.0 + i)) for i in (0, 1, 2)]
        slots += [pv_slot]
        slots += [charge_slot(i, grid_in=1.0 + i, out=0.9 * (1.0 + i)) for i in (4, 5, 6)]
        state = feed(slots)
        assert state.charge.counted_kwh == pytest.approx((1.0 + 1) + (1.0 + 5))  # slots 1 and 5

    def test_the_other_kind_next_to_a_run_ends_it(self) -> None:
        slots = [charge_slot(0), charge_slot(1), discharge_slot(2), discharge_slot(3)]
        state = feed(slots)
        assert state.charge.counted_kwh == 0 and state.discharge.counted_kwh == 0

    def test_a_missing_slot_or_a_gap_ends_the_run(self) -> None:
        slots = [
            charge_slot(i, grid_in=1.0 + i, out=0.9 * (1.0 + i)) for i in (0, 1, 2, 4, 5, 6)
        ]  # 3 is missing
        state = feed(slots)
        # slot 2 must not count with 4 as its neighbour: only 1 and 5 count
        assert state.charge.counted_kwh == pytest.approx((1.0 + 1) + (1.0 + 5))
        assert state.charge.counted_runs == 2

    @staticmethod
    def _quiet_slot(i: int, scale: float = 1.0) -> Any:
        # the burst has stopped: every counter only ticks, a fraction of one 10 Wh step
        return EffSlot(
            when(i),
            frozenset({GI, CH, DIS}),
            grid_import_kwh=0.002 * scale,
            charge_kwh=0.003 * scale,
            discharge_kwh=0.0002 * scale,
            standby_kwh=STANDBY,
        )

    def test_a_charge_that_stops_and_starts_within_15_minutes_is_one_run(self) -> None:
        known = RunState(resolution={GI: 0.01, CH: 0.01, DIS: 0.01, GE: 0.01})
        slots = [charge_slot(0), charge_slot(1), self._quiet_slot(2), self._quiet_slot(3)]
        slots += [charge_slot(4), charge_slot(5), idle_slot(6)]
        state = feed(slots, known)
        assert state.charge.counted_runs == 1
        # slots 1 and 4 have a bridged slot on one side and a charge slot on the other
        assert state.charge.counted_kwh == pytest.approx(0.30 * 2)
        assert feed(slots).charge.counted_runs == 0  # without a resolution nothing is bridged

    def test_a_pause_longer_than_the_bridge_ends_the_run(self) -> None:
        known = RunState(resolution={GI: 0.01, CH: 0.01, DIS: 0.01, GE: 0.01})
        pause = [self._quiet_slot(2 + n, 0.1) for n in range(EFF_BRIDGE_MAX_SLOTS + 1)]
        slots = [charge_slot(0), charge_slot(1), *pause]
        slots += [charge_slot(2 + len(pause)), charge_slot(3 + len(pause))]
        state = feed(slots, known)
        # only slot 1 counts, the bridged slots after it having taken the run's kind; the
        # slots after the pause are a run of 2 and count nothing
        assert state.charge.counted_kwh == pytest.approx(0.30)
        assert state.charge.counted_runs == 1

    def test_the_whole_bridge_holds_at_most_one_resolution_step_of_a_counter(self) -> None:
        known = RunState(resolution={GI: 0.01, CH: 0.01, DIS: 0.01, GE: 0.01})
        # 3 x 0.003 kWh of charge is within one step of 0.01, 4 x 0.003 is not
        for quiet, counted, runs in ((3, 0.90, 1), (4, 0.60, 2)):
            pause = [self._quiet_slot(2 + n) for n in range(quiet)]
            slots = [charge_slot(0), charge_slot(1), *pause]
            slots += [charge_slot(2 + quiet), charge_slot(3 + quiet), charge_slot(4 + quiet)]
            state = feed(slots, known)
            assert state.charge.counted_kwh == pytest.approx(counted), quiet
            assert state.charge.counted_runs == runs, quiet

    def test_a_quiet_slot_with_pv_or_a_moving_counter_is_not_bridged(self) -> None:
        known = RunState(resolution={GI: 0.01, CH: 0.01, DIS: 0.01, GE: 0.01})
        pv = EffSlot(when(2), frozenset({GI, CH, PV}), 0.004, 0.0, 0.006, 0.0, STANDBY)
        moving = EffSlot(when(2), frozenset({GI, CH, DIS}), 0.004, 0.05, 0.006, 0.0, STANDBY)
        for between in (pv, moving):
            slots = [charge_slot(0), charge_slot(1), between, charge_slot(3), charge_slot(4)]
            assert feed(slots, known).charge.counted_kwh == 0.0

    def test_the_bridge_survives_a_restore(self) -> None:
        known = RunState(resolution={GI: 0.01, CH: 0.01, DIS: 0.01, GE: 0.01})
        state = feed([charge_slot(0), charge_slot(1), self._quiet_slot(2)], known)
        assert state.bridged == 1 and state.bridge_kwh[CH] == pytest.approx(0.003)
        restored = run_state_from_restore(run_restore_data(state))
        assert restored is not None and restored.bridged == 1
        assert restored.bridge_kwh[CH] == pytest.approx(0.003)
        data = run_restore_data(state)
        del data["bridged"], data["bridge_kwh"]  # saved before the bridge existed
        older = run_state_from_restore(data)
        assert older is not None and older.bridged == 0 and not older.bridge_kwh

    def test_a_run_counts_once_however_many_slots_it_contributes(self) -> None:
        state = feed([charge_slot(i) for i in range(12)])
        assert state.charge.counted_runs == 1
        state = feed([idle_slot(12), *[charge_slot(i) for i in range(13, 20)]], state)
        assert state.charge.counted_runs == 2

    def test_charge_and_discharge_are_independent_estimates(self) -> None:
        slots = [charge_slot(i, 0.30, 0.27) for i in range(5)]
        slots += [idle_slot(5)]
        slots += [discharge_slot(i, 0.40, 0.34) for i in range(6, 11)]
        state = feed(slots)
        assert state.charge.value == pytest.approx(0.27 / (0.30 - STANDBY))
        assert state.discharge.value == pytest.approx(0.34 / (0.40 - STANDBY))
        assert state.charge.counted_runs == state.discharge.counted_runs == 1

    def test_a_slot_without_a_standby_statistic_is_not_counted_but_keeps_the_run(self) -> None:
        slots = [charge_slot(i, grid_in=1.0 + i) for i in range(5)]
        slots[2] = charge_slot(2, grid_in=3.0, standby=None)
        state = feed(slots)
        assert state.charge.counted_kwh == pytest.approx((1.0 + 1) + (1.0 + 3))  # 1 and 3, not 2

    def test_a_slot_whose_input_is_not_larger_than_its_standby_is_not_counted(self) -> None:
        slots = [charge_slot(i) for i in range(5)]
        slots[2] = charge_slot(2, grid_in=STANDBY, out=STANDBY / 10)
        slots[3] = charge_slot(3, grid_in=STANDBY / 2, out=STANDBY / 20)
        state = feed(slots)
        assert state.charge.counted_kwh == pytest.approx(0.30)  # slot 1 only

    def test_the_gross_input_is_the_weight_and_the_net_input_the_denominator(self) -> None:
        state = feed([charge_slot(0), charge_slot(1, 0.30, 0.27), charge_slot(2)])
        expected = decay_add(DecayedRatio(), 0.30, out=0.27, inp=0.30 - STANDBY)
        assert state.charge.ratio == expected

    def test_each_measurement_fades_what_was_there_by_its_gross_input(self) -> None:
        # a standby energy of 0.1 kWh in slots of 0.5 kWh makes gross (0.5) and net (0.4)
        # differ: the second counted slot fades the first by 0.95 ** 0.5, not 0.95 ** 0.4
        slots = [charge_slot(i, 0.5, 0.35 + 0.01 * i, standby=0.1) for i in range(4)]
        state = feed(slots)
        first = decay_add(DecayedRatio(), 0.5, out=0.36, inp=0.4)
        second = decay_add(first, 0.5, out=0.37, inp=0.4)
        assert state.charge.ratio == second
        assert (first.num * 0.95**0.5 + 0.37) == pytest.approx(second.num)

    def test_an_estimate_above_one_is_published_as_it_is(self) -> None:
        # no cap (ADR-023 decision 6): out is larger than the net input, e.g. the
        # standby power is overestimated; the value shows it instead of hiding it
        state = feed([charge_slot(i, 0.30, 0.31) for i in range(5)])
        assert state.charge.value == pytest.approx(0.31 / (0.30 - STANDBY))
        assert state.charge.value is not None and state.charge.value > 1.0
        assert state.charge.last_value is not None and state.charge.last_value > 1.0

    def test_the_attributes_describe_the_last_counted_slot(self) -> None:
        slots = [charge_slot(i, 0.30, 0.20 + 0.01 * i) for i in range(6)]
        state = feed(slots)
        assert state.charge.last_value == pytest.approx(0.24 / (0.30 - STANDBY))  # slot 4
        assert state.charge.last_end == when(4) + SLOT
        assert state.charge.counted_kwh == pytest.approx(4 * 0.30)  # slots 1..4
        assert state.discharge.last_value is None and state.discharge.last_end is None
        assert state.last_slot == when(5)


class TestAge:
    def test_a_slot_enters_only_when_it_is_125_minutes_old(self) -> None:
        assert EFF_VALIDATION_DELAY == timedelta(minutes=125)
        slots = [charge_slot(i) for i in range(5)]
        # slot 2 is counted when slot 3 enters: slot 3 must be 125 minutes old
        too_early = when(3) + EFF_VALIDATION_DELAY - timedelta(seconds=1)
        assert feed(slots, now=too_early).charge.counted_kwh == pytest.approx(0.30)  # slot 1 only
        enough = when(3) + EFF_VALIDATION_DELAY
        assert feed(slots, now=enough).charge.counted_kwh == pytest.approx(0.60)

    def test_a_too_young_slot_waits_and_enters_at_a_later_call(self) -> None:
        slots = [charge_slot(i) for i in range(8)]
        state = feed(slots, now=when(4) + EFF_VALIDATION_DELAY)
        assert state.last_slot == when(4)
        state = feed(slots, state, now=when(7) + EFF_VALIDATION_DELAY)
        assert state.last_slot == when(7)
        assert state == feed(slots)


class TestFeed:
    def _world(self) -> list[Any]:
        slots: list[Any] = []
        for i in range(40):
            if i % 13 < 6:
                slots.append(charge_slot(i, 0.30, 0.27))
            elif i % 13 < 10:
                slots.append(discharge_slot(i, 0.35, 0.31))
            elif i % 13 == 11:
                slots.append(charge_slot(i, 0.30, 0.27, active=frozenset({GI, CH, PV})))
            elif i % 13 != 10:
                slots.append(idle_slot(i))
        return slots

    def test_slot_by_slot_equals_one_batch(self) -> None:
        slots = self._world()
        batch = feed(slots)
        step = RunState()
        for slot in slots:
            step = run_step(step, slot, ROLES)
        assert step == batch
        chunks = RunState()
        for i in range(0, len(slots), 7):
            chunks = feed(slots[i : i + 7], chunks)
        assert chunks == batch

    def test_a_replay_counts_nothing_twice(self) -> None:
        slots = self._world()
        once = feed(slots)
        assert feed(slots, once) == once
        assert feed(slots[:20], once) == once

    def test_the_input_order_does_not_matter(self) -> None:
        slots = self._world()
        shuffled = list(slots)
        random.Random(3).shuffle(shuffled)
        assert feed(shuffled) == feed(slots)

    def test_the_states_are_values_the_input_is_never_changed(self) -> None:
        slots = self._world()
        before = list(slots)
        start = RunState()
        feed(slots, start)
        assert start == RunState() and slots == before


class TestTheSmearOfALateTick:
    """ADR-023 Amendment 2026-11-04: the data of 2026-11-03/04. A counter that ticks 10 Wh
    after a long idle time is redistributed back over up to two hours: a flow of a few Wh
    per slot in a counter that does not flow, or in both counters of a run that does not
    exist."""

    def test_a_small_share_of_another_counter_does_not_make_a_slot_impure(self) -> None:
        def slot(i: int) -> Any:
            return EffSlot(
                when(i),
                frozenset({GI, CH, DIS, GE}),
                grid_import_kwh=0.099,
                charge_kwh=0.09,
                discharge_kwh=0.0005,  # 0.5 % of the flow: the smear of a late tick
                grid_export_kwh=0.00048,
                standby_kwh=STANDBY,
            )

        state = feed([slot(i) for i in range(6)])
        assert state.charge.counted_kwh == pytest.approx(4 * 0.099)
        assert state.discharge.counted_kwh == 0

    def test_a_counter_with_a_real_share_still_makes_the_slot_impure(self) -> None:
        def slot(i: int) -> Any:
            return EffSlot(
                when(i),
                frozenset({GI, CH, DIS, GE}),
                grid_import_kwh=0.10,
                charge_kwh=0.09,
                discharge_kwh=0.01,  # 10 % of the flow: real
                grid_export_kwh=0.009,
                standby_kwh=STANDBY,
            )

        assert feed([slot(i) for i in range(6)]).charge.counted_kwh == 0

    def test_the_share_is_five_percent_of_the_largest_counter(self) -> None:
        share = _calculation.EFF_SIGNIFICANT_SHARE
        assert share == 0.05

        def slot(discharge: float) -> Any:
            return EffSlot(
                when(0),
                frozenset({GI, CH, DIS}),
                grid_import_kwh=1.0,
                charge_kwh=0.9,
                discharge_kwh=discharge,
            )

        assert _calculation._significant_flow(slot(0.0501), ROLES) == {GI, CH, DIS}
        assert _calculation._significant_flow(slot(0.0499), ROLES) == {GI, CH}

    def test_a_pv_input_is_never_dropped_by_the_share(self) -> None:
        slot = EffSlot(
            when(0), frozenset({GI, CH, PV}), grid_import_kwh=1.0, charge_kwh=0.9, standby_kwh=0.0
        )
        assert _calculation._significant_flow(slot, ROLES) == {GI, CH, PV}

    def test_the_smeared_tick_of_both_counters_is_not_a_run_when_the_resolution_is_known(
        self,
    ) -> None:
        # 0.01 kWh over 24 slots in grid import and charge: 156 % after the standby is taken
        slots = [charge_slot(i, 0.01 / 24, 0.01 / 24, standby=0.00015) for i in range(26)]
        known = RunState(resolution={GI: 0.01, CH: 0.01})
        assert feed(slots, known).charge.counted_runs == 0
        # without a resolution nothing is known and the slots count, as before
        assert feed(slots).charge.value == pytest.approx(1.5625)

    def test_an_input_above_the_resolution_counts_and_one_at_it_does_not(self) -> None:
        known = RunState(resolution={GI: 0.30})
        assert feed([charge_slot(i, 0.30, 0.27) for i in range(5)], known).charge.counted_kwh == 0
        known = RunState(resolution={GI: 0.29})
        counted = feed([charge_slot(i, 0.30, 0.27) for i in range(5)], known).charge.counted_kwh
        assert counted == pytest.approx(0.90)

    def test_the_input_counter_of_the_kind_decides(self) -> None:
        known = RunState(resolution={DIS: 0.5, GI: 0.01})
        state = feed([charge_slot(i) for i in range(5)] + [idle_slot(5)], known)
        assert state.charge.counted_kwh == pytest.approx(0.90)
        state = feed([discharge_slot(i) for i in range(5)], known)
        assert state.discharge.counted_kwh == 0


class TestTheResolution:
    def test_the_smallest_step_seen_is_kept(self) -> None:
        learn = _calculation.run_learn_resolution
        state = learn(RunState(), {GI: 0.02, CH: 0.01})
        state = learn(state, {GI: 0.01, DIS: 0.03})
        state = learn(state, {GI: 0.05})
        assert dict(state.resolution) == {GI: 0.01, CH: 0.01, DIS: 0.03}

    def test_nothing_new_returns_the_same_state_and_a_zero_step_is_ignored(self) -> None:
        learn = _calculation.run_learn_resolution
        state = learn(RunState(), {GI: 0.01})
        assert learn(state, {GI: 0.01}) is state
        assert learn(state, {GI: 0.0, CH: -1.0}) is state

    def test_it_survives_json_and_older_data_restores_without_it(self) -> None:
        state = feed([charge_slot(i) for i in range(5)], RunState(resolution={GI: 0.01, CH: 0.01}))
        data = json.loads(json.dumps(run_restore_data(state)))
        assert run_state_from_restore(data) == state
        del data["resolution"]
        older = run_state_from_restore(data)
        assert older is not None and dict(older.resolution) == {}

    def test_unusable_steps_are_left_out_on_restore(self) -> None:
        state = feed([charge_slot(i) for i in range(3)])
        data = json.loads(json.dumps(run_restore_data(state)))
        data["resolution"] = {GI: 0.01, CH: -1, DIS: "x", GE: 0, 7: 1.0}
        restored = run_state_from_restore(data)
        assert restored is not None and dict(restored.resolution) == {GI: 0.01}
        data["resolution"] = "nonsense"
        restored = run_state_from_restore(data)
        assert restored is not None and dict(restored.resolution) == {}


class TestRestore:
    def _state(self, count: int = 9) -> Any:
        slots = [charge_slot(i, 0.30, 0.27) for i in range(count)]
        slots += [
            idle_slot(count),
            *[discharge_slot(i, 0.4, 0.34) for i in range(count + 1, count + 6)],
        ]
        return feed(slots)

    def test_the_state_survives_json(self) -> None:
        state = self._state()
        data = json.loads(json.dumps(run_restore_data(state)))
        assert run_state_from_restore(data) == state

    def test_an_empty_state_round_trips(self) -> None:
        data = json.loads(json.dumps(run_restore_data(RunState())))
        # nothing was processed: there is no last slot, which restore does not accept
        assert run_state_from_restore(data) is None

    def test_a_restore_in_the_middle_of_a_run_continues_as_if_nothing_happened(self) -> None:
        slots = [charge_slot(i, 1.0 + 0.1 * i, 0.9) for i in range(30)]
        uninterrupted = feed(slots)
        for cut in (1, 2, 3, 11, 29):
            half = feed(slots[:cut])
            restored = run_state_from_restore(json.loads(json.dumps(run_restore_data(half))))
            assert restored == half
            assert feed(slots, restored) == uninterrupted, cut

    def test_a_restart_with_an_older_state_gives_the_same_result(self) -> None:
        slots = [charge_slot(i, 1.0 + 0.1 * i, 0.9) for i in range(30)]
        older = run_state_from_restore(run_restore_data(feed(slots[:10])))
        assert feed(slots, older) == feed(slots)

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda d: d.pop("charging"),
            lambda d: d.pop("last_slot"),
            lambda d: d.update(last_slot="not a time"),
            lambda d: d["charging"].update(num=-1.0),
            lambda d: d["charging"].update(den="x"),
            lambda d: d["discharging"].update(counted_runs=-2),
            lambda d: d["discharging"].update(counted_runs=1.5),
            lambda d: d["charging"].update(counted_kwh=float("nan")),
            lambda d: d.update(run_counted="yes"),
            lambda d: d["prev1"].update(kind="sideways"),
            lambda d: d["prev1"].update(energy_in=None),
            lambda d: d["prev1"].update(standby_kwh="lots"),
            lambda d: d.update(prev1=None),  # prev2 without prev1
            lambda d: d.update(prev2=7),
        ],
    )
    def test_unusable_data_is_refused(self, mutate: Any) -> None:
        data = json.loads(json.dumps(run_restore_data(self._state())))
        mutate(data)
        assert run_state_from_restore(data) is None

    def test_a_state_with_no_records_yet_is_accepted(self) -> None:
        state = RunState(last_slot=when(0))
        assert run_state_from_restore(run_restore_data(state)) == state


class _System:
    """A battery system with known efficiencies. Charge: of the grid import, the BMS
    keeps its standby energy and the battery receives η_c of the rest. Discharge: the
    battery gives ``d`` (the standby energy is part of it) and η_d of the rest reaches
    the grid. The counters are cumulative and tick in 10 Wh, as real ones do."""

    def __init__(self, eta_c: float, eta_d: float, seed: int = 11) -> None:
        self.eta_c, self.eta_d = eta_c, eta_d
        self.rng = random.Random(seed)
        self.cum = {"gi": 0.0, "dis": 0.0, "ch": 0.0, "ge": 0.0}
        self.shown = dict(self.cum)

    def _tick(self, key: str, energy: float) -> float:
        self.cum[key] += energy
        now = round(self.cum[key] / 0.01) * 0.01
        step = now - self.shown[key]
        self.shown[key] = now
        return step

    def slot(self, i: int, kind: str | None) -> Any:
        if kind == "charge":
            g = self.rng.uniform(0.15, 0.40)
            gi = self._tick("gi", g)
            ch = self._tick("ch", (g - STANDBY) * self.eta_c)
            return EffSlot(
                when(i), frozenset({GI, CH}), grid_import_kwh=gi, charge_kwh=ch, standby_kwh=STANDBY
            )
        if kind == "discharge":
            d = self.rng.uniform(0.15, 0.40)
            dis = self._tick("dis", d)
            ge = self._tick("ge", (d - STANDBY) * self.eta_d)
            return EffSlot(
                when(i), frozenset({DIS, GE}), discharge_kwh=dis, grid_export_kwh=ge,
                standby_kwh=STANDBY,
            )  # fmt: skip
        if kind == "mixed":  # the PV also charges: not pure, whatever the counters show
            g = self.rng.uniform(0.05, 0.2)
            return EffSlot(
                when(i), frozenset({GI, CH, PV}), grid_import_kwh=self._tick("gi", g),
                charge_kwh=self._tick("ch", g * 3), standby_kwh=STANDBY,
            )  # fmt: skip
        return EffSlot(when(i), frozenset(), standby_kwh=STANDBY)

    def world(self, days: int, start: int = 0) -> list[Any]:
        """Runs of 1 to 30 slots of one kind between idle stretches, with a few mixed
        slots and a few missing slots, as a real battery behaves."""
        slots: list[Any] = []
        i = start
        end = start + days * 288
        while i < end:
            kind = self.rng.choice(["charge", "charge", "discharge", "discharge", "mixed", None])
            for _ in range(
                self.rng.randint(1, 30)
                if kind in ("charge", "discharge")
                else self.rng.randint(1, 6)
            ):
                if self.rng.random() < 0.01:
                    i += 1  # a missing slot: a gap
                    continue
                slots.append(self.slot(i, kind))
                i += 1
        return slots


class TestTheSimulatedBattery:
    def test_the_estimates_find_the_true_efficiencies_and_stay(self) -> None:
        system = _System(eta_c=0.95, eta_d=0.93)
        slots = system.world(days=90)
        state = RunState()
        seen_c: list[float] = []
        seen_d: list[float] = []
        for slot in slots:
            state = run_step(state, slot, ROLES)
            if state.charge.counted_kwh >= 60 and state.charge.value is not None:
                seen_c.append(state.charge.value)
            if state.discharge.counted_kwh >= 60 and state.discharge.value is not None:
                seen_d.append(state.discharge.value)
        assert len(seen_c) > 1000 and len(seen_d) > 1000  # plenty of data after 60 kWh each
        # within half a percentage point after 60 kWh, and it stays there
        assert max(abs(v - 0.95) for v in seen_c) < 0.005
        assert max(abs(v - 0.93) for v in seen_d) < 0.005
        assert state.charge.counted_runs > 50 and state.discharge.counted_runs > 50

    def test_the_estimate_follows_a_change_of_efficiency(self) -> None:
        system = _System(eta_c=0.95, eta_d=0.93, seed=5)
        first = system.world(days=40)
        system.eta_c, system.eta_d = 0.90, 0.88  # the battery ages
        second = system.world(days=40, start=(first[-1].start - T0) // SLOT + 2)
        state = feed(first)
        assert state.charge.value == pytest.approx(0.95, abs=0.005)
        before = state.charge.counted_kwh
        state = feed(second, state)
        assert state.charge.counted_kwh > before + 60
        assert state.charge.value == pytest.approx(0.90, abs=0.005)
        assert state.discharge.value == pytest.approx(0.88, abs=0.005)

    def test_the_mixed_slots_would_have_spoiled_an_estimate_that_took_them(self) -> None:
        system = _System(eta_c=0.95, eta_d=0.93, seed=2)
        slots = system.world(days=30)
        impure = [s for s in slots if PV in s.active]
        assert impure  # the world has them
        # the machine ignores them: its estimate is on the true value although the mixed
        # slots charge at three times the grid import (a ratio of 3)
        assert feed(slots).charge.value == pytest.approx(0.95, abs=0.005)


class TestFirstSlot:
    """``first_slot`` is where the machine began; the attribute that shows what a replay covered."""

    def test_it_is_the_first_slot_the_machine_takes(self) -> None:
        state = feed([idle_slot(7)])
        assert state.first_slot == when(7) == state.last_slot

    def test_nothing_moves_it_afterwards(self) -> None:
        slots = [idle_slot(0), *[charge_slot(i) for i in range(1, 6)]]
        assert feed(slots).first_slot == when(0)
        assert feed([idle_slot(0), charge_slot(40)]).first_slot == when(0)  # a gap ends the run

    def test_a_slot_already_taken_or_older_does_not_set_it(self) -> None:
        state = feed([idle_slot(5)])
        assert run_step(state, idle_slot(5), ROLES) is state
        assert run_step(state, idle_slot(2), ROLES).first_slot == when(5)

    def test_it_is_saved_and_restored(self) -> None:
        state = TestRestore()._state()
        data = json.loads(json.dumps(run_restore_data(state)))
        assert data["first_slot"] == when(0).isoformat()
        restored = run_state_from_restore(data)
        assert restored is not None and restored.first_slot == when(0)

    def test_data_saved_before_the_field_existed_restores_without_it(self) -> None:
        data = json.loads(json.dumps(run_restore_data(TestRestore()._state())))
        del data["first_slot"]
        restored = run_state_from_restore(data)
        assert restored is not None and restored.first_slot is None
        assert feed([idle_slot(40)], restored).first_slot == when(40)  # the next slot sets it
