"""TASK-0062 — what the loss fit diagnostic sensor publishes (ADR-030 decision 5)."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

_calc_path = (
    Path(__file__).resolve().parent.parent / "custom_components" / "effy" / "calculation.py"
)
_spec = importlib.util.spec_from_file_location("effy_calculation_loss_publication", _calc_path)
assert _spec is not None and _spec.loader is not None
_calc: Any = importlib.util.module_from_spec(_spec)
sys.modules["effy_calculation_loss_publication"] = _calc
_spec.loader.exec_module(_calc)

UTC = timezone.utc
T0 = datetime(2026, 1, 11, 0, 0, tzinfo=UTC)
SLOT = timedelta(minutes=5)
OUTPUTS = ["charge"]
DATE = "2026-01-20"


def _slots(days: int = 6) -> list[Any]:
    """Slots that close the balance with a PV string and a grid import of 0.9, an output of
    1.0; the PV string sleeps in every third slot, so the grid import is active alone in some."""
    slots: list[Any] = []
    for day in range(days):
        for k in range(24):
            pv = 0.0 if k % 3 == 0 else 40.0 + 7.0 * k
            grid = 25.0 + 11.0 * ((k + day) % 5)
            standby = 1.5 + 0.5 * (k % 4)
            charge = pv + 0.9 * grid - standby
            slots.append(
                _calc.LossSlot(
                    T0 + timedelta(days=day) + k * SLOT,
                    {"pv": pv, "grid": grid},
                    {"charge": charge},
                    standby,
                    frozenset({"pv"}),
                )
            )
    return slots


def _histogram(**bins: int) -> tuple[int, ...]:
    counts = [0] * (_calc.NOISE_HISTOGRAM_MAX_W + 2)
    for index, count in bins.items():
        counts[int(index.removeprefix("b"))] = count
    return tuple(counts)


LEVELS = {"pv": _calc.NoiseLevels(17.0, 12.5, _histogram(b16=3, b17=9, b61=1))}


def _published(state: Any = None, levels: Any = LEVELS, scales: Any = None) -> Any:
    state = _calc.loss_feed(_calc.LossState(), _slots()) if state is None else state
    return _calc.loss_published(state, levels, OUTPUTS, DATE, resamples=30, scales=scales)


class TestTheState:
    def test_it_is_the_number_of_elements_with_a_fit(self) -> None:
        assert _published().count == 3  # pv, grid and charge

    def test_nothing_fed_is_no_element_and_no_attribute(self) -> None:
        published = _calc.loss_published(_calc.LossState(), {}, OUTPUTS, DATE)
        assert published.count == 0
        assert published.attributes["inputs"] == {} and published.attributes["outputs"] == {}


class TestTheAttributes:
    def test_an_input_holds_a_the_slots_the_intervals_and_the_bounds(self) -> None:
        pv = _published().attributes["inputs"]["pv"]
        assert pv["a"] == pytest.approx(1.0, abs=1e-3)
        assert pv["slots"] == 6 * 16
        assert len(pv["a_interval"]) == 2 and pv["a_interval"][0] <= pv["a_interval"][1]
        assert pv["a_at_bound"] is True
        grid = _published().attributes["inputs"]["grid"]
        assert grid["a"] == pytest.approx(0.9, abs=1e-3)
        assert grid["a_at_bound"] is False
        assert grid["slots"] == 6 * 8  # the slots without PV, the ones its stage 1 fit rests on
        assert grid["c"] == pytest.approx(0.0, abs=1e-3) and len(grid["c_interval"]) == 2

    def test_a_pv_string_has_no_constant_loss_but_a_fitted_noise_offset(self) -> None:
        pv = _published().attributes["inputs"]["pv"]
        assert not {key for key in pv if key.startswith("c")}
        assert pv["noise_offset_fitted"] == pytest.approx(12.5, abs=1e-3)  # the data hold no shift
        assert len(pv["noise_offset_fitted_interval"]) == 2
        assert pv["noise_offset_fitted_at_bound"] is False
        assert pv["noise_level_offset"] == 12.5  # the learned one stays beside it
        assert "noise_offset_fitted" not in _published().attributes["inputs"]["grid"]

    def test_the_fitted_offset_is_in_the_unit_of_the_sensor(self) -> None:
        in_kilowatts = {"pv": _calc.NoiseLevels(0.017, 0.0125)}
        pv = _published(levels=in_kilowatts, scales={"pv": 1000.0}).attributes["inputs"]["pv"]
        assert pv["noise_offset_fitted"] == pytest.approx(0.0125, abs=1e-6)

    def test_every_element_says_which_stage_it_comes_from(self) -> None:
        attributes = _published().attributes
        assert attributes["inputs"]["pv"]["stage"] == 2
        assert attributes["inputs"]["grid"]["stage"] == 1
        assert attributes["outputs"]["charge"]["stage"] == 1
        assert (attributes["stage_1_slots"], attributes["stage_2_slots"]) == (6 * 8, 6 * 16)
        assert attributes["stage_2_pinned"] == ["charge", "grid"]

    def test_an_output_holds_a_the_slots_the_interval_and_the_bound_but_no_constant(self) -> None:
        charge = _published().attributes["outputs"]["charge"]
        assert set(charge) == {"a", "slots", "stage", "a_interval", "a_at_bound"}
        assert charge["a"] == pytest.approx(1.0, abs=1e-3)
        assert "charge" not in _published().attributes["inputs"]

    def test_a_pv_string_also_holds_its_noise_levels_and_the_histogram(self) -> None:
        pv = _published().attributes["inputs"]["pv"]
        assert pv["noise_level_gate"] == 17.0 and pv["noise_level_offset"] == 12.5
        assert pv["noise_histogram"] == list(LEVELS["pv"].histogram)
        assert len(pv["noise_histogram"]) == 62  # 1 W bins from 0 to 60 W and the overflow bin
        assert "noise_level_gate" not in _published().attributes["inputs"]["grid"]

    def test_a_pv_string_with_levels_but_no_fit_still_shows_them(self) -> None:
        levels = {**LEVELS, "pv2": _calc.NoiseLevels(9.0, 7.0, _histogram(b9=4))}
        pv2 = _published(levels=levels).attributes["inputs"]["pv2"]
        assert pv2 == {
            "noise_level_gate": 9.0,
            "noise_level_offset": 7.0,
            "noise_histogram": list(_histogram(b9=4)),
        }

    def test_it_is_plain_json_and_the_same_for_the_same_date(self) -> None:
        import json

        first, second = _published(), _published()
        assert first.attributes == second.attributes
        json.dumps(first.attributes)
        assert first.attributes["fitted_on"] == DATE

    def test_an_unconstrained_fit_never_appears(self) -> None:
        text = repr(_published().attributes)
        assert "unconstrained" not in text and "nan" not in text
