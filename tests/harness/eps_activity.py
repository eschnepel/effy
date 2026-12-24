"""Moved from ``test_eps_activity.py``."""

from __future__ import annotations
from datetime import datetime, timedelta
from typing import Any
import pytest
from tests.harness.history_recent_equivalence import (
    _history,
    _install,
    _World,
)

__all__ = ["CHARGING", "DISCHARGING", "SLOT", "_calc", "_rig", "classify_slot", "significant_flow"]

SLOT = timedelta(minutes=5)
_calc = _history.run_feed.__globals__  # the private calculation module history.py loaded
classify_slot, significant_flow = _calc["classify_slot"], _calc["_significant_flow"]
CHARGING, DISCHARGING = _calc["EFF_KIND_CHARGE"], _calc["EFF_KIND_DISCHARGE"]


def _rig(monkeypatch: pytest.MonkeyPatch, world: _World) -> None:
    """The faked recorder, serving a power-family *source* from ``power_means`` and every
    statistic Effy wrote (and the standby) from ``store``."""
    _install(monkeypatch, world)

    def fetch(
        _hass: Any, eids: list[str], start: datetime, end: datetime
    ) -> dict[str, list[dict[str, Any]]]:
        world.stats_calls.append((start, end))
        served: dict[str, list[dict[str, Any]]] = {}
        for eid in eids:
            source = world.power_means.get(eid)
            rows = source if source is not None else world.store.get(eid, {})
            served[eid] = [
                {"start": s, "mean": v}
                for s, v in sorted(rows.items())
                if start <= s and s + SLOT <= end
            ]
        return served

    monkeypatch.setattr(_history, "_fetch_statistics", fetch)
