"""TASK-0051 — zero-mock tests of the calculated battery capacity (ADR-023 decision 15).

``calculation.py`` only (ADR-000 §6, no mocking): the crossings of a band on timelines of the raw
SoC sensor and of the counters, the purity rule, the per-band fit against a simulated battery of
known capacity and loss per kWh moved, the weighting over the bands, the stack rescale (and that
a flicker of the installed capacity changes nothing), the restore at every cut point and the
bands kept by a replay.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

_calc_path = (
    Path(__file__).resolve().parent.parent / "custom_components" / "effy" / "calculation.py"
)
_spec = importlib.util.spec_from_file_location("effy_calculation_battery_capacity", _calc_path)
assert _spec is not None and _spec.loader is not None
_calculation: Any = importlib.util.module_from_spec(_spec)
sys.modules["effy_calculation_battery_capacity"] = _calculation
_spec.loader.exec_module(_calculation)

BatSlot = _calculation.BatSlot
BatteryState = _calculation.BatteryState
BatteryContext = _calculation.BatteryContext
CapacityBand = _calculation.CapacityBand
battery_feed = _calculation.battery_feed
battery_keep_estimate = _calculation.battery_keep_estimate
battery_restore_data = _calculation.battery_restore_data
battery_state_from_restore = _calculation.battery_state_from_restore
band_fit = _calculation.band_fit
capacity_result = _calculation.capacity_result
rebuild_summary = _calculation.rebuild_summary
soc_steps_by_slot = _calculation.soc_steps_by_slot
counter_steps_by_slot = _calculation.counter_steps_by_slot
_add_crossing = _calculation._add_crossing

UTC = timezone.utc
SLOT = timedelta(minutes=5)
T0 = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)
LATE = T0 + timedelta(days=900)  # "now" far enough that every slot has settled
STEP = timedelta(seconds=30)
RESOLUTION = 0.01
CONTEXT = BatteryContext(charge_resolution=RESOLUTION, discharge_resolution=RESOLUTION)
SENSOR = "sensor.battery_capacity"

Rows = list[tuple[datetime, str]]


def simulate(
    path: Sequence[int],
    capacity: float = 5.0,
    loss: float = 0.05,
    *,
    start: datetime = T0 - timedelta(seconds=53),
    step: timedelta = STEP,
    charge0: float = 100.0,
    discharge0: float = 50.0,
) -> tuple[Rows, Rows, Rows]:
    """The raw states of a battery whose SoC goes along ``path`` (one point per ``step``):
    ``capacity`` kWh per 100 points and ``loss`` per kWh moved. A rise of a point takes
    ``capacity / 100 / (1 - loss)`` kWh in, a fall gives ``capacity / 100 / (1 + loss)`` out;
    the counters show hundredths, as a real one does. The default start puts every step 7 or
    37 seconds past a minute, never on a slot boundary (a step exactly there is the next slot's
    starting level, which the machine cannot tell from a missed one)."""
    soc: Rows = [(start, str(path[0]))]
    charge: Rows = [(start, f"{charge0:.2f}")]
    discharge: Rows = [(start, f"{discharge0:.2f}")]
    in_, out = charge0, discharge0
    for index in range(1, len(path)):
        moment = start + step * index
        change = path[index] - path[index - 1]
        if change > 0:
            in_ += change * capacity / 100.0 / (1.0 - loss)
        elif change < 0:
            out += -change * capacity / 100.0 / (1.0 + loss)
        soc.append((moment, str(path[index])))
        charge.append((moment, f"{in_:.2f}"))
        discharge.append((moment, f"{out:.2f}"))
    return soc, charge, discharge


def slots_from(
    soc: Rows,
    charge: Rows,
    discharge: Rows,
    installed: Rows | None = None,
    *,
    first: datetime = T0,
    until: datetime | None = None,
) -> list[Any]:
    """The consecutive slots over the rows, as the history reads them."""
    last_row = max(rows[-1][0] for rows in (soc, charge, discharge))
    end = until or last_row + SLOT
    starts: list[datetime] = []
    moment = first
    while moment <= end:
        starts.append(moment)
        moment += SLOT
    soc_steps = soc_steps_by_slot(soc, starts)
    charge_steps = counter_steps_by_slot(charge, starts, "kWh")
    discharge_steps = counter_steps_by_slot(discharge, starts, "kWh")
    installed_steps = soc_steps_by_slot(installed, starts) if installed is not None else {}
    return [
        BatSlot(
            start=at,
            soc=soc_steps[at][0],
            soc_level=soc_steps[at][0],
            soc_events=soc_steps[at][1],
            charge_level=charge_steps[at][0],
            charge_events=charge_steps[at][1],
            discharge_level=discharge_steps[at][0],
            discharge_events=discharge_steps[at][1],
            installed_level=installed_steps[at][0] if installed is not None else None,
        )
        for at in starts
    ]


def run(path: Sequence[int], context: Any = CONTEXT, **kw: Any) -> Any:
    soc, charge, discharge = simulate(path, **kw)
    return battery_feed(BatteryState(), slots_from(soc, charge, discharge), LATE, context=context)


def cycles(low: int, high: int, count: int) -> list[int]:
    """``count`` times up from ``low`` to ``high`` and back, a point at a time."""
    path = [low]
    for _ in range(count):
        path += list(range(low + 1, high + 1)) + list(range(high - 1, low - 1, -1))
    return path


def band(state: Any, low: int) -> Any:
    return state.capacity[low // 5]


# ---------------------------------------------------------------------------
# The crossings
# ---------------------------------------------------------------------------


def test_a_rise_through_a_band_is_one_measurement_of_it() -> None:
    state = run(list(range(18, 33)))  # 18 -> 32, only up
    for low in (20, 25):  # opens at 20 / 25, closes at 25 / 30: whole bands
        assert (band(state, low).rises, band(state, low).falls) == (1, 0)
    assert band(state, 15).rises == 0  # 18 is inside it: not a crossing from below
    assert band(state, 30).rises == 0  # not closed yet
    # five points of 5 kWh per 100 points at 5 % loss: 0.25 / 0.95 kWh in, nothing out
    assert band(state, 20).counted_kwh == pytest.approx(5 * 0.05 / 0.95, abs=0.011)
    assert band(state, 20).rise_points == pytest.approx(0.05)


def test_a_fall_through_a_band_is_one_measurement_of_it() -> None:
    state = run(list(range(61, 40, -1)))  # 61 -> 41 (the first step is before the first slot)
    assert [(band(state, low).rises, band(state, low).falls) for low in (45, 50, 55)] == [
        (0, 1)
    ] * 3
    assert band(state, 40).falls == 0  # 41 is inside it: it has not closed
    assert band(state, 50).fall_discharge == pytest.approx(5 * 0.05 / 1.05, abs=0.011)


def test_band_zero_has_no_crossings() -> None:
    state = run(cycles(0, 40, 3))
    assert state.capacity[0] == CapacityBand()
    assert band(state, 5).rises == 3 and band(state, 5).falls == 3


def test_the_last_band_has_both_crossings_with_100_as_its_upper_bar() -> None:
    state = run([92, 93, 94, 95, 96, 97, 98, 99, 100, 99, 98, 97, 96, 95, 94, 93])
    last = state.capacity[19]
    assert (last.rises, last.falls) == (1, 1)  # up from 95 to 100 and down from 99 to 94


def test_a_rise_that_falls_back_below_the_low_bar_is_cancelled() -> None:
    state = run([18, 19, 20, 21, 22, 19, 18, 19, 20, 21, 22, 23, 24, 25, 26])
    assert band(state, 20).rises == 1  # only the second try went through


def test_a_step_beyond_the_tolerance_opens_nothing() -> None:
    state = run([18, 19, 22, 23, 24, 25, 26, 27, 28, 29, 30])  # 19 -> 22 skips the low bar
    assert band(state, 20).rises == 0  # it never opened at 20 or 21
    assert band(state, 25).rises == 1  # 24 -> 25 did


def test_a_glitch_of_the_sensor_cancels_the_open_crossings() -> None:
    # 41 -> 2 -> 5 -> 42 within a second: nothing opens at 5 or 42, what was open is lost
    path = [38, 39, 40, 41, 2, 5, 42, 43, 44, 45, 46]
    state = run(path)
    assert band(state, 40).rises == 0
    assert state.capacity[1] == CapacityBand()


def test_a_counter_that_goes_down_taints_the_crossing() -> None:
    soc, charge, discharge = simulate(list(range(18, 33)))
    charge[5] = (charge[5][0], "10.00")  # a reset in the middle of the rise through 20..25
    state = battery_feed(BatteryState(), slots_from(soc, charge, discharge), LATE, context=CONTEXT)
    assert band(state, 20).rises == 0


# ---------------------------------------------------------------------------
# The purity rule (a single resolution step)
# ---------------------------------------------------------------------------


def _rise_with_discharge_steps(steps: int, context: Any = CONTEXT) -> Any:
    soc, charge, discharge = simulate(list(range(18, 33)))
    for index in range(len(discharge)):  # up to `steps` hundredths of discharge during the rise
        extra = min(max(index - 3, 0), steps) * RESOLUTION
        discharge[index] = (discharge[index][0], f"{50.0 + extra:.2f}")
    return battery_feed(BatteryState(), slots_from(soc, charge, discharge), LATE, context=context)


def test_a_rise_with_one_step_of_discharge_is_valid_two_steps_are_not() -> None:
    assert band(_rise_with_discharge_steps(0), 20).rises == 1
    one = band(_rise_with_discharge_steps(1), 20)
    assert one.rises == 1
    assert one.counted_kwh == pytest.approx(
        band(_rise_with_discharge_steps(0), 20).counted_kwh + 0.01
    )
    assert band(_rise_with_discharge_steps(2), 20).rises == 0


def test_a_fall_with_two_steps_of_charge_is_invalid() -> None:
    soc, charge, discharge = simulate(list(range(60, 40, -1)))
    assert (
        band(
            battery_feed(BatteryState(), slots_from(soc, charge, discharge), LATE, context=CONTEXT),
            50,
        ).falls
        == 1
    )
    for index in range(len(charge)):
        extra = min(max(index - 8, 0), 2) * RESOLUTION
        charge[index] = (charge[index][0], f"{100.0 + extra:.2f}")
    state = battery_feed(BatteryState(), slots_from(soc, charge, discharge), LATE, context=CONTEXT)
    assert band(state, 50).falls == 0


def test_an_unknown_resolution_is_zero() -> None:
    """A fresh install knows no resolution yet: it counts as 0, so a crossing is valid only
    while the other counter does not move at all (ADR-023 decision 15)."""
    unknown = BatteryContext()
    pure = run(cycles(10, 60, 2), context=unknown)  # the simulated counters are never mixed
    assert any(b.rises and b.falls for b in pure.capacity)
    assert capacity_result(pure.capacity) is not None
    assert band(_rise_with_discharge_steps(0, unknown), 20).rises == 1
    assert band(_rise_with_discharge_steps(1, unknown), 20).rises == 0  # one tick is a reading
    assert band(_rise_with_discharge_steps(1), 20).rises == 1  # a resolution that is set: valid
    zero = BatteryContext(charge_resolution=0.0, discharge_resolution=0.0)
    assert band(_rise_with_discharge_steps(1, zero), 20).rises == 0  # 0 is what unknown means


def test_a_resolution_that_is_set_is_used_per_counter() -> None:
    only_charge = BatteryContext(charge_resolution=RESOLUTION)  # discharge still unknown
    assert band(_rise_with_discharge_steps(1, only_charge), 20).rises == 0  # a rise: discharge
    only_discharge = BatteryContext(discharge_resolution=RESOLUTION)
    assert band(_rise_with_discharge_steps(1, only_discharge), 20).rises == 1


def test_the_efficiency_does_not_depend_on_the_capacity_machine() -> None:
    soc, charge, discharge = simulate(cycles(10, 60, 3))
    slots = slots_from(soc, charge, discharge)
    with_context = battery_feed(BatteryState(), slots, LATE, context=CONTEXT)
    without = battery_feed(BatteryState(), slots, LATE)
    assert (with_context.bands, with_context.band_runs) == (without.bands, without.band_runs)


# ---------------------------------------------------------------------------
# The fit, the weighting
# ---------------------------------------------------------------------------


def test_the_fit_finds_the_capacity_and_the_loss_of_a_simulated_battery() -> None:
    state = run(cycles(8, 92, 5), capacity=5.0, loss=0.05)
    fitted = [band_fit(b) for b in state.capacity]
    assert fitted[0] is None  # band 0 has no crossings
    for index in range(2, 18):  # the bands the cycles go through, every time
        fit = fitted[index]
        assert fit is not None
        assert fit[0] == pytest.approx(5.0, rel=0.06)
        assert fit[1] == pytest.approx(0.05, abs=0.03)
    result = capacity_result(state.capacity)
    assert result is not None
    assert result.capacity == pytest.approx(5.0, rel=0.03)
    assert result.loss == pytest.approx(0.05, abs=0.02)
    assert result.from_discharge is not None and result.from_charge is not None
    # the battery holds at least what it gave out and at most what it took in (per 100 points)
    assert result.from_discharge < result.capacity < result.from_charge
    assert result.from_charge == pytest.approx(5.0 / 0.95, rel=0.05)
    assert result.from_discharge == pytest.approx(5.0 / 1.05, rel=0.05)


def test_a_band_needs_two_rises_and_two_falls() -> None:
    assert band_fit(band(run(cycles(8, 40, 1)), 20)) is None  # one of each
    assert band_fit(band(run(cycles(8, 40, 2)), 20)) is not None
    only_rises = run(list(range(8, 40)) + list(range(8, 40)))  # up, a jump down, up
    assert band(only_rises, 20).rises >= 2 and band(only_rises, 20).falls == 0
    assert band_fit(band(only_rises, 20)) is None


def test_the_overall_capacity_is_weighted_by_the_kwh_moved_over_the_bands_in_range() -> None:
    state = run(cycles(8, 92, 5))
    everything = capacity_result(state.capacity)
    limited = capacity_result(state.capacity, 20, 80)
    assert everything is not None and limited is not None
    inside = [b for i, b in enumerate(state.capacity) if 20 <= 5 * i and 5 * i + 5 <= 80]
    weights = [b.counted_kwh for b in inside if band_fit(b)]
    expected = sum(w * band_fit(b)[0] for w, b in zip(weights, inside, strict=True)) / sum(weights)
    assert limited.capacity == pytest.approx(expected)
    assert limited.counted_kwh == pytest.approx(sum(b.counted_kwh for b in inside))
    assert limited.crossings == sum(b.rises + b.falls for b in inside)
    # a range with no band that has a capacity has none
    assert capacity_result(state.capacity, 93, 100) is None
    assert capacity_result(BatteryState().capacity) is None


def test_the_sums_decay_five_percent_per_kwh_moved() -> None:
    first = _add_crossing(CapacityBand(), 0.05, 0.25, 0.0)
    second = _add_crossing(first, -0.05, 0.0, 0.25)
    decay = 0.95**0.25
    assert second.s22 == pytest.approx(decay * 0.25**2 + 0.25**2)
    assert second.s12 == pytest.approx(decay * 0.05 * 0.25 - 0.05 * 0.25)
    assert (second.rises, second.falls) == (1, 1)
    assert second.counted_kwh == pytest.approx(0.5)  # not decayed
    assert second.rise_charge == pytest.approx(decay * 0.25)
    assert second.fall_discharge == pytest.approx(0.25)


# ---------------------------------------------------------------------------
# A stack change (the BMS's installed capacity)
# ---------------------------------------------------------------------------

WITH_SENSOR = BatteryContext(
    charge_resolution=RESOLUTION, discharge_resolution=RESOLUTION, installed_entity=SENSOR
)


def _settled(installed_level: float = 2.0) -> Any:
    soc, charge, discharge = simulate(cycles(8, 92, 4), capacity=5.0, loss=0.05)
    slots = slots_from(soc, charge, discharge, [(T0, str(installed_level))])
    return battery_feed(BatteryState(), slots, LATE, context=WITH_SENSOR)


def _next_slot(state: Any, installed_level: float | None, soc_level: float | None) -> Any:
    return BatSlot(
        start=state.last_slot + SLOT,
        soc=soc_level,
        soc_level=soc_level,
        installed_level=installed_level,
    )


def test_a_first_level_only_records_it() -> None:
    state = _settled()
    assert (state.installed, state.installed_entity) == (2.0, SENSOR)
    assert band_fit(state.capacity[10]) is not None  # nothing was rescaled or lost


def test_a_stack_change_scales_the_capacity_and_not_the_loss() -> None:
    state = _settled(2.0)
    before = {i: band_fit(b) for i, b in enumerate(state.capacity)}
    changed = _calculation.battery_step(state, _next_slot(state, 6.0, state.band_soc), WITH_SENSOR)
    assert changed.installed == 6.0
    for index, old in before.items():
        new = band_fit(changed.capacity[index])
        if old is None:
            assert new is None
            continue
        assert new is not None
        assert new[0] == pytest.approx(3.0 * old[0])
        assert new[1] == pytest.approx(old[1])
        assert changed.capacity[index].counted_kwh == pytest.approx(
            3.0 * state.capacity[index].counted_kwh
        )
        assert (changed.capacity[index].rises, changed.capacity[index].falls) == (
            state.capacity[index].rises,
            state.capacity[index].falls,
        )
    assert changed.bands == state.bands  # the efficiency is not touched
    overall = capacity_result(state.capacity)
    scaled = capacity_result(changed.capacity)
    assert overall is not None and scaled is not None
    assert scaled.capacity == pytest.approx(3.0 * overall.capacity)


def test_a_stack_change_cancels_the_open_crossings() -> None:
    soc, charge, discharge = simulate(list(range(18, 24)))  # a rise through band 20 is open
    state = battery_feed(
        BatteryState(),
        slots_from(soc, charge, discharge, [(T0, "2.0")], until=T0 + SLOT),
        LATE,
        context=WITH_SENSOR,
    )
    assert state.rises[4].open
    changed = _calculation.battery_step(state, _next_slot(state, 6.0, state.band_soc), WITH_SENSOR)
    assert not any(run.open for run in changed.rises + changed.falls)


def test_a_flicker_of_the_installed_capacity_and_back_changes_nothing() -> None:
    state = _settled(6.33)
    flicker = _calculation.battery_step(state, _next_slot(state, 2.11, state.band_soc), WITH_SENSOR)
    back = _calculation.battery_step(
        flicker, _next_slot(flicker, 6.33, state.band_soc), WITH_SENSOR
    )
    assert back.installed == 6.33
    for old, new in zip(state.capacity, back.capacity, strict=True):
        for field in (
            "s11",
            "s12",
            "s22",
            "s1y",
            "s2y",
            "rise_charge",
            "fall_discharge",
            "counted_kwh",
        ):
            assert getattr(new, field) == pytest.approx(getattr(old, field), rel=1e-9, abs=1e-12)


def test_a_slot_without_a_level_changes_nothing() -> None:
    state = _settled(2.0)
    same = _calculation.battery_step(state, _next_slot(state, None, state.band_soc), WITH_SENSOR)
    assert (same.installed, same.capacity) == (2.0, state.capacity)


def test_another_sensor_only_records_its_level() -> None:
    state = _settled(2.0)
    other = BatteryContext(
        charge_resolution=RESOLUTION,
        discharge_resolution=RESOLUTION,
        installed_entity="sensor.other",
    )
    changed = _calculation.battery_step(state, _next_slot(state, 9.0, state.band_soc), other)
    assert (changed.installed, changed.installed_entity) == (9.0, "sensor.other")
    assert changed.capacity == state.capacity  # no rescale across sensors


def test_without_a_sensor_nothing_is_adjusted() -> None:
    state = _settled(2.0)
    plain = _calculation.battery_step(state, _next_slot(state, 6.0, state.band_soc), CONTEXT)
    assert (plain.installed, plain.capacity) == (2.0, state.capacity)


def test_a_gap_keeps_the_estimates_and_the_installed_capacity() -> None:
    state = _settled(2.0)
    later = BatSlot(start=state.last_slot + 3 * SLOT, soc=50.0, soc_level=50.0)
    after = _calculation.battery_step(state, later, WITH_SENSOR)
    assert after.capacity == state.capacity
    assert (after.installed, after.installed_entity) == (2.0, SENSOR)
    assert not any(run.open for run in after.rises + after.falls)


# ---------------------------------------------------------------------------
# Restart and replay
# ---------------------------------------------------------------------------


def _through_json(state: Any) -> Any:
    restored = battery_state_from_restore(json.loads(json.dumps(battery_restore_data(state))))
    assert restored is not None
    return restored


def test_a_restart_at_every_cut_point_equals_uninterrupted_operation() -> None:
    soc, charge, discharge = simulate(cycles(8, 60, 3))
    installed: Rows = [(T0, "2.0"), (T0 + timedelta(minutes=70), "6.0")]  # a change in the middle
    slots = slots_from(soc, charge, discharge, installed)
    whole = battery_feed(BatteryState(), slots, LATE, context=WITH_SENSOR)
    assert any(b.rises for b in whole.capacity) and whole.installed == 6.0
    for cut in range(1, len(slots)):
        head = battery_feed(BatteryState(), slots[:cut], LATE, context=WITH_SENSOR)
        resumed = battery_feed(_through_json(head), slots[cut:], LATE, context=WITH_SENSOR)
        assert resumed == whole, f"cut at slot {cut}"


def test_open_crossings_are_restored() -> None:
    soc, charge, discharge = simulate(list(range(18, 24)))
    state = battery_feed(
        BatteryState(), slots_from(soc, charge, discharge, until=T0 + SLOT), LATE, context=CONTEXT
    )
    assert state.rises[4].open
    assert _through_json(state) == state


def test_data_from_before_the_capacity_starts_empty() -> None:
    state = run(cycles(8, 40, 2))
    data = battery_restore_data(state)
    for key in ("capacity", "rises", "falls", "installed", "installed_entity"):
        del data[key]
    restored = battery_state_from_restore(data)
    assert restored is not None
    assert restored.bands == state.bands
    assert restored.capacity == BatteryState().capacity and restored.installed is None


def test_unusable_capacity_data_starts_empty() -> None:
    data = battery_restore_data(run(cycles(8, 40, 2)))
    data["capacity"][3] = {"s11": "x"}
    data["rises"] = [1] * 20
    data["installed"] = -4.0
    restored = battery_state_from_restore(data)
    assert restored is not None
    assert restored.capacity[3] == CapacityBand() and restored.capacity[4] != CapacityBand()
    assert not any(run_.open for run_ in restored.rises)
    assert (restored.installed, restored.installed_entity) == (None, None)


def test_a_replay_keeps_a_previous_capacity_of_a_band_it_did_not_fit() -> None:
    previous = run(cycles(8, 92, 4))
    rebuilt = run(cycles(8, 40, 1))  # one crossing per band: no fit anywhere
    assert band_fit(rebuilt.capacity[10]) is None and band_fit(previous.capacity[10]) is not None
    kept = battery_keep_estimate(rebuilt, previous)
    assert kept.capacity[10] == previous.capacity[10]
    assert battery_keep_estimate(rebuilt, None) is rebuilt
    # a band the replay did fit is the replay's
    again = battery_keep_estimate(previous, run(cycles(8, 92, 2)))
    assert again.capacity == previous.capacity


def test_a_replay_that_saw_no_installed_capacity_keeps_the_previous_one() -> None:
    previous = replace(run(cycles(8, 92, 2)), installed=6.0, installed_entity=SENSOR)
    kept = battery_keep_estimate(run(cycles(8, 40, 1)), previous)
    assert (kept.installed, kept.installed_entity) == (6.0, SENSOR)


def test_kept_capacities_follow_the_installed_capacity_of_the_replay() -> None:
    previous = replace(run(cycles(8, 92, 4)), installed=2.0, installed_entity=SENSOR)
    rebuilt = replace(run(cycles(8, 40, 1)), installed=6.0, installed_entity=SENSOR)
    kept = battery_keep_estimate(rebuilt, previous)
    old_fit, kept_fit = band_fit(previous.capacity[10]), band_fit(kept.capacity[10])
    assert old_fit is not None and kept_fit is not None
    assert kept_fit[0] == pytest.approx(3.0 * old_fit[0])


def test_the_rebuild_summary_holds_the_capacity() -> None:
    summary = rebuild_summary(run(cycles(8, 92, 4)))
    assert summary["capacity_kwh"] == pytest.approx(5.0, rel=0.04)
    assert summary["capacity_crossings"] > 20
    assert summary["capacity_loss_per_kwh"] == pytest.approx(5.0, abs=2.5)  # percent
    empty = rebuild_summary(BatteryState())
    assert empty["capacity_kwh"] is None and empty["capacity_crossings"] == 0
