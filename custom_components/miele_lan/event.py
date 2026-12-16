"""Miele@LAN event entities.

- Notification: fires once for each notification a dishwasher (#15) or a
  CM7 coffee machine (#121) raises, read from DOP2 2/131. A CM7 is read only
  while it shows a message, and its queries fire too.
"""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MieleLanConfigEntry
from .const import notification_key, notification_keys, notification_labels
from .coordinator import MieleLanCoordinator
from .entity import MieleLanEntity, async_setup_appliance_entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleLanConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    def _entities(coord: MieleLanCoordinator) -> list[MieleLanNotificationEvent]:
        add = _late_entity_adder(coord, async_add_entities)
        add()
        entry.async_on_unload(coord.async_add_listener(add))
        return []

    async_setup_appliance_entities(hass, entry, async_add_entities, _entities)


def _late_entity_adder(
    coord: MieleLanCoordinator, async_add_entities: AddEntitiesCallback
) -> Callable[[], None]:
    """Add the entity once 2/131 has answered, which needs a dishwasher on;
    a CM7 has its list from setup."""
    added = False

    @callback
    def _add() -> None:
        nonlocal added
        if added or coord.data.notifications is None:
            return
        added = True
        async_add_entities([MieleLanNotificationEvent(coord)])

    return _add


class MieleLanNotificationEvent(MieleLanEntity, EventEntity):
    """One event per notification that was not in the previous read.

    A notification that is still showing when Home Assistant starts fires
    again: nothing tells it apart from a new one, and a repeated event is
    the smaller harm than a missed "add salt". A CM7's event type names what
    the app's CM7 table means by an id, not necessarily the panel text.
    """

    _attr_translation_key = "notification"

    def __init__(self, coordinator: MieleLanCoordinator) -> None:
        super().__init__(coordinator, "notification")
        self._shown: frozenset[int] = frozenset()
        self._cm7 = coordinator.is_cm7
        self._labels = notification_labels(self._cm7)
        self._attr_event_types = notification_keys(self._labels)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # The read that created this entity may already carry a notification.
        self._fire_new()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._fire_new()
        super()._handle_coordinator_update()

    def _fire_new(self) -> None:
        notifications = self.coordinator.data.notifications
        active = notifications.info_ids
        if self._cm7:
            active += notifications.query_ids
        for info_id in active:
            if info_id not in self._shown:
                self._trigger_event(notification_key(info_id, self._labels), {"id": info_id})
                self.async_write_ha_state()
        self._shown = frozenset(active)
