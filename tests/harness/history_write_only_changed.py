"""Moved from ``test_history_write_only_changed.py``."""

from __future__ import annotations
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from types import ModuleType
from typing import Any
import pytest
from tests.harness.history_phase_timing import NOW, _opts, _world
from tests.harness.history_recent_equivalence import (
    _reads,
    patch_get_recorder,
    _FakeRecorder,
    _FrozenDatetime,
    _history,
    _install,
)

__all__ = [
    "REAL_UNITS",
    "REAL_WRITE",
    "SLOT",
    "StoredRecorder",
    "_install_ha_api",
    "_recalculate",
    "_rig",
    "_snapshot",
]

REAL_WRITE = _history.writer._write_recorder_statistics
REAL_UNITS = _reads._get_statistics_units
COLUMNS = ("mean", "state", "min", "max", "sum", "last_reset")
SLOT = timedelta(minutes=5)


class StoredRecorder(_FakeRecorder):
    """Rows per table, upserted with Home Assistant's replace-every-column rule."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, datetime], dict[str, Any]] = {}
        self.units: dict[str, str] = {}
        self.imports: list[tuple[str, str, int]] = []  # (table, statistic_id, rows)
        self.reads: list[tuple[str, set[str], datetime, datetime | None]] = []
        self.read_error: Exception | None = None
        self.start_as_float = False
        # The metadata flags of the last import per series. Effy's own metadata is
        # {"has_mean": True, "has_sum": False}; a series never imported defaults to it.
        self.flags: dict[str, dict[str, bool]] = {}
        self.cleared: list[list[str]] = []  # the id lists of every async_clear_statistics

    @staticmethod
    def _table(table: Any) -> str:
        return "5minute" if table is _history.StatisticsShortTerm else "hour"

    async def async_add_executor_job(self, fn: Callable[..., Any], *args: Any) -> Any:
        return fn(*args)

    def async_import_statistics(self, metadata: Any, stats: Any, table: Any) -> None:
        sid = metadata["statistic_id"]
        self.units[sid] = metadata["unit_of_measurement"]
        self.flags[sid] = {"has_mean": metadata["has_mean"], "has_sum": metadata["has_sum"]}
        self.imports.append((self._table(table), sid, len(stats)))
        for stat in stats:
            self.rows[(self._table(table), sid, stat["start"])] = {
                column: stat.get(column) for column in COLUMNS
            }

    def async_clear_statistics(self, statistic_ids: list[str]) -> None:
        """Home Assistant's ``Recorder.async_clear_statistics``: every row and the metadata go."""
        self.cleared.append(list(statistic_ids))
        for key in [key for key in self.rows if key[1] in statistic_ids]:
            del self.rows[key]
        for statistic_id in statistic_ids:
            self.units.pop(statistic_id, None)
            self.flags.pop(statistic_id, None)

    async def async_block_till_done(self) -> None:
        return None

    # --- Home Assistant's read API over the store ---------------------------------
    def statistics_during_period(
        self,
        _hass: Any,
        start: datetime,
        end: datetime | None,
        statistic_ids: set[str] | None,
        period: str,
        units: Any,
        types: set[str],
    ) -> dict[str, list[dict[str, Any]]]:
        assert units is None  # stored units, no conversion
        self.reads.append((period, set(statistic_ids or ()), start, end))
        if self.read_error is not None:
            raise self.read_error
        # Home Assistant discards the types a series cannot have, silently: no ``sum`` or
        # ``state`` unless the metadata has ``has_sum``, no ``mean``/``min``/``max``
        # unless it has ``has_mean`` (recorder/statistics.py of 2026.10.4, the function
        # that extracts the metadata ids). It is why a stored ``state`` of Effy's rows
        # never came back (TASK-0030 patch 2).
        types = set(types)
        for sid in statistic_ids or ():
            flags = self.flags.get(sid, {"has_mean": True, "has_sum": False})
            if not flags["has_mean"]:
                types -= {"mean", "min", "max"}
            if not flags["has_sum"]:
                types -= {"sum", "state"}
        result: dict[str, list[dict[str, Any]]] = {}
        for (table, sid, ts), row in sorted(self.rows.items(), key=lambda kv: kv[0][2]):
            if table != period or sid not in (statistic_ids or ()):
                continue
            if ts < start or (end is not None and ts >= end):
                continue
            out: dict[str, Any] = {"start": ts.timestamp() if self.start_as_float else ts}
            out.update({column: row.get(column) for column in types})
            result.setdefault(sid, []).append(out)
        return result

    def get_metadata(
        self, _hass: Any, statistic_ids: set[str] | None = None, **_: Any
    ) -> dict[str, tuple[int, dict[str, Any]]]:
        return {
            sid: (1, {"unit_of_measurement": unit})
            for sid, unit in self.units.items()
            if statistic_ids is None or sid in statistic_ids
        }

    def short(self, sid: str) -> dict[datetime, dict[str, Any]]:
        return {ts: row for (t, s, ts), row in self.rows.items() if t == "5minute" and s == sid}

    def hourly(self, sid: str) -> dict[datetime, dict[str, Any]]:
        return {ts: row for (t, s, ts), row in self.rows.items() if t == "hour" and s == sid}


def _install_ha_api(monkeypatch: pytest.MonkeyPatch, recorder: StoredRecorder) -> None:
    names = [
        "homeassistant",
        "homeassistant.components",
        "homeassistant.components.recorder",
        "homeassistant.components.recorder.statistics",
    ]
    modules = {name: ModuleType(name) for name in names}
    stats = modules["homeassistant.components.recorder.statistics"]
    setattr(stats, "statistics_during_period", recorder.statistics_during_period)
    setattr(stats, "get_metadata", recorder.get_metadata)
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)


def _rig(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, StoredRecorder]:
    """The in-memory world, the real writer and read, and a stateful recorder."""
    world = _world()
    _install(monkeypatch, world)
    recorder = StoredRecorder()
    _install_ha_api(monkeypatch, recorder)
    patch_get_recorder(monkeypatch, lambda _hass: recorder)
    monkeypatch.setattr(_history.writer, "_write_recorder_statistics", REAL_WRITE)
    sources = dict(world.units)
    monkeypatch.setattr(
        _reads,
        "_get_statistics_units",
        lambda hass, ids: {**sources, **REAL_UNITS(hass, list(ids))},
    )
    _FrozenDatetime.frozen = NOW
    return world, recorder


async def _recalculate(**kwargs: Any) -> Any:
    return await _history.async_recalculate_history(object(), _opts(), **kwargs)


def _snapshot(recorder: StoredRecorder) -> dict[Any, dict[str, Any]]:
    return {key: dict(row) for key, row in recorder.rows.items()}
