"""TASK-0052 — the pure PV noise levels and the noise-deducted value (ADR-030 decisions 1, 2, 4).

``calculation.py`` only (ADR-000 §6, no mocking): the silent-slot test of the noise logic, the
noise level gate (modal 1 W bin of the per-slot maxima), the noise level offset (``d``-th
percentile of the per-slot means) and the deduction.
"""

from __future__ import annotations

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
_spec = importlib.util.spec_from_file_location("effy_calculation_noise_levels", _calc_path)
assert _spec is not None and _spec.loader is not None
_calculation: Any = importlib.util.module_from_spec(_spec)
sys.modules["effy_calculation_noise_levels"] = _calculation
_spec.loader.exec_module(_calculation)

DrainInterval = _calculation.DrainInterval
DrainSlot = _calculation.DrainSlot
DrainState = _calculation.DrainState
NoiseLevels = _calculation.NoiseLevels
NOISE_HISTOGRAM_MAX_W: int = _calculation.NOISE_HISTOGRAM_MAX_W
drain_burst_slots = _calculation.drain_burst_slots
drain_step = _calculation.drain_step
noise_deducted = _calculation.noise_deducted
noise_gate = _calculation.noise_gate
noise_histogram = _calculation.noise_histogram
noise_levels = _calculation.noise_levels
noise_silent_slot = _calculation.noise_silent_slot
noise_silent_slots = _calculation.noise_silent_slots
percentile = _calculation.percentile

UTC = timezone.utc
SLOT = timedelta(minutes=5)
T0 = datetime(2026, 1, 11, 4, 0, tzinfo=UTC)

DISCHARGE = "discharge"
GRID_IN = "grid_in"
CHARGE = "charge"
EXPORT = "export"
EPS = "eps"
BMS = (DISCHARGE, GRID_IN)
OUTPUTS = (CHARGE, EXPORT)


def _silent(active: frozenset[str] | None) -> bool:
    result: bool = noise_silent_slot(active, BMS, OUTPUTS, EPS)
    return result


class TestSilentSlot:
    @pytest.mark.parametrize(
        ("active", "expected"),
        [
            (frozenset(), True),
            (frozenset({DISCHARGE}), True),
            (frozenset({GRID_IN}), True),
            (frozenset({"pv_1", "pv_2"}), True),
            (frozenset({DISCHARGE, GRID_IN}), False),
            (frozenset({CHARGE}), False),
            (frozenset({EXPORT, DISCHARGE}), False),
            (frozenset({EPS}), False),
            (None, False),
        ],
    )
    def test_no_output_no_eps_and_at_most_one_bms_input(
        self, active: frozenset[str] | None, expected: bool
    ) -> None:
        assert _silent(active) is expected

    def test_without_an_eps_sensor_only_the_outputs_and_the_bms_inputs_count(self) -> None:
        assert noise_silent_slot(frozenset({EPS}), BMS, OUTPUTS, None) is True

    def test_a_burst_slot_and_an_unknown_slot_never_count(self) -> None:
        activity = {
            T0: frozenset(),
            T0 + SLOT: frozenset({DISCHARGE}),
            T0 + 2 * SLOT: frozenset({CHARGE}),
            T0 + 3 * SLOT: frozenset(),
        }
        slots = noise_silent_slots(activity, BMS, OUTPUTS, EPS, bursts={T0 + SLOT})
        assert slots == {T0, T0 + 3 * SLOT}
        assert noise_silent_slots(activity, BMS, OUTPUTS, EPS) == {T0, T0 + SLOT, T0 + 3 * SLOT}


class TestBurstSlots:
    """ADR-018's plausible band discards an interval far from the standby estimate."""

    def _confirm(self, power_w: float) -> Any:
        t1, t2 = T0 + timedelta(minutes=2), T0 + timedelta(minutes=12)
        interval = DrainInterval(DISCHARGE, t1, t2, power_w, 10.0, 10.0, True)
        state = DrainState(
            resolution={DISCHARGE: 10.0},
            estimate=12.0,
            pending=(interval,),
            last_slot=T0 - SLOT,
        )
        slot = T0 + timedelta(hours=3)
        quiet = {T0 - SLOT + k * SLOT: frozenset[str]() for k in range(40)}
        return drain_step(state, DrainSlot(slot), quiet, timedelta(0))

    def test_a_discarded_interval_covers_its_slots(self) -> None:
        state = self._confirm(300.0)
        assert state.confirmed == 1 and state.count == 0
        assert drain_burst_slots(state) == {T0, T0 + SLOT, T0 + 2 * SLOT}

    def test_a_counted_interval_is_no_burst(self) -> None:
        state = self._confirm(12.5)
        assert state.count == 1
        assert drain_burst_slots(state) == frozenset()

    def test_a_burst_the_restored_estimate_has_already_seen_is_found_again(self) -> None:
        interval = DrainInterval(
            DISCHARGE,
            T0 + timedelta(minutes=2),
            T0 + timedelta(minutes=12),
            300.0,
            10.0,
            10.0,
            True,
        )
        state = DrainState(
            resolution={DISCHARGE: 10.0},
            estimate=12.0,
            pending=(interval,),
            last_slot=T0 - SLOT,
            suppress_until=T0 + timedelta(hours=4),
        )
        quiet = {T0 - SLOT + k * SLOT: frozenset[str]() for k in range(40)}
        replayed = drain_step(state, DrainSlot(T0 + timedelta(hours=3)), quiet, timedelta(0))
        assert replayed.estimate == 12.0 and replayed.count == 0  # nothing counts twice
        assert drain_burst_slots(replayed) == {T0, T0 + SLOT, T0 + 2 * SLOT}

    def test_slots_from_the_first_unconfirmed_peak_are_not_settled(self) -> None:
        assert _calculation.drain_unconfirmed_from(DrainState()) is None
        interval = DrainInterval(
            DISCHARGE,
            T0 + timedelta(minutes=7),
            T0 + timedelta(minutes=17),
            300.0,
            10.0,
            10.0,
            True,
        )
        armed = _calculation.DrainArmed(DISCHARGE, T0 + timedelta(minutes=33), 10.0, True)
        state = DrainState(pending=(interval,), armed=armed)
        assert _calculation.drain_unconfirmed_from(state) == T0 + SLOT
        assert _calculation.drain_unconfirmed_from(DrainState(armed=armed)) == T0 + 6 * SLOT


class TestHistogramAndGate:
    def test_bins_are_one_watt_with_the_upper_edge_inside(self) -> None:
        histogram = noise_histogram([0.0, 0.2, 1.0, 1.1, 17.0, 16.01, 60.0, 60.1, 400.0])
        assert len(histogram) == NOISE_HISTOGRAM_MAX_W + 2
        assert histogram[0] == 1
        assert histogram[1] == 2
        assert histogram[2] == 1
        assert histogram[17] == 2
        assert histogram[60] == 1
        assert histogram[61] == 2

    def test_the_gate_is_the_upper_edge_of_the_fullest_bin(self) -> None:
        assert noise_gate(noise_histogram([16.4, 17.0, 16.9, 9.0, 40.0])) == 17.0

    def test_a_tie_goes_to_the_higher_bin(self) -> None:
        assert noise_gate(noise_histogram([9.5, 10.0, 16.5, 17.0, 3.0])) == 17.0

    def test_the_overflow_bin_is_no_gate_and_no_bin_means_no_gate(self) -> None:
        assert noise_gate(noise_histogram([70.0, 80.0, 90.0, 12.0])) == 12.0
        assert noise_gate(noise_histogram([70.0, 80.0])) is None
        assert noise_gate(noise_histogram([])) is None


class TestPercentile:
    def test_linear_between_the_closest_ranks(self) -> None:
        assert percentile([10.0, 20.0, 30.0, 40.0, 50.0], 20) == pytest.approx(18.0)
        assert percentile([5.0, 1.0, 3.0], 50) == 3.0
        assert percentile([4.0], 20) == 4.0
        assert percentile([1.0, 2.0], 0) == 1.0
        assert percentile([1.0, 2.0], 100) == 2.0

    def test_no_values_have_no_percentile(self) -> None:
        assert percentile([], 20) is None


class TestNoiseLevels:
    def test_the_gate_from_the_maxima_and_the_offset_from_the_means(self) -> None:
        slots = [(17.0, 12.0 + k) for k in range(5)] + [(30.0, 25.0)]
        levels = noise_levels(slots)
        assert levels is not None
        assert levels.gate == 17.0
        assert levels.offset == pytest.approx(percentile([12.0, 13.0, 14.0, 15.0, 16.0, 25.0], 20))

    def test_d_is_a_parameter_with_default_20(self) -> None:
        slots = [(17.0, mean) for mean in (10.0, 11.0, 12.0, 13.0, 14.0)]
        default = noise_levels(slots)
        median = noise_levels(slots, 50)
        assert default is not None and median is not None
        assert default.offset == pytest.approx(10.8)
        assert median.offset == 12.0

    def test_a_slot_where_the_string_is_asleep_does_not_count(self) -> None:
        awake = [(10.0, 8.0)] * 3
        asleep = [(0.0, 0.0)] * 50
        assert noise_levels(awake + asleep) == noise_levels(awake)
        assert noise_levels(asleep) is None

    def test_no_minimum_number_of_readings(self) -> None:
        assert noise_levels([(9.0, 7.5)]) == NoiseLevels(gate=9.0, offset=7.5)

    def test_no_silent_reading_has_no_levels(self) -> None:
        assert noise_levels([]) is None

    def test_a_toggling_string_with_real_power_in_8_percent_of_the_slots_has_the_ceiling(
        self,
    ) -> None:
        rng = random.Random(30)
        slots: list[tuple[float, float]] = []
        for _ in range(1000):
            if rng.random() < 0.08:  # smoothing at the edge of a real flow
                peak = rng.uniform(20.0, 110.0)
                slots.append((peak, peak * rng.uniform(0.4, 1.0)))
            else:
                slots.append((17.0, rng.uniform(9.0, 16.0)))
        maxima = sorted(maximum for maximum, _mean in slots)
        assert percentile(maxima, 95) > 19.0  # a percentile lands in the real-power tail
        levels = noise_levels(slots)
        assert levels is not None
        assert levels.gate == 17.0


class TestNoiseDeducted:
    LEVELS = NoiseLevels(gate=17.0, offset=12.5)

    @pytest.mark.parametrize(
        ("reading", "expected"),
        [(0.0, 0.0), (9.0, 0.0), (17.0, 0.0), (17.1, 4.6), (40.0, 27.5)],
    )
    def test_at_or_below_the_gate_it_is_zero_and_above_it_less_the_offset(
        self, reading: float, expected: float
    ) -> None:
        assert noise_deducted(reading, self.LEVELS) == pytest.approx(expected)

    def test_it_is_never_below_zero_when_the_offset_exceeds_a_reading_above_the_gate(self) -> None:
        assert noise_deducted(10.0, NoiseLevels(gate=9.5, offset=12.0)) == 0.0

    def test_an_input_without_levels_keeps_its_source_reading(self) -> None:
        assert noise_deducted(9.0, None) == 9.0
        assert noise_deducted(0.0, None) == 0.0


_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "debug_export"
    / "curated"
    / "history_20261204.json.gz"
)


class TestCuratedFixture:
    """The statistics of the real battery (28 days): derived series for the silent-slot test,
    the 5-minute means of the four PV strings for the offset. The fixture holds no maxima."""

    @pytest.fixture
    def means(self) -> dict[str, dict[str, float | None]]:
        document = json.loads(gzip.decompress(_FIXTURE.read_bytes()))
        return {
            statistic_id: {row["start"]: row.get("mean") for row in series["rows"]}
            for statistic_id, series in document["cache"]["stats"].items()
        }

    def _silent_slots(self, means: dict[str, dict[str, float | None]]) -> list[str]:
        sources = {
            DISCHARGE: "sensor.effy_battery_discharge_energy_power",
            GRID_IN: "sensor.effy_grid_import_energy_power",
            CHARGE: "sensor.effy_battery_charge_energy_power",
            EXPORT: "sensor.effy_grid_export_energy_power",
            EPS: "sensor.effy_eps_power_smoothed",
        }
        activity = {
            datetime.fromisoformat(slot): frozenset(
                source for source, sid in sources.items() if means[sid][slot] != 0.0
            )
            for slot in means[sources[DISCHARGE]]
        }
        silent = noise_silent_slots(activity, BMS, OUTPUTS, EPS)
        return sorted(slot.isoformat() for slot in silent)

    def test_the_silent_slots_and_the_offsets(
        self, means: dict[str, dict[str, float | None]]
    ) -> None:
        silent = self._silent_slots(means)
        assert len(silent) == 1756
        offsets = []
        for string in range(1, 5):
            series = means[f"sensor.pv_string_{string}_power"]
            awake = [
                (mean, mean)
                for mean in (series.get(slot) for slot in silent)
                if mean is not None and mean > 0.0
            ]
            levels = noise_levels(awake)
            assert levels is not None
            offsets.append(levels.offset)
        # ADR-030 decision 2: 12.3 / 11.6 / 4.9 / 7.2 W
        assert offsets == pytest.approx([12.3, 11.6, 4.9, 7.2], abs=0.15)
