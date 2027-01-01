"""The noise levels of the PV inputs and the noise-deducted series."""

from __future__ import annotations
import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from ..calculation import (
    NoiseLearned,
    NoiseLevels,
    noise_learned_from_data,
    noise_learned_to_data,
    noise_levels_frozen,
    noise_refit_due,
)
from ..const import (
    CONF_NOISE_LEVELS,
)
from ..inputs import (
    pv_noise_deduction_on,
)
from ..history import (
    _local_tz,
    async_learn_noise_levels,
    async_push_noise_deducted_history,
    async_rewrite_hourly,
    async_update_noise_deducted,
)
from ..sensor_utils import SLOT_MINUTES
from .roles import (
    Roles,
)
from .publication import (
    Publication,
)
from .estimates import (
    Estimates,
)
from .loss import (
    Loss,
)

_LOGGER = logging.getLogger(__package__)  # one logger name for the whole package


class Noise:
    """The noise levels of the PV inputs and the noise-deducted series."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        roles: Roles,
        storage: Any,
        now: Callable[[], datetime],
        estimates: Estimates,
        loss: Loss,
        publication: Publication,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._roles = roles
        self._storage = storage
        self._now = now
        self._estimates = estimates
        self._loss = loss
        self._publication = publication
        # The noise levels of the PV inputs (ADR-030 decisions 2, 3, TASK-0054), kept in the
        # entry's data: restored here, so a restart resumes the daily refit at once. An input
        # that is no longer a PV input has no place in them.
        restored_noise = noise_learned_from_data(entry.data.get(CONF_NOISE_LEVELS))
        self._noise = NoiseLearned(
            levels={
                k: v for k, v in restored_noise.levels.items() if k in self._roles.pv_input_ids
            },
            discovered=restored_noise.discovered,
            complete=restored_noise.complete,
        )
        # The past of the noise-deducted series (TASK-0056): pushed at the first job after a start
        # (a no-op when the stored series already covers the window) and again, forced, whenever
        # a refit has changed the levels; kept until a push has succeeded.
        self._noise_history_due = True
        self._noise_history_force = False

    @property
    def learned(self) -> NoiseLearned:
        """The levels with the day they were learned."""
        return self._noise

    def preset(self, learned: NoiseLearned) -> None:
        """Set the levels without learning them: the seam of the tests."""
        self._noise = learned

    @property
    def noise_levels(self) -> Mapping[str, NoiseLevels]:
        """The noise levels learned per PV input; an input with no silent reading has none yet."""
        return self._noise.levels

    @property
    def noise_discovered(self) -> date | None:
        """The (local) date of the last discovery of the noise levels."""
        return self._noise.discovered

    async def update_levels(self, now: datetime) -> None:
        """The daily refit of the noise levels (ADR-030 decision 3, TASK-0054).

        Called with the recalculation lock held, after the machines whose bursts and activity
        the discovery reads. Does nothing without a PV
        input or when today's discovery is made. With the switch on (the levels are frozen until
        Re-calculate History) or once the window reached the history days (the levels stay) it
        runs only while a PV input has no levels, and adds those alone. It writes only the
        entry's data: nothing Effy computes while the switch is off.
        """
        if not self._roles.pv_input_ids:
            return
        today = now.astimezone(_local_tz(self._hass)).date()
        switch_on = pv_noise_deduction_on(self._entry.options)
        if not noise_refit_due(self._noise, switch_on, today, self._roles.pv_input_ids):
            return
        await self.async_learn_noise_levels(
            now, today, keep_held=noise_levels_frozen(self._noise, switch_on)
        )

    async def async_learn_noise_levels(
        self, now: datetime, today: date | None = None, *, keep_held: bool = False
    ) -> bool:
        """Learn the noise levels from the recorder now and keep them in the entry's data.

        The caller holds the recalculation lock. Whatever the switch says: the daily refit calls
        it only when due, and Re-calculate History (TASK-0059) is the one other caller. With
        ``keep_held`` the levels held (frozen) stay, and only an input without levels gets the
        learned ones. A failure is logged and never fails the slot job (ADR-000 §8): the levels
        stay as they were and the next job tries again. Returns whether it succeeded.
        """
        if today is None:
            today = now.astimezone(_local_tz(self._hass)).date()
        try:
            levels, complete = await async_learn_noise_levels(
                self._hass,
                self._entry.options,
                now,
                storage=self._storage,
                bursts=await self._estimates.burst_slots(now),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: learning the PV noise levels failed")
            return False
        learned = NoiseLearned(
            levels={k: v for k, v in levels.items() if v is not None},
            discovered=today,
            complete=complete,
        )
        changed = True
        if keep_held:
            held = self._noise.levels
            learned = replace(
                learned,
                levels={**learned.levels, **held},
                complete=self._noise.complete,
            )
            changed = learned.levels != held
        self._noise = learned
        if changed:
            self._loss.levels_changed()
            self._noise_history_due = self._noise_history_force = True
        try:
            self._hass.config_entries.async_update_entry(
                self._entry,
                data={**self._entry.data, CONF_NOISE_LEVELS: noise_learned_to_data(learned)},
            )
        except Exception:
            _LOGGER.exception("Effy: keeping the PV noise levels failed")
            return False
        return True

    async def update_history(self, now: datetime) -> None:
        """Fill the past of the noise-deducted series when it is due (ADR-030 decision 3, 7).

        Called with the recalculation lock held, after the daily refit and before the live
        slots: due at the first job after a start (the stored series is used as it is when it
        covers the window) and after every refit, which changed the levels (forced). With the
        switch on the levels are frozen, so after the first job nothing is due.
        """
        if self._noise_history_due:
            await self.async_push_noise_deducted_history(now, force=self._noise_history_force)

    async def async_push_noise_deducted_history(self, now: datetime, force: bool = False) -> bool:
        """Push the past of the noise-deducted series with the levels held (TASK-0056).

        The caller holds the recalculation lock. The slot job calls it when due; Re-calculate
        History (TASK-0059) calls it with ``force`` after it has learned the new levels. It
        writes only ``sensor.effy_<slug>_noise_deducted``: no stored effective row, no entity
        and not the recalculated-from sensor change. A failure is logged and never fails the
        caller (ADR-000 §8): the series stays as it was. Returns whether it succeeded.
        """
        if not self._roles.pv_input_ids:
            return True
        try:
            await async_push_noise_deducted_history(
                self._hass,
                self._entry.options,
                self._noise.levels,
                now,
                storage=self._storage,
                force=force,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: pushing the past of the noise-deducted series failed")
            return False
        if force or not self._noise_history_force:
            self._noise_history_due = self._noise_history_force = False
        return True

    async def update_deducted(self, now: datetime, slot: datetime | None) -> None:
        """Write the live noise-deducted series and push its last value (ADR-030 decision 7).

        Called with the recalculation lock held, after the daily refit, whatever the switch
        says: it needs only the levels held and the raw states. It writes only the series
        ``sensor.effy_<slug>_noise_deducted`` (and its hour when ``slot`` completes one), moves
        no other Effy entity and not the recalculated-from sensor. A failure is logged and never
        fails the slot job (ADR-000 §8); the next job writes the same slots again.
        """
        if not self._roles.pv_input_ids:
            return
        try:
            last_values = await async_update_noise_deducted(
                self._hass,
                self._entry.options,
                self._noise.levels,
                now,
                storage=self._storage,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: writing the noise-deducted series failed")
            return
        if not last_values:
            return
        self._publication.notify_updated(last_values, last_values)
        if slot is not None and (slot + timedelta(minutes=SLOT_MINUTES)).minute == 0:
            await self.rewrite_hour(slot, last_values)

    async def rewrite_hour(self, slot: datetime, last_values: dict[str, tuple[float, str]]) -> None:
        """Rewrite the long-term row of the hour that ``slot`` completes.

        Called with the recalculation lock held. A failure is logged and not
        retried: the next history recalculation corrects the hour, and it must
        never fail the slot job (ADR-000 §8).
        """
        units = {entity_id: unit for entity_id, (_value, unit) in last_values.items()}
        if not units:
            return
        hour_start = slot.replace(minute=0, second=0, microsecond=0)
        try:
            await async_rewrite_hourly(
                self._hass,
                units,
                hour_start,
                storage=self._storage,
                entry_options=dict(self._entry.options),  # the PV share's hour is recomputed
                noise=self._noise.levels,
            )
        except Exception:
            _LOGGER.exception("Effy: rewriting the hourly statistics of %s failed", hour_start)

    async def relearn(self) -> None:
        """Re-calculate History relearns the noise levels first (ADR-030 decisions 3, 9).

        The button is the one moment the levels change once the switch is on, and it relearns
        them with the switch on or off, from the window the recorder has. It comes before the
        history run, so a run with the switch on rewrites the stored slots with the new levels
        and books the difference once (a negative PV delta step, ADR-027 decision 1). The
        implicit recalculation after a change of the formula is not the human's press and leaves
        the levels alone. The caller holds the recorder lock and has cleared the storage. A
        failure is logged inside and leaves the levels as they were: it never fails the
        recalculation (ADR-000 §8).
        """
        if not self._roles.pv_input_ids:
            return
        await self.async_learn_noise_levels(self._now())
