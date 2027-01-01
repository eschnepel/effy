"""The debug export of a history run."""

from __future__ import annotations
import asyncio
import copy
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from typing import Any
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from ..calculation import (
    DrainState,
    RunState,
    BatteryState,
    rebuild_summary,
)
from ..const import (
    DOMAIN,
)
from ..debug_export import DIRECTORY, ExportOutcome, ExportRecord, export_to_file

_LOGGER = logging.getLogger(__package__)  # one logger name for the whole package


class DebugExporter:
    """The debug export of a history run."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        storage: Any,
        now: Callable[[], datetime],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._storage = storage
        self._now = now
        # The record of an exported history run, until the rebuilds are done and it is written.
        self._pending_export: ExportRecord | None = None
        self._rebuild_summary: dict[str, dict[str, Any]] = {}

    def begin(self) -> None:
        """A history run starts: forget a record that was never written."""
        self._pending_export = None

    def amend(self, *, noise_levels: Any, standby_reference: float | None) -> None:
        """Add to the record of this run, if it has one, what the rebuilds would move."""
        if self._pending_export is not None:
            self._pending_export.noise_levels = noise_levels
            self._pending_export.standby_reference = standby_reference

    def start_rebuilds(self) -> None:
        """The rebuilds start: forget the summaries of the last run."""
        self._rebuild_summary = {}

    def hook(self) -> Callable[[ExportRecord], Awaitable[None]]:
        """What the history run calls once it has written (TASK-0037).

        It only keeps the record: the file is written by ``_async_write_pending_export``
        after the standby, efficiency and battery rebuilds (TASK-0038), with the lock held,
        so the cache holds their reads too. The snapshot is taken on the event loop; the
        encoding, the writing and the pruning of old files run in an executor.
        """

        async def export(record: ExportRecord) -> None:
            self._pending_export = record

        return export

    async def write(self) -> None:
        """Write the file of this run, after the rebuilds; never fails the run (ADR-000 §8)."""
        record, self._pending_export = self._pending_export, None
        if record is None:
            return
        began = time.monotonic()
        try:
            record.result["rebuilds"] = dict(self._rebuild_summary)
            cache = self._storage.snapshot()
            meta = await self._export_meta()
            config = copy.deepcopy(dict(self._entry.options))
            outcome: ExportOutcome = await self._hass.async_add_executor_job(
                partial(
                    export_to_file,
                    self._hass.config.path(DIRECTORY),
                    self._entry.entry_id,
                    record,
                    config=config,
                    cache=cache,
                    meta=meta,
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.warning(
                "Effy: the debug export failed (%s: %s); the recalculation is not affected",
                type(err).__name__,
                err,
            )
            return
        _LOGGER.info(
            "Effy: debug export %.0f KiB in %.2f s -> %s%s",
            outcome.size / 1024,
            time.monotonic() - began,
            outcome.path,
            f", left out for size: {', '.join(outcome.omitted)}" if outcome.omitted else "",
        )

    def note(self, name: str, state: DrainState | RunState | BatteryState) -> None:
        """What a rebuild produced, for the export's ``result``: where it began, what it counted."""
        if self._pending_export is None:
            return
        self._rebuild_summary[name] = rebuild_summary(state)

    async def _export_meta(self) -> dict[str, Any]:
        """The ``meta`` section: versions, the time zone and when the file was written."""
        effy_version = ha_version = "unknown"
        try:
            from homeassistant.const import __version__ as ha_version_string
            from homeassistant.loader import async_get_integration

            ha_version = str(ha_version_string)
            integration = await async_get_integration(self._hass, DOMAIN)
            effy_version = str(integration.version)
        except Exception:  # a version that cannot be read is no reason to lose the export
            _LOGGER.debug("Effy: a version for the debug export is unknown", exc_info=True)
        return {
            "effy_version": effy_version,
            "ha_version": ha_version,
            "time_zone": str(getattr(getattr(self._hass, "config", None), "time_zone", "unknown")),
            "written_at": self._now().isoformat(),
        }
