"""TASK-0061 — the coordinator feeds, restores and rebuilds the loss fit (ADR-030 decision 5).

The real ``coordinator.py`` against the fake history of ``test_coordinator_slot``: its fake
``async_update_loss`` and ``async_rebuild_loss`` record what they were given. What is tested:
the feed after the standby machine and the noise levels under the lock, the restore from the
store of the fit, the catch-up after a restart, the rebuild after the standby rebuild with the
old state kept where a replay finds nothing, and that a failure never fails a job.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from tests.harness.coordinator_slot import (
    EffyCoordinator,
    _calc_mod,
    _coord_mod,
    _FakeEntry,
    _FakeHass,
    _loss_calls,
    _loss_gross,
    _loss_raise_next,
    _loss_rebuild_calls,
    _loss_rebuild_empty_next,
    _loss_store,
    _lock_probe,
    _noise_raise_next,
    _storage_seen,
    fresh_slot_job,  # noqa: F401
)

UTC = timezone.utc
NOW = datetime(2026, 12, 16, 12, 0, 30, tzinfo=UTC)
PV = "sensor.pv"
LossState = _calc_mod.LossState
DrainState = _calc_mod.DrainState
NoiseLevels = _calc_mod.NoiseLevels
STANDBY = DrainState(estimate=2.0, count=3)
LEVELS = {PV: NoiseLevels(17.0, 12.0)}

pytestmark = pytest.mark.usefixtures("fresh_slot_job")


def _coordinator(*, bms: list[str] | None = None, standby: Any = STANDBY) -> EffyCoordinator:
    entry = _FakeEntry([PV], ["sensor.export"], ["sensor.grid"] if bms is None else bms)
    coord = EffyCoordinator(_FakeHass(), entry)
    coord._standby_state = standby
    coord._noise = _calc_mod.NoiseLearned(levels=dict(LEVELS))
    _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
    return coord


async def _job(coord: EffyCoordinator, now: datetime = NOW) -> None:
    async with coord._recorder_job_lock():
        await coord._async_update_loss(now)


class TestFeed:
    async def test_it_is_fed_with_the_standby_and_the_levels_under_the_lock(self) -> None:
        coord = _coordinator()
        await _job(coord)
        [(options, state, now, standby, levels, lock_held)] = _loss_calls
        assert (options, now, standby, levels) == (coord._entry.options, NOW, STANDBY, LEVELS)
        assert state == LossState() and lock_held is True
        assert ("update_loss", coord._storage) in _storage_seen
        assert coord.loss_state is not None and coord.loss_state.last_slot == NOW

    async def test_the_state_is_kept_in_the_store_of_the_fit(self) -> None:
        coord = _coordinator()
        await _job(coord)
        [(data, delay)] = _loss_store["saves"]
        assert _calc_mod.loss_state_from_restore(data) == coord.loss_state
        assert delay > 0.0
        await _job(coord)  # every job moves it on, every job keeps it
        assert len(_loss_store["saves"]) == 2

    async def test_a_state_a_job_did_not_change_is_not_saved_again(self, monkeypatch: Any) -> None:
        coord = _coordinator()
        unchanged = LossState(non_pv=_loss_gross(7.0))
        coord._loss_state = unchanged

        async def same(hass: Any, options: Any, state: Any, *args: Any, **kwargs: Any) -> Any:
            return state

        monkeypatch.setattr(_coord_mod, "async_update_loss", same)
        await _job(coord)
        assert _loss_store["saves"] == []

    async def test_the_slot_job_feeds_it_after_the_standby_machine(self) -> None:
        coord = _coordinator()
        coord._now = lambda: NOW  # type: ignore[method-assign]
        await coord._async_recalculate_recent_and_report()
        [(_options, _state, _now, standby, _levels, lock_held)] = _loss_calls
        assert standby is coord._standby_state and standby != STANDBY  # the one the job moved on
        assert lock_held is True

    async def test_nothing_is_fed_before_the_standby_machine_restored(self) -> None:
        coord = _coordinator(standby=None)
        await _job(coord)
        assert _loss_calls == [] and coord.loss_state is None

    async def test_nothing_is_fed_without_a_bms_input(self) -> None:
        coord = _coordinator(bms=[])
        await _job(coord)
        assert _loss_calls == []

    async def test_a_failure_leaves_the_state_and_the_next_job_feeds_the_same_slots(self) -> None:
        coord = _coordinator()
        await _job(coord)
        before = coord.loss_state
        _loss_raise_next[0] = True
        await _job(coord, NOW.replace(minute=5))
        assert coord.loss_state is before
        assert len(_loss_store["saves"]) == 1
        await _job(coord, NOW.replace(minute=10))
        assert _loss_calls[-1][1] is before


class TestRestore:
    async def test_a_restart_resumes_from_the_stored_state_and_feeds_the_catch_up(self) -> None:
        at = datetime(2026, 12, 16, 9, 55, tzinfo=UTC)
        stored = LossState(non_pv=_loss_gross(12.5), last_slot=at)
        _loss_store["data"] = _calc_mod.loss_restore_data(stored)
        coord = _coordinator()
        assert coord.loss_state is None  # loaded at the first job, under the lock
        await _job(coord)
        assert _loss_calls[0][1] == stored

    @pytest.mark.parametrize("data", [None, {}, {"version": 99}, "x", [1]])
    async def test_unusable_data_starts_the_fit_from_nothing(self, data: Any) -> None:
        _loss_store["data"] = data
        coord = _coordinator()
        await _job(coord)
        assert _loss_calls[0][1] == LossState()

    async def test_a_store_that_cannot_be_read_starts_from_nothing_and_does_not_fail_the_job(
        self,
    ) -> None:
        _loss_store["raise"] = True
        coord = _coordinator()
        await _job(coord)
        assert _loss_calls[0][1] == LossState()
        assert coord.loss_state is not None


class TestPublication:
    """The loss fit diagnostic sensor's numbers (TASK-0062) follow the schedule of decision 3:
    the first job after a start, every refit of the noise levels, every rebuild."""

    @staticmethod
    def _spy(monkeypatch: Any) -> list[tuple[Any, ...]]:
        calls: list[tuple[Any, ...]] = []

        def published(state: Any, levels: Any, outputs: Any, date: str, scales: Any = None) -> Any:
            calls.append((state, dict(levels), list(outputs), date))
            return _calc_mod.LossPublished(len(calls), {"call": len(calls)})

        monkeypatch.setattr(_coord_mod, "loss_published", published)
        return calls

    async def test_the_first_job_publishes_the_fit_with_the_levels_and_the_local_date(
        self, monkeypatch: Any
    ) -> None:
        calls = self._spy(monkeypatch)
        coord = _coordinator()
        seen: list[Any] = []
        coord.subscribe_loss(seen.append)
        await _job(coord, datetime(2026, 12, 16, 23, 30, tzinfo=UTC))  # the next day in Berlin
        [(state, levels, outputs, date)] = calls
        assert state is coord.loss_state and levels == LEVELS
        assert outputs == ["sensor.export"]  # the charge and the export, never an input
        assert date == "2026-12-17"
        assert coord.loss_published is not None and coord.loss_published.count == 1
        assert seen == [coord.loss_published]

    async def test_the_next_jobs_leave_it_as_it_was_until_the_levels_are_refitted(
        self, monkeypatch: Any
    ) -> None:
        calls = self._spy(monkeypatch)
        coord = _coordinator()
        await _job(coord)
        await _job(coord, NOW.replace(minute=5))
        assert len(calls) == 1
        assert await coord.async_learn_noise_levels(NOW.replace(minute=6)) is True
        await _job(coord, NOW.replace(minute=10))
        assert len(calls) == 2  # a refit, daily or on Re-calculate History, is due a publication
        await _job(coord, NOW.replace(minute=15))
        assert len(calls) == 2

    async def test_a_failed_refit_asks_for_no_publication(self, monkeypatch: Any) -> None:
        calls = self._spy(monkeypatch)
        coord = _coordinator()
        await _job(coord)
        _noise_raise_next[0] = True
        assert await coord.async_learn_noise_levels(NOW) is False
        await _job(coord, NOW.replace(minute=5))
        assert len(calls) == 1

    async def test_a_rebuild_publishes_the_rebuilt_fit(self, monkeypatch: Any) -> None:
        calls = self._spy(monkeypatch)
        coord = _coordinator()
        coord._now = lambda: NOW  # type: ignore[method-assign]
        await _job(coord)
        async with coord._recorder_job_lock():
            await coord._async_rebuild_loss()
        assert len(calls) == 2 and calls[1][0] is coord.loss_state
        assert coord.loss_state is not None and coord.loss_state.non_pv.gross == 99.0

    async def test_a_failing_publication_fails_no_job_and_is_tried_again(
        self, monkeypatch: Any
    ) -> None:
        coord = _coordinator()

        def boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("bootstrap exploded")

        monkeypatch.setattr(_coord_mod, "loss_published", boom)
        await _job(coord)
        assert coord.loss_state is not None and coord.loss_published is None
        calls = self._spy(monkeypatch)
        await _job(coord, NOW.replace(minute=5))
        assert len(calls) == 1 and coord.loss_published is not None

    async def test_an_unsubscribed_callback_is_not_called(self, monkeypatch: Any) -> None:
        self._spy(monkeypatch)
        coord = _coordinator()
        seen: list[Any] = []
        coord.subscribe_loss(seen.append)()
        await _job(coord)
        assert seen == []


class TestRebuild:
    async def test_it_replays_with_the_standby_and_the_levels_under_the_lock(self) -> None:
        coord = _coordinator()
        coord._now = lambda: NOW  # type: ignore[method-assign]
        async with coord._recorder_job_lock():
            await coord._async_rebuild_loss()
        [(options, now, standby, levels, lock_held)] = _loss_rebuild_calls
        assert (options, now, standby, levels) == (coord._entry.options, NOW, STANDBY, LEVELS)
        assert lock_held is True
        assert coord.loss_state is not None and coord.loss_state.non_pv.gross == 99.0
        assert len(_loss_store["saves"]) == 1

    async def test_a_replay_with_nothing_to_fit_keeps_the_previous_state(self) -> None:
        previous = LossState(non_pv=_loss_gross(7.0, gram={("a:x", "a:x"): 5.0}))
        _loss_store["data"] = _calc_mod.loss_restore_data(previous)
        coord = _coordinator()
        coord._now = lambda: NOW  # type: ignore[method-assign]
        _loss_rebuild_empty_next[0] = True
        async with coord._recorder_job_lock():
            await coord._async_rebuild_loss()
        assert coord.loss_state == previous

    async def test_a_failing_rebuild_keeps_the_old_state_and_fails_nothing(self) -> None:
        coord = _coordinator()
        coord._now = lambda: NOW  # type: ignore[method-assign]
        await _job(coord)
        before = coord.loss_state
        _loss_raise_next[0] = True
        async with coord._recorder_job_lock():
            await coord._async_rebuild_loss()
        assert coord.loss_state is before

    async def test_the_history_recalculation_rebuilds_it_after_the_standby_and_the_levels(
        self,
    ) -> None:
        coord = _coordinator()
        order: list[str] = []
        _loss_calls.clear()

        async def standby() -> None:
            order.append("standby")

        async def loss() -> None:
            order.append("loss")

        async def efficiency() -> None:
            order.append("efficiency")

        coord._async_rebuild_standby = standby  # type: ignore[method-assign]
        coord._async_rebuild_loss = loss  # type: ignore[method-assign]
        coord._async_rebuild_efficiency = efficiency  # type: ignore[method-assign]
        await coord.async_recalculate_history_and_report()
        assert order[:3] == ["standby", "loss", "efficiency"]

    async def test_nothing_is_rebuilt_without_the_standby_state(self) -> None:
        coord = _coordinator(standby=None)
        async with coord._recorder_job_lock():
            await coord._async_rebuild_loss()
        assert _loss_rebuild_calls == []


class TestStoredStateOfTheJointFit:
    """The state stored before the two stages mixes the slots of both and cannot be split: the
    first job replays the history window instead of resuming (ADR-030 Amendment 2026-12-21)."""

    @staticmethod
    def _joint() -> dict[str, Any]:
        data = _calc_mod.loss_restore_data(LossState(non_pv=_loss_gross(3.0), last_slot=NOW))
        data.pop("pv")
        data.pop("pv_inputs")
        return {**data, "version": 1}

    async def test_the_first_job_replays_the_window_and_the_later_ones_feed_on(self) -> None:
        _loss_store["data"] = self._joint()
        coord = _coordinator()
        await _job(coord)
        assert len(_loss_rebuild_calls) == 1 and _loss_calls == []
        assert coord.loss_state is not None and coord.loss_state.non_pv.gross == 99.0
        await _job(coord, NOW.replace(minute=5))
        assert len(_loss_rebuild_calls) == 1 and len(_loss_calls) == 1
        assert _calc_mod.loss_state_from_restore(_loss_store["saves"][0][0]) is not None

    async def test_a_failed_replay_is_tried_again_at_the_next_job(self) -> None:
        _loss_store["data"] = self._joint()
        coord = _coordinator()
        _loss_raise_next[0] = True
        await _job(coord)
        assert coord.loss_state == LossState() and _loss_calls == []
        await _job(coord, NOW.replace(minute=5))
        assert len(_loss_rebuild_calls) == 2
        assert coord.loss_state is not None and coord.loss_state.non_pv.gross == 99.0

    async def test_a_state_of_the_two_stages_resumes_without_a_replay(self) -> None:
        state = LossState(non_pv=_loss_gross(3.0), last_slot=NOW)
        _loss_store["data"] = _calc_mod.loss_restore_data(state)
        await _job(_coordinator())
        assert _loss_rebuild_calls == [] and len(_loss_calls) == 1


def _pinned_state() -> Any:
    """Stage 1 slots of the grid import (the first BMS input) and the charge (the first output)
    that close the balance with a factor of 0.9, and a PV slot."""
    slots = [
        _calc_mod.LossSlot(
            datetime(2026, 12, 16, 0, 5 * i, tzinfo=UTC),
            {PV: 0.0, "sensor.grid": 50.0 + 10.0 * i},
            {"sensor.export": 0.9 * (50.0 + 10.0 * i) - 2.0},
            2.0,
            frozenset({PV}),
        )
        for i in range(8)
    ]
    return _calc_mod.loss_feed(LossState(), slots)


class TestTheEfficiencyBasis:
    @staticmethod
    def _measured(coord: EffyCoordinator, value: float = 0.93) -> None:
        estimate = _calc_mod.EffEstimate(ratio=_calc_mod.DecayedRatio(num=value, den=1.0))
        coord._efficiency_state = _calc_mod.RunState(charge=estimate)

    async def test_with_the_switch_off_the_measurement_is_the_reading(self) -> None:
        coord = _coordinator()
        self._measured(coord)
        coord._keep_loss_state(_pinned_state())
        reading = coord.efficiency_reading("charging")
        assert (reading.value, reading.basis) == (0.93, "measured")

    async def test_with_the_switch_on_the_pinned_factors_are_the_reading(self) -> None:
        coord = _coordinator()
        coord._entry.options["pv_noise_deduction"] = True
        self._measured(coord)
        coord._keep_loss_state(_pinned_state())
        reading = coord.efficiency_reading("charging")
        assert reading.basis == "loss_fit" and reading.value == pytest.approx(0.9, abs=1e-6)
        assert reading.measured == 0.93

    async def test_with_the_switch_on_and_no_loss_state_yet_the_measurement_stays(self) -> None:
        coord = _coordinator()
        coord._entry.options["pv_noise_deduction"] = True
        self._measured(coord)
        reading = coord.efficiency_reading("charging")
        assert (reading.value, reading.basis) == (0.93, "measured")

    async def test_a_direction_without_both_counters_keeps_the_measurement(self) -> None:
        coord = _coordinator()
        coord._entry.options["pv_noise_deduction"] = True
        coord._keep_loss_state(_pinned_state())
        assert coord.efficiency_reading("discharging").basis == "measured"

    async def test_a_changed_pin_tells_the_efficiency_sensors_only_with_the_switch_on(self) -> None:
        coord = _coordinator()
        self._measured(coord)
        seen: list[Any] = []
        coord.subscribe_efficiency(seen.append)
        coord._keep_loss_state(_pinned_state())
        assert seen == []
        coord._entry.options["pv_noise_deduction"] = True
        coord._keep_loss_state(LossState())
        assert len(seen) == 1
        coord._keep_loss_state(LossState())  # nothing pinned changed
        assert len(seen) == 1

    async def test_the_pv_scales_are_read_once_and_given_to_the_publication(
        self, monkeypatch: Any
    ) -> None:
        from tests.harness.coordinator_slot import _pv_scales_return

        _pv_scales_return[0] = {PV: 1000.0}
        seen: list[Any] = []

        def published(state: Any, levels: Any, outputs: Any, date: str, scales: Any = None) -> Any:
            seen.append(scales)
            return _calc_mod.LossPublished(1, {})

        monkeypatch.setattr(_coord_mod, "loss_published", published)
        coord = _coordinator()
        await _job(coord)
        _pv_scales_return[0] = {PV: 1.0}
        async with coord._recorder_job_lock():
            await coord._async_publish_loss(NOW)
        assert seen == [{PV: 1000.0}, {PV: 1000.0}]
        _pv_scales_return[0] = {}
