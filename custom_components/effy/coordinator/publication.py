"""What the sensors subscribe to: state pushes, published descriptors, recalculated-from."""

from __future__ import annotations
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any
from ..calculation import (
    LossDistribution,
)


# Type alias for a subscriber callback.
SubscriberCallback = Callable[[LossDistribution], None]
RecalculatedFromCallback = Callable[[datetime], None]
# (value, unit) of the entity's last-written slot this run, or (None, None)
# if no value is known for it (ADR-016) — see notify_updated/subscribe_updates.
EntityUpdateCallback = Callable[[float | None, str | None], None]


class Publication:
    """What the sensors subscribe to: state pushes, published descriptors, recalculated-from."""

    def __init__(self) -> None:
        # Subscriber registry: entity_id → callback
        self._subscribers: dict[str, SubscriberCallback] = {}

        # "Recalculated from" tracking (ADR-012): the earliest slot touched
        # by the most recent recalculation, from either this coordinator's
        # own slot timer or a manual history rewrite (button.py, via
        # set_recalculated_from). At most one sensor (EffyRecalculatedFromSensor)
        # is expected to subscribe, but this uses the same list-of-callbacks
        # shape as _subscribers for consistency.
        self.recalculated_from: datetime | None = None
        self._recalculated_from_subscribers: list[RecalculatedFromCallback] = []

        # "Push unknown after recalculation" registry: derived entity_id →
        # callback. Keyed by the derived entity's OWN entity_id (e.g.
        # sensor.effy_pv_roof / _power / _smoothed) — unlike _subscribers
        # above, which is keyed by the *source* entity_id for the
        # (currently dormant) live distribution channel. See
        # subscribe_updates / notify_updated below.
        self._update_subscribers: dict[str, EntityUpdateCallback] = {}
        # Descriptors of the Effy sensors that exist (ADR-021): each sensor registers
        # itself when added and unregisters when removed; the recalculated-from
        # sensor reads them when the closing step writes its state.
        self._published: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Subscriber management
    # ------------------------------------------------------------------

    def subscribe(self, entity_id: str, cb: SubscriberCallback) -> Callable[[], None]:
        """Register a child sensor callback.

        Returns an unsubscribe callable (call it from async_will_remove_from_hass).
        Kept working while the live path is disabled so EffySensor doesn't
        need changes: it just won't receive any pushes yet (see
        _on_slot_timer).
        """
        self._subscribers[entity_id] = cb

        def _unsubscribe() -> None:
            self._subscribers.pop(entity_id, None)

        return _unsubscribe

    def register_published(self, descriptor: Mapping[str, Any]) -> Callable[[], None]:
        """Register an Effy sensor's descriptor (ADR-021); returns its unregister callable.

        Keyed by ``entity_id``. The returned callable removes the entry only if it is
        still the one registered here, so an entity that was removed and added again
        under the same ID is not unregistered by the stale callable of its predecessor.
        """
        stored = dict(descriptor)
        entity_id = str(stored["entity_id"])
        self._published[entity_id] = stored

        def _unregister() -> None:
            if self._published.get(entity_id) is stored:
                del self._published[entity_id]

        return _unregister

    def published_descriptors(self) -> list[dict[str, Any]]:
        """Copies of the descriptors of every Effy sensor that exists right now."""
        return [dict(d) for d in self._published.values()]

    def subscribe_recalculated_from(self, cb: RecalculatedFromCallback) -> Callable[[], None]:
        """Register EffyRecalculatedFromSensor's callback (ADR-012).

        Returns an unsubscribe callable. Unlike subscribe(), this isn't
        keyed by entity_id — there is exactly one "recalculated from"
        sensor per config entry.
        """
        self._recalculated_from_subscribers.append(cb)

        def _unsubscribe() -> None:
            if cb in self._recalculated_from_subscribers:
                self._recalculated_from_subscribers.remove(cb)

        return _unsubscribe

    def set_recalculated_from(self, ts: datetime) -> None:
        """Report the earliest slot touched by a recalculation (ADR-012).

        Called by this coordinator's own slot timer (_on_slot_timer) and,
        externally, by button.py after a manual history rewrite — both
        recalculation entry points funnel through this single method so
        EffyRecalculatedFromSensor doesn't need to know which one fired.
        Always overwrites (not a running minimum): the sensor reflects
        what the *most recent* recalculation touched, not the oldest ever
        seen.
        """
        self.recalculated_from = ts
        for cb in list(self._recalculated_from_subscribers):
            cb(ts)

    def subscribe_updates(self, entity_id: str, cb: EntityUpdateCallback) -> Callable[[], None]:
        """Register a derived entity's "push latest value after recalculation" callback.

        Keyed by the derived entity's own entity_id (e.g.
        sensor.effy_pv_roof, sensor.effy_pv_roof_power,
        sensor.effy_pv_roof_smoothed) — not the source sensor. Used by
        EffySensor / EffyDerivedPowerSensor / EffySmoothedSensor so they
        know when a recalculation has written new statistics for them and
        what to push as their new live state; see notify_updated() below
        for the ``(value, unit)`` shape and ADR-016 for why a real value
        is pushed here rather than "unknown".

        Returns an unsubscribe callable (call it from async_will_remove_from_hass).
        """
        self._update_subscribers[entity_id] = cb

        def _unsubscribe() -> None:
            self._update_subscribers.pop(entity_id, None)

        return _unsubscribe

    def notify_updated(
        self,
        entity_ids: Iterable[str],
        last_values: dict[str, tuple[float, str]] | None = None,
    ) -> None:
        """Push each subscribed entity's latest recalculated value as its live state.

        Called after a recalculation (this coordinator's own slot timer,
        or a manual history rewrite via button.py) has written new
        statistics — entity_ids is exactly the set of effy_* entity_ids
        that got new data *this run*
        (history.async_recalculate_recent / async_recalculate_history's
        third return value), not every configured sensor, so an entity
        untouched this cycle is left alone.

        ``last_values`` (the fourth return value of those same history.py
        functions) maps a touched entity_id to the ``(value, unit)`` of
        the *last* (most recent) slot written for it this run
        (ADR-016). For every entity_id in entity_ids, the corresponding
        subscriber callback is called with that ``(value, unit)`` pair —
        or ``(None, None)`` if entity_ids contains an id ``last_values``
        doesn't (shouldn't normally happen, since both come from the same
        recalculation call, but kept defensive rather than a KeyError).

        This is a genuine, immediately-visible live state update, not a
        backdated one: it's timestamped "now" like any ordinary state
        change, landing in whatever 5-minute slot is currently open — the
        *statistics* write above is what actually corrects the
        already-closed slot the value truly belongs to (ADR-011 still
        applies there: no public API backdates a live state into a closed
        slot). ADR-016 covers why this "right value, provisionally wrong
        slot" tradeoff is preferable to showing "unknown" until the next
        cycle corrects it. It also, as before, guarantees a state_changed
        event fires for the benefit of dashboard cards that only refresh
        on that event (e.g. history/statistics graph cards).

        Silently ignores any entity_id with no current subscriber (e.g. a
        sensor.effy_*_power entity that hasn't finished async_added_to_hass
        yet, or was never created because its source isn't energy-family) —
        this is a best-effort UI nicety, not a correctness-critical path.
        """
        last_values = last_values or {}
        for entity_id in entity_ids:
            cb = self._update_subscribers.get(entity_id)
            if cb is not None:
                value, unit = last_values.get(entity_id, (None, None))
                cb(value, unit)
