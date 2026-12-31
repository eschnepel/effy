"""TASK-0063 — the slots of the offset scoring read from the recorder
(``history.async_read_offset_scoring_slots``, ADR-030 decision 6, Amendment 2026-12-18).

The world is the one of the loss feed tests (``tests.test_loss_feed``): 5-minute rows whose
numbers are known, here with a maximum on the PV rows."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from tests.support import role_options
from tests.harness.history_recent_equivalence import patch_history, _MODULES, _history
from tests.harness.loss_feed import (
    CHARGE,
    DISCHARGE,
    EXPORT,
    FIRST,
    GRID,
    NOW,
    OPTIONS,
    PV,
    SLOT,
    STANDBY_ID,
    STANDBY_W,
    _span,
    _storage,
    _values,
)

PEAK = 5.0  # the maximum of a PV row is its mean plus this


def _with_maxima(storage: Any) -> Any:
    for start, (row, visible) in list(storage.rows[PV].items()):
        storage.rows[PV][start] = ({**row, "max": row["mean"] + PEAK}, visible)
    return storage


@pytest.fixture(autouse=True)
def no_bursts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The standby replay that finds the heating bursts finds none."""

    async def update(hass: Any, options: Any, state: Any, now: Any, **kwargs: Any) -> Any:
        return state

    patch_history(monkeypatch, "async_update_standby", update)


async def _read(storage: Any, options: Any = None, **kwargs: Any) -> list[Any]:
    result: list[Any] = await _history.async_read_offset_scoring_slots(
        object(), OPTIONS if options is None else options, NOW, storage=storage, **kwargs
    )
    return result


class TestSlots:
    async def test_a_slot_carries_the_raw_readings_the_outputs_and_the_standby(self) -> None:
        slots = await _read(_with_maxima(_storage()))
        assert slots
        by_start = {slot.start: slot for slot in slots}
        for start in _span(FIRST, FIRST + 5 * SLOT):
            slot, v = by_start[start], _values(start)
            assert slot.pv_means == {PV: pytest.approx(v["raw"])}
            assert slot.pv_maxima == {PV: pytest.approx(v["raw"] + PEAK)}
            assert slot.outputs[CHARGE] == pytest.approx(v["charge"])
            assert slot.outputs[EXPORT] == pytest.approx(0.0)
            assert slot.standby == pytest.approx(STANDBY_W)
            assert slot.bms_flow is (v["grid"] > 0.0 or v["discharge"] > 0.0)
            assert slot.bms_inputs == {
                GRID: pytest.approx(v["grid"]),
                DISCHARGE: pytest.approx(v["discharge"]),
            }

    async def test_the_slots_are_in_order_within_the_window_and_unique(self) -> None:
        slots = await _read(_with_maxima(_storage()))
        starts = [slot.start for slot in slots]
        assert starts == sorted(set(starts))
        assert starts[0] == FIRST
        assert starts[-1] <= NOW

    async def test_silent_is_no_output_flow_and_at_most_one_bms_input(self) -> None:
        slots = await _read(_with_maxima(_storage()))
        expected = {
            slot.start: slot.outputs[CHARGE] == 0.0
            and slot.outputs[EXPORT] == 0.0
            and (_values(slot.start)["grid"] > 0.0) + (_values(slot.start)["discharge"] > 0.0) <= 1
            for slot in slots
        }
        assert {slot.start: slot.silent for slot in slots} == expected
        assert any(expected.values()) and not all(expected.values())

    async def test_a_heating_burst_slot_is_left_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        burst = FIRST + 3 * SLOT
        patch_history(monkeypatch, "drain_burst_slots", lambda state: frozenset({burst}))
        slots = await _read(_with_maxima(_storage()))
        assert burst not in {slot.start for slot in slots}
        assert FIRST + 2 * SLOT in {slot.start for slot in slots}

    async def test_a_standby_implausible_for_the_held_estimate_is_left_out(self) -> None:
        storage = _with_maxima(_storage())
        burst = FIRST + 3 * SLOT
        row, visible = storage.rows[STANDBY_ID][burst]
        storage.rows[STANDBY_ID][burst] = ({**row, "mean": 100 * STANDBY_W}, visible)
        assert burst not in {s.start for s in await _read(storage, reference=STANDBY_W)}
        assert burst in {s.start for s in await _read(storage)}

    async def test_a_slot_without_the_standby_or_a_counter_teaches_the_levels_only(self) -> None:
        storage = _with_maxima(_storage())
        lost_standby, lost_counter = FIRST + 4 * SLOT, FIRST + 6 * SLOT
        del storage.rows[STANDBY_ID][lost_standby]
        del storage.rows[CHARGE][lost_counter]
        slots = {slot.start: slot for slot in await _read(storage)}
        for lost in (lost_standby, lost_counter):
            # kept only where the slot is silent: its reading is one the levels learn from
            assert lost not in slots or (slots[lost].silent and not slots[lost].fit)
        assert slots[FIRST + 5 * SLOT].fit

    async def test_an_input_without_a_row_in_a_slot_has_no_reading_there(self) -> None:
        storage = _with_maxima(_storage())
        missing = FIRST + 2 * SLOT
        del storage.rows[PV][missing]
        slot = {s.start: s for s in await _read(storage)}[missing]
        assert slot.pv_means == {} and slot.pv_maxima == {}

    async def test_a_row_without_a_maximum_has_a_maximum_of_zero(self) -> None:
        storage = _with_maxima(_storage())
        start = FIRST + 2 * SLOT
        row, visible = storage.rows[PV][start]
        storage.rows[PV][start] = ({k: v for k, v in row.items() if k != "max"}, visible)
        slot = {s.start: s for s in await _read(storage)}[start]
        assert slot.pv_maxima == {PV: 0.0} and slot.pv_means[PV] == pytest.approx(
            _values(start)["raw"]
        )


class TestAnEmptyReading:
    async def test_a_row_with_no_mean_is_no_reading(self) -> None:
        storage = _with_maxima(_storage())
        start = FIRST + 3 * SLOT
        row, visible = storage.rows[PV][start]
        storage.rows[PV][start] = ({**row, "mean": None}, visible)
        slot = {s.start: s for s in await _read(storage)}[start]
        assert slot.pv_means == {} and slot.pv_maxima == {}
        neighbour = {s.start: s for s in await _read(storage)}[start + SLOT]
        assert neighbour.pv_means[PV] == pytest.approx(_values(start + SLOT)["raw"])


class TestTheSilentSlotsAreThoseOfTheLearning:
    async def test_the_scoring_and_the_learning_find_the_same_silent_slots(self) -> None:
        storage = _with_maxima(_storage())
        _start, _end, silent, bursts = await _history._read_noise_silent_slots(
            object(), OPTIONS, NOW, None, storage
        )
        slots = await _read(storage)
        in_window = {slot.start for slot in slots}
        assert {slot.start for slot in slots if slot.silent} == set(silent) & in_window
        assert not (bursts & in_window)

    async def test_learning_without_a_pv_input_reads_nothing_and_learns_nothing(self) -> None:
        options = role_options([], [GRID, DISCHARGE], [CHARGE, EXPORT], max_history_days=2)
        storage = _storage()
        assert await _history.async_learn_noise_levels(object(), options, NOW, storage=storage) == (
            {},
            False,
        )
        assert not [c for c in storage.calls if c[0] == "statistics"]


class TestWhatIsNotScored:
    async def test_no_pv_input_no_slots(self) -> None:
        options = role_options([], [GRID, DISCHARGE], [CHARGE, EXPORT], max_history_days=2)
        assert await _read(_storage(), options) == []

    async def test_no_bms_input_no_slots(self) -> None:
        options = role_options([PV], [], [CHARGE, EXPORT], max_history_days=2)
        assert await _read(_storage(), options) == []

    async def test_an_energy_family_pv_input_is_not_scored(self) -> None:
        storage = _with_maxima(_storage())
        storage.state_classes[PV] = "total_increasing"
        storage.units[PV] = "kWh"
        assert await _read(storage) == []


class TestUnits:
    async def test_a_kilowatt_pv_sensor_is_read_in_its_own_unit_with_the_scale_to_w(self) -> None:
        storage = _with_maxima(_storage())
        storage.units[PV] = "kW"
        slot = {s.start: s for s in await _read(storage)}[FIRST + 5 * SLOT]
        v = _values(FIRST + 5 * SLOT)
        assert slot.pv_means[PV] == pytest.approx(v["raw"])
        assert slot.pv_maxima[PV] == pytest.approx(v["raw"] + PEAK)
        assert slot.pv_scale == {PV: 1000.0}

    async def test_a_watt_pv_sensor_has_a_scale_of_one(self) -> None:
        slots = await _read(_with_maxima(_storage()))
        assert all(s.pv_scale == {PV: 1.0} for s in slots)

    @pytest.mark.parametrize("unit", ["kW", "W"])
    @pytest.mark.parametrize("percentile", [20, 60])
    async def test_the_levels_of_the_scoring_are_those_the_setting_produces(
        self, unit: str, percentile: int
    ) -> None:
        """The candidate in use is scored with the levels ``async_learn_noise_levels`` learns for
        the same sensor: in its own unit, kW or W alike."""
        storage = _with_maxima(_storage())
        storage.units[PV] = unit
        if unit == "kW":  # the same readings, as a kW sensor reports them
            for start, (row, visible) in list(storage.rows[PV].items()):
                scaled = {**row, "mean": row["mean"] / 1000.0, "max": row["max"] / 1000.0}
                storage.rows[PV][start] = (scaled, visible)
        options = {**OPTIONS, "noise_offset_percentile": percentile}
        slots = await _read(storage, options)
        learned, _complete = await _history.async_learn_noise_levels(
            object(), options, NOW, storage=storage
        )
        scored = _MODULES["calculation"].offset_scorer(slots).levels(percentile)
        assert learned[PV] is not None
        assert scored == learned


class TestWindow:
    async def test_the_rows_are_read_for_the_history_days_up_to_the_last_completed_slot(
        self,
    ) -> None:
        storage = _with_maxima(_storage())
        await _read(storage)
        reads = [c for c in storage.calls if c[0] == "statistics" and PV in c[1]]
        assert reads
        end = datetime(2026, 12, 16, 12, 0, tzinfo=NOW.tzinfo)
        assert min(c[2] for c in reads) == end - timedelta(days=2)
        assert max(c[3] for c in reads) == end
