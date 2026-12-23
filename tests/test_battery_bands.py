"""TASK-0024 — zero-mock tests of the battery efficiency machine (ADR-023 decision 6).

``calculation.py`` only (ADR-000 §6, no mocking): the episodes of each band of the state of
charge on hand-made timelines of the raw SoC sensor and of the charge and discharge counters
(with the numbers worked out in the comments), what a missing SoC or a gap does, the age of a
slot, the batch feed, the restore at every cut point of a series, the bands kept by a replay,
the global efficiency over the bands, and the raw states as the steps of each slot.
"""

from __future__ import annotations

import importlib.util
import json
import random
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

_calc_path = (
    Path(__file__).resolve().parent.parent / "custom_components" / "effy" / "calculation.py"
)
_spec = importlib.util.spec_from_file_location("effy_calculation_battery_bands", _calc_path)
assert _spec is not None and _spec.loader is not None
_calculation: Any = importlib.util.module_from_spec(_spec)
sys.modules["effy_calculation_battery_bands"] = _calculation
_spec.loader.exec_module(_calculation)

BatSlot = _calculation.BatSlot
BatteryState = _calculation.BatteryState
battery_step = _calculation.battery_step
battery_feed = _calculation.battery_feed
battery_restore_data = _calculation.battery_restore_data
battery_state_from_restore = _calculation.battery_state_from_restore
DecayedRatio = _calculation.DecayedRatio
EFF_VALIDATION_DELAY: timedelta = _calculation.EFF_VALIDATION_DELAY

UTC = timezone.utc
SLOT = timedelta(minutes=5)
T0 = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)
LATE = T0 + timedelta(days=900)  # "now" far enough that every slot has settled


@pytest.fixture
def ten_point_bands(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scenarios below are written for ten bands of 10 points: the logic does not depend on
    the width, so they run with that geometry whatever the module's own is."""
    monkeypatch.setattr(_calculation, "EFFICIENCY_BAND_WIDTH", 10.0)
    monkeypatch.setattr(_calculation, "EFFICIENCY_BAND_COUNT", 10)


NO_RUNS = tuple(_calculation.BandRun() for _ in range(10))


def when(i: int) -> datetime:
    return T0 + SLOT * i


def minute(m: float) -> datetime:
    return T0 + timedelta(minutes=m)


def bat(i: int, soc: float | None, **kw: Any) -> Any:
    return BatSlot(when(i), soc, **kw)


def series(socs: Sequence[float | None], start: int = 0) -> list[Any]:
    """Slots with only their mean SoC: enough for the slot bookkeeping, no episode opens."""
    return [bat(start + k, soc) for k, soc in enumerate(socs)]


def feed(slots: list[Any], state: Any = None, now: datetime = LATE) -> Any:
    return battery_feed(state if state is not None else BatteryState(), slots, now)


def step_by_step(slots: list[Any]) -> Any:
    state = BatteryState()
    for slot in slots:
        state = battery_step(state, slot)
    return state


def flow(
    timeline: Sequence[tuple[float, float | None]],
    slots: int,
    rates: dict[int, tuple[float, float]] | None = None,
    charge: float = 0.2,
    discharge: float = 0.18,
) -> list[Any]:
    """``slots`` slots of a battery whose raw state of charge is ``timeline`` (``(minute,
    points)`` from minute 0, ``None`` for an unavailable sensor) and whose counters tick every
    minute, half a minute in, by ``charge`` and ``discharge`` kWh (``rates`` has a slot's own
    pair): so ``m`` minutes of an episode count ``m`` times a rate, whatever the slots they run
    over. The slot's mean is its level at the start (50 when that is ``None``)."""
    result = []
    charged = discharged = 0.0
    for i in range(slots):
        start = 5.0 * i
        held = [v for m, v in timeline if m <= start]
        level = held[-1] if held else None
        steps = tuple((minute(m), v) for m, v in timeline if start < m < start + 5)
        c_rate, d_rate = (rates or {}).get(i, (charge, discharge))
        charge_events = tuple(
            (minute(start + k + 0.5), charged + c_rate * (k + 1)) for k in range(5)
        )
        discharge_events = tuple(
            (minute(start + k + 0.5), discharged + d_rate * (k + 1)) for k in range(5)
        )
        result.append(
            BatSlot(
                when(i),
                50.0 if level is None else level,
                soc_level=level,
                soc_events=steps,
                charge_level=charged,
                charge_events=charge_events,
                discharge_level=discharged,
                discharge_events=discharge_events,
            )
        )
        charged, discharged = charge_events[-1][1], discharge_events[-1][1]
    return result


# A walk of the state of charge up and down through the bands, one value per slot.
WALK = [20, 35, 55, 75, 90, 70, 50, 30, 15, 30, 50, 70, 90, 65, 45, 25, 10, 30, 55, 80, 60, 35]
WALK += [15, 40, 65, 85, 60, 30, 12, 10, 10, 20, 45, 80, 55, 25, 12, 30, 60, 88, 62, 33, 14, 40]


def walk(levels: Sequence[float] = WALK) -> list[Any]:
    """The sensor steps to each value of ``levels`` a different time into its slot."""
    timeline = [(0.0, float(levels[0]))]
    timeline += [
        (5.0 * i + (40 + 23 * (i % 10)) / 60, float(levels[i])) for i in range(1, len(levels))
    ]
    return [
        replace(slot, soc=float(levels[i])) for i, slot in enumerate(flow(timeline, len(levels)))
    ]


def episodes(state: Any, index: int) -> Any:
    """The episodes of band ``index`` that were counted, the kWh in and the kWh out of them."""
    band = state.bands[index]
    return band.episodes, band.counted_kwh, band.ratio.num


def dump(state: Any) -> Any:
    return json.loads(json.dumps(battery_restore_data(state)))


class TestThePureModule:
    def test_calculation_py_imports_no_home_assistant_module(self) -> None:
        source = _calc_path.read_text(encoding="utf-8")
        assert "homeassistant" not in source


@pytest.mark.usefixtures("ten_point_bands")
class TestTheSlots:
    def test_a_slot_at_or_before_the_last_processed_one_is_ignored(self) -> None:
        state = feed(series([50.0, 40.0, 30.0]))
        assert battery_step(state, bat(2, 99.0)) is state
        assert battery_step(state, bat(0, 99.0)) is state

    def test_a_slot_without_a_mean_is_taken_and_begins_the_episodes_again(self) -> None:
        before = feed(walk()[:12])
        assert any(run.open for run in before.band_runs)
        after = feed([bat(12, None)], before)
        assert after.last_slot == when(12)
        assert after.band_runs == NO_RUNS and after.band_soc is None
        assert after.bands == before.bands

    def test_a_missing_slot_is_a_gap_and_begins_the_episodes_again_too(self) -> None:
        slots = walk()
        before = feed(slots[:12])
        assert any(run.open for run in before.band_runs)
        after = battery_step(before, slots[13])  # slot 12 is missing
        assert after.last_slot == when(13)
        assert after.bands == before.bands
        # the episodes began again from the level the slot starts with
        alone = battery_step(BatteryState(), slots[13])
        assert after.band_runs == alone.band_runs and after.band_soc == alone.band_soc

    def test_the_slot_after_a_reset_starts_the_episodes_from_its_own_level(self) -> None:
        slots = flow([(0, 45), (7, 55), (17, 45), (27, 55)], 7)
        slots[3] = replace(slots[3], soc=None)  # minutes 15-20: the episode of band 5 is lost
        state = feed(slots)
        assert state.bands[5].episodes == 0
        # from minute 20 on the SoC is 45, below band 5's bar: it opens again at 27 and stays open
        assert state.band_runs[5].open and state.band_soc == 55.0


@pytest.mark.usefixtures("ten_point_bands")
class TestAge:
    def test_a_slot_enters_only_when_it_is_125_minutes_old(self) -> None:
        slots = walk()
        assert EFF_VALIDATION_DELAY == timedelta(minutes=125)
        newest = when(len(slots) - 1)
        late = feed(slots, now=newest + timedelta(minutes=125))
        early = feed(slots, now=newest + timedelta(minutes=124))
        assert late.last_slot == newest
        assert early.last_slot == when(len(slots) - 2)

    def test_a_too_young_slot_waits_and_enters_at_a_later_call(self) -> None:
        slots = walk()
        first = feed(slots, now=when(10) + timedelta(minutes=127))
        assert first.last_slot == when(10)
        assert feed(slots, first) == feed(slots)


@pytest.mark.usefixtures("ten_point_bands")
class TestTheFeed:
    def _world(self) -> list[Any]:
        slots = walk()
        slots[10] = replace(slots[10], soc=None)
        del slots[30]  # a gap
        return slots

    def test_slot_by_slot_equals_one_batch(self) -> None:
        slots = self._world()
        assert feed(slots) == step_by_step(slots)

    def test_a_replay_counts_nothing_twice(self) -> None:
        slots = self._world()
        once = feed(slots)
        assert feed(slots, once) == once
        assert feed(slots[: len(slots) // 2], once) == once

    def test_the_input_order_does_not_matter(self) -> None:
        slots = self._world()
        shuffled = list(slots)
        random.Random(4).shuffle(shuffled)
        assert feed(shuffled) == feed(slots)

    def test_the_states_are_values_the_input_is_never_changed(self) -> None:
        slots = self._world()
        before = feed(slots[:20])
        snapshot = battery_restore_data(before)
        feed(slots, before)
        assert battery_restore_data(before) == snapshot


class TestFirstSlot:
    """``first_slot`` is where the machine began; the attribute that shows what a replay covered."""

    def test_it_is_the_first_slot_the_machine_takes(self) -> None:
        assert feed(series([50.0], start=7)).first_slot == when(7)

    def test_a_first_slot_without_soc_is_still_the_first_slot(self) -> None:
        assert feed([bat(3, None), bat(4, 50.0)]).first_slot == when(3)

    def test_nothing_moves_it_afterwards(self) -> None:
        state = feed(series([50.0, 40.0, 30.0], start=2))
        assert state.first_slot == when(2)
        assert feed(series([50.0, 40.0], start=2) + series([30.0], start=50)).first_slot == when(2)
        assert feed([bat(2, 50.0), bat(3, None), bat(4, 50.0)]).first_slot == when(2)

    def test_a_slot_already_taken_or_older_does_not_set_it(self) -> None:
        state = feed(series([50.0], start=5))
        assert battery_step(state, bat(5, 50.0)) is state
        assert battery_step(state, bat(2, 50.0)).first_slot == when(5)

    def test_it_is_saved_and_restored(self) -> None:
        state = feed(series([50.0, 45.0, 40.0], start=4))
        data = dump(state)
        assert data["first_slot"] == when(4).isoformat()
        restored = battery_state_from_restore(data)
        assert restored is not None and restored.first_slot == when(4)

    def test_data_saved_before_the_field_existed_restores_without_it(self) -> None:
        data = dump(feed(series([50.0, 45.0], start=4)))
        del data["first_slot"]
        restored = battery_state_from_restore(data)
        assert restored is not None and restored.first_slot is None
        assert battery_step(restored, bat(9, 50.0)).first_slot == when(9)


@pytest.mark.usefixtures("ten_point_bands")
class TestEfficiencyPerBand:
    """The efficiency per 10-point band of the state of charge, from the episodes of each band."""

    def test_a_band_from_50_closes_its_episode_when_the_soc_falls_below_its_low_bar(self) -> None:
        state = feed(flow([(0, 45), (7, 52), (17, 48)], 4))
        # the episode of band 5 is minutes 7 to 17: 10 minutes of 0.2 in and 0.18 out
        assert episodes(state, 5) == (1, pytest.approx(2.0), pytest.approx(1.8))
        assert state.bands[5].value == pytest.approx(0.9)
        assert state.band_runs[5] == _calculation.BandRun(armed=True)
        # the bands above lost nothing: no episode opened; band 4 opened when the SoC fell to 48
        assert [state.bands[i].episodes for i in (0, 1, 2, 3, 4, 6, 7, 8, 9)] == [0] * 9
        assert state.band_runs[4].open and state.band_runs[4].kwh_in == pytest.approx(0.6)
        assert state.band_soc == 48.0

    def test_a_band_below_50_closes_its_episode_when_the_soc_rises_to_its_upper_bar(self) -> None:
        state = feed(flow([(0, 55), (3, 45), (13, 55)], 4))
        assert episodes(state, 4) == (1, pytest.approx(2.0), pytest.approx(1.8))
        assert [state.bands[i].episodes for i in (0, 1, 2, 3, 5, 6, 7, 8, 9)] == [0] * 9

    def test_the_two_bands_at_50_are_a_low_and_a_high_band(self) -> None:
        state = feed(flow([(0, 45), (7, 52), (17, 48), (27, 52)], 6))
        # band 5 (high): minutes 7 to 17, band 4 (low): minutes 17 to 27
        assert episodes(state, 5) == (1, pytest.approx(2.0), pytest.approx(1.8))
        assert episodes(state, 4) == (1, pytest.approx(2.0), pytest.approx(1.8))

    def test_a_band_whose_soc_was_never_beyond_its_bar_does_not_measure_the_first_episode(
        self,
    ) -> None:
        # the SoC is in band 5 from the start: the way up is not seen, so it is not an episode
        state = feed(flow([(0, 55), (12, 45), (22, 55), (32, 45)], 7))
        assert episodes(state, 5) == (1, pytest.approx(2.0), pytest.approx(1.8))

    def test_an_excursion_beyond_the_other_bar_keeps_the_episode_open_and_counts_nothing(
        self,
    ) -> None:
        state = feed(flow([(0, 45), (7, 55), (12, 65), (22, 55), (32, 45)], 7))
        # band 5 counts minutes 7-12 and 22-32, band 6 minutes 12-22
        assert episodes(state, 5) == (1, pytest.approx(3.0), pytest.approx(2.7))
        assert episodes(state, 6) == (1, pytest.approx(2.0), pytest.approx(1.8))

    def test_the_energy_is_counted_piece_by_piece_over_the_slots_an_episode_runs_through(
        self,
    ) -> None:
        rates = {1: (0.2, 0.1), 2: (0.4, 0.3), 3: (1.0, 0.5)}
        state = feed(flow([(0, 45), (7, 55), (17, 45)], 5, rates))
        # minutes 7-10 in slot 1, all of slot 2, minutes 15-17 in slot 3
        assert episodes(state, 5) == (
            1,
            pytest.approx(3 * 0.2 + 5 * 0.4 + 2 * 1.0),
            pytest.approx(3 * 0.1 + 5 * 0.3 + 2 * 0.5),
        )

    def test_an_episode_without_energy_in_is_not_counted_but_one_without_energy_out_is(
        self,
    ) -> None:
        timeline = [(0, 45), (7, 55), (17, 45)]
        assert feed(flow(timeline, 5, charge=0.0)).bands[5].episodes == 0
        state = feed(flow(timeline, 5, discharge=0.0))
        assert episodes(state, 5) == (1, pytest.approx(2.0), 0.0)
        assert state.bands[5].value == 0.0

    def test_a_closed_episode_fades_the_band_by_its_energy_in(self) -> None:
        rates = {5: (0.2, 0.1), 6: (0.2, 0.1)}
        state = feed(flow([(0, 45), (7, 55), (17, 45), (27, 55), (32, 45)], 7, rates))
        fade = _calculation.EFF_DECAY_PER_KWH**1.0
        assert state.bands[5].episodes == 2
        assert state.bands[5].counted_kwh == pytest.approx(3.0)
        assert state.bands[5].ratio.num == pytest.approx(fade * 1.8 + 0.5)
        assert state.bands[5].ratio.den == pytest.approx(fade * 2.0 + 1.0)

    @staticmethod
    def taint(slots: list[Any], kind: str, counter: str) -> list[Any]:
        """Slot 3 (minutes 15-20, inside the first episode) with a defect in ``counter``."""
        slot = slots[3]
        level, events = getattr(slot, f"{counter}_level"), getattr(slot, f"{counter}_events")
        table: dict[str, dict[str, Any]] = {
            "outage": {f"{counter}_events": ((minute(16.2), None), (minute(18.7), events[3][1]))},
            "reset": {f"{counter}_events": tuple((t, level - 1.0) for t, _v in events)},
            "no data": {f"{counter}_level": None, f"{counter}_events": ()},
        }
        return [*slots[:3], replace(slot, **table[kind]), *slots[4:]]

    @pytest.mark.parametrize("counter", ["charge", "discharge"])
    @pytest.mark.parametrize("kind", ["outage", "reset", "no data"])
    def test_an_episode_whose_energy_cannot_be_told_is_not_counted_and_the_next_one_is(
        self, counter: str, kind: str
    ) -> None:
        timeline = [(0, 45), (7, 55), (27, 45), (37, 55), (57, 45)]
        state = feed(self.taint(flow(timeline, 13), kind, counter))
        # the first episode (minutes 7-27) is left out, the second (37-57) is counted
        assert episodes(state, 5) == (1, pytest.approx(4.0), pytest.approx(3.6))
        assert state.band_runs[5] == _calculation.BandRun(armed=True)

    def test_an_outage_of_a_counter_that_begins_as_the_episode_closes_does_not_taint_it(
        self,
    ) -> None:
        slots = flow([(0, 45), (7, 55), (17, 45)], 5)
        slots[3] = replace(
            slots[3], charge_events=(*slots[3].charge_events[:2], (minute(17), None))
        )
        slots[4] = replace(slots[4], charge_level=None, charge_events=())
        state = feed(slots)
        assert episodes(state, 5) == (1, pytest.approx(2.0), pytest.approx(1.8))
        # ... but the episode that opens right then (band 4) has no energy to count from
        assert state.band_runs[4].open and state.band_runs[4].tainted

    @pytest.mark.parametrize("reset", ["unavailable", "gap", "no mean"])
    def test_a_missing_soc_resets_every_episode_and_keeps_what_was_measured(
        self, reset: str
    ) -> None:
        timeline: list[tuple[float, float | None]] = [(0, 45), (7, 55), (17, 45), (27, 55)]
        timeline.append((57, 45))
        if reset == "unavailable":
            timeline[4:4] = [(37, None), (38, 55)]
        slots = flow(timeline, 13)
        if reset == "gap":
            del slots[7]
        elif reset == "no mean":
            slots[7] = replace(slots[7], soc=None)
        state = feed(slots)
        # the episode of minutes 27-57 was open when the SoC was lost: it is never counted
        assert episodes(state, 5) == (1, pytest.approx(2.0), pytest.approx(1.8))
        if reset == "no mean":
            assert feed(slots[:8]).band_runs == NO_RUNS and feed(slots[:8]).band_soc is None

    @pytest.mark.parametrize(
        ("level", "counted"), [(40.0, 3.0), (65.0, 0.0)], ids=["below the bar", "above the bar"]
    )
    def test_a_level_that_is_not_the_last_one_seen_begins_the_episodes_again(
        self, level: float, counted: float
    ) -> None:
        slots = flow([(0, 45), (7, 55), (12, 52), (27, 45)], 7)
        assert episodes(feed(slots), 5)[1] == pytest.approx(4.0)  # without the jump of the level
        slots[2] = replace(slots[2], soc_level=level)
        # the level has been 40 (65) since the slot began; at minute 12 it is 52, so the
        # episode of band 5 opens only if 40 was beyond its bar, from minute 12 to 27: 3 kWh
        assert episodes(feed(slots), 5)[1] == pytest.approx(counted)

    def test_a_step_over_several_bars_applies_every_transition(self) -> None:
        # 41 -> 2 -> 5 -> 42 within a second (the SoC sensor glitches this way)
        timeline = [(0, 55), (7, 41), (12.0, 2), (12.01, 5), (12.02, 42), (22, 55)]
        state = feed(flow(timeline, 5))
        # the episodes of the bands 0-3 opened and closed without energy: none counted
        assert [state.bands[i].episodes for i in range(4)] == [0, 0, 0, 0]
        assert all(run.armed and not run.open for run in state.band_runs[:4])
        # band 4 stayed open: minutes 7-12 and 12.02-22
        assert episodes(state, 4) == (1, pytest.approx(3.0), pytest.approx(2.7))

    def test_a_rise_over_several_bars_opens_every_band_it_passes(self) -> None:
        slots = flow([(0, 45), (7, 95), (17, 45)], 5)
        up = feed(slots[:2])  # minutes 0-10
        assert [run.open for run in up.band_runs] == [False] * 5 + [True] * 5
        state = feed(slots)
        assert [state.bands[i].episodes for i in range(10)] == [0] * 9 + [1]
        assert episodes(state, 9) == (1, pytest.approx(2.0), pytest.approx(1.8))

    def test_two_steps_at_the_same_time_leave_no_piece_between_them(self) -> None:
        slots = flow([(0, 45), (7, 55)], 2)
        slots[1] = replace(slots[1], soc_events=((minute(7), 55.0), (minute(7), 45.0)))
        state = feed(slots)
        assert state.bands[5].episodes == 0 and state.band_runs[5].armed
        assert not state.band_runs[5].open

    def test_a_walk_through_the_bands_counts_episodes(self) -> None:
        state = feed(walk())
        assert sum(b.episodes for b in state.bands) > 5

    def test_it_is_saved_restored_and_continues_like_the_live_state(self) -> None:
        slots = walk()
        whole = feed(slots)
        open_cuts = 0
        for cut in range(1, len(slots)):
            half = feed(slots[:cut])
            open_cuts += any(run.open for run in half.band_runs)
            restored = battery_state_from_restore(dump(half))
            assert restored == half, cut
            assert feed(slots[cut:], restored) == whole, cut
        assert open_cuts > 5  # the cuts include the middle of episodes

    def test_the_saved_state_has_the_estimates_and_the_episodes(self) -> None:
        data = dump(feed(walk()[:12]))
        assert set(data) == {
            "last_slot",
            "first_slot",
            "bands",
            "band_runs",
            "band_soc",
            "capacity",
            "rises",
            "falls",
            "installed",
            "installed_entity",
        }
        assert set(data["bands"][5]) == {"num", "den", "counted_kwh", "episodes"}
        assert len(data["band_runs"]) == 10 and isinstance(data["band_soc"], float)
        assert set(data["band_runs"][0]) == {"armed", "open", "kwh_in", "kwh_out", "tainted"}

    def test_a_dump_of_the_earlier_method_is_read_for_the_slots_and_the_bands(self) -> None:
        state = feed(walk())
        data = dump(state)
        data.update(
            hysteresis=30.0,
            estimate={"num": 1.0, "den": 2.0, "counted_kwh": 2.0, "counted_spans": 3},
            span={"start": "x"},
            peak=80.0,
            low=10.0,
            band=20.0,
            records=[{"soc": 12.0}],
            dropped_spans=2,
            last_drop="missing_energy",
            band_open={"start": "x"},
        )
        assert battery_state_from_restore(data) == state

    def test_data_saved_before_the_episodes_existed_restores_with_what_it_has(self) -> None:
        state = feed(walk())
        data = dump(state)
        del data["band_runs"], data["band_soc"]
        data["band_open"] = {"start": "x"}  # the interval of the earlier method: ignored
        for band in data["bands"]:
            del band["episodes"]
        restored = battery_state_from_restore(data)
        assert restored is not None
        assert restored.band_runs == NO_RUNS and restored.band_soc is None
        assert [b.ratio for b in restored.bands] == [b.ratio for b in state.bands]
        assert [b.episodes for b in restored.bands] == [0] * 10
        data = dump(state)
        del data["bands"]
        restored = battery_state_from_restore(data)
        assert restored is not None and restored.bands == BatteryState().bands
        assert restored.band_runs == state.band_runs

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda d: d.pop("band_runs"),
            lambda d: d.update(band_runs=None),
            lambda d: d.update(band_runs=d["band_runs"][:9]),
            lambda d: d.update(band_runs=[*d["band_runs"], d["band_runs"][0]]),
            lambda d: d["band_runs"].__setitem__(3, "broken"),
            lambda d: d["band_runs"][3].update(open=1),
            lambda d: d["band_runs"][3].update(armed=None),
            lambda d: d["band_runs"][3].update(tainted="no"),
            lambda d: d["band_runs"][3].update(kwh_in=-1.0),
            lambda d: d["band_runs"][3].update(kwh_out=float("nan")),
            lambda d: d["band_runs"][3].update(kwh_in=True),
            lambda d: d["band_runs"][3].pop("kwh_out"),
            lambda d: d.pop("band_soc"),
            lambda d: d.update(band_soc=None),
            lambda d: d.update(band_soc="high"),
            lambda d: d.update(band_soc=float("inf")),
        ],
    )
    def test_episodes_that_are_unusable_in_the_saved_data_start_again_and_the_rest_is_kept(
        self, mutate: Callable[[dict[str, Any]], Any]
    ) -> None:
        state = feed(walk()[:12])
        assert any(run.open for run in state.band_runs)
        data = dump(state)
        mutate(data)
        restored = battery_state_from_restore(data)
        assert restored is not None
        assert restored.band_runs == NO_RUNS and restored.band_soc is None
        assert restored.bands == state.bands and restored.last_slot == state.last_slot

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda d: d.update(bands=None),
            lambda d: d.update(bands=d["bands"][:9]),
        ],
    )
    def test_bands_that_are_unusable_as_a_whole_in_the_saved_data_start_empty(
        self, mutate: Callable[[dict[str, Any]], Any]
    ) -> None:
        state = feed(walk())
        assert state.bands != BatteryState().bands
        data = dump(state)
        mutate(data)
        restored = battery_state_from_restore(data)
        assert restored is not None and restored.bands == BatteryState().bands

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda d: d["bands"].__setitem__(4, "broken"),
            lambda d: d["bands"][4].update(num=None),
            lambda d: d["bands"][4].update(episodes=-1),
            lambda d: d["bands"][4].update(episodes=1.5),
            lambda d: d["bands"][4].update(episodes=True),
            lambda d: d["bands"][4].update(episodes="2"),
        ],
    )
    def test_a_band_that_is_unusable_in_the_saved_data_starts_empty(
        self, mutate: Callable[[dict[str, Any]], Any]
    ) -> None:
        state = feed(flow([(0, 45), (7, 55), (17, 45), (27, 55)], 7))
        assert state.bands[5].episodes == 1 and state.bands[4].episodes == 1
        data = dump(state)
        mutate(data)
        restored = battery_state_from_restore(data)
        assert restored is not None
        assert restored.bands[4] == _calculation.BandEstimate()
        assert restored.bands[5] == state.bands[5]

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda d: d.clear(),
            lambda d: d.update(last_slot=None),
            lambda d: d.update(last_slot="nonsense"),
            lambda d: d.update(last_slot="2026-03-01T00:00:00"),
        ],
    )
    def test_data_without_a_usable_last_slot_is_refused(
        self, mutate: Callable[[dict[str, Any]], Any]
    ) -> None:
        data = dump(feed(walk()[:12]))
        mutate(data)
        assert battery_state_from_restore(data) is None

    def test_a_state_that_has_processed_nothing_has_nothing_to_continue_from(self) -> None:
        assert battery_state_from_restore(dump(BatteryState())) is None  # a start is the same

    def test_a_replay_keeps_the_bands_it_measured_nothing_in(self) -> None:
        old = feed(flow([(0, 45), (7, 55), (17, 45)], 5))
        rebuilt = feed(flow([(0, 35), (7, 25), (17, 35)], 5))
        kept = _calculation.battery_keep_estimate(rebuilt, old)
        assert [i for i, b in enumerate(kept.bands) if b.value is not None] == [2, 5]
        assert kept.bands[5] == old.bands[5] and kept.bands[2] == rebuilt.bands[2]

    def test_a_replay_without_earlier_bands_is_kept_as_it_is(self) -> None:
        rebuilt = feed(flow([(0, 35), (7, 25), (17, 35)], 5))
        assert _calculation.battery_keep_estimate(rebuilt, None) is rebuilt


class TestBandEfficiency:
    """The global efficiency over the bands inside the BMS's SoC range."""

    @staticmethod
    def bands() -> list[Any]:
        bands = [_calculation.BandEstimate()] * _calculation.EFFICIENCY_BAND_COUNT
        for index, (out, inp) in {0: (5.0, 10.0), 4: (8.0, 10.0), 19: (9.0, 10.0)}.items():
            bands[index] = _calculation.BandEstimate(ratio=DecayedRatio(out, inp), episodes=1)
        return bands

    def test_no_limit_counts_every_band(self) -> None:
        assert _calculation.band_efficiency(self.bands()) == pytest.approx(22 / 30)

    def test_only_bands_wholly_inside_the_range_count(self) -> None:
        # 0-5 lies below the minimum of 5 and 95-100 is cut by a maximum of 99
        assert _calculation.band_efficiency(self.bands(), 5.0, 99.0) == pytest.approx(0.8)
        assert _calculation.band_efficiency(self.bands(), 2.5, None) == pytest.approx(17 / 20)

    def test_the_last_band_counts_up_to_100(self) -> None:
        assert _calculation.band_efficiency(self.bands(), 90.0, 100.0) == pytest.approx(0.9)

    def test_no_measurement_in_range_is_none(self) -> None:
        assert _calculation.band_efficiency(self.bands(), 30.0, 80.0) is None


class TestSocStepsBySlot:
    """The raw states of the SoC sensor as the steps each slot gets."""

    @staticmethod
    def steps(rows: list[tuple[int, float, str]], slots: list[int]) -> dict[int, Any]:
        raw = [(when(i) + timedelta(minutes=m), state) for i, m, state in rows]
        result = _calculation.soc_steps_by_slot(raw, [when(i) for i in slots])
        return {i: result[when(i)] for i in slots}

    def test_each_slot_gets_its_level_and_the_changes_inside_it(self) -> None:
        got = self.steps([(0, 0, "50"), (1, 2, "51"), (1, 4, "52"), (3, 1, "53")], [0, 1, 2, 3])
        assert got[0] == (50.0, ())
        assert got[1] == (
            50.0,
            ((when(1) + timedelta(minutes=2), 51.0), (when(1) + timedelta(minutes=4), 52.0)),
        )
        assert got[2] == (52.0, ())
        assert got[3] == (52.0, ((when(3) + timedelta(minutes=1), 53.0),))

    def test_a_state_that_repeats_the_level_is_no_change(self) -> None:
        got = self.steps([(0, 0, "50"), (0, 1, "50"), (0, 2, "50.0")], [0])
        assert got[0] == (50.0, ())

    def test_a_state_that_is_not_a_number_is_none_and_a_level_before_the_first_state_too(
        self,
    ) -> None:
        got = self.steps(
            [(1, 0, "50"), (1, 1, "unavailable"), (1, 2, "nan"), (2, 0, "unknown")], [0, 1, 2]
        )
        assert got[0] == (None, ())
        assert got[1] == (50.0, ((when(1) + timedelta(minutes=1), None),))
        assert got[2] == (None, ())

    def test_a_state_at_the_start_of_a_slot_is_its_level_not_a_change(self) -> None:
        got = self.steps([(0, 0, "50"), (1, 0, "51")], [0, 1])
        assert got[0] == (50.0, ())
        assert got[1] == (51.0, ())

    def test_an_outage_of_up_to_five_minutes_is_dropped_and_the_level_holds(self) -> None:
        # unavailable from minute 1 to minute 4 of slot 0: the number after it is the first change
        got = self.steps([(0, 0, "50"), (0, 1, "unavailable"), (0, 4, "51")], [0])
        assert got[0] == (50.0, ((when(0) + timedelta(minutes=4), 51.0),))
        # the same level again after it is no change at all
        assert self.steps([(0, 0, "50"), (0, 1, "unavailable"), (1, 1, "50")], [0, 1]) == {
            0: (50.0, ()),
            1: (50.0, ()),
        }

    @pytest.mark.parametrize(
        ("number_after", "bridged"),
        [(1, True), (2, False)],
        ids=["five minutes", "six minutes"],
    )
    def test_an_outage_is_bridged_up_to_exactly_five_minutes(
        self, number_after: int, bridged: bool
    ) -> None:
        # unavailable at minute 1 of slot 0, a number at minute 1 (5 min) or 2 (6 min) of slot 1
        got = self.steps([(0, 0, "50"), (0, 1, "unavailable"), (1, number_after, "51")], [0, 1])
        gone = ((when(0) + timedelta(minutes=1), None),)
        assert got[0] == (50.0, () if bridged else gone)
        assert got[1] == (
            50.0 if bridged else None,
            ((when(1) + timedelta(minutes=number_after), 51.0),),
        )

    def test_a_run_of_states_that_are_not_numbers_is_one_outage_from_its_first_state(self) -> None:
        # 4 minutes from the first state to the number: bridged, though it has three states
        run = [(0, 1, "unavailable"), (0, 2, "unknown"), (0, 3, "nan")]
        got = self.steps([(0, 0, "50"), *run, (0, 5 - 1, "51")], [0])
        assert got[0] == (50.0, ((when(0) + timedelta(minutes=4), 51.0),))
        # states that are short apart but run on for 7 minutes are not
        long = self.steps(
            [(0, 0, "50"), (0, 1, "unavailable"), (0, 4, "unknown"), (1, 3, "51")], [0, 1]
        )
        assert long[0] == (50.0, ((when(0) + timedelta(minutes=1), None),))
        assert long[1] == (None, ((when(1) + timedelta(minutes=3), 51.0),))

    def test_an_outage_that_is_still_open_at_the_end_of_the_states_stays(self) -> None:
        got = self.steps([(0, 0, "50"), (0, 4, "unavailable")], [0])
        assert got[0] == (50.0, ((when(0) + timedelta(minutes=4), None),))

    def test_an_outage_with_no_number_before_it_stays(self) -> None:
        got = self.steps([(0, 0, "unavailable"), (0, 2, "50")], [0])
        assert got[0] == (None, ((when(0) + timedelta(minutes=2), 50.0),))


class TestCounterStepsBySlot:
    """The raw states of a cumulative counter as the steps each slot gets, in kWh."""

    @staticmethod
    def steps(rows: list[tuple[int, str]], unit: str) -> Any:
        raw = [(when(0) + timedelta(minutes=m), state) for m, state in rows]
        return _calculation.counter_steps_by_slot(raw, [when(0)], unit)[when(0)]

    def test_a_counter_in_kwh_is_read_as_it_is(self) -> None:
        level, events = self.steps([(0, "1.5"), (2, "1.75")], "kWh")
        assert level == 1.5 and events == ((when(0) + timedelta(minutes=2), 1.75),)

    @pytest.mark.parametrize("unit", ["Wh", "", "J"])
    def test_any_other_counter_is_read_as_wh(self, unit: str) -> None:
        level, events = self.steps([(0, "1500"), (2, "1750")], unit)
        assert level == 1.5 and events == ((when(0) + timedelta(minutes=2), 1.75),)

    def test_a_short_outage_of_a_counter_is_bridged_and_a_long_one_is_not(self) -> None:
        short = self.steps([(0, "1.0"), (1, "unavailable"), (3, "1.1")], "kWh")
        assert short == (1.0, ((when(0) + timedelta(minutes=3), 1.1),))
        long = self.steps([(0, "1.0"), (1, "unavailable"), (4, "unknown")], "kWh")
        assert long == (1.0, ((when(0) + timedelta(minutes=1), None),))
