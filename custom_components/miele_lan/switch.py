"""Miele@LAN switches — per-device-type filtered.

* **Power** (oven-family / dishwasher / laundry / coffee-system / etc.) maps
  `Status != 1 (Off)` ↔ `MieleLanClient.set_power`, which writes DOP2 leaf
  2/1586 (appliance state) the way the official app does, falling back to
  the GLOBAL_USER_REQ SWITCH_ON / SWITCH_OFF opcodes. Dop1-capable hoods
  are excluded — see `const.wants_power_switch`. Washers and dryers get it
  only once DOP2 2/1585 has answered, see
  `MieleLanCoordinator.device_context_answered`, or at once when the entity
  registry already holds their switch from an earlier run.

* **DryCare 40** (tumble dryer): the extra in slot 10 of DOP2 2/1574,
  available while the selected programme offers it, set through 2/1577.

Cooling-family SuperCool/SuperFreeze are NOT switches — see binary_sensor.py.
Confirmed 2026-05-22: the K7000 / EK057* fridge firmware blocks LAN writes
unconditionally (RE'd against KF 7772 B; cross-checked against Miele's own
docs which state MobileStart for cooling appliances is permanently on and
non-toggleable, and against the astrandb/miele maintainer who confirms even
the cloud 3rd-party API treats SuperCool/SuperFreeze as read-only).

Light is **not** a switch here — it's a proper HA `light` entity (see
`light.py`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from homeassistant.components.switch import (
    SwitchDeviceClass,
    SwitchEntity,
    SwitchEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MieleLanConfigEntry
from .api import MieleLanClient
from .const import (
    DOMAIN,
    DRYCARE_40_SLOT,
    LAUNDRY_FAMILY,
    POWERABLE_FAMILY,
    MieleAppliance,
    usable_status,
    wants_power_switch,
)
from .coordinator import MieleLanCoordinator
from .entity import (
    MieleLanEntity,
    ReadLog,
    async_setup_appliance_entities,
    check_laundry_selection_status,
    dryer_options_adder,
    late_entity_adder,
)


# Off as in the app's SwitchOnAction.IsApplianceOnObservable: Status 1 (off),
# 8 (failure) and 255 (not connected). Status 0 is reserved in the app's enum
# and has not been observed, so it leaves the switch unknown.
_POWER_OFF_STATUSES = frozenset({1, 8, 255})


def _power_is_on(state: dict[str, Any]) -> bool | None:
    status = usable_status(state)
    if status is None:
        return None
    return status not in _POWER_OFF_STATUSES


@dataclass(frozen=True, kw_only=True)
class MieleLanSwitchDescription(SwitchEntityDescription):
    is_on_fn: Callable[[dict[str, Any]], bool | None]
    turn_on_fn: Callable[[MieleLanClient], Awaitable[Any]]
    turn_off_fn: Callable[[MieleLanClient], Awaitable[Any]]


@dataclass(frozen=True, kw_only=True)
class MieleLanSwitchDef:
    types: tuple[MieleAppliance, ...]
    description: MieleLanSwitchDescription


SWITCH_TYPES: tuple[MieleLanSwitchDef, ...] = (
    # Power (panel on/off) — oven family + dishwasher + coffee + hood + dish-warmer
    MieleLanSwitchDef(
        types=POWERABLE_FAMILY,
        description=MieleLanSwitchDescription(
            key="power",
            translation_key="power_switch",
            device_class=SwitchDeviceClass.SWITCH,
            is_on_fn=_power_is_on,
            turn_on_fn=lambda c: c.set_power(True),
            turn_off_fn=lambda c: c.set_power(False),
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleLanConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    def _entities(coord: MieleLanCoordinator) -> list[MieleLanSwitch]:
        dt = coord.device_type
        if coord.dryer_options_supported:
            entry.async_on_unload(
                coord.async_add_listener(
                    dryer_options_adder(coord, async_add_entities, MieleLanDryCareSwitch)
                )
            )
        entities: list[MieleLanSwitch] = []
        for d in SWITCH_TYPES:
            if dt not in d.types or not wants_power_switch(
                dt, hood_dop1_supported=coord.hood_dop1_supported
            ):
                continue
            if (
                dt in LAUNDRY_FAMILY
                and not coord.device_context_answered
                and not _registered(hass, f"{coord.client.route}_{d.description.key}")
            ):
                # A washer or dryer is not woken for 2/1585 (#65), so one
                # asleep at setup gets its switch once the leaf answers.
                entry.async_on_unload(
                    coord.async_add_listener(
                        late_entity_adder(
                            async_add_entities,
                            lambda: coord.device_context_answered,
                            lambda d=d: [MieleLanSwitch(coord, d.description)],
                        )
                    )
                )
                continue
            entities.append(MieleLanSwitch(coord, d.description))
        return entities

    async_setup_appliance_entities(hass, entry, async_add_entities, _entities)


def _registered(hass: HomeAssistant, unique_id: str) -> bool:
    """Whether the entity registry holds this switch from an earlier run.

    A washer or dryer that got its Power switch once has answered 2/1585.
    Without this, after a restart it would have no switch until it is next
    switched on by hand and 2/1585 is read again, up to ten minutes later,
    so it could not be switched on from Home Assistant.
    """
    return er.async_get(hass).async_get_entity_id("switch", DOMAIN, unique_id) is not None


class MieleLanSwitch(MieleLanEntity, SwitchEntity):
    entity_description: MieleLanSwitchDescription

    def __init__(
        self,
        coordinator: MieleLanCoordinator,
        description: MieleLanSwitchDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        if not self.coordinator.data:
            return None
        return self._miele_read(
            self.entity_description.is_on_fn, self.coordinator.data.state, ReadLog.ERROR
        )

    async def _switch(self, on: bool) -> None:
        description = self.entity_description
        if description.key == "power" and self.coordinator.power_dop1_supported:
            await self.coordinator.client.set_power_dop1(on)
        elif on:
            await description.turn_on_fn(self.coordinator.client)
        else:
            await description.turn_off_fn(self.coordinator.client)
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._switch(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._switch(False)


class MieleLanDryCareSwitch(MieleLanEntity, SwitchEntity):
    """DryCare 40 of a dryer's selected programme.

    Available only while DOP2 2/1574 lists its slot as offered for the
    selected programme; switching writes the slot's Bool in 2/1577.
    """

    entity_description = SwitchEntityDescription(
        key="drycare_40",
        translation_key="drycare_40",
    )

    def __init__(self, coordinator: MieleLanCoordinator) -> None:
        super().__init__(coordinator, "drycare_40")

    def _extras(self) -> dict[int, bool]:
        options = self.coordinator.data.dryer_options
        return options.extras if options else {}

    @property
    def available(self) -> bool:
        return super().available and DRYCARE_40_SLOT in self._extras()

    @property
    def is_on(self) -> bool | None:
        return self._extras().get(DRYCARE_40_SLOT)

    async def _set(self, on: bool) -> None:
        check_laundry_selection_status(self.coordinator)
        await self.coordinator.client.set_dryer_option(extra=(DRYCARE_40_SLOT, on))
        await self.coordinator.async_refresh_after_laundry_write()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)
