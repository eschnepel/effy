"""Moved from ``test_migration.py``."""

from __future__ import annotations
import asyncio
import sys
from types import MappingProxyType, ModuleType
from typing import Any
from tests.harness.loader import load, new_package

__all__ = [
    "_BACKGROUND",
    "_CALLS",
    "_COORDINATOR_OPTIONS",
    "_FakeConfigEntries",
    "_FakeEntry",
    "_FakeHass",
    "_ISSUE_CALLS",
    "_RECORDER_CALLS",
    "_const",
    "_init",
    "_refused",
]


def _stub(name: str, **attrs: Any) -> ModuleType:
    mod = ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    sys.modules[name] = mod
    return mod


_CALLS: list[str] = []
_COORDINATOR_OPTIONS: list[dict[str, Any]] = []
# the background tasks an entry was asked to create: (name, the signature the task was made for)
_BACKGROUND: list[tuple[str, Any]] = []


class _FakeCoordinator:
    def __init__(self, hass: Any, entry: Any) -> None:
        _CALLS.append("coordinator")
        _COORDINATOR_OPTIONS.append(dict(entry.options))

    def async_setup(self) -> None:
        _CALLS.append("coordinator.async_setup")

    async def async_load_loss_state(self) -> None:
        _CALLS.append("coordinator.async_load_loss_state")

    async def async_run_formula_recalculation(self, signature: Any) -> bool:
        _CALLS.append("coordinator.async_run_formula_recalculation")
        return True


_stub("homeassistant")
_stub("homeassistant.components")
_RECORDER_CALLS: list[str] = []
_ISSUE_CALLS: list[str] = []


def _tracking_get_instance(hass: Any) -> Any:
    _RECORDER_CALLS.append("get_instance")


_stub("homeassistant.components.recorder", get_instance=_tracking_get_instance)
_stub("homeassistant.config_entries", ConfigEntry=object)
_stub("homeassistant.core", HomeAssistant=object)


class _ConfigEntryError(Exception):
    """Stand-in for HA's ConfigEntryError: keeps the translation arguments."""

    def __init__(
        self,
        *args: Any,
        translation_domain: str | None = None,
        translation_key: str | None = None,
    ) -> None:
        super().__init__(*args)
        self.translation_domain = translation_domain
        self.translation_key = translation_key


_stub("homeassistant.exceptions", ConfigEntryError=_ConfigEntryError)
_stub("homeassistant.helpers")
_ir = _stub("homeassistant.helpers.issue_registry")
_ir.IssueSeverity = type("IssueSeverity", (), {"WARNING": "warning"})  # type: ignore[attr-defined]
_ir.async_create_issue = lambda *a, **k: _ISSUE_CALLS.append("create")  # type: ignore[attr-defined]
_ir.async_delete_issue = lambda *a, **k: _ISSUE_CALLS.append("delete")  # type: ignore[attr-defined]
sys.modules["homeassistant.helpers"].issue_registry = _ir  # type: ignore[attr-defined]
new_package("effy_mig_pkg")
_stub("effy_mig_pkg.coordinator", EffyCoordinator=_FakeCoordinator)


def _load(name: str) -> ModuleType:
    return load("effy_mig_pkg", name)


_const = _load("const")
_init = _load("__init__")


class _FakeEntry:
    def __init__(self, options: dict[str, Any]) -> None:
        self.entry_id = "entry-1"
        self.version = 1
        self.options: MappingProxyType[str, Any] = MappingProxyType(options)
        self.data: dict[str, Any] = {}

    def async_create_background_task(self, hass: Any, target: Any, name: str) -> Any:
        """Note what was asked for; the coroutine is not run (it is closed, never awaited)."""
        _CALLS.append("async_create_background_task")
        _BACKGROUND.append((name, target.cr_frame.f_locals.get("signature")))
        target.close()
        return None

    def add_update_listener(self, listener: Any) -> Any:
        _CALLS.append("add_update_listener")
        return lambda: None

    def async_on_unload(self, unsub: Any) -> None:
        _CALLS.append("async_on_unload")


class _FakeConfigEntries:
    def __init__(self) -> None:
        self.update_calls: list[dict[str, Any]] = []
        self.reloads: list[str] = []

    def async_update_entry(self, entry: _FakeEntry, *, options: dict[str, Any]) -> bool:
        _CALLS.append("async_update_entry")
        self.update_calls.append(dict(options))
        entry.options = MappingProxyType(dict(options))  # as HA does: replaced at once
        return True

    async def async_forward_entry_setups(self, entry: Any, platforms: Any) -> None:
        _CALLS.append("async_forward_entry_setups")

    async def async_reload(self, entry_id: str) -> None:
        self.reloads.append(entry_id)


class _FakeHass:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.config_entries = _FakeConfigEntries()


def _refused(options: dict[str, Any]) -> tuple[_FakeHass, _FakeEntry, _ConfigEntryError]:
    """Set an entry up that must refuse; returns the hass, the entry and the error."""
    _CALLS.clear()
    _COORDINATOR_OPTIONS.clear()
    hass, entry = _FakeHass(), _FakeEntry(options)
    try:
        asyncio.run(_init.async_setup_entry(hass, entry))
    except _ConfigEntryError as err:
        return hass, entry, err
    raise AssertionError("the entry was set up, it should have refused")
