"""Moved from ``test_history_cache.py``."""

from __future__ import annotations
from datetime import datetime, timedelta
from typing import Any
from tests.harness.history_recent_equivalence import _FrozenDatetime, _history

__all__ = ["SETTLE", "_Logging", "_cache_over", "_recorder_storage"]
SETTLE = timedelta(seconds=30)


class _Logging:
    """A ``Storage`` that logs what reaches it and passes everything on."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls: list[tuple[Any, ...]] = []
        self.written_calls: list[tuple[Any, ...]] = []
        self.fail_on: str | None = None  # an entity id whose raw read raises

    async def raw_states(self, entity_id: str, start: datetime, end: datetime) -> Any:
        self.calls.append(("raw_states", entity_id, start, end))
        if entity_id == self.fail_on:
            raise RuntimeError("the recorder is gone")
        return await self.inner.raw_states(entity_id, start, end)

    async def last_valid_state_before(self, entity_id: str, before: datetime, days: int) -> Any:
        self.calls.append(("last_valid_state_before", entity_id, before, days))
        return await self.inner.last_valid_state_before(entity_id, before, days)

    async def statistics(self, ids: list[str], start: datetime, end: datetime) -> Any:
        self.calls.append(("statistics", tuple(ids), start, end))
        return await self.inner.statistics(ids, start, end)

    async def statistics_units(self, ids: list[str]) -> Any:
        self.calls.append(("statistics_units", tuple(ids)))
        return await self.inner.statistics_units(ids)

    async def unchanged_rows(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(("unchanged_rows", args[0]))
        return await self.inner.unchanged_rows(*args, **kwargs)

    def written(self, ids: list[str], start: datetime, end: datetime) -> None:
        self.written_calls.append((tuple(ids), start, end))
        self.inner.written(ids, start, end)

    def unit(self, entity_id: str) -> str:
        return str(self.inner.unit(entity_id))

    def state_class(self, entity_id: str) -> str | None:
        result: str | None = self.inner.state_class(entity_id)
        return result

    def retention_days(self) -> int:
        return int(self.inner.retention_days())

    def set_timing(self, timings: Any) -> None:
        self.inner.set_timing(timings)


def _recorder_storage() -> Any:
    return _history.RecorderStorage(object(), _history)


def _cache_over(inner: Any) -> Any:
    return _history.Cache(
        inner, clock=lambda: _FrozenDatetime.frozen, settle=SETTLE, max_raw_entries=200_000
    )
