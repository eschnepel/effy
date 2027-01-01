"""Load Effy modules by import name without running ``effy/__init__.py`` (ADR-000 §6).

``__init__.py`` imports ``homeassistant.*``, so the tests register an empty package that
only points at the source directory and import the submodules through it. Python then
resolves a module and a package alike, and follows the relative imports by itself:
turning a module into a package needs no change in any test.

Every ``new_package`` call gives fresh module instances, so each test file keeps its own
stubs and fakes. Home Assistant stubs must be in ``sys.modules`` before ``load``.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

SOURCE = Path(__file__).resolve().parents[2] / "custom_components" / "effy"


def new_package(package: str, **fakes: ModuleType) -> ModuleType:
    """A new, empty ``package`` over the source directory; ``fakes`` become its submodules.

    Whatever was imported before under this name is forgotten.
    """
    for name in [n for n in sys.modules if n == package or n.startswith(f"{package}.")]:
        del sys.modules[name]
    module = ModuleType(package)
    module.__path__ = [str(SOURCE)]
    module.__package__ = package
    sys.modules[package] = module
    for name, fake in fakes.items():
        sys.modules[f"{package}.{name}"] = fake
        setattr(module, name, fake)
    return module


def load(package: str, name: str) -> ModuleType:
    """``package.name``, imported from the source directory.

    The package is created first if ``package`` is not one over the source directory.
    """
    current = sys.modules.get(package)
    if current is None or list(getattr(current, "__path__", [])) != [str(SOURCE)]:
        new_package(package)
    return importlib.import_module(f"{package}.{name}")


def load_top_level(path: Path, name: str) -> ModuleType:
    """A file loaded as a module of no package, not left in ``sys.modules``.

    For what is meant to work outside the integration: the published contract file
    (ADR-000 Amendment 2026-10-23) and the scripts in ``utils/``.
    """
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
    return module


def source_files(name: str) -> list[Path]:
    """The source of the module ``name``: its one file, or every file of its package."""
    package = SOURCE / name
    return sorted(package.rglob("*.py")) if package.is_dir() else [SOURCE / f"{name}.py"]


def _holders(package: ModuleType, name: str) -> list[ModuleType]:
    """``package`` and those of its submodules that have ``name``."""
    modules = [package] + [
        module
        for module in vars(package).values()
        if isinstance(module, ModuleType) and module.__name__.startswith(f"{package.__name__}.")
    ]
    holders = [module for module in modules if name in vars(module)]
    assert holders, f"no module of {package.__name__} has {name!r}"
    return holders


def patch_package(monkeypatch: Any, package: ModuleType, name: str, value: Any) -> None:
    """Replace ``name`` in ``package`` and in every submodule that looks it up."""
    for module in _holders(package, name):
        monkeypatch.setattr(module, name, value)


def set_in_package(package: ModuleType, name: str, value: Any) -> None:
    """``patch_package`` for a test that restores the value itself."""
    for module in _holders(package, name):
        setattr(module, name, value)
