"""TASK-0063 — walk-forward scoring of the offset percentile and its two searches
(ADR-030 decision 6, Amendment 2026-12-18)."""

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

import pytest

_calc_path = (
    Path(__file__).resolve().parent.parent / "custom_components" / "effy" / "calculation.py"
)
_spec = importlib.util.spec_from_file_location("effy_calculation_offset_scoring", _calc_path)
assert _spec is not None and _spec.loader is not None
_calculation: Any = importlib.util.module_from_spec(_spec)
sys.modules["effy_calculation_offset_scoring"] = _calculation
_spec.loader.exec_module(_calculation)

OffsetScore = _calculation.OffsetScore
OffsetScoreSlot = _calculation.OffsetScoreSlot
offset_scorer = _calculation.offset_scorer
offset_search = _calculation.offset_search
WIDER = _calculation.OFFSET_SEARCH_WIDER_GAP
PV_SLOTS = _calculation.OFFSET_SCORE_PV_SLOTS
ALL_SLOTS = _calculation.OFFSET_SCORE_ALL_SLOTS
TWO_BEST = _calculation.OFFSET_SEARCH_TWO_BEST

UTC = timezone.utc
SLOT = timedelta(minutes=5)
T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


class _Curve:
    """A score function over ``d`` that remembers what it was asked."""

    def __init__(self, points: dict[int, float], default: float) -> None:
        self.points = points
        self.default = default
        self.asked: list[int] = []

    def __call__(self, d: int) -> Any:
        self.asked.append(d)
        return OffsetScore(d, self.points.get(d, self.default), 10, 5)


def _curve(points: dict[int, float], default: float = 1000.0) -> _Curve:
    return _Curve(points, default)


def _valley(low: int, depth: float = 0.0, steep: float = 1.0) -> _Curve:
    """A convex score with its minimum at ``low``."""
    return _curve({d: depth + steep * (d - low) ** 2 for d in range(101)})


class TestSearchCommon:
    @pytest.mark.parametrize("algorithm", [WIDER, TWO_BEST])
    def test_the_seeds_come_first_and_every_candidate_is_scored_once(self, algorithm: str) -> None:
        score = _valley(23)
        result = offset_search(score, algorithm)
        assert score.asked[:3] == [0, 50, 100]
        assert len(score.asked) == len(set(score.asked))
        assert [c.d for c in result.candidates] == sorted(score.asked)
        assert result.algorithm == algorithm

    @pytest.mark.parametrize("algorithm", [WIDER, TWO_BEST])
    def test_candidates_are_whole_percentiles_in_range(self, algorithm: str) -> None:
        result = offset_search(_valley(61), algorithm)
        assert all(isinstance(c.d, int) and 0 <= c.d <= 100 for c in result.candidates)

    @pytest.mark.parametrize("algorithm", [WIDER, TWO_BEST])
    def test_nothing_to_score_gives_no_candidates(self, algorithm: str) -> None:
        result = offset_search(lambda _d: None, algorithm)
        assert result.candidates == ()
        assert result.best is None

    def test_an_unknown_algorithm_is_wider_gap(self) -> None:
        a, b = _valley(23), _valley(23)
        assert offset_search(a, "nonsense").candidates == offset_search(b, WIDER).candidates

    def test_the_best_is_the_lowest_score_and_the_lower_d_on_a_tie(self) -> None:
        result = offset_search(_curve({0: 5.0, 50: 5.0, 100: 9.0}, default=7.0), WIDER)
        assert result.best == 0

    def test_the_d_in_use_is_scored_but_changes_nothing_of_the_search(self) -> None:
        plain_score, use_score = _valley(23), _valley(23)
        plain = offset_search(plain_score, WIDER)
        with_use = offset_search(use_score, WIDER, also=[20, 23, 150])
        # the search itself asks the same candidates in the same order, then the d in use
        assert use_score.asked[: len(plain_score.asked)] == plain_score.asked
        assert use_score.asked[len(plain_score.asked) :] == [20]  # 23 and 100 are scored already
        assert {c.d for c in with_use.candidates} == {c.d for c in plain.candidates} | {20}
        assert with_use.best == plain.best == 23

    def test_a_curve_without_a_minimum_ends(self) -> None:
        for algorithm in (WIDER, TWO_BEST):
            score = _curve({d: float(d % 7) for d in range(101)})
            result = offset_search(score, algorithm)
            assert len(score.asked) <= 40
            assert result.best is not None


class TestTheSearchAlwaysEnds:
    @pytest.mark.parametrize("algorithm", [WIDER, TWO_BEST])
    def test_for_arbitrary_scores_in_a_few_dozen_candidates(self, algorithm: str) -> None:
        rng = random.Random(11)
        for _ in range(300):
            values = {d: rng.random() for d in range(101)}
            score = _curve(values)
            result = offset_search(score, algorithm)
            assert len(score.asked) == len(set(score.asked)) <= 25
            lowest = min(result.candidates, key=lambda c: (c.score, c.d))
            assert result.best == lowest.d

    @pytest.mark.parametrize("algorithm", [WIDER, TWO_BEST])
    def test_even_for_scores_that_are_not_numbers(self, algorithm: str) -> None:
        score = _curve({}, default=float("nan"))
        result = offset_search(score, algorithm)
        assert len(score.asked) == len(set(score.asked)) <= 101
        assert result.best is not None


class TestACandidateThatCannotBeScored:
    @pytest.mark.parametrize("algorithm", [WIDER, TWO_BEST])
    def test_it_ends_the_search_with_what_was_scored(self, algorithm: str) -> None:
        asked: list[int] = []

        def score(d: int) -> Any:
            asked.append(d)
            if d == 25:
                return None
            return OffsetScore(d, {0: 1.0, 50: 5.0, 100: 9.0}.get(d, 1000.0), 10, 5)

        result = offset_search(score, algorithm)
        assert asked == [0, 50, 100, 25]  # 25 is the first candidate after the seeds
        assert [c.d for c in result.candidates] == [0, 50, 100]
        assert result.best == 0


class TestWiderGap:
    @pytest.mark.parametrize("low", [0, 1, 7, 15, 23, 50, 77, 99, 100])
    def test_it_finds_the_minimum_of_a_valley(self, low: int) -> None:
        result = offset_search(_valley(low), WIDER)
        assert result.best == low

    def test_it_brackets_a_minimum_left_of_the_second_best_probe(self) -> None:
        # p0 scores badly, p50 is second best: the minimum at 10 lies left of the two best
        score = _curve({d: abs(d - 10) + (30.0 if d == 0 else 0.0) for d in range(101)})
        assert offset_search(score, WIDER).best == 10

    def test_it_ends_with_both_neighbours_one_percentile_away(self) -> None:
        result = offset_search(_valley(23), WIDER)
        scored = [c.d for c in result.candidates]
        at = scored.index(23)
        assert scored[at - 1] == 22 and scored[at + 1] == 24

    def test_the_wider_gap_is_halved_the_upper_one_on_a_tie_and_rounded_down(self) -> None:
        def seen(points: dict[int, float]) -> dict[int, Any]:
            return {d: OffsetScore(d, v, 1, 1) for d, v in points.items()}

        # best at 50, both gaps 50 wide: the upper one is halved
        assert _calculation._wider_gap_next(seen({0: 9.0, 50: 1.0, 100: 9.0})) == 75
        # best at 0: only the upper gap, 0 to 50
        assert _calculation._wider_gap_next(seen({0: 1.0, 50: 5.0, 100: 9.0})) == 25
        # gaps of 3 and 27 beside the best 23: the wider one is halved, rounded down
        assert _calculation._wider_gap_next(seen({20: 5.0, 23: 1.0, 50: 9.0})) == 36
        # gaps of 3 and 1: the middle of the gap 20 to 23 is 21
        assert _calculation._wider_gap_next(seen({20: 5.0, 23: 1.0, 24: 9.0})) == 21
        # both gaps one wide: done
        assert _calculation._wider_gap_next(seen({22: 5.0, 23: 1.0, 24: 9.0})) is None


class TestTwoBest:
    def test_it_halves_between_the_two_best(self) -> None:
        score = _curve({0: 7.0, 50: 2.0, 100: 8.0, 25: 1.0, 37: 3.0})
        result = offset_search(score, TWO_BEST)
        # best 50 and second best 0 -> 25; best 25 and 50 -> 37; best 25 and 50 again, 37 scored
        assert score.asked == [0, 50, 100, 25, 37]
        assert result.best == 25

    def test_it_ends_when_the_middle_is_scored_and_can_miss_the_minimum(self) -> None:
        # the situation of the fixture: p0 scores badly, the minimum is left of the second best
        score = _curve({d: abs(d - 10) + (30.0 if d == 0 else 0.0) for d in range(101)})
        result = offset_search(score, TWO_BEST)
        assert result.best != 10
        assert len(score.asked) <= 12

    def test_it_is_cheaper_than_wider_gap_on_a_valley(self) -> None:
        a, b = _valley(23), _valley(23)
        offset_search(a, TWO_BEST)
        offset_search(b, WIDER)
        assert len(a.asked) <= len(b.asked)


def _days(
    days: int,
    *,
    noise: float = 10.0,
    leak_share: float = 0.5,
    seed: int = 3,
) -> list[Any]:
    """A site with one PV string whose noise toggles between 0 W and 17 W (slot means between
    4 W and ``noise`` + 4 W, maximum 17 W) and a real PV flow that charges the battery. A
    day has 20 noise-only silent slots, 20 slots with PV flow and 4 slots with grid import."""
    rng = random.Random(seed)
    slots: list[Any] = []
    for day in range(days):
        for k in range(44):
            start = T0 + timedelta(days=day) + k * SLOT
            if k < 20:  # noise only: nothing flows, the standby is the only load
                mean = 4.0 + rng.random() * noise
                slots.append(OffsetScoreSlot(start, True, {}, {"pv": mean}, {"pv": 17.0}, {}, 2.0))
            elif k < 40:  # real PV
                power = 60.0 + rng.random() * 200.0
                mean = power + 8.0
                charge = (power - 2.0) * 0.95
                slots.append(
                    OffsetScoreSlot(
                        start, False, {}, {"pv": mean}, {"pv": mean + 5}, {"c": charge}, 2.0
                    )
                )
            else:  # grid import, no PV
                slots.append(
                    OffsetScoreSlot(start, False, {"grid": 100.0}, {}, {}, {"c": 90.0}, 2.0)
                )
    return slots


class TestScorer:
    def test_the_first_scored_day_has_seven_days_before_it(self) -> None:
        assert offset_scorer(_days(7))(20) is None
        score = offset_scorer(_days(8))(20)
        assert score is not None and score.days == 1
        five = offset_scorer(_days(12))(20)
        assert five is not None and five.days == 5

    def test_the_score_counts_slots_with_a_pv_reading_and_no_bms_flow(self) -> None:
        score = offset_scorer(_days(9))(20)
        assert score is not None
        assert score.slots == 2 * 40  # days 8 and 9: 20 noise-only and 20 PV slots, no grid slots

    def test_no_slots_no_score(self) -> None:
        assert offset_scorer([])(20) is None

    def test_a_day_is_scored_from_the_days_before_only(self) -> None:
        base = _days(10)
        changed = list(base)
        for i, slot in enumerate(changed):  # the last day's noise and charge are different
            if slot.start >= T0 + timedelta(days=9):
                changed[i] = OffsetScoreSlot(
                    slot.start,
                    slot.silent,
                    slot.bms_inputs,
                    {k: v * 2 for k, v in slot.pv_means.items()},
                    slot.pv_maxima,
                    {k: v * 0.5 for k, v in slot.outputs.items()},
                    slot.standby,
                )
        before = offset_scorer(base[: len(base) - 44])  # days 1 to 9
        after_change = offset_scorer(changed[: len(changed) - 44])
        for d in (0, 20, 80):
            assert before(d) == after_change(d)  # nothing of day 10 enters the days before

    def test_slots_with_bms_flow_are_left_out_of_fit_and_score(self) -> None:
        plain = _days(10)
        spoiled = [
            OffsetScoreSlot(
                s.start,
                s.silent,
                s.bms_inputs,
                s.pv_means,
                s.pv_maxima,
                {"c": 5000.0} if s.bms_flow else s.outputs,
                s.standby,
            )
            for s in plain
        ]
        assert offset_scorer(plain)(20) == offset_scorer(spoiled)(20)

    def test_the_score_depends_on_the_candidate(self) -> None:
        scorer = offset_scorer(_days(14))
        low, high = scorer(0), scorer(100)
        assert low is not None and high is not None
        assert low.score != high.score  # the levels differ; the fixture tests which is better

    def test_scores_are_the_same_on_a_second_call(self) -> None:
        scorer = offset_scorer(_days(10))
        assert scorer(20) == scorer(20)

    def test_a_search_over_the_synthetic_site_scores_the_d_in_use(self) -> None:
        result = offset_search(offset_scorer(_days(14)), WIDER, also=[20])
        assert result.best is not None
        assert {0, 20, 50, 100} <= {c.d for c in result.candidates}


class TestTheBranchesOfTheScorer:
    def test_an_input_with_no_silent_awake_slot_keeps_its_reading_whatever_d_is(self) -> None:
        """No silent slot before a day means no levels: the reading is the value, so the
        percentile has nothing to act on."""
        never_silent = [
            OffsetScoreSlot(
                s.start, False, s.bms_inputs, s.pv_means, s.pv_maxima, s.outputs, s.standby
            )
            for s in _days(12)
        ]
        scorer = offset_scorer(never_silent)
        low, high = scorer(0), scorer(100)
        assert low is not None and high is not None
        assert low.score == high.score
        # with silent slots the percentile does act: the two scores differ
        learned = offset_scorer(_days(12))
        assert learned(0) != learned(100)

    def test_without_an_active_slot_in_the_days_before_the_fit_stays_at_its_defaults(self) -> None:
        """Every reading is at or below the gate, nothing is active, nothing is fitted: the
        parameters are the defaults (no loss, no constant) and the residual is the standby."""
        quiet = [
            OffsetScoreSlot(
                T0 + timedelta(days=day) + k * SLOT,
                True,
                {},
                {"pv": 8.0},
                {"pv": 17.0},
                {},
                2.0,
            )
            for day in range(10)
            for k in range(20)
        ]
        scored = offset_scorer(quiet)(20)
        assert scored is not None
        assert scored.days == 3 and scored.slots == 3 * 20
        assert scored.score == pytest.approx(4.0 * scored.slots)  # standby 2 W, nothing explains it


class TestVariants:
    def test_the_default_is_pv_slots_and_an_unknown_variant_is_too(self) -> None:
        slots = _days(10)
        base = offset_scorer(slots)(20)
        assert base == offset_scorer(slots, variant=PV_SLOTS)(20)
        assert base == offset_scorer(slots, variant="nonsense")(20)
        assert _calculation.OFFSET_SCORE_DEFAULT == PV_SLOTS

    def test_all_slots_scores_the_slots_with_a_bms_input_too(self) -> None:
        pv = offset_scorer(_days(9), variant=PV_SLOTS)(20)
        every = offset_scorer(_days(9), variant=ALL_SLOTS)(20)
        assert pv is not None and every is not None
        assert pv.slots == 2 * 40
        assert every.slots == 2 * 44  # the 4 grid import slots of each day are scored as well

    def test_all_slots_fits_with_the_grid_and_battery_slots_pv_slots_does_not(self) -> None:
        plain = _days(10)
        spoiled = [
            OffsetScoreSlot(
                s.start,
                s.silent,
                s.bms_inputs,
                s.pv_means,
                s.pv_maxima,
                {"c": 5000.0} if s.bms_flow else s.outputs,
                s.standby,
            )
            for s in plain
        ]
        assert offset_scorer(plain, variant=PV_SLOTS)(20) == offset_scorer(
            spoiled, variant=PV_SLOTS
        )(20)
        assert offset_scorer(plain, variant=ALL_SLOTS)(20) != offset_scorer(
            spoiled, variant=ALL_SLOTS
        )(20)

    def test_all_slots_is_walk_forward_too(self) -> None:
        base = _days(10)
        changed = [
            OffsetScoreSlot(
                s.start,
                s.silent,
                {k: v * 3 for k, v in s.bms_inputs.items()},
                {k: v * 2 for k, v in s.pv_means.items()},
                s.pv_maxima,
                s.outputs,
                s.standby,
            )
            if s.start >= T0 + timedelta(days=9)
            else s
            for s in base
        ]
        before = offset_scorer(base[: len(base) - 44], variant=ALL_SLOTS)
        after = offset_scorer(changed[: len(changed) - 44], variant=ALL_SLOTS)
        for d in (0, 20, 80):
            assert before(d) == after(d)

    def test_the_payload_names_the_variant(self) -> None:
        for variant in (PV_SLOTS, ALL_SLOTS):
            payload = _calculation.noise_offset_published(
                _days(12), WIDER, 20, "2026-12-19", variant
            )
            assert payload["score_slots"] == variant
        unknown = _calculation.noise_offset_published(_days(12), WIDER, 20, "2026-12-19", "x")
        assert unknown["score_slots"] == PV_SLOTS
        assert (
            _calculation.noise_offset_published(_days(12), WIDER, 20, "d")["score_slots"]
            == PV_SLOTS
        )


# --- the curated fixture ----------------------------------------------------------------------

_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "debug_export"
    / "curated"
    / "history_20261204.json.gz"
)
# The live gates of ADR-030 decision 6: the maximum of an awake silent slot is taken as the
# ceiling, the fixture having means only.
_CEILINGS = {"pv1": 17.0, "pv2": 16.0, "pv3": 10.0, "pv4": 10.0}
_KW = "sensor.effy_{}_energy_power"


@functools.cache
def _fixture_slots() -> list[Any]:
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
        means = {
            name: float(stats[f"sensor.pv_string_{name[2:]}_power"].get(start) or 0.0)
            for name in _CEILINGS
        }
        active = {name for name, value in watts.items() if value != 0.0}
        slots.append(
            OffsetScoreSlot(
                datetime.fromisoformat(start),
                silent=not ({"charge", "export"} & active)
                and len({"grid", "discharge"} & active) <= 1,
                bms_inputs={"grid": watts["grid"], "discharge": watts["discharge"]},
                pv_means=means,
                pv_maxima={n: (max(m, _CEILINGS[n]) if m > 0.0 else 0.0) for n, m in means.items()},
                outputs={"charge": watts["charge"], "export": watts["export"]},
                standby=standby,
            )
        )
    return slots


@functools.cache
def _fixture_grid() -> dict[int, float]:
    scorer = offset_scorer(_fixture_slots())
    out: dict[int, float] = {}
    for d in (10, 20, 30, 40, 50, 60, 70, 80, 90, 95):
        scored = scorer(d)
        assert scored is not None
        out[d] = scored.score
    return out


class TestCuratedFixture:
    """The ADR's finding: offset percentiles p10 to p30 score lowest, p95 highest. A tolerance,
    not exact figures: the fixture has means only and its maxima are synthesised."""

    @pytest.fixture
    def scores(self) -> dict[int, float]:
        return _fixture_grid()

    def test_the_window_and_the_slots(self) -> None:
        scored = offset_scorer(_fixture_slots())(20)
        assert scored is not None
        # days 8 to 28 are candidates; a day without a slot that has a PV reading and no BMS
        # flow cannot be scored
        assert 10 <= scored.days <= 21
        assert 400 < scored.slots < 550

    def test_p10_to_p30_score_lowest_and_p95_highest(self, scores: dict[int, float]) -> None:
        low = max(scores[10], scores[20], scores[30])
        assert all(low < scores[d] for d in (40, 50, 60, 70, 80, 90, 95))
        assert scores[95] == max(scores.values())

    def test_the_score_rises_with_the_percentile_from_p30(self, scores: dict[int, float]) -> None:
        ordered = [scores[d] for d in (30, 40, 50, 60, 70, 80, 90, 95)]
        assert ordered == sorted(ordered)

    def test_the_figures_are_near_the_adrs(self, scores: dict[int, float]) -> None:
        assert scores[10] == pytest.approx(46_200, rel=0.03)
        assert scores[50] == pytest.approx(49_400, rel=0.03)
        assert scores[95] == pytest.approx(56_300, rel=0.03)

    def test_wider_gap_ends_in_the_low_teens_two_best_at_p25(self) -> None:
        scorer = offset_scorer(_fixture_slots())
        wider = offset_search(scorer, WIDER)
        two = offset_search(scorer, TWO_BEST)
        assert wider.best is not None and 10 <= wider.best <= 18
        assert two.best is not None and 22 <= two.best <= 28
        assert {0, 50, 100} <= {c.d for c in wider.candidates}
        assert len(two.candidates) < len(wider.candidates)
        scores = {c.d: c.score for c in wider.candidates}
        two_score = {c.d: c.score for c in two.candidates}[two.best]
        assert scores[wider.best] < two_score < scores[wider.best] * 1.05
        # p0 and p100 pay: p0's offset is the smallest mean, p100 deducts the highest
        assert scores[0] > scores[wider.best] * 1.1
        assert scores[100] > scores[wider.best] * 2.0

    def test_the_d_in_use_joins_the_candidates(self) -> None:
        scorer = offset_scorer(_fixture_slots())
        result = offset_search(scorer, WIDER, also=[20])
        assert 20 in {c.d for c in result.candidates}


@functools.cache
def _fixture_grid_all() -> dict[int, float]:
    scorer = offset_scorer(_fixture_slots(), variant=ALL_SLOTS)
    out: dict[int, float] = {}
    for d in (10, 20, 30, 40, 50, 60, 70, 80, 90, 95):
        scored = scorer(d)
        assert scored is not None
        out[d] = scored.score
    return out


class TestCuratedFixtureAllSlots:
    """Variant A (all slots): the same ordering as the ADR's finding, a spread of 1.7 % only,
    because the large grid and battery slots dominate the residual."""

    def test_the_window_and_the_slots(self) -> None:
        scored = offset_scorer(_fixture_slots(), variant=ALL_SLOTS)(20)
        assert scored is not None
        assert 20 <= scored.days <= 24
        assert 4500 < scored.slots < 5500

    def test_p10_to_p30_score_lowest_and_p95_highest(self) -> None:
        scores = _fixture_grid_all()
        low = max(scores[10], scores[20], scores[30])
        assert all(low < scores[d] for d in (40, 50, 60, 70, 80, 90, 95))
        assert scores[95] == max(scores.values())

    def test_the_figures_and_the_small_spread(self) -> None:
        scores = _fixture_grid_all()
        assert scores[10] == pytest.approx(5_233_500, rel=0.01)
        assert scores[50] == pytest.approx(5_296_300, rel=0.01)
        assert scores[95] == pytest.approx(5_324_000, rel=0.01)
        assert 1.005 < scores[95] / scores[10] < 1.03

    def test_the_searches_end_near_the_low_percentiles(self) -> None:
        scorer = offset_scorer(_fixture_slots(), variant=ALL_SLOTS)
        wider = offset_search(scorer, WIDER)
        two = offset_search(scorer, TWO_BEST)
        assert wider.best is not None and 4 <= wider.best <= 10
        assert two.best is not None and 9 <= two.best <= 15
        assert len(two.candidates) < len(wider.candidates)

    def test_the_two_variants_score_differently(self) -> None:
        assert _fixture_grid_all()[20] > 100 * _fixture_grid()[20]
