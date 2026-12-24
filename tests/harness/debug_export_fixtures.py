"""Moved from ``test_debug_export_fixtures.py``."""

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
    with_rebuilds,
)
from tests.replay import (
    assert_same,
    debug_export,
    replay,
    replay_rebuilds,
)

__all__ = ["check_fixture"]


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
