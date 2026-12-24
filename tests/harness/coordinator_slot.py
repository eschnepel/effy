"""Moved from ``test_coordinator_slot.py``."""

from __future__ import annotations
import asyncio
import sys
from datetime import datetime, timezone
from types import ModuleType
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from tests.harness.loader import load, new_package
from tests.support import role_options
from unittest.mock import MagicMock
import pytest
from zoneinfo import ZoneInfo

from datetime import timedelta
from pathlib import Path

__all__ = [
    "EffyCoordinator",
    "_BatteryBase",
    "_FakeEntry",
    "_FakeHass",
    "_SlotCoordinatorBase",
    "_battery_calls",
    "_battery_marker",
    "_battery_raise_next",
    "_battery_resolution_seen",
    "_calc_mod",
    "_coord_mod",
    "_created_storage_max_ids",
    "_delta_fail_at",
    "_delta_flow",
    "_delta_lock",
    "_delta_pause",
    "_delta_read_return",
    "_delta_skip_seen",
    "_deltas_return",
    "_derive_return",
    "_efficiency_calls",
    "_efficiency_raise_next",
    "_export_outcomes",
    "_export_seen",
    "_fake_async_probe_last_slot_ready",
    "_history_calls",
    "_history_full_calls",
    "_history_full_return_value",
    "_history_raise_next",
    "_history_return_value",
    "_history_stub",
    "_history_trigger_since",
    "_hourly_calls",
    "_hourly_raise_next",
    "_household_derive_calls",
    "_household_derive_return",
    "_job_hook",
    "_lock_probe",
    "_loss_calls",
    "_loss_gross",
    "_loss_raise_next",
    "_loss_rebuild_calls",
    "_loss_rebuild_empty_next",
    "_loss_store",
    "_noise_calls",
    "_noise_deducted_calls",
    "_noise_deducted_hook",
    "_noise_deducted_raise_next",
    "_noise_deducted_return",
    "_noise_push_calls",
    "_noise_push_raise_next",
    "_noise_raise_next",
    "_noise_return",
    "_noise_seen",
    "_offset_slot_calls",
    "_offset_slot_raise_next",
    "_offset_slot_return",
    "_options_seen",
    "_probe_calls",
    "_probe_raise_next",
    "_probe_results",
    "_pv_scales_return",
    "_rebuild_battery_calls",
    "_rebuild_battery_raise_next",
    "_rebuild_battery_returns",
    "_rebuild_calls",
    "_rebuild_raise_next",
    "_rebuild_standby_calls",
    "_rebuild_standby_empty_next",
    "_rebuild_standby_raise_next",
    "_rebuild_standby_references",
    "_recorded_means",
    "_recorded_means_calls",
    "_recorded_means_raise_next",
    "_rederive_return",
    "_reset_slot_job_fakes",
    "_standby_calls",
    "_standby_estimates_seen",
    "_standby_raise_next",
    "_storage_events",
    "_storage_seen",
    "_stored_units",
    "_trigger_sentinel",
    "_trigger_since_args",
    "_ts",
    "fresh_slot_job",
]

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

_effy_pkg = new_package("effy")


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

_calc_mod = load("effy", "calculation")  # the copy the coordinator uses
load("effy", "sensor_utils")
_coord_mod = load("effy", "coordinator")

if not TYPE_CHECKING:
    EffyCoordinator = _coord_mod.EffyCoordinator


def _ts(h: int, m: int, s: int = 0) -> datetime:
    return datetime(2024, 1, 1, h, m, s, tzinfo=timezone.utc)


def _trigger_sentinel() -> datetime:
    """What the fake recent_trigger_since returns: a fixed, recognisable value,
    so the tests prove the coordinator forwards *its* result instead of
    re-deriving it (the real policy is tested in
    test_history_recent_equivalence.py)."""
    return _ts(0, 0)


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


# ---------------------------------------------------------------------------
# 2. Load effy modules by file path
# ---------------------------------------------------------------------------

_base = Path(__file__).resolve().parent.parent / "custom_components" / "effy"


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
