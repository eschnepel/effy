"""TASK-0063 — the coordinator scores the offset percentile candidates once a day and puts every
scored candidate onto the loss fit sensor (ADR-030 decision 6, Amendment 2026-12-18).

The real ``coordinator.py`` against the fake history of ``test_coordinator_slot``: its fake
``async_read_offset_scoring_slots`` records what it was given. What is tested: when the scoring
is due (the first job of a local day, after the levels were learned again), what it is given
(options, reference, lock), that the option chooses the algorithm, that the result is an
attribute of the published loss fit, and that a failure never fails a job."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from tests.test_coordinator_slot import (
    EffyCoordinator,
    _calc_mod,
    _coord_mod,
    _FakeEntry,
    _FakeHass,
    _lock_probe,
    _offset_slot_calls,
    _offset_slot_raise_next,
    _offset_slot_return,
    _reset_slot_job_fakes,
    _storage_seen,
)
from tests.test_offset_scoring import _days

UTC = timezone.utc
NOW = datetime(2026, 12, 16, 12, 0, 30, tzinfo=UTC)
PV = "sensor.pv"
DrainState = _calc_mod.DrainState
NoiseLevels = _calc_mod.NoiseLevels
STANDBY = DrainState(estimate=2.0, count=3)


@pytest.fixture(autouse=True)
def _fresh() -> Any:
    _reset_slot_job_fakes()
    yield
    _lock_probe[0] = None


def _coordinator(
    *, bms: list[str] | None = None, pv: list[str] | None = None, **options: Any
) -> EffyCoordinator:
    entry = _FakeEntry(
        [PV] if pv is None else pv, ["sensor.export"], ["sensor.grid"] if bms is None else bms
    )
    entry.options.update(options)
    coord = EffyCoordinator(_FakeHass(), entry)
    coord._standby_state = STANDBY
    coord._noise = _calc_mod.NoiseLearned(levels={PV: NoiseLevels(17.0, 12.0)})
    _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
    return coord


async def _score(coord: EffyCoordinator, now: datetime = NOW) -> None:
    async with coord._recorder_job_lock():
        await coord._async_update_offset_scores(now)
    await coord._async_score_offset_candidates()  # the search runs with the lock released


def _spy(monkeypatch: Any) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    def published(
        slots: Any, algorithm: str, in_use: int, date: str, variant: str
    ) -> dict[str, Any]:
        calls.append((list(slots), algorithm, in_use, date, variant))
        return {"algorithm": algorithm, "call": len(calls)}

    monkeypatch.setattr(_coord_mod, "noise_offset_published", published)
    return calls


class TestSchedule:
    async def test_the_first_job_scores_with_the_options_the_reference_and_the_lock(
        self, monkeypatch: Any
    ) -> None:
        calls = _spy(monkeypatch)
        coord = _coordinator()
        _offset_slot_return[0] = ["a slot"]
        await _score(coord, datetime(2026, 12, 16, 23, 30, tzinfo=UTC))  # the next day in Berlin
        [(options, now, reference, lock_held)] = _offset_slot_calls
        assert options is coord._entry.options and reference == 2.0 and lock_held is True
        assert now == datetime(2026, 12, 16, 23, 30, tzinfo=UTC)
        assert ("read_offset_scoring_slots", coord._storage) in _storage_seen
        assert calls == [(["a slot"], "wider_gap", 20, "2026-12-17", "pv_slots")]

    async def test_the_search_runs_with_the_lock_released_the_read_with_it_held(
        self, monkeypatch: Any
    ) -> None:
        coord = _coordinator()
        coord._now = lambda: NOW  # type: ignore[method-assign]
        held: list[bool] = []

        def published(*_args: Any) -> dict[str, Any]:
            held.append(coord._recorder_job_lock().locked())
            return {"algorithm": "wider_gap"}

        monkeypatch.setattr(_coord_mod, "noise_offset_published", published)
        await coord._async_recalculate_recent_and_report()
        assert held == [False]
        assert [lock_held for *_rest, lock_held in _offset_slot_calls] == [True]
        assert coord._offset_search == {"algorithm": "wider_gap"}

    async def test_a_search_that_a_later_one_overtook_is_dropped(self, monkeypatch: Any) -> None:
        _spy(monkeypatch)
        coord = _coordinator()
        release, started = asyncio.Event(), asyncio.Event()

        async def executor(func: Any, *args: Any) -> Any:
            if args[1] == "wider_gap":  # the first search is slow
                started.set()
                await release.wait()
            return func(*args)

        coord._hass.async_add_executor_job = executor
        async with coord._recorder_job_lock():
            await coord._async_update_offset_scores(NOW)
        first = asyncio.ensure_future(coord._async_score_offset_candidates())
        await started.wait()
        coord._entry.options["noise_offset_search"] = "two_best"
        await _score(coord, NOW + timedelta(minutes=5))  # the lock was free for it
        release.set()
        await first
        assert coord._offset_search == {"algorithm": "two_best", "call": 1}

    async def test_it_is_scored_once_per_local_day(self, monkeypatch: Any) -> None:
        calls = _spy(monkeypatch)
        coord = _coordinator()
        await _score(coord)
        await _score(coord, NOW + timedelta(minutes=5))
        await _score(coord, NOW + timedelta(hours=6))
        assert len(calls) == 1
        await _score(coord, NOW + timedelta(hours=14))  # the next local day
        assert len(calls) == 2

    async def test_learning_the_levels_again_makes_it_due_the_same_day(
        self, monkeypatch: Any
    ) -> None:
        calls = _spy(monkeypatch)
        coord = _coordinator()
        await _score(coord)
        assert await coord.async_learn_noise_levels(NOW + timedelta(minutes=1)) is True
        await _score(coord, NOW + timedelta(minutes=5))
        assert len(calls) == 2
        await _score(coord, NOW + timedelta(minutes=10))
        assert len(calls) == 2

    async def test_the_option_chooses_the_algorithm_and_the_d_in_use_is_the_percentile(
        self, monkeypatch: Any
    ) -> None:
        calls = _spy(monkeypatch)
        coord = _coordinator(noise_offset_search="two_best", noise_offset_percentile=35)
        await _score(coord)
        assert [(call[1], call[2]) for call in calls] == [("two_best", 35)]

    async def test_a_changed_search_or_percentile_is_due_at_once(self, monkeypatch: Any) -> None:
        calls = _spy(monkeypatch)
        coord = _coordinator()
        await _score(coord)
        coord._entry.options["noise_offset_search"] = "two_best"
        await _score(coord, NOW + timedelta(minutes=5))
        coord._entry.options["noise_offset_percentile"] = 35
        await _score(coord, NOW + timedelta(minutes=10))
        await _score(coord, NOW + timedelta(minutes=15))  # nothing changed since
        assert [(call[1], call[2]) for call in calls] == [
            ("wider_gap", 20),
            ("two_best", 20),
            ("two_best", 35),
        ]

    async def test_a_failure_after_a_change_is_not_retried_that_day(self, monkeypatch: Any) -> None:
        calls = _spy(monkeypatch)
        coord = _coordinator()
        await _score(coord)
        coord._entry.options["noise_offset_search"] = "two_best"
        _offset_slot_raise_next[0] = True
        await _score(coord, NOW + timedelta(minutes=5))
        await _score(coord, NOW + timedelta(minutes=10))
        assert len(calls) == 1 and len(_offset_slot_calls) == 2

    async def test_the_option_chooses_the_scoring_slots(self, monkeypatch: Any) -> None:
        calls = _spy(monkeypatch)
        await _score(_coordinator(noise_offset_score="all_slots"))
        await _score(_coordinator())
        assert [call[4] for call in calls] == ["all_slots", "pv_slots"]

    async def test_changed_scoring_slots_are_due_at_once(self, monkeypatch: Any) -> None:
        calls = _spy(monkeypatch)
        coord = _coordinator()
        await _score(coord)
        coord._entry.options["noise_offset_score"] = "all_slots"
        await _score(coord, NOW + timedelta(minutes=5))
        await _score(coord, NOW + timedelta(minutes=10))  # nothing changed since
        assert [call[4] for call in calls] == ["pv_slots", "all_slots"]

    @pytest.mark.parametrize("switch", [True, False])
    async def test_the_noise_switch_does_not_matter(self, monkeypatch: Any, switch: bool) -> None:
        calls = _spy(monkeypatch)
        await _score(_coordinator(pv_noise_deduction=switch))
        assert len(calls) == 1

    async def test_nothing_without_a_pv_input_or_a_bms_input(self, monkeypatch: Any) -> None:
        calls = _spy(monkeypatch)
        await _score(_coordinator(bms=[]))
        await _score(_coordinator(pv=[]))
        assert calls == [] and _offset_slot_calls == []

    async def test_the_slot_job_scores_after_the_loss_update_under_the_lock(
        self, monkeypatch: Any
    ) -> None:
        calls = _spy(monkeypatch)
        coord = _coordinator()
        coord._now = lambda: NOW  # type: ignore[method-assign]
        await coord._async_recalculate_recent_and_report()
        assert len(calls) == 1
        assert [lock_held for *_rest, lock_held in _offset_slot_calls] == [True]


class TestPublication:
    async def test_the_result_joins_the_attributes_of_the_published_loss_fit(
        self, monkeypatch: Any
    ) -> None:
        _spy(monkeypatch)
        coord = _coordinator()
        seen: list[Any] = []
        coord.subscribe_loss(seen.append)
        coord._loss_state = _calc_mod.LossState()
        await coord._async_publish_loss(NOW)
        assert "noise_offset_search" not in coord.loss_published.attributes  # type: ignore[union-attr]
        await _score(coord)
        attributes = coord.loss_published.attributes  # type: ignore[union-attr]
        assert attributes["noise_offset_search"] == {"algorithm": "wider_gap", "call": 1}
        assert {"fitted_on", "inputs", "outputs"} <= set(attributes)
        assert seen[-1] is coord.loss_published and len(seen) == 2

    async def test_a_scoring_before_the_first_publication_is_merged_into_it(
        self, monkeypatch: Any
    ) -> None:
        _spy(monkeypatch)
        coord = _coordinator()
        await _score(coord)
        assert coord.loss_published is None
        coord._loss_state = _calc_mod.LossState()
        await coord._async_publish_loss(NOW)
        published: Any = coord.loss_published
        attributes = published.attributes
        assert attributes["noise_offset_search"]["call"] == 1

    async def test_a_new_publication_keeps_the_last_scoring(self, monkeypatch: Any) -> None:
        _spy(monkeypatch)
        coord = _coordinator()
        coord._loss_state = _calc_mod.LossState()
        await _score(coord)
        await coord._async_publish_loss(NOW)  # a refit or a rebuild
        await coord._async_publish_loss(NOW)
        attributes = coord.loss_published.attributes  # type: ignore[union-attr]
        assert attributes["noise_offset_search"]["call"] == 1

    async def test_the_real_payload_has_every_candidate_as_a_pair_in_the_order_of_d(self) -> None:
        coord = _coordinator(noise_offset_percentile=20)
        _offset_slot_return[0] = _days(12)
        coord._loss_state = _calc_mod.LossState()
        await coord._async_publish_loss(NOW)
        await _score(coord)
        payload = coord.loss_published.attributes["noise_offset_search"]  # type: ignore[union-attr]
        pairs = payload["candidates"]
        assert [d for d, _score_value in pairs] == sorted(d for d, _ in pairs)
        assert {0, 20, 50, 100} <= {d for d, _ in pairs}
        assert all(isinstance(d, int) and isinstance(v, float) for d, v in pairs)
        assert payload["best"] == min(pairs, key=lambda pair: (pair[1], pair[0]))[0]
        assert payload["in_use"] == 20 and payload["algorithm"] == "wider_gap"
        assert payload["score_slots"] == "pv_slots"
        assert payload["scored_on"] == "2026-12-16" and payload["days"] == 5

    async def test_without_enough_days_the_candidates_are_empty(self) -> None:
        coord = _coordinator()
        _offset_slot_return[0] = _days(5)
        await _score(coord)
        payload = coord._offset_search
        assert payload is not None
        assert payload["candidates"] == [] and payload["best"] is None and payload["days"] == 0


class TestNothingIsApplied:
    async def test_the_levels_the_setting_and_the_entry_stay_as_they_are(self) -> None:
        coord = _coordinator(noise_offset_percentile=20)
        _offset_slot_return[0] = _days(12)
        levels = dict(coord.noise_levels)
        await _score(coord)
        assert coord._offset_search is not None  # a result, only reported
        assert dict(coord.noise_levels) == levels
        assert coord._entry.options["noise_offset_percentile"] == 20
        assert coord._entry.data == {}


class TestCancellation:
    async def test_a_cancelled_scoring_is_not_swallowed(self, monkeypatch: Any) -> None:
        def cancelled(*_args: Any) -> Any:
            raise asyncio.CancelledError

        monkeypatch.setattr(_coord_mod, "noise_offset_published", cancelled)
        coord = _coordinator()
        with pytest.raises(asyncio.CancelledError):
            await _score(coord)
        assert coord._offset_search is None


class TestFailures:
    async def test_a_failing_read_fails_no_job_and_is_not_tried_again_that_day(
        self, monkeypatch: Any
    ) -> None:
        calls = _spy(monkeypatch)
        coord = _coordinator()
        _offset_slot_raise_next[0] = True
        await _score(coord)
        assert calls == [] and coord._offset_search is None
        await _score(coord, NOW + timedelta(minutes=5))
        assert len(_offset_slot_calls) == 1
        await _score(coord, NOW + timedelta(hours=14))  # tomorrow
        assert len(calls) == 1

    async def test_a_failing_scoring_keeps_the_last_result(self, monkeypatch: Any) -> None:
        calls = _spy(monkeypatch)
        coord = _coordinator()
        await _score(coord)
        assert coord._offset_search == {"algorithm": "wider_gap", "call": 1}

        def boom(*_args: Any) -> Any:
            raise RuntimeError("scoring exploded")

        monkeypatch.setattr(_coord_mod, "noise_offset_published", boom)
        await _score(coord, NOW + timedelta(hours=14))
        assert coord._offset_search == {"algorithm": "wider_gap", "call": 1}
        assert len(calls) == 1
