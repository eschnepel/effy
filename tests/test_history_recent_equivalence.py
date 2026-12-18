"""
End-to-end equivalence test: slot-timer path vs. full history recalc
(ADR-014 Amendment 2026-10-05, item 7; capability CAP-1).

Runs the *real* ``history.async_recalculate_recent`` cycle by cycle (the way
EffyCoordinator's slot timer does, every 5 minutes at HH:MM:05) against a
faked recorder, then runs the real ``history.async_recalculate_history`` over
the same raw data, and asserts the two leave identical statistics for every
closed slot — in particular that a low-resolution counter jump spread over
more than RECENT_RECALC_WINDOW is no longer left half-written (the BMS
battery-charge bug: only ~half of the energy survived, with 0-gaps between
ticks).

history.py needs ``homeassistant.components.recorder`` & friends, which are
impractical to run without a real HA instance. Like
tests/test_coordinator_slot.py, HA is stubbed via ``sys.modules`` (no HA
install needed); unlike it, the *real* history.py is loaded, and only its
recorder-facing helpers (raw-state fetch, offline-anchor lookback, statistics
fetch/write, unit and state-class lookups) are replaced by in-memory fakes.
The stubs are registered only while the modules load and removed again
afterwards, and the loaded package has a private name, so this file neither
clobbers nor leaks into the other test modules' own stubs.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.support import role_options

_BASE = Path(__file__).resolve().parent.parent / "custom_components" / "effy"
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

        pkg = ModuleType(_PKG)
        pkg.__path__ = [str(_BASE)]
        pkg.__package__ = _PKG
        sys.modules[_PKG] = pkg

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
            spec = importlib.util.spec_from_file_location(f"{_PKG}.{name}", _BASE / f"{name}.py")
            assert spec and spec.loader
            mod = importlib.util.module_from_spec(spec)
            mod.__package__ = _PKG
            sys.modules[f"{_PKG}.{name}"] = mod
            setattr(pkg, name, mod)
            spec.loader.exec_module(mod)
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

    monkeypatch.setattr(h, "get_recorder", lambda _hass: _FakeRecorder())
    monkeypatch.setattr(h, "_get_unit", lambda _hass, eid: world.units[eid])
    monkeypatch.setattr(h, "_get_state_class", lambda _hass, eid: world.state_classes[eid])
    monkeypatch.setattr(h, "_get_statistics_units", lambda _hass, _ids: dict(world.units))
    monkeypatch.setattr(h, "_get_short_term_retention_days", lambda _hass: 10)
    monkeypatch.setattr(h, "_fetch_raw_energy_states", fetch_raw)
    monkeypatch.setattr(h, "_fetch_last_valid_state_before", fetch_anchor)
    monkeypatch.setattr(h, "_fetch_statistics", fetch_stats)
    monkeypatch.setattr(h, "_write_recorder_statistics", write)
    monkeypatch.setattr(h, "datetime", _FrozenDatetime)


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


def _fixed_window_rule(
    _jump_windows: list[tuple[datetime, datetime]],
    now: datetime,
    window: timedelta,
    _max_lookback: timedelta,
    _slot_minutes: int = 5,
    trigger_since: datetime | None = None,
) -> datetime:
    """Negative control: the pre-amendment behaviour (always exactly the window)."""
    return now - window


# The BMS battery-charge screenshot: 0.01 kWh ticks every 19-35 min.
_TICKS = [(7, 30), (10, 50), (11, 25), (11, 52), (12, 14), (12, 34), (12, 53)]


def _screenshot_readings(jitter_seconds: int = 0) -> list[tuple[datetime, str]]:
    return [(_ts(h, m, jitter_seconds), f"{5.0 + 0.01 * i:.2f}") for i, (h, m) in enumerate(_TICKS)]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

SENSOR = "sensor.bms_charge"


class TestSlotTimerEqualsFullRecalc:
    @pytest.mark.parametrize("jitter_seconds", [0, 37])
    async def test_screenshot_scenario_matches_and_conserves_energy(
        self, monkeypatch: pytest.MonkeyPatch, jitter_seconds: int
    ) -> None:
        world = _energy_world(**{SENSOR: _screenshot_readings(jitter_seconds)})
        _install(monkeypatch, world)
        options = _options([SENSOR])
        last_cycle = _ts(13, 5, 5)

        timer = await _run_timer_cycles(world, options, _ts(10, 0, 5), last_cycle)
        full = await _run_full_recalc(world, options, last_cycle)

        assert _equivalent(timer, full, _ts(10, 0), _ts(13, 5))  # slot 13:05 still in progress
        # derived power is in kW-equivalent per 5-min slot: kW * (5/60) h = kWh.
        power = timer[_history._effy_power_entity_id(SENSOR)]
        energy_kwh = sum(v for s, v in power.items() if s < _ts(13, 5)) / 12
        assert energy_kwh == pytest.approx(0.06)  # 6 ticks of 0.01 kWh, none lost

    async def test_negative_control_fixed_window_is_not_equivalent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Proves the test can fail: with the pre-amendment rule the same
        scenario loses about half the energy (the production bug)."""
        world = _energy_world(**{SENSOR: _screenshot_readings()})
        _install(monkeypatch, world)
        monkeypatch.setattr(_history, "recent_rewrite_start", _fixed_window_rule)
        options = _options([SENSOR])

        timer = await _run_timer_cycles(world, options, _ts(10, 0, 5), _ts(13, 5, 5))
        full = await _run_full_recalc(world, options, _ts(13, 5, 5))

        assert not _equivalent(timer, full, _ts(10, 0), _ts(13, 5))
        power = timer[_history._effy_power_entity_id(SENSOR)]
        assert sum(v for s, v in power.items() if s < _ts(13, 5)) / 12 < 0.04

    async def test_offline_recovery_rewrites_the_whole_outage(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        readings = [(_ts(8, 0), "5.00"), (_ts(8, 30), "unavailable"), (_ts(11, 0), "5.05")]
        world = _energy_world(**{SENSOR: readings})
        _install(monkeypatch, world)
        options = _options([SENSOR])

        timer = await _run_timer_cycles(world, options, _ts(8, 0, 5), _ts(11, 35, 5))
        full = await _run_full_recalc(world, options, _ts(11, 35, 5))

        assert _equivalent(timer, full, _ts(8, 0), _ts(11, 35))
        power = timer[_history._effy_power_entity_id(SENSOR)]
        assert sum(v for s, v in power.items() if s < _ts(11, 35)) / 12 == pytest.approx(0.05)

    async def test_zero_delta_offline_recovery_zero_fills_the_outage(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AUDIT-0001: the counter is the same before and after the outage.
        A full recalc writes explicit 0s over the outage; the timer path must
        too (item 7), not leave "no data" until the next full recalc."""
        readings = [(_ts(8, 0), "5.00"), (_ts(8, 30), "unavailable"), (_ts(11, 0), "5.00")]
        world = _energy_world(**{SENSOR: readings})
        _install(monkeypatch, world)
        options = _options([SENSOR])

        timer = await _run_timer_cycles(world, options, _ts(8, 0, 5), _ts(11, 35, 5))
        full = await _run_full_recalc(world, options, _ts(11, 35, 5))

        assert _equivalent(timer, full, _ts(8, 0), _ts(11, 35))
        power = timer[_history._effy_power_entity_id(SENSOR)]
        outage = {s: v for s, v in power.items() if _ts(8, 30) <= s < _ts(11, 0)}
        assert len(outage) == 30  # every outage slot exists...
        assert set(outage.values()) == {0.0}  # ...and is an explicit 0

    async def test_waterfall_stays_consistent_across_sensors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Input A (jumpy kWh counter) + input C (power, mean per slot) +
        output B (kWh counter): the effective (post-waterfall) series of *all*
        sensors must match, which only holds if the extended range is global
        (amendment item 3), not per sensor."""
        a, b, c = "sensor.a_in", "sensor.b_out", "sensor.c_in"
        world = _energy_world(
            **{
                a: _screenshot_readings(),
                # sparse jump at 09:40 (window 07:40-09:40, i.e. its real start
                # lies before the slot timer's *first* raw fetch at ~10:30), then
                # regular ticks: only a second fetch from the extended start
                # sees the 07:00 reading correctly.
                b: [(_ts(7, 0), "1.00"), (_ts(9, 40), "1.01")]
                + [
                    (_ts(10, 0) + timedelta(minutes=8 * i), f"{1.01 + 0.01 * (i + 1):.2f}")
                    for i in range(22)
                ],
            }
        )
        world.units[c] = "W"
        world.state_classes[c] = _SensorStateClass.MEASUREMENT
        slot = _ts(9, 0)
        while slot < _ts(13, 30):
            world.power_means[c] = {**world.power_means.get(c, {}), slot: 90.0}
            slot += timedelta(minutes=5)
        _install(monkeypatch, world)
        options = _options([a, c], [b])

        timer = await _run_timer_cycles(world, options, _ts(10, 0, 5), _ts(13, 5, 5))
        full = await _run_full_recalc(world, options, _ts(13, 5, 5))

        assert _equivalent(timer, full, _ts(10, 0), _ts(13, 5))
        assert (
            len(timer) >= 3
        )  # effective for both inputs + derived power etc. were really compared

        # ...and the same scenario with the old fixed window is NOT equivalent.
        world2 = _energy_world(**{a: world.energy[a], b: world.energy[b]})
        world2.units[c] = "W"
        world2.state_classes[c] = _SensorStateClass.MEASUREMENT
        world2.power_means = world.power_means
        _install(monkeypatch, world2)
        monkeypatch.setattr(_history, "recent_rewrite_start", _fixed_window_rule)
        timer2 = await _run_timer_cycles(world2, options, _ts(10, 0, 5), _ts(13, 5, 5))
        full2 = await _run_full_recalc(world2, options, _ts(13, 5, 5))
        assert not _equivalent(timer2, full2, _ts(10, 0), _ts(13, 5))


class TestRewriteRangeBehaviour:
    async def test_idle_cycle_does_one_fetch_per_sensor_over_todays_range(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No jump in the last RECENT_RECALC_WINDOW: range, queries and
        writes are exactly what they were before the amendment."""
        world = _energy_world(**{SENSOR: [(_ts(7, 30), "5.00"), (_ts(10, 50), "5.01")]})
        _install(monkeypatch, world)
        now = _ts(12, 0, 5)

        written, earliest, _touched, _last, _deltas = await _history.async_recalculate_recent(
            object(), _options([SENSOR]), now
        )

        base = now - _history.RECENT_RECALC_WINDOW
        assert world.raw_calls == [(SENSOR, base - _history._RAW_HISTORY_BOUNDARY_MARGIN, now)]
        assert earliest == _ts(11, 45)  # unaligned base 11:40:05 -> first whole slot (unchanged)
        assert written > 0

    async def test_jump_cycle_extends_globally_and_refetches_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        c = "sensor.c_in"
        world = _energy_world(**{SENSOR: [(_ts(7, 30), "5.00"), (_ts(10, 50), "5.01")]})
        world.units[c] = "W"
        world.state_classes[c] = _SensorStateClass.MEASUREMENT
        world.power_means[c] = {_ts(8, 0) + timedelta(minutes=5 * i): 50.0 for i in range(60)}
        _install(monkeypatch, world)
        now = _ts(10, 55, 5)

        _written, earliest, _touched, _last, _deltas = await _history.async_recalculate_recent(
            object(), _options([SENSOR, c]), now
        )

        margin = _history._RAW_HISTORY_BOUNDARY_MARGIN
        base = now - _history.RECENT_RECALC_WINDOW
        extended = _ts(8, 50)  # 10:50 jump, 120 min cap -> window starts 08:50
        assert world.raw_calls == [(SENSOR, base - margin, now), (SENSOR, extended - margin, now)]
        # the power-family sensor is fetched from the same, extended start
        assert world.stats_calls == [(extended, now)]
        assert earliest == extended
        # a sensor that did not jump itself got rewritten over the extended range too
        assert min(world.store[_history._effy_entity_id(c)]) == extended

    async def test_extension_is_bounded_by_max_lookback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Offline for 3 days, recovery inside the window: the anchor lookback
        finds the pre-outage reading, but the rewrite stops at the 1-day bound."""
        readings = [
            (_ts(8, 0, day=1), "5.00"),
            (_ts(9, 0, day=1), "unavailable"),
            (_ts(11, 58, day=4), "5.05"),
        ]
        world = _energy_world(**{SENSOR: readings})
        _install(monkeypatch, world)
        now = _ts(12, 0, 5, day=4)

        _written, earliest, _touched, _last, _deltas = await _history.async_recalculate_recent(
            object(), _options([SENSOR]), now
        )

        assert earliest == _ts(12, 0, day=3)  # slot-aligned (now - 1 day)
        assert earliest is not None
        assert earliest - now == pytest.approx(
            -_history.RECENT_REWRITE_MAX_LOOKBACK, abs=timedelta(minutes=5)
        )
        # the anchor was needed for both the base fetch and the extended one
        assert world.anchor_calls == [SENSOR, SENSOR]


# ---------------------------------------------------------------------------
# AUDIT-0002, Issue 1 — jumps that arrive while no cycle is running
# (ADR-014 Amendment 2026-10-06)
# ---------------------------------------------------------------------------

_PAUSE = (_ts(11, 55, 5), _ts(12, 40, 5))  # no cycle from 11:55:05 to 12:35:05


class TestCatchUpAfterPause:
    async def _run(
        self, monkeypatch: pytest.MonkeyPatch, **kwargs: Any
    ) -> tuple[bool, float, _World]:
        world = _energy_world(**{SENSOR: _screenshot_readings()})
        _install(monkeypatch, world)
        options = _options([SENSOR])
        timer = await _run_timer_cycles(world, options, _ts(10, 0, 5), _ts(13, 5, 5), **kwargs)
        full = await _run_full_recalc(world, options, _ts(13, 5, 5))
        power = timer[_history._effy_power_entity_id(SENSOR)]
        energy_kwh = sum(v for s, v in power.items() if s < _ts(13, 5)) / 12
        return _equivalent(timer, full, _ts(10, 0), _ts(13, 5)), energy_kwh, world

    async def test_pause_longer_than_the_window_is_caught_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The audit's reproduction: the 12:14 tick arrived during the pause,
        so it was older than RECENT_RECALC_WINDOW at the first cycle after
        it and used to stay half-written (0.0418 instead of 0.0600 kWh)."""
        equivalent, energy_kwh, _ = await self._run(monkeypatch, pause=_PAUSE)
        assert equivalent
        assert energy_kwh == pytest.approx(0.06)

    async def test_home_assistant_restart_catches_up_on_the_first_cycle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Restart = reading cache and last-run marker are gone: the first
        cycle assumes a one-off RECENT_REWRITE_MAX_LOOKBACK catch-up."""
        equivalent, energy_kwh, _ = await self._run(
            monkeypatch, pause=_PAUSE, restart_after_pause=True
        )
        assert equivalent
        assert energy_kwh == pytest.approx(0.06)

    @pytest.mark.parametrize("restart", [False, True])
    async def test_negative_control_without_trigger_since_loses_energy(
        self, monkeypatch: pytest.MonkeyPatch, restart: bool
    ) -> None:
        """Proves the tests above can fail: the pre-2026-10-06 behaviour."""
        equivalent, energy_kwh, _ = await self._run(
            monkeypatch, pause=_PAUSE, restart_after_pause=restart, catch_up=False
        )
        assert not equivalent
        assert energy_kwh < 0.045

    async def test_normal_cadence_is_unchanged_by_trigger_since(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """previous_run 5 minutes ago lies inside the window: same range,
        same single fetch per sensor as without trigger_since."""
        world = _energy_world(**{SENSOR: [(_ts(7, 30), "5.00"), (_ts(10, 50), "5.01")]})
        _install(monkeypatch, world)
        now = _ts(12, 0, 5)

        _w, earliest, _t, _l, _deltas = await _history.async_recalculate_recent(
            object(),
            _options([SENSOR]),
            now,
            trigger_since=_history.recent_trigger_since(now - timedelta(minutes=5), now),
        )

        base = now - _history.RECENT_RECALC_WINDOW
        assert world.raw_calls == [(SENSOR, base - _history._RAW_HISTORY_BOUNDARY_MARGIN, now)]
        assert earliest == _ts(11, 45)

    async def test_first_cycle_reads_one_day_of_raw_history_and_rewrites_only_what_changed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Catch-up cost: the first fetch reaches back RECENT_REWRITE_MAX_LOOKBACK
        (plus margin) — but without a trigger in that day nothing extra is
        rewritten, and no second fetch happens."""
        world = _energy_world(**{SENSOR: [(_ts(7, 30, day=1), "5.00")]})
        _install(monkeypatch, world)
        now = _ts(12, 0, 5, day=2)

        _w, earliest, _t, _l, _deltas = await _history.async_recalculate_recent(
            object(),
            _options([SENSOR]),
            now,
            trigger_since=_history.recent_trigger_since(None, now),
        )

        expected_start = now - _history.RECENT_REWRITE_MAX_LOOKBACK
        assert world.raw_calls == [
            (SENSOR, expected_start - _history._RAW_HISTORY_BOUNDARY_MARGIN, now)
        ]
        assert earliest == _ts(11, 45, day=2)

    async def test_catch_up_does_not_rewrite_a_day_for_a_jump_older_than_the_bound(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A long pause (3 days) must not turn an ancient jump into a full-day
        rewrite: it can no longer change anything inside the bounded range."""
        readings = [(_ts(8, 0, day=1), "5.00"), (_ts(9, 0, day=1), "5.01")]
        world = _energy_world(**{SENSOR: readings})
        _install(monkeypatch, world)
        now = _ts(12, 0, 5, day=4)

        _w, earliest, _t, _l, _deltas = await _history.async_recalculate_recent(
            object(), _options([SENSOR]), now, trigger_since=_ts(9, 5, day=1)
        )

        assert earliest == _ts(11, 45, day=4)
        assert len(world.raw_calls) == 1  # no extended second fetch

    def test_trigger_since_policy(self) -> None:
        now = _ts(12, 0, 5)
        assert (
            _history.recent_trigger_since(None, now) == now - _history.RECENT_REWRITE_MAX_LOOKBACK
        )
        last = _ts(11, 30, 5)
        assert _history.recent_trigger_since(last, now) == last


# ---------------------------------------------------------------------------
# TASK-0007a — Effy writes no statistic for the open slot
# (ADR-016 Amendment 2026-10-16; supersedes the 2026-10-06 provisional value)
# ---------------------------------------------------------------------------


def _steady_then_faster_readings(step: float = 0.002) -> list[tuple[datetime, str]]:
    """A counter ticking every minute: +``step`` kWh until 12:00, then +2*step."""
    readings: list[tuple[datetime, str]] = []
    value = 5.0
    minute = _ts(11, 0)
    while minute <= _ts(12, 10):
        value += step if minute <= _ts(12, 0) else 2 * step
        readings.append((minute, f"{value:.3f}"))
        minute += timedelta(minutes=1)
    return readings


OUT = "sensor.bms_out"


class TestNoOpenSlotStatistic:
    def _world(self, monkeypatch: pytest.MonkeyPatch) -> _World:
        """Input 0.12 kW (0.24 kW from 12:00) and an output counter at half
        that, so the *effective* value (the output's share) is non-zero too."""
        world = _energy_world(
            **{
                SENSOR: _steady_then_faster_readings(0.002),
                OUT: _steady_then_faster_readings(0.001),
            }
        )
        _install(monkeypatch, world)
        return world

    async def test_slot_job_writes_no_row_for_the_open_slot_and_pushes_the_last_completed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._world(monkeypatch)
        power_id = _history._effy_power_entity_id(SENSOR)
        effective_id = _history._effy_entity_id(SENSOR)

        timer = await _run_timer_cycles(
            world, _options([SENSOR], [OUT]), _ts(12, 0, 10), _ts(12, 0, 10)
        )

        power, effective = timer[power_id], timer[effective_id]
        assert power[_ts(11, 55)] == pytest.approx(0.12)  # 0.002 kWh/min = 0.12 kW
        assert effective[_ts(11, 55)] == pytest.approx(0.06)
        for eid, series in timer.items():  # no series has a row for the open slot
            assert max(series) <= _ts(11, 55), eid
        cycle = world.cycles[0]
        # the live value is the last completed slot's calculated value
        assert cycle.last_values[power_id][0] == pytest.approx(0.12)
        assert cycle.last_values[power_id][1] == "kW"
        assert cycle.last_values[effective_id][0] == pytest.approx(0.06)
        assert cycle.last_values[effective_id][1] == "kW"
        assert {power_id, effective_id} <= cycle.touched

    async def test_the_next_cycle_updates_the_completed_slot_with_its_real_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._world(monkeypatch)
        power_id = _history._effy_power_entity_id(SENSOR)

        timer = await _run_timer_cycles(
            world, _options([SENSOR], [OUT]), _ts(12, 0, 10), _ts(12, 5, 10)
        )

        # 12:00 was never written while open; the second cycle writes it once,
        # closed, with the real 0.004 kWh/min = 0.24 kW; 12:05 is not written.
        assert timer[power_id][_ts(12, 0)] == pytest.approx(0.24)
        assert _ts(12, 5) not in timer[power_id]

    async def test_full_history_recalc_writes_no_open_slot_and_pushes_the_last_completed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._world(monkeypatch)
        power_id = _history._effy_power_entity_id(SENSOR)
        _FrozenDatetime.frozen = _ts(12, 0, 10)

        _written, _start, touched, last_values, _deltas = await _history.async_recalculate_history(
            object(), _options([SENSOR], [OUT])
        )

        assert max(world.store[power_id]) == _ts(11, 55)  # no ~0 sliver for 12:00
        assert last_values[power_id][0] == pytest.approx(0.12)  # not the ~0 sliver
        assert last_values[power_id][1] == "kW"
        assert power_id in touched

    async def test_sensor_that_is_offline_right_now_still_has_nothing_to_write(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        readings = [(_ts(11, 0), "5.00"), (_ts(11, 30), "5.01"), (_ts(11, 58), "unavailable")]
        world = _energy_world(**{SENSOR: readings})
        _install(monkeypatch, world)
        power_id = _history._effy_power_entity_id(SENSOR)

        timer = await _run_timer_cycles(world, _options([SENSOR]), _ts(12, 0, 10), _ts(12, 0, 10))

        assert _ts(12, 0) not in timer.get(power_id, {})

    async def test_smoothed_series_is_unaffected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Power-family inputs only ever have compiled (closed) slots."""
        c = "sensor.c_in"
        world = _energy_world(**{SENSOR: _steady_then_faster_readings()})
        world.units[c] = "W"
        world.state_classes[c] = _SensorStateClass.MEASUREMENT
        world.power_means[c] = {_ts(11, 0) + timedelta(minutes=5 * i): 80.0 for i in range(12)}
        _install(monkeypatch, world)

        timer = await _run_timer_cycles(
            world, _options([SENSOR, c]), _ts(12, 0, 10), _ts(12, 0, 10)
        )

        assert max(timer[_history._effy_smoothed_entity_id(c)]) == _ts(11, 55)


class TestEffyWritesMeanAndStateOnly:
    """HA's ``_update_statistics`` replaces every column of an updated row, so an
    Effy update of a row the recorder inserted leaves ``min``/``max`` NULL (the
    recorder's native values are replaced). Effy therefore must never send
    ``min``/``max``/``sum`` (TASK-0007a)."""

    async def test_every_written_statistic_has_exactly_start_mean_and_state(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorded: list[tuple[Any, list[dict[str, Any]], Any]] = []

        class _Instance:
            def async_import_statistics(
                self, metadata: Any, stats: list[dict[str, Any]], table: Any
            ) -> None:
                recorded.append((metadata, stats, table))

            async def async_block_till_done(self) -> None:
                return None

        real_write = _history._write_recorder_statistics
        monkeypatch.setattr(_history, "get_recorder", lambda _hass: _Instance())
        series = {
            "sensor.effy_x": {
                "unit": "kW",
                "slot_values": [(_ts(11, 50), 1.0), (_ts(11, 55), 2.0)],
            }
        }
        await real_write(object(), series, include_long_term=True)
        assert recorded
        for _meta, stats, _table in recorded:
            for row in stats:
                assert set(row) == {"start", "mean", "state"}

    async def test_the_rows_carry_exactly_the_published_aggregations(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """TASK-0009, ADR-021 §3: ``aggregations`` in the published list is one
        constant; it must equal what the writer sends, short-term and long-term."""
        recorded: list[list[dict[str, Any]]] = []

        class _Instance:
            def async_import_statistics(
                self, metadata: Any, stats: list[dict[str, Any]], table: Any
            ) -> None:
                recorded.append(stats)

            async def async_block_till_done(self) -> None:
                return None

        monkeypatch.setattr(_history, "get_recorder", lambda _hass: _Instance())
        series = {
            "sensor.effy_x": {
                "unit": "kW",
                "slot_values": [(_ts(11, 50), 1.0), (_ts(11, 55), 2.0)],
            }
        }
        await _history._write_recorder_statistics(object(), series, include_long_term=True)
        assert len(recorded) == 2  # the short-term and the long-term table
        for stats in recorded:
            for row in stats:
                assert set(row) - {"start"} == set(_exports.EFFY_AGGREGATIONS)

    async def test_short_term_can_be_left_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        recorded: list[Any] = []

        class _Instance:
            def async_import_statistics(self, metadata: Any, stats: Any, table: Any) -> None:
                recorded.append(table)

            async def async_block_till_done(self) -> None:
                return None

        real_write = _history._write_recorder_statistics
        monkeypatch.setattr(_history, "get_recorder", lambda _hass: _Instance())
        series = {"sensor.effy_x": {"unit": "kW", "slot_values": [(_ts(11, 55), 2.0)]}}
        await real_write(object(), series, include_long_term=True, include_short_term=False)
        assert recorded == [_history.Statistics]  # only the long-term table

        recorded.clear()
        await real_write(object(), series, include_long_term=True)
        assert recorded == [_history.StatisticsShortTerm, _history.Statistics]


class TestRewriteHourly:
    """``async_rewrite_hourly``: the hour's long-term mean from the 12 short-term
    rows read back, written once (TASK-0007a, ADR-011 Amendment 2026-10-16)."""

    X = "sensor.effy_x"
    Y = "sensor.effy_y"
    HOUR = _ts(11, 0)

    def _world(self) -> _World:
        world = _World()
        world.power_means[self.X] = {_ts(11, 5 * i): float(i) for i in range(12)}
        world.power_means[self.Y] = {_ts(11, 5 * i): 10.0 for i in range(12)}
        return world

    async def test_writes_the_mean_of_the_twelve_slots_for_every_statistic(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._world()
        _install(monkeypatch, world)
        count = await _history.async_rewrite_hourly(
            object(), {self.X: "kW", self.Y: "W"}, self.HOUR
        )
        assert count == 2
        assert len(world.write_calls) == 1
        long_term, short_term, series = world.write_calls[0]
        assert long_term is True and short_term is False  # hourly only
        assert [v for _s, v in series[self.X]] == [float(i) for i in range(12)]
        assert len(series[self.Y]) == 12

    async def test_reads_exactly_the_hour(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = self._world()
        _install(monkeypatch, world)
        await _history.async_rewrite_hourly(object(), {self.X: "kW"}, self.HOUR)
        assert world.stats_calls == [(_ts(11, 0), _ts(12, 0))]

    async def test_a_statistic_without_rows_is_skipped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._world()
        _install(monkeypatch, world)
        count = await _history.async_rewrite_hourly(
            object(), {self.X: "kW", "sensor.effy_none": "kW"}, self.HOUR
        )
        assert count == 1
        assert set(world.write_calls[0][2]) == {self.X}

    async def test_nothing_is_written_when_there_is_nothing_to_rewrite(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._world()
        _install(monkeypatch, world)
        assert await _history.async_rewrite_hourly(object(), {}, self.HOUR) == 0
        assert (
            await _history.async_rewrite_hourly(object(), {"sensor.effy_none": "kW"}, self.HOUR)
            == 0
        )
        assert world.write_calls == []


# ---------------------------------------------------------------------------
# AUDIT-0002 — coverage gaps found by the audit (no behaviour change)
# ---------------------------------------------------------------------------


class TestAuditCoverageGaps:
    async def test_gap_interpolation_of_power_inputs_over_the_extended_range(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """effy_*_smoothed (ADR-012/013 gap smoothing) next to a jumpy counter:
        the jump extends the range back over slots with missing recorder
        rows; the interpolated values must equal a full recalc's."""
        c = "sensor.c_in"
        world = _energy_world(**{SENSOR: _screenshot_readings()})
        world.units[c] = "W"
        world.state_classes[c] = _SensorStateClass.MEASUREMENT
        missing = {_ts(9, 45), _ts(10, 20), _ts(10, 25)}  # a 1-slot and a 2-slot gap
        slot = _ts(9, 0)
        while slot < _ts(13, 30):
            if slot not in missing:
                # a ramp, so interpolated values differ from both neighbours
                world.power_means.setdefault(c, {})[slot] = 50.0 + (slot.minute // 5) * 3
            slot += timedelta(minutes=5)
        _install(monkeypatch, world)
        options = _options([SENSOR, c])

        timer = await _run_timer_cycles(world, options, _ts(10, 0, 5), _ts(13, 5, 5))
        full = await _run_full_recalc(world, options, _ts(13, 5, 5))

        assert _equivalent(timer, full, _ts(10, 0), _ts(13, 5))
        smoothed = timer[_history._effy_smoothed_entity_id(c)]
        assert {_ts(10, 20), _ts(10, 25)} <= smoothed.keys()  # gap filled on the timer path
        assert smoothed[_ts(10, 20)] != smoothed[_ts(10, 15)]

    async def test_shared_cache_keeps_recorder_anchor_queries_at_the_pre_change_counts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ADR-015 with the extended (second) fetch and the catch-up first
        fetch: an offline recovery arriving at 10:50, cycles 10:45-11:05.
        Recorder anchor queries per cycle; [0, 0, 1, 1, 1] is what the code
        before the ADR-014 Amendment (commit 3ad37b5) produced for this
        exact scenario."""
        readings = [(_ts(8, 0), "5.00"), (_ts(8, 30), "unavailable"), (_ts(10, 50), "5.05")]
        world = _energy_world(**{SENSOR: readings})
        _install(monkeypatch, world)

        await _run_timer_cycles(world, _options([SENSOR]), _ts(10, 45, 5), _ts(11, 5, 5))

        assert [c.anchor_queries for c in world.cycles] == [0, 0, 1, 1, 1]

    async def test_timer_path_writes_short_term_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ADR-011 Decision 2, on idle and on jump cycles alike."""
        world = _energy_world(**{SENSOR: _screenshot_readings()})
        _install(monkeypatch, world)
        options = _options([SENSOR])

        await _run_timer_cycles(world, options, _ts(10, 0, 5), _ts(13, 5, 5))
        assert all(c.write_flags for c in world.cycles)  # every cycle wrote something
        assert [f for c in world.cycles for f in c.write_flags if f] == []  # never long-term

        world.write_flags.clear()
        await _run_full_recalc(world, options, _ts(13, 5, 5))
        assert world.write_flags and all(world.write_flags)  # control: full recalc does

    async def test_live_push_on_a_jump_cycle_comes_from_the_newest_slot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ADR-016 with an extended range: last_values must be the *newest*
        slot's value, not that of the extended start."""
        world = _energy_world(**{SENSOR: _screenshot_readings()})
        _install(monkeypatch, world)
        power_id = _history._effy_power_entity_id(SENSOR)
        effective_id = _history._effy_entity_id(SENSOR)

        timer = await _run_timer_cycles(world, _options([SENSOR]), _ts(12, 15, 5), _ts(12, 15, 5))

        cycle = world.cycles[0]  # the 12:14 tick just arrived: the range is extended
        assert cycle.earliest is not None
        assert cycle.earliest < _ts(12, 15, 5) - _history.RECENT_RECALC_WINDOW
        power = timer[power_id]
        newest = power[max(power)]
        assert newest > 0
        assert newest != power[cycle.earliest]  # distinguishes "newest" from "extended start"
        assert cycle.last_values[power_id] == (cycle.last_values[power_id][0], "kW")
        assert cycle.last_values[power_id][0] == pytest.approx(newest)
        effective = timer[effective_id]  # single input, no output: all loss, i.e. 0
        assert cycle.last_values[effective_id] == (cycle.last_values[effective_id][0], "kW")
        assert cycle.last_values[effective_id][0] == pytest.approx(effective[max(effective)])
        # the single input is a PV input: the PV combined series (TASK-0045a) is touched too,
        # in W, and is that input's effective value (single input, no output: 0)
        pv_sum_id = _const.PV_SUM_ENTITY_ID
        pv_share_id = _const.PV_SHARE_ENTITY_ID  # TASK-0046: one more series of an entry with PV
        assert cycle.touched == {power_id, effective_id, pv_sum_id, pv_share_id}
        pv_sum_value, pv_sum_unit = cycle.last_values[pv_sum_id]
        assert pv_sum_value == pytest.approx(0.0)
        assert pv_sum_unit == "W"
        # nothing fed an output (all loss): the share is 0 %, a value and not a gap
        assert cycle.last_values[pv_share_id] == (0.0, "%")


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


class TestProbeLastSlotReady:
    """``async_probe_last_slot_ready`` is False only while a power-family sensor
    is demonstrably still being compiled: the slot before the last completed one
    has a ``mean`` and the last completed one has none."""

    NOW = _ts(10, 0, 10)  # the recorder event of the 10:00 boundary
    PREV = _ts(9, 50)
    LAST = _ts(9, 55)

    async def _probe(
        self, monkeypatch: pytest.MonkeyPatch, world: _World, inputs: list[str], outputs: list[str]
    ) -> bool:
        _install(monkeypatch, world)
        return bool(
            await _history.async_probe_last_slot_ready(
                object(), _options(inputs, outputs), self.NOW
            )
        )

    async def test_pending_when_the_previous_slot_has_a_value_and_the_last_has_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _power_world(**{"sensor.pv": {self.PREV: 100.0}})
        assert await self._probe(monkeypatch, world, ["sensor.pv"], []) is False

    async def test_ready_when_both_slots_have_a_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _power_world(**{"sensor.pv": {self.PREV: 100.0, self.LAST: 120.0}})
        assert await self._probe(monkeypatch, world, ["sensor.pv"], []) is True

    async def test_a_sensor_with_no_data_never_delays_the_job(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _power_world(**{"sensor.pv": {}})
        assert await self._probe(monkeypatch, world, ["sensor.pv"], []) is True

    async def test_one_pending_sensor_among_ready_ones_is_enough(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _power_world(
            **{
                "sensor.pv_a": {self.PREV: 1.0, self.LAST: 2.0},
                "sensor.grid_export": {self.PREV: 3.0},  # an output counts too
            }
        )
        assert (
            await self._probe(monkeypatch, world, ["sensor.pv_a"], ["sensor.grid_export"]) is False
        )

    async def test_energy_family_sensors_are_not_probed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Energy-family values come from raw states, not from the compiled slot.
        world = _energy_world(**{"sensor.bms_kwh": [(_ts(9, 0), "1.00")]})
        assert await self._probe(monkeypatch, world, ["sensor.bms_kwh"], []) is True
        assert world.stats_calls == []  # nothing was read from the recorder

    async def test_reads_only_the_two_slots_before_now(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _power_world(**{"sensor.pv": {self.PREV: 1.0, self.LAST: 2.0}})
        await self._probe(monkeypatch, world, ["sensor.pv"], [])
        assert world.stats_calls == [(self.PREV, self.NOW.replace(second=0))]


# ---------------------------------------------------------------------------
# TASK-0008 / ADR-019: the two input lists are one mixed pool for the waterfall
# ---------------------------------------------------------------------------


class TestSplitInputsAreOnePool:
    """The same sources, split into PV and BMS inputs in any way and in any order
    within a list, give results identical to the unsplit list."""

    A, B, C = "sensor.a_in", "sensor.b_out", "sensor.c_in"

    def _world(self) -> _World:
        world = _energy_world(
            **{
                self.A: _screenshot_readings(),
                self.B: [(_ts(7, 0), "1.00"), (_ts(9, 40), "1.01")]
                + [
                    (_ts(10, 0) + timedelta(minutes=8 * i), f"{1.01 + 0.01 * (i + 1):.2f}")
                    for i in range(22)
                ],
            }
        )
        world.units[self.C] = "W"
        world.state_classes[self.C] = _SensorStateClass.MEASUREMENT
        slot = _ts(9, 0)
        while slot < _ts(13, 30):
            world.power_means[self.C] = {**world.power_means.get(self.C, {}), slot: 90.0}
            slot += timedelta(minutes=5)
        return world

    # The unit factor that turns an input's effective series into W: the energy-family A is
    # written in kW, the power-family C in W (ADR-008).
    _TO_W = {A: 1000.0, C: 1.0}

    @staticmethod
    def _without_pv_sum(
        result: dict[str, dict[datetime, float]],
    ) -> dict[str, dict[datetime, float]]:
        """Every series but the PV combined series and the PV share: the split changes which
        inputs are PV, and so by definition (ADR-027 decision 1, amendment 2026-11-09) what
        those two add up and relate."""
        return {
            eid: slots
            for eid, slots in result.items()
            if eid not in (_const.PV_SUM_ENTITY_ID, _const.PV_SHARE_ENTITY_ID)
        }

    def _assert_pv_share_is_the_pv_part_of_the_inputs(
        self, result: dict[str, dict[datetime, float]], pv: list[str], label: str
    ) -> None:
        """The PV share (TASK-0046) is, per slot, 100 x the effective PV over all effective
        inputs (A and C, whatever their roles), and it exists only with a PV input."""
        if not pv:
            assert _const.PV_SHARE_ENTITY_ID not in result, label
            return
        inputs = {eid: result[_history._effy_entity_id(eid)] for eid in (self.A, self.C)}
        slots = {slot for series in inputs.values() for slot in series}
        expected = {}
        for slot in slots:
            watts = {eid: self._TO_W[eid] * s[slot] for eid, s in inputs.items() if slot in s}
            total = sum(watts.values())
            expected[slot] = 100 * sum(watts[e] for e in pv if e in watts) / total if total else 0.0
        assert result[_const.PV_SHARE_ENTITY_ID].keys() == expected.keys(), label
        assert result[_const.PV_SHARE_ENTITY_ID] == pytest.approx(expected), label

    def _assert_pv_sum_adds_the_pv_inputs(
        self, result: dict[str, dict[datetime, float]], pv: list[str], label: str
    ) -> None:
        """The PV combined series is the effective values of exactly the PV inputs, in W; it
        has a row in every slot in which one of them has one, and no series without PV."""
        if not pv:
            assert _const.PV_SUM_ENTITY_ID not in result, label
            return
        effective = {eid: result[_history._effy_entity_id(eid)] for eid in pv}
        slots = {slot for series in effective.values() for slot in series}
        expected = {
            slot: sum(
                self._TO_W[eid] * series[slot]
                for eid, series in effective.items()
                if slot in series
            )
            for slot in slots
        }
        assert result[_const.PV_SUM_ENTITY_ID].keys() == expected.keys(), label
        assert result[_const.PV_SUM_ENTITY_ID] == pytest.approx(expected), label

    async def test_full_recalculation_is_identical_for_every_split(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        a, b, c = self.A, self.B, self.C
        world = self._world()
        _install(monkeypatch, world)
        unsplit = await _run_full_recalc(world, _options([a, c], [b]), _ts(13, 5, 5))
        assert len(unsplit) >= 3
        self._assert_pv_sum_adds_the_pv_inputs(unsplit, [a, c], "unsplit")
        self._assert_pv_share_is_the_pv_part_of_the_inputs(unsplit, [a, c], "unsplit")
        splits = {
            "pv a / bms c": (_options([a], [b], bms=[c]), [a]),
            "pv c / bms a": (_options([c], [b], bms=[a]), [c]),
            "all bms": (_options([], [b], bms=[a, c]), []),
            "all bms, reversed": (_options([], [b], bms=[c, a]), []),
            "pv reversed": (_options([c, a], [b]), [c, a]),
        }
        for label, (options, pv) in splits.items():
            result = await _run_full_recalc(world, options, _ts(13, 5, 5))
            # everything the roles must not change is still exactly identical
            assert self._without_pv_sum(result) == self._without_pv_sum(unsplit), label
            self._assert_pv_sum_adds_the_pv_inputs(result, pv, label)
            self._assert_pv_share_is_the_pv_part_of_the_inputs(result, pv, label)

    async def test_slot_timer_path_is_identical_for_a_split(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        a, b, c = self.A, self.B, self.C
        world = self._world()
        _install(monkeypatch, world)
        unsplit = await _run_timer_cycles(
            world, _options([a, c], [b]), _ts(10, 0, 5), _ts(13, 5, 5)
        )
        split = await _run_timer_cycles(
            world, _options([a], [b], bms=[c]), _ts(10, 0, 5), _ts(13, 5, 5)
        )
        assert self._without_pv_sum(split) == self._without_pv_sum(unsplit)
        self._assert_pv_sum_adds_the_pv_inputs(unsplit, [a, c], "unsplit")
        self._assert_pv_sum_adds_the_pv_inputs(split, [a], "split")
        self._assert_pv_share_is_the_pv_part_of_the_inputs(unsplit, [a, c], "unsplit")
        self._assert_pv_share_is_the_pv_part_of_the_inputs(split, [a], "split")

    async def test_the_probe_sees_a_bms_only_power_sensor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _power_world(**{"sensor.bms_power": {_ts(9, 50): 100.0}})
        _install(monkeypatch, world)
        ready = await _history.async_probe_last_slot_ready(
            object(), _options([], bms=["sensor.bms_power"]), _ts(10, 0, 10)
        )
        assert ready is False  # the BMS list is part of the probed pool
