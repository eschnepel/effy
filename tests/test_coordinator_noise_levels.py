"""TASK-0054 — the coordinator learns and keeps the noise levels (ADR-030 decisions 2 and 3).

The real ``coordinator.py`` against the fake history of ``test_coordinator_slot``: its fake
``async_learn_noise_levels`` returns the levels a test sets. What is tested: the daily refit
while the switch is off and the window is not full, its stop once the window is full, the
freeze with the switch on, the restore of the levels and the date after a restart, and that the
refit writes nothing but the entry's data.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest

from tests.harness.coordinator_slot import (
    EffyCoordinator,
    _calc_mod,
    _FakeEntry,
    _FakeHass,
    _lock_probe,
    _noise_calls,
    _noise_raise_next,
    _noise_return,
    _noise_seen,
    _storage_events,
    _storage_seen,
    fresh_slot_job,  # noqa: F401
)

UTC = timezone.utc
PV_A, PV_B = "sensor.pv_a", "sensor.pv_b"
NOW = datetime(2026, 12, 16, 12, 0, 30, tzinfo=UTC)
NoiseLevels = _calc_mod.NoiseLevels
KEY = "noise_levels"
STORED = {
    "discovered": "2026-12-15",
    "complete": False,
    "levels": {PV_A: {"gate": 17.0, "offset": 12.5}, PV_B: {"gate": 10.0, "offset": 7.8}},
}
LEVELS = {PV_A: NoiseLevels(17.0, 12.5), PV_B: NoiseLevels(10.0, 7.8)}

pytestmark = pytest.mark.usefixtures("fresh_slot_job")


def _coordinator(
    data: dict[str, Any] | None = None, *, switch: bool = False, pv: list[str] | None = None
) -> EffyCoordinator:
    entry = _FakeEntry([PV_A, PV_B] if pv is None else pv, ["sensor.export"])
    entry.options["pv_noise_deduction"] = switch
    entry.data = dict(data or {})
    coord = EffyCoordinator(_FakeHass(), entry)
    _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
    return coord


def _stored(coord: EffyCoordinator) -> Any:
    return coord._entry.data.get(KEY)


async def _job(coord: EffyCoordinator, now: datetime = NOW) -> None:
    async with coord._recorder_job_lock():
        await coord.noise.update_levels(now)


class TestDailyRefit:
    async def test_the_first_job_learns_the_levels_and_keeps_them_with_the_date(self) -> None:
        coord = _coordinator()
        _noise_return[0] = ({PV_A: NoiseLevels(17.0, 12.5), PV_B: NoiseLevels(10.0, 7.8)}, False)
        await _job(coord)
        assert coord.noise_levels == LEVELS
        assert coord.noise_discovered == date(2026, 12, 16)
        assert _stored(coord) == {**STORED, "discovered": "2026-12-16"}
        [(options, now, reference, lock_held)] = _noise_calls
        assert (options, now, reference, lock_held) == (coord._entry.options, NOW, None, True)

    async def test_the_cached_burst_slots_of_the_standby_machine_are_handed_on(self) -> None:
        coord = _coordinator()
        coord.roles.bms_input_ids = ["sensor.discharge"]
        burst = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
        coord.estimates.preset(
            standby=_calc_mod.DrainState(estimate=12.5, bursts=((burst, burst),))
        )
        await _job(coord)
        assert _noise_calls[0][2] == frozenset({burst})

    async def test_once_a_day(self) -> None:
        coord = _coordinator()
        await _job(coord)
        await _job(coord, NOW + timedelta(hours=9))  # the same local day
        assert len(_noise_calls) == 1
        await _job(coord, NOW + timedelta(days=1))
        assert len(_noise_calls) == 2

    async def test_the_day_is_the_local_one(self) -> None:
        coord = _coordinator()
        await _job(coord, datetime(2026, 12, 16, 22, 30, tzinfo=UTC))  # 23:30 in Berlin
        await _job(coord, datetime(2026, 12, 16, 23, 30, tzinfo=UTC))  # 00:30 the next day
        assert len(_noise_calls) == 2

    async def test_an_input_with_no_silent_reading_has_no_levels_yet(self) -> None:
        coord = _coordinator()
        _noise_return[0] = ({PV_A: NoiseLevels(17.0, 12.5), PV_B: None}, False)
        await _job(coord)
        assert coord.noise_levels == {PV_A: NoiseLevels(17.0, 12.5)}
        assert set(_stored(coord)["levels"]) == {PV_A}

    async def test_the_refit_replaces_the_levels_and_writes_only_the_entry_data(self) -> None:
        coord = _coordinator({"formula_signature": {"x": 1}, KEY: STORED})
        _noise_return[0] = ({PV_A: NoiseLevels(16.0, 11.0), PV_B: NoiseLevels(10.0, 7.8)}, False)
        await _job(coord)
        assert coord.noise_levels[PV_A] == NoiseLevels(16.0, 11.0)
        [update] = coord._hass.config_entries.updates
        assert update["options"] is None
        assert update["data"]["formula_signature"] == {"x": 1}
        assert update["data"][KEY]["levels"][PV_A] == {"gate": 16.0, "offset": 11.0}

    async def test_a_failing_refit_keeps_what_there_is_and_tries_again_at_the_next_job(
        self,
    ) -> None:
        coord = _coordinator({KEY: STORED})
        _noise_raise_next[0] = True
        await _job(coord)
        assert coord.noise_levels == LEVELS
        assert _stored(coord) == STORED
        assert coord._hass.config_entries.updates == []
        await _job(coord)
        assert len(_noise_calls) == 2
        assert coord.noise_discovered == date(2026, 12, 16)

    async def test_a_failing_store_does_not_fail_the_job(self) -> None:
        coord = _coordinator()
        coord._hass.config_entries.fail = True
        await _job(coord)
        assert len(_noise_calls) == 1

    async def test_without_a_pv_input_nothing_is_read(self) -> None:
        coord = _coordinator(pv=[])
        await _job(coord)
        assert _noise_calls == []


class TestFullWindowAndFreeze:
    async def test_a_full_window_stops_the_daily_refit_and_the_levels_stay(self) -> None:
        coord = _coordinator()
        _noise_return[0] = (dict(LEVELS), True)
        await _job(coord)
        assert _stored(coord)["complete"] is True
        for day in range(1, 4):
            await _job(coord, NOW + timedelta(days=day))
        assert len(_noise_calls) == 1
        assert coord.noise_levels == LEVELS

    async def test_a_partial_window_is_refitted_every_day(self) -> None:
        coord = _coordinator()
        for day in range(3):
            await _job(coord, NOW + timedelta(days=day))
        assert len(_noise_calls) == 3

    async def test_with_the_switch_on_the_levels_freeze_at_any_fill_level(self) -> None:
        coord = _coordinator({KEY: STORED}, switch=True)  # a partial window
        for day in range(3):
            await _job(coord, NOW + timedelta(days=day))
        assert _noise_calls == []
        assert coord.noise_levels == LEVELS
        assert coord._hass.config_entries.updates == []

    async def test_with_the_switch_on_and_no_levels_they_are_learned_once(self) -> None:
        coord = _coordinator(switch=True)  # a fresh install with the switch set up as on
        _noise_return[0] = (dict(LEVELS), False)
        await _job(coord)
        assert coord.noise_levels == LEVELS
        assert coord.noise_discovered == date(2026, 12, 16)
        for day in range(1, 3):
            await _job(coord, NOW + timedelta(days=day))
        assert len(_noise_calls) == 1

    @pytest.mark.parametrize(("switch", "complete"), [(True, False), (False, True)])
    async def test_a_new_input_is_learned_and_the_frozen_levels_stay(
        self, switch: bool, complete: bool
    ) -> None:
        held = {PV_A: {"gate": 17.0, "offset": 12.5}}
        coord = _coordinator({KEY: {**STORED, "complete": complete, "levels": held}}, switch=switch)
        _noise_return[0] = ({PV_A: NoiseLevels(1.0, 0.5), PV_B: None}, not complete)
        await _job(coord)  # nothing to read for the new input yet
        assert coord.noise_levels == {PV_A: LEVELS[PV_A]}
        assert coord.noise_discovered == date(2026, 12, 16)
        await _job(coord, NOW + timedelta(hours=1))
        assert len(_noise_calls) == 1
        _noise_return[0] = ({PV_A: NoiseLevels(1.0, 0.5), PV_B: LEVELS[PV_B]}, not complete)
        await _job(coord, NOW + timedelta(days=1))
        assert coord.noise_levels == LEVELS
        assert _stored(coord)["complete"] is complete

    async def test_the_switch_turned_on_between_two_days_freezes_the_levels_of_the_first(
        self,
    ) -> None:
        coord = _coordinator()
        _noise_return[0] = (dict(LEVELS), False)
        await _job(coord)
        coord._entry.options["pv_noise_deduction"] = True
        _noise_return[0] = ({PV_A: NoiseLevels(1.0, 0.5), PV_B: None}, False)
        await _job(coord, NOW + timedelta(days=1))
        assert len(_noise_calls) == 1
        assert coord.noise_levels == LEVELS

    async def test_the_recalculation_learns_whatever_the_switch_says(self) -> None:
        coord = _coordinator({KEY: {**STORED, "complete": True}}, switch=True)
        _noise_return[0] = ({PV_A: NoiseLevels(16.0, 11.0), PV_B: None}, True)
        assert await coord.async_learn_noise_levels(NOW) is True
        assert coord.noise_levels == {PV_A: NoiseLevels(16.0, 11.0)}
        assert _stored(coord)["discovered"] == "2026-12-16"


class TestRestore:
    def test_the_levels_and_the_date_are_restored_per_entry(self) -> None:
        coord = _coordinator({KEY: STORED})
        assert coord.noise_levels == LEVELS
        assert coord.noise_discovered == date(2026, 12, 15)

    def test_an_entry_without_levels_has_none(self) -> None:
        coord = _coordinator()
        assert coord.noise_levels == {} and coord.noise_discovered is None

    def test_an_input_that_is_no_pv_input_any_more_is_left_out(self) -> None:
        assert _coordinator({KEY: STORED}, pv=[PV_B]).noise_levels == {PV_B: LEVELS[PV_B]}

    async def test_the_daily_refit_resumes_at_once_after_a_restart(self) -> None:
        first = _coordinator()
        await _job(first)
        restarted = _coordinator({KEY: _stored(first)})
        await _job(restarted, NOW + timedelta(minutes=10))  # the same day: nothing to do
        assert len(_noise_calls) == 1
        again = _coordinator({KEY: {**_stored(first), "discovered": "2026-12-15"}})
        await _job(again, NOW)  # the stored date is yesterday: no waiting for a day
        assert len(_noise_calls) == 2

    async def test_a_full_window_stays_full_after_a_restart(self) -> None:
        coord = _coordinator({KEY: {**STORED, "complete": True}})
        await _job(coord)
        assert _noise_calls == [] and coord.noise_levels == LEVELS

    async def test_the_slot_job_runs_the_refit_under_the_lock_before_the_closing_step(self) -> None:
        coord = _coordinator()
        await coord._async_recalculate_recent_and_report()
        [(_options, _now, _reference, lock_held)] = _noise_calls
        assert lock_held is True


class TestTheRecalculationsAreGivenTheLevels:
    """ADR-030 decision 8: the waterfall of the slot job and of the button deducts internally
    with the levels the coordinator holds (the history module decides by the switch)."""

    async def test_the_slot_job_passes_the_kept_levels_and_the_button_the_relearned_ones(
        self,
    ) -> None:
        coord = _coordinator({KEY: STORED}, switch=True)
        await coord._async_recalculate_recent_and_report()
        relearned = {PV_A: NoiseLevels(16.0, 11.0), PV_B: NoiseLevels(10.0, 7.8)}
        _noise_return[0] = (relearned, False)  # the button learns before its run (TASK-0059)
        await coord.async_recalculate_history_and_report()
        assert _noise_seen == [("recent", LEVELS), ("history", relearned)]

    async def test_an_entry_without_levels_passes_none_to_deduct(self) -> None:
        coord = _coordinator(switch=True)
        await coord._async_recalculate_recent_and_report()
        assert _noise_seen == [("recent", {})]


class TestTheMachinesAreGivenTheLevels:
    """ADR-030 decision 10 (TASK-0058): the standby and the efficiency machine read a PV
    input's noise-deducted value, so the slot job feeds them and the button's rebuilds replay
    them with the levels the coordinator holds (the history module decides by the switch)."""

    def _machines(self, data: dict[str, Any] | None) -> EffyCoordinator:
        entry = _FakeEntry([PV_A, PV_B], ["sensor.charge"], ["sensor.grid_in"])
        entry.options["pv_noise_deduction"] = True
        entry.data = dict(data or {})
        coord = EffyCoordinator(_FakeHass(), entry)
        coord.restore_standby(None)
        coord.restore_efficiency(None)
        _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
        return coord

    async def _run(self, coord: EffyCoordinator) -> None:
        async with coord._recorder_job_lock():
            await coord.estimates.update_standby(NOW)
            await coord.estimates.update_efficiency(NOW)
            await coord.estimates.rebuild_standby()
            await coord.estimates.rebuild_efficiency()

    async def test_the_feeds_and_the_rebuilds_pass_the_kept_levels(self) -> None:
        coord = self._machines({KEY: STORED})
        await self._run(coord)
        assert _noise_seen == [
            ("update_standby", LEVELS),
            ("update_efficiency", LEVELS),
            ("rebuild_standby", LEVELS),
            ("rebuild_efficiency", LEVELS),
        ]

    async def test_an_entry_without_levels_passes_none_to_deduct(self) -> None:
        coord = self._machines(None)
        await self._run(coord)
        assert _noise_seen == [
            ("update_standby", {}),
            ("update_efficiency", {}),
            ("rebuild_standby", {}),
            ("rebuild_efficiency", {}),
        ]


class TestTheButtonRelearnsTheLevels:
    """ADR-030 decisions 3 and 9 (TASK-0059): Re-calculate History is the one moment the levels
    change once the switch is on; it relearns them with the switch on or off, before its run, so
    the run rewrites the stored slots with the new levels. Not the formula's recalculation."""

    RELEARNED = {PV_A: NoiseLevels(16.0, 11.0), PV_B: NoiseLevels(10.0, 7.8)}

    @pytest.mark.parametrize("switch", [False, True])
    async def test_the_levels_are_relearned_kept_and_given_to_the_run(self, switch: bool) -> None:
        coord = _coordinator({KEY: STORED}, switch=switch)
        _noise_return[0] = (self.RELEARNED, True)
        await coord.async_recalculate_history_and_report()
        assert coord.noise_levels == self.RELEARNED
        assert _stored(coord)["levels"][PV_A] == {"gate": 16.0, "offset": 11.0}
        assert _stored(coord)["complete"] is True
        assert _noise_seen == [("history", self.RELEARNED)]

    async def test_it_learns_under_the_lock_before_the_history_run_and_after_the_clear(
        self,
    ) -> None:
        coord = _coordinator({KEY: STORED}, switch=True)
        await coord.async_recalculate_history_and_report()
        [(_options, _now, _reference, lock_held)] = _noise_calls
        assert lock_held is True
        names = [name for name, _ in _storage_seen]
        assert names.index("learn_noise_levels") < names.index("recalculate_history")
        assert _storage_events[0] == "clear" and _storage_events.count("clear") == 1

    async def test_with_the_switch_on_the_slot_job_afterwards_keeps_the_levels_frozen(self) -> None:
        coord = _coordinator({KEY: STORED}, switch=True)
        _noise_return[0] = (self.RELEARNED, False)
        await coord.async_recalculate_history_and_report()
        _noise_calls.clear()
        await _job(coord, NOW + timedelta(days=1))  # the daily refit is frozen by the switch
        assert _noise_calls == [] and coord.noise_levels == self.RELEARNED

    async def test_the_button_learns_with_the_cached_burst_slots(self) -> None:
        coord = _coordinator({KEY: STORED})
        coord.roles.bms_input_ids = ["sensor.discharge"]
        burst = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
        coord.estimates.preset(
            standby=_calc_mod.DrainState(estimate=12.5, bursts=((burst, burst),))
        )
        await coord.async_recalculate_history_and_report()
        assert _noise_calls[0][2] == frozenset({burst})

    async def test_a_failing_learning_keeps_the_levels_and_the_run_goes_on(self) -> None:
        coord = _coordinator({KEY: STORED}, switch=True)
        _noise_raise_next[0] = True
        written = await coord.async_recalculate_history_and_report()
        assert written >= 0
        assert coord.noise_levels == LEVELS and _stored(coord) == STORED
        assert _noise_seen == [("history", LEVELS)]

    async def test_without_a_pv_input_nothing_is_learned(self) -> None:
        coord = _coordinator(pv=[])
        await coord.async_recalculate_history_and_report()
        assert _noise_calls == []

    async def test_the_formula_recalculation_leaves_the_levels_alone(self) -> None:
        coord = _coordinator({KEY: STORED}, switch=True)
        async with coord._recorder_job_lock():
            await coord._async_recalculate_history_locked()
        assert _noise_calls == [] and coord.noise_levels == LEVELS
        assert _noise_seen == [("history", LEVELS)]
