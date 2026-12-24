"""TASK-0051 — the calculated battery capacity on a real export (ADR-023 decision 15).

``history_20261204.json.gz`` is 28 days of a real battery: raw states of the SoC sensor and of
the charge and discharge counters, and the BMS's installed-capacity history, which holds the
real **stack change** (2.11 to 6.33 kWh, nine hours into the window, with many ``unavailable``
flickers) and a 56-second dip back to 2.11 kWh. The REAL history code replays it
(``tests/replay.py``); nothing else can be read.

The reference numbers are what the Lead's prototype of the rules gave on this file (about
4.37 kWh and 6.9 % loss per kWh moved from 416 of 425 closed crossings) and what the code now
gives; the tolerances are the Lead's, fixed after the first replay.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.replay import debug_export, replay_battery
from tests.harness.battery_capacity import _calculation

FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "debug_export"
    / "curated"
    / "history_20261204.json.gz"
)
SENSOR = "sensor.battery_capacity"

capacity_result = _calculation.capacity_result
band_fit = _calculation.band_fit


def _document() -> dict[str, Any]:
    document: dict[str, Any] = debug_export.loads(FIXTURE.read_bytes())
    return document


@pytest.mark.asyncio
async def test_the_replay_finds_the_capacity_of_the_real_battery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = await replay_battery(_document(), monkeypatch)
    result = capacity_result(state.capacity)
    assert result is not None
    # the evidence (the span method, 15 swings) said 4.07 .. 4.95 kWh, a fit of 4.32 kWh
    assert result.capacity == pytest.approx(4.37, abs=0.05)
    assert result.loss == pytest.approx(0.0697, abs=0.005)
    assert result.from_discharge == pytest.approx(4.16, abs=0.08)
    assert result.from_charge == pytest.approx(4.67, abs=0.08)
    # the battery holds at least what it gave out and at most what it took in, per 100 points
    assert result.from_discharge is not None and result.from_charge is not None
    assert result.from_discharge < result.capacity < result.from_charge
    assert result.crossings == 409
    assert result.counted_kwh == pytest.approx(90.6, abs=1.0)


@pytest.mark.asyncio
async def test_the_bands_between_the_limits_give_a_capacity_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = await replay_battery(_document(), monkeypatch)
    fits = [band_fit(band) for band in state.capacity]
    assert fits[0] is None  # band 0 has no crossings
    with_a_capacity = [index for index, fit in enumerate(fits) if fit is not None]
    assert len(with_a_capacity) >= 14  # the bands the battery goes through, in 28 days
    for index in with_a_capacity:
        capacity, loss = fits[index]
        assert 3.0 < capacity < 6.0, (index, capacity)
        assert -0.05 < loss < 0.25, (index, loss)
    # a range inside the BMS's limits is a mean over fewer bands, with another weight
    inside = capacity_result(state.capacity, 15, 85)
    everything = capacity_result(state.capacity)
    assert inside is not None and everything is not None
    assert inside.crossings < everything.crossings
    assert inside.capacity == pytest.approx(everything.capacity, abs=0.25)


@pytest.mark.asyncio
async def test_the_stack_change_is_adjusted_from_the_installed_capacity_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = _document()
    adjusted = await replay_battery(document, monkeypatch)
    plain = await replay_battery(document, monkeypatch, installed=False)
    assert (adjusted.installed, adjusted.installed_entity) == (6.33, SENSOR)
    assert (plain.installed, plain.installed_entity) == (None, None)
    mine, theirs = capacity_result(adjusted.capacity), capacity_result(plain.capacity)
    assert mine is not None and theirs is not None
    # the nine hours of the 2.11 kWh battery pollute the fit when nothing is adjusted: a loss
    # per kWh moved of 8.4 % instead of 7.0 %, and a lower capacity
    assert theirs.capacity == pytest.approx(4.29, abs=0.05) and mine.capacity > theirs.capacity
    assert theirs.loss is not None and mine.loss is not None
    assert theirs.loss - mine.loss > 0.01


@pytest.mark.asyncio
async def test_the_efficiency_is_the_same_with_and_without_the_installed_sensor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = _document()
    adjusted = await replay_battery(document, monkeypatch)
    plain = await replay_battery(document, monkeypatch, installed=False)
    assert adjusted.bands == plain.bands  # the efficiency is not touched by a stack change
    assert adjusted.band_runs == plain.band_runs
    assert (adjusted.first_slot, adjusted.last_slot) == (plain.first_slot, plain.last_slot)


def test_no_slot_sees_the_dip_back_to_the_old_capacity() -> None:
    """The installed level is the one at the slot's start: the 56 seconds of 2.11 kWh in the
    middle of the window (and the ``unavailable`` flickers) never reach the machine as a
    stack change; only the real one, 2.11 to 6.33, does."""
    held = _document()["cache"]["capacity"][SENSOR]
    rows = [(datetime.fromisoformat(t), state) for t, state, *_ in held["events"]]
    rows.insert(0, (datetime.fromisoformat(held["lo"]), held["base"][0]))
    start = datetime.fromisoformat(held["lo"]).replace(second=0, microsecond=0)
    start -= timedelta(minutes=start.minute % 5)
    end = datetime.fromisoformat(held["obtained"])
    starts, moment = [], start
    while moment < end - timedelta(minutes=10):
        starts.append(moment)
        moment += timedelta(minutes=5)
    levels = _calculation.soc_steps_by_slot(rows, starts)
    seen = [levels[at][0] for at in starts]
    changes = [
        (before, after)
        for before, after in zip(
            [x for x in seen if x is not None], [x for x in seen if x is not None][1:], strict=False
        )
        if before != after
    ]
    assert changes == [(2.11, 6.33)]
    # and the raw history does hold a dip back to 2.11 after that, which no slot saw
    after_change = [
        state
        for moment, state in rows
        if moment > datetime.fromisoformat("2026-02-16T00:00:00+00:00")
    ]
    assert "2.11" in after_change
