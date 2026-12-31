"""Moved from ``test_history_recent_equivalence.py``."""

from __future__ import annotations
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import ModuleType
from typing import Any
import pytest
from tests.harness.loader import load, new_package
from tests.support import role_options

__all__ = [
    "patch_history",
    "_reads",
    "patch_get_recorder",
    "_FakeRecorder",
    "_FrozenDatetime",
    "_MODULES",
    "_PKG",
    "_SensorStateClass",
    "_World",
    "_const",
    "_energy_world",
    "_equivalent",
    "_exports",
    "_history",
    "_install",
    "_load_history",
    "_options",
    "_power_world",
    "_run_full_recalc",
    "_run_timer_cycles",
    "_screenshot_readings",
    "_ts",
]
_PKG = "effy_history_under_test"
_UTC = timezone.utc


def _ts(h: int, m: int, s: int = 0, day: int = 1) -> datetime:
    return datetime(2024, 1, day, h, m, s, tzinfo=_UTC)


# ---------------------------------------------------------------------------
# Loading the real history.py with HA stubbed (temporarily)
# ---------------------------------------------------------------------------


class _Statistics:
    """Stand-in for the recorder's long-term table class (distinct from short-term)."""


class _StatisticsShortTerm:
    """Stand-in for the recorder's short-term table class."""


class _SensorStateClass:
    TOTAL_INCREASING = "total_increasing"
    TOTAL = "total"
    MEASUREMENT = "measurement"


def _load_history(
    mean_type: Any = None,
) -> tuple[ModuleType, ModuleType, ModuleType]:
    """Return (history, const, effy_exports) loaded from the real files under a private
    package name, with HA stubbed only for the duration of the load.

    ``mean_type`` is the ``StatisticMeanType`` a newer HA core ships (TASK-0028);
    left out, the older-core stub applies and history.py takes its ImportError branch."""
    loaded = _load_history_modules(mean_type)
    return loaded["history"], loaded["const"], loaded["effy_exports"]


def _load_history_modules(mean_type: Any = None) -> dict[str, ModuleType]:
    """Every module ``_load_history`` loads, by file name, so that a test which needs more of
    the real package (TASK-0045g loads the coordinator and ``__init__`` over the same history)
    can register them under the private package name again for the time of its own load."""
    stub_names = [
        "homeassistant",
        "homeassistant.core",
        "homeassistant.util",
        "homeassistant.components",
        "homeassistant.components.sensor",
        "homeassistant.components.recorder",
        "homeassistant.components.recorder.db_schema",
        "homeassistant.components.recorder.models",
    ]
    module_names = [
        f"{_PKG}.{n}"
        for n in (
            "const",
            "effy_exports",
            "inputs",
            "calculation",
            "sensor_utils",
            "storage",
            "cache",
            "debug_export",
            "recorder_storage",
            "history",
        )
    ]
    touched = [*stub_names, _PKG, *module_names]
    saved: dict[str, ModuleType | None] = {name: sys.modules.get(name) for name in touched}

    def stub(name: str, **attrs: Any) -> None:
        mod = ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        sys.modules[name] = mod

    try:
        stub("homeassistant")
        stub("homeassistant.core", HomeAssistant=object, callback=lambda f: f)
        stub("homeassistant.util", slugify=lambda s: s.lower().replace(".", "_"))
        stub("homeassistant.components")
        stub("homeassistant.components.sensor", SensorStateClass=_SensorStateClass)
        stub("homeassistant.components.recorder", get_instance=lambda hass: None)
        stub(
            "homeassistant.components.recorder.db_schema",
            Statistics=_Statistics,
            StatisticsShortTerm=_StatisticsShortTerm,
        )
        # No StatisticMeanType here on purpose: history.py's defensive
        # ImportError branch handles it (older-HA code path).
        models: dict[str, Any] = {"StatisticData": dict, "StatisticMetaData": dict}
        if mean_type is not None:
            models["StatisticMeanType"] = mean_type
        stub("homeassistant.components.recorder.models", **models)

        new_package(_PKG)

        loaded: dict[str, ModuleType] = {}
        for name in (
            "const",
            "effy_exports",
            "inputs",
            "calculation",
            "sensor_utils",
            "storage",
            "cache",
            "debug_export",
            "recorder_storage",
            "history",
        ):
            mod = load(_PKG, name)
            loaded[name] = mod
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    return loaded


_MODULES = _load_history_modules()
_history, _const, _exports = _MODULES["history"], _MODULES["const"], _MODULES["effy_exports"]
_reads = _MODULES["recorder_storage"]  # where the recorder reads are looked up


# ---------------------------------------------------------------------------
# In-memory recorder world
# ---------------------------------------------------------------------------


@dataclass
class _World:
    """What the faked recorder knows, plus a log of how history.py used it."""

    energy: dict[str, list[tuple[datetime, str]]] = field(default_factory=dict)
    power_means: dict[str, dict[datetime, float]] = field(default_factory=dict)
    units: dict[str, str] = field(default_factory=dict)
    state_classes: dict[str, str] = field(default_factory=dict)
    # entity_id -> {slot_start: value}; whatever was last written (ADR-004: overwrite)
    store: dict[str, dict[datetime, float]] = field(default_factory=dict)
    raw_calls: list[tuple[str, datetime, datetime]] = field(default_factory=list)
    anchor_calls: list[str] = field(default_factory=list)
    stats_calls: list[tuple[datetime, datetime]] = field(default_factory=list)
    # include_long_term flag of every statistics write, in call order (ADR-011 D2)
    write_flags: list[bool] = field(default_factory=list)
    # (include_long_term, include_short_term, {statistic_id: slot_values}) of every write
    write_calls: list[tuple[bool, bool, dict[str, list[tuple[datetime, float]]]]] = field(
        default_factory=list
    )
    # one record per timer cycle run by _run_timer_cycles
    cycles: list[_Cycle] = field(default_factory=list)


@dataclass
class _Cycle:
    """What one slot-timer cycle did, as the coordinator would see it."""

    now: datetime
    earliest: datetime | None
    touched: set[str]
    last_values: dict[str, tuple[float, str]]
    anchor_queries: int
    write_flags: list[bool]


class _FakeRecorder:
    async def async_add_executor_job(self, fn: Callable[..., Any], *args: Any) -> Any:
        return fn(*args)


class _FrozenDatetime(datetime):
    frozen: datetime = _ts(0, 0)

    @classmethod
    def now(cls, tz: Any = None) -> _FrozenDatetime:
        return cls.frozen  # type: ignore[return-value]


def patch_history(monkeypatch: pytest.MonkeyPatch, name: str, value: Any) -> None:
    """Replace ``name`` in every module of the history code that looks it up: the
    ``history`` package, its submodules and ``recorder_storage``."""
    modules = [_history, _reads] + [
        module
        for module in vars(_history).values()
        if isinstance(module, ModuleType) and module.__name__.startswith(f"{_history.__name__}.")
    ]
    holders = [module for module in modules if name in vars(module)]
    assert holders, f"no history module has {name!r}"
    for module in holders:
        monkeypatch.setattr(module, name, value)


def patch_get_recorder(monkeypatch: pytest.MonkeyPatch, get_recorder: Any) -> None:
    """Replace ``get_recorder`` wherever the history code looks it up."""
    patch_history(monkeypatch, "get_recorder", get_recorder)


def _install(monkeypatch: pytest.MonkeyPatch, world: _World) -> None:
    h = _history

    def fetch_raw(
        _hass: Any, eid: str, start: datetime, end: datetime
    ) -> list[tuple[datetime, str]]:
        world.raw_calls.append((eid, start, end))
        readings = world.energy[eid]
        before = [r for r in readings if r[0] < start]
        # include_start_time_state=True: the state in effect at `start` comes
        # back *stamped with `start`*, not with when it really changed (HA's
        # recorder behaviour as far as known). Deliberately the conservative
        # model: a jump whose real t1 predates the fetch is then only seen
        # correctly by a fetch that starts early enough.
        head = [(start, before[-1][1])] if before else []
        return head + [r for r in readings if start <= r[0] <= end]

    def fetch_anchor(
        _hass: Any, eid: str, before: datetime, _max_days: int
    ) -> tuple[datetime, str] | None:
        world.anchor_calls.append(eid)
        valid = [
            r
            for r in world.energy[eid]
            if r[0] < before and h._parse_energy_state(r[1]) is not None
        ]
        return valid[-1] if valid else None

    def fetch_stats(
        _hass: Any, eids: list[str], start: datetime, end: datetime, _max_ids: Any = ()
    ) -> dict[str, list[dict[str, Any]]]:
        world.stats_calls.append((start, end))
        slot = timedelta(minutes=5)
        return {
            eid: [
                {"start": s, "mean": v}
                for s, v in sorted(world.power_means.get(eid, {}).items())
                if start <= s and s + slot <= end  # the recorder only compiled closed slots
            ]
            for eid in eids
        }

    async def write(
        _hass: Any,
        per_sensor: dict[str, dict[str, Any]],
        short_term_cutoff: datetime | None = None,
        include_long_term: bool = True,
        include_short_term: bool = True,
    ) -> int:
        world.write_flags.append(include_long_term)
        world.write_calls.append(
            (
                include_long_term,
                include_short_term,
                {eid: list(info["slot_values"]) for eid, info in per_sensor.items()},
            )
        )
        written = 0
        for eid, info in per_sensor.items():
            if not include_short_term:
                continue
            for slot, value in info["slot_values"]:
                world.store.setdefault(eid, {})[slot] = value
                written += 1
        return written

    patch_get_recorder(monkeypatch, lambda _hass: _FakeRecorder())
    monkeypatch.setattr(_reads, "_get_unit", lambda _hass, eid: world.units[eid])
    monkeypatch.setattr(_reads, "_get_state_class", lambda _hass, eid: world.state_classes[eid])
    monkeypatch.setattr(_reads, "_get_statistics_units", lambda _hass, _ids: dict(world.units))
    monkeypatch.setattr(_reads, "_get_short_term_retention_days", lambda _hass: 10)
    monkeypatch.setattr(_reads, "_fetch_raw_energy_states", fetch_raw)
    monkeypatch.setattr(_reads, "_fetch_last_valid_state_before", fetch_anchor)
    monkeypatch.setattr(_reads, "_fetch_statistics", fetch_stats)
    monkeypatch.setattr(h.writer, "_write_recorder_statistics", write)
    patch_history(monkeypatch, "datetime", _FrozenDatetime)


def _options(
    inputs: list[str], outputs: list[str] | None = None, bms: list[str] | None = None
) -> dict[str, Any]:
    """``inputs`` are the PV inputs, ``bms`` the BMS inputs (ADR-019)."""
    return role_options(inputs, bms or [], outputs or [], **{_const.CONF_MAX_HISTORY_DAYS: 5})


def _energy_world(**sensors: list[tuple[datetime, str]]) -> _World:
    world = _World()
    for eid, readings in sensors.items():
        world.energy[eid] = readings
        world.units[eid] = "kWh"
        world.state_classes[eid] = _SensorStateClass.TOTAL_INCREASING
    return world


async def _run_timer_cycles(
    world: _World,
    options: dict[str, Any],
    first: datetime,
    last: datetime,
    *,
    pause: tuple[datetime, datetime] | None = None,
    restart_after_pause: bool = False,
    catch_up: bool = True,
    noise: Mapping[str, Any] | None = None,
) -> dict[str, dict[datetime, float]]:
    """Run async_recalculate_recent every 5 minutes, the way
    EffyCoordinator's slot timer does: one reading cache shared across
    cycles (ADR-015) and the end time of the last completed cycle turned
    into ``trigger_since`` by the real ``history.recent_trigger_since``
    (ADR-014 Amendment 2026-10-06).

    ``pause=(from, to)``: no cycle runs for ``from <= now < to`` (HA blocked,
    host suspended). ``restart_after_pause``: the pause was a Home Assistant
    restart — cache and last-run marker are gone afterwards.
    ``catch_up=False`` passes no ``trigger_since`` at all: the pre-2026-10-06
    behaviour, used as a negative control.
    """
    cache: dict[str, tuple[datetime, str]] = {}
    previous_run: datetime | None = None
    now = first
    while now <= last:
        if pause is not None and pause[0] <= now < pause[1]:
            now += timedelta(minutes=5)
            if restart_after_pause and now >= pause[1]:
                cache, previous_run = {}, None
            continue
        anchors_before = len(world.anchor_calls)
        flags_before = len(world.write_flags)
        _written, earliest, touched, last_values, _deltas = await _history.async_recalculate_recent(
            object(),
            options,
            now,
            energy_reading_cache=cache,
            trigger_since=_history.recent_trigger_since(previous_run, now) if catch_up else None,
            noise=noise,
        )
        previous_run = now
        world.cycles.append(
            _Cycle(
                now,
                earliest,
                touched,
                last_values,
                len(world.anchor_calls) - anchors_before,
                world.write_flags[flags_before:],
            )
        )
        now += timedelta(minutes=5)
    result = {eid: dict(slots) for eid, slots in world.store.items()}
    world.store.clear()
    return result


async def _run_full_recalc(
    world: _World,
    options: dict[str, Any],
    at: datetime,
    noise: Mapping[str, Any] | None = None,
) -> dict[str, dict[datetime, float]]:
    _FrozenDatetime.frozen = at
    await _history.async_recalculate_history(object(), options, noise=noise)
    result = {eid: dict(slots) for eid, slots in world.store.items()}
    world.store.clear()
    return result


def _equivalent(
    timer: dict[str, dict[datetime, float]],
    full: dict[str, dict[datetime, float]],
    lo: datetime,
    hi: datetime,
) -> bool:
    """True when both stores hold the same slots and values in [lo, hi)."""
    if set(timer) != set(full):
        return False
    for eid in timer:
        a = {s: v for s, v in timer[eid].items() if lo <= s < hi}
        b = {s: v for s, v in full[eid].items() if lo <= s < hi}
        if a.keys() != b.keys() or a != pytest.approx(b):
            return False
    return True


# The BMS battery-charge screenshot: 0.01 kWh ticks every 19-35 min.
_TICKS = [(7, 30), (10, 50), (11, 25), (11, 52), (12, 14), (12, 34), (12, 53)]


def _screenshot_readings(jitter_seconds: int = 0) -> list[tuple[datetime, str]]:
    return [(_ts(h, m, jitter_seconds), f"{5.0 + 0.01 * i:.2f}") for i, (h, m) in enumerate(_TICKS)]


# ---------------------------------------------------------------------------
# Recorder-synchronized trigger (TASK-0006): the probe of the slot job
# ---------------------------------------------------------------------------


def _power_world(**sensors: dict[datetime, float]) -> _World:
    world = _World()
    for eid, means in sensors.items():
        world.power_means[eid] = means
        world.units[eid] = "W"
        world.state_classes[eid] = _SensorStateClass.MEASUREMENT
    return world
