"""The delta integrals and their reset at local midnight."""

from __future__ import annotations
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from typing import Any
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
)
from ..calculation import (
    next_local_midnight,
)
from ..const import (
    HOUSEHOLD_CONSUMPTION_ENTITY_ID,
)
from ..delta_integrals import Base, DeltaIntegral, DeltaIntegrals, Kind
from ..history import (
    _local_tz,
)
from .roles import (
    Roles,
)

# A PV delta integral after it changed: a booking, the midnight or the base (ADR-027 decision 3).
DeltaIntegralCallback = Callable[[DeltaIntegral], None]


class Integrals:
    """The delta integrals and their reset at local midnight."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        roles: Roles,
        now: Callable[[], datetime],
    ) -> None:
        self._hass = hass
        self._roles = roles
        self._now = now
        # The PV delta integrals (ADR-027 decisions 3 to 5, TASK-0045d): the live states the
        # sensors show, the booking of every run's deltas and the reset at local midnight.
        self._delta_integrals = DeltaIntegrals()
        self._delta_subscribers: dict[str, DeltaIntegralCallback] = {}
        self._unsub_midnight: Callable[[], None] | None = None
        self._midnight_due: datetime | None = None

    def get(self, statistic_id: str) -> DeltaIntegral | None:
        """The integral of ``statistic_id``, if there is one."""
        return self._delta_integrals.get(statistic_id)

    def invalidate(self, statistic_ids: list[str]) -> None:
        """Make these integrals unavailable until they are derived again."""
        self.notify(self._delta_integrals.invalidate(statistic_ids))

    def shutdown(self) -> None:
        """Release the midnight timer."""
        if self._unsub_midnight is not None:
            self._unsub_midnight()
            self._unsub_midnight = None

    # ------------------------------------------------------------------
    # PV delta integrals (ADR-027, TASK-0045d)
    # ------------------------------------------------------------------

    @property
    def pv_delta_enabled(self) -> bool:
        """The PV delta integrals exist only with at least one PV input (ADR-027 decision 3)."""
        return bool(self._roles.pv_input_ids)

    @property
    def delta_integrals_enabled(self) -> bool:
        """Any delta integral exists: with a PV input, or with a household import (ADR-029).

        The reset of the *today* integrals at local midnight is scheduled while it holds.
        """
        return self.pv_delta_enabled or self._roles.household_import_id is not None

    def restore_delta_integral(
        self,
        entity_id: str,
        kind: Kind,
        source: str | None,
        unit: str,
        value: float | None,
        last_reset: datetime | None,
        series: str | None = None,
    ) -> DeltaIntegral:
        """Register a delta integral sensor with what it restored (ADR-027 decision 5).

        ``value`` is ``None`` when nothing was restored (the sensor is then unavailable until
        its base arrives). A *today* integral whose ``last_reset`` is of an earlier local day
        starts at 0 with today's midnight. ``series`` names the series of a household
        consumption integral (its statistic ID; ``source`` is then ``None``). Returns the live
        integral the sensor shows.
        """
        return self._delta_integrals.restore(
            entity_id=entity_id,
            kind=kind,
            source=source,
            unit=unit,
            value=value,
            last_reset=last_reset,
            now=self._now(),
            tz=_local_tz(self._hass),
            series=series,
        )

    def subscribe_delta_integral(
        self, entity_id: str, cb: DeltaIntegralCallback
    ) -> Callable[[], None]:
        """Register a sensor's callback; it gets the integral after every change of it."""
        self._delta_subscribers[entity_id] = cb

        def _unsubscribe() -> None:
            if self._delta_subscribers.get(entity_id) is cb:
                del self._delta_subscribers[entity_id]

        return _unsubscribe

    def hand_over_delta_bases(
        self, bases: Mapping[str, Base], units: Mapping[str, str] | None = None
    ) -> None:
        """Give the sensors the base the derivation wrote (ADR-027 decision 5).

        ``bases`` is what ``history.async_derive_pv_delta_integrals`` returned, keyed by
        statistic ID. Each sensor then shows exactly its base and is available; from then on
        its input's deltas are booked. ``units`` optionally names the unit of each derived
        series. Nothing in the integration calls this yet (TASK-0045e).
        """
        self.notify(
            self._delta_integrals.hand_over(bases, self._now(), _local_tz(self._hass), units=units)
        )

    def skip(self) -> frozenset[str]:
        """The PV inputs and the consumption series without a base: a run neither computes nor
        books their deltas (the series is keyed by its statistic ID)."""
        sources = list(self._roles.pv_input_ids)
        if self._roles.household_import_id is not None:
            sources.append(HOUSEHOLD_CONSUMPTION_ENTITY_ID)
        return self._delta_integrals.skip_sources(sources)

    def book(self, deltas: Mapping[str, tuple[float, str]] | None) -> None:
        """Book the deltas of a run whose write has succeeded (ADR-027 decision 2)."""
        self.notify(self._delta_integrals.book(deltas))

    def notify(self, changed: Iterable[DeltaIntegral]) -> None:
        for integral in changed:
            cb = self._delta_subscribers.get(integral.entity_id)
            if cb is not None:
                cb(integral)

    def schedule_midnight(self) -> None:
        """Schedule the reset of the *today* integrals for the next local midnight."""
        due = next_local_midnight(self._now(), _local_tz(self._hass))
        self._midnight_due = due
        self._unsub_midnight = async_track_point_in_utc_time(
            self._hass, self._on_midnight, due.astimezone(timezone.utc)
        )

    @callback  # type: ignore[untyped-decorator]
    def _on_midnight(self, _now: Any) -> None:
        """Local midnight: both *today* kinds go to 0 with the midnight as ``last_reset``.

        The midnight is the one the timer was set for, not the time the callback runs at.
        The *total* is never reset. Always schedules the next midnight.
        """
        due = self._midnight_due or next_local_midnight(self._now(), _local_tz(self._hass))
        self.notify(self._delta_integrals.reset_today(due))
        self.schedule_midnight()
