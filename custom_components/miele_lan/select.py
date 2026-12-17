"""Miele@LAN select entities.

- Hood fan run-on time (Nachlaufzeit): how long the extraction fan keeps
  running after it's switched off. Written over Dop1 (see const.py); the
  appliance offers exactly the discrete values in `RUN_ON_TIME_MINUTES`.
- Programme (dishwasher, washing machine, washer-dryer, tumble dryer): the
  programmes the appliance lists in DOP2 2/1584, selected through 2/1577
  without starting anything (#61).
- Drying step (tumble dryer): the steps the selected programme allows, from
  DOP2 2/1574, set through 2/1577.
"""

from __future__ import annotations

from typing import Callable

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MieleLanConfigEntry
from .const import (
    DISHWASHER_FAMILY,
    DRYING_STEP_BITS,
    PROGRAM_SELECTABLE_STATUSES,
    RUN_ON_TIME_MINUTES,
)
from .coordinator import MieleLanCoordinator
from .entity import (
    MieleLanEntity,
    async_setup_appliance_entities,
    check_laundry_selection_status,
    dryer_options_adder,
    late_entity_adder,
)
from .program_names import DISHWASHER_NEW
from .sensor import program_id_name

# "off" plus one option per nonzero run-on time, e.g. "5_min", "15_min".
RUN_ON_OPTIONS: dict[str, int] = {
    ("off" if m == 0 else f"{m}_min"): m for m in RUN_ON_TIME_MINUTES
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleLanConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    def _entities(coord: MieleLanCoordinator) -> list[SelectEntity]:
        entities: list[SelectEntity] = []
        if coord.hood_dop1_supported:
            entities.append(MieleLanFanRunOnSelect(coord))
        if coord.dryer_options_supported:
            entry.async_on_unload(
                coord.async_add_listener(
                    dryer_options_adder(coord, async_add_entities, MieleLanDryingStepSelect)
                )
            )
        if not coord.program_select_supported:
            return entities
        if coord.data.program_list:
            entities.append(MieleLanProgramSelect(coord))
        else:
            entry.async_on_unload(
                coord.async_add_listener(_program_select_adder(coord, async_add_entities))
            )
        return entities

    async_setup_appliance_entities(hass, entry, async_add_entities, _entities)


def _program_select_adder(
    coord: MieleLanCoordinator, async_add_entities: AddEntitiesCallback
) -> Callable[[], None]:
    """Add the programme select once 2/1584 has been read after setup."""
    return late_entity_adder(
        async_add_entities,
        lambda: bool(coord.data.program_list),
        lambda: [MieleLanProgramSelect(coord)],
    )


def program_option(program_id: int) -> str:
    """The option for a dishwasher programme id: its name, or the bare id
    when unnamed."""
    return DISHWASHER_NEW.get(program_id, str(program_id))


class MieleLanFanRunOnSelect(MieleLanEntity, SelectEntity):
    """Hood fan run-on time.

    The appliance doesn't report this setting back in /State and the Dop1
    read path only covers Programmierfunktionen, so the entity is optimistic:
    it shows the last value written from Home Assistant, and stays unknown
    until something sets it.
    """

    entity_description = SelectEntityDescription(
        key="fan_run_on_time",
        translation_key="fan_run_on_time",
    )
    _attr_options = list(RUN_ON_OPTIONS)

    def __init__(self, coordinator: MieleLanCoordinator) -> None:
        super().__init__(coordinator, "fan_run_on_time")
        self._attr_current_option: str | None = None

    async def async_select_option(self, option: str) -> None:
        await self._async_hood_write(
            self.coordinator.client.set_fan_run_on_time(RUN_ON_OPTIONS[option])
        )
        self._attr_current_option = option
        self.async_write_ha_state()


class MieleLanProgramSelect(MieleLanEntity, SelectEntity):
    """Programme of a dishwasher, washing machine or dryer, from the
    appliance's own programme list.

    Options are the ids in DOP2 2/1584, read once while the appliance is
    awake, so only appliances on the newer protocol have this entity. A
    dishwasher names them from its newer-protocol table, a washer or dryer
    as its Programme sensor does. The current option follows
    /State.ProgramID, matched by name, since /State and 2/1584 may number
    the same programme differently. Selecting never starts the programme.
    """

    entity_description = SelectEntityDescription(
        key="program",
        translation_key="program",
    )

    def __init__(self, coordinator: MieleLanCoordinator) -> None:
        super().__init__(coordinator, "program")
        self._dishwasher = coordinator.device_type in DISHWASHER_FAMILY
        program_list = coordinator.data.program_list or []
        self._ids_by_option = {self._option(i): i for i in program_list}
        self._attr_options = list(self._ids_by_option)

    def _option(self, program_id: int) -> str:
        if self._dishwasher:
            return program_option(program_id)
        return program_id_name(self.coordinator, program_id) or str(program_id)

    @property
    def current_option(self) -> str | None:
        program_id = self.coordinator.data.state.get("ProgramID")
        if not isinstance(program_id, int) or isinstance(program_id, bool):
            return None
        option = self._option(program_id)
        return option if option in self._ids_by_option else None

    async def async_select_option(self, option: str) -> None:
        if not self._dishwasher:
            check_laundry_selection_status(self.coordinator)
            await self.coordinator.client.select_program(self._ids_by_option[option])
            await self.coordinator.async_refresh_after_laundry_write()
            return
        status = self.coordinator.data.state.get("Status")
        if status not in PROGRAM_SELECTABLE_STATUSES:
            raise HomeAssistantError(
                "A programme can only be selected while the dishwasher is on "
                f"and not running (Status={status})."
            )
        await self.coordinator.client.select_program(self._ids_by_option[option])
        await self.coordinator.async_request_refresh()


def drying_step_option(bit: int) -> str:
    """The option for a drying step bit: its name, or the bare bit value."""
    return DRYING_STEP_BITS.get(bit, str(bit))


class MieleLanDryingStepSelect(MieleLanEntity, SelectEntity):
    """Drying step of a dryer's selected programme.

    Options are the steps DOP2 2/1574 says the programme allows, driest
    first; the current option is the step the dryer uses, which an extra
    such as DryCare 40 can change from the one chosen. Unavailable while
    the dryer reports no options (off, or a programme without steps).
    """

    entity_description = SelectEntityDescription(
        key="drying_step",
        translation_key="drying_step",
    )

    def __init__(self, coordinator: MieleLanCoordinator) -> None:
        super().__init__(coordinator, "drying_step")

    def _bits(self) -> list[int]:
        options = self.coordinator.data.dryer_options
        mask = options.drying_steps if options else 0
        return [1 << i for i in reversed(range(16)) if mask & (1 << i)]

    @property
    def available(self) -> bool:
        return super().available and bool(self._bits())

    @property
    def options(self) -> list[str]:
        return [drying_step_option(bit) for bit in self._bits()]

    @property
    def current_option(self) -> str | None:
        options = self.coordinator.data.dryer_options
        if options is None or options.drying_step is None:
            return None
        return drying_step_option(options.drying_step)

    async def async_select_option(self, option: str) -> None:
        check_laundry_selection_status(self.coordinator)
        bit = next(b for b in self._bits() if drying_step_option(b) == option)
        await self.coordinator.client.set_dryer_option(drying_step=bit)
        await self.coordinator.async_refresh_after_laundry_write()
