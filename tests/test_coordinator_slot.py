"""
Unit tests for the reduced EffyCoordinator shell (live path disabled,
2026-07-09 — see disabled/README.md) and its slot-timer -> history wiring
(ADR-011).

Covers:
  - _next_slot_trigger_delay (fires SLOT_TIMER_LAG_SECONDS *after* each
    SLOT_MINUTES boundary — see ADR-011 for why this changed from "before")
  - EffyCoordinator's surviving public surface: subscribe/unsubscribe,
    async_setup/async_shutdown scheduling the slot timer, force_refresh()
    as a no-op placeholder.
  - _on_slot_timer: computes the just-finished slot's boundary and hands it
    to history.async_recalculate_slot via hass.async_create_task.

`effy.history` is stubbed out (not the real history.py) before loading
coordinator.py, so these tests exercise coordinator.py's own boundary-
calculation and wiring logic in isolation, without needing the heavy
homeassistant.components.recorder stubbing history.py's real internals
would require (history.py has no dedicated test file of its own for the
same reason — recorder internals are impractical to unit test without a
real HA instance).

LiveReading and everything event-driven moved to
disabled/coordinator_live.py — see disabled/test_coordinator_live.py for
its (currently inactive) test coverage.

Uses the same importlib-by-file-path pattern as test_calculation.py
(ADR-000 §6). HA modules are stubbed before loading so no homeassistant
install is needed.
"""

from __future__ import annotations

import asyncio
import logging
import importlib.util
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from tests.support import role_options
from unittest.mock import MagicMock

import pytest
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from effy.coordinator import EffyCoordinator as EffyCoordinator

# ---------------------------------------------------------------------------
# 1. HA stubs – registered before any effy module is loaded
# ---------------------------------------------------------------------------


def _stub(name: str, **attrs: Any) -> ModuleType:
    m = ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m


_stub("homeassistant")
_stub("homeassistant.config_entries", ConfigEntry=object)
_stub("homeassistant.core", HomeAssistant=object, callback=lambda f: f)
_stub(
    "homeassistant.const",
    EVENT_RECORDER_5MIN_STATISTICS_GENERATED="recorder_5min_statistics_generated",
)
_stub("homeassistant.helpers")
_stub(
    "homeassistant.helpers.event",
    async_call_later=MagicMock(),
    async_track_point_in_utc_time=MagicMock(),
    async_track_state_change_event=MagicMock(),
)

# The store of the loss fit (TASK-0061): what it holds, what was saved (data, delay) and the
# failure the next load raises.
_loss_store: dict[str, Any] = {"data": None, "saves": [], "raise": False}


class _FakeStore:
    def __init__(self, hass: Any, version: int, key: str) -> None:
        self.version, self.key = version, key

    async def async_load(self) -> Any:
        if _loss_store["raise"]:
            _loss_store["raise"] = False
            raise OSError("the store cannot be read")
        return _loss_store["data"]

    def async_delay_save(self, data_func: Callable[[], Any], delay: float = 0) -> None:
        _loss_store["saves"].append((data_func(), delay))


_stub("homeassistant.helpers.storage", Store=_FakeStore)
_stub("homeassistant.components")


class _SensorStateClass:
    TOTAL_INCREASING = "total_increasing"
    TOTAL = "total"
    MEASUREMENT = "measurement"


_stub("homeassistant.components.sensor", SensorStateClass=_SensorStateClass)

# ---------------------------------------------------------------------------
# 2. Load effy modules by file path
# ---------------------------------------------------------------------------

_base = Path(__file__).resolve().parent.parent / "custom_components" / "effy"

_effy_pkg = ModuleType("effy")
_effy_pkg.__path__ = [str(_base)]
_effy_pkg.__package__ = "effy"
sys.modules["effy"] = _effy_pkg


def _load(reg_name: str, filename: str) -> ModuleType:
    path = _base / filename
    spec = importlib.util.spec_from_file_location(reg_name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "effy"
    sys.modules[reg_name] = mod
    setattr(_effy_pkg, filename.replace(".py", ""), mod)
    spec.loader.exec_module(mod)
    return mod


# Stub effy.history BEFORE loading coordinator.py, which does
# `from .history import async_recalculate_recent` — sys.modules is checked
# before the filesystem, so this fake is what coordinator.py gets. See
# module docstring for why the real history.py isn't loaded here.
_history_calls: list[tuple[Any, Any, datetime, Any]] = []
# Configurable by individual tests: what async_recalculate_recent should
# return this call — (written, earliest_touched_slot | None,
# touched_entity_ids, last_values) — last_values maps entity_id ->
# (value, unit) for the last slot written this run (ADR-016).
_history_return_value: list[tuple[int, datetime | None, set[str], dict[str, tuple[float, str]]]] = [
    (0, None, set(), {})
]


# trigger_since each call was made with (ADR-014 Amendment 2026-10-06), kept
# beside _history_calls so that tuple's shape stays what older tests unpack.
_history_trigger_since: list[Any] = []
# (previous_run, now) each recent_trigger_since() call received.
_trigger_since_args: list[tuple[datetime | None, datetime]] = []
# Set by a test to make the next async_recalculate_recent call raise.
_history_raise_next: list[bool] = [False]


# The storage each history function was given (ADR-025): ``(function, storage)``.
_storage_seen: list[tuple[str, Any]] = []
# What happened to the storage and to the history run, in order.
_storage_events: list[str] = []


class _FakeStorage:
    """What ``history.create_storage`` returns here: the calls the coordinator makes."""

    def clear(self) -> None:
        _storage_events.append("clear")

    async def statistics_units(self, entity_ids: list[str]) -> dict[str, str]:
        _delta_flow.append("units")
        return {i: _stored_units[i] for i in entity_ids if i in _stored_units}

    def snapshot(self) -> dict[str, Any]:
        _storage_events.append("snapshot")
        return {"version": 1, "raw": {}, "stats": {}, "anchors": [], "observed": {}}


_created_storage_max_ids: list[Any] = []


def _fake_create_storage(
    hass: Any, *, clock: Any, warn: Any = None, max_ids: Any = ()
) -> _FakeStorage:
    _created_storage_max_ids.append(list(max_ids))
    return _FakeStorage()


# What the real functions return: the four values the tests below describe and, fifth, the PV
# deltas (TASK-0045b), which the coordinator books (TASK-0045d). The fakes append the ones in
# ``_deltas_return`` (empty unless a test sets them) and note the ``delta_skip`` they were given.
_Delta = dict[str, tuple[float, str]]
_RecalcResult = tuple[int, datetime | None, set[str], dict[str, tuple[float, str]], _Delta | None]
_deltas_return: list[_Delta | None] = [{}]
_delta_skip_seen: list[tuple[str, frozenset[str]]] = []
# The noise levels (ADR-030 decision 8) each recalculation of the coordinator was given.
_noise_seen: list[tuple[str, Any]] = []
# The standby estimate (W) the efficiency update and rebuild were given (ADR-018 Amendment
# 2026-12-21).
_standby_estimates_seen: list[tuple[str, Any]] = []


async def _fake_async_recalculate_recent(
    hass: Any,
    entry_options: Any,
    now: datetime,
    energy_reading_cache: Any = None,
    trigger_since: Any = None,
    storage: Any = None,
    delta_skip: frozenset[str] = frozenset(),
    noise: Any = None,
) -> _RecalcResult:
    _storage_seen.append(("recalculate_recent", storage))
    _delta_skip_seen.append(("recent", delta_skip))
    _noise_seen.append(("recent", noise))
    _history_calls.append((hass, entry_options, now, energy_reading_cache))
    _history_trigger_since.append(trigger_since)
    if _job_hook[0] is not None:
        await _job_hook[0]("recent")
    if _history_raise_next[0]:
        _history_raise_next[0] = False
        raise RuntimeError("recorder exploded")
    return (*_history_return_value[0], _deltas_return[0])


def _fake_recent_trigger_since(previous_run: datetime | None, now: datetime) -> datetime:
    _trigger_since_args.append((previous_run, now))
    return _trigger_sentinel()


# The slot job's probe (TASK-0006): results are taken from this list, one per
# call; the last one repeats. ``_probe_calls`` counts the calls.
_probe_results: list[bool] = [True]
_probe_calls: list[datetime] = []
_probe_raise_next: list[bool] = [False]
# A hook a test can set to make the fakes below take time / record overlap.
_job_hook: list[Any] = [None]


async def _fake_async_probe_last_slot_ready(
    hass: Any, entry_options: Any, now: datetime, storage: Any = None
) -> bool:
    _storage_seen.append(("probe_last_slot_ready", storage))
    index = len(_probe_calls)
    _probe_calls.append(now)
    if _probe_raise_next[0]:
        _probe_raise_next[0] = False
        raise RuntimeError("probe exploded")
    return _probe_results[min(index, len(_probe_results) - 1)]


_history_full_calls: list[tuple[Any, Any, Any]] = []
# The extra keywords (the debug export hook) of every history run, and what its export returned.
_export_seen: list[dict[str, Any]] = []
_export_outcomes: list[Any] = []
_history_full_return_value: list[
    tuple[int, datetime | None, set[str], dict[str, tuple[float, str]]]
] = [(0, None, set(), {})]


async def _fake_async_recalculate_history(
    hass: Any,
    entry_options: Any,
    energy_reading_cache: Any = None,
    storage: Any = None,
    delta_skip: frozenset[str] = frozenset(),
    noise: Any = None,
    **extra: Any,
) -> _RecalcResult:
    _storage_seen.append(("recalculate_history", storage))
    _delta_skip_seen.append(("history", delta_skip))
    _noise_seen.append(("history", noise))
    _delta_step("recalculate")
    _history_full_calls.append((hass, entry_options, energy_reading_cache))
    _storage_events.append("history")
    _export_seen.append(extra)
    if _job_hook[0] is not None:
        await _job_hook[0]("history")
    export = extra.get("export")
    if export is not None:
        import effy.debug_export as debug_export

        record = debug_export.ExportRecord()
        record.ran_at = _ts(12, 0, 7)
        record.window_start = _ts(0, 0)
        record.result = {"rows_written": 0, "recalculated_from": None}
        _export_outcomes.append(await export(record))
    return (*_history_full_return_value[0], _deltas_return[0])


_hourly_calls: list[tuple[dict[str, str], datetime, bool]] = []
_options_seen: list[Any] = []  # the entry options each hour rewrite was given (TASK-0046)
_hourly_raise_next: list[bool] = [False]


async def _fake_async_rewrite_hourly(
    hass: Any,
    units: dict[str, str],
    hour_start: datetime,
    storage: Any = None,
    entry_options: Any = None,
    noise: Any = None,
) -> int:
    """Records the call and whether the recalculation lock was held at that moment."""
    _options_seen.append(entry_options)
    _noise_seen.append(("hourly", noise))
    _storage_seen.append(("rewrite_hourly", storage))
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _hourly_calls.append((dict(units), hour_start, lock_held))
    if _job_hook[0] is not None:
        await _job_hook[0]("hourly")
    if _hourly_raise_next[0]:
        _hourly_raise_next[0] = False
        raise RuntimeError("hourly exploded")
    return len(units)


_lock_probe: list[Any] = [None]  # set per test: () -> bool, is the lock held now

# The standby machine's feed (TASK-0005 Stage 2): (options, state, now, lock_held) per call.
_standby_calls: list[tuple[Any, Any, datetime, bool]] = []
_standby_raise_next: list[bool] = [False]


async def _fake_async_update_standby(
    hass: Any,
    entry_options: Any,
    state: Any,
    now: datetime,
    storage: Any = None,
    window: Any = None,
    noise: Any = None,
) -> Any:
    """Records the call and whether the lock was held; returns a state that moved on."""
    _storage_seen.append(("update_standby", storage))
    _noise_seen.append(("update_standby", noise))
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _standby_calls.append((entry_options, state, now, lock_held))
    if _job_hook[0] is not None:
        await _job_hook[0]("standby")
    if _standby_raise_next[0]:
        _standby_raise_next[0] = False
        raise RuntimeError("standby exploded")
    return sys.modules["effy.calculation"].DrainState(estimate=12.0, count=state.count + 1)


# The efficiency machine's feed (TASK-0020): (options, state, now, lock_held) per call.
_efficiency_calls: list[tuple[Any, Any, datetime, bool]] = []
_efficiency_raise_next: list[bool] = [False]


async def _fake_async_update_efficiency(
    hass: Any,
    entry_options: Any,
    state: Any,
    now: datetime,
    storage: Any = None,
    noise: Any = None,
    standby_estimate: Any = None,
) -> Any:
    """Records the call and whether the lock was held; returns a state that moved on."""
    _storage_seen.append(("update_efficiency", storage))
    _noise_seen.append(("update_efficiency", noise))
    _standby_estimates_seen.append(("update_efficiency", standby_estimate))
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _efficiency_calls.append((entry_options, state, now, lock_held))
    if _job_hook[0] is not None:
        await _job_hook[0]("efficiency")
    if _efficiency_raise_next[0]:
        _efficiency_raise_next[0] = False
        raise RuntimeError("efficiency exploded")
    calc = _calc_mod
    moved = calc.EffEstimate(counted_runs=state.charge.counted_runs + 1)
    return calc.RunState(charge=moved, last_slot=now)


# The rebuild after a history recalculation (TASK-0022): (options, now, lock_held).
_rebuild_calls: list[tuple[Any, datetime, bool]] = []
_rebuild_raise_next: list[bool] = [False]


async def _fake_async_rebuild_efficiency(
    hass: Any,
    entry_options: Any,
    now: datetime,
    storage: Any = None,
    noise: Any = None,
    standby_estimate: Any = None,
) -> Any:
    _storage_seen.append(("rebuild_efficiency", storage))
    _noise_seen.append(("rebuild_efficiency", noise))
    _standby_estimates_seen.append(("rebuild_efficiency", standby_estimate))
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _rebuild_calls.append((entry_options, now, lock_held))
    if _job_hook[0] is not None:
        await _job_hook[0]("rebuild")
    if _rebuild_raise_next[0]:
        _rebuild_raise_next[0] = False
        raise RuntimeError("rebuild exploded")
    return _calc_mod.RunState(charge=_calc_mod.EffEstimate(counted_runs=99), last_slot=_ts(1, 0))


# The standby machine's rebuild after the history button (ADR-018 Amendment 2026-11-01):
# (options, now, lock_held) per call.
_rebuild_standby_calls: list[tuple[Any, datetime, bool]] = []
_rebuild_standby_raise_next: list[bool] = [False]
_rebuild_standby_empty_next: list[bool] = [False]  # the next replay counts nothing
_rebuild_standby_references: list[Any] = []  # the ``reference`` each rebuild was handed


async def _fake_async_rebuild_standby(
    hass: Any,
    entry_options: Any,
    now: datetime,
    storage: Any = None,
    reference: Any = None,
    noise: Any = None,
) -> Any:
    _storage_seen.append(("rebuild_standby", storage))
    _noise_seen.append(("rebuild_standby", noise))
    _rebuild_standby_references.append(reference)
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _rebuild_standby_calls.append((entry_options, now, lock_held))
    if _job_hook[0] is not None:
        await _job_hook[0]("rebuild_standby")
    if _rebuild_standby_raise_next[0]:
        _rebuild_standby_raise_next[0] = False
        raise RuntimeError("standby rebuild exploded")
    if _rebuild_standby_empty_next[0]:
        _rebuild_standby_empty_next[0] = False
        return _calc_mod.DrainState(last_slot=_ts(1, 0))
    return _calc_mod.DrainState(estimate=7.0, count=99, last_slot=_ts(1, 0))


# The battery machine's feed (TASK-0025): (options, state, now, lock_held) per call.
_battery_calls: list[tuple[Any, Any, datetime, bool]] = []
# The ``resolution`` each battery feed and rebuild was handed (TASK-0051).
_battery_resolution_seen: list[Any] = []
_battery_raise_next: list[bool] = [False]


def _marked_battery(count: int, **fields: Any) -> Any:
    """A battery state that carries a call counter in the episodes of its first band."""
    bands = (_calc_mod.BandEstimate(episodes=count), *_calc_mod.BatteryState().bands[1:])
    return _calc_mod.BatteryState(bands=bands, **fields)


def _battery_marker(state: Any) -> int:
    return int(state.bands[0].episodes)


async def _fake_async_update_battery(
    hass: Any,
    entry_options: Any,
    state: Any,
    now: datetime,
    storage: Any = None,
    resolution: Any = None,
) -> Any:
    """Records the call and whether the lock was held; returns a state that moved on."""
    _storage_seen.append(("update_battery", storage))
    _battery_resolution_seen.append(resolution)
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _battery_calls.append((entry_options, state, now, lock_held))
    if _job_hook[0] is not None:
        await _job_hook[0]("battery")
    if _battery_raise_next[0]:
        _battery_raise_next[0] = False
        raise RuntimeError("battery exploded")
    return _marked_battery(_battery_marker(state) + 1, last_slot=now)


# The rebuild of the battery machine after a history recalculation: (options, now, lock_held).
_rebuild_battery_calls: list[tuple[Any, datetime, bool]] = []
_rebuild_battery_raise_next: list[bool] = [False]
# The state the next battery rebuild returns instead of the marked one (TASK-0051), if set.
_rebuild_battery_returns: list[Any] = [None]


async def _fake_async_rebuild_battery(
    hass: Any, entry_options: Any, now: datetime, storage: Any = None, resolution: Any = None
) -> Any:
    _storage_seen.append(("rebuild_battery", storage))
    _battery_resolution_seen.append(resolution)
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _rebuild_battery_calls.append((entry_options, now, lock_held))
    if _job_hook[0] is not None:
        await _job_hook[0]("rebuild_battery")
    if _rebuild_battery_raise_next[0]:
        _rebuild_battery_raise_next[0] = False
        raise RuntimeError("battery rebuild exploded")
    if _rebuild_battery_returns[0] is not None:
        return _rebuild_battery_returns[0]
    return _marked_battery(77, last_slot=_ts(1, 0))


# The implicit full recalculation after a change of the formula (TASK-0045e): what the history
# functions it calls return, the order they were called in and the step that fails, if any.
_delta_flow: list[str] = []
_delta_fail_at: list[str | None] = [None]
_delta_read_return: list[Any] = [({}, {})]
_derive_return: list[dict[str, Any]] = [{}]
_rederive_return: list[Any] = [({}, {})]
_stored_units: dict[str, str] = {}
_delta_pause: list[Any] = [None]  # an async callable the first step awaits


_delta_lock: dict[str, bool] = {}  # per step: whether the recorder lock was held (needs the probe)


def _delta_step(name: str) -> None:
    _delta_flow.append(name)
    _delta_lock[name] = _lock_probe[0]() if _lock_probe[0] is not None else False
    if _delta_fail_at[0] == name:
        raise RuntimeError(f"{name} exploded")


async def _fake_async_read_delta_bases(
    hass: Any, entry_options: Any, *, now: Any = None, storage: Any = None
) -> Any:
    _storage_seen.append(("read_delta_bases", storage))
    _delta_step("read")
    if _delta_pause[0] is not None:
        await _delta_pause[0]()
    return _delta_read_return[0]


async def _fake_async_derive_pv_delta_integrals(
    hass: Any, entry_options: Any, *, now: Any = None, storage: Any = None
) -> Any:
    _storage_seen.append(("derive_pv_delta_integrals", storage))
    _delta_step("derive")
    return dict(_derive_return[0])


_household_derive_return: list[dict[str, Any]] = [{}]
_household_derive_calls: list[dict[str, Any]] = []


async def _fake_async_derive_household_integrals(
    hass: Any,
    entry_options: Any,
    *,
    rewrite: bool = False,
    now: Any = None,
    storage: Any = None,
) -> Any:
    """Like the real one without a household import: nothing is recorded and ``{}`` returned,
    so the flow of every entry without household sensors is what it was before TASK-0050."""
    if not entry_options.get("household_import_sensor"):
        return {}
    _household_derive_calls.append({"rewrite": rewrite, "storage": storage})
    _delta_step("household")
    return dict(_household_derive_return[0])


async def _fake_async_rederive_pv_combined(
    hass: Any, entry_options: Any, *, now: Any = None, storage: Any = None
) -> Any:
    _storage_seen.append(("rederive_pv_combined", storage))
    _delta_step("rederive")
    return _rederive_return[0]


# The last recorded values of the estimate sensors (what the recorder still holds of them).
_recorded_means: list[dict[str, float]] = [{}]
_recorded_means_calls: list[datetime] = []
_recorded_means_raise_next: list[bool] = [False]


async def _fake_async_read_last_recorded_means(
    hass: Any, now: datetime, storage: Any = None
) -> dict[str, float]:
    _recorded_means_calls.append(now)
    if _recorded_means_raise_next[0]:
        _recorded_means_raise_next[0] = False
        raise RuntimeError("recorder exploded")
    return dict(_recorded_means[0])


_history_stub = ModuleType("effy.history")


# The learning of the noise levels (TASK-0054): (options, now, reference, lock_held) per call, the
# levels and the fill it returns, and the failure the next call raises.
_noise_calls: list[tuple[Any, datetime, Any, bool]] = []
_noise_return: list[tuple[dict[str, Any], bool]] = [({}, False)]
_noise_raise_next: list[bool] = [False]


async def _fake_async_learn_noise_levels(
    hass: Any, entry_options: Any, now: datetime, storage: Any = None, bursts: Any = None
) -> Any:
    _storage_seen.append(("learn_noise_levels", storage))
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _noise_calls.append((entry_options, now, bursts, lock_held))
    if _noise_raise_next[0]:
        _noise_raise_next[0] = False
        raise RuntimeError("noise exploded")
    levels, complete = _noise_return[0]
    return dict(levels), complete


_history_stub.async_learn_noise_levels = _fake_async_learn_noise_levels  # type: ignore[attr-defined]


# The loss fit (TASK-0061): (options, state, now, standby, levels, lock_held) per feed and
# (options, now, standby, levels, lock_held) per rebuild.
_loss_calls: list[tuple[Any, Any, datetime, Any, Any, bool]] = []
_loss_rebuild_calls: list[tuple[Any, datetime, Any, Any, bool]] = []
_loss_raise_next: list[bool] = [False]
_loss_rebuild_empty_next: list[bool] = [False]  # the next replay has nothing to fit


async def _fake_async_update_loss(
    hass: Any,
    entry_options: Any,
    state: Any,
    now: datetime,
    standby: Any,
    levels: Any,
    window: Any = None,
    storage: Any = None,
) -> Any:
    _storage_seen.append(("update_loss", storage))
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _loss_calls.append((entry_options, state, now, standby, levels, lock_held))
    if _loss_raise_next[0]:
        _loss_raise_next[0] = False
        raise RuntimeError("loss exploded")
    return _calc_mod.LossState(non_pv=_loss_gross(state.non_pv.gross + 1.0), last_slot=now)


def _loss_gross(gross: float, **sums: Any) -> Any:
    """A stage 1 of the loss fit with nothing but ``gross`` (and ``sums``)."""
    return _calc_mod.LossStage(gross=gross, **sums)


async def _fake_async_rebuild_loss(
    hass: Any, entry_options: Any, now: datetime, standby: Any, levels: Any, storage: Any = None
) -> Any:
    _storage_seen.append(("rebuild_loss", storage))
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _loss_rebuild_calls.append((entry_options, now, standby, levels, lock_held))
    if _loss_raise_next[0]:
        _loss_raise_next[0] = False
        raise RuntimeError("loss rebuild exploded")
    calc = _calc_mod
    if _loss_rebuild_empty_next[0]:
        _loss_rebuild_empty_next[0] = False
        return calc.LossState(last_slot=_ts(1, 0))
    stage = _loss_gross(99.0, gram={("a:x", "a:x"): 1.0})
    return calc.LossState(non_pv=stage, last_slot=_ts(1, 0))


# The slots of the offset scoring (TASK-0063): (options, now, reference, lock_held) per call, the
# slots it returns and the failure the next call raises.
_offset_slot_calls: list[tuple[Any, datetime, Any, bool]] = []
_offset_slot_return: list[list[Any]] = [[]]
_offset_slot_raise_next: list[bool] = [False]


async def _fake_async_read_offset_scoring_slots(
    hass: Any,
    entry_options: Any,
    now: datetime,
    storage: Any = None,
    reference: Any = None,
    bursts: Any = None,
) -> list[Any]:
    _storage_seen.append(("read_offset_scoring_slots", storage))
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _offset_slot_calls.append((entry_options, now, reference, lock_held))
    if _offset_slot_raise_next[0]:
        _offset_slot_raise_next[0] = False
        raise RuntimeError("offset slots exploded")
    return list(_offset_slot_return[0])


async def _fake_async_read_pv_scales(
    hass: Any, entry_options: Any, storage: Any = None
) -> dict[str, float]:
    return dict(_pv_scales_return[0])


_pv_scales_return: list[dict[str, float]] = [{}]
_history_stub.async_read_pv_scales = _fake_async_read_pv_scales  # type: ignore[attr-defined]


async def _fake_async_fill_bursts(
    hass: Any, entry_options: Any, state: Any, now: datetime, storage: Any = None, noise: Any = None
) -> Any:
    return state


_history_stub.async_fill_bursts = _fake_async_fill_bursts  # type: ignore[attr-defined]
_history_stub.async_read_offset_scoring_slots = _fake_async_read_offset_scoring_slots  # type: ignore[attr-defined]
_history_stub.async_update_loss = _fake_async_update_loss  # type: ignore[attr-defined]
_history_stub.async_rebuild_loss = _fake_async_rebuild_loss  # type: ignore[attr-defined]


# The live noise-deducted series (TASK-0055): (options, levels, now, lock_held) per call, the last
# values it returns and the failure the next call raises.
_noise_deducted_calls: list[tuple[Any, dict[str, Any], datetime, bool]] = []
_noise_deducted_return: list[dict[str, tuple[float, str]]] = [{}]
_noise_deducted_raise_next: list[bool] = [False]
_noise_deducted_hook: list[Any] = [None]  # awaited with the call's name, for the order of a job


async def _fake_async_update_noise_deducted(
    hass: Any, entry_options: Any, levels: Any, now: datetime, storage: Any = None
) -> dict[str, tuple[float, str]]:
    _storage_seen.append(("update_noise_deducted", storage))
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _noise_deducted_calls.append((entry_options, dict(levels), now, lock_held))
    if _noise_deducted_hook[0] is not None:
        await _noise_deducted_hook[0]("noise_deducted")
    if _noise_deducted_raise_next[0]:
        _noise_deducted_raise_next[0] = False
        raise RuntimeError("noise deducted exploded")
    return dict(_noise_deducted_return[0])


_history_stub.async_update_noise_deducted = _fake_async_update_noise_deducted  # type: ignore[attr-defined]


# The push of the past of that series (TASK-0056): (options, levels, now, force, lock_held) per
# call, and the failure the next call raises.
_noise_push_calls: list[tuple[Any, dict[str, Any], datetime, bool, bool]] = []
_noise_push_raise_next: list[bool] = [False]


async def _fake_async_push_noise_deducted_history(
    hass: Any,
    entry_options: Any,
    levels: Any,
    now: datetime,
    storage: Any = None,
    *,
    force: bool = False,
) -> int:
    _storage_seen.append(("push_noise_deducted_history", storage))
    lock_held = _lock_probe[0]() if _lock_probe[0] is not None else False
    _noise_push_calls.append((entry_options, dict(levels), now, force, lock_held))
    if _noise_deducted_hook[0] is not None:
        await _noise_deducted_hook[0]("noise_push")
    if _noise_push_raise_next[0]:
        _noise_push_raise_next[0] = False
        raise RuntimeError("noise push exploded")
    return 0


_history_stub.async_push_noise_deducted_history = _fake_async_push_noise_deducted_history  # type: ignore[attr-defined]
_history_stub.async_read_last_recorded_means = _fake_async_read_last_recorded_means  # type: ignore[attr-defined]
_history_stub.async_read_delta_bases = _fake_async_read_delta_bases  # type: ignore[attr-defined]
_history_stub.async_derive_pv_delta_integrals = _fake_async_derive_pv_delta_integrals  # type: ignore[attr-defined]
_history_stub.async_rederive_pv_combined = _fake_async_rederive_pv_combined  # type: ignore[attr-defined]
_history_stub.async_derive_household_integrals = _fake_async_derive_household_integrals  # type: ignore[attr-defined]
_history_stub.async_rewrite_hourly = _fake_async_rewrite_hourly  # type: ignore[attr-defined]
_history_stub.async_update_standby = _fake_async_update_standby  # type: ignore[attr-defined]
_history_stub.async_update_efficiency = _fake_async_update_efficiency  # type: ignore[attr-defined]
_history_stub.async_rebuild_efficiency = _fake_async_rebuild_efficiency  # type: ignore[attr-defined]
_history_stub.async_rebuild_standby = _fake_async_rebuild_standby  # type: ignore[attr-defined]
_history_stub.async_update_battery = _fake_async_update_battery  # type: ignore[attr-defined]
_history_stub.async_rebuild_battery = _fake_async_rebuild_battery  # type: ignore[attr-defined]
_history_stub.async_probe_last_slot_ready = _fake_async_probe_last_slot_ready  # type: ignore[attr-defined]
_history_stub.async_recalculate_history = _fake_async_recalculate_history  # type: ignore[attr-defined]
_history_stub.async_recalculate_recent = _fake_async_recalculate_recent  # type: ignore[attr-defined]
_history_stub.recent_trigger_since = _fake_recent_trigger_since  # type: ignore[attr-defined]
_history_stub.create_storage = _fake_create_storage  # type: ignore[attr-defined]
_history_stub._local_tz = lambda hass: ZoneInfo(hass.config.time_zone)  # type: ignore[attr-defined]
_history_stub.__package__ = "effy"
sys.modules["effy.history"] = _history_stub
_effy_pkg.history = _history_stub  # type: ignore[attr-defined]

_calc_mod = _load("effy.calculation", "calculation.py")  # the copy the coordinator uses
_load("effy.sensor_utils", "sensor_utils.py")
_coord_mod = _load("effy.coordinator", "coordinator.py")

if not TYPE_CHECKING:
    EffyCoordinator = _coord_mod.EffyCoordinator
_next_slot_trigger_delay = _coord_mod._next_slot_trigger_delay
SLOT_MINUTES = _coord_mod.SLOT_MINUTES
SLOT_TIMER_LAG_SECONDS = _coord_mod.SLOT_TIMER_LAG_SECONDS


def _ts(h: int, m: int, s: int = 0) -> datetime:
    return datetime(2024, 1, 1, h, m, s, tzinfo=timezone.utc)


def _trigger_sentinel() -> datetime:
    """What the fake recent_trigger_since returns: a fixed, recognisable value,
    so the tests prove the coordinator forwards *its* result instead of
    re-deriving it (the real policy is tested in
    test_history_recent_equivalence.py)."""
    return _ts(0, 0)


# ---------------------------------------------------------------------------
# _next_slot_trigger_delay — fires LAG_SECONDS *after* each boundary (ADR-011)
# ---------------------------------------------------------------------------


class TestNextSlotTriggerDelay:
    def test_delay_at_boundary_itself(self) -> None:
        # Exactly on a boundary -> trigger point (boundary + 5s) is still ahead.
        now = _ts(10, 0, 0)
        assert _next_slot_trigger_delay(now) == pytest.approx(5.0)

    def test_delay_just_before_trigger_point(self) -> None:
        now = _ts(10, 0, 4)
        assert _next_slot_trigger_delay(now) == pytest.approx(1.0)

    def test_delay_exactly_at_trigger_point_skips_to_next_slot(self) -> None:
        # now == boundary + 5s: this slot's own trigger point has arrived/passed
        # -> skip forward to the following slot's trigger, not delay=0.
        now = _ts(10, 0, 5)
        assert _next_slot_trigger_delay(now) == pytest.approx(300.0)

    def test_delay_mid_slot_skips_to_next_slot(self) -> None:
        now = _ts(10, 2, 30)
        assert _next_slot_trigger_delay(now) == pytest.approx(155.0)

    def test_custom_slot_and_lag(self) -> None:
        now = _ts(10, 0, 0)
        assert _next_slot_trigger_delay(now, slot_minutes=1, lag_seconds=2) == pytest.approx(2.0)

    def test_uses_shared_slot_minutes_constant(self) -> None:
        """SLOT_MINUTES must be the same 5-minute grid as the history path
        (sensor_utils.SLOT_MINUTES) -- not a separately invented interval."""
        assert SLOT_MINUTES == 5
        assert SLOT_TIMER_LAG_SECONDS == 5


# ---------------------------------------------------------------------------
# EffyCoordinator shell (live path disabled)
# ---------------------------------------------------------------------------


class _FakeEntry:
    def __init__(
        self, input_ids: list[str], output_ids: list[str], bms_ids: list[str] | None = None
    ) -> None:
        self.options = role_options(input_ids, bms_ids or [], output_ids)
        self.entry_id = "01HZXYENTRYID"
        self.data: dict[str, Any] = {}


class _FakeBus:
    def __init__(self) -> None:
        self.listeners: list[tuple[str, Any]] = []
        self.unsubscribed: list[tuple[str, Any]] = []

    def async_listen(self, event_type: str, listener: Any) -> Any:
        self.listeners.append((event_type, listener))

        def _unsub() -> None:
            self.unsubscribed.append((event_type, listener))

        return _unsub


class _FakeConfig:
    def __init__(self) -> None:
        self.directory = "."
        self.time_zone = "Europe/Berlin"

    def path(self, *parts: str) -> str:
        import os

        return os.path.join(self.directory, *parts)


class _FakeConfigEntries:
    """``hass.config_entries``: ``async_update_entry`` as the entry data is stored."""

    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []
        self.fail = False

    def async_update_entry(self, entry: Any, *, data: Any = None, options: Any = None) -> bool:
        if self.fail:
            raise RuntimeError("the entry cannot be stored")
        self.updates.append({"data": data, "options": options})
        if data is not None:
            entry.data = data
        if options is not None:
            entry.options = options
        return True


class _FakeHass:
    def __init__(self) -> None:
        self.bus = _FakeBus()
        self.config = _FakeConfig()
        self.config_entries = _FakeConfigEntries()

    def async_create_task(self, coro: Any) -> asyncio.Task[Any]:
        return asyncio.ensure_future(coro)

    async def async_add_executor_job(self, func: Callable[..., Any], *args: Any) -> Any:
        return func(*args)


class TestEffyCoordinatorShell:
    def _coordinator(self) -> EffyCoordinator:
        entry = _FakeEntry(["sensor.pv"], ["sensor.grid_export"])
        return EffyCoordinator(_FakeHass(), entry)

    def test_stores_input_and_output_ids(self) -> None:
        coord = self._coordinator()
        assert coord._input_ids == ["sensor.pv"]
        assert coord._output_ids == ["sensor.grid_export"]

    def test_exposes_the_two_input_roles_and_the_mixed_pool(self) -> None:
        entry = _FakeEntry(["sensor.pv_a", "sensor.pv_b"], ["sensor.out"], ["sensor.bms"])
        coord = EffyCoordinator(_FakeHass(), entry)
        assert coord.pv_input_ids == ["sensor.pv_a", "sensor.pv_b"]
        assert coord.bms_input_ids == ["sensor.bms"]
        assert coord._input_ids == ["sensor.pv_a", "sensor.pv_b", "sensor.bms"]
        coord.pv_input_ids.append("sensor.other")  # a copy: the coordinator is unaffected
        assert coord.pv_input_ids == ["sensor.pv_a", "sensor.pv_b"]

    def test_exposes_one_accessor_per_counter_role(self) -> None:
        entry = _FakeEntry(
            ["sensor.pv"],
            ["sensor.charge", "sensor.export"],
            ["sensor.grid_in", "sensor.discharge"],
        )
        coord = EffyCoordinator(_FakeHass(), entry)
        assert coord.grid_import_id == "sensor.grid_in"
        assert coord.discharge_id == "sensor.discharge"
        assert coord.charge_id == "sensor.charge"
        assert coord.grid_export_id == "sensor.export"
        assert coord.bms_input_ids == ["sensor.grid_in", "sensor.discharge"]
        assert coord._output_ids == ["sensor.charge", "sensor.export"]
        assert coord._input_ids == ["sensor.pv", "sensor.grid_in", "sensor.discharge"]

    def test_exposes_the_eps_sensor_and_it_is_the_last_input_only(self) -> None:
        entry = _FakeEntry(["sensor.pv"], ["sensor.charge"], ["sensor.grid_in"])
        assert EffyCoordinator(_FakeHass(), entry).eps_id is None  # unset: nothing changes
        entry.options["eps_sensor"] = "sensor.eps"
        coord = EffyCoordinator(_FakeHass(), entry)
        assert coord.eps_id == "sensor.eps"
        assert coord._input_ids == ["sensor.pv", "sensor.grid_in", "sensor.eps"]
        assert coord._output_ids == ["sensor.charge"]
        assert coord.bms_input_ids == ["sensor.grid_in"]  # no BMS input: the standby is unaffected
        assert coord.pv_input_ids == ["sensor.pv"]

    def test_exposes_the_additional_sensors_and_they_are_in_no_input_or_output_list(self) -> None:
        """ADR-028: a series each, no role. A copy, so the caller cannot change the options."""
        entry = _FakeEntry(["sensor.pv"], ["sensor.charge"], ["sensor.grid_in"])
        assert EffyCoordinator(_FakeHass(), entry).additional_ids == []  # unset: nothing changes
        entry.options["additional_sensors"] = ["sensor.house_grid", "sensor.house_power"]
        coord = EffyCoordinator(_FakeHass(), entry)
        assert coord.additional_ids == ["sensor.house_grid", "sensor.house_power"]
        coord.additional_ids.append("sensor.x")
        assert coord.additional_ids == ["sensor.house_grid", "sensor.house_power"]
        assert coord._input_ids == ["sensor.pv", "sensor.grid_in"]
        assert coord._output_ids == ["sensor.charge"]

    def test_exposes_the_household_sensors_and_they_are_in_no_input_or_output_list(self) -> None:
        """ADR-029: a series each, no role in any formula. ``household_ids`` is a copy."""
        entry = _FakeEntry(["sensor.pv"], ["sensor.charge"], ["sensor.grid_in"])
        bare = EffyCoordinator(_FakeHass(), entry)
        assert (bare.household_import_id, bare.household_export_id) == (None, None)
        assert bare.household_ids == []  # unset: nothing changes
        entry.options["household_import_sensor"] = "sensor.house_in"
        entry.options["household_export_sensor"] = "sensor.house_out"
        coord = EffyCoordinator(_FakeHass(), entry)
        assert coord.household_import_id == "sensor.house_in"
        assert coord.household_export_id == "sensor.house_out"
        assert coord.household_ids == ["sensor.house_in", "sensor.house_out"]
        coord.household_ids.append("sensor.x")
        assert coord.household_ids == ["sensor.house_in", "sensor.house_out"]
        assert coord._input_ids == ["sensor.pv", "sensor.grid_in"]
        assert coord._output_ids == ["sensor.charge"]
        assert coord.additional_ids == []

    def test_a_household_export_without_an_import_is_no_household_sensor(self) -> None:
        entry = _FakeEntry(["sensor.pv"], ["sensor.charge"], ["sensor.grid_in"])
        entry.options["household_export_sensor"] = "sensor.house_out"
        coord = EffyCoordinator(_FakeHass(), entry)
        assert coord.household_export_id is None and coord.household_ids == []

    def test_an_unset_role_has_no_entity_and_the_standby_sensor_follows_the_bms_inputs(
        self,
    ) -> None:
        pv_only = EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.export"]))
        assert pv_only.grid_import_id is None and pv_only.discharge_id is None
        assert pv_only.charge_id == "sensor.export" and pv_only.grid_export_id is None
        assert pv_only.standby_enabled is False
        for bms in (["sensor.g"], ["sensor.g", "sensor.d"]):
            with_bms = EffyCoordinator(_FakeHass(), _FakeEntry([], ["sensor.c"], bms))
            assert with_bms.standby_enabled is True
        only_discharge = _FakeEntry([], ["sensor.c"])
        only_discharge.options["discharge_sensor"] = "sensor.d"
        coord = EffyCoordinator(_FakeHass(), only_discharge)
        assert coord.standby_enabled is True and coord.grid_import_id is None
        assert coord.discharge_id == "sensor.d"

    def test_subscribe_registers_and_unsubscribe_removes(self) -> None:
        coord = self._coordinator()
        calls: list[object] = []
        unsub = coord.subscribe("sensor.effy_pv", calls.append)
        assert "sensor.effy_pv" in coord._subscribers
        unsub()
        assert "sensor.effy_pv" not in coord._subscribers

    def test_async_setup_schedules_slot_timer(self) -> None:
        coord = self._coordinator()
        assert coord._unsub_slot_timer is None
        coord.async_setup()
        assert coord._unsub_slot_timer is not None

    def test_async_shutdown_cancels_slot_timer(self) -> None:
        coord = self._coordinator()
        coord.async_setup()
        cancelled: list[bool] = []
        coord._unsub_slot_timer = lambda: cancelled.append(True)
        coord.async_shutdown()
        assert cancelled == [True]
        assert coord._unsub_slot_timer is None

    def test_shutdown_without_a_setup_does_nothing(self) -> None:
        """Unloading an entry whose setup never ran (or failed) must not raise."""
        coord = self._coordinator()
        coord.async_shutdown()
        assert coord._unsub_recorder_event is None and coord._unsub_slot_timer is None
        assert coord._slot_job_task is None

    def test_a_second_shutdown_releases_nothing_twice(self) -> None:
        coord = self._coordinator()
        coord.async_setup()
        timer_calls: list[bool] = []
        coord._unsub_slot_timer = lambda: timer_calls.append(True)
        coord.async_shutdown()
        coord.async_shutdown()
        assert timer_calls == [True]
        assert len(coord._hass.bus.unsubscribed) == 1  # the recorder listener, once

    def test_shutdown_releases_whichever_of_the_two_is_still_held(self) -> None:
        for held in ("recorder_event", "slot_timer"):
            coord = self._coordinator()
            released: list[str] = []
            if held == "recorder_event":
                coord._unsub_recorder_event = lambda: released.append("recorder_event")
            else:
                coord._unsub_slot_timer = lambda: released.append("slot_timer")
            coord.async_shutdown()
            assert released == [held]

    def test_an_entity_update_subscription_ends_with_its_unsubscribe(self) -> None:
        """After the unsubscribe a recalculation no longer pushes to the entity (it was
        removed); the other subscribers are untouched."""
        coord = self._coordinator()
        gone: list[tuple[Any, Any]] = []
        kept: list[tuple[Any, Any]] = []
        unsub = coord.subscribe_updates("sensor.effy_a", lambda v, u: gone.append((v, u)))
        coord.subscribe_updates("sensor.effy_b", lambda v, u: kept.append((v, u)))
        last = {"sensor.effy_a": (1.0, "W"), "sensor.effy_b": (2.0, "W")}

        coord.notify_updated(["sensor.effy_a", "sensor.effy_b"], last)
        unsub()
        unsub()  # the entity may be removed and the entry unloaded: harmless twice
        coord.notify_updated(["sensor.effy_a", "sensor.effy_b"], last)

        assert gone == [(1.0, "W")]
        assert kept == [(2.0, "W"), (2.0, "W")]

    def test_the_recalculated_from_unsubscribe_is_harmless_twice(self) -> None:
        coord = self._coordinator()
        first: list[datetime] = []
        second: list[datetime] = []
        unsub = coord.subscribe_recalculated_from(first.append)
        coord.subscribe_recalculated_from(second.append)
        unsub()
        unsub()
        coord.set_recalculated_from(_ts(11, 0, 0))
        assert first == [] and second == [_ts(11, 0, 0)]

    def test_force_refresh_does_not_raise(self) -> None:
        """No-op placeholder while disabled — must be safe for sensor.py's
        unconditional call on platform setup."""
        coord = self._coordinator()
        coord.force_refresh()  # must not raise

    def test_subscribe_recalculated_from_and_unsubscribe(self) -> None:
        coord = self._coordinator()
        received: list[datetime] = []
        unsub = coord.subscribe_recalculated_from(received.append)

        coord.set_recalculated_from(_ts(11, 0, 0))
        assert received == [_ts(11, 0, 0)]
        assert coord.recalculated_from == _ts(11, 0, 0)

        unsub()
        coord.set_recalculated_from(_ts(12, 0, 0))
        assert received == [_ts(11, 0, 0)]  # no new callback after unsub
        assert coord.recalculated_from == _ts(12, 0, 0)  # state still updates

    @pytest.mark.asyncio
    async def test_on_slot_timer_reschedules(self) -> None:
        coord = self._coordinator()
        coord.async_setup()
        call_count_before = _coord_mod.async_call_later.call_count
        coord._on_slot_timer(None)  # the watchdog always reschedules itself
        await asyncio.sleep(0)  # let a scheduled task run
        assert coord._unsub_slot_timer is not None
        assert _coord_mod.async_call_later.call_count == call_count_before + 1

    @pytest.mark.asyncio
    async def test_slot_job_calls_recalculate_recent_with_current_time(self) -> None:
        """coordinator.py no longer computes slot boundaries itself
        (ADR-012) -- it hands the raw current time to
        async_recalculate_recent, which determines the affected range
        dynamically."""
        _history_calls.clear()
        coord = self._coordinator()
        coord.async_setup()

        before = datetime.now(timezone.utc)
        coord._on_recorder_statistics(None)  # the first job waits for the recorder (TASK-0007a)
        await asyncio.sleep(0)  # let the scheduled task actually run
        after = datetime.now(timezone.utc)

        assert len(_history_calls) == 1
        hass_arg, options_arg, now_arg, cache_arg = _history_calls[0]
        assert hass_arg is coord._hass
        assert options_arg is coord._entry.options
        assert before <= now_arg <= after

    @pytest.mark.asyncio
    async def test_slot_job_passes_its_own_energy_reading_cache(self) -> None:
        """The coordinator's volatile last-known-valid-reading cache
        (ADR-015) must be passed through to async_recalculate_recent by
        reference, so history.py's updates to it persist across cycles."""
        _history_calls.clear()
        coord = self._coordinator()
        coord.async_setup()

        coord._on_recorder_statistics(None)  # the first job waits for the recorder (TASK-0007a)
        await asyncio.sleep(0)

        assert len(_history_calls) == 1
        _hass_arg, _options_arg, _now_arg, cache_arg = _history_calls[0]
        assert cache_arg is coord.last_valid_energy_readings

    @pytest.mark.asyncio
    async def test_slot_job_reports_earliest_touched_slot(self) -> None:
        """When async_recalculate_recent finds something to write, the
        returned earliest-touched-slot must be pushed to
        set_recalculated_from (ADR-012)."""
        _history_calls.clear()
        earliest = _ts(10, 0, 0)
        _history_return_value[0] = (
            3,
            earliest,
            {"sensor.effy_pv_roof"},
            {"sensor.effy_pv_roof": (42.0, "W")},
        )
        try:
            coord = self._coordinator()
            coord.async_setup()
            received: list[datetime] = []
            coord.subscribe_recalculated_from(received.append)

            coord._on_recorder_statistics(None)  # the first job waits for the recorder (TASK-0007a)
            await asyncio.sleep(0)

            assert coord.recalculated_from == earliest
            assert received == [earliest]
        finally:
            _history_return_value[0] = (0, None, set(), {})

    @pytest.mark.asyncio
    async def test_slot_job_pushes_last_value_to_touched_entities_only(self) -> None:
        """After a recalculation, only entities in touched_entity_ids get
        a notify_updated push -- an untouched subscriber is left alone --
        and that push carries the entity's last-written-slot (value, unit)
        rather than a hardcoded "unknown" (ADR-016)."""
        _history_calls.clear()
        _history_return_value[0] = (
            3,
            _ts(10, 0, 0),
            {"sensor.effy_pv_roof"},
            {"sensor.effy_pv_roof": (123.456, "W")},
        )
        try:
            coord = self._coordinator()
            coord.async_setup()
            touched_pushes: list[tuple[float | None, str | None]] = []
            untouched_pushes: list[tuple[float | None, str | None]] = []
            coord.subscribe_updates(
                "sensor.effy_pv_roof", lambda v, u: touched_pushes.append((v, u))
            )
            coord.subscribe_updates(
                "sensor.effy_pv_roof_power", lambda v, u: untouched_pushes.append((v, u))
            )

            coord._on_recorder_statistics(None)  # the first job waits for the recorder (TASK-0007a)
            await asyncio.sleep(0)

            assert touched_pushes == [(123.456, "W")]
            assert untouched_pushes == []
        finally:
            _history_return_value[0] = (0, None, set(), {})

    @pytest.mark.asyncio
    async def test_notify_updated_falls_back_to_none_for_missing_last_value(self) -> None:
        """A touched entity_id absent from last_values (shouldn't normally
        happen -- both come from the same recalculation call) gets a
        defensive (None, None) push rather than a KeyError (ADR-016)."""
        _history_calls.clear()
        _history_return_value[0] = (1, _ts(10, 0, 0), {"sensor.effy_pv_roof"}, {})
        try:
            coord = self._coordinator()
            coord.async_setup()
            pushes: list[tuple[float | None, str | None]] = []
            coord.subscribe_updates("sensor.effy_pv_roof", lambda v, u: pushes.append((v, u)))

            coord._on_recorder_statistics(None)  # the first job waits for the recorder (TASK-0007a)
            await asyncio.sleep(0)

            assert pushes == [(None, None)]
        finally:
            _history_return_value[0] = (0, None, set(), {})

    @pytest.mark.asyncio
    async def test_slot_job_does_not_touch_recalculated_from_when_nothing_written(
        self,
    ) -> None:
        """If async_recalculate_recent returns None (nothing to write this
        cycle), recalculated_from must stay whatever it was -- not get
        reset to None."""
        _history_calls.clear()
        _history_return_value[0] = (0, None, set(), {})
        coord = self._coordinator()
        coord.recalculated_from = _ts(9, 0, 0)  # pre-existing value
        coord.async_setup()

        coord._on_recorder_statistics(None)  # the first job waits for the recorder (TASK-0007a)
        await asyncio.sleep(0)

        assert coord.recalculated_from == _ts(9, 0, 0)  # unchanged

    @pytest.mark.asyncio
    async def test_trigger_since_follows_the_last_completed_cycle(self) -> None:
        """ADR-014 Amendment 2026-10-06: the coordinator remembers the end
        time of the last *completed* cycle and asks history.py for the
        matching trigger_since; the first cycle of a session has none."""
        _history_calls.clear()
        _history_trigger_since.clear()
        _trigger_since_args.clear()
        _history_raise_next[0] = False
        coord = self._coordinator()
        assert coord._last_recent_run is None

        await coord._async_recalculate_recent_and_report()
        await coord._async_recalculate_recent_and_report()

        (_, now1), (previous2, now2) = _trigger_since_args[0], _trigger_since_args[1]
        assert _trigger_since_args[0][0] is None  # first cycle: nothing known
        assert previous2 == now1  # second cycle: the first one's end time
        assert coord._last_recent_run == now2
        assert _history_trigger_since == [_trigger_sentinel(), _trigger_sentinel()]

    @pytest.mark.asyncio
    async def test_failed_cycle_does_not_advance_the_marker(self) -> None:
        """A cycle that raised never applied anything, so the next one must
        still reach back over it."""
        _history_calls.clear()
        _trigger_since_args.clear()
        _history_raise_next[0] = False
        coord = self._coordinator()

        await coord._async_recalculate_recent_and_report()
        good = coord._last_recent_run
        assert good is not None

        _history_raise_next[0] = True
        with pytest.raises(RuntimeError):
            await coord._async_recalculate_recent_and_report()
        assert coord._last_recent_run == good  # unchanged by the failed cycle

        await coord._async_recalculate_recent_and_report()
        assert _trigger_since_args[2][0] == good  # still reaches back over the failure

    @pytest.mark.asyncio
    async def test_marker_never_moves_backwards_when_cycles_overlap(self) -> None:
        coord = self._coordinator()
        later = _ts(23, 59) + timedelta(days=365 * 100)  # far in the future
        coord._last_recent_run = later  # as if a newer cycle had already finished
        await coord._async_recalculate_recent_and_report()  # an older one finishes now
        assert coord._last_recent_run == later

    def test_marker_is_in_memory_only(self) -> None:
        """A new coordinator (= a Home Assistant start) knows nothing."""
        assert self._coordinator()._last_recent_run is None


# ---------------------------------------------------------------------------
# Recorder-synchronized slot trigger (TASK-0006, as Shady's TASK-0041)
# ---------------------------------------------------------------------------

_EVENT = "recorder_5min_statistics_generated"


@pytest.fixture
def fresh_slot_job() -> Any:
    """Fresh slot-job fakes for one test; a module takes it with ``usefixtures``."""
    _reset_slot_job_fakes()
    yield
    _lock_probe[0] = None


def _reset_slot_job_fakes() -> None:
    _storage_seen.clear()
    _storage_events.clear()
    _hourly_calls.clear()
    _options_seen.clear()
    _hourly_raise_next[0] = False
    _standby_calls.clear()
    _standby_raise_next[0] = False
    _efficiency_calls.clear()
    _efficiency_raise_next[0] = False
    _rebuild_calls.clear()
    _rebuild_standby_calls.clear()
    _rebuild_standby_raise_next[0] = False
    _rebuild_standby_empty_next[0] = False
    _rebuild_standby_references.clear()
    _recorded_means[0] = {}
    _recorded_means_calls.clear()
    _recorded_means_raise_next[0] = False
    _battery_calls.clear()
    _battery_resolution_seen.clear()
    _battery_raise_next[0] = False
    _rebuild_battery_calls.clear()
    _rebuild_battery_raise_next[0] = False
    _rebuild_battery_returns[0] = None
    _noise_calls.clear()
    _noise_return[0] = ({}, False)
    _noise_raise_next[0] = False
    _offset_slot_calls.clear()
    _offset_slot_return[0] = []
    _offset_slot_raise_next[0] = False
    _loss_calls.clear()
    _loss_rebuild_calls.clear()
    _loss_raise_next[0] = False
    _loss_rebuild_empty_next[0] = False
    _loss_store.update({"data": None, "saves": [], "raise": False})
    _noise_deducted_calls.clear()
    _noise_deducted_return[0] = {}
    _noise_deducted_raise_next[0] = False
    _noise_deducted_hook[0] = None
    _noise_push_calls.clear()
    _noise_push_raise_next[0] = False
    _history_calls.clear()
    _history_full_calls.clear()
    _delta_skip_seen.clear()
    _noise_seen.clear()
    _standby_estimates_seen.clear()
    _deltas_return[0] = {}
    _delta_flow.clear()
    _delta_lock.clear()
    _delta_fail_at[0] = None
    _delta_read_return[0] = ({}, {})
    _derive_return[0] = {}
    _rederive_return[0] = ({}, {})
    _household_derive_return[0] = {}
    _household_derive_calls.clear()
    _stored_units.clear()
    _delta_pause[0] = None
    _export_seen.clear()
    _export_outcomes.clear()
    _probe_calls.clear()
    _probe_results[:] = [True]
    _probe_raise_next[0] = False
    _history_raise_next[0] = False
    _job_hook[0] = None
    _history_return_value[0] = (0, None, set(), {})
    _history_full_return_value[0] = (0, None, set(), {})


class _SlotCoordinatorBase:
    def _coordinator(self) -> EffyCoordinator:
        _reset_slot_job_fakes()
        coord = EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.grid_export"]))
        coord._probe_interval = timedelta(milliseconds=1)
        return coord

    @staticmethod
    async def _drain(coord: EffyCoordinator) -> None:
        task = getattr(coord, "_slot_job_task", None)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        else:  # no slot job (pre-change code): just let the scheduled work run
            await asyncio.sleep(0.05)


class TestRecorderEventSubscription(_SlotCoordinatorBase):
    def test_setup_subscribes_to_the_recorder_event(self) -> None:
        coord = self._coordinator()
        coord.async_setup()
        bus = coord._hass.bus
        assert [e for e, _ in bus.listeners] == [_EVENT]
        assert bus.listeners[0][1] == coord._on_recorder_statistics

    def test_shutdown_unsubscribes_and_cancels_the_in_flight_job(self) -> None:
        async def run() -> None:
            coord = self._coordinator()
            _probe_results[:] = [False]  # the job keeps probing
            coord._probe_interval = timedelta(seconds=30)
            coord.async_setup()
            coord._on_recorder_statistics(None)
            await asyncio.sleep(0)
            task = coord._slot_job_task
            assert task is not None and not task.done()
            coord.async_shutdown()
            await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled()
            assert coord._hass.bus.unsubscribed == coord._hass.bus.listeners
            assert _history_calls == []  # a shut-down job never runs its body

        asyncio.run(run())

    def test_handler_is_a_plain_callback_that_only_schedules(self) -> None:
        async def run() -> None:
            coord = self._coordinator()
            coord.async_setup()
            result = coord._on_recorder_statistics(None)
            assert result is None  # not a coroutine
            assert not asyncio.iscoroutinefunction(coord._on_recorder_statistics)
            assert _history_calls == [] and _probe_calls == []  # nothing ran inline
            await self._drain(coord)
            assert len(_history_calls) == 1

        asyncio.run(run())


class TestSlotJob(_SlotCoordinatorBase):
    @pytest.mark.asyncio
    async def test_probes_until_the_slot_is_readable_then_runs_the_body_once(self) -> None:
        coord = self._coordinator()
        _probe_results[:] = [False, False, True]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert len(_probe_calls) == 3
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_runs_the_body_anyway_after_max_probes(self) -> None:
        coord = self._coordinator()
        _probe_results[:] = [False]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert len(_probe_calls) == 1 + coord._max_probes  # first read + retries
        assert len(_history_calls) == 1  # a sensor that never delivers never blocks

    @pytest.mark.asyncio
    async def test_a_failing_probe_does_not_stop_the_body(self) -> None:
        coord = self._coordinator()
        _probe_raise_next[0] = True
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_duplicate_trigger_for_the_same_slot_runs_the_body_once(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        coord._on_recorder_statistics(None)  # duplicate event
        coord._on_slot_timer(_ts(10, 0, 15))  # watchdog right after an event
        await self._drain(coord)
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_a_newer_event_ends_a_still_probing_job_without_its_body(self) -> None:
        coord = self._coordinator()
        _probe_results[:] = [False, False, False, False, False, False, True]
        coord._probe_interval = timedelta(milliseconds=20)
        coord._now = lambda: _ts(10, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        first = coord._slot_job_task
        await asyncio.sleep(0.005)  # the first job is probing
        coord._now = lambda: _ts(10, 5, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)  # the next slot arrived
        assert first is not None
        await asyncio.gather(first, return_exceptions=True)
        await self._drain(coord)
        assert len(_history_calls) == 1  # only the newer job ran its body

    @pytest.mark.asyncio
    async def test_a_job_that_started_its_body_is_not_cancelled_by_a_newer_event(self) -> None:
        coord = self._coordinator()
        started = asyncio.Event()
        release = asyncio.Event()

        async def hook(_which: str) -> None:
            started.set()
            await release.wait()

        _job_hook[0] = hook
        coord._now = lambda: _ts(10, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        first = coord._slot_job_task
        await started.wait()
        coord._now = lambda: _ts(10, 5, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        release.set()
        assert first is not None
        await asyncio.gather(first, return_exceptions=True)
        assert not first.cancelled()
        await self._drain(coord)
        assert len(_history_calls) == 2  # both bodies ran, one after the other


class TestWatchdog(_SlotCoordinatorBase):
    @pytest.mark.asyncio
    async def test_starts_a_job_when_none_was_ever_started(self) -> None:
        coord = self._coordinator()
        coord._on_slot_timer(_ts(10, 0, 5))
        await self._drain(coord)
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_does_not_start_a_job_while_the_event_keeps_arriving(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        coord._on_slot_timer(_ts(10, 5, 5))  # 4 min 55 s after the job: < WATCHDOG
        coord._on_slot_timer(_ts(10, 5, 5))
        await self._drain(coord)
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_starts_a_job_when_the_event_has_been_silent_for_the_watchdog(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        coord._now = lambda: _ts(10, 10, 5)  # type: ignore[method-assign]
        coord._on_slot_timer(_ts(10, 10, 5))  # 9 min 55 s of silence
        await self._drain(coord)
        assert len(_history_calls) == 2

    @pytest.mark.asyncio
    async def test_the_wall_clock_timer_keeps_rescheduling(self) -> None:
        coord = self._coordinator()
        coord.async_setup()
        before = _coord_mod.async_call_later.call_count
        coord._on_slot_timer(_ts(10, 0, 5))
        await self._drain(coord)
        assert _coord_mod.async_call_later.call_count == before + 1

    def test_defaults_are_shadys(self) -> None:
        assert _coord_mod.PROBE_INTERVAL == timedelta(seconds=1)
        assert _coord_mod.MAX_PROBES == 5
        assert _coord_mod.WATCHDOG == timedelta(minutes=6)


class TestSimulatedRecorderCompileTiming(_SlotCoordinatorBase):
    """Written first, against the pre-change code: the recorder compiles a
    slot 10 s after its boundary and the data becomes readable a moment after
    the event. The body must never run before the last completed slot's
    power-family statistic is readable."""

    @pytest.mark.asyncio
    async def test_body_runs_only_once_the_last_slot_is_readable(self) -> None:
        coord = self._coordinator()
        coord._probe_interval = timedelta(milliseconds=4)  # 5 retries outlast the 10 ms commit
        readable = {"slot": False}
        seen_at_body: list[bool] = []

        async def probe(hass: Any, options: Any, now: datetime, storage: Any = None) -> bool:
            _probe_calls.append(now)
            return readable["slot"]

        async def hook(_which: str) -> None:
            seen_at_body.append(readable["slot"])

        _job_hook[0] = hook
        _history_stub.async_probe_last_slot_ready = probe  # type: ignore[attr-defined]
        _coord_mod.async_probe_last_slot_ready = probe  # type: ignore[attr-defined]
        try:

            async def recorder_commits_later() -> None:
                await asyncio.sleep(0.01)  # "a few hundred ms" after the event
                readable["slot"] = True

            commit = asyncio.ensure_future(recorder_commits_later())
            coord._on_recorder_statistics(None)  # the event fires before the commit
            await self._drain(coord)
            await commit
        finally:
            _history_stub.async_probe_last_slot_ready = _fake_async_probe_last_slot_ready  # type: ignore[attr-defined]
            _coord_mod.async_probe_last_slot_ready = _fake_async_probe_last_slot_ready  # type: ignore[attr-defined]
        assert seen_at_body == [True]

    @pytest.mark.asyncio
    async def test_the_early_wall_clock_trigger_also_waits_for_the_recorder(self) -> None:
        """The pre-change timer at boundary + 5 s ran the body at once, while
        the slot was not yet compiled."""
        coord = self._coordinator()
        coord._probe_interval = timedelta(milliseconds=4)  # 5 retries outlast the 10 ms commit
        readable = {"slot": False}
        seen_at_body: list[bool] = []

        async def probe(hass: Any, options: Any, now: datetime, storage: Any = None) -> bool:
            return readable["slot"]

        async def hook(_which: str) -> None:
            seen_at_body.append(readable["slot"])

        _job_hook[0] = hook
        _coord_mod.async_probe_last_slot_ready = probe  # type: ignore[attr-defined]
        try:

            async def recorder_commits_later() -> None:
                await asyncio.sleep(0.01)
                readable["slot"] = True

            commit = asyncio.ensure_future(recorder_commits_later())
            coord._on_slot_timer(_ts(10, 0, 5))
            await self._drain(coord)
            await commit
        finally:
            _coord_mod.async_probe_last_slot_ready = _fake_async_probe_last_slot_ready  # type: ignore[attr-defined]
        assert seen_at_body == [True]


class TestSerializedRecalculations(_SlotCoordinatorBase):
    """One lock: the recent and the history recalculation never overlap."""

    @pytest.mark.asyncio
    async def test_recent_and_history_dispatched_together_never_overlap(self) -> None:
        coord = self._coordinator()
        running: list[str] = []
        overlap: list[tuple[str, ...]] = []
        order: list[str] = []

        async def hook(which: str) -> None:
            running.append(which)
            if len(running) > 1:
                overlap.append(tuple(running))
            await asyncio.sleep(0.01)
            order.append(which)
            running.remove(which)

        _job_hook[0] = hook
        await asyncio.gather(
            coord._async_recalculate_recent_and_report(),
            coord.async_recalculate_history_and_report(),
        )
        assert overlap == []
        assert sorted(order) == ["history", "recent"]  # both completed, none skipped

    @pytest.mark.asyncio
    async def test_the_second_job_waits_instead_of_being_skipped(self) -> None:
        coord = self._coordinator()
        release = asyncio.Event()
        started: list[str] = []

        async def hook(which: str) -> None:
            started.append(which)
            if which == "history":
                await release.wait()

        _job_hook[0] = hook
        history = asyncio.ensure_future(coord.async_recalculate_history_and_report())
        await asyncio.sleep(0)
        recent = asyncio.ensure_future(coord._async_recalculate_recent_and_report())
        await asyncio.sleep(0.01)
        assert started == ["history"]  # recent waits for the lock
        release.set()
        await asyncio.gather(history, recent)
        assert started == ["history", "recent"]

    @pytest.mark.asyncio
    async def test_a_failed_job_releases_the_lock(self) -> None:
        coord = self._coordinator()
        _history_raise_next[0] = True
        with pytest.raises(RuntimeError):
            await coord._async_recalculate_recent_and_report()
        await coord.async_recalculate_history_and_report()  # must not hang
        assert len(_history_full_calls) == 1

    @pytest.mark.asyncio
    async def test_history_recalculation_reports_like_the_button_did(self) -> None:
        coord = self._coordinator()
        earliest = _ts(9, 0, 0)
        _history_full_return_value[0] = (
            7,
            earliest,
            {"sensor.effy_pv"},
            {"sensor.effy_pv": (5.0, "W")},
        )
        pushes: list[tuple[float | None, str | None]] = []
        coord.subscribe_updates("sensor.effy_pv", lambda v, u: pushes.append((v, u)))
        written = await coord.async_recalculate_history_and_report()
        assert written == 7
        assert coord.recalculated_from == earliest
        assert pushes == [(5.0, "W")]
        _hass, options, cache = _history_full_calls[0]
        assert options is coord._entry.options
        assert cache is coord.last_valid_energy_readings


# ---------------------------------------------------------------------------
# TASK-0007a — the first job waits for the recorder; the hour's row is rewritten
# ---------------------------------------------------------------------------


class TestFirstJobWaitsForTheRecorder(_SlotCoordinatorBase):
    @pytest.mark.asyncio
    async def test_the_watchdog_starts_no_job_before_the_watchdog_time_has_passed_since_setup(
        self,
    ) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 0)  # type: ignore[method-assign]
        coord.async_setup()
        coord._on_slot_timer(_ts(10, 0, 5))  # the first boundary timer after a restart
        coord._on_slot_timer(_ts(10, 5, 5))  # 5 min 5 s: still < WATCHDOG
        await self._drain(coord)
        assert _history_calls == [] and _probe_calls == []

    @pytest.mark.asyncio
    async def test_the_watchdog_starts_the_first_job_once_the_recorder_stayed_silent(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 0)  # type: ignore[method-assign]
        coord.async_setup()
        coord._on_slot_timer(_ts(10, 6, 5))  # 6 min 5 s after setup, no event ever
        await self._drain(coord)
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_the_first_recorder_event_starts_the_first_job_at_once(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 0)  # type: ignore[method-assign]
        coord.async_setup()
        coord._now = lambda: _ts(10, 5, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)  # the first compile event after startup
        await self._drain(coord)
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_after_a_job_the_watchdog_counts_from_the_job_not_from_setup(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 0)  # type: ignore[method-assign]
        coord.async_setup()
        coord._now = lambda: _ts(10, 5, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        coord._on_slot_timer(_ts(10, 10, 5))  # 4 min 55 s after the job: < WATCHDOG
        await self._drain(coord)
        assert len(_history_calls) == 1


def _clock_at(hour: int, minute: int, second: int) -> Callable[[], datetime]:
    return lambda: _ts(hour, minute, second)


class TestHourlyRewriteInTheSlotJob(_SlotCoordinatorBase):
    UNITS = {"sensor.effy_x": "kW", "sensor.effy_y": "W"}

    def _prepare(self) -> EffyCoordinator:
        coord = self._coordinator()
        _history_return_value[0] = (
            2,
            _ts(11, 55),
            set(self.UNITS),
            {eid: (1.0, unit) for eid, unit in self.UNITS.items()},
        )
        _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
        return coord

    @pytest.mark.asyncio
    async def test_rewrites_the_hour_when_the_last_completed_slot_starts_at_minute_55(self) -> None:
        coord = self._prepare()
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]  # slot 11:55 done
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert len(_history_calls) == 1
        assert _hourly_calls == [(self.UNITS, _ts(11, 0), True)]  # hour 11:00, under the lock

    @pytest.mark.asyncio
    async def test_the_rewrite_is_given_the_options_of_the_entry(self) -> None:
        """TASK-0046: the PV share of the hour is recomputed over the whole hour, which needs
        the formula's options (the stored 5-minute shares cannot give the weights back)."""
        coord = self._prepare()
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert _options_seen == [coord._entry.options]

    @pytest.mark.asyncio
    async def test_the_rewrite_is_given_the_noise_levels_of_the_entry(self) -> None:
        """ADR-030 decision 8: the hour of the share follows the noise-deducted values too."""
        coord = self._prepare()
        coord._entry.options["pv_noise_deduction"] = True  # the levels are frozen: no refit
        coord._noise = _calc_mod.NoiseLearned(
            levels={"sensor.pv": _calc_mod.NoiseLevels(17.0, 12.0)}
        )
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert _noise_seen == [("recent", coord.noise_levels), ("hourly", coord.noise_levels)]

    @pytest.mark.asyncio
    async def test_the_rewrite_comes_after_the_recent_recalculation(self) -> None:
        coord = self._prepare()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert order == ["recent", "hourly"]

    @pytest.mark.asyncio
    async def test_any_other_slot_writes_no_hourly_row(self) -> None:
        coord = self._prepare()
        for minute in (5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55):  # last completed != :55
            _hourly_calls.clear()
            coord._slot_job_slot = None
            coord._now = _clock_at(11, minute, 10)  # type: ignore[method-assign]
            coord._on_recorder_statistics(None)
            await self._drain(coord)
            assert _hourly_calls == [], minute

    @pytest.mark.asyncio
    async def test_a_failing_rewrite_is_logged_and_the_job_ends_normally(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._prepare()
        _hourly_raise_next[0] = True
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        with caplog.at_level(logging.ERROR):
            coord._on_recorder_statistics(None)
            await self._drain(coord)
        task = coord._slot_job_task
        assert task is not None and task.done() and task.exception() is None
        assert len(_hourly_calls) == 1  # not retried
        assert any("hour" in r.getMessage().lower() for r in caplog.records)
        # the lock is free again and the next job runs normally
        coord._now = lambda: _ts(12, 5, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert len(_history_calls) == 2

    @pytest.mark.asyncio
    async def test_nothing_touched_means_no_rewrite(self) -> None:
        coord = self._coordinator()  # the stub returns no touched entities
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert _hourly_calls == []

    @pytest.mark.asyncio
    async def test_the_direct_body_call_without_a_slot_writes_no_hourly_row(self) -> None:
        coord = self._prepare()
        await coord._async_recalculate_recent_and_report()
        assert _hourly_calls == []


# ---------------------------------------------------------------------------
# The standby power machine in the slot job (TASK-0005 Stage 2, ADR-018)
# ---------------------------------------------------------------------------


class TestStandbyInTheSlotJob(_SlotCoordinatorBase):
    def _bms_coordinator(self, *, restored: bool = True) -> EffyCoordinator:
        _reset_slot_job_fakes()
        coord = EffyCoordinator(
            _FakeHass(),
            _FakeEntry(["sensor.pv"], ["sensor.grid_export"], ["sensor.bms_discharge"]),
        )
        coord._probe_interval = timedelta(milliseconds=1)
        if restored:
            coord.restore_standby(None)
        _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
        return coord

    async def _job(self, coord: EffyCoordinator, at: datetime) -> None:
        coord._now = lambda: at  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)

    def test_the_standby_exists_only_with_a_bms_input(self) -> None:
        assert self._bms_coordinator().standby_enabled
        assert not self._coordinator().standby_enabled

    @pytest.mark.asyncio
    async def test_without_a_bms_input_nothing_is_fed(self) -> None:
        coord = self._coordinator()
        coord.restore_standby(None)
        await self._job(coord, _ts(12, 0, 10))
        assert _standby_calls == []

    @pytest.mark.asyncio
    async def test_nothing_is_fed_before_the_sensor_restored(self) -> None:
        coord = self._bms_coordinator(restored=False)
        assert coord.standby_state is None
        await self._job(coord, _ts(12, 0, 10))
        assert len(_history_calls) == 1  # the job itself ran
        assert _standby_calls == []

    @pytest.mark.asyncio
    async def test_the_job_feeds_the_machine_under_the_lock_after_the_recalculation(self) -> None:
        coord = self._bms_coordinator()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        await self._job(coord, _ts(12, 0, 10))  # slot 11:55 done: the hourly rewrite runs too
        assert order == ["recent", "hourly", "standby"]
        options, state, now, lock_held = _standby_calls[0]
        assert options == coord._entry.options and now == _ts(12, 0, 10) and lock_held
        assert state.estimate is None
        assert coord.standby_state is not None and coord.standby_state.estimate == 12.0

    @pytest.mark.asyncio
    async def test_the_next_job_continues_from_the_state_of_the_last(self) -> None:
        coord = self._bms_coordinator()
        await self._job(coord, _ts(12, 0, 10))
        await self._job(coord, _ts(12, 5, 10))
        assert [call[1].count for call in _standby_calls] == [0, 1]

    @pytest.mark.asyncio
    async def test_subscribers_get_the_state_and_can_unsubscribe(self) -> None:
        coord = self._bms_coordinator()
        seen: list[Any] = []
        unsubscribe = coord.subscribe_standby(seen.append)
        await self._job(coord, _ts(12, 0, 10))
        assert [state.estimate for state in seen] == [12.0]
        unsubscribe()
        unsubscribe()  # idempotent
        await self._job(coord, _ts(12, 5, 10))
        assert len(seen) == 1

    @pytest.mark.asyncio
    async def test_a_cancelled_feed_is_not_a_failure_and_leaves_the_state(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Shutdown cancels the in-flight job; that must reach the task as a
        cancellation, not be logged as "updating the standby power estimate failed"
        and not move the state (TASK-0028)."""
        coord = self._bms_coordinator()
        seen: list[Any] = []
        coord.subscribe_standby(seen.append)

        async def cancel_in_the_feed(which: str) -> None:
            if which == "standby":
                raise asyncio.CancelledError

        _job_hook[0] = cancel_in_the_feed
        with caplog.at_level(logging.ERROR):
            await self._job(coord, _ts(12, 0, 10))

        task = coord._slot_job_task
        assert task is not None and task.cancelled()
        assert seen == []
        assert coord.standby_state is not None and coord.standby_state.count == 0
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    async def test_a_failing_feed_is_logged_and_neither_fails_the_job_nor_moves_the_state(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._bms_coordinator()
        seen: list[Any] = []
        coord.subscribe_standby(seen.append)
        _standby_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            await self._job(coord, _ts(12, 0, 10))
        task = coord._slot_job_task
        assert task is not None and task.done() and task.exception() is None
        assert seen == [] and coord.standby_state is not None and coord.standby_state.count == 0
        assert any("standby" in r.getMessage().lower() for r in caplog.records)
        assert coord._last_recent_run is not None  # the recalculation itself completed
        await self._job(coord, _ts(12, 5, 10))  # retried with the same state
        assert [call[1].count for call in _standby_calls] == [0, 0]
        assert coord.standby_state.count == 1

    def test_restoring_gives_the_replay_its_starting_state(self) -> None:
        coord = self._bms_coordinator(restored=False)
        data = {
            "estimate": 12.5,
            "count": 7,
            "last_slot": "2024-01-01T11:55:00+00:00",
            "resolution": {"sensor.bms_discharge": 10.0},
        }
        state = coord.restore_standby(data)
        assert state.estimate == 12.5 and state.count == 7
        assert state.suppress_until == _ts(11, 55)
        assert coord.standby_state is state
        # unusable data starts empty: the first feed replays the last 24 hours
        fresh = coord.restore_standby({"estimate": "x"})
        assert fresh.estimate is None and fresh.count == 0 and fresh.suppress_until is None

    def test_setup_and_restore_never_touch_the_recorder(self) -> None:
        coord = self._bms_coordinator(restored=False)
        coord.async_setup()
        coord.restore_standby(None)
        assert _standby_calls == [] and _history_calls == []
        coord.async_shutdown()

    @pytest.mark.asyncio
    async def test_the_existing_recalculation_is_identical_with_and_without_the_machine(
        self,
    ) -> None:
        results: list[tuple[list[Any], list[Any]]] = []
        for bms in (False, True):
            _reset_slot_job_fakes()
            ids = ["sensor.bms_discharge"] if bms else None
            coord = EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.out"], ids))
            coord._probe_interval = timedelta(milliseconds=1)
            coord.restore_standby(None)
            notified: list[Any] = []

            def record(entity_ids: Any, values: Any = None, sink: list[Any] = notified) -> None:
                sink.append((set(entity_ids), dict(values or {})))

            coord.notify_updated = record  # type: ignore[method-assign,assignment]
            _history_return_value[0] = (
                1,
                _ts(11, 55),
                {"sensor.effy_x"},
                {"sensor.effy_x": (1.0, "W")},
            )
            await self._job(coord, _ts(12, 0, 10))
            calls = [(c[2], c[3] is coord.last_valid_energy_readings) for c in _history_calls]
            results.append((calls, notified))
        assert results[0] == results[1]
        assert results[0][0] and results[0][1]


class TestEfficiencyInTheSlotJob(_SlotCoordinatorBase):
    """TASK-0020 (ADR-023): the efficiency machine is fed like the standby machine."""

    def _eff_coordinator(
        self, *, restored: bool = True, discharge_pair: bool = False
    ) -> EffyCoordinator:
        _reset_slot_job_fakes()
        entry = _FakeEntry(["sensor.pv"], ["sensor.charge"], ["sensor.grid_in"])
        if discharge_pair:
            entry = _FakeEntry(["sensor.pv"], [], [])
            entry.options["discharge_sensor"] = "sensor.discharge"
            entry.options["grid_export_sensor"] = "sensor.grid_out"
        coord = EffyCoordinator(_FakeHass(), entry)
        coord._probe_interval = timedelta(milliseconds=1)
        coord.restore_standby(None)  # a grid import counter is a BMS input: it has a standby sensor
        if restored:
            coord.restore_efficiency(None)
        _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
        return coord

    async def _job(self, coord: EffyCoordinator, at: datetime) -> None:
        coord._now = lambda: at  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)

    def test_the_machine_needs_a_complete_pair(self) -> None:
        assert self._eff_coordinator().efficiency_enabled  # grid import + charge
        assert self._eff_coordinator(discharge_pair=True).efficiency_enabled
        assert not self._coordinator().efficiency_enabled  # no counter at all
        alone = self._eff_coordinator()
        alone._charge_id = None  # grid import without charge
        assert not alone.efficiency_enabled
        mixed = self._eff_coordinator()
        mixed._charge_id, mixed._grid_export_id = None, "sensor.grid_out"
        assert not mixed.efficiency_enabled  # grid import with grid export is no pair

    @pytest.mark.asyncio
    async def test_without_a_pair_nothing_is_fed_and_nothing_costs_anything(self) -> None:
        coord = self._coordinator()
        coord.restore_efficiency(None)
        await self._job(coord, _ts(12, 0, 10))
        assert _efficiency_calls == []
        assert len(_history_calls) == 1  # the job itself ran

    @pytest.mark.asyncio
    async def test_nothing_is_fed_before_a_sensor_restored(self) -> None:
        coord = self._eff_coordinator(restored=False)
        assert coord.efficiency_state is None
        await self._job(coord, _ts(12, 0, 10))
        assert len(_history_calls) == 1
        assert _efficiency_calls == []

    @pytest.mark.asyncio
    async def test_the_job_feeds_the_machine_under_the_lock_after_standby(self) -> None:
        coord = self._eff_coordinator()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        await self._job(coord, _ts(12, 0, 10))
        assert order == ["recent", "standby", "efficiency"]
        options, state, now, lock_held = _efficiency_calls[0]
        assert options == coord._entry.options and now == _ts(12, 0, 10) and lock_held
        assert state.last_slot is None
        assert coord.efficiency_state is not None
        assert coord.efficiency_state.last_slot == _ts(12, 0, 10)

    @pytest.mark.asyncio
    async def test_the_efficiency_update_is_given_the_standby_estimate_just_updated(self) -> None:
        coord = self._eff_coordinator()
        await self._job(coord, _ts(12, 0, 10))
        assert _standby_estimates_seen == [("update_efficiency", 12.0)]

    @pytest.mark.asyncio
    async def test_the_next_job_continues_from_the_state_of_the_last(self) -> None:
        coord = self._eff_coordinator()
        await self._job(coord, _ts(12, 0, 10))
        await self._job(coord, _ts(12, 5, 10))
        assert [call[1].charge.counted_runs for call in _efficiency_calls] == [0, 1]

    @pytest.mark.asyncio
    async def test_subscribers_get_the_state_and_can_unsubscribe(self) -> None:
        coord = self._eff_coordinator()
        seen: list[Any] = []
        unsubscribe = coord.subscribe_efficiency(seen.append)
        await self._job(coord, _ts(12, 0, 10))
        assert [state.charge.counted_runs for state in seen] == [1]
        unsubscribe()
        unsubscribe()  # idempotent
        await self._job(coord, _ts(12, 5, 10))
        assert len(seen) == 1

    @pytest.mark.asyncio
    async def test_a_cancelled_feed_is_not_a_failure_and_leaves_the_state(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._eff_coordinator()
        seen: list[Any] = []
        coord.subscribe_efficiency(seen.append)

        async def cancel_in_the_feed(which: str) -> None:
            if which == "efficiency":
                raise asyncio.CancelledError

        _job_hook[0] = cancel_in_the_feed
        with caplog.at_level(logging.ERROR):
            await self._job(coord, _ts(12, 0, 10))
        task = coord._slot_job_task
        assert task is not None and task.cancelled()
        assert seen == []
        assert coord.efficiency_state is not None and coord.efficiency_state.last_slot is None
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    async def test_a_failing_feed_is_logged_and_neither_fails_the_job_nor_moves_the_state(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._eff_coordinator()
        seen: list[Any] = []
        coord.subscribe_efficiency(seen.append)
        _efficiency_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            await self._job(coord, _ts(12, 0, 10))
        task = coord._slot_job_task
        assert task is not None and task.done() and task.exception() is None
        assert seen == [] and coord.efficiency_state is not None
        assert coord.efficiency_state.last_slot is None
        assert any("efficiency" in r.getMessage().lower() for r in caplog.records)
        assert coord._last_recent_run is not None  # the recalculation itself completed
        await self._job(coord, _ts(12, 5, 10))  # retried with the same state
        assert [call[1].last_slot for call in _efficiency_calls] == [None, None]
        assert coord.efficiency_state.last_slot == _ts(12, 5, 10)

    @pytest.mark.asyncio
    async def test_a_failing_efficiency_feed_does_not_skip_the_closing_step(self) -> None:
        coord = self._eff_coordinator()
        closed: list[datetime] = []
        coord.subscribe_recalculated_from(closed.append)
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        _efficiency_raise_next[0] = True
        await self._job(coord, _ts(12, 0, 10))
        assert closed == [_ts(11, 55)]

    def test_restoring_gives_the_catch_up_its_starting_state(self) -> None:
        coord = self._eff_coordinator(restored=False)
        calc = _calc_mod
        state = calc.RunState(last_slot=_ts(11, 0))
        restored = coord.restore_efficiency(calc.run_restore_data(state))
        assert restored == state and coord.efficiency_state is restored
        # unusable data starts empty: the first feed catches up the last 3 days
        other = self._eff_coordinator(restored=False)
        assert other.restore_efficiency({"charging": "x"}) == calc.RunState()

    def test_two_sensors_restoring_the_same_machine_keep_the_later_dump(self) -> None:
        coord = self._eff_coordinator(restored=False)
        calc = _calc_mod
        early = calc.RunState(last_slot=_ts(10, 0))
        late = calc.RunState(last_slot=_ts(11, 0))
        for first, second in ((early, late), (late, early)):
            fresh = self._eff_coordinator(restored=False)
            fresh.restore_efficiency(calc.run_restore_data(first))
            fresh.restore_efficiency(calc.run_restore_data(second))
            assert fresh.efficiency_state == late
        # a sensor with nothing to restore does not throw away what another restored
        coord.restore_efficiency(calc.run_restore_data(late))
        coord.restore_efficiency(None)
        assert coord.efficiency_state == late

    def test_setup_and_restore_never_touch_the_recorder(self) -> None:
        coord = self._eff_coordinator(restored=False)
        coord.async_setup()
        coord.restore_efficiency(None)
        assert _efficiency_calls == [] and _history_calls == []
        coord.async_shutdown()

    @pytest.mark.asyncio
    async def test_the_standby_and_the_recalculation_are_identical_with_and_without_the_machine(
        self,
    ) -> None:
        results: list[Any] = []
        for with_machine in (False, True):
            _reset_slot_job_fakes()
            bms = ["sensor.grid_in"]
            coord = EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.charge"], bms))
            coord._probe_interval = timedelta(milliseconds=1)
            coord.restore_standby(None)
            if with_machine:
                coord.restore_efficiency(None)
            notified: list[Any] = []

            def record(entity_ids: Any, values: Any = None, sink: list[Any] = notified) -> None:
                sink.append((set(entity_ids), dict(values or {})))

            coord.notify_updated = record  # type: ignore[method-assign,assignment]
            _history_return_value[0] = (
                1,
                _ts(11, 55),
                {"sensor.effy_x"},
                {"sensor.effy_x": (1.0, "W")},
            )
            await self._job(coord, _ts(12, 0, 10))
            await self._job(coord, _ts(12, 5, 10))
            calls = [(c[2], c[3] is coord.last_valid_energy_readings) for c in _history_calls]
            standby = [(c[2], c[1].count) for c in _standby_calls]
            results.append((calls, notified, standby, coord.standby_state))
        assert results[0] == results[1]
        assert results[0][0] and results[0][1] and results[0][2]


class TestEfficiencyRebuildAfterHistory(_SlotCoordinatorBase):
    """TASK-0022 (ADR-023 decision 9): a history recalculation resets the efficiency
    machine and replays it; the hook sits at the caller, in the coordinator."""

    def _coordinator_with_pair(self, *, restored: bool = True) -> EffyCoordinator:
        _reset_slot_job_fakes()
        coord = EffyCoordinator(
            _FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.charge"], ["sensor.grid_in"])
        )
        coord._probe_interval = timedelta(milliseconds=1)
        if restored:
            coord.restore_efficiency(None)
        _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
        return coord

    def _order(self, coord: EffyCoordinator) -> list[str]:
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        coord.subscribe_updates("sensor.effy_x", lambda _value, _unit: order.append("notify"))
        coord.subscribe_recalculated_from(lambda _ts: order.append("closing"))
        coord.subscribe_efficiency(lambda _state: order.append("subscriber"))
        return order

    @staticmethod
    def _full_result() -> None:
        _history_full_return_value[0] = (
            3,
            _ts(9, 0),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )

    @pytest.mark.asyncio
    async def test_the_rebuild_comes_after_notify_under_the_lock_and_before_the_closing_step(
        self,
    ) -> None:
        coord = self._coordinator_with_pair()
        order = self._order(coord)
        self._full_result()
        written = await coord.async_recalculate_history_and_report()
        assert written == 3
        assert order == ["history", "notify", "rebuild", "subscriber", "closing"]
        options, now, lock_held = _rebuild_calls[0]
        assert options == coord._entry.options and lock_held
        assert now.tzinfo is not None

    @pytest.mark.asyncio
    async def test_the_old_state_is_replaced_and_the_sensors_are_told(self) -> None:
        coord = self._coordinator_with_pair()
        seen: list[Any] = []
        coord.subscribe_efficiency(seen.append)
        old = coord.efficiency_state
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert coord.efficiency_state is not old
        assert coord.efficiency_state is not None
        assert coord.efficiency_state.charge.counted_runs == 99  # what the rebuild returned
        assert seen == [coord.efficiency_state]

    @pytest.mark.asyncio
    async def test_without_a_pair_or_before_a_restore_nothing_is_rebuilt(self) -> None:
        plain = self._coordinator()
        plain.restore_efficiency(None)
        assert not plain.efficiency_enabled  # restored, but no complete pair
        self._full_result()
        await plain.async_recalculate_history_and_report()
        assert _rebuild_calls == []  # checked here: building the next one resets the fakes
        unrestored = self._coordinator_with_pair(restored=False)
        self._full_result()
        await unrestored.async_recalculate_history_and_report()
        assert _rebuild_calls == [] and unrestored.efficiency_state is None

    @pytest.mark.asyncio
    async def test_a_failing_rebuild_is_logged_keeps_the_old_state_and_the_history_succeeds(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._coordinator_with_pair()
        order = self._order(coord)
        old = coord.efficiency_state
        self._full_result()
        _rebuild_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            written = await coord.async_recalculate_history_and_report()
        assert written == 3  # the recalculation itself succeeded
        assert coord.efficiency_state is old
        assert any("rebuilding" in r.getMessage() for r in caplog.records)
        assert "subscriber" not in order and order[-1] == "closing"

    @pytest.mark.asyncio
    async def test_a_cancelled_rebuild_propagates_and_is_no_failure(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._coordinator_with_pair()

        async def cancel(which: str) -> None:
            if which == "rebuild":
                raise asyncio.CancelledError

        _job_hook[0] = cancel
        self._full_result()
        with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
            await coord.async_recalculate_history_and_report()
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    async def test_the_history_recalculation_without_an_efficiency_machine_is_as_before(
        self,
    ) -> None:
        coord = self._coordinator()
        order = self._order(coord)
        self._full_result()
        assert await coord.async_recalculate_history_and_report() == 3
        assert order == ["history", "notify", "closing"]


class _BatteryBase(_SlotCoordinatorBase):
    def _battery_coordinator(
        self,
        *,
        restored: bool = True,
        efficiency_pair: bool = True,
        **options: Any,
    ) -> EffyCoordinator:
        """A system with a battery machine; with ``efficiency_pair`` it has grid import and
        charge too (so both machines are enabled), without it only charge and discharge."""
        _reset_slot_job_fakes()
        if efficiency_pair:
            entry = _FakeEntry(
                ["sensor.pv"], ["sensor.charge"], ["sensor.grid_in", "sensor.discharge"]
            )
        else:
            entry = _FakeEntry(["sensor.pv"], [], [])
            entry.options["charge_sensor"] = "sensor.charge"
            entry.options["discharge_sensor"] = "sensor.discharge"
        entry.options["soc_sensor"] = "sensor.soc"
        entry.options.update(options)
        coord = EffyCoordinator(_FakeHass(), entry)
        coord._probe_interval = timedelta(milliseconds=1)
        coord.restore_standby(None)
        if restored:
            coord.restore_battery(None)
            if efficiency_pair:
                coord.restore_efficiency(None)
        _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
        return coord

    async def _job(self, coord: EffyCoordinator, at: datetime) -> None:
        coord._now = lambda: at  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)


class TestBatteryInTheSlotJob(_BatteryBase):
    """TASK-0025 (ADR-023 decisions 6, 9): the battery machine is fed like the efficiency
    machine, right after it."""

    def test_the_global_efficiency_counts_the_bands_inside_the_bms_limits(self) -> None:
        bands = [_calc_mod.BandEstimate()] * _calc_mod.EFFICIENCY_BAND_COUNT
        bands[0] = _calc_mod.BandEstimate(ratio=_calc_mod.DecayedRatio(5.0, 10.0), episodes=1)
        bands[4] = _calc_mod.BandEstimate(ratio=_calc_mod.DecayedRatio(8.0, 10.0), episodes=1)
        state = _calc_mod.BatteryState(bands=tuple(bands))
        coord = self._battery_coordinator(min_soc_sensor="sensor.min", max_soc_sensor="sensor.max")
        limits = {"sensor.min": "unavailable", "sensor.max": "100"}
        coord._hass.states = SimpleNamespace(
            get=lambda eid: SimpleNamespace(state=limits[eid]) if eid in limits else None
        )
        assert coord.battery_efficiency(state) == pytest.approx(13 / 20)  # no minimum seen yet
        limits["sensor.min"] = "5"  # the band 0-5 is below it
        assert coord.battery_efficiency(state) == pytest.approx(0.8)
        # the BMS drops out: the limits hold their last number, no band outside comes back
        limits["sensor.min"], limits["sensor.max"] = "unavailable", "unavailable"
        assert coord.battery_efficiency(state) == pytest.approx(0.8)
        coord._hass.states = SimpleNamespace(get=lambda eid: None)  # missing, as at startup
        assert coord.battery_efficiency(state) == pytest.approx(0.8)
        limits["sensor.min"], limits["sensor.max"] = "50", "100"
        coord._hass.states = SimpleNamespace(
            get=lambda eid: SimpleNamespace(state=limits[eid]) if eid in limits else None
        )
        assert coord.battery_efficiency(state) is None
        # without limit sensors every band counts
        assert self._battery_coordinator().battery_efficiency(state) == pytest.approx(13 / 20)
        assert self._battery_coordinator().battery_efficiency(None) is None

    def test_the_limits_survive_a_restart_in_the_restore_data(self) -> None:
        bands = [_calc_mod.BandEstimate()] * _calc_mod.EFFICIENCY_BAND_COUNT
        bands[0] = _calc_mod.BandEstimate(ratio=_calc_mod.DecayedRatio(5.0, 10.0), episodes=1)
        bands[4] = _calc_mod.BandEstimate(ratio=_calc_mod.DecayedRatio(8.0, 10.0), episodes=1)
        state = _calc_mod.BatteryState(bands=tuple(bands))
        before = self._battery_coordinator(min_soc_sensor="sensor.min", max_soc_sensor="sensor.max")
        before._hass.states = SimpleNamespace(
            get=lambda eid: SimpleNamespace(state={"sensor.min": "5", "sensor.max": "100"}[eid])
        )
        assert before.battery_efficiency(state) == pytest.approx(0.8)
        stored = before.soc_limits_restore_data()
        after = self._battery_coordinator(
            min_soc_sensor="sensor.min", max_soc_sensor="sensor.max"
        )  # the BMS is not there yet
        after._hass.states = SimpleNamespace(get=lambda eid: None)
        after.restore_battery(stored)
        assert after.battery_efficiency(state) == pytest.approx(0.8)

    @staticmethod
    def _capacity_band(capacity: float, loss: float = 0.05) -> Any:
        """A band with two rises and two falls of a battery of exactly ``capacity`` kWh."""
        band = _calc_mod.CapacityBand()
        for _ in range(2):
            band = _calc_mod._add_crossing(band, 0.05, capacity * 0.05 / (1.0 - loss), 0.0)
            band = _calc_mod._add_crossing(band, -0.05, 0.0, capacity * 0.05 / (1.0 + loss))
        return band

    def test_the_calculated_capacity_counts_the_bands_inside_the_bms_limits(self) -> None:
        # ADR-023 decision 15: the rule of ``battery_efficiency``, the weight each band's kWh
        bands = [_calc_mod.CapacityBand()] * _calc_mod.EFFICIENCY_BAND_COUNT
        bands[4] = self._capacity_band(4.0)  # 20-25
        bands[12] = self._capacity_band(6.0)  # 60-65
        state = _calc_mod.BatteryState(capacity=tuple(bands))
        coord = self._battery_coordinator(min_soc_sensor="sensor.min", max_soc_sensor="sensor.max")
        limits = {"sensor.min": "unavailable", "sensor.max": "100"}
        coord._hass.states = SimpleNamespace(
            get=lambda eid: SimpleNamespace(state=limits[eid]) if eid in limits else None
        )
        # the kWh moved of a band follow its capacity: the mean is (4² + 6²) / (4 + 6)
        everything = coord.battery_capacity(state)
        assert everything is not None and everything.capacity == pytest.approx(5.2)
        limits["sensor.min"] = "30"  # the band 20-25 is below it
        only_high = coord.battery_capacity(state)
        assert only_high is not None and only_high.capacity == pytest.approx(6.0)
        limits["sensor.min"], limits["sensor.max"] = "0", "60"  # the band 60-65 is above it
        only_low = coord.battery_capacity(state)
        assert only_low is not None and only_low.capacity == pytest.approx(4.0)
        limits["sensor.min"] = "30"
        assert coord.battery_capacity(state) is None  # no band inside has a capacity
        assert self._battery_coordinator().battery_capacity(None) is None
        no_limits = self._battery_coordinator().battery_capacity(state)
        assert no_limits is not None and no_limits.capacity == pytest.approx(5.2)

    @pytest.mark.asyncio
    async def test_the_feed_gets_the_resolution_the_efficiency_machine_learned(self) -> None:
        coord = self._battery_coordinator()
        assert coord._efficiency_state is not None
        learned = {"sensor.charge": 0.01, "sensor.discharge": 0.01}
        coord._efficiency_state = replace(coord._efficiency_state, resolution=learned)
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        await coord._async_update_battery(_ts(12, 0, 10))
        assert _battery_resolution_seen == [learned]

    @pytest.mark.asyncio
    async def test_the_feed_without_an_efficiency_machine_has_no_resolution(self) -> None:
        coord = self._battery_coordinator(efficiency_pair=False)
        await self._job(coord, _ts(12, 0, 10))
        assert _battery_resolution_seen == [{}]  # every crossing is then invalid (ADR-023 15)

    def test_the_machine_needs_charge_discharge_and_soc(self) -> None:
        assert self._battery_coordinator().battery_enabled
        assert self._battery_coordinator(efficiency_pair=False).battery_enabled
        for key in ("charge_sensor", "discharge_sensor", "soc_sensor"):
            coord = self._battery_coordinator()
            del coord._entry.options[key]
            rebuilt = EffyCoordinator(_FakeHass(), coord._entry)
            assert not rebuilt.battery_enabled, key
        assert not self._coordinator().battery_enabled

    @pytest.mark.asyncio
    async def test_without_the_configuration_nothing_is_fed(self) -> None:
        coord = self._coordinator()
        coord.restore_battery(None)
        await self._job(coord, _ts(12, 0, 10))
        assert _battery_calls == []
        assert len(_history_calls) == 1  # the job itself ran

    @pytest.mark.asyncio
    async def test_the_pair_of_the_efficiency_machine_without_a_soc_feeds_no_battery(self) -> None:
        coord = self._battery_coordinator()
        del coord._entry.options["soc_sensor"]
        coord = EffyCoordinator(_FakeHass(), coord._entry)
        coord._probe_interval = timedelta(milliseconds=1)
        coord.restore_standby(None)
        coord.restore_battery(None)
        coord.restore_efficiency(None)
        await self._job(coord, _ts(12, 0, 10))
        assert _battery_calls == [] and len(_efficiency_calls) == 1

    @pytest.mark.asyncio
    async def test_nothing_is_fed_before_a_sensor_restored(self) -> None:
        coord = self._battery_coordinator(restored=False)
        assert coord.battery_state is None
        await self._job(coord, _ts(12, 0, 10))
        assert len(_history_calls) == 1 and _battery_calls == []

    @pytest.mark.asyncio
    async def test_the_job_feeds_it_under_the_lock_after_the_efficiency_machine(self) -> None:
        coord = self._battery_coordinator()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        await self._job(coord, _ts(12, 0, 10))
        assert order == ["recent", "standby", "efficiency", "battery"]
        options, state, now, lock_held = _battery_calls[0]
        assert options == coord._entry.options and now == _ts(12, 0, 10) and lock_held
        assert state.last_slot is None
        assert coord.battery_state is not None and coord.battery_state.last_slot == _ts(12, 0, 10)

    @pytest.mark.asyncio
    async def test_it_runs_without_an_efficiency_pair_and_the_efficiency_machine_without_it(
        self,
    ) -> None:
        coord = self._battery_coordinator(efficiency_pair=False)
        assert not coord.efficiency_enabled and coord.battery_enabled
        await self._job(coord, _ts(12, 0, 10))
        assert len(_battery_calls) == 1 and _efficiency_calls == []

    @pytest.mark.asyncio
    async def test_the_closing_step_comes_after_the_battery_feed(self) -> None:
        coord = self._battery_coordinator()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        coord.subscribe_recalculated_from(lambda _ts: order.append("closing"))
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        await self._job(coord, _ts(12, 0, 10))
        assert order[-2:] == ["battery", "closing"]

    @pytest.mark.asyncio
    async def test_the_next_job_continues_from_the_state_of_the_last(self) -> None:
        coord = self._battery_coordinator()
        await self._job(coord, _ts(12, 0, 10))
        await self._job(coord, _ts(12, 5, 10))
        assert [_battery_marker(call[1]) for call in _battery_calls] == [0, 1]

    @pytest.mark.asyncio
    async def test_subscribers_get_the_state_and_can_unsubscribe(self) -> None:
        coord = self._battery_coordinator()
        seen: list[Any] = []
        unsubscribe = coord.subscribe_battery(seen.append)
        await self._job(coord, _ts(12, 0, 10))
        assert [_battery_marker(state) for state in seen] == [1]
        unsubscribe()
        unsubscribe()  # idempotent
        await self._job(coord, _ts(12, 5, 10))
        assert len(seen) == 1

    @pytest.mark.asyncio
    async def test_a_cancelled_feed_is_not_a_failure_and_leaves_the_state(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._battery_coordinator()
        seen: list[Any] = []
        coord.subscribe_battery(seen.append)

        async def cancel_in_the_feed(which: str) -> None:
            if which == "battery":
                raise asyncio.CancelledError

        _job_hook[0] = cancel_in_the_feed
        with caplog.at_level(logging.ERROR):
            await self._job(coord, _ts(12, 0, 10))
        task = coord._slot_job_task
        assert task is not None and task.cancelled()
        assert (
            seen == [] and coord.battery_state is not None and coord.battery_state.last_slot is None
        )
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    async def test_a_failing_feed_is_logged_and_neither_fails_the_job_nor_moves_the_state(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._battery_coordinator()
        seen: list[Any] = []
        coord.subscribe_battery(seen.append)
        _battery_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            await self._job(coord, _ts(12, 0, 10))
        task = coord._slot_job_task
        assert task is not None and task.done() and task.exception() is None
        assert (
            seen == [] and coord.battery_state is not None and coord.battery_state.last_slot is None
        )
        assert any("battery" in r.getMessage().lower() for r in caplog.records)
        assert coord._last_recent_run is not None  # the recalculation itself completed
        await self._job(coord, _ts(12, 5, 10))  # retried with the same state
        assert [call[1].last_slot for call in _battery_calls] == [None, None]
        assert coord.battery_state.last_slot == _ts(12, 5, 10)

    @pytest.mark.asyncio
    async def test_a_failing_battery_feed_does_not_skip_the_closing_step(self) -> None:
        coord = self._battery_coordinator()
        closed: list[datetime] = []
        coord.subscribe_recalculated_from(closed.append)
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        _battery_raise_next[0] = True
        await self._job(coord, _ts(12, 0, 10))
        assert closed == [_ts(11, 55)]

    @pytest.mark.asyncio
    async def test_a_failing_efficiency_feed_does_not_stop_the_battery_feed_nor_the_reverse(
        self,
    ) -> None:
        coord = self._battery_coordinator()
        _efficiency_raise_next[0] = True
        await self._job(coord, _ts(12, 0, 10))
        assert len(_battery_calls) == 1
        assert coord.battery_state is not None and coord.battery_state.last_slot == _ts(12, 0, 10)
        assert coord.efficiency_state is not None and coord.efficiency_state.last_slot is None
        _battery_raise_next[0] = True
        await self._job(coord, _ts(12, 5, 10))
        assert coord.efficiency_state.last_slot == _ts(12, 5, 10)  # the pure machines go on
        assert coord.battery_state.last_slot == _ts(12, 0, 10)

    @pytest.mark.asyncio
    async def test_the_standby_the_efficiency_and_the_recalculation_are_identical_with_the_machine(
        self,
    ) -> None:
        results: list[Any] = []
        for with_battery in (False, True):
            _reset_slot_job_fakes()
            coord = self._battery_coordinator(restored=False)
            coord.restore_efficiency(None)
            if with_battery:
                coord.restore_battery(None)
            notified: list[Any] = []

            def record(entity_ids: Any, values: Any = None, sink: list[Any] = notified) -> None:
                sink.append((set(entity_ids), dict(values or {})))

            coord.notify_updated = record  # type: ignore[method-assign,assignment]
            _history_return_value[0] = (
                1,
                _ts(11, 55),
                {"sensor.effy_x"},
                {"sensor.effy_x": (1.0, "W")},
            )
            await self._job(coord, _ts(12, 0, 10))
            results.append(
                (
                    len(_history_calls),
                    [call[1:] for call in _standby_calls],
                    [call[1:] for call in _efficiency_calls],
                    notified,
                    coord.recalculated_from,
                    coord.efficiency_state,
                )
            )
        assert results[0] == results[1]


class TestBatteryRestore(_BatteryBase):
    def test_restoring_gives_the_catch_up_its_starting_state(self) -> None:
        coord = self._battery_coordinator(restored=False)
        calc = _calc_mod
        state = calc.BatteryState(last_slot=_ts(11, 0))
        restored = coord.restore_battery(calc.battery_restore_data(state))
        assert restored == state and coord.battery_state is restored

    def test_unusable_data_starts_from_nothing(self) -> None:
        for data in ({"last_slot": "x"}, {}, None):
            coord = self._battery_coordinator(restored=False)
            assert coord.restore_battery(data) == _calc_mod.BatteryState()

    def test_two_sensors_restoring_the_same_machine_keep_the_later_dump(self) -> None:
        calc = _calc_mod
        early = calc.BatteryState(last_slot=_ts(10, 0))
        late = calc.BatteryState(last_slot=_ts(11, 0))
        for first, second in ((early, late), (late, early)):
            coord = self._battery_coordinator(restored=False)
            coord.restore_battery(calc.battery_restore_data(first))
            coord.restore_battery(calc.battery_restore_data(second))
            assert coord.battery_state == late
        # a sensor that restored nothing first does not keep a later one's dump out
        coord = self._battery_coordinator(restored=False)
        coord.restore_battery(None)
        assert coord.battery_state == calc.BatteryState()
        coord.restore_battery(calc.battery_restore_data(late))
        assert coord.battery_state == late
        # a sensor with nothing to restore does not throw away what another restored
        coord = self._battery_coordinator(restored=False)
        coord.restore_battery(calc.battery_restore_data(late))
        coord.restore_battery(None)
        assert coord.battery_state == late

    def test_setup_and_restore_never_touch_the_recorder(self) -> None:
        coord = self._battery_coordinator(restored=False)
        coord.async_setup()
        coord.restore_battery(None)
        assert _battery_calls == [] and _history_calls == []
        coord.async_shutdown()


class TestBatteryRebuildAfterHistory(_BatteryBase):
    """The battery machine replays fully after a history recalculation (ADR-023 decision 9)."""

    @staticmethod
    def _full_result() -> None:
        _history_full_return_value[0] = (
            3,
            _ts(9, 0),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )

    def _order(self, coord: EffyCoordinator) -> list[str]:
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        coord.subscribe_recalculated_from(lambda _ts: order.append("closing"))
        coord.subscribe_battery(lambda _state: order.append("subscriber"))
        return order

    @staticmethod
    def _with_capacity(capacity: float, **fields: Any) -> Any:
        """A battery state whose band 50-55 has a rated capacity of exactly ``capacity``."""
        bands = list(_calc_mod.BatteryState().capacity)
        bands[10] = TestBatteryInTheSlotJob._capacity_band(capacity)
        return _calc_mod.BatteryState(capacity=tuple(bands), **fields)

    @pytest.mark.asyncio
    async def test_the_recalculation_rebuilds_the_capacity_and_tells_its_sensor(self) -> None:
        # ADR-023 decision 15: the capacity is part of the battery machine, so the history
        # recalculation (the button and the formula recalculation alike) replays it too, and
        # the sensors that subscribe to the machine (efficiency and capacity) get the result
        coord = self._battery_coordinator()
        assert coord.battery_capacity(coord.battery_state) is None
        _rebuild_battery_returns[0] = self._with_capacity(5.0, last_slot=_ts(1, 0))
        seen: list[Any] = []
        coord.subscribe_battery(seen.append)
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert len(seen) == 1 and seen[0] is coord.battery_state
        result = coord.battery_capacity(seen[0])
        assert result is not None and result.capacity == pytest.approx(5.0)

    @pytest.mark.asyncio
    async def test_a_replay_with_no_capacity_for_a_band_keeps_the_one_from_before(self) -> None:
        coord = self._battery_coordinator()
        coord._battery_state = self._with_capacity(
            4.0, last_slot=_ts(0, 0), installed=2.0, installed_entity="sensor.installed"
        )
        # the replay saw the stack change that the live machine had seen too, and measured
        # nothing in the band: the earlier capacity stays, in the terms of the installed one
        _rebuild_battery_returns[0] = _calc_mod.BatteryState(
            last_slot=_ts(1, 0), installed=6.0, installed_entity="sensor.installed"
        )
        self._full_result()
        await coord.async_recalculate_history_and_report()
        result = coord.battery_capacity(coord.battery_state)
        assert result is not None and result.capacity == pytest.approx(12.0)
        assert coord.battery_state is not None and coord.battery_state.installed == 6.0

    @pytest.mark.asyncio
    async def test_a_failing_rebuild_leaves_the_capacity_as_it_was(self) -> None:
        coord = self._battery_coordinator()
        before = self._with_capacity(4.0, last_slot=_ts(0, 0))
        coord._battery_state = before
        _rebuild_battery_raise_next[0] = True
        self._full_result()
        assert await coord.async_recalculate_history_and_report() == 3
        assert coord.battery_state is before

    @pytest.mark.asyncio
    async def test_the_resolution_from_before_the_recalculation_is_the_fallback(self) -> None:
        # a replay that learned no resolution (the fake returns none) must not lose the one the
        # machine had: the efficiency keeps it, and the battery rebuild gets it
        coord = self._battery_coordinator()
        assert coord._efficiency_state is not None
        learned = {"sensor.charge": 0.01, "sensor.discharge": 0.01}
        coord._efficiency_state = replace(coord._efficiency_state, resolution=learned)
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert coord._efficiency_state is not None
        assert dict(coord._efficiency_state.resolution) == learned
        assert _battery_resolution_seen == [learned]

    @pytest.mark.asyncio
    async def test_on_a_fresh_install_the_battery_rebuild_has_no_resolution(self) -> None:
        coord = self._battery_coordinator()
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert _battery_resolution_seen == [{}]  # unknown: the machine counts it as 0

    @pytest.mark.asyncio
    async def test_the_rebuild_gets_the_resolution_the_efficiency_machine_has(self) -> None:
        coord = self._battery_coordinator()
        assert coord._efficiency_state is not None
        learned = {"sensor.charge": 0.01, "sensor.discharge": 0.01}
        coord._efficiency_state = replace(coord._efficiency_state, resolution=learned)
        await coord._async_rebuild_battery()
        assert _battery_resolution_seen == [learned]

    @pytest.mark.asyncio
    async def test_the_rebuild_comes_after_the_efficiency_rebuild_under_the_lock_and_before_closing(
        self,
    ) -> None:
        coord = self._battery_coordinator()
        order = self._order(coord)
        self._full_result()
        assert await coord.async_recalculate_history_and_report() == 3
        assert order == [
            "history",
            "rebuild_standby",  # ADR-018 Amendment 2026-11-01: standby first
            "rebuild",
            "rebuild_battery",
            "subscriber",
            "closing",
        ]
        options, now, lock_held = _rebuild_battery_calls[0]
        assert options == coord._entry.options and lock_held and now.tzinfo is not None

    @pytest.mark.asyncio
    async def test_the_old_state_is_replaced_and_the_sensors_are_told(self) -> None:
        coord = self._battery_coordinator()
        seen: list[Any] = []
        coord.subscribe_battery(seen.append)
        old = coord.battery_state
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert coord.battery_state is not old and coord.battery_state is not None
        assert _battery_marker(coord.battery_state) == 77  # what the rebuild returned
        assert seen == [coord.battery_state]

    @pytest.mark.asyncio
    async def test_without_the_configuration_or_before_a_restore_nothing_is_rebuilt(self) -> None:
        plain = self._coordinator()
        plain.restore_battery(None)
        self._full_result()
        await plain.async_recalculate_history_and_report()
        assert _rebuild_battery_calls == []  # checked here: building the next resets the fakes
        unrestored = self._battery_coordinator(restored=False)
        self._full_result()
        await unrestored.async_recalculate_history_and_report()
        assert _rebuild_battery_calls == [] and unrestored.battery_state is None

    @pytest.mark.asyncio
    async def test_a_failing_rebuild_is_logged_keeps_the_old_state_and_the_history_succeeds(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._battery_coordinator()
        order = self._order(coord)
        old = coord.battery_state
        self._full_result()
        _rebuild_battery_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            written = await coord.async_recalculate_history_and_report()
        assert written == 3 and coord.battery_state is old
        assert any("battery" in r.getMessage().lower() for r in caplog.records)
        assert "subscriber" not in order and order[-1] == "closing"

    @pytest.mark.asyncio
    async def test_a_cancelled_rebuild_propagates_and_is_no_failure(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._battery_coordinator()

        async def cancel(which: str) -> None:
            if which == "rebuild_battery":
                raise asyncio.CancelledError

        _job_hook[0] = cancel
        self._full_result()
        with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
            await coord.async_recalculate_history_and_report()
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    async def test_a_failing_efficiency_rebuild_does_not_stop_the_battery_rebuild(self) -> None:
        coord = self._battery_coordinator()
        _rebuild_raise_next[0] = True
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert len(_rebuild_battery_calls) == 1
        assert coord.battery_state is not None and _battery_marker(coord.battery_state) == 77


class TestClosingStep(_SlotCoordinatorBase):
    """TASK-0009, ADR-012 Amendment 2026-10-18, ADR-021 §4: the update of the
    recalculated-from sensor is the *last* step of both recalculation entry
    points, so a listener sees final statistics and states."""

    def _bms(self) -> EffyCoordinator:
        _reset_slot_job_fakes()
        coord = EffyCoordinator(
            _FakeHass(),
            _FakeEntry(["sensor.pv"], ["sensor.grid_export"], ["sensor.bms_discharge"]),
        )
        coord._probe_interval = timedelta(milliseconds=1)
        coord.restore_standby(None)
        return coord

    def _record_order(self, coord: EffyCoordinator) -> list[str]:
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        coord.subscribe_updates("sensor.effy_x", lambda _value, _unit: order.append("notify"))
        coord.subscribe_recalculated_from(lambda _ts: order.append("closing"))
        return order

    @pytest.mark.asyncio
    async def test_the_slot_job_closes_after_notify_hour_rewrite_and_standby(self) -> None:
        coord = self._bms()
        order = self._record_order(coord)
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]  # slot 11:55: hour ends
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert order == ["recent", "notify", "hourly", "standby", "closing"]
        assert coord.recalculated_from == _ts(11, 55)

    @pytest.mark.asyncio
    async def test_the_efficiency_update_comes_after_standby_and_before_the_closing_step(
        self,
    ) -> None:
        coord = self._bms()
        coord._entry.options["charge_sensor"] = "sensor.charge"
        coord._charge_id = "sensor.charge"
        coord._grid_import_id = "sensor.bms_discharge"  # a complete pair: grid import + charge
        coord.restore_efficiency(None)
        order = self._record_order(coord)
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert order == ["recent", "notify", "hourly", "standby", "efficiency", "closing"]

    @pytest.mark.asyncio
    async def test_the_manual_history_rewrite_closes_after_notify(self) -> None:
        coord = self._bms()
        order = self._record_order(coord)
        _history_full_return_value[0] = (
            3,
            _ts(9, 0),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        assert await coord.async_recalculate_history_and_report() == 3
        assert order == ["history", "notify", "rebuild_standby", "closing"]
        assert coord.recalculated_from == _ts(9, 0)

    @pytest.mark.asyncio
    async def test_a_failing_hour_rewrite_or_standby_update_still_closes(self) -> None:
        coord = self._bms()
        order = self._record_order(coord)
        _hourly_raise_next[0] = True
        _standby_raise_next[0] = True
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert order == ["recent", "notify", "hourly", "standby", "closing"]

    @pytest.mark.asyncio
    async def test_a_recalculation_that_raises_does_not_close(self) -> None:
        coord = self._bms()
        order = self._record_order(coord)
        _history_raise_next[0] = True
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert "closing" not in order
        assert coord.recalculated_from is None

    @pytest.mark.asyncio
    async def test_a_run_that_touches_nothing_does_not_close(self) -> None:
        coord = self._bms()
        order = self._record_order(coord)
        _history_return_value[0] = (0, None, set(), {})
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert "closing" not in order
        assert coord.recalculated_from is None


class TestPublishedRegistry:
    """TASK-0009, ADR-021 §5: Effy sensors register a descriptor of themselves."""

    def _coordinator(self) -> EffyCoordinator:
        return EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.out"]))

    @staticmethod
    def _descriptor(entity_id: str) -> dict[str, Any]:
        return {"entity_id": entity_id, "series": "effective"}

    def test_a_registered_descriptor_is_listed_and_unregistering_removes_it(self) -> None:
        coord = self._coordinator()
        assert coord.published_descriptors() == []
        unregister = coord.register_published(self._descriptor("sensor.effy_a"))
        assert coord.published_descriptors() == [self._descriptor("sensor.effy_a")]
        unregister()
        assert coord.published_descriptors() == []

    def test_unregistering_twice_is_harmless(self) -> None:
        coord = self._coordinator()
        unregister = coord.register_published(self._descriptor("sensor.effy_a"))
        unregister()
        unregister()
        assert coord.published_descriptors() == []

    def test_a_stale_unregister_does_not_remove_a_re_registered_entity(self) -> None:
        coord = self._coordinator()
        stale = coord.register_published(self._descriptor("sensor.effy_a"))
        coord.register_published(self._descriptor("sensor.effy_a"))  # removed and added again
        stale()
        assert coord.published_descriptors() == [self._descriptor("sensor.effy_a")]

    def test_descriptors_are_copies(self) -> None:
        coord = self._coordinator()
        source = self._descriptor("sensor.effy_a")
        coord.register_published(source)
        source["series"] = "changed"  # the registered copy is unaffected
        listed = coord.published_descriptors()
        listed[0]["series"] = "changed too"
        assert coord.published_descriptors() == [self._descriptor("sensor.effy_a")]


# ---------------------------------------------------------------------------
# No job writes ahead of the recorder (TASK-0035, ADR-020 Amendment)
# ---------------------------------------------------------------------------


class TestAJobNeverWritesAheadOfTheRecorder(_SlotCoordinatorBase):
    """The recorder compiles a period 10 s after its end and runs its tasks in order.

    A job started by the recorder's event is behind that compile by construction. A job
    started by the watchdog (the event stayed away) is not: it works as of 30 s earlier,
    so the slot it writes was compiled before anything it queues.
    """

    @pytest.mark.asyncio
    async def test_a_watchdog_job_works_thirty_seconds_in_the_past(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(12, 0, 5)  # type: ignore[method-assign]
        coord._on_slot_timer(_ts(12, 0, 5))  # the timer fires 5 s after the boundary
        await self._drain(coord)
        assert _probe_calls == [_ts(11, 59, 35)]
        assert [call[2] for call in _history_calls] == [_ts(11, 59, 35)]

    @pytest.mark.asyncio
    async def test_a_watchdog_job_just_after_the_hour_leaves_the_hour_to_the_recorder(
        self,
    ) -> None:
        coord = self._coordinator()
        _history_return_value[0] = (
            1,
            _ts(11, 50),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "kW")},
        )
        coord._now = lambda: _ts(12, 0, 5)  # type: ignore[method-assign]
        coord._on_slot_timer(_ts(12, 0, 5))
        await self._drain(coord)
        assert _hourly_calls == []  # the last compiled slot as of 11:59:35 is 11:50

    @pytest.mark.asyncio
    async def test_a_watchdog_job_rewrites_the_hour_once_its_compile_is_surely_queued(
        self,
    ) -> None:
        coord = self._coordinator()
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "kW")},
        )
        coord._now = lambda: _ts(12, 0, 35)  # type: ignore[method-assign]
        coord._on_slot_timer(_ts(12, 0, 35))
        await self._drain(coord)
        assert [call[1] for call in _hourly_calls] == [_ts(11, 0)]
        assert [call[2] for call in _history_calls] == [_ts(12, 0, 5)]

    @pytest.mark.asyncio
    async def test_an_event_job_is_not_held_back(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert _probe_calls == [_ts(12, 0, 10)]
        assert [call[2] for call in _history_calls] == [_ts(12, 0, 10)]

    @pytest.mark.asyncio
    async def test_an_event_job_that_waited_for_the_lock_serves_only_its_own_slot(self) -> None:
        """Its event proved slot 11:55 compiled; five minutes later 12:00 is not, maybe."""
        coord = self._coordinator()
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        async with coord._recorder_job_lock():
            coord._on_recorder_statistics(None)
            for _ in range(5):
                await asyncio.sleep(0)  # the job probes, then waits for the lock
            coord._now = lambda: _ts(12, 5, 3)  # type: ignore[method-assign]
        await self._drain(coord)
        # the slot at 12:00 is open for any ``now`` up to 12:04:59 and not yet compiled
        assert [call[2] for call in _history_calls] == [_ts(12, 4, 59)]

    @pytest.mark.asyncio
    async def test_an_event_job_that_waited_a_little_reads_current_data(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        async with coord._recorder_job_lock():
            coord._on_recorder_statistics(None)
            for _ in range(5):
                await asyncio.sleep(0)
            coord._now = lambda: _ts(12, 0, 40)  # type: ignore[method-assign]
        await self._drain(coord)
        assert [call[2] for call in _history_calls] == [_ts(12, 0, 40)]


# ---------------------------------------------------------------------------
# One storage for every read (TASK-0036, ADR-025)
# ---------------------------------------------------------------------------


class TestTheCoordinatorOwnsOneStorage(_SlotCoordinatorBase):
    def test_the_storage_reads_max_for_the_pv_inputs_only(self) -> None:
        _created_storage_max_ids.clear()
        self._coordinator()
        assert _created_storage_max_ids == [["sensor.pv"]]  # not the grid export

    @pytest.mark.asyncio
    async def test_the_slot_job_hands_the_same_storage_to_everything_it_reads_with(self) -> None:
        coord = self._coordinator()
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "kW")},
        )
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        names = [name for name, _ in _storage_seen]
        for expected in (
            "probe_last_slot_ready",
            "recalculate_recent",
            "rewrite_hourly",
        ):
            assert expected in names, names
        assert all(storage is coord._storage for _, storage in _storage_seen), _storage_seen

    @pytest.mark.asyncio
    async def test_the_button_clears_it_first_and_hands_it_to_the_recalculation_and_the_rebuilds(
        self,
    ) -> None:
        coord = self._coordinator()
        await coord.async_recalculate_history_and_report()
        assert _storage_events[:2] == ["clear", "history"]
        names = [name for name, _ in _storage_seen]
        assert "recalculate_history" in names
        assert all(storage is coord._storage for _, storage in _storage_seen), _storage_seen

    @pytest.mark.asyncio
    async def test_the_slot_job_does_not_clear_it(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert "clear" not in _storage_events

    @pytest.mark.asyncio
    async def test_it_is_cleared_with_the_recorder_job_lock_held(self) -> None:
        """A slot job in the middle of a read must not see its cache cleared under it."""
        coord = self._coordinator()
        held: list[bool] = []
        original = coord._storage.clear

        def clear() -> None:
            held.append(coord._recorder_job_lock().locked())
            original()

        coord._storage.clear = clear
        await coord.async_recalculate_history_and_report()
        assert held == [True]

    def test_each_entry_has_its_own(self) -> None:
        first = EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.out"]))
        second = EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.out"]))
        assert first._storage is not second._storage


class TestTheDebugExportOfTheButton(_BatteryBase):
    """TASK-0037: with the option on, the button's history run is exported; the coordinator
    owns the lock, the clean cache and the probe that must not fill it."""

    def _exporting(self, tmp_path: Any, *, on: bool = True) -> EffyCoordinator:
        coord = self._coordinator()
        if on:
            coord._entry.options["debug_export"] = True
        coord._hass.config.directory = str(tmp_path)
        return coord

    @pytest.mark.asyncio
    async def test_without_the_option_nothing_is_exported_and_the_run_is_as_before(
        self, tmp_path: Any
    ) -> None:
        coord = self._exporting(tmp_path, on=False)
        await coord.async_recalculate_history_and_report()
        assert _export_seen == [{}]  # not even the keyword
        assert "snapshot" not in _storage_events
        assert not (tmp_path / "effy_debug").exists()

    @pytest.mark.asyncio
    async def test_with_the_option_the_run_gets_a_hook_that_writes_the_file(
        self, tmp_path: Any
    ) -> None:
        import effy.debug_export as debug_export

        coord = self._exporting(tmp_path)
        await coord.async_recalculate_history_and_report()
        assert list(_export_seen[0]) == ["export"]
        assert _export_outcomes == [None]  # the history run is told "later"
        [path] = (tmp_path / "effy_debug").glob("effy-export-*.json")
        document = debug_export.loads(path.read_bytes())
        assert path.name.endswith("-01HZXYEN.json")
        assert document["config"] == coord._entry.options
        assert document["cache"]["version"] == 1  # what the storage's snapshot() returned
        assert document["meta"]["time_zone"] == "Europe/Berlin"
        assert document["meta"]["effy_version"] == "unknown"  # no Home Assistant to ask here
        assert _storage_events == ["clear", "history", "snapshot"]  # cleared first, dumped after

    @pytest.mark.asyncio
    async def test_the_file_is_written_after_the_rebuilds_and_says_what_they_produced(
        self, tmp_path: Any
    ) -> None:
        import effy.debug_export as debug_export

        coord = self._battery_coordinator()
        coord._entry.options["debug_export"] = True
        coord._hass.config.directory = str(tmp_path)
        order: list[str] = []

        async def note(which: str) -> None:
            order.append(which)

        _job_hook[0] = note
        original = coord._storage.snapshot

        def snapshot() -> Any:
            order.append("snapshot")
            return original()

        coord._storage.snapshot = snapshot
        await coord.async_recalculate_history_and_report()
        assert order[-1] == "snapshot" and "rebuild_standby" in order
        [path] = (tmp_path / "effy_debug").glob("effy-export-*.json")
        rebuilds = debug_export.loads(path.read_bytes())["result"]["rebuilds"]
        assert rebuilds["standby"] == {
            "first_slot": None,
            "last_slot": _ts(1, 0).astimezone(timezone.utc).isoformat(),
            "count": 99,
            "estimate_w": 7.0,
        }

    @pytest.mark.asyncio
    async def test_the_file_records_the_levels_and_the_standby_estimate_the_rebuilds_took(
        self, tmp_path: Any
    ) -> None:
        import effy.debug_export as debug_export

        coord = self._battery_coordinator()
        coord._entry.options["debug_export"] = True
        coord._hass.config.directory = str(tmp_path)
        # the button relearns the levels before the run: what the file holds is what it learned
        _noise_return[0] = ({"sensor.pv": _calc_mod.NoiseLevels(gate=5.0, offset=2.0)}, True)
        assert coord._standby_state is not None
        coord._standby_state = replace(coord._standby_state, estimate=3.5)
        await coord.async_recalculate_history_and_report()
        [path] = (tmp_path / "effy_debug").glob("effy-export-*.json")
        inputs = debug_export.loads(path.read_bytes())["inputs"]
        # the held estimate, not the 7.0 the rebuild then left
        assert inputs["standby_reference"] == 3.5 == _rebuild_standby_references[-1]
        assert inputs["noise_levels"] == _calc_mod.noise_learned_to_data(coord._noise)
        assert inputs["noise_levels"]["levels"]["sensor.pv"]["gate"] == 5.0

    @pytest.mark.asyncio
    async def test_the_cache_is_cleared_before_and_dumped_with_the_lock_held(
        self, tmp_path: Any
    ) -> None:
        coord = self._exporting(tmp_path)
        held: list[str] = []
        original = coord._storage.snapshot

        def snapshot() -> Any:
            held.append(f"snapshot:{coord._recorder_job_lock().locked()}")
            return original()

        coord._storage.snapshot = snapshot
        await coord.async_recalculate_history_and_report()
        assert held == ["snapshot:True"]

    @pytest.mark.asyncio
    async def test_a_slot_job_running_first_makes_the_export_wait_for_the_lock(
        self, tmp_path: Any
    ) -> None:
        coord = self._exporting(tmp_path)
        started = asyncio.Event()
        release = asyncio.Event()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)
            if which == "recent":
                started.set()
                await release.wait()

        _job_hook[0] = hook
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await started.wait()
        press = asyncio.ensure_future(coord.async_recalculate_history_and_report())
        await asyncio.sleep(0.01)
        assert order == ["recent"] and "clear" not in _storage_events  # waiting, nothing cleared
        release.set()
        await asyncio.gather(press, coord._slot_job_task)  # type: ignore[arg-type]
        assert order == ["recent", "history"]
        assert _storage_events.index("clear") < _storage_events.index("history")
        assert len(_export_outcomes) == 1

    @pytest.mark.asyncio
    async def test_a_failing_run_frees_the_lock_and_the_next_press_exports_again(
        self, tmp_path: Any
    ) -> None:
        coord = self._exporting(tmp_path)

        async def boom(which: str) -> None:
            raise RuntimeError("recorder exploded")

        _job_hook[0] = boom
        with pytest.raises(RuntimeError):
            await coord.async_recalculate_history_and_report()
        assert not coord._recorder_job_lock().locked()
        _job_hook[0] = None
        await coord.async_recalculate_history_and_report()
        assert len(_export_outcomes) == 1

    @pytest.mark.asyncio
    async def test_every_other_read_still_goes_through_the_cache(self, tmp_path: Any) -> None:
        coord = self._exporting(tmp_path)
        await coord.async_recalculate_history_and_report()
        used = [s for name, s in _storage_seen]
        assert used and all(s is coord._storage for s in used)


class TestWhatTheHistoryButtonRebuilds(_BatteryBase):
    """The button's reach (the question of 2026-11-01, the human's decision of the same day).

    After the history recalculation it resets and replays the standby, the efficiency and
    the battery machine (ADR-018 Amendment 2026-11-01, ADR-023 decision 9). None of the
    three has statistics that Effy writes: their sensors are live states the recorder
    records, so their past is not rewritten by the button, only what they show now.
    """

    @pytest.mark.asyncio
    async def test_all_three_machines_are_rebuilt_standby_first_and_never_fed(self) -> None:
        coord = self._battery_coordinator()
        coord.restore_efficiency(None)
        assert coord.standby_enabled and coord.efficiency_enabled and coord.battery_enabled
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        await coord.async_recalculate_history_and_report()
        assert order == ["history", "rebuild_standby", "rebuild", "rebuild_battery"]
        assert (
            len(_rebuild_standby_calls) == len(_rebuild_calls) == len(_rebuild_battery_calls) == 1
        )
        assert _standby_calls == []  # a rebuild is not a feed


class TestRecoveryOfLostEstimates(_BatteryBase):
    """An estimate that was lost (an empty rebuild took it, or a restart found nothing) comes
    back from what the recorder holds of the sensors (ADR-018, ADR-023 decision 9)."""

    _MEANS = {"standby": 1.7, "charging": 93.0, "discharging": 98.3, "battery": 89.2}

    @pytest.mark.asyncio
    async def test_the_missing_estimates_are_seeded_and_the_sensors_told(self) -> None:
        coord = self._battery_coordinator()
        told: list[str] = []
        coord.subscribe_standby(lambda _s: told.append("standby"))
        coord.subscribe_efficiency(lambda _s: told.append("efficiency"))
        coord.subscribe_battery(lambda _s: told.append("battery"))
        _recorded_means[0] = dict(self._MEANS)
        await coord._async_recover_estimates(_ts(9, 0))
        assert coord.standby_state is not None and coord.standby_state.estimate == 1.7
        assert coord.efficiency_state is not None
        assert coord.efficiency_state.charge.value == pytest.approx(0.93)
        assert coord.efficiency_state.discharge.value == pytest.approx(0.983)
        assert coord.battery_state is not None
        assert told == ["standby", "efficiency"]  # the battery has no estimate to seed

    @pytest.mark.asyncio
    async def test_an_estimate_that_is_there_is_never_replaced(self) -> None:
        coord = self._battery_coordinator()
        coord._standby_state = _calc_mod.DrainState(estimate=5.0, count=3)
        _recorded_means[0] = dict(self._MEANS)
        await coord._async_recover_estimates(_ts(9, 0))
        assert coord.standby_state is not None and coord.standby_state.estimate == 5.0
        assert coord.efficiency_state is not None and coord.efficiency_state.charge.value

    @pytest.mark.asyncio
    async def test_it_looks_once_and_again_after_the_history_button(self) -> None:
        coord = self._battery_coordinator()
        await coord._async_recover_estimates(_ts(9, 0))
        await coord._async_recover_estimates(_ts(9, 5))
        assert len(_recorded_means_calls) == 1  # the recorder had nothing: not asked every job
        _recorded_means[0] = dict(self._MEANS)
        _history_full_return_value[0] = (
            3,
            _ts(9, 0),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        _rebuild_standby_empty_next[0] = True
        await coord.async_recalculate_history_and_report()
        assert len(_recorded_means_calls) == 2
        assert coord.standby_state is not None and coord.standby_state.estimate == 1.7

    @pytest.mark.asyncio
    async def test_nothing_is_read_when_nothing_is_missing(self) -> None:
        coord = self._battery_coordinator()
        coord._standby_state = _calc_mod.DrainState(estimate=5.0)
        coord._efficiency_state = _calc_mod.RunState(
            charge=_calc_mod.EffEstimate(ratio=_calc_mod.DecayedRatio(1.0, 1.0)),
            discharge=_calc_mod.EffEstimate(ratio=_calc_mod.DecayedRatio(1.0, 1.0)),
        )
        coord._battery_state = _calc_mod.BatteryState()
        await coord._async_recover_estimates(_ts(9, 0))
        assert _recorded_means_calls == []

    @pytest.mark.asyncio
    async def test_a_failure_is_logged_and_tried_again_at_the_next_job(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._battery_coordinator()
        _recorded_means_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            await coord._async_recover_estimates(_ts(9, 0))
        assert "reading the last recorded estimates failed" in caplog.text
        _recorded_means[0] = dict(self._MEANS)
        await coord._async_recover_estimates(_ts(9, 5))
        assert coord.standby_state is not None and coord.standby_state.estimate == 1.7


class TestStandbyRebuildAfterHistory(_BatteryBase):
    """The standby machine is reset and replayed by the history button (ADR-018 Amendment)."""

    @staticmethod
    def _full_result() -> None:
        _history_full_return_value[0] = (
            3,
            _ts(9, 0),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )

    @pytest.mark.asyncio
    async def test_it_runs_under_the_lock_after_notify_and_before_the_closing_step(self) -> None:
        coord = self._battery_coordinator()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        coord.subscribe_updates("sensor.effy_x", lambda _v, _u: order.append("notify"))
        coord.subscribe_recalculated_from(lambda _ts: order.append("closing"))
        coord.subscribe_standby(lambda _state: order.append("standby subscriber"))
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert order[:4] == ["history", "notify", "rebuild_standby", "standby subscriber"]
        assert order[-1] == "closing"
        options, now, lock_held = _rebuild_standby_calls[0]
        assert options == coord._entry.options and lock_held and now.tzinfo is not None

    @pytest.mark.asyncio
    async def test_the_old_state_is_replaced_and_the_sensor_is_told(self) -> None:
        coord = self._battery_coordinator()
        seen: list[Any] = []
        coord.subscribe_standby(seen.append)
        old = coord.standby_state
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert coord.standby_state is not old
        assert coord.standby_state is not None and coord.standby_state.count == 99
        assert seen == [coord.standby_state]

    @pytest.mark.asyncio
    async def test_a_replay_that_counts_nothing_keeps_the_estimate_and_the_efficiency_sensors(
        self,
    ) -> None:
        coord = self._battery_coordinator()
        coord._standby_state = _calc_mod.DrainState(
            estimate=12.5, count=40, last_value=11.0, last_source="sensor.grid_import"
        )
        seen: list[Any] = []
        coord.subscribe_standby(seen.append)
        _rebuild_standby_empty_next[0] = True
        self._full_result()
        await coord.async_recalculate_history_and_report()
        state = coord.standby_state
        assert state is not None and state.estimate == 12.5 and state.count == 40
        assert state.last_value == 11.0 and state.last_source == "sensor.grid_import"
        assert state.last_slot == _ts(1, 0)  # the replay's own progress
        assert seen == [state]

    @pytest.mark.asyncio
    async def test_the_estimate_held_before_is_handed_to_the_rebuild_as_the_reference(
        self,
    ) -> None:
        coord = self._battery_coordinator()
        coord._standby_state = _calc_mod.DrainState(estimate=1.8, count=3)
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert _rebuild_standby_references == [1.8]

    @pytest.mark.asyncio
    async def test_the_efficiency_rebuild_is_given_the_estimate_the_standby_rebuild_keeps(
        self,
    ) -> None:
        coord = self._battery_coordinator()
        coord._standby_state = _calc_mod.DrainState(estimate=1.8, count=3)
        _rebuild_standby_empty_next[0] = True  # the replay counts nothing: the held estimate stays
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert ("rebuild_efficiency", 1.8) in _standby_estimates_seen

    @pytest.mark.asyncio
    async def test_a_replay_that_counts_nothing_leaves_no_estimate_without_an_earlier_one(
        self,
    ) -> None:
        coord = self._battery_coordinator()
        coord._standby_state = _calc_mod.DrainState()
        _rebuild_standby_empty_next[0] = True
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert coord.standby_state is not None and coord.standby_state.estimate is None

    @pytest.mark.asyncio
    async def test_without_a_bms_input_or_before_a_restore_nothing_is_rebuilt(self) -> None:
        plain = self._coordinator()
        plain.restore_standby(None)
        assert not plain.standby_enabled  # restored, but no BMS input
        self._full_result()
        await plain.async_recalculate_history_and_report()
        assert _rebuild_standby_calls == []
        unrestored = self._battery_coordinator()
        unrestored._standby_state = None
        self._full_result()
        await unrestored.async_recalculate_history_and_report()
        assert _rebuild_standby_calls == [] and unrestored.standby_state is None

    @pytest.mark.asyncio
    async def test_a_failure_is_logged_the_old_state_stays_and_the_rest_still_runs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._battery_coordinator()
        old = coord.standby_state
        _rebuild_standby_raise_next[0] = True
        self._full_result()
        with caplog.at_level(logging.ERROR):
            written = await coord.async_recalculate_history_and_report()
        assert written == 3
        assert coord.standby_state is old
        assert "rebuilding the standby power estimate failed" in caplog.text
        assert len(_rebuild_calls) == 1 and len(_rebuild_battery_calls) == 1

    @pytest.mark.asyncio
    async def test_a_cancellation_propagates(self) -> None:
        coord = self._battery_coordinator()

        async def hook(which: str) -> None:
            if which == "rebuild_standby":
                raise asyncio.CancelledError

        _job_hook[0] = hook
        self._full_result()
        with pytest.raises(asyncio.CancelledError):
            await coord.async_recalculate_history_and_report()
