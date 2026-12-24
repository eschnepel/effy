"""Moved from ``test_calculation.py``."""

from __future__ import annotations
from typing import TYPE_CHECKING
from tests.harness.loader import load

__all__ = ["SensorReading", "_calculation", "distribute_loss", "split_eps_readings"]

if TYPE_CHECKING:
    # Static-only import so mypy can resolve SensorReading as a real type.
    # Not executed at runtime — the actual module is loaded by file path
    # below (ADR-000 §6) to avoid importing homeassistant via __init__.py.
    from effy.calculation import SensorReading as SensorReading

_calculation = load("effy_calculation", "calculation")

if not TYPE_CHECKING:
    SensorReading = _calculation.SensorReading
distribute_loss = _calculation.distribute_loss
split_eps_readings = _calculation.split_eps_readings
