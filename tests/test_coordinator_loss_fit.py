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

from tests.test_coordinator_slot import (
    EffyCoordinator,
    _calc_mod,
    _coord_mod,
    _FakeEntry,
    _FakeHass,
    _loss_calls,
    _loss_raise_next,
    _loss_rebuild_calls,
    _loss_rebuild_empty_next,
    _loss_store,
    _lock_probe,
    _reset_slot_job_fakes,
    _storage_seen,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 16, 12, 0, 30, tzinfo=UTC)
PV = "sensor.pv"
LossState = _calc_mod.LossState
DrainState = _calc_mod.DrainState
NoiseLevels = _calc_mod.NoiseLevels
STANDBY = DrainState(estimate=2.0, count=3)
LEVELS = {PV: NoiseLevels(17.0, 12.0)}


@pytest.fixture(autouse=True)
def _fresh() -> Any:
    _reset_slot_job_fakes()
    yield
    _lock_probe[0] = None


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
        unchanged = LossState(gross=7.0)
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
        stored = LossState(gross=12.5, last_slot=datetime(2026, 12, 16, 9, 55, tzinfo=UTC))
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


class TestRebuild:
    async def test_it_replays_with_the_standby_and_the_levels_under_the_lock(self) -> None:
        coord = _coordinator()
        coord._now = lambda: NOW  # type: ignore[method-assign]
        async with coord._recorder_job_lock():
            await coord._async_rebuild_loss()
        [(options, now, standby, levels, lock_held)] = _loss_rebuild_calls
        assert (options, now, standby, levels) == (coord._entry.options, NOW, STANDBY, LEVELS)
        assert lock_held is True
        assert coord.loss_state is not None and coord.loss_state.gross == 99.0
        assert len(_loss_store["saves"]) == 1

    async def test_a_replay_with_nothing_to_fit_keeps_the_previous_state(self) -> None:
        previous = LossState(gram={("a:x", "a:x"): 5.0}, gross=7.0)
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
