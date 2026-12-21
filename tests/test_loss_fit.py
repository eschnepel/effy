"""TASK-0060 — the pure loss fit (ADR-030 decision 5)."""

from __future__ import annotations

import functools
import gzip
import importlib.util
import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pytest

_calc_path = (
    Path(__file__).resolve().parent.parent / "custom_components" / "effy" / "calculation.py"
)
_spec = importlib.util.spec_from_file_location("effy_calculation_loss_fit", _calc_path)
assert _spec is not None and _spec.loader is not None
_calculation: Any = importlib.util.module_from_spec(_spec)
sys.modules["effy_calculation_loss_fit"] = _calculation
_spec.loader.exec_module(_calculation)

LossSlot = _calculation.LossSlot
LossState = _calculation.LossState
loss_bounded_solve = _calculation.loss_bounded_solve
loss_feed = _calculation.loss_feed
loss_fit = _calculation.loss_fit
loss_intervals = _calculation.loss_intervals
loss_restore_data = _calculation.loss_restore_data
loss_state_from_restore = _calculation.loss_state_from_restore
loss_step = _calculation.loss_step

UTC = timezone.utc
SLOT = timedelta(minutes=5)
T0 = datetime(2026, 1, 11, 0, 0, tzinfo=UTC)
STANDBY = 2.0


def _slots(
    days: int = 6,
    per_day: int = 30,
    *,
    a_pv: float = 1.0,
    a_grid: float = 0.9,
    c_grid: float = 0.0,
    a_out: float = 0.95,
    c_out: float = 0.0,
    seed: int = 1,
) -> list[Any]:
    """Noise-free slots that close the balance exactly with the given factors."""
    rng = random.Random(seed)
    slots: list[Any] = []
    for day in range(days):
        for k in range(per_day):
            start = T0 + timedelta(days=day) + k * SLOT
            while True:
                pv = rng.choice([0.0, rng.uniform(30.0, 300.0)])
                grid = rng.choice([0.0, rng.uniform(30.0, 300.0)])
                if pv > 0.0 or grid > 0.0:
                    break
            standby = rng.uniform(1.0, 6.0)
            supply = a_pv * pv + a_grid * grid - (c_grid if grid > 0.0 else 0.0)
            charge = (supply - standby - c_out) * a_out
            if charge <= 0.0:
                continue
            slots.append(LossSlot(start, {"pv": pv, "grid": grid}, {"charge": charge}, standby))
    return slots


def _fit(slots: list[Any], *, bounded: bool = True) -> Any:
    return loss_fit(loss_feed(LossState(), slots), bounded=bounded)


class TestBoundedSolve:
    def test_the_solution_meets_the_kkt_conditions_of_random_problems(self) -> None:
        rng = np.random.default_rng(7)
        for _ in range(40):
            n = int(rng.integers(2, 9))
            design = rng.normal(size=(30, n))
            target = rng.normal(size=30) * 3.0
            lower = rng.uniform(-1.0, 0.0, size=n)
            upper = lower + rng.uniform(0.2, 2.0, size=n)
            x = loss_bounded_solve(design.T @ design, design.T @ target, lower, upper)
            assert np.all(x >= lower - 1e-12) and np.all(x <= upper + 1e-12)
            gradient = design.T @ target - design.T @ design @ x
            for j in range(n):
                if x[j] <= lower[j] + 1e-9:
                    assert gradient[j] <= 1e-6
                elif x[j] >= upper[j] - 1e-9:
                    assert gradient[j] >= -1e-6
                else:
                    assert abs(gradient[j]) <= 1e-6

    def test_a_singular_problem_still_solves(self) -> None:
        design = np.array([[1.0, 1.0], [2.0, 2.0], [3.0, 3.0]])
        target = np.array([2.0, 4.0, 6.0])
        x = loss_bounded_solve(
            design.T @ design, design.T @ target, np.zeros(2), np.array([1.0, 1.0])
        )
        assert x.sum() == pytest.approx(2.0)


class TestTheSolverAtItsEdges:
    INF = float("inf")

    def test_a_singular_problem_leaves_the_variable_where_it_is(self) -> None:
        """A variable whose slope is positive but that no step can move (a zero column) is
        left at its bound, and the other one is not disturbed."""
        x = loss_bounded_solve(
            np.zeros((2, 2)),
            np.array([1.0, 0.0]),
            np.array([0.0, 0.0]),
            np.array([self.INF, self.INF]),
        )
        assert list(x) == [0.0, 0.0]

    def test_a_solver_that_never_settles_stops_after_its_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[int] = []

        def never_settled(
            gram: Any, moment: Any, lower: Any, upper: Any, x: Any, free: Any, at_upper: Any
        ) -> Any:
            calls.append(1)
            free[:] = False  # the variable leaves again and the slope stays positive
            return x + 1.0

        monkeypatch.setattr(_calculation, "_loss_free_steps", never_settled)
        x = loss_bounded_solve(
            np.array([[1.0]]), np.array([1e6]), np.array([0.0]), np.array([self.INF])
        )
        assert len(calls) == 50 * 1 + 50
        assert np.isfinite(x).all()

    def test_the_free_steps_stop_at_their_cap_when_no_bound_can_be_fixed(self) -> None:
        """A start value that is below its bound and a solution that does not move it: the
        crossing has no finite fraction, nothing is fixed, and the loop must still end."""
        with np.errstate(divide="ignore"):  # the crossing's fraction is infinite, on purpose
            x = _calculation._loss_free_steps(
                np.array([[1.0]]),
                np.array([-1.0]),
                np.array([0.0]),
                np.array([self.INF]),
                np.array([-1.0]),
                np.array([True]),
                np.array([False]),
            )
        assert list(x) == [-1.0]


class TestFit:
    def test_it_recovers_the_factors_of_a_noise_free_balance(self) -> None:
        fit = _fit(_slots())
        assert fit.parameters["a:pv"] == pytest.approx(1.0)
        assert fit.parameters["a:grid"] == pytest.approx(0.9)
        assert fit.parameters["a:charge"] == pytest.approx(0.95)
        assert fit.parameters["c:pv"] == pytest.approx(0.0, abs=1e-9)
        assert fit.parameters["c:grid"] == pytest.approx(0.0, abs=1e-9)
        assert fit.parameters["c:charge"] == pytest.approx(0.0, abs=1e-9)
        assert fit.residual == pytest.approx(0.0, abs=1e-6)

    def test_the_constant_loss_counts_only_in_slots_where_the_element_is_active(self) -> None:
        fit = _fit(_slots(c_grid=6.0, c_out=1.5))
        assert fit.parameters["c:grid"] == pytest.approx(6.0)
        assert fit.parameters["c:charge"] == pytest.approx(1.5)
        assert fit.parameters["a:grid"] == pytest.approx(0.9)
        assert fit.slots["grid"] < fit.slots["charge"]

    def test_a_factor_above_one_sits_at_its_bound_and_a_negative_constant_at_zero(self) -> None:
        fit = _fit(_slots(a_pv=1.2, a_grid=0.9, c_grid=-5.0))
        assert fit.parameters["a:pv"] == 1.0
        assert fit.parameters["c:grid"] == 0.0
        assert {"a:pv", "c:grid"} <= fit.at_bound
        assert "a:grid" not in fit.at_bound

    def test_an_input_that_was_never_active_has_no_fit(self) -> None:
        slots = [
            LossSlot(s.start, {**s.inputs, "idle": 0.0}, s.outputs, s.standby) for s in _slots()
        ]
        fit = _fit(slots)
        assert not any(name.endswith(":idle") for name in fit.parameters)
        assert "idle" not in fit.slots
        assert "a:pv" in fit.parameters

    def test_nothing_active_has_no_fit(self) -> None:
        assert loss_fit(LossState()) is None
        quiet = [LossSlot(T0, {"pv": 0.0}, {"charge": 0.0}, STANDBY)]
        assert _fit(quiet) is None

    def test_a_fit_exists_as_soon_as_the_problem_is_solvable(self) -> None:
        fit = _fit(_slots(days=1, per_day=2))
        assert fit is not None and "a:pv" in fit.parameters

    def test_the_unconstrained_fit_may_leave_the_bounds(self) -> None:
        slots = _slots(a_pv=1.2, c_grid=-5.0)
        fit = _fit(slots, bounded=False)
        assert fit.parameters["a:pv"] == pytest.approx(1.2)
        assert fit.parameters["c:grid"] == pytest.approx(-5.0)
        assert fit.residual == pytest.approx(0.0, abs=1e-6)
        assert _fit(slots).residual > 1.0


class TestState:
    def test_chunks_give_the_same_state_as_one_go(self) -> None:
        slots = _slots(c_grid=3.0)
        whole = loss_feed(LossState(), slots)
        chunked = LossState()
        for start in range(0, len(slots), 17):
            chunked = loss_feed(chunked, slots[start : start + 17])
        assert chunked == whole
        single = LossState()
        for slot in slots:
            single = loss_step(single, slot)
        assert single == whole
        assert loss_fit(chunked) == loss_fit(whole)

    def test_a_slot_that_is_not_after_the_last_one_is_ignored(self) -> None:
        slots = _slots(days=2)
        state = loss_feed(LossState(), slots)
        assert loss_feed(state, slots[:5]) == state

    def test_the_state_dumps_to_plain_data_and_restores(self) -> None:
        state = loss_feed(LossState(), _slots(c_grid=3.0))
        data = json.loads(json.dumps(loss_restore_data(state)))
        restored = loss_state_from_restore(data)
        assert restored == state
        later = _slots(days=7, seed=1)[-5:]
        assert loss_feed(restored, later) == loss_feed(state, later)

    @pytest.mark.parametrize("data", [{}, {"gram": 3}, {"days": "x"}, {"version": 99}])
    def test_malformed_data_restores_nothing(self, data: dict[str, Any]) -> None:
        assert loss_state_from_restore(data) is None

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda d: d.update(gram="x"),
            lambda d: d.update(moment=[1]),
            lambda d: d["gram"].__setitem__(0, "not an entry"),
            lambda d: d["gram"].__setitem__(0, d["gram"][0][:2]),
            lambda d: d["gram"].__setitem__(0, [5, d["gram"][0][1], d["gram"][0][2]]),
            lambda d: d["gram"].__setitem__(0, [d["gram"][0][0], None, d["gram"][0][2]]),
            lambda d: d["gram"].__setitem__(0, [*d["gram"][0][:2], float("inf")]),
            lambda d: d["gram"].__setitem__(0, [*d["gram"][0][:2], True]),
            lambda d: d["gram"].__setitem__(0, [*d["gram"][0][:2], "1.0"]),
            lambda d: d["moment"].__setitem__(1, 1.0),
            lambda d: d["moment"].__setitem__("a:pv", float("nan")),
            lambda d: d.update(zz=None),
            lambda d: d.update(zz="1"),
            lambda d: d.update(gross=float("inf")),
            lambda d: d.update(decay=0.0),
            lambda d: d.update(decay=1.5),
            lambda d: d.update(decay=None),
            lambda d: d.update(counts=[1]),
            lambda d: d["counts"].__setitem__("pv", True),
            lambda d: d["counts"].__setitem__("pv", 1.5),
            lambda d: d["counts"].__setitem__(7, 3),
            lambda d: d.update(days={}),
            lambda d: d["days"].__setitem__(0, 5),
            lambda d: d["days"][0].pop("end_gross"),
            lambda d: d["days"][0].update(end_gross="x"),
            lambda d: d["days"][0].update(date=20261216),
            lambda d: d["days"][0].update(slots=True),
            lambda d: d["days"][0].update(slots=1.5),
            lambda d: d["days"][0].update(gram="x"),
        ],
    )
    def test_every_malformed_part_of_the_saved_state_restores_nothing(self, mutate: Any) -> None:
        """The state is a cache of what a feed can rebuild: anything that is not exactly what
        ``loss_restore_data`` writes is dropped whole, never half restored."""
        data = json.loads(json.dumps(loss_restore_data(loss_feed(LossState(), _slots(c_grid=3.0)))))
        assert loss_state_from_restore(json.loads(json.dumps(data))) is not None
        mutate(data)
        assert loss_state_from_restore(data) is None

    def test_a_missing_or_unreadable_last_slot_is_no_reason_to_drop_the_state(self) -> None:
        state = loss_feed(LossState(), _slots(c_grid=3.0))
        data = json.loads(json.dumps(loss_restore_data(state)))
        data["last_slot"] = "yesterday-ish"
        restored = loss_state_from_restore(data)
        assert restored is not None and restored.last_slot is None
        assert restored.gram == state.gram

    def test_older_slots_fade_at_five_percent_per_kwh_of_gross_input(self) -> None:
        old = LossSlot(T0, {"pv": 600.0}, {"charge": 590.0}, STANDBY)  # 0.05 kWh
        new = LossSlot(T0 + SLOT, {"pv": 1200.0}, {"charge": 1190.0}, STANDBY)  # 0.1 kWh
        state = loss_feed(LossState(), [old, new])
        fade = 0.95**0.1
        assert state.gram[("a:pv", "a:pv")] == pytest.approx(fade * 600.0**2 + 1200.0**2)
        assert state.moment["a:pv"] == pytest.approx(fade * 600.0 * STANDBY + 1200.0 * STANDBY)

    def test_the_slots_of_an_element_are_counted(self) -> None:
        state = loss_feed(LossState(), _slots(days=1, per_day=10))
        assert state.counts["charge"] == state.days[0].slots == 10
        assert 0 < state.counts["pv"] < 10

    def test_the_sums_per_day_are_kept(self) -> None:
        state = loss_feed(LossState(), _slots(days=4))
        assert [day.date for day in state.days] == [
            (T0 + timedelta(days=k)).date().isoformat() for k in range(4)
        ]


def _noisy(slots: list[Any], share: float = 0.03, seed: int = 5) -> list[Any]:
    rng = random.Random(seed)
    return [
        LossSlot(
            s.start,
            s.inputs,
            {name: value * (1.0 + rng.gauss(0.0, share)) for name, value in s.outputs.items()},
            s.standby,
        )
        for s in slots
    ]


class TestIntervals:
    STATE = loss_feed(LossState(), _noisy(_slots(days=10, a_pv=1.2)))

    def test_the_same_date_gives_the_same_interval_and_another_date_another(self) -> None:
        first = loss_intervals(self.STATE, "2026-12-16")
        assert loss_intervals(self.STATE, "2026-12-16") == first
        other = loss_intervals(self.STATE, "2026-12-17")
        assert other.keys() == first.keys()
        assert other["a:grid"] != first["a:grid"]

    def test_the_interval_brackets_a_parameter_that_is_not_at_its_bound(self) -> None:
        fit = loss_fit(self.STATE)
        interval = loss_intervals(self.STATE, "2026-12-16")["a:grid"]
        assert interval.low < fit.parameters["a:grid"] < interval.high
        assert interval.bound_share == 0.0

    def test_a_parameter_at_its_bound_is_there_in_every_resample(self) -> None:
        interval = loss_intervals(self.STATE, "2026-12-16")["a:pv"]
        assert (interval.low, interval.high, interval.bound_share) == (1.0, 1.0, 1.0)
        assert loss_intervals(self.STATE, "2026-12-16")["c:pv"].bound_share == 1.0

    def test_the_output_factor_is_the_inverse_of_the_balance_coefficient(self) -> None:
        interval = loss_intervals(self.STATE, "2026-12-16")["a:charge"]
        assert 0.0 < interval.low <= interval.high <= 1.0

    def test_the_resamples_are_whole_days(self) -> None:
        one_day = loss_feed(LossState(), _noisy(_slots(days=1)))
        fit = loss_fit(one_day)
        for name, interval in loss_intervals(one_day, "2026-12-16").items():
            assert interval.low == interval.high == pytest.approx(fit.parameters[name])

    def test_no_state_has_no_intervals(self) -> None:
        assert loss_intervals(LossState(), "2026-12-16") == {}


_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "debug_export"
    / "curated"
    / "history_20261204.json.gz"
)
_CEILINGS = {"pv1": 17.5, "pv2": 17.5, "pv3": 9.5, "pv4": 9.5}  # the screenshot's ceilings
_KW = "sensor.effy_{}_energy_power"


@functools.cache
def _fixture_slots() -> list[Any]:
    """The slots of the curated fixture: the raw PV means gated and deducted at the ceiling as
    gate and offset, the derived series (kW) in W, the standby. The heating bursts of ADR-018
    are not replayed here (the standby machine confirms no interval on this fixture), so a
    slot the integration would leave out as a burst counts."""
    document = json.loads(gzip.decompress(_FIXTURE.read_bytes()))
    stats = {
        sid: {row["start"]: row.get("mean") for row in series["rows"]}
        for sid, series in document["cache"]["stats"].items()
    }
    derived = {
        "grid": stats[_KW.format("grid_import")],
        "discharge": stats[_KW.format("battery_discharge")],
        "charge": stats[_KW.format("battery_charge")],
        "export": stats[_KW.format("grid_export")],
    }
    slots: list[Any] = []
    for start, standby in sorted(stats["sensor.effy_standby_power"].items()):
        flows = {name: series.get(start) for name, series in derived.items()}
        if standby is None or None in flows.values():
            continue
        watts = {name: float(value or 0.0) * 1000.0 for name, value in flows.items()}
        pv = {
            name: _calculation.noise_deducted(
                stats[f"sensor.pv_string_{name[2:]}_power"].get(start) or 0.0,
                _calculation.NoiseLevels(gate=ceiling, offset=ceiling),
            )
            for name, ceiling in _CEILINGS.items()
        }
        slots.append(
            LossSlot(
                datetime.fromisoformat(start),
                {**pv, "grid": watts["grid"], "discharge": watts["discharge"]},
                {"charge": watts["charge"], "export": watts["export"]},
                standby,
                frozenset(_CEILINGS),
            )
        )
    return slots


class TestCuratedFixture:
    """ADR-030 decision 5 and Amendment 2026-12-21: 28 days of the real system. The ADR's joint
    figures come from the accumulated slots without a fade, so the state here has ``decay=1``."""

    @pytest.fixture
    def slots(self) -> list[Any]:
        return _fixture_slots()

    def test_the_two_stages_split_the_slots_by_their_pv_contribution(
        self, slots: list[Any]
    ) -> None:
        state = loss_feed(LossState(decay=1.0), slots)
        first, second = sum(d.slots for d in state.days), sum(d.slots for d in state.pv_days)
        assert 6000 < first + second < 6400  # ADR: 6,340
        assert second == sum(1 for s in slots if s.pv_contribution and _active(s))
        assert state.pv_inputs == ("pv1", "pv2", "pv3", "pv4")

    def test_the_non_pv_factors_come_from_the_slots_without_pv_and_their_intervals(
        self, slots: list[Any]
    ) -> None:
        state = loss_feed(LossState(decay=1.0), slots)
        fit = loss_fit(state)
        intervals = loss_intervals(state, "2026-12-16")
        for name in ("a:charge", "a:export"):
            assert fit.parameters[name] == 1.0 and name in fit.at_bound
            assert intervals[name].bound_share == 1.0
        for name in ("a:grid", "a:discharge"):
            assert name not in fit.at_bound
            assert intervals[name].bound_share == 0.0
            assert fit.stages[name.removeprefix("a:")] == 1
        assert fit.parameters["a:grid"] == pytest.approx(0.923, abs=0.003)  # joint fit: 0.932
        assert (intervals["a:grid"].low, intervals["a:grid"].high) == pytest.approx(
            (0.918, 0.927), abs=0.004
        )
        assert fit.parameters["a:discharge"] == pytest.approx(0.974, abs=0.003)  # joint: 0.976
        for name in ("c:grid", "c:discharge", "c:charge", "c:export"):
            assert fit.parameters[name] == 0.0
            assert intervals[name].bound_share == 1.0

    def test_the_pv_strings_have_a_factor_and_no_constant_loss(self, slots: list[Any]) -> None:
        fit = loss_fit(loss_feed(LossState(decay=1.0), slots))
        assert not [name for name in fit.parameters if name.startswith("c:pv")]
        assert fit.stages["pv1"] == fit.stages["pv2"] == 2
        assert fit.parameters["a:pv1"] == pytest.approx(1.0, abs=0.01)
        assert fit.parameters["a:pv2"] == pytest.approx(1.0, abs=0.01)

    def test_the_fade_keeps_which_factors_sit_at_their_bound(self, slots: list[Any]) -> None:
        fit = loss_fit(loss_feed(LossState(), slots))
        assert {"a:charge", "a:export"} <= fit.at_bound
        assert not {"a:grid", "a:discharge"} & fit.at_bound
        assert fit.parameters["a:grid"] < 1.0 and fit.parameters["a:discharge"] < 1.0

    def test_the_unconstrained_fit_is_better_and_not_physical(self, slots: list[Any]) -> None:
        state = loss_feed(LossState(decay=1.0), slots)
        bounded, free = loss_fit(state), loss_fit(state, bounded=False)
        assert free.residual < bounded.residual
        assert min(value for name, value in free.parameters.items() if name.startswith("c:")) < 0.0
        assert free.at_bound == frozenset()


def _active(slot: Any) -> bool:
    return any(power > 0.0 for power in slot.inputs.values())
