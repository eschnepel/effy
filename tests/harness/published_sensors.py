"""Moved from ``test_published_sensors.py``."""

from __future__ import annotations
from collections.abc import Callable
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from tests.support import role_options
from tests.harness.standby_sensor import _sensor

__all__ = ["BMS", "OUT", "PV", "UTC", "_Coordinator", "_Entry", "_last", "_recalculated"]

UTC = timezone.utc
PV, BMS, OUT = "sensor.pv_south", "sensor.bms_discharge", "sensor.bms_charge"


class _Entry:
    entry_id = "entry1"

    def __init__(self, max_history_days: int | None = 28) -> None:
        self.options: dict[str, Any] = role_options(outputs=[OUT])
        if max_history_days is not None:
            self.options["max_history_days"] = max_history_days


class _Coordinator:
    """Keeps what the entities use: the registry, the channels, the two role lists."""

    pv_input_ids = [PV]
    bms_input_ids = [BMS]
    grid_import_id: str | None = None
    discharge_id: str | None = BMS
    charge_id: str | None = OUT
    grid_export_id: str | None = None
    eps_id: str | None = None
    additional_ids: list[str] = []
    household_import_id: str | None = None
    household_export_id: str | None = None
    household_ids: list[str] = []

    def __init__(self) -> None:
        self.recalculated_from: datetime | None = None
        self.registry: dict[str, dict[str, Any]] = {}
        self.updates: dict[str, Callable[..., None]] = {}
        self.closing: list[Callable[[datetime], None]] = []

    def subscribe(self, _entity_id: str, _cb: Callable[..., None]) -> Callable[[], None]:
        return lambda: None

    def subscribe_updates(self, entity_id: str, cb: Callable[..., None]) -> Callable[[], None]:
        self.updates[entity_id] = cb
        return lambda: None

    def subscribe_recalculated_from(self, cb: Callable[[datetime], None]) -> Callable[[], None]:
        self.closing.append(cb)
        return lambda: self.closing.remove(cb)

    def register_published(self, descriptor: dict[str, Any]) -> Callable[[], None]:
        stored = dict(descriptor)
        self.registry[stored["entity_id"]] = stored

        def unregister() -> None:
            if self.registry.get(stored["entity_id"]) is stored:
                del self.registry[stored["entity_id"]]

        return unregister

    def published_descriptors(self) -> list[dict[str, Any]]:
        return [dict(d) for d in self.registry.values()]

    def close(self, ts: datetime) -> None:
        for cb in list(self.closing):
            cb(ts)


def _last(state: str, attributes: dict[str, Any] | None = None, **kw: Any) -> Any:
    return SimpleNamespace(
        state=state,
        attributes=attributes or {},
        last_updated=kw.get("last_updated", datetime(2026, 10, 18, 8, 55, tzinfo=UTC)),
    )


def _recalculated(coordinator: _Coordinator | None = None, entry: _Entry | None = None) -> Any:
    return _sensor.EffyRecalculatedFromSensor(
        object(), entry or _Entry(), coordinator or _Coordinator()
    )
