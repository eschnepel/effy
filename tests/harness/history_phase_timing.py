"""Moved from ``test_history_phase_timing.py``."""

from __future__ import annotations
import logging
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
import pytest
from tests.harness.history_recent_equivalence import _reads
from tests.harness.history_recent_equivalence import (
    patch_get_recorder,
    _energy_world,
    _FakeRecorder,
    _FrozenDatetime,
    _history,
    _install,
    _options,
    _SensorStateClass,
    _ts,
    _World,
)

__all__ = [
    "DIST_S",
    "EPOCH_S",
    "JOB_S",
    "NOW",
    "OUT",
    "PARSE_S",
    "PV",
    "PW",
    "REAL_TRAPEZOID",
    "TRAP_S",
    "WRITE_S",
    "_Clock",
    "_figure",
    "_opts",
    "_readings",
    "_rig",
    "_timing_records",
    "_world",
]

PV = "sensor.pv"  # energy-family input
OUT = "sensor.out"  # energy-family output
PW = "sensor.pv_w"  # power-family input (W)

JOB_S = 2.0  # every recorder executor job
TRAP_S = 7.0  # every trapezoidal_slot_contributions call
DIST_S = 0.5  # every distribute_loss call
WRITE_S = 3.0  # every statistics write
PARSE_S = 0.5  # every _parse_energy_state call
EPOCH_S = 0.25  # every datetime -> epoch conversion

REAL_TRAPEZOID = _history.trapezoidal_slot_contributions
REAL_DISTRIBUTE = _history.distribute_loss
REAL_PARSE = _history._parse_energy_state
NOW = _ts(12, 0, day=10)


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _readings(first_value: float, step: float) -> list[tuple[datetime, str]]:
    start = _ts(10, 0, day=10)
    return [(start + timedelta(minutes=10 * i), f"{first_value + step * i:.2f}") for i in range(12)]


def _world() -> _World:
    """Two energy-family sensors and one power-family input with a 2-slot gap."""
    world = _energy_world(**{PV: _readings(100.0, 0.5), OUT: _readings(50.0, 0.3)})
    slot = timedelta(minutes=5)
    first = _ts(10, 0, day=10)
    world.power_means[PW] = {first + slot * i: 300.0 + 10 * i for i in range(22) if i not in (7, 8)}
    world.units[PW] = "W"
    world.state_classes[PW] = _SensorStateClass.MEASUREMENT
    return world


def _opts() -> dict[str, Any]:
    return _options([PV, PW], [OUT])


class _Counts:
    def __init__(self) -> None:
        self.distribute = 0
        self.parse = 0


def _rig(monkeypatch: pytest.MonkeyPatch, world: _World, clock: _Clock) -> _Counts:
    """Install the recorder world, then make every instrumented point cost time."""
    _install(monkeypatch, world)

    # TASK-0030 reads the stored rows with one recorder job per series. These tests
    # pin TASK-0010's figures (queries, fetch seconds) for the rest of the run, so
    # that step is switched off here; test_history_write_only_changed covers it,
    # including its place in the timing record.
    async def no_marks(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(_history, "_mark_unchanged", no_marks)
    counts = _Counts()

    class TimedRecorder(_FakeRecorder):
        async def async_add_executor_job(self, fn: Callable[..., Any], *args: Any) -> Any:
            clock.advance(JOB_S)
            return fn(*args)

    real_write = _history.writer._write_recorder_statistics

    async def timed_write(*args: Any, **kwargs: Any) -> int:
        clock.advance(WRITE_S)
        written: int = await real_write(*args, **kwargs)
        return written

    def timed_trapezoid(*args: Any, **kwargs: Any) -> Any:
        clock.advance(TRAP_S)
        return REAL_TRAPEZOID(*args, **kwargs)

    def timed_distribute(*args: Any, **kwargs: Any) -> Any:
        counts.distribute += 1
        clock.advance(DIST_S)
        return REAL_DISTRIBUTE(*args, **kwargs)

    def timed_parse(state: str) -> float | None:
        counts.parse += 1
        clock.advance(PARSE_S)
        parsed: float | None = REAL_PARSE(state)
        return parsed

    def timed_epoch(_self: datetime) -> float:
        clock.advance(EPOCH_S)
        return 0.0

    monkeypatch.setattr(_history.timings, "_clock", clock)
    patch_get_recorder(monkeypatch, lambda _hass: TimedRecorder())
    monkeypatch.setattr(_history.writer, "_write_recorder_statistics", timed_write)
    monkeypatch.setattr(_history, "trapezoidal_slot_contributions", timed_trapezoid)
    monkeypatch.setattr(_history, "distribute_loss", timed_distribute)
    for module in (_history, _history.timings, _reads):  # each looks the parser up
        monkeypatch.setattr(module, "_parse_energy_state", timed_parse)
    monkeypatch.setattr(_history.timings, "datetime", _FrozenDatetime)  # the parse probe
    monkeypatch.setattr(_FrozenDatetime, "timestamp", timed_epoch)
    return counts


def _timing_records(caplog: pytest.LogCaptureFixture, kind: str) -> list[logging.LogRecord]:
    marker = f"recalculation timing ({kind})"
    return [r for r in caplog.records if marker in r.getMessage()]


def _figure(message: str, label: str) -> float:
    match = re.search(rf"{re.escape(label)} (\d+(?:\.\d+)?)", message)
    assert match, f"{label!r} not in {message!r}"
    return float(match.group(1))
