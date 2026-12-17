"""TASK-0055 — the slot job writes the live noise-deducted series (ADR-030 decision 7).

The real ``coordinator.py`` against the fake history of ``test_coordinator_slot``: its fake
``async_update_noise_deducted`` returns the last values a test sets. What is tested: the call
(options, the levels held, the lock, after the daily refit), the live state pushed to the
entities, the hour rewrite of the series, that a failure never fails the job, and that nothing
else Effy shows changes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from tests.test_coordinator_slot import (
    EffyCoordinator,
    _calc_mod,
    _FakeEntry,
    _FakeHass,
    _hourly_calls,
    _history_return_value,
    _job_hook,
    _lock_probe,
    _noise_calls,
    _noise_deducted_calls,
    _noise_deducted_hook,
    _noise_deducted_raise_next,
    _noise_deducted_return,
    _noise_push_calls,
    _noise_push_raise_next,
    _noise_raise_next,
    _noise_return,
    _reset_slot_job_fakes,
    _storage_seen,
)

UTC = timezone.utc
PV_A, PV_B = "sensor.pv_a", "sensor.pv_b"
ID_A, ID_B = "sensor.effy_pv_a_noise_deducted", "sensor.effy_pv_b_noise_deducted"
NOW = datetime(2026, 12, 16, 12, 2, 30, tzinfo=UTC)
NoiseLevels = _calc_mod.NoiseLevels
LEVELS = {PV_A: NoiseLevels(17.0, 12.5), PV_B: NoiseLevels(10.0, 7.8)}


@pytest.fixture(autouse=True)
def _fresh() -> Any:
    _reset_slot_job_fakes()
    yield
    _lock_probe[0] = None


def _coordinator(pv: list[str] | None = None, *, switch: bool = False) -> EffyCoordinator:
    entry = _FakeEntry([PV_A, PV_B] if pv is None else pv, ["sensor.export"])
    entry.options["pv_noise_deduction"] = switch
    coord = EffyCoordinator(_FakeHass(), entry)
    coord._probe_interval = timedelta(milliseconds=1)
    _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
    return coord


async def _job(coord: EffyCoordinator, now: datetime = NOW, slot: datetime | None = None) -> None:
    coord._now = lambda: now  # type: ignore[method-assign]
    await coord._async_recalculate_recent_and_report(slot)


class TestTheSlotJob:
    async def test_it_is_called_with_the_options_the_levels_and_the_lock_held(self) -> None:
        coord = _coordinator()
        coord._noise = _calc_mod.NoiseLearned(levels=LEVELS, discovered=NOW.date(), complete=True)
        await _job(coord)
        [(options, levels, now, lock_held)] = _noise_deducted_calls
        assert (options, levels, now, lock_held) == (coord._entry.options, LEVELS, NOW, True)
        assert ("update_noise_deducted", coord._storage) in _storage_seen

    @pytest.mark.parametrize("switch", [False, True])
    async def test_the_switch_does_not_matter(self, switch: bool) -> None:
        await _job(_coordinator(switch=switch))
        assert len(_noise_deducted_calls) == 1

    async def test_it_uses_the_levels_of_the_refit_that_the_same_job_has_just_made(self) -> None:
        coord = _coordinator()
        _noise_return[0] = (dict(LEVELS), False)
        await _job(coord)
        assert len(_noise_calls) == 1
        assert _noise_deducted_calls[0][1] == LEVELS

    async def test_an_input_without_levels_is_given_none(self) -> None:
        coord = _coordinator()
        _noise_return[0] = ({PV_A: NoiseLevels(17.0, 12.5), PV_B: None}, False)
        await _job(coord)
        assert set(_noise_deducted_calls[0][1]) == {PV_A}

    async def test_without_a_pv_input_it_is_not_called(self) -> None:
        await _job(_coordinator(pv=[]))
        assert _noise_deducted_calls == []

    async def test_a_failure_is_logged_and_the_job_ends_normally(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = _coordinator()
        _noise_deducted_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            await _job(coord)
        assert any("noise-deducted" in r.getMessage() for r in caplog.records)
        await _job(coord)  # the next job tries again
        assert len(_noise_deducted_calls) == 2


class TestTheLiveState:
    async def test_the_last_slots_value_is_pushed_to_each_entity(self) -> None:
        coord = _coordinator()
        pushed: dict[str, tuple[float | None, str | None]] = {}

        def listener(entity_id: str) -> Callable[[float | None, str | None], None]:
            return lambda value, unit: pushed.__setitem__(entity_id, (value, unit))

        for entity_id in (ID_A, ID_B):
            coord.subscribe_updates(entity_id, listener(entity_id))
        _noise_deducted_return[0] = {ID_A: (17.5, "W"), ID_B: (0.0, "W")}
        await _job(coord)
        assert pushed == {ID_A: (17.5, "W"), ID_B: (0.0, "W")}

    async def test_nothing_else_is_pushed_and_recalculated_from_does_not_move(self) -> None:
        coord = _coordinator()
        seen: list[Any] = []
        coord.subscribe_updates("sensor.effy_pv_a", lambda value, unit: seen.append(value))
        coord.subscribe_recalculated_from(seen.append)
        _noise_deducted_return[0] = {ID_A: (17.5, "W")}
        await _job(coord)
        assert seen == [] and coord.recalculated_from is None

    async def test_a_value_is_pushed_even_when_the_recent_recalculation_touched_nothing(
        self,
    ) -> None:
        coord = _coordinator()
        values: list[Any] = []
        coord.subscribe_updates(ID_A, lambda value, unit: values.append(value))
        _noise_deducted_return[0] = {ID_A: (4.0, "W")}
        await _job(coord)
        assert values == [4.0]


class TestTheHourRewrite:
    SLOT = datetime(2026, 12, 16, 11, 55, tzinfo=UTC)

    async def test_the_hour_of_the_series_is_rewritten_when_its_last_slot_completes(self) -> None:
        coord = _coordinator()
        _noise_deducted_return[0] = {ID_A: (17.5, "W"), ID_B: (0.0, "kW")}
        await _job(coord, datetime(2026, 12, 16, 12, 0, 10, tzinfo=UTC), self.SLOT)
        assert _hourly_calls == [
            ({ID_A: "W", ID_B: "kW"}, datetime(2026, 12, 16, 11, 0, tzinfo=UTC), True)
        ]

    async def test_the_rewrite_comes_after_the_write_of_the_series(self) -> None:
        coord = _coordinator()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        _noise_deducted_hook[0] = hook
        _noise_deducted_return[0] = {ID_A: (17.5, "W")}
        await _job(coord, datetime(2026, 12, 16, 12, 0, 10, tzinfo=UTC), self.SLOT)
        assert order == ["recent", "noise_push", "noise_deducted", "hourly"]

    async def test_any_other_slot_has_no_hourly_row(self) -> None:
        coord = _coordinator()
        _noise_deducted_return[0] = {ID_A: (17.5, "W")}
        await _job(coord, NOW, datetime(2026, 12, 16, 12, 0, tzinfo=UTC))
        assert _hourly_calls == []

    async def test_the_hour_rewrite_of_the_other_series_is_not_given_the_noise_series(self) -> None:
        coord = _coordinator()
        _history_return_value[0] = (1, self.SLOT, {"sensor.effy_x"}, {"sensor.effy_x": (1.0, "W")})
        _noise_deducted_return[0] = {ID_A: (17.5, "W")}
        await _job(coord, datetime(2026, 12, 16, 12, 0, 10, tzinfo=UTC), self.SLOT)
        units = [call[0] for call in _hourly_calls]
        assert {"sensor.effy_x": "W"} in units and {ID_A: "W"} in units


def _held(coord: EffyCoordinator, *, complete: bool = True, on: datetime = NOW) -> None:
    """The levels are kept and today's discovery is made: the daily refit is not due."""
    coord._noise = _calc_mod.NoiseLearned(levels=LEVELS, discovered=on.date(), complete=complete)


class TestThePastSeries:
    async def test_the_refit_of_a_job_is_followed_by_a_forced_push_of_the_new_levels(self) -> None:
        coord = _coordinator()
        _noise_return[0] = (dict(LEVELS), False)
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _noise_deducted_hook[0] = hook
        await _job(coord)
        [(options, levels, now, force, lock_held)] = _noise_push_calls
        assert (options, levels, now, force, lock_held) == (
            coord._entry.options,
            LEVELS,
            NOW,
            True,
            True,
        )
        assert order == ["noise_push", "noise_deducted"]  # the live slots come after
        assert ("push_noise_deducted_history", coord._storage) in _storage_seen

    async def test_a_fresh_install_pushes_once_by_itself_from_what_the_recorder_holds(self) -> None:
        coord = _coordinator()
        _held(coord, complete=False, on=NOW - timedelta(days=1))
        await _job(coord)
        await _job(coord, NOW + timedelta(minutes=5))
        assert [call[3] for call in _noise_push_calls] == [True]  # the refit of today

    @pytest.mark.parametrize("switch", [False, True])
    async def test_with_the_levels_held_the_series_is_looked_at_once_and_not_forced(
        self, switch: bool
    ) -> None:
        coord = _coordinator(switch=switch)
        _held(coord)
        await _job(coord)
        await _job(coord, NOW + timedelta(minutes=5))
        assert [call[3] for call in _noise_push_calls] == [False]
        assert _noise_calls == []

    async def test_with_the_switch_on_the_levels_are_frozen_and_nothing_is_forced(self) -> None:
        coord = _coordinator(switch=True)
        coord._noise = _calc_mod.NoiseLearned(levels=LEVELS, discovered=None, complete=False)
        _noise_return[0] = ({}, False)
        await _job(coord)
        await _job(coord, NOW + timedelta(days=1))
        assert _noise_calls == [] and [call[3] for call in _noise_push_calls] == [False]

    async def test_every_refit_that_comes_later_is_followed_by_a_forced_push(self) -> None:
        coord = _coordinator()
        _noise_return[0] = (dict(LEVELS), False)
        await _job(coord)
        await _job(coord, NOW + timedelta(days=1))
        assert [call[3] for call in _noise_push_calls] == [True, True]

    async def test_a_failed_refit_does_not_force_a_push(self) -> None:
        coord = _coordinator()
        _noise_raise_next[0] = True
        await _job(coord)
        assert [call[3] for call in _noise_push_calls] == [False]

    async def test_a_failed_push_is_logged_the_live_series_is_still_written_and_it_is_tried_again(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = _coordinator()
        _noise_return[0] = (dict(LEVELS), False)
        _noise_push_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            await _job(coord)
        assert any("noise-deducted" in r.getMessage() for r in caplog.records)
        assert len(_noise_deducted_calls) == 1
        await _job(coord, NOW + timedelta(minutes=5))
        assert [call[3] for call in _noise_push_calls] == [
            True,
            True,
        ]  # still forced: the levels are new
        await _job(coord, NOW + timedelta(minutes=10))
        assert len(_noise_push_calls) == 2

    async def test_without_a_pv_input_nothing_is_pushed(self) -> None:
        await _job(_coordinator(pv=[]))
        assert _noise_push_calls == []

    async def test_the_push_moves_no_entity_and_not_recalculated_from(self) -> None:
        coord = _coordinator()
        seen: list[Any] = []
        coord.subscribe_updates(ID_A, lambda value, unit: seen.append(value))
        coord.subscribe_recalculated_from(seen.append)
        await _job(coord)
        assert _noise_push_calls and seen == [] and coord.recalculated_from is None


class TestThePushForTheRecalculation:
    """What Re-calculate History (TASK-0059) calls, with the lock held."""

    async def test_it_pushes_with_the_levels_held_and_reports_success(self) -> None:
        coord = _coordinator()
        _held(coord)
        async with coord._recorder_job_lock():
            assert await coord.async_push_noise_deducted_history(NOW, force=True) is True
        [(_options, levels, now, force, lock_held)] = _noise_push_calls
        assert (levels, now, force, lock_held) == (LEVELS, NOW, True, True)

    async def test_it_is_not_forced_unless_asked(self) -> None:
        coord = _coordinator()
        assert await coord.async_push_noise_deducted_history(NOW) is True
        assert _noise_push_calls[0][3] is False

    async def test_a_failure_is_logged_and_reported_not_raised(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = _coordinator()
        _noise_push_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            assert await coord.async_push_noise_deducted_history(NOW, force=True) is False
        assert any("noise-deducted" in r.getMessage() for r in caplog.records)

    async def test_without_a_pv_input_it_does_nothing(self) -> None:
        coord = _coordinator(pv=[])
        assert await coord.async_push_noise_deducted_history(NOW, force=True) is True
        assert _noise_push_calls == []
