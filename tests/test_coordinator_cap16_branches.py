"""Branches of the coordinator's CAP-16 code that no other test takes (TASK-0064, found with the
branch coverage of everything the branch changes against ``helper_sensors``).

Two kinds. A task that is cancelled while it awaits the recorder must be cancelled, not logged
and swallowed: ``asyncio.CancelledError`` passes every handler that otherwise keeps a failure
from failing the slot job. And three plain cases that are no failure: nothing to publish before
the first fit, unsubscribing twice, and a forced history push that is still pending when an
ordinary one succeeds."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from tests.harness.loader import patch_package
from tests.harness.coordinator_offset_scores import _coordinator
from tests.harness.coordinator_slot import (
    _calc_mod,
    _coord_mod,
    fresh_slot_job,  # noqa: F401
)

NOW = datetime(2026, 12, 16, 12, 0, 30, tzinfo=timezone.utc)

pytestmark = pytest.mark.usefixtures("fresh_slot_job")


async def _cancelled(*_args: Any, **_kwargs: Any) -> Any:
    raise asyncio.CancelledError


def _cancelled_sync(*_args: Any, **_kwargs: Any) -> Any:
    raise asyncio.CancelledError


class TestCancellationIsNotSwallowed:
    async def test_updating_the_loss_fit(self, monkeypatch: Any) -> None:
        coord = _coordinator()
        patch_package(monkeypatch, _coord_mod, "async_update_loss", _cancelled)
        with pytest.raises(asyncio.CancelledError):
            await coord.loss.update(NOW)
        assert coord.loss._loss_published is None

    async def test_loading_the_saved_fit(self) -> None:
        coord = _coordinator()

        class Store:
            async def async_load(self) -> Any:
                raise asyncio.CancelledError

        coord.loss._loss_store = Store()
        with pytest.raises(asyncio.CancelledError):
            await coord.loss._async_loaded_loss_state()

    async def test_publishing_the_loss_fit(self, monkeypatch: Any) -> None:
        coord = _coordinator()
        coord.loss._loss_state = _calc_mod.LossState()
        patch_package(monkeypatch, _coord_mod, "loss_published", _cancelled_sync)
        with pytest.raises(asyncio.CancelledError):
            await coord.loss._async_publish_loss(NOW)
        assert coord.loss_published is None

    async def test_rebuilding_the_loss_fit(self, monkeypatch: Any) -> None:
        coord = _coordinator()
        patch_package(monkeypatch, _coord_mod, "async_rebuild_loss", _cancelled)
        with pytest.raises(asyncio.CancelledError):
            await coord.loss.rebuild()

    async def test_learning_the_noise_levels(self, monkeypatch: Any) -> None:
        coord = _coordinator()
        levels = dict(coord.noise_levels)
        patch_package(monkeypatch, _coord_mod, "async_learn_noise_levels", _cancelled)
        with pytest.raises(asyncio.CancelledError):
            await coord.async_learn_noise_levels(NOW)
        assert dict(coord.noise_levels) == levels

    async def test_pushing_the_past_of_the_noise_deducted_series(self, monkeypatch: Any) -> None:
        coord = _coordinator()
        coord.noise._noise_history_due = True
        patch_package(monkeypatch, _coord_mod, "async_push_noise_deducted_history", _cancelled)
        with pytest.raises(asyncio.CancelledError):
            await coord.async_push_noise_deducted_history(NOW)
        assert coord.noise._noise_history_due is True  # still due: nothing was pushed

    async def test_writing_the_live_noise_deducted_series(self, monkeypatch: Any) -> None:
        coord = _coordinator()
        patch_package(monkeypatch, _coord_mod, "async_update_noise_deducted", _cancelled)
        with pytest.raises(asyncio.CancelledError):
            await coord.noise.update_deducted(NOW, None)


class TestThePlainCases:
    async def test_nothing_is_published_before_the_first_fit(self) -> None:
        coord = _coordinator()
        seen: list[Any] = []
        coord.subscribe_loss(seen.append)
        assert coord.loss._loss_state is None
        await coord.loss._async_publish_loss(NOW)
        assert coord.loss_published is None and seen == []

    def test_unsubscribing_twice_is_harmless_and_stops_the_calls(self) -> None:
        coord = _coordinator()
        seen: list[Any] = []
        unsubscribe = coord.subscribe_loss(seen.append)
        other: list[Any] = []
        coord.subscribe_loss(other.append)
        unsubscribe()
        unsubscribe()
        assert len(coord.loss._loss_subscribers) == 1
        published = _calc_mod.LossPublished(1, {})
        for callback in list(coord.loss._loss_subscribers):
            callback(published)
        assert seen == [] and other == [published]

    async def test_a_pending_forced_push_stays_pending_after_an_ordinary_one(self) -> None:
        coord = _coordinator()
        coord.noise._noise_history_due = True
        coord.noise._noise_history_force = True
        assert await coord.async_push_noise_deducted_history(NOW, force=False) is True
        assert coord.noise._noise_history_due is True and coord.noise._noise_history_force is True
        assert await coord.async_push_noise_deducted_history(NOW + timedelta(minutes=5), force=True)
        assert coord.noise._noise_history_due is False and coord.noise._noise_history_force is False

    async def test_an_ordinary_push_with_nothing_pending_clears_what_was_due(self) -> None:
        coord = _coordinator()
        coord.noise._noise_history_due = True
        coord.noise._noise_history_force = False
        assert await coord.async_push_noise_deducted_history(NOW) is True
        assert coord.noise._noise_history_due is False
