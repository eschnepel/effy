"""Moved from ``test_pv_delta_sensors.py``."""

from __future__ import annotations
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from tests.harness.delta_integrals import BERLIN, NOW, _di
from tests.harness.standby_sensor import _sensor

__all__ = [
    "SOURCE",
    "_Base",
    "_DeltaCoordinator",
    "_Entry",
    "_TRANSLATIONS",
    "_hass",
    "_input",
    "_last",
    "_sensor_for",
    "_today",
    "_total",
]

SOURCE = "sensor.pv_south"
_TRANSLATIONS = Path(__file__).resolve().parents[2] / "custom_components" / "effy" / "translations"


@dataclass(frozen=True)
class _Base:
    state: float
    last_reset: datetime | None
    total: float = 0.0


class _Entry:
    entry_id = "entry1"


class _DeltaCoordinator:
    """The part of the coordinator the sensor uses, around the real ``DeltaIntegrals``."""

    pv_input_ids = [SOURCE]

    def __init__(self) -> None:
        self.integrals = _di.DeltaIntegrals()
        self.restore_calls: list[dict[str, Any]] = []
        self.subscribers: dict[str, Callable[[Any], None]] = {}
        self.unsubscribed: list[str] = []
        self.published: list[Any] = []

    def restore_delta_integral(
        self,
        entity_id: str,
        kind: str,
        source: str | None,
        unit: str,
        value: float | None,
        last_reset: datetime | None,
    ) -> Any:
        self.restore_calls.append(
            {
                "entity_id": entity_id,
                "kind": kind,
                "source": source,
                "unit": unit,
                "value": value,
                "last_reset": last_reset,
            }
        )
        return self.integrals.restore(
            entity_id=entity_id,
            kind=kind,
            source=source,
            unit=unit,
            value=value,
            last_reset=last_reset,
            now=NOW,
            tz=BERLIN,
        )

    def subscribe_delta_integral(
        self, entity_id: str, cb: Callable[[Any], None]
    ) -> Callable[[], None]:
        self.subscribers[entity_id] = cb

        def unsubscribe() -> None:
            self.unsubscribed.append(entity_id)

        return unsubscribe

    def register_published(self, descriptor: dict[str, Any]) -> Callable[[], None]:
        self.published.append(descriptor)
        return lambda: None

    def push(self, entity_id: str, integral: Any) -> None:
        self.subscribers[entity_id](integral)


def _hass(states: dict[str, Any] | None = None) -> Any:
    states = states or {}
    return SimpleNamespace(states=SimpleNamespace(get=states.get))


def _sensor_for(
    kind: str = "today",
    source: str | None = SOURCE,
    states: dict[str, Any] | None = None,
    coordinator: _DeltaCoordinator | None = None,
) -> Any:
    return _sensor.EffyPvDeltaIntegralSensor(
        _hass(states), _Entry(), coordinator or _DeltaCoordinator(), kind, source
    )


def _input() -> Any:
    return _sensor_for("today", SOURCE)


def _today() -> Any:
    return _sensor_for("today", None)


def _total() -> Any:
    return _sensor_for("total", None)


def _last(state: str, **attributes: Any) -> Any:
    return SimpleNamespace(state=state, attributes=attributes)
