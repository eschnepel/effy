"""Replay every stored debug-export fixture with the real code (TASK-0037), after shady's
``test_csv_regression_fixtures.py``.

Every ``*.json.gz`` in ``tests/fixtures/debug_export/curated`` (real exports, anonymized by
``utils/import_debug_export.py``) and ``synthetic`` (made by the developers, to test the test
system) becomes one test case; no code change per fixture. Zero fixtures is zero cases.

A case replays what the fixture holds with nothing else to read: the history recalculation
(the rows it wrote and its result) and the standby, efficiency and battery rebuilds, and
compares each with what the fixture stored.

**The optional ``meta.fixture.expected``** is ``PASS`` (the default) or ``FAIL``: a fixture
that must be rejected. The case then passes only if the replay disagrees with it.

**When a ``PASS`` fixture starts failing "correctly"** (the calculation changed on purpose),
the failing case leaves a copy with the regenerated rebuild results at
``_generated/<folder>/<same name>`` (gitignored); copy it over the stale fixture. Only the
rebuild results are regenerated; a difference in the history rows is reported and never
rewritten.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.fixture_support import (
    GENERATED_DIR,
    comparable_rebuilds,
    compare_values,
    dumps,
    expected_outcome,
    fixture_files,
    with_rebuilds,
)
from tests.replay import (
    assert_same,
    debug_export,
    rebuild_time,
    replay,
    replay_rebuilds,
    with_bridged_raw_reads,
    with_estimated_soc_states,
)
from tests.support import RaisingStorage
from tests.test_history_recent_equivalence import _history


async def evaluate_fixture(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, list[str], dict[str, Any], dict[str, Any]]:
    """Replay one fixture: ``(expected, problems, document, regenerated rebuilds)``."""
    document = debug_export.loads(path.read_bytes())
    expected = expected_outcome(document, str(path))
    problems: list[str] = []
    if not document["meta"].get("fixture", {}).get("anonymized"):
        # an anonymized fixture has no unchanged_rows to answer the writer's reads from
        replayed = await replay(document, monkeypatch)
        try:
            assert_same(replayed, require_rows=bool(replayed.expected))
        except AssertionError as err:
            problems.append(f"history recalculation: {err}")
    rebuilds = await replay_rebuilds(document, monkeypatch)
    stored_rebuilds, comparable = comparable_rebuilds(document["result"].get("rebuilds"), rebuilds)
    problems += [f"rebuilds{problem}" for problem in compare_values(stored_rebuilds, comparable)]
    return expected, problems, document, rebuilds


async def check_fixture(
    path: Path, monkeypatch: pytest.MonkeyPatch, generated_dir: Path = GENERATED_DIR
) -> None:
    """Pass or fail for one fixture, honouring its ``expected``."""
    expected, problems, document, rebuilds = await evaluate_fixture(path, monkeypatch)
    if expected == "FAIL":
        assert problems, f"{path.name}: marked FAIL, but the replay agrees with it"
        return
    if problems:
        target = generated_dir / path.parent.name / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(dumps(with_rebuilds(document, rebuilds)))
        pytest.fail(
            f"{path.name} no longer replays as stored (regenerated rebuilds at {target}):\n  "
            + "\n  ".join(problems[:20])
        )


@pytest.mark.parametrize("path", fixture_files(), ids=lambda p: f"{p.parent.name}/{p.name}")
@pytest.mark.asyncio
async def test_the_fixture_replays_as_stored(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    await check_fixture(path, monkeypatch)


# What the bands of the curated fixture come to: episodes, kWh in and the published efficiency
# (%). The battery was never below 10 %, so band 0-10 has none. A run over all of the data that
# bridges every outage finds one episode more in each of the bands 50-90, the descent of
# 2026-03-10 around 15:00: the slot at 13:55 has no statistics, a gap, and a gap ends every
# episode that is open.
_FIXTURE_BANDS = {
    "charge_smear_tick.json.gz": [
        (0, 0.0, None),
        (10, 1.45, 64.9),
        (8, 1.50, 84.8),
        (8, 1.58, 89.2),
        (8, 1.65, 89.7),
        (9, 1.81, 88.5),
        (9, 1.87, 89.4),
        (9, 1.74, 88.6),
        (8, 1.65, 86.7),
        (9, 0.93, 88.3),
    ],
    # Exported by an Effy that read the SoC raw states only up to the last slot; replayed with
    # the read extended by OUTAGE_BRIDGE (``with_bridged_raw_reads``).
    "history_20261204.json.gz": [
        (0, 0.0, None),
        (10, 1.72, 84.3),
        (9, 3.24, 88.4),
        (10, 4.09, 83.9),
        (17, 5.27, 83.9),
        (13, 6.86, 86.4),
        (17, 7.09, 91.5),
        (19, 9.15, 84.2),
        (19, 9.61, 63.4),
        (5, 0.77, 96.4),
    ],
    # Exported by an Effy that read the raw SoC states (the export of 2026-12-21, in the
    # December of the real system: the battery never went above 90 %).
    "history_20261221.json.gz": [
        (0, 0.0, None),
        (8, 0.54, 73.9),
        (10, 3.39, 82.9),
        (11, 4.46, 89.3),
        (12, 4.91, 79.7),
        (14, 7.20, 81.2),
        (18, 4.98, 72.9),
        (11, 2.76, 83.8),
        (4, 2.03, 40.0),
        (0, 0.0, None),
    ],
}


@pytest.mark.parametrize("path", fixture_files(), ids=lambda p: f"{p.parent.name}/{p.name}")
@pytest.mark.asyncio
async def test_the_battery_efficiency_per_band_of_the_fixture_is_what_the_episodes_come_to(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bands of the real battery from the raw states of the SoC (estimated from the SoC means
    when the export holds no raw states, see ``with_estimated_soc_states``) and of the counters.
    The pinned numbers are those of ten bands of 10 points, so the test runs with that geometry."""
    calculation = _history.battery_feed.__globals__
    monkeypatch.setitem(calculation, "EFFICIENCY_BAND_WIDTH", 10.0)
    monkeypatch.setitem(calculation, "EFFICIENCY_BAND_COUNT", 10)
    document = debug_export.loads(path.read_bytes())
    if not _history.battery_enabled(document["config"]):
        pytest.skip("no battery in this fixture")
    ran_at = rebuild_time(document)
    document = with_bridged_raw_reads(with_estimated_soc_states(document))
    cache = _history.Cache.from_snapshot(
        document["cache"], RaisingStorage(), clock=lambda: ran_at, settle=_history.RECORDER_SETTLE
    )
    state = await _history.async_rebuild_battery(
        object(), document["config"], ran_at, storage=cache
    )
    pinned = _FIXTURE_BANDS[path.name]  # a fixture added later needs its bands pinned here
    for index, (band, (episodes, kwh, percent)) in enumerate(zip(state.bands, pinned, strict=True)):
        assert band.episodes == episodes, index
        assert band.counted_kwh == pytest.approx(kwh, abs=0.05), index
        if percent is None:
            assert band.value is None, index
        else:
            assert band.value is not None and 100.0 * band.value == pytest.approx(
                percent, abs=0.5
            ), index
