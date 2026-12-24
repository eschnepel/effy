"""Moved from ``test_catalog.py``."""

from __future__ import annotations
from types import ModuleType
from tests.harness.loader import load

__all__ = ["catalog", "exports"]


def _load(name: str) -> ModuleType:
    return load("effy_catalog_pkg", name)


exports = _load("effy_exports")
catalog = _load("catalog")
