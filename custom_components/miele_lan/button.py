"""Miele@LAN buttons — only entries that don't have a more natural
on/off representation as a switch / light.

* `wake`          — devices with deep-standby. Sends DeviceAction:2 to
  pull the device back to a remote-controllable state.
* `stop_program`  — oven-family. Sends a GLOBAL_USER_REQ chosen as the app
  does: for a started programme the first gentle stop request the oven
  offers in its DeviceContext, otherwise STOP, then answers the cancel
  question a started oven may ask (see `MieleLanClient.stop_program`).
* `start_process`, `stop_process` — laundry + dishwasher
  (START_STOP_PROCESS_FAMILY). Send `ProcessAction` via `PUT /State`
  instead of DOP2 — the only control surface on appliances whose firmware
  blocks DOP2 writes outright (HTTP 404 on every leaf). Ovens are excluded:
  DOP1 ovens hardcode Start as unavailable and DOP2 ovens use the existing
  `stop_program` instead, mirroring exactly what the official app itself
  offers over `/State` per appliance family.
* `pause_process`, `resume_process` — dishwasher only. Resume has no
  dedicated opcode; it resends Start (see `MieleLanClient.resume_process`).
  Laundry's own `/State` source never offers Pause/Resume at all.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MieleLanConfigEntry
from .const import (
    DISHWASHER_FAMILY,
    OVEN_FAMILY,
    PROCESS_ACTION_PAUSE,
    PROCESS_ACTION_START,
    PROCESS_ACTION_STOP,
    START_STOP_PROCESS_FAMILY,
    WAKEABLE_FAMILY,
    MieleAppliance,
)
from .coordinator import MieleLanCoordinator
from .entity import MieleLanEntity, async_setup_appliance_entities


@dataclass(frozen=True, kw_only=True)
class MieleLanButtonDescription(ButtonEntityDescription):
    press_fn: Callable[[MieleLanCoordinator], Awaitable[Any]]


@dataclass(frozen=True, kw_only=True)
class MieleLanButtonDef:
    types: tuple[MieleAppliance, ...]
    description: MieleLanButtonDescription


def _process_action_press(action: int) -> Callable[[MieleLanCoordinator], Awaitable[Any]]:
    async def press(coordinator: MieleLanCoordinator) -> None:
        state = coordinator.data.state if coordinator.data else None
        await coordinator.client.send_process_action(
            action, device_type=coordinator.device_type, precondition_state=state
        )

    return press


async def _stop_program_press(coordinator: MieleLanCoordinator) -> None:
    state = coordinator.data.state if coordinator.data else None
    await coordinator.client.stop_program(state)


BUTTONS: tuple[MieleLanButtonDef, ...] = (
    MieleLanButtonDef(
        types=WAKEABLE_FAMILY,
        description=MieleLanButtonDescription(
            key="wake",
            translation_key="wake",
            press_fn=lambda coord: coord.client.wake(),
        ),
    ),
    MieleLanButtonDef(
        types=OVEN_FAMILY,
        description=MieleLanButtonDescription(
            key="stop_program",
            translation_key="stop_program",
            press_fn=_stop_program_press,
        ),
    ),
    MieleLanButtonDef(
        types=START_STOP_PROCESS_FAMILY,
        description=MieleLanButtonDescription(
            key="start_process",
            translation_key="start_process",
            press_fn=_process_action_press(PROCESS_ACTION_START),
        ),
    ),
    MieleLanButtonDef(
        types=START_STOP_PROCESS_FAMILY,
        description=MieleLanButtonDescription(
            key="stop_process",
            translation_key="stop_process",
            press_fn=_process_action_press(PROCESS_ACTION_STOP),
        ),
    ),
    MieleLanButtonDef(
        types=DISHWASHER_FAMILY,
        description=MieleLanButtonDescription(
            key="pause_process",
            translation_key="pause_process",
            press_fn=_process_action_press(PROCESS_ACTION_PAUSE),
        ),
    ),
    MieleLanButtonDef(
        types=DISHWASHER_FAMILY,
        description=MieleLanButtonDescription(
            key="resume_process",
            translation_key="resume_process",
            press_fn=_process_action_press(PROCESS_ACTION_START),
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleLanConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    def _entities(coord: MieleLanCoordinator) -> list[MieleLanButton]:
        dt = coord.device_type
        return [MieleLanButton(coord, d.description) for d in BUTTONS if dt in d.types]

    async_setup_appliance_entities(hass, entry, async_add_entities, _entities)


class MieleLanButton(MieleLanEntity, ButtonEntity):
    entity_description: MieleLanButtonDescription

    def __init__(
        self,
        coordinator: MieleLanCoordinator,
        description: MieleLanButtonDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    async def async_press(self) -> None:
        await self.entity_description.press_fn(self.coordinator)
        await self.coordinator.async_request_refresh()
