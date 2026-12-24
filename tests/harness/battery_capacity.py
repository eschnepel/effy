"""Moved from ``test_battery_capacity.py``."""

from __future__ import annotations
from typing import Any
from tests.harness.loader import load

__all__ = ["_calculation"]

_calculation: Any = load("effy_calculation_battery_capacity", "calculation")
