"""When a slot job runs: the recorder event, the timer, the probe and the watchdog."""

from __future__ import annotations
import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_RECORDER_5MIN_STATISTICS_GENERATED
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import (
    async_call_later,
)
from ..history import (
    async_probe_last_slot_ready,
)
from ..sensor_utils import RECORDER_SETTLE, SLOT_MINUTES

_LOGGER = logging.getLogger(__package__)  # one logger name for the whole package


# How long after every SLOT_MINUTES wall-clock boundary the slot-aligned
# timer fires (see EffyCoordinator._schedule_next_slot_timer, ADR-010,
# ADR-011). Since TASK-0006 this timer is only the watchdog of the
# recorder-synchronized trigger (see the module banner): the job it starts
# probes until the recorder has compiled the slot, so the short lag no
# longer risks reading a slot that is not there yet.
SLOT_TIMER_LAG_SECONDS = 5

# Recorder-synchronized slot job (TASK-0006, as Shady's TASK-0041): the
# recorder fires EVENT_RECORDER_5MIN_STATISTICS_GENERATED from inside its
# compile, *before* the session commits, so a slot job first probes — one
# first read plus up to MAX_PROBES retries, PROBE_INTERVAL apart, with an
# ``await`` on the event loop — until the last completed slot is readable.
# The wall-clock timer starts a job only if none was started for WATCHDOG.
PROBE_INTERVAL = timedelta(seconds=1)
MAX_PROBES = 5
WATCHDOG = timedelta(minutes=6)


def _next_slot_trigger_delay(
    now: datetime,
    slot_minutes: int = SLOT_MINUTES,
    lag_seconds: float = SLOT_TIMER_LAG_SECONDS,
) -> float:
    """Seconds from ``now`` until the next slot-aligned trigger.

    Slot boundaries are wall-clock aligned multiples of ``slot_minutes``
    (e.g. :00, :05, :10, ... for slot_minutes=5), matching the HA recorder
    statistics slots used by the history path (ADR-003, sensor_utils.SLOT_MINUTES)
    — the same grid, not a separately-invented interval. The trigger itself
    fires ``lag_seconds`` after each boundary (ADR-011). If that point has
    already passed within the current slot (i.e. ``now`` is past
    ``lag_seconds`` into the slot), the delay skips forward to the
    following slot's trigger instead of returning a stale/negative delay.
    """
    slot_seconds = slot_minutes * 60
    epoch = now.timestamp()
    current_slot_start = epoch - (epoch % slot_seconds)
    trigger_at = current_slot_start + lag_seconds
    if trigger_at <= epoch:
        trigger_at += slot_seconds
    return trigger_at - epoch


class SlotTrigger:
    """When a slot job runs: the recorder event, the timer, the probe and the watchdog."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        storage: Any,
        now: Callable[[], datetime],
        job: Callable[[datetime, timedelta], Awaitable[None]],
        probe_interval: timedelta,
        max_probes: int,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._storage = storage
        self._now = now
        self._job = job

        # Slot-aligned timer state. Drives the history-driven slot
        # computation (ADR-011). Self-reschedules after every firing.
        self._unsub_slot_timer: Callable[[], None] | None = None
        self._watchdog: timedelta = WATCHDOG
        self._unsub_recorder_event: Callable[[], None] | None = None
        self._slot_job_task: asyncio.Task[None] | None = None
        self._slot_job_slot: datetime | None = None  # start of the slot it serves
        self._slot_job_probing: bool = False
        self._last_slot_job_at: datetime | None = None
        self._setup_at: datetime | None = None  # the watchdog's reference before any job
        # public: a test shortens them
        self.probe_interval: timedelta = probe_interval
        self.max_probes: int = max_probes

    def setup(self) -> None:
        """Subscribe to the recorder's event and start the slot timer."""
        self._setup_at = self._now()
        self._unsub_recorder_event = self._hass.bus.async_listen(
            EVENT_RECORDER_5MIN_STATISTICS_GENERATED, self._on_recorder_statistics
        )
        self._schedule_next_slot_timer()

    def shutdown(self) -> None:
        """Release both subscriptions and cancel a running slot job."""
        if self._unsub_recorder_event is not None:
            self._unsub_recorder_event()
            self._unsub_recorder_event = None
        if self._unsub_slot_timer is not None:
            self._unsub_slot_timer()
            self._unsub_slot_timer = None
        task = self._slot_job_task
        if task is not None and not task.done():
            task.cancel()
        self._slot_job_task = None

    @callback  # type: ignore[untyped-decorator]
    def _on_recorder_statistics(self, _event: Any) -> None:
        """The recorder compiled (and is about to commit) a 5-minute slot.

        Only schedules the slot job: no recorder access, nothing blocking —
        this runs inside the recorder's compile and must stay a plain
        ``@callback`` (TASK-0006).
        """
        self._start_slot_job(self._now())

    @callback  # type: ignore[untyped-decorator]
    def _on_slot_timer(self, now: Any) -> None:
        """Watchdog: the wall-clock timer fired SLOT_TIMER_LAG_SECONDS after a boundary.

        Starts a slot job only if none was started for ``self._watchdog`` — and
        before the first job, only once that long has passed since setup
        (TASK-0007a): the first job after a restart is held until the first
        recorder event, because HA's catch-up compile of the slots missed
        during downtime may not have reached a slot yet, and a row Effy
        inserted first would make the recorder's insert fail. A silently
        missing event still cannot stop the recalculation. In normal operation
        the recorder event keeps arriving and this never starts one. Always
        reschedules itself, whatever the outcome.
        """
        if not isinstance(now, datetime):
            now = self._now()
        reference = self._last_slot_job_at or self._setup_at
        if reference is None or now - reference >= self._watchdog:
            # No event proves the recorder compiled anything: work as of 30 s earlier,
            # so every slot the job writes was compiled before its writes are queued
            # (TASK-0035, ADR-020 Amendment).
            self._start_slot_job(now, lag=RECORDER_SETTLE)
        self._schedule_next_slot_timer()

    @staticmethod
    def _last_completed_slot(now: datetime) -> datetime:
        """Start of the last completed slot as of ``now`` (never the current one)."""
        slot_seconds = SLOT_MINUTES * 60
        epoch = now.timestamp()
        return datetime.fromtimestamp(
            epoch - (epoch % slot_seconds) - slot_seconds, tz=timezone.utc
        )

    def _start_slot_job(self, now: datetime, lag: timedelta = timedelta(0)) -> None:
        """Start one slot job for the last completed slot as of ``now`` minus ``lag``.

        ``lag`` is zero for a job the recorder's event started (the event comes from
        inside the compile of that slot) and ``RECORDER_SETTLE`` for the watchdog's.

        Unless one was already started for that slot (a duplicate event, or
        the watchdog right after an event). A job still *probing* for an
        older slot is cancelled first and never runs its body; one that has
        already started its body is left to finish (a newer job queues
        behind it on the lock).
        """
        as_of = now - lag
        slot = self._last_completed_slot(as_of)
        if slot == self._slot_job_slot:
            return
        previous = self._slot_job_task
        if previous is not None and not previous.done() and self._slot_job_probing:
            previous.cancel()
        # All state before ``async_create_task``: the task may start eagerly.
        self._slot_job_slot = slot
        self._slot_job_probing = True
        self._last_slot_job_at = now
        self._slot_job_task = self._hass.async_create_task(self._async_slot_job(as_of, slot, lag))

    async def _async_slot_job(
        self, now: datetime, slot: datetime, lag: timedelta = timedelta(0)
    ) -> None:
        """One slot job: probe until the last completed slot is readable, then run the body once.

        Retries after ``self.probe_interval`` with an ``await`` on the loop,
        at most ``self.max_probes`` times. A sensor that never delivers
        does not block the job: after the bounded retries the body runs
        anyway (a failing probe likewise, ADR-000 §8).
        """
        try:
            try:
                ready = await async_probe_last_slot_ready(
                    self._hass, self._entry.options, now, storage=self._storage
                )
                retries = 0
                while not ready and retries < self.max_probes:
                    await asyncio.sleep(self.probe_interval.total_seconds())
                    retries += 1
                    ready = await async_probe_last_slot_ready(
                        self._hass, self._entry.options, now, storage=self._storage
                    )
            except asyncio.CancelledError:
                if self._slot_job_slot != slot:
                    return  # superseded by a newer slot's job: end quietly
                raise  # shutdown: a real cancellation
            except Exception:
                _LOGGER.exception("Effy: slot probe failed — running the slot job without waiting")
            self._slot_job_probing = False
            await self._job(slot, lag)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: slot job failed (slot %s)", slot)

    def _schedule_next_slot_timer(self) -> None:
        """(Re)schedule the slot-aligned timer for its next trigger point."""
        delay = _next_slot_trigger_delay(datetime.now(tz=timezone.utc))
        self._unsub_slot_timer = async_call_later(self._hass, delay, self._on_slot_timer)
