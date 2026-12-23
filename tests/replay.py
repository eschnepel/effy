"""Replay a debug export offline (TASK-0037, ADR-025 Amendment 2026-11-03).

An export (``custom_components/effy/debug_export.py``) holds Effy's configuration, the
instant the history recalculation took for "now", and everything it read. This runs the
REAL ``async_recalculate_history`` and the REAL writer over it, with no recorder world:
the cache is rebuilt from the file over a storage that raises on every read, so a read the
file does not contain fails (``UnrecordedRead``) instead of being answered from somewhere.

Used by ``tests/test_debug_export.py``; whoever has an export file can use it the same way:

    document = debug_export.loads(Path("effy-export-....json").read_bytes())
    replayed = await replay(document, monkeypatch)
    assert_same(replayed)
"""

from __future__ import annotations

import importlib.util
import itertools
import math
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.support import RaisingStorage
from tests.test_history_recent_equivalence import _MODULES, _FrozenDatetime, _history
from tests.test_history_write_only_changed import REAL_WRITE, StoredRecorder, _install_ha_api

_BASE = Path(__file__).resolve().parent.parent / "custom_components" / "effy"
_SLOT = timedelta(minutes=5)
STANDBY_STATISTIC_ID = "sensor.effy_standby_power"


def estimate_soc_states(
    rows: list[dict[str, Any]],
) -> tuple[str | None, list[list[str]]]:
    """Raw states of a state-of-charge sensor, estimated from its 5-minute ``mean`` rows.

    Only for a fixture that was exported before Effy read the raw SoC states (the cache then
    holds the means and nothing else). The state of charge is taken to run straight between
    the middles of the slots and the sensor to show it rounded to a whole point, so a step
    comes where the line crosses a half point; before the first middle and after the last one
    of a run of slots it holds. A slot with no mean ends the run (``unavailable``).

    Returns the state at the first row's start and the changes after it, ``[time, state]``.
    A fixture exported by an Effy that reads the raw states needs none of this.
    """
    runs: list[list[tuple[datetime, float]]] = []
    ended: list[bool] = []  # whether something (a slot without a mean, a gap) ended the run
    current: list[tuple[datetime, float]] | None = None
    expected_start: datetime | None = None
    for row in rows:
        start = datetime.fromisoformat(row["start"])
        mean = row.get("mean")
        if mean is None or (current is not None and start != expected_start):
            if current is not None:
                ended[-1] = True
            current = None
        if mean is None:
            continue
        if current is None:
            current = []
            runs.append(current)
            ended.append(False)
        current.append((start, float(mean)))
        expected_start = start + _SLOT

    def state_of(value: float) -> int:
        return math.floor(value + 0.5)

    base: str | None = None
    events: list[list[str]] = []
    first_row = datetime.fromisoformat(rows[0]["start"]) if rows else None
    for run, is_ended in zip(runs, ended, strict=True):
        level = state_of(run[0][1])
        if base is None and not events and run[0][0] == first_row:
            base = str(level)
        else:
            events.append([run[0][0].isoformat(), str(level)])
        for (start_a, mean_a), (_start_b, mean_b) in itertools.pairwise(run):
            target = state_of(mean_b)
            direction = 1 if target > level else -1
            while level != target:
                border = level + 0.5 * direction
                fraction = (border - mean_a) / (mean_b - mean_a)
                level += direction
                events.append([(start_a + _SLOT * (0.5 + fraction)).isoformat(), str(level)])
        if is_ended:
            events.append([(run[-1][0] + _SLOT).isoformat(), "unavailable"])
    return base, events


def with_estimated_soc_states(document: dict[str, Any]) -> dict[str, Any]:
    """``document`` with the raw states of the SoC sensor estimated from its means, if its
    cache holds none (an export from before the raw SoC states were read)."""
    soc = document["config"].get("soc_sensor")
    cache = document["cache"]
    if not soc or soc in cache["raw"] or soc not in cache["stats"]:
        return document
    base, events = estimate_soc_states(cache["stats"][soc]["rows"])
    raw = dict(cache["raw"])
    raw[soc] = {
        "lo": min(
            (held["lo"] for held in cache["raw"].values()), default=cache["stats"][soc]["lo"]
        ),
        # the means do not end the states: a read past the last mean sees no change
        "obtained": document["inputs"]["ran_at"],
        "base": [base] if base is not None else [],
        "events": events,
    }
    return {**document, "cache": {**cache, "raw": raw}}


def with_bridged_raw_reads(document: dict[str, Any]) -> dict[str, Any]:
    """``document`` with every raw-state read extended by ``OUTAGE_BRIDGE``: an export from
    before the battery machine read that far past its last slot holds nothing there, which
    a read sees as no change."""
    bridge = _history.OUTAGE_BRIDGE
    cache = document["cache"]
    raw = {
        entity: {
            **held,
            "obtained": (datetime.fromisoformat(held["obtained"]) + bridge).isoformat(),
        }
        for entity, held in cache["raw"].items()
    }
    return {**document, "cache": {**cache, "raw": raw}}


def with_installed_capacity(document: dict[str, Any]) -> dict[str, Any]:
    """``document`` with the BMS's installed-capacity history where the battery machine reads
    it (TASK-0051, ADR-023 decision 15).

    An export from before the span method was removed holds that history under its own
    ``cache["capacity"]`` key, which the cache no longer loads, and names the sensor
    ``capacity_entity`` in the configuration. The entry has the shape of a raw one, so it is
    moved under ``raw`` and the configuration gets ``installed_capacity_sensor``. A document
    without one is returned as it is.
    """
    cache, config = document["cache"], document["config"]
    held = cache.get("capacity") or {}
    entity = config.get("installed_capacity_sensor") or config.get("capacity_entity")
    if not entity or entity not in held:
        return document
    return {
        **document,
        "config": {**config, "installed_capacity_sensor": entity},
        "cache": {**cache, "raw": {**cache["raw"], entity: held[entity]}},
    }


def _load_pure(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"effy_replay_{name}", _BASE / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


debug_export = _load_pure("debug_export")

Key = tuple[str, str, datetime]


@dataclass
class Replayed:
    result: tuple[
        int,
        datetime | None,
        set[str],
        dict[str, tuple[float, str]],
        dict[str, tuple[float, str]] | None,
    ]
    recorder: StoredRecorder
    expected: dict[Key, dict[str, float]]
    actual: dict[Key, dict[str, float]]
    recorded_result: dict[str, Any]


def written_rows(document: dict[str, Any]) -> dict[Key, dict[str, float]]:
    """The rows the recorded run scheduled, keyed like the stored recorder's rows."""
    rows: dict[Key, dict[str, float]] = {}
    for imported in document["written"]:
        for row in imported["rows"]:
            key = (
                imported["table"],
                imported["statistic_id"],
                datetime.fromisoformat(row["start"]),
            )
            rows[key] = {"mean": row["mean"], "state": row["state"]}
    return rows


async def replay(
    document: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    noise: Mapping[str, Any] | None = None,
) -> Replayed:
    """Run the history recalculation again from ``document`` alone. ``noise`` is the noise
    levels per PV input the run is given (ADR-030 decision 8; they count only if the
    configuration has the switch on)."""
    inputs = document["inputs"]
    ran_at = datetime.fromisoformat(inputs["ran_at"])
    _FrozenDatetime.frozen = ran_at
    recorder = StoredRecorder()
    _install_ha_api(monkeypatch, recorder)
    monkeypatch.setattr(_history, "get_recorder", lambda _hass: recorder)
    monkeypatch.setattr(_history, "_write_recorder_statistics", REAL_WRITE)
    monkeypatch.setattr(_history, "datetime", _FrozenDatetime)
    cache = _history.Cache.from_snapshot(
        document["cache"],
        RaisingStorage(),
        clock=lambda: ran_at,
        settle=_history.RECORDER_SETTLE,
    )
    readings = {
        entity: (datetime.fromisoformat(ts), state)
        for entity, (ts, state) in inputs["energy_reading_cache"].items()
    }
    result = await _history.async_recalculate_history(
        object(), document["config"], energy_reading_cache=readings, storage=cache, noise=noise
    )
    actual = {
        key: {"mean": row["mean"], "state": row["state"]} for key, row in recorder.rows.items()
    }
    return Replayed(
        result=result,
        recorder=recorder,
        expected=written_rows(document),
        actual=actual,
        recorded_result=document["result"],
    )


def assert_same(replayed: Replayed, *, require_rows: bool = True) -> None:
    """The same keys exactly and the values within ADR-022's tolerance; the same result.

    A run that changed nothing wrote nothing: ``require_rows=False`` accepts that."""
    assert set(replayed.actual) == set(replayed.expected)
    if require_rows:
        assert replayed.expected, "the recorded run wrote something"
    for key, row in replayed.expected.items():
        assert replayed.actual[key]["mean"] == pytest.approx(row["mean"], rel=1e-9, abs=1e-9), key
        assert replayed.actual[key]["state"] == pytest.approx(row["state"], rel=1e-9, abs=1e-9), key
    written, earliest, _touched, _last, _deltas = replayed.result
    assert written == replayed.recorded_result["rows_written"]
    recorded_from = replayed.recorded_result["recalculated_from"]
    assert (earliest.isoformat() if earliest is not None else None) == recorded_from


def rebuild_time(document: dict[str, Any]) -> datetime:
    """The "now" of the rebuilds: the coordinator takes it after the recalculation, which can
    cross a slot boundary after ``ran_at``; the export's ``written_at`` is the nearest record."""
    written_at = document.get("meta", {}).get("written_at")
    return datetime.fromisoformat(written_at or document["inputs"]["ran_at"])


async def replay_rebuild_inputs(
    document: dict[str, Any], cache: Any, now: datetime
) -> tuple[dict[str, Any] | None, float | None]:
    """The noise levels and the standby estimate the rebuilds were given, ``(noise, reference)``.

    An export records them in ``inputs`` (``noise_levels``, ``standby_reference``). One from
    before that holds neither, and with the switch on its rebuilds depend on both: the levels
    are then learned again from the cache, as the button did before its run (the learning's
    reads are in the cache), and the estimate is taken to be the last value of Effy's own
    standby statistic, the one it held. With the switch off such an export is replayed as it
    always was: no levels, no estimate."""
    inputs = document["inputs"]
    recorded, reference = inputs.get("noise_levels"), inputs.get("standby_reference")
    if recorded is not None:
        learned = _MODULES["calculation"].noise_learned_from_data(recorded)
        return dict(learned.levels), reference
    config = document["config"]
    if not _history.pv_noise_deduction_on(config):
        return None, reference
    if reference is None:
        rows = document["cache"]["stats"].get(STANDBY_STATISTIC_ID, {}).get("rows", [])
        reference = rows[-1]["mean"] if rows else None
    learned_levels, _complete = await _history.async_learn_noise_levels(
        object(), config, now, storage=cache, reference=reference
    )
    return {k: v for k, v in learned_levels.items() if v is not None}, reference


async def replay_rebuilds(
    document: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> dict[str, dict[str, Any]]:
    """Run the standby, efficiency and battery rebuilds again from ``document`` alone.

    The order and the conditions are the coordinator's (``async_recalculate_history_and_report``):
    standby first, each only if the configuration enables it. The cache is the file's, over a
    storage that raises on any read it does not hold. Returns what ``rebuild_summary`` says of
    each, the shape of ``document["result"]["rebuilds"]``.
    """
    ran_at = rebuild_time(document)
    document = with_bridged_raw_reads(with_installed_capacity(with_estimated_soc_states(document)))
    recorder = StoredRecorder()
    _install_ha_api(monkeypatch, recorder)
    monkeypatch.setattr(_history, "get_recorder", lambda _hass: recorder)
    cache = _history.Cache.from_snapshot(
        document["cache"],
        RaisingStorage(),
        clock=lambda: ran_at,
        settle=_history.RECORDER_SETTLE,
    )
    config = document["config"]
    summary = _history.run_feed.__globals__["rebuild_summary"]  # in the machines' own module
    noise, reference = await replay_rebuild_inputs(document, cache, ran_at)
    # what the coordinator hands the efficiency rebuild: the estimate the standby rebuild keeps,
    # its own or, when its replay counted nothing, the one held before
    standby_estimate = reference
    rebuilt: dict[str, dict[str, Any]] = {}
    if _history.bms_input_ids(config):
        standby = await _history.async_rebuild_standby(
            object(), config, ran_at, storage=cache, reference=reference, noise=noise
        )
        rebuilt["standby"] = summary(standby)
        if standby.estimate is not None:
            standby_estimate = standby.estimate
    resolution: dict[str, float] = {}
    if _history.efficiency_enabled(config):
        efficiency = await _history.async_rebuild_efficiency(
            object(), config, ran_at, storage=cache, noise=noise, standby_estimate=standby_estimate
        )
        rebuilt["efficiency"] = summary(efficiency)
        resolution = dict(efficiency.resolution)  # what the coordinator hands the battery rebuild
    if _history.battery_enabled(config):
        rebuilt["battery"] = summary(
            await _history.async_rebuild_battery(
                object(), config, ran_at, storage=cache, resolution=resolution
            )
        )
    return rebuilt


async def replay_battery(
    document: dict[str, Any], monkeypatch: pytest.MonkeyPatch, *, installed: bool = True
) -> Any:
    """Run the efficiency and then the battery rebuild again from ``document`` alone, and
    return the rebuilt ``BatteryState`` (TASK-0051).

    The battery rebuild gets the counters' resolution that the efficiency rebuild learned, as
    the coordinator hands it. ``installed=False`` leaves the BMS's installed-capacity history
    out (see ``with_installed_capacity``): nothing is then adjusted for a stack change.
    """
    ran_at = rebuild_time(document)
    document = with_estimated_soc_states(document)
    if installed:
        document = with_installed_capacity(document)
    document = with_bridged_raw_reads(document)
    recorder = StoredRecorder()
    _install_ha_api(monkeypatch, recorder)
    monkeypatch.setattr(_history, "get_recorder", lambda _hass: recorder)
    cache = _history.Cache.from_snapshot(
        document["cache"],
        RaisingStorage(),
        clock=lambda: ran_at,
        settle=_history.RECORDER_SETTLE,
    )
    config = document["config"]
    efficiency = await _history.async_rebuild_efficiency(object(), config, ran_at, storage=cache)
    return await _history.async_rebuild_battery(
        object(), config, ran_at, storage=cache, resolution=dict(efficiency.resolution)
    )
