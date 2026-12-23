"""TASK-0065 — the two-stage loss fit and the efficiencies from its pinned factors (ADR-030
Amendment 2026-12-21).

Stage 1 fits the elements that are not PV inputs on the slots without a PV contribution; stage 2
fits the PV inputs (a factor each, no constant loss, an optimised noise offset) on the slots with
one, with the stage 1 values pinned.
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
_spec = importlib.util.spec_from_file_location("effy_calculation_two_stage", _calc_path)
assert _spec is not None and _spec.loader is not None
_calc: Any = importlib.util.module_from_spec(_spec)
sys.modules["effy_calculation_two_stage"] = _calc
_spec.loader.exec_module(_calc)

LossSlot = _calc.LossSlot
LossState = _calc.LossState
NoiseLevels = _calc.NoiseLevels
loss_feed = _calc.loss_feed
loss_fit = _calc.loss_fit

UTC = timezone.utc
SLOT = timedelta(minutes=5)
T0 = datetime(2026, 1, 11, 0, 0, tzinfo=UTC)
PV = frozenset({"pv"})
GATE = 17.0


def _world(
    *,
    a_grid: float = 0.9,
    a_discharge: float = 0.97,
    a_charge: float = 1.0,
    a_export: float = 1.0,
    a_pv: float = 0.96,
    true_offset: float = 12.0,
    learned_offset: float = 12.0,
    c_grid: float = 0.0,
    pv_slots: bool = True,
    plain_slots: bool = True,
    days: int = 8,
    per_day: int = 40,
    seed: int = 3,
) -> list[Any]:
    """Slots that close the balance exactly. The PV string reads ``r`` above its gate (17 W) and
    its true value is ``r - true_offset``; the slot carries ``r - learned_offset`` (what the
    levels in use deduct). A slot without a PV reading is a stage 1 slot."""
    rng = random.Random(seed)
    slots: list[Any] = []
    for day in range(days):
        for k in range(per_day):
            start = T0 + timedelta(days=day) + k * SLOT
            with_pv = pv_slots and (not plain_slots or rng.random() < 0.5)
            reading = rng.uniform(GATE + 3.0, 320.0) if with_pv else 0.0
            grid = rng.choice([0.0, rng.uniform(40.0, 300.0)])
            discharge = rng.choice([0.0, rng.uniform(40.0, 300.0)])
            if not with_pv and grid == discharge == 0.0:
                grid = rng.uniform(40.0, 300.0)
            standby = rng.uniform(1.0, 6.0)
            supply = a_pv * max(reading - true_offset, 0.0) - standby
            supply += a_grid * grid - (c_grid if grid > 0.0 else 0.0) + a_discharge * discharge
            if supply <= 5.0:
                continue
            share = rng.uniform(0.2, 0.8) if rng.random() < 0.5 else rng.choice([0.0, 1.0])
            slots.append(
                LossSlot(
                    start,
                    {
                        "pv": max(reading - learned_offset, 0.0),
                        "grid": grid,
                        "discharge": discharge,
                    },
                    {
                        "charge": a_charge * share * supply,
                        "export": a_export * (1 - share) * supply,
                    },
                    standby,
                    PV,
                )
            )
    return slots


def _levels(offset: float = 12.0) -> dict[str, Any]:
    return {"pv": NoiseLevels(GATE, offset)}


def _slot(start: datetime, pv: float, grid: float = 100.0, charge: float = 90.0) -> Any:
    return LossSlot(start, {"pv": pv, "grid": grid}, {"charge": charge}, 2.0, PV)


class TestStageAssignment:
    def test_a_slot_with_no_pv_above_zero_goes_to_stage_one_only(self) -> None:
        state = loss_feed(LossState(), [_slot(T0, 0.0)])
        assert state.non_pv.counts == {"grid": 1, "charge": 1} and not state.pv.gram
        assert state.pv.days == () and len(state.non_pv.days) == 1

    def test_a_slot_with_a_pv_input_above_zero_goes_to_stage_two_only(self) -> None:
        state = loss_feed(LossState(), [_slot(T0, 35.0)])
        assert state.pv.counts == {"pv": 1, "grid": 1, "charge": 1} and not state.non_pv.gram
        assert state.non_pv.days == () and len(state.pv.days) == 1

    def test_a_pv_reading_cut_off_to_zero_leaves_the_slot_in_stage_one(self) -> None:
        # the noise-deducted value of a reading at or below the gate is exactly 0
        cut = _calc.noise_deducted(15.0, NoiseLevels(GATE, 12.0))
        assert cut == 0.0
        state = loss_feed(LossState(), [_slot(T0, cut), _slot(T0 + SLOT, 35.0)])
        assert state.non_pv.counts["grid"] == 1 and state.pv.counts["grid"] == 1

    def test_one_pv_string_above_zero_is_enough_for_stage_two(self) -> None:
        slot = LossSlot(
            T0,
            {"pv1": 0.0, "pv2": 4.0, "grid": 50.0},
            {"charge": 40.0},
            2.0,
            frozenset({"pv1", "pv2"}),
        )
        state = loss_feed(LossState(), [slot])
        assert state.pv.counts["pv2"] == 1 and "pv1" not in state.pv.counts
        assert state.pv_inputs == ("pv1", "pv2") and not state.non_pv.gram

    def test_without_a_pv_marking_every_slot_is_a_stage_one_slot(self) -> None:
        slot = LossSlot(T0, {"pv": 80.0, "grid": 50.0}, {"charge": 120.0}, 2.0)
        state = loss_feed(LossState(), [slot])
        assert state.non_pv.counts["pv"] == 1 and not state.pv.gram and state.pv_inputs == ()

    def test_a_slot_without_an_active_input_is_in_neither_stage(self) -> None:
        quiet = LossSlot(T0, {"pv": 0.0, "grid": 0.0}, {"charge": 5.0}, 2.0, PV)
        state = loss_feed(LossState(), [quiet])
        assert not state.non_pv.gram and not state.pv.gram and state.last_slot == T0

    def test_each_stage_fades_on_its_own_gross_input(self) -> None:
        slots = [_slot(T0, 0.0), _slot(T0 + SLOT, 600.0), _slot(T0 + 2 * SLOT, 0.0)]
        state = loss_feed(LossState(), slots)
        assert state.non_pv.gross == pytest.approx(2 * 100.0 * (5 / 60) / 1000.0)
        assert state.pv.gross == pytest.approx(700.0 * (5 / 60) / 1000.0)
        fade = state.decay ** (100.0 * (5 / 60) / 1000.0)
        grid = ("a:grid", "a:grid")
        assert state.non_pv.gram[grid] == pytest.approx(fade * 100.0**2 + 100.0**2)

    def test_chunks_give_the_same_two_stage_state_as_one_go(self) -> None:
        slots = _world()
        whole = loss_feed(LossState(), slots)
        chunked = LossState()
        for start in range(0, len(slots), 23):
            chunked = loss_feed(chunked, slots[start : start + 23])
        assert chunked == whole
        assert whole.non_pv.gram and whole.pv.gram


class TestSyntheticRecovery:
    def test_both_stages_recover_the_known_factors_and_constants(self) -> None:
        fit = loss_fit(
            loss_feed(LossState(), _world(a_grid=0.9, a_discharge=0.97, c_grid=3.0)),
            levels=_levels(),
        )
        assert fit.parameters["a:grid"] == pytest.approx(0.9, abs=1e-6)
        assert fit.parameters["c:grid"] == pytest.approx(3.0, abs=1e-5)
        assert fit.parameters["a:discharge"] == pytest.approx(0.97, abs=1e-6)
        assert fit.parameters["a:pv"] == pytest.approx(0.96, abs=1e-6)
        assert fit.offsets["pv"] == pytest.approx(12.0, abs=0.05)
        assert fit.residual == pytest.approx(0.0, abs=1e-2)
        assert {e: fit.stages[e] for e in ("grid", "discharge", "charge", "export", "pv")} == {
            "grid": 1,
            "discharge": 1,
            "charge": 1,
            "export": 1,
            "pv": 2,
        }

    def test_a_too_low_learned_offset_is_recovered_as_the_true_offset(self) -> None:
        state = loss_feed(LossState(), _world(true_offset=12.0, learned_offset=6.0))
        fit = loss_fit(state, levels=_levels(6.0))
        assert fit.offsets["pv"] == pytest.approx(12.0, abs=0.05)
        assert fit.parameters["a:pv"] == pytest.approx(0.96, abs=1e-3)
        assert fit.residual == pytest.approx(0.0, abs=1e-2)
        assert "c:pv" not in fit.parameters

    def test_a_too_high_learned_offset_is_recovered_where_a_constant_loss_cannot_go_negative(
        self,
    ) -> None:
        state = loss_feed(LossState(), _world(true_offset=8.0, learned_offset=14.0))
        fit = loss_fit(state, levels=_levels(14.0))
        assert fit.offsets["pv"] == pytest.approx(8.0, abs=0.05)
        assert fit.residual == pytest.approx(0.0, abs=1e-2)
        # a stage 2 fit that keeps c >= 0 and the learned offset: c would have to be negative
        stage_two = state.pv
        pinned = _calc.loss_pinned_fit(state)
        with_constant = _calc._loss_problem(stage_two, _pinned_columns(state), (), {})
        constant_fit = _calc._loss_solution(with_constant, {})
        assert constant_fit.values["c:pv"] == 0.0 and pinned is not None
        assert constant_fit.residual > 1e3 * max(fit.residual, 1.0)

    def test_a_constant_loss_alone_can_only_stand_in_for_a_too_low_offset(self) -> None:
        """A too low offset leaves the PV value too high, which a constant loss c >= 0 can take
        off (c = a * 6 W here); a too high one it cannot, so the offset is what is optimised."""
        state = loss_feed(LossState(), _world(true_offset=12.0, learned_offset=6.0))
        stage_two = state.pv
        constant = _calc._loss_solution(
            _calc._loss_problem(stage_two, _pinned_columns(state), (), {}), {}
        )
        assert constant.values["c:pv"] == pytest.approx(0.96 * 6.0, abs=0.05)
        assert constant.residual == pytest.approx(0.0, abs=1e-2)

    def test_the_offset_is_looked_for_between_zero_and_the_gate(self) -> None:
        low = loss_fit(
            loss_feed(LossState(), _world(true_offset=-5.0, learned_offset=6.0)),
            levels=_levels(6.0),
        )
        assert low.offsets["pv"] == pytest.approx(0.0, abs=1e-2) and "o:pv" in low.at_bound
        high = loss_fit(
            loss_feed(LossState(), _world(true_offset=30.0, learned_offset=6.0)),
            levels=_levels(6.0),
        )
        assert high.offsets["pv"] == pytest.approx(GATE, abs=1e-2) and "o:pv" in high.at_bound

    def test_the_offset_stays_where_it_was_deducted_when_it_is_already_right(self) -> None:
        fit = loss_fit(loss_feed(LossState(), _world()), levels=_levels(12.0))
        assert fit.offsets["pv"] == pytest.approx(12.0, abs=0.05)
        assert "o:pv" not in fit.at_bound

    def test_a_pv_input_without_levels_has_a_factor_and_neither_a_constant_nor_an_offset(
        self,
    ) -> None:
        fit = loss_fit(loss_feed(LossState(), _world(learned_offset=12.0)))
        assert fit.offsets == {} and "c:pv" not in fit.parameters
        assert fit.parameters["a:pv"] <= 1.0 and "a:pv" in fit.parameters

    def test_the_factors_stay_inside_their_bounds_whatever_the_data_say(self) -> None:
        fit = loss_fit(loss_feed(LossState(), _world(a_pv=1.3)), levels=_levels())
        assert fit.parameters["a:pv"] == 1.0 and "a:pv" in fit.at_bound
        assert all(0.0 <= v <= 1.0 for k, v in fit.parameters.items() if k.startswith("a:"))
        assert all(v >= 0.0 for k, v in fit.parameters.items() if k.startswith("c:"))


def _pinned_columns(state: Any) -> dict[str, float]:
    """The stage 1 solution by internal column, as stage 2 pins it."""
    stage_one = state.non_pv
    return dict(_calc._loss_solution(_calc._loss_problem(stage_one, {}, (), {}), {}).values)


class TestPinning:
    def test_stage_one_is_not_influenced_by_the_slots_with_pv(self) -> None:
        slots = _world()
        stage_one_only = [s for s in slots if not s.pv_contribution]
        assert len(stage_one_only) < len(slots)
        # whatever the PV slots carry (here: other PV values and outputs), stage 1 stays as it is
        disturbed = [
            LossSlot(s.start, {**s.inputs, "pv": s.inputs["pv"] * 2.0}, s.outputs, s.standby, s.pv)
            if s.pv_contribution
            else s
            for s in slots
        ]
        expected = _calc.loss_pinned_fit(loss_feed(LossState(), stage_one_only))
        assert _calc.loss_pinned_fit(loss_feed(LossState(), slots)) == expected
        assert _calc.loss_pinned_fit(loss_feed(LossState(), disturbed)) == expected

    def test_the_stage_two_result_changes_when_the_stage_one_pins_change(self) -> None:
        pv_slots = [s for s in _world(a_grid=0.9) if s.pv_contribution]
        stage_one_a = [s for s in _world(a_grid=0.9, pv_slots=False, seed=5)]
        stage_one_b = [s for s in _world(a_grid=0.8, pv_slots=False, seed=5)]
        # the same PV slots (made with a_grid 0.9) on top of two different stage 1 histories
        first = _fed(stage_one_a, pv_slots)
        second = _fed(stage_one_b, pv_slots)
        fit_a, fit_b = loss_fit(first, levels=_levels()), loss_fit(second, levels=_levels())
        assert fit_a.parameters["a:grid"] == pytest.approx(0.9, abs=1e-6)
        assert fit_b.parameters["a:grid"] == pytest.approx(0.8, abs=1e-6)
        assert fit_a.parameters["a:pv"] == pytest.approx(0.96, abs=1e-3)  # the pins are right
        assert fit_b.parameters["a:pv"] != pytest.approx(fit_a.parameters["a:pv"], abs=1e-3)
        assert fit_b.residual > fit_a.residual

    def test_stage_two_holds_the_pinned_values_and_never_refits_them(self) -> None:
        state = loss_feed(LossState(), _world(a_grid=0.9, c_grid=3.0))
        pinned = _calc.loss_pinned_fit(state)
        fit = loss_fit(state, levels=_levels())
        for name in ("a:grid", "c:grid", "a:discharge", "a:charge", "a:export"):
            assert fit.parameters[name] == pinned.parameters[name]

    def test_an_element_stage_one_has_no_fit_for_is_fitted_in_stage_two_with_the_pv_inputs(
        self,
    ) -> None:
        # the discharge only ever flows with PV: stage 1 sees grid and charge alone
        slots = [s for s in _world(a_discharge=0.97)]
        slots = [
            LossSlot(s.start, s.inputs, s.outputs, s.standby, s.pv)
            if s.pv_contribution
            else LossSlot(
                s.start, {**s.inputs, "discharge": 0.0}, _no_discharge(s), s.standby, s.pv
            )
            for s in slots
        ]
        fit = loss_fit(loss_feed(LossState(), slots), levels=_levels())
        assert fit.stages["grid"] == 1 and fit.stages["discharge"] == 2
        assert "a:discharge" in fit.parameters and "c:discharge" in fit.parameters


def _no_discharge(slot: Any) -> dict[str, float]:
    """The outputs of a stage 1 slot with the discharge's share taken out of them."""
    supply = 0.9 * slot.inputs["grid"] - slot.standby
    share = sum(slot.outputs.values())
    return {name: value / share * max(supply, 0.0) for name, value in slot.outputs.items()}


def _fed(stage_one: list[Any], stage_two: list[Any]) -> Any:
    """A state fed with the stage 1 slots of one history and then the PV slots of another."""
    last = stage_one[-1].start
    shifted = [
        LossSlot(last + SLOT * (i + 1), s.inputs, s.outputs, s.standby, s.pv)
        for i, s in enumerate(stage_two)
    ]
    return loss_feed(LossState(), [*stage_one, *shifted])


class TestFallbackWithoutStageOne:
    def test_a_state_with_no_stage_one_slot_has_nothing_to_pin_and_fits_everything_in_stage_two(
        self,
    ) -> None:
        state = loss_feed(LossState(), _world(plain_slots=False))
        assert not state.non_pv.gram and state.pv.gram
        assert _calc.loss_pinned_fit(state) is None
        fit = loss_fit(state, levels=_levels())
        assert set(fit.stages.values()) == {2}
        assert fit.parameters["a:pv"] <= 1.0 and "a:grid" in fit.parameters
        assert "c:pv" not in fit.parameters

    def test_the_published_fit_says_that_nothing_was_pinned(self) -> None:
        state = loss_feed(LossState(), _world(plain_slots=False))
        published = _calc.loss_published(state, _levels(), ["charge", "export"], "2026-01-20", 5)
        assert published.attributes["stage_1_slots"] == 0
        assert published.attributes["stage_2_pinned"] == []
        assert published.count > 0

    def test_a_state_with_only_stage_one_slots_has_no_pv_fit(self) -> None:
        state = loss_feed(LossState(), _world(pv_slots=False))
        fit = loss_fit(state, levels=_levels())
        assert set(fit.stages.values()) == {1} and "a:pv" not in fit.parameters
        assert fit.offsets == {}

    def test_an_empty_state_has_no_fit(self) -> None:
        assert loss_fit(LossState()) is None and _calc.loss_pinned_fit(LossState()) is None
        assert _calc.loss_pinned_fit(None) is None


class TestIntervals:
    def test_the_stage_one_intervals_do_not_depend_on_the_pv_slots(self) -> None:
        slots = _world()
        stage_one_only = [s for s in slots if not s.pv_contribution]
        both = _calc.loss_intervals(loss_feed(LossState(), slots), "2026-01-20", 20)
        plain = _calc.loss_intervals(loss_feed(LossState(), stage_one_only), "2026-01-20", 20)
        for name in ("a:grid", "a:discharge", "c:grid", "a:charge"):
            assert both[name] == plain[name]

    def test_the_stage_two_intervals_are_for_the_factor_and_the_offset_and_not_for_a_constant(
        self,
    ) -> None:
        state = loss_feed(LossState(), _world(true_offset=12.0, learned_offset=6.0))
        intervals = _calc.loss_intervals(state, "2026-01-20", 20, levels=_levels(6.0))
        assert "c:pv" not in intervals
        assert intervals["o:pv"].low <= 12.0 + 0.1 and intervals["o:pv"].high >= 12.0 - 0.1
        assert 0.0 <= intervals["o:pv"].low and intervals["o:pv"].high <= GATE
        assert intervals["a:pv"].low <= 0.96 + 1e-3 and intervals["a:pv"].high >= 0.96 - 1e-3

    def test_the_stage_two_intervals_are_conditional_on_the_pinned_values(self) -> None:
        """A noisy stage 1 history widens the interval of the grid factor and leaves the one of
        the PV string at what the PV slots alone leave open, given the pinned estimate."""
        slots = _world()
        rng = random.Random(9)
        noisy = [
            LossSlot(
                s.start,
                s.inputs,
                {k: v * (1.0 + rng.gauss(0.0, 0.05)) for k, v in s.outputs.items()},
                s.standby,
                s.pv,
            )
            if not s.pv_contribution
            else s
            for s in slots
        ]
        clean = _calc.loss_intervals(loss_feed(LossState(), slots), "d", 20, levels=_levels())
        wide = _calc.loss_intervals(loss_feed(LossState(), noisy), "d", 20, levels=_levels())

        def width(interval: Any) -> float:
            return float(interval.high - interval.low)

        assert width(wide["a:grid"]) > width(clean["a:grid"])
        assert width(wide["a:pv"]) < 0.05  # not carried over from the noisy stage 1

    def test_the_same_date_gives_the_same_stage_two_intervals(self) -> None:
        state = loss_feed(LossState(), _world(true_offset=10.0, learned_offset=6.0))
        first = _calc.loss_intervals(state, "2026-01-20", 12, levels=_levels(6.0))
        assert _calc.loss_intervals(state, "2026-01-20", 12, levels=_levels(6.0)) == first


def _measured(value: float) -> Any:
    return _calc.EffEstimate(ratio=_calc.DecayedRatio(num=value, den=1.0))


def _pinned(**world: Any) -> Any:
    return _calc.loss_pinned_fit(loss_feed(LossState(), _world(**world)))


class TestEfficiencyFromThePinnedFactors:
    CHARGE = ("grid", "charge")
    DISCHARGE = ("discharge", "export")

    def test_with_the_switch_off_the_measurement_is_shown_whatever_the_fit_says(self) -> None:
        reading = _calc.efficiency_reading(_measured(0.93), _pinned(), self.CHARGE, False)
        assert (reading.value, reading.basis) == (0.93, "measured")
        assert reading.measured == 0.93 and reading.factors == {}

    def test_with_the_switch_on_the_charge_is_the_product_of_the_grid_and_charge_factors(
        self,
    ) -> None:
        pinned = _pinned(a_grid=0.9, a_charge=0.95)
        reading = _calc.efficiency_reading(_measured(0.93), pinned, self.CHARGE, True)
        assert reading.basis == "loss_fit"
        assert reading.value == pytest.approx(0.9 * 0.95, abs=1e-6)  # the product, not the split
        assert reading.value == pytest.approx(
            pinned.parameters["a:grid"] * pinned.parameters["a:charge"]
        )
        assert reading.factors == {k: pinned.parameters[f"a:{k}"] for k in self.CHARGE}
        assert reading.measured == 0.93 and reading.slots == min(
            pinned.slots["grid"], pinned.slots["charge"]
        )

    def test_with_the_switch_on_the_discharge_is_the_product_of_the_discharge_and_export_factors(
        self,
    ) -> None:
        pinned = _pinned(a_discharge=0.97, a_export=0.98)
        reading = _calc.efficiency_reading(_measured(0.5), pinned, self.DISCHARGE, True)
        assert reading.value == pytest.approx(0.97 * 0.98, abs=1e-6)
        assert reading.basis == "loss_fit"

    def test_the_constant_loss_and_the_standby_are_no_part_of_the_efficiency(self) -> None:
        plain = _calc.efficiency_reading(None, _pinned(c_grid=0.0), self.CHARGE, True)
        constant = _calc.efficiency_reading(None, _pinned(c_grid=12.0), self.CHARGE, True)
        assert plain.value == pytest.approx(constant.value, abs=1e-6)
        assert constant.value == pytest.approx(0.9, abs=1e-6)

    def test_the_loss_fit_gives_a_value_before_any_pure_run_was_measured(self) -> None:
        reading = _calc.efficiency_reading(None, _pinned(), self.CHARGE, True)
        assert reading.value is not None and reading.measured is None

    @pytest.mark.parametrize(
        "pinned_state",
        ["none", "pv_only", "element_missing"],
    )
    def test_without_a_usable_stage_one_fit_of_the_path_the_measurement_stays(
        self, pinned_state: str
    ) -> None:
        pinned = {
            "none": None,
            "pv_only": _calc.loss_pinned_fit(loss_feed(LossState(), _world(plain_slots=False))),
            "element_missing": _pinned(pv_slots=False),
        }[pinned_state]
        path = self.CHARGE if pinned_state != "element_missing" else ("grid", "missing")
        reading = _calc.efficiency_reading(_measured(0.93), pinned, path, True)
        assert (reading.value, reading.basis) == (0.93, "measured")
        assert reading.factors == {} and reading.slots == 0

    def test_a_path_with_an_unset_role_keeps_the_measurement(self) -> None:
        reading = _calc.efficiency_reading(_measured(0.9), _pinned(), (None, "charge"), True)
        assert (reading.value, reading.basis) == (0.9, "measured")

    def test_no_measurement_and_no_fit_is_no_value(self) -> None:
        reading = _calc.efficiency_reading(None, None, self.CHARGE, True)
        assert reading.value is None and reading.basis == "measured"


class TestRestore:
    STATE = loss_feed(LossState(), _world(days=3))

    def test_both_stages_dump_to_plain_data_and_restore_to_the_same_state(self) -> None:
        data = json.loads(json.dumps(_calc.loss_restore_data(self.STATE)))
        assert data["version"] == 2 and data["pv"]["gram"] and data["gram"]
        assert data["pv_inputs"] == ["pv"]
        restored = _calc.loss_state_from_restore(data)
        assert restored == self.STATE
        later = _world(days=4)[-6:]
        assert loss_feed(restored, later) == loss_feed(self.STATE, later)

    def test_the_stage_one_sums_keep_the_place_the_joint_fit_stored_them_in(self) -> None:
        data = _calc.loss_restore_data(self.STATE)
        assert {"gram", "moment", "zz", "counts", "gross", "days", "decay", "last_slot"} <= set(
            data
        )

    def test_the_state_of_the_joint_fit_is_not_restored_and_is_known_as_such(self) -> None:
        data = {**_calc.loss_restore_data(self.STATE), "version": 1}
        data.pop("pv")
        data.pop("pv_inputs")
        assert _calc.loss_state_is_joint(data) is True
        assert _calc.loss_state_from_restore(data) is None  # its sums cannot be split by stage
        assert _calc.loss_state_is_joint(_calc.loss_restore_data(self.STATE)) is False
        assert _calc.loss_state_is_joint({"version": 99}) is False

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda d: d.pop("pv"),
            lambda d: d.update(pv=[1]),
            lambda d: d["pv"].update(gram="x"),
            lambda d: d["pv"].update(zz=None),
            lambda d: d["pv"].update(gross=float("inf")),
            lambda d: d["pv"]["counts"].__setitem__("pv", 1.5),
            lambda d: d["pv"].update(days={}),
            lambda d: d["pv"]["days"][0].pop("end_gross"),
            lambda d: d.pop("pv_inputs"),
            lambda d: d.update(pv_inputs="pv"),
            lambda d: d.update(pv_inputs=[3]),
        ],
    )
    def test_every_malformed_part_of_stage_two_restores_nothing(self, mutate: Any) -> None:
        data = json.loads(json.dumps(_calc.loss_restore_data(self.STATE)))
        assert _calc.loss_state_from_restore(json.loads(json.dumps(data))) is not None
        mutate(data)
        assert _calc.loss_state_from_restore(data) is None

    def test_a_state_with_only_stage_one_restores_with_an_empty_stage_two(self) -> None:
        state = loss_feed(LossState(), _world(pv_slots=False, days=2))
        restored = _calc.loss_state_from_restore(_calc.loss_restore_data(state))
        assert restored == state and not restored.pv.gram and restored.pv_inputs == ("pv",)

    def test_a_rebuild_that_took_only_pv_slots_is_not_an_empty_replay(self) -> None:
        rebuilt = loss_feed(LossState(), _world(plain_slots=False, days=2))
        assert not rebuilt.non_pv.gram and rebuilt.pv.gram
        assert _calc.loss_keep_state(rebuilt, self.STATE) is rebuilt
        assert _calc.loss_keep_state(LossState(), self.STATE) is self.STATE
