"""Miele@LAN sensors — per-device-type filtered.

Each entity in SENSOR_TYPES declares which MieleAppliance values it applies
to. At setup we iterate coordinators × sensor types and emit only the
intersection — so an oven gets cavity/core temperatures, a fridge gets
multi-zone temperatures, a dryer gets program/phase/remaining-time, etc.
"""

from __future__ import annotations

import datetime as _dt
import time
from dataclasses import dataclass
from typing import Any, Callable

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MieleLanConfigEntry
from . import enums
from .extended_state import (
    EXTRACTOR_SPEED_LABELS,
    hob_zone_count,
    is_dop1_dishwasher_extended_state,
    is_dop1_hood_extended_state,
    parse_dop1_dishwasher_energy_kwh,
    parse_dop1_dishwasher_water_litres,
    parse_dop1_hood_charcoal_filter_percent,
    parse_dop1_hood_grease_filter_percent,
    parse_dop1_oven_cavity_temperature,
    parse_dop1_oven_core_temperature,
    parse_dop1_washer_energy_kwh,
    parse_dop1_washer_water_litres,
    parse_hob_extended_state,
    parse_kmda7876_extractor_speed,
)
from .const import (
    COOLING_FAMILY,
    CYCLE_FAMILY,
    DISHWASHER_FAMILY,
    DOP1_DISHWASHER_TYPES,
    DRYER_TYPES,
    HOB_FAMILY,
    LAUNDRY_FAMILY,
    OVEN_FAMILY,
    PROCESS_ACTION_PAUSE,
    PROCESS_ACTION_START,
    PROCESS_ACTION_STOP,
    STATUS_IN_USE,
    STATUS_OFF,
    STATUS_PAUSE,
    STATUS_PROGRAM_ENDED,
    TWINDOS_TYPES,
    WASHER_TYPES,
    WINE_FAMILY,
    MieleAppliance,
    is_idle_state,
    notification_key,
    notification_keys,
    notification_labels,
    parse_minutes_field as _minutes,
    remote_enable_slot,
    usable_status,
)
from .coordinator import (
    AVERAGE_POWER_STALE_AFTER,
    MieleLanCoordinator,
    MieleLanData,
    appliance_type,
    model_name,
)
from .dop2 import cycle_consumption_advertised
from .entity import MieleLanEntity, ReadLog, async_setup_appliance_entities, registered
from .program_names import is_cm7, program_id_table, program_phase_table


# Per-device-type ProgramID and ProgramPhase tables.  Keyed by MieleAppliance.
_PROGRAM_ID_BY_TYPE: dict[MieleAppliance, dict[int, str]] = {
    MieleAppliance.WASHING_MACHINE: enums.WashingMachineProgramId,
    MieleAppliance.WASHING_MACHINE_SEMI_PROFESSIONAL: enums.WashingMachineProgramId,
    MieleAppliance.WASHING_MACHINE_PROFESSIONAL: enums.WashingMachineProgramId,
    MieleAppliance.TUMBLE_DRYER: enums.TumbleDryerProgramId,
    MieleAppliance.TUMBLE_DRYER_SEMI_PROFESSIONAL: enums.TumbleDryerProgramId,
    MieleAppliance.DRYER_PROFESSIONAL: enums.TumbleDryerProgramId,
    MieleAppliance.WASHER_DRYER: enums.WashingMachineProgramId,
    MieleAppliance.DISHWASHER: enums.DishWasherProgramId,
    MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL: enums.DishWasherProgramId,
    MieleAppliance.DISHWASHER_PROFESSIONAL: enums.DishWasherProgramId,
    MieleAppliance.OVEN: enums.OvenProgramId,
    MieleAppliance.OVEN_MICROWAVE: enums.OvenProgramId,
    MieleAppliance.STEAM_OVEN: enums.OvenProgramId,
    MieleAppliance.STEAM_OVEN_COMBI: enums.OvenProgramId,
    MieleAppliance.STEAM_OVEN_MICRO: enums.SteamOvenMicroProgramId,
    MieleAppliance.STEAM_OVEN_MK2: enums.OvenProgramId,
    MieleAppliance.DIALOG_OVEN: enums.OvenProgramId,
    MieleAppliance.MICROWAVE: enums.OvenProgramId,
}

_PROGRAM_PHASE_BY_TYPE: dict[MieleAppliance, dict[int, str]] = {
    MieleAppliance.WASHING_MACHINE: enums.ProgramPhaseWashingMachine,
    MieleAppliance.WASHING_MACHINE_SEMI_PROFESSIONAL: enums.ProgramPhaseWashingMachine,
    MieleAppliance.WASHING_MACHINE_PROFESSIONAL: enums.ProgramPhaseWashingMachine,
    MieleAppliance.TUMBLE_DRYER: enums.ProgramPhaseTumbleDryer,
    MieleAppliance.TUMBLE_DRYER_SEMI_PROFESSIONAL: enums.ProgramPhaseTumbleDryer,
    MieleAppliance.DRYER_PROFESSIONAL: enums.ProgramPhaseTumbleDryer,
    MieleAppliance.WASHER_DRYER: enums.ProgramPhaseWasherDryer,
    MieleAppliance.DISHWASHER: enums.ProgramPhaseDishwasher,
    MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL: enums.ProgramPhaseDishwasher,
    MieleAppliance.DISHWASHER_PROFESSIONAL: enums.ProgramPhaseDishwasher,
    MieleAppliance.OVEN: enums.ProgramPhaseOven,
    MieleAppliance.OVEN_MICROWAVE: enums.ProgramPhaseMicrowaveOvenCombo,
    MieleAppliance.STEAM_OVEN: enums.ProgramPhaseSteamOven,
    MieleAppliance.STEAM_OVEN_COMBI: enums.ProgramPhaseSteamOvenCombi,
    MieleAppliance.STEAM_OVEN_MICRO: enums.ProgramPhaseSteamOvenMicro,
    MieleAppliance.STEAM_OVEN_MK2: enums.ProgramPhaseSteamOven,
    MieleAppliance.DIALOG_OVEN: enums.ProgramPhaseOven,
    MieleAppliance.MICROWAVE: enums.ProgramPhaseMicrowave,
}


def _lookup_for_type(table_map: dict[MieleAppliance, dict[int, str]],
                     state: dict[str, Any],
                     field: str,
                     device_type: MieleAppliance,
                     overrides: dict[int, str] | None = None) -> str | None:
    table = table_map.get(device_type)
    if not table:
        return None
    v = state.get(field)
    if not isinstance(v, int):
        return None
    if overrides and v in overrides:
        return overrides[v]
    return table.get(v) or str(v)

# Model specific ProgramID names that take precedence over the shared tables.
_MODEL_PROGRAM_ID: dict[str, dict[int, str]] = {
    "H6800BMX": enums.H6800BMXProgramId,
    "DGC6860D": enums.DGC6860DProgramId,
    "H6860BP": enums.H6860BPProgramId,
    "TMR840WP": enums.TMR840WPProgramId,
}


def program_id_name(coordinator: MieleLanCoordinator, program_id: Any) -> str | None:
    """The name of a ProgramID on this appliance: a model table first, then
    the table of its protocol generation, then the one of its type. An
    unnamed id comes back as the bare number."""
    model = model_name(coordinator.data.ident)
    device_type = coordinator.device_type
    table = program_id_table(device_type, coordinator.protocol_version, model)
    return _lookup_for_type(
        {device_type: table} if table else _PROGRAM_ID_BY_TYPE,
        {"ProgramID": program_id}, "ProgramID", device_type, _MODEL_PROGRAM_ID.get(model),
    )


def _program_name(coordinator: MieleLanCoordinator, state: dict[str, Any]) -> str | None:
    """The name of /State.ProgramID, see `program_id_name`."""
    return program_id_name(coordinator, state.get("ProgramID"))


def _phase_name(coordinator: MieleLanCoordinator, state: dict[str, Any]) -> str | None:
    """The name of /State.ProgramPhase: the table of this model's family
    first, then the one of its type. An unnamed phase is the bare number."""
    device_type = coordinator.device_type
    table = program_phase_table(
        device_type, coordinator.protocol_version, model_name(coordinator.data.ident)
    )
    return _lookup_for_type(
        {device_type: table} if table else _PROGRAM_PHASE_BY_TYPE,
        state, "ProgramPhase", device_type,
    )


def _shows_program(coordinator: MieleLanCoordinator) -> bool:
    """Coffee machines only get programme and phase where their names are known."""
    device_type = coordinator.device_type
    return device_type in CYCLE_FAMILY or is_cm7(
        device_type, coordinator.protocol_version, model_name(coordinator.data.ident)
    )


ALL_TYPES: tuple[MieleAppliance, ...] = tuple(MieleAppliance)

# --- enum lookups (translation-key values) -----------------------------------
STATUS_LABELS = enums.StateStatus
PROGRAM_TYPE_LABELS = enums.StateProgramType
PROCESS_ACTION_LABELS = {
    0: "no_action",
    PROCESS_ACTION_START: "start",
    PROCESS_ACTION_STOP: "stop",
    PROCESS_ACTION_PAUSE: "pause",
}
DEVICE_ACTION_LABELS = {0: "no_action", 1: "start_remote", 2: "wake_up", 3: "go_to_standby"}
STANDBY_STATE_LABELS = {
    0: "unknown",
    1: "network_idle",
    2: "deep_standby",
    3: "going_to_standby",
    4: "switch_on_not_possible",
}
SYNC_STATE_LABELS = {0: "unknown", 1: "synced", 2: "out_of_sync"}
REMOTE_LABELS = {0: "disabled", 7: "enabled_but_not_possible", 15: "full"}


def _remote_label(value: Any) -> str | None:
    if not isinstance(value, int):
        return None
    return REMOTE_LABELS.get(value, "unknown")


def _enum(state: dict[str, Any], key: str, labels: dict[int, str]) -> str | None:
    v = state.get(key)
    if not isinstance(v, int):
        return None
    return labels.get(v) or str(v)


def _enum_option(state: dict[str, Any], key: str, labels: dict[int, str]) -> str | None:
    """Like _enum but for ENUM-class sensors: unmapped firmware codes return "unknown"
    instead of str(v), keeping the returned value always within the declared options list.
    Firmware variants emitting undocumented codes are a genuine I/O-boundary case."""
    v = state.get(key)
    if not isinstance(v, int):
        return None
    return labels.get(v, "unknown")


# On the newer protocol drying step 7 is Hygiene dry, in the app's table and
# on a TWH780WP. Older dryers keep Smoothing until one says otherwise.
_DRYING_STEPS_NEW_PROTOCOL = enums.StateDryingStep | {7: "hygiene_dry"}


def _drying_steps(data: MieleLanData) -> dict[int, str]:
    version = (data.ident or {}).get("protocol_version")
    if str(version) in ("3", "4"):
        return _DRYING_STEPS_NEW_PROTOCOL
    return enums.StateDryingStep


def _gated(getter: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
    def fn(state: dict[str, Any]) -> Any:
        if is_idle_state(state):
            return None
        return getter(state)
    return fn


def _hob_plate_label(code: Any, doubled: bool) -> str | None:
    """Label a raw power code the way the app does.

    On a hob without power-level doubling code n is the whole level n, which
    the half-step table holds at 2n - 1; codes past 12 have no level there.
    """
    if not doubled and isinstance(code, int) and 1 <= code <= 23:
        return enums.HobPlateStep[2 * code - 1] if code <= 12 else None
    return enums.HobPlateStep.get(code)


def _hob_plate_step(state: dict[str, Any], zone: int) -> str | None:
    """Resolve a hob zone's display value, preferring Booster over Level.

    Mirrors the APK's `MapPowerlevelToLevel`: if `Booster` is non-zero, the
    UI labels it `Boost I` / `Boost II` / `Boost III`; otherwise the base
    `PlateStep` is shown via `HobPlateStep`. On newer K-modules (KM7576 /
    EK039W) the booster lives in `ExtendedState` and *not* in `PlateStep`,
    so this dual lookup is the only way to surface boost over LAN.
    """
    ext = parse_hob_extended_state(state.get("ExtendedState"))
    doubled = ext.power_levels_doubled if ext else True
    if ext and zone < len(ext.zones):
        if ext.zones[zone].booster:
            return f"boost_{ext.zones[zone].booster}"
        # KM8684 omits PlateStep from /State and exposes the same raw
        # power/residual-heat codes in ExtendedState instead.
        plate = state.get("PlateStep")
        if not isinstance(plate, list) or zone >= len(plate):
            return _hob_plate_label(ext.zones[zone].power_level, doubled)

    plate = state.get("PlateStep") or []
    if zone >= len(plate):
        return None
    return _hob_plate_label(plate[zone], doubled)


def _hob_remaining_heat(state: dict[str, Any], zone: int) -> str | None:
    """Read residual heat from /State, falling back to ExtendedState."""
    remaining = state.get("PlateRemainingHeat")
    if isinstance(remaining, list) and zone < len(remaining):
        return enums.HobRemainingHeat.get(remaining[zone])

    ext = parse_hob_extended_state(state.get("ExtendedState"))
    if ext and zone < len(ext.zones):
        raw = ext.zones[zone].power_level
        return enums.RESIDUAL_HEAT_LEVELS.get(raw, "none" if 0 <= raw <= 23 else None)
    return None


def _hob_remaining_minutes(state: dict[str, Any], zone: int) -> int | None:
    """Read a hob zone timer, falling back to ExtendedState."""
    remaining = state.get("PlateRemainingMinutes")
    if isinstance(remaining, list) and zone < len(remaining):
        value = remaining[zone]
        return value if isinstance(value, int) and value > 0 else None

    ext = parse_hob_extended_state(state.get("ExtendedState"))
    if ext and zone < len(ext.zones):
        value = ext.zones[zone].duration_minutes
        return value if value > 0 else None
    return None


def _temp_or_none(temps: Any, idx: int, *, divisor: int = 100) -> int | float | None:
    """Read the i-th element of /State.Temperature (or .TargetTemperature).
    Returns None for the sentinels `-32768` (unsupported) and `-32767`
    (cooling zone switched off)."""
    if not isinstance(temps, list) or idx >= len(temps):
        return None
    v = temps[idx]
    if not isinstance(v, int) or v in (-32768, -32767):
        return None
    return v / divisor if divisor > 1 else v


def _oven_cavity_temperature(data: MieleLanData) -> int | float | None:
    """/State.Temperature first, then the protocol-2 oven ExtendedState layout.

    A protocol-2 oven can report the -32768 sentinel in /State.Temperature
    while the cavity temperature is in its ExtendedState, where the app reads
    it. Newer protocols do not use that layout, so they do not fall back.
    """
    value = _temp_or_none(data.state.get("Temperature"), 0)
    if value is not None:
        return value
    if str((data.ident or {}).get("protocol_version")) != "2":
        return None
    return parse_dop1_oven_cavity_temperature(data.state.get("ExtendedState"))


def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _progress_percent(state: dict[str, Any]) -> int | None:
    """elapsed / (elapsed + remaining), full at programme end.

    The app's laundry GetProgress (WMV960.cs:7851) and oven progress
    (Oven DOP1.cs:6077, DOP1.1.cs:4697) compute it this way from /State.
    """
    status = state.get("Status")
    if status == STATUS_PROGRAM_ENDED:
        return 100
    if status not in (STATUS_IN_USE, STATUS_PAUSE):
        return None
    elapsed = _minutes(state.get("ElapsedTime"))
    remaining = _minutes(state.get("RemainingTime"))
    if elapsed is None or remaining is None or elapsed + remaining == 0:
        return None
    return round(elapsed * 100 / (elapsed + remaining))


def _energy_consumption(data: MieleLanData) -> float | None:
    """Cycle energy in kWh from the appliance's ExtendedState layout.

    The sensor only exists for a dishwasher or a washing machine on the old
    protocol, see the two consumption gates on the coordinator.
    """
    extended = data.state.get("ExtendedState")
    if appliance_type(data.ident) in DOP1_DISHWASHER_TYPES:
        return parse_dop1_dishwasher_energy_kwh(extended)
    return parse_dop1_washer_energy_kwh(extended)


def _water_consumption(data: MieleLanData) -> float | None:
    """Cycle water in litres, picked like `_energy_consumption`."""
    extended = data.state.get("ExtendedState")
    if appliance_type(data.ident) in DOP1_DISHWASHER_TYPES:
        return parse_dop1_dishwasher_water_litres(extended)
    return parse_dop1_washer_water_litres(extended)


def _oven_core_temperature(data: MieleLanData) -> int | float | None:
    """/State.Temperature[1] first, then the protocol-2 oven food probe in ExtendedState.

    Same protocol gate as the cavity temperature.
    """
    value = _temp_or_none(data.state.get("Temperature"), 1)
    if value is not None:
        return value
    if str((data.ident or {}).get("protocol_version")) != "2":
        return None
    return parse_dop1_oven_core_temperature(data.state.get("ExtendedState"))


FINISH_TIME_WOBBLE = _dt.timedelta(minutes=1)


def _finish_time(state: dict[str, Any]) -> _dt.datetime | None:
    """now + delayed start + remaining, as the app's laundry EndTime (WMV960.cs:5177).

    Floored to the minute: /State only resolves minutes, so seconds would
    only make the timestamp jitter between polls.
    """
    if is_idle_state(state):
        return None
    remaining = _minutes(state.get("RemainingTime"))
    if not remaining:
        return None
    delay = _minutes(state.get("StartTime")) or 0
    return (_utcnow() + _dt.timedelta(minutes=delay + remaining)).replace(
        second=0, microsecond=0
    )


# --- entity descriptions ------------------------------------------------------

@dataclass(frozen=True, kw_only=True)
class MieleLanSensorDescription(SensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], Any]
    required_state_key: str | None = None
    # Optional reader that also sees /Ident, for values whose layout depends on
    # the model. Takes precedence over value_fn.
    data_value_fn: Callable[[MieleLanData], Any] | None = None


@dataclass(frozen=True, kw_only=True)
class MieleLanIdentSensorDescription(SensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], Any]


@dataclass(frozen=True, kw_only=True)
class MieleLanSensorDef:
    types: tuple[MieleAppliance, ...]
    description: MieleLanSensorDescription
    supported_fn: Callable[[MieleLanCoordinator], bool] | None = None


@dataclass(frozen=True, kw_only=True)
class MieleLanIdentSensorDef:
    types: tuple[MieleAppliance, ...]
    description: MieleLanIdentSensorDescription


# --- /State-derived sensors ---------------------------------------------------

SENSOR_TYPES: tuple[MieleLanSensorDef, ...] = (
    MieleLanSensorDef(
        types=HOB_FAMILY,
        description=MieleLanSensorDescription(
            key="extractor_speed",
            translation_key="extractor_speed",
            icon="mdi:fan",
            device_class=SensorDeviceClass.ENUM,
            options=list(EXTRACTOR_SPEED_LABELS.values()),
            value_fn=lambda s: parse_kmda7876_extractor_speed(s.get("ExtendedState")),
        ),
        supported_fn=lambda coord: coord.hob_extractor_speed_supported,
    ),
    # Status — every device
    MieleLanSensorDef(
        types=ALL_TYPES,
        description=MieleLanSensorDescription(
            key="status",
            translation_key="status",
            device_class=SensorDeviceClass.ENUM,
            options=[*sorted(set(STATUS_LABELS.values())), "unknown"],
            value_fn=lambda s: _enum_option(s, "Status", STATUS_LABELS),
        ),
    ),
    # ProgramID / ProgramPhase use *device-type-aware* tables (see
    # _PROGRAM_ID_BY_TYPE and _PROGRAM_PHASE_BY_TYPE above). The value_fn
    # here is just a placeholder — the enum lookup happens in
    # MieleLanProgramSensor.native_value which is selected at setup_entry().
    MieleLanSensorDef(
        types=(*CYCLE_FAMILY, MieleAppliance.COFFEE_SYSTEM),
        description=MieleLanSensorDescription(
            key="program_id",
            translation_key="program_id",
            value_fn=lambda s: s.get("ProgramID"),
        ),
        supported_fn=_shows_program,
    ),
    MieleLanSensorDef(
        types=(*CYCLE_FAMILY, MieleAppliance.COFFEE_SYSTEM),
        description=MieleLanSensorDescription(
            key="program_phase",
            translation_key="program_phase",
            value_fn=lambda s: s.get("ProgramPhase"),
        ),
        supported_fn=_shows_program,
    ),
    MieleLanSensorDef(
        types=CYCLE_FAMILY,
        description=MieleLanSensorDescription(
            key="program_type",
            translation_key="program_type",
            device_class=SensorDeviceClass.ENUM,
            options=[*sorted(set(PROGRAM_TYPE_LABELS.values())), "unknown"],
            value_fn=_gated(lambda s: _enum_option(s, "ProgramType", PROGRAM_TYPE_LABELS)),
        ),
    ),
    # Times — only cycle devices. Gated: while the firmware reports last-cycle
    # values when idle, we hide them to mirror the official app (which shows
    # remaining/elapsed only during Running, and StartAt only when Programmed).
    MieleLanSensorDef(
        types=CYCLE_FAMILY,
        description=MieleLanSensorDescription(
            key="remaining_minutes",
            translation_key="remaining_minutes",
            device_class=SensorDeviceClass.DURATION,
            native_unit_of_measurement=UnitOfTime.MINUTES,
            value_fn=_gated(lambda s: _minutes(s.get("RemainingTime"))),
        ),
    ),
    MieleLanSensorDef(
        types=CYCLE_FAMILY,
        description=MieleLanSensorDescription(
            key="elapsed_minutes",
            translation_key="elapsed_minutes",
            device_class=SensorDeviceClass.DURATION,
            native_unit_of_measurement=UnitOfTime.MINUTES,
            value_fn=_gated(lambda s: _minutes(s.get("ElapsedTime"))),
        ),
    ),
    MieleLanSensorDef(
        types=CYCLE_FAMILY,
        description=MieleLanSensorDescription(
            key="start_in_minutes",
            translation_key="start_in_minutes",
            device_class=SensorDeviceClass.DURATION,
            native_unit_of_measurement=UnitOfTime.MINUTES,
            value_fn=_gated(lambda s: _minutes(s.get("StartTime"))),
        ),
    ),
    MieleLanSensorDef(
        types=CYCLE_FAMILY,
        description=MieleLanSensorDescription(
            key="progress",
            translation_key="progress",
            native_unit_of_measurement=PERCENTAGE,
            value_fn=_progress_percent,
        ),
    ),
    MieleLanSensorDef(
        types=CYCLE_FAMILY,
        description=MieleLanSensorDescription(
            key="finish_time",
            translation_key="finish_time",
            device_class=SensorDeviceClass.TIMESTAMP,
            value_fn=_finish_time,
        ),
    ),
    # Cavity + core temperature — only oven-family
    MieleLanSensorDef(
        types=OVEN_FAMILY,
        description=MieleLanSensorDescription(
            key="cavity_temperature",
            translation_key="cavity_temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            state_class=SensorStateClass.MEASUREMENT,
            value_fn=lambda s: _temp_or_none(s.get("Temperature"), 0),
            data_value_fn=_oven_cavity_temperature,
        ),
    ),
    MieleLanSensorDef(
        types=OVEN_FAMILY,
        description=MieleLanSensorDescription(
            key="core_temperature",
            translation_key="core_temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            state_class=SensorStateClass.MEASUREMENT,
            value_fn=lambda s: _temp_or_none(s.get("Temperature"), 1),
            data_value_fn=_oven_core_temperature,
        ),
    ),
    # TargetTemperature[0] is also the wash-cycle target on laundry appliances
    # (e.g. a 40C wash); reuse the oven sensor rather than duplicating it.
    # _temp_or_none already maps the -32768 sentinel to None, so a dryer or
    # any program with no target temperature shows nothing.
    MieleLanSensorDef(
        types=(*OVEN_FAMILY, *LAUNDRY_FAMILY),
        description=MieleLanSensorDescription(
            key="target_temperature",
            translation_key="target_temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            value_fn=_gated(lambda s: _temp_or_none(s.get("TargetTemperature"), 0)),
        ),
    ),
    MieleLanSensorDef(
        types=OVEN_FAMILY,
        description=MieleLanSensorDescription(
            key="core_target_temperature",
            translation_key="core_target_temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            value_fn=_gated(lambda s: _temp_or_none(s.get("TargetTemperature"), 1)),
        ),
    ),
    # Cooling devices — up to 3 zones (fridge_freezer + wine_cabinet_freezer = up to 3)
    *(
        MieleLanSensorDef(
            types=(*COOLING_FAMILY, *WINE_FAMILY),
            description=MieleLanSensorDescription(
                key=f"temperature_zone_{n}",
                translation_key=f"temperature_zone_{n}",
                device_class=SensorDeviceClass.TEMPERATURE,
                native_unit_of_measurement=UnitOfTemperature.CELSIUS,
                state_class=SensorStateClass.MEASUREMENT,
                value_fn=lambda s, _i=n - 1: _temp_or_none(s.get("Temperature"), _i),
            ),
        )
        for n in (1, 2, 3)
    ),
    *(
        MieleLanSensorDef(
            types=(*COOLING_FAMILY, *WINE_FAMILY),
            description=MieleLanSensorDescription(
                key=f"target_temperature_zone_{n}",
                translation_key=f"target_temperature_zone_{n}",
                device_class=SensorDeviceClass.TEMPERATURE,
                native_unit_of_measurement=UnitOfTemperature.CELSIUS,
                value_fn=lambda s, _i=n - 1: _temp_or_none(s.get("TargetTemperature"), _i),
            ),
        )
        for n in (1, 2, 3)
    ),
    # Diagnostics — everywhere
    MieleLanSensorDef(
        types=ALL_TYPES,
        description=MieleLanSensorDescription(
            key="remote_control",
            translation_key="remote_control",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.ENUM,
            options=[*sorted(set(REMOTE_LABELS.values())), "unknown"],
            required_state_key="RemoteEnable",
            value_fn=lambda s: remote_enable_slot(s, 0, _remote_label, absent=None),
        ),
    ),
    MieleLanSensorDef(
        types=ALL_TYPES,
        description=MieleLanSensorDescription(
            key="standby_state",
            translation_key="standby_state",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.ENUM,
            options=sorted({*STANDBY_STATE_LABELS.values(), "unknown"}),
            required_state_key="StandbyState",
            value_fn=lambda s: _enum_option(s, "StandbyState", STANDBY_STATE_LABELS),
        ),
    ),
    MieleLanSensorDef(
        types=ALL_TYPES,
        description=MieleLanSensorDescription(
            key="process_action",
            translation_key="process_action",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            required_state_key="ProcessAction",
            value_fn=lambda s: _enum(s, "ProcessAction", PROCESS_ACTION_LABELS),
        ),
    ),
    MieleLanSensorDef(
        types=ALL_TYPES,
        description=MieleLanSensorDescription(
            key="device_action",
            translation_key="device_action",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            required_state_key="DeviceAction",
            value_fn=lambda s: _enum(s, "DeviceAction", DEVICE_ACTION_LABELS),
        ),
    ),
    # Sync state — meaningful for oven-family and hob (MealSync)
    MieleLanSensorDef(
        types=(*OVEN_FAMILY, *HOB_FAMILY),
        description=MieleLanSensorDescription(
            key="sync_state",
            translation_key="sync_state",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            required_state_key="SyncState",
            value_fn=lambda s: _enum(s, "SyncState", SYNC_STATE_LABELS),
        ),
    ),
    # Dryer — drying step (extra_dry / normal / iron_dry / …)
    MieleLanSensorDef(
        types=(
            MieleAppliance.TUMBLE_DRYER,
            MieleAppliance.TUMBLE_DRYER_SEMI_PROFESSIONAL,
            MieleAppliance.DRYER_PROFESSIONAL,
            MieleAppliance.WASHER_DRYER,
        ),
        description=MieleLanSensorDescription(
            key="drying_step",
            translation_key="drying_step",
            required_state_key="DryingStep",
            value_fn=_gated(lambda s: _enum(s, "DryingStep", enums.StateDryingStep)),
            data_value_fn=lambda d: _gated(
                lambda s: _enum(s, "DryingStep", _drying_steps(d))
            )(d.state),
        ),
    ),
    # Spin speed — only appliances with a physical spin cycle. A pure tumble
    # dryer never spins, so it's excluded from `types` rather than relying on
    # `required_state_key` alone: that check only looks at key presence, and
    # would leave a permanent 0 rpm entity behind if a dryer's firmware ever
    # serializes the field. required_state_key still guards washing machines
    # whose firmware omits SpinningSpeed entirely. Gated like the cycle-family
    # time sensors — firmware keeps the last cycle's speed cached once idle.
    MieleLanSensorDef(
        types=(
            MieleAppliance.WASHING_MACHINE,
            MieleAppliance.WASHING_MACHINE_SEMI_PROFESSIONAL,
            MieleAppliance.WASHING_MACHINE_PROFESSIONAL,
            MieleAppliance.WASHER_DRYER,
        ),
        description=MieleLanSensorDescription(
            key="spin_speed",
            translation_key="spin_speed",
            native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
            required_state_key="SpinningSpeed",
            value_fn=_gated(lambda s: s.get("SpinningSpeed")),
        ),
    ),
    # Cycle energy and water consumption from the ExtendedState of a washer or
    # a dishwasher. Gated (see washer_consumption_supported and
    # dishwasher_consumption_supported): washing machines and dishwashers on
    # the old protocol. Not status-gated on purpose: while the machine is
    # on, the firmware keeps the finished cycle's totals until the next
    # programme is selected, which is what a total_increasing sensor needs (a
    # drop to a smaller value on the next cycle is read as a reset). Once the
    # machine is switched off the blob is empty, MieleLanConsumptionSensor
    # then keeps the last total so the Energy dashboard sees no unknown state.
    # A dishwasher gets them only once its ExtendedState is in the layout
    # these offsets come from (see _dishwasher_consumption_entities).
    MieleLanSensorDef(
        types=(MieleAppliance.WASHING_MACHINE, *DOP1_DISHWASHER_TYPES),
        description=MieleLanSensorDescription(
            key="energy_consumption",
            translation_key="energy_consumption",
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            required_state_key="ExtendedState",
            value_fn=lambda s: None,  # replaced by data_value_fn, which picks the layout
            data_value_fn=_energy_consumption,
        ),
        supported_fn=lambda coord: (
            coord.washer_consumption_supported or coord.dishwasher_consumption_supported
        ),
    ),
    MieleLanSensorDef(
        types=(MieleAppliance.WASHING_MACHINE, *DOP1_DISHWASHER_TYPES),
        description=MieleLanSensorDescription(
            key="water_consumption",
            translation_key="water_consumption",
            device_class=SensorDeviceClass.WATER,
            native_unit_of_measurement=UnitOfVolume.LITERS,
            state_class=SensorStateClass.TOTAL_INCREASING,
            required_state_key="ExtendedState",
            value_fn=lambda s: None,  # replaced by data_value_fn, which picks the layout
            data_value_fn=_water_consumption,
        ),
        supported_fn=lambda coord: (
            coord.washer_consumption_supported or coord.dishwasher_consumption_supported
        ),
    ),
    # --- Raw (diagnostic) siblings of gated cycle-family sensors -------------
    # These expose the firmware's last-cached value with no status gating —
    # off by default, available for debugging or for users who want the
    # stale value to persist after a cycle ends.
    MieleLanSensorDef(
        types=(*CYCLE_FAMILY, MieleAppliance.COFFEE_SYSTEM),
        description=MieleLanSensorDescription(
            key="program_id_raw",
            translation_key="program_id_raw",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=lambda s: s.get("ProgramID"),
        ),
        supported_fn=_shows_program,
    ),
    MieleLanSensorDef(
        types=(*CYCLE_FAMILY, MieleAppliance.COFFEE_SYSTEM),
        description=MieleLanSensorDescription(
            key="program_phase_raw",
            translation_key="program_phase_raw",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=lambda s: s.get("ProgramPhase"),
        ),
        supported_fn=_shows_program,
    ),
    MieleLanSensorDef(
        types=CYCLE_FAMILY,
        description=MieleLanSensorDescription(
            key="program_type_raw",
            translation_key="program_type_raw",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            device_class=SensorDeviceClass.ENUM,
            options=[*sorted(set(PROGRAM_TYPE_LABELS.values())), "unknown"],
            value_fn=lambda s: _enum_option(s, "ProgramType", PROGRAM_TYPE_LABELS),
        ),
    ),
    MieleLanSensorDef(
        types=(
            MieleAppliance.TUMBLE_DRYER,
            MieleAppliance.TUMBLE_DRYER_SEMI_PROFESSIONAL,
            MieleAppliance.DRYER_PROFESSIONAL,
            MieleAppliance.WASHER_DRYER,
        ),
        description=MieleLanSensorDescription(
            key="drying_step_raw",
            translation_key="drying_step_raw",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            required_state_key="DryingStep",
            value_fn=lambda s: _enum(s, "DryingStep", enums.StateDryingStep),
            data_value_fn=lambda d: _enum(d.state, "DryingStep", _drying_steps(d)),
        ),
    ),
    # Hob — per-zone power step (PlateStep[N]) plus per-zone Booster from
    # ExtendedState. On newer K-modules (KM7576 / EK039W) PlateStep stays at
    # the base level while Booster is encoded as bits 6-7 of InfoZone<N>
    # inside ExtendedState. See _hob_plate_step + _hob_booster helpers.
    *(
        MieleLanSensorDef(
            types=HOB_FAMILY,
            description=MieleLanSensorDescription(
                key=f"plate_{n}_step",
                translation_key=f"plate_{n}_step",
                value_fn=lambda s, _i=n - 1: _hob_plate_step(s, _i),
            ),
        )
        for n in range(1, 7)
    ),
    # Per-zone residual heat — user-facing safety info, not diagnostic.
    *(
        MieleLanSensorDef(
            types=HOB_FAMILY,
            description=MieleLanSensorDescription(
                key=f"plate_{n}_remaining_heat",
                translation_key=f"plate_{n}_remaining_heat",
                value_fn=lambda s, _i=n - 1: _hob_remaining_heat(s, _i),
            ),
        )
        for n in range(1, 7)
    ),
    *(
        MieleLanSensorDef(
            types=HOB_FAMILY,
            description=MieleLanSensorDescription(
                key=f"plate_{n}_remaining_minutes",
                translation_key=f"plate_{n}_remaining_minutes",
                device_class=SensorDeviceClass.DURATION,
                native_unit_of_measurement=UnitOfTime.MINUTES,
                value_fn=lambda s, _i=n - 1:
                    _hob_remaining_minutes(s, _i),
            ),
        )
        for n in range(1, 7)
    ),
    # Hob: per-zone programmed cook duration, decoded from ExtendedState
    # (DurationZone<N> u16 at offset 28+4*(N-1)). Disabled by default — only
    # meaningful when the user pre-programmed a timer on that zone.
    *(
        MieleLanSensorDef(
            types=HOB_FAMILY,
            description=MieleLanSensorDescription(
                key=f"plate_{n}_duration_minutes",
                translation_key=f"plate_{n}_duration_minutes",
                device_class=SensorDeviceClass.DURATION,
                native_unit_of_measurement=UnitOfTime.MINUTES,
                entity_category=EntityCategory.DIAGNOSTIC,
                entity_registry_enabled_default=False,
                value_fn=lambda s, _i=n - 1: (
                    (e := parse_hob_extended_state(s.get("ExtendedState")))
                    and _i < len(e.zones)
                    and e.zones[_i].duration_minutes or None
                ),
            ),
        )
        for n in range(1, 7)
    ),
    # Hob cooktop-wide cook timer (`TimerHours`+`TimerMinutes` in ExtendedState).
    MieleLanSensorDef(
        types=HOB_FAMILY,
        description=MieleLanSensorDescription(
            key="cooktop_timer_minutes",
            translation_key="cooktop_timer_minutes",
            device_class=SensorDeviceClass.DURATION,
            native_unit_of_measurement=UnitOfTime.MINUTES,
            value_fn=lambda s: (
                (e := parse_hob_extended_state(s.get("ExtendedState")))
                and e.cooktop_timer_minutes or None
            ),
        ),
    ),
    # Light *value* (the boolean "is it on?" question is handled by the light
    # entity itself; this sensor just surfaces the raw enum for diagnostics).
    MieleLanSensorDef(
        types=(*OVEN_FAMILY, MieleAppliance.COFFEE_SYSTEM, MieleAppliance.HOOD, *WINE_FAMILY),
        description=MieleLanSensorDescription(
            key="light_state",
            translation_key="light_state",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            required_state_key="Light",
            value_fn=lambda s: {0: "not_supported", 1: "on", 2: "off"}.get(s.get("Light")),
        ),
    ),
    # Hood extraction-fan step: 0 = off, 1-3 = speed, 4 = boost, 5 = interval.
    # Kept as a sensor alongside the fan entity because the fan is only
    # created for hoods that take the Dop1 writes (see fan.py), so this is
    # the ventilation reading every other hood still gets — and it gives the
    # writable ones long-term history the fan entity's preset can't.
    MieleLanSensorDef(
        types=(MieleAppliance.HOOD,),
        description=MieleLanSensorDescription(
            key="ventilation_step",
            translation_key="ventilation_step",
            icon="mdi:fan",
            state_class=SensorStateClass.MEASUREMENT,
            required_state_key="VentilationStep",
            value_fn=lambda s: s.get("VentilationStep"),
        ),
    ),
    # Filter use against the hood's own operating-hour limit, from the
    # ExtendedState of a hood on the old protocol. MieleLanHoodFilterSensor
    # holds the last value while the hood sends no hood blob.
    MieleLanSensorDef(
        types=(MieleAppliance.HOOD,),
        description=MieleLanSensorDescription(
            key="grease_filter",
            translation_key="grease_filter",
            native_unit_of_measurement=PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            required_state_key="ExtendedState",
            value_fn=lambda s: parse_dop1_hood_grease_filter_percent(s.get("ExtendedState")),
        ),
        supported_fn=lambda coord: coord.hood_dop1_supported,
    ),
    MieleLanSensorDef(
        types=(MieleAppliance.HOOD,),
        description=MieleLanSensorDescription(
            key="charcoal_filter",
            translation_key="charcoal_filter",
            native_unit_of_measurement=PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            required_state_key="ExtendedState",
            value_fn=lambda s: parse_dop1_hood_charcoal_filter_percent(s.get("ExtendedState")),
        ),
        supported_fn=lambda coord: coord.hood_dop1_supported,
    ),
)

CONSUMPTION_KEYS = ("energy_consumption", "water_consumption")
DISHWASHER_CONSUMPTION_SENSORS = tuple(
    d for d in SENSOR_TYPES if d.description.key in CONSUMPTION_KEYS
)


# --- /Ident-derived sensors --------------------------------------------------

IDENT_SENSORS: tuple[MieleLanIdentSensorDef, ...] = (
    MieleLanIdentSensorDef(
        types=ALL_TYPES,
        description=MieleLanIdentSensorDescription(
            key="firmware_version",
            translation_key="firmware_version",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=lambda i: i.get("xkm_release_version"),
        ),
    ),
    MieleLanIdentSensorDef(
        types=ALL_TYPES,
        description=MieleLanIdentSensorDescription(
            key="wifi_module",
            translation_key="wifi_module",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=lambda i: i.get("xkm_tech_type"),
        ),
    ),
    MieleLanIdentSensorDef(
        types=ALL_TYPES,
        description=MieleLanIdentSensorDescription(
            key="material_number",
            translation_key="material_number",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=lambda i: i.get("mat_number"),
        ),
    ),
)


@dataclass(frozen=True, kw_only=True)
class MieleLanWlanSensorDescription(SensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], Any]


@dataclass(frozen=True, kw_only=True)
class MieleLanWlanSensorDef:
    types: tuple[MieleAppliance, ...]
    description: MieleLanWlanSensorDescription


@dataclass(frozen=True, kw_only=True)
class MieleLanDop2SensorDescription(SensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], Any]
    required_dop2_key: str | None = None


@dataclass(frozen=True, kw_only=True)
class MieleLanDop2SensorDef:
    types: tuple[MieleAppliance, ...]
    description: MieleLanDop2SensorDescription


# DOP2-derived diagnostics. Only exposed by appliances whose firmware leaves
# the DOP2 surface reachable at the HAN tier (locally-commissioned ovens and
# laundry, in practice). Entries map a translation key to a getter against the coordinator's
# `dop2` dict, which is refreshed at DOP2_REFRESH_INTERVAL (see coordinator.py).
DOP2_SENSORS: tuple[MieleLanDop2SensorDef, ...] = (
    MieleLanDop2SensorDef(
        types=(*OVEN_FAMILY, *LAUNDRY_FAMILY),
        description=MieleLanDop2SensorDescription(
            key="hours_of_operation",
            translation_key="hours_of_operation",
            device_class=SensorDeviceClass.DURATION,
            native_unit_of_measurement=UnitOfTime.HOURS,
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
            required_dop2_key="hours_of_operation",
            value_fn=lambda d: (
                round(v / 60, 1)
                if (v := (d.get("hours_of_operation") or {}).get("total")) is not None
                else None
            ),
        ),
    ),
    # Hood filter saturation grades (0..4 against the appliance's own
    # thresholds). Read over Dop1 rather than DOP2 — see
    # coordinator._maybe_refresh_hood_filters, which parks them in the same
    # dict to reuse this plumbing. A hood with no charcoal filter fitted
    # won't report that grade, so its sensor is simply not created.
    MieleLanDop2SensorDef(
        types=(MieleAppliance.HOOD,),
        description=MieleLanDop2SensorDescription(
            key="grease_filter_grade",
            translation_key="grease_filter_grade",
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            required_dop2_key="grease_filter_grade",
            value_fn=lambda d: d.get("grease_filter_grade"),
        ),
    ),
    MieleLanDop2SensorDef(
        types=(MieleAppliance.HOOD,),
        description=MieleLanDop2SensorDescription(
            key="charcoal_filter_grade",
            translation_key="charcoal_filter_grade",
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            required_dop2_key="charcoal_filter_grade",
            value_fn=lambda d: d.get("charcoal_filter_grade"),
        ),
    ),
)


@dataclass(frozen=True, kw_only=True)
class MieleLanDeviceContextSensorDescription(SensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], Any]
    container_index: int | None = None
    create_when_valued: bool = False


@dataclass(frozen=True, kw_only=True)
class MieleLanDeviceContextSensorDef:
    types: tuple[MieleAppliance, ...]
    description: MieleLanDeviceContextSensorDescription


_WASH2DRY_OPTIONS = [
    "not_active", "activatable", "active",
    "ready_to_receive", "program_received", "no_program_available",
]


def _dos_container_value(
    ctx: dict[str, Any], idx: int, key: str
) -> Any:
    containers = ctx.get("dos_containers")
    if not containers or len(containers) <= idx:
        return None
    c = containers[idx]
    if not c.get("bitmask_inserted"):
        return None
    return c.get(key)


_CYCLE_CONSUMPTION_FIELDS = {
    "dop2_energy_consumption": ("current_energy_wh", 10),
    "dop2_water_consumption": ("current_water_l", 11),
}


def _cycle_consumption_advertised(ctx: dict[str, Any], key: str) -> bool:
    """Whether 2/1585 has shown evidence of a current-cycle counter."""
    value_key, field = _CYCLE_CONSUMPTION_FIELDS[key]
    return cycle_consumption_advertised(ctx, value_key, field)


def _consumable_percent(ctx: dict[str, Any], key: str) -> Any:
    """Dishwasher salt / rinse-aid level from GLOBAL_DeviceAttributesDWTDWM.

    0 is a meaningful value ("empty — refill"); None means the field is
    absent (not a dishwasher, or leaf not exposed). Verified live on a
    G7655 (issue #15): field 8 = salt 77, field 9 = rinse aid 89 — both
    matching the official cloud API for the same machine.
    """
    v = ctx.get(key)
    return v if isinstance(v, (int, float)) else None


# GLOBAL_EnumStateDescalingCartridge, grouped as the app's consumables card
# shows it on a CM7 (#121). The app shows any other value as full; here it
# is unknown.
_DESCALING_CARTRIDGE_STATES = {
    0: "not_detected",
    1: "not_detected",
    2: "preparing",
    3: "preparing",
    4: "full",
    5: "soon_empty",
    6: "empty",
    7: "expired",
}
_DESCALING_CARTRIDGE_OPTIONS = list(dict.fromkeys(_DESCALING_CARTRIDGE_STATES.values()))


DEVICE_CONTEXT_SENSORS: tuple[MieleLanDeviceContextSensorDef, ...] = (
    MieleLanDeviceContextSensorDef(
        types=TWINDOS_TYPES,
        description=MieleLanDeviceContextSensorDescription(
            key="twindos_1_level",
            translation_key="twindos_1_level",
            native_unit_of_measurement="%",
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=0,
            value_fn=lambda ctx: _dos_container_value(ctx, 0, "filling_level_pct"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=TWINDOS_TYPES,
        description=MieleLanDeviceContextSensorDescription(
            key="twindos_2_level",
            translation_key="twindos_2_level",
            native_unit_of_measurement="%",
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=1,
            value_fn=lambda ctx: _dos_container_value(ctx, 1, "filling_level_pct"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=TWINDOS_TYPES,
        description=MieleLanDeviceContextSensorDescription(
            key="twindos_1_dosage",
            translation_key="twindos_1_dosage",
            native_unit_of_measurement="mL",
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=0,
            value_fn=lambda ctx: _dos_container_value(ctx, 0, "current_dosage_ml"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=TWINDOS_TYPES,
        description=MieleLanDeviceContextSensorDescription(
            key="twindos_2_dosage",
            translation_key="twindos_2_dosage",
            native_unit_of_measurement="mL",
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=1,
            value_fn=lambda ctx: _dos_container_value(ctx, 1, "current_dosage_ml"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=LAUNDRY_FAMILY,
        description=MieleLanDeviceContextSensorDescription(
            key="wash2dry_state",
            translation_key="wash2dry_state",
            device_class=SensorDeviceClass.ENUM,
            options=_WASH2DRY_OPTIONS,
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=None,
            value_fn=lambda ctx: ctx.get("wash2dry_state"),
        ),
    ),
    # --- Dishwasher consumables (G7-series w/ AutoDos) ---
    # The AutoDos PowerDisk cartridge occupies dos_containers[0] on dishwashers
    # (on laundry machines those slots are TwinDos bottles).
    MieleLanDeviceContextSensorDef(
        types=DISHWASHER_FAMILY,
        description=MieleLanDeviceContextSensorDescription(
            key="autodos_level",
            translation_key="autodos_level",
            native_unit_of_measurement="%",
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=0,
            value_fn=lambda ctx: _dos_container_value(ctx, 0, "filling_level_pct"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=DISHWASHER_FAMILY,
        description=MieleLanDeviceContextSensorDescription(
            key="salt_level",
            translation_key="salt_level",
            native_unit_of_measurement="%",
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=None,
            value_fn=lambda ctx: _consumable_percent(ctx, "salt_percent"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=DISHWASHER_FAMILY,
        description=MieleLanDeviceContextSensorDescription(
            key="rinse_aid_level",
            translation_key="rinse_aid_level",
            native_unit_of_measurement="%",
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=None,
            value_fn=lambda ctx: _consumable_percent(ctx, "rinse_aid_percent"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=(*DISHWASHER_FAMILY, *WASHER_TYPES, *DRYER_TYPES),
        description=MieleLanDeviceContextSensorDescription(
            key="lifetime_energy",
            translation_key="lifetime_energy",
            native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
            suggested_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            suggested_display_precision=1,
            device_class=SensorDeviceClass.ENERGY,
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=None,
            value_fn=lambda ctx: ctx.get("lifetime_energy_wh"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=(*DISHWASHER_FAMILY, *WASHER_TYPES),
        description=MieleLanDeviceContextSensorDescription(
            key="lifetime_water",
            translation_key="lifetime_water",
            native_unit_of_measurement=UnitOfVolume.LITERS,
            device_class=SensorDeviceClass.WATER,
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=None,
            value_fn=lambda ctx: ctx.get("lifetime_water_l"),
        ),
    ),
    # Current-cycle counters from 2/1585 programme fields 10/11. Distinct
    # internal keys avoid entity-registry collisions with the older-protocol
    # ExtendedState sensors; shared translation keys keep the same names.
    MieleLanDeviceContextSensorDef(
        types=(*DISHWASHER_FAMILY, *WASHER_TYPES, *DRYER_TYPES, MieleAppliance.WASHER_DRYER),
        description=MieleLanDeviceContextSensorDescription(
            key="dop2_energy_consumption",
            translation_key="energy_consumption",
            native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
            suggested_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            suggested_display_precision=1,
            device_class=SensorDeviceClass.ENERGY,
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=None,
            value_fn=lambda ctx: ctx.get("current_energy_wh"),
        ),
    ),
    # Derived only when the DOP2 energy counter above has advertised support.
    # This is interval-average power, not an instantaneous appliance reading.
    MieleLanDeviceContextSensorDef(
        types=(*DISHWASHER_FAMILY, *WASHER_TYPES, *DRYER_TYPES, MieleAppliance.WASHER_DRYER),
        description=MieleLanDeviceContextSensorDescription(
            key="dop2_average_power",
            translation_key="average_power",
            native_unit_of_measurement=UnitOfPower.WATT,
            suggested_display_precision=0,
            device_class=SensorDeviceClass.POWER,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=None,
            value_fn=lambda ctx: ctx.get("average_power_w"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=(*DISHWASHER_FAMILY, *WASHER_TYPES, MieleAppliance.WASHER_DRYER),
        description=MieleLanDeviceContextSensorDescription(
            key="dop2_water_consumption",
            translation_key="water_consumption",
            native_unit_of_measurement=UnitOfVolume.LITERS,
            device_class=SensorDeviceClass.WATER,
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=None,
            value_fn=lambda ctx: ctx.get("current_water_l"),
        ),
    ),
    # Completed-programme totals from 2/1585 device attributes 3/4. These are
    # a per-programme view, not accumulating Energy dashboard statistics.
    MieleLanDeviceContextSensorDef(
        types=(*DISHWASHER_FAMILY, *WASHER_TYPES, *DRYER_TYPES, MieleAppliance.WASHER_DRYER),
        description=MieleLanDeviceContextSensorDescription(
            key="last_energy",
            translation_key="last_energy",
            native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
            suggested_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            suggested_display_precision=1,
            device_class=SensorDeviceClass.ENERGY,
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=None,
            create_when_valued=True,
            value_fn=lambda ctx: ctx.get("last_energy_wh"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=(*DISHWASHER_FAMILY, *WASHER_TYPES, MieleAppliance.WASHER_DRYER),
        description=MieleLanDeviceContextSensorDescription(
            key="last_water",
            translation_key="last_water",
            native_unit_of_measurement=UnitOfVolume.LITERS,
            device_class=SensorDeviceClass.WATER,
            entity_category=EntityCategory.DIAGNOSTIC,
            container_index=None,
            create_when_valued=True,
            value_fn=lambda ctx: ctx.get("last_water_l"),
        ),
    ),
    # Most appliances that serve 2/1585 carry no forecast, so these exist
    # only once one is read.
    MieleLanDeviceContextSensorDef(
        types=(*DISHWASHER_FAMILY, *WASHER_TYPES, *DRYER_TYPES, MieleAppliance.WASHER_DRYER),
        description=MieleLanDeviceContextSensorDescription(
            key="energy_forecast",
            translation_key="energy_forecast",
            native_unit_of_measurement="%",
            entity_category=EntityCategory.DIAGNOSTIC,
            create_when_valued=True,
            value_fn=lambda ctx: ctx.get("energy_forecast_pct"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=(*DISHWASHER_FAMILY, *WASHER_TYPES, MieleAppliance.WASHER_DRYER),
        description=MieleLanDeviceContextSensorDescription(
            key="water_forecast",
            translation_key="water_forecast",
            native_unit_of_measurement="%",
            entity_category=EntityCategory.DIAGNOSTIC,
            create_when_valued=True,
            value_fn=lambda ctx: ctx.get("water_forecast_pct"),
        ),
    ),
    # Raw drink counts of a CM7 (#121). They count down and jump back after
    # the care programme, so they are no totals.
    MieleLanDeviceContextSensorDef(
        types=(MieleAppliance.COFFEE_SYSTEM,),
        description=MieleLanDeviceContextSensorDescription(
            key="drinks_until_descaling",
            translation_key="drinks_until_descaling",
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            create_when_valued=True,
            value_fn=lambda ctx: ctx.get("drinks_until_descaling"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=(MieleAppliance.COFFEE_SYSTEM,),
        description=MieleLanDeviceContextSensorDescription(
            key="drinks_until_brew_unit_degreasing",
            translation_key="drinks_until_brew_unit_degreasing",
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            create_when_valued=True,
            value_fn=lambda ctx: ctx.get("drinks_until_brew_unit_degreasing"),
        ),
    ),
    MieleLanDeviceContextSensorDef(
        types=(MieleAppliance.COFFEE_SYSTEM,),
        description=MieleLanDeviceContextSensorDescription(
            key="descaling_cartridge",
            translation_key="descaling_cartridge",
            device_class=SensorDeviceClass.ENUM,
            options=_DESCALING_CARTRIDGE_OPTIONS,
            entity_category=EntityCategory.DIAGNOSTIC,
            create_when_valued=True,
            value_fn=lambda ctx: _DESCALING_CARTRIDGE_STATES.get(ctx.get("descaling_cartridge_raw")),
        ),
    ),
)


DOP2_CONSUMPTION_KEYS = ("dop2_energy_consumption", "dop2_water_consumption")
AVERAGE_POWER = "dop2_average_power"
LIFETIME_TOTALS = ("lifetime_energy", "lifetime_water")
LAST_PROGRAMME_TOTALS = ("last_energy", "last_water")
FORECASTS = ("energy_forecast", "water_forecast")


# WLAN connection info — surfaced from the device's `/WLAN/` endpoint.
WLAN_SENSORS: tuple[MieleLanWlanSensorDef, ...] = (
    MieleLanWlanSensorDef(
        types=ALL_TYPES,
        description=MieleLanWlanSensorDescription(
            key="ip_address",
            translation_key="ip_address",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=lambda w: w.get("IP"),
        ),
    ),
    MieleLanWlanSensorDef(
        types=ALL_TYPES,
        description=MieleLanWlanSensorDescription(
            key="ssid",
            translation_key="ssid",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=lambda w: w.get("SSID"),
        ),
    ),
    MieleLanWlanSensorDef(
        types=ALL_TYPES,
        description=MieleLanWlanSensorDescription(
            key="rssi",
            translation_key="rssi",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.SIGNAL_STRENGTH,
            native_unit_of_measurement="dBm",
            value_fn=lambda w: w.get("RSSI"),
        ),
    ),
    MieleLanWlanSensorDef(
        types=ALL_TYPES,
        description=MieleLanWlanSensorDescription(
            key="signal_percentage",
            translation_key="signal_percentage",
            entity_category=EntityCategory.DIAGNOSTIC,
            native_unit_of_measurement="%",
            value_fn=lambda w: w.get("Percentage"),
        ),
    ),
    MieleLanWlanSensorDef(
        types=ALL_TYPES,
        description=MieleLanWlanSensorDescription(
            key="gateway",
            translation_key="gateway",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=lambda w: w.get("Gateway"),
        ),
    ),
    MieleLanWlanSensorDef(
        types=ALL_TYPES,
        description=MieleLanWlanSensorDescription(
            key="dns_server",
            translation_key="dns_server",
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=lambda w: w.get("DNS1"),
        ),
    ),
)


# --- setup -------------------------------------------------------------------

def _present_temperature_zones(coord: MieleLanCoordinator) -> set[int]:
    """Return {1..3} subset of temperature zones actually installed.

    Cooling/wine appliances expose Temperature/TargetTemperature as a
    fixed-length-3 int16 array. Zones that aren't installed report the
    int16 minimum (-32768) sentinel. Observed on a 2-compartment KF 7772 B:
    Temperature=[500, -1807, -32768]  → zones 1 and 2 present, zone 3 absent.
    """
    if not coord.data:
        return {1, 2, 3}
    state = coord.data.state
    present = set()
    for source in ("Temperature", "TargetTemperature"):
        arr = state.get(source) or []
        for i in range(min(3, len(arr))):
            v = arr[i]
            if isinstance(v, int) and v != -32768:
                present.add(i + 1)
    return present


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleLanConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    def _entities(coord: MieleLanCoordinator) -> list[SensorEntity]:
        entities: list[SensorEntity] = []
        dt = coord.device_type
        temp_zones = _present_temperature_zones(coord)
        state = coord.data.state if coord.data else {}
        zone_count = hob_zone_count(state)
        for d in SENSOR_TYPES:
            if dt not in d.types:
                continue
            if d.supported_fn is not None and not d.supported_fn(coord):
                continue
            key = d.description.key
            if key.startswith(("plate_", "cooktop_timer_")):
                zone_number = key.split("_")[1] if key.startswith("plate_") else None
                if zone_number and int(zone_number) > zone_count:
                    continue
            # Skip per-zone temperature sensors for absent zones (e.g. zone 3
            # on a 2-compartment fridge-freezer where Temperature[2] == -32768).
            if key.startswith("temperature_zone_") or key.startswith("target_temperature_zone_"):
                n = int(key.rsplit("_", 1)[1])
                if n not in temp_zones:
                    continue
            if key in CONSUMPTION_KEYS and coord.dishwasher_consumption_supported:
                continue
            rsk = d.description.required_state_key
            if rsk is not None and rsk not in state:
                continue
            # Switch to a device-type-aware class for program_id / phase.
            # Gated variants → MieleLanProgramSensor (Status-gated).
            # Raw variants → MieleLanProgramRawSensor (always exposes
            # the firmware's cached value, marked diagnostic).
            if key in ("program_id", "program_phase"):
                entities.append(MieleLanProgramSensor(coord, d.description))
            elif key in ("program_id_raw", "program_phase_raw"):
                entities.append(MieleLanProgramRawSensor(coord, d.description))
            elif key in CONSUMPTION_KEYS:
                entities.append(MieleLanConsumptionSensor(coord, d.description))
            elif key in ("grease_filter", "charcoal_filter"):
                entities.append(MieleLanHoodFilterSensor(coord, d.description))
            elif key == "finish_time":
                entities.append(MieleLanFinishTimeSensor(coord, d.description))
            else:
                entities.append(MieleLanSensor(coord, d.description))
        for d in IDENT_SENSORS:
            if dt in d.types:
                entities.append(MieleLanIdentSensor(coord, d.description))
        for d in WLAN_SENSORS:
            if dt in d.types:
                entities.append(MieleLanWlanSensor(coord, d.description))
        created: set[str] = set()
        entities.extend(_registered_device_context(hass, coord, created))
        entities.extend(_registered_dishwasher_consumption(hass, coord, created))
        entities.extend(_new_late_entities(coord, created))
        entry.async_on_unload(
            coord.async_add_listener(_late_entity_adder(coord, created, async_add_entities))
        )
        # Diagnostic push-mode sensor — applies to every appliance.
        entities.append(MieleLanPushStateSensor(coord))
        return entities

    async_setup_appliance_entities(hass, entry, async_add_entities, _entities)


def _registered_device_context(
    hass: HomeAssistant, coord: MieleLanCoordinator, created: set[str]
) -> list[SensorEntity]:
    """Totals and forecasts the registry already knows, created before their data.

    A washer or dryer asleep at HA start delivers no 2/1585 until its next
    programme (#65), so without this the lifetime and last-programme totals
    would be missing and the forecasts shown as no longer provided until then.
    """
    entities: list[SensorEntity] = []
    for d in DEVICE_CONTEXT_SENSORS:
        key = d.description.key
        if (
            key in (
                *DOP2_CONSUMPTION_KEYS,
                AVERAGE_POWER,
                *LIFETIME_TOTALS,
                *LAST_PROGRAMME_TOTALS,
                *FORECASTS,
            )
            and coord.device_type in d.types
            and registered(hass, coord, "sensor", key)
        ):
            created.add(key)
            entities.append(_device_context_entity(coord, d.description))
    return entities


def _device_context_entity(
    coord: MieleLanCoordinator, description: MieleLanDeviceContextSensorDescription
) -> SensorEntity:
    if description.key in DOP2_CONSUMPTION_KEYS:
        return MieleLanDeviceContextConsumptionSensor(coord, description)
    if description.key == AVERAGE_POWER:
        return MieleLanAveragePowerSensor(coord, description)
    if description.key in LIFETIME_TOTALS:
        return MieleLanLifetimeTotalSensor(coord, description)
    if description.key in LAST_PROGRAMME_TOTALS:
        return MieleLanLastProgrammeSensor(coord, description)
    if description.key in FORECASTS:
        return MieleLanForecastSensor(coord, description)
    return MieleLanDeviceContextSensor(coord, description)


def _registered_dishwasher_consumption(
    hass: HomeAssistant, coord: MieleLanCoordinator, created: set[str]
) -> list[SensorEntity]:
    """Cycle counters the registry already knows on a dishwasher that is off.

    Its ExtendedState is empty until it is switched on, so without this the
    counters would not restore their last value until then. A blob in another
    layout means the counters can never have a value, so they stay away.
    """
    if (
        not coord.dishwasher_consumption_supported
        or coord.data.state.get("ExtendedState", "") != ""
    ):
        return []
    entities: list[SensorEntity] = []
    for d in DISHWASHER_CONSUMPTION_SENSORS:
        key = d.description.key
        if registered(hass, coord, "sensor", key):
            created.add(key)
            entities.append(MieleLanConsumptionSensor(coord, d.description))
    return entities


def _late_entity_adder(
    coord: MieleLanCoordinator, created: set[str], async_add_entities: AddEntitiesCallback
) -> Callable[[], None]:
    @callback
    def _add() -> None:
        if new := _new_late_entities(coord, created):
            async_add_entities(new)

    return _add


def _new_late_entities(coord: MieleLanCoordinator, created: set[str]) -> list[SensorEntity]:
    """DOP2, 2/1585 and dishwasher counter entities with data now that don't exist yet.

    Those leaves are read on a slow cadence and only while the appliance is
    awake (washers and dryers are not woken for 2/1585, #65), so their data
    can first show up long after platform setup.
    """
    dt = coord.device_type
    entities: list[SensorEntity] = []
    for d in DOP2_SENSORS:
        if dt not in d.types or d.description.key in created:
            continue
        rdk = d.description.required_dop2_key
        # `hours_of_operation_supported` tracks one specific DOP2 leaf
        # (2/119) and says nothing about the other entries here — the hood
        # filter grades don't even come from DOP2 (see coordinator.py) —
        # so only the sensor fed by that leaf is gated on it.
        if rdk == "hours_of_operation" and not coord.hours_of_operation_supported:
            continue
        if rdk is not None and rdk not in coord.data.dop2:
            continue
        created.add(d.description.key)
        entities.append(MieleLanDop2Sensor(coord, d.description))
    for d in DEVICE_CONTEXT_SENSORS:
        if dt not in d.types or d.description.key in created:
            continue
        if not coord.data.device_context:
            continue
        ci = d.description.container_index
        if ci is not None:
            containers = coord.data.device_context.get("dos_containers")
            if not containers or len(containers) <= ci:
                continue
        if d.description.key == AVERAGE_POWER:
            if not _cycle_consumption_advertised(
                coord.data.device_context, "dop2_energy_consumption"
            ):
                continue
        elif (
            d.description.key in DOP2_CONSUMPTION_KEYS
            and not _cycle_consumption_advertised(coord.data.device_context, d.description.key)
        ):
            continue
        if d.description.create_when_valued and d.description.value_fn(coord.data.device_context) is None:
            continue
        created.add(d.description.key)
        entities.append(_device_context_entity(coord, d.description))
    if coord.data.notifications is not None and "notification" not in created:
        created.add("notification")
        entities.append(MieleLanNotificationSensor(coord))
    entities.extend(_dishwasher_consumption_entities(coord, created))
    return entities


def _dishwasher_consumption_entities(
    coord: MieleLanCoordinator, created: set[str]
) -> list[SensorEntity]:
    """The dishwasher cycle counters, once the ExtendedState has their layout.

    The app knows two dishwasher layouts and reads energy and water only from
    the newer one. A dishwasher that is off sends an empty blob, so which one
    it has is only known once it is switched on.
    """
    if not coord.dishwasher_consumption_supported or not is_dop1_dishwasher_extended_state(
        coord.data.state.get("ExtendedState")
    ):
        return []
    entities: list[SensorEntity] = []
    for d in DISHWASHER_CONSUMPTION_SENSORS:
        if d.description.key not in created:
            created.add(d.description.key)
            entities.append(MieleLanConsumptionSensor(coord, d.description))
    return entities


# --- entity classes ----------------------------------------------------------

class MieleLanSensor(MieleLanEntity, SensorEntity):
    entity_description: MieleLanSensorDescription

    def __init__(
        self, coordinator: MieleLanCoordinator, description: MieleLanSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        description = self.entity_description
        data = self.coordinator.data
        if description.data_value_fn is not None:
            return self._miele_read(description.data_value_fn, data, ReadLog.ERROR)
        return self._miele_read(description.value_fn, data.state, ReadLog.ERROR)


class MieleLanConsumptionSensor(MieleLanSensor, RestoreSensor):
    """Cycle energy or water total that outlives the appliance being switched off.

    An appliance that is switched off reports an empty ExtendedState, which
    would turn the sensor unknown. The Energy dashboard reports an error for
    an unknown entity, and these appliances are off most of the day. The
    sensor therefore keeps the last total it read, also across a restart. A
    drop to a smaller value on the next cycle is read as a reset by the
    total_increasing state class.
    """

    def __init__(
        self, coordinator: MieleLanCoordinator, description: MieleLanSensorDescription
    ) -> None:
        super().__init__(coordinator, description)
        self._last_value: float | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, (int, float)):
            self._last_value = last.native_value

    @property
    def native_value(self) -> Any:
        value = super().native_value
        if value is not None:
            self._last_value = value
        return self._last_value


class MieleLanHoodFilterSensor(MieleLanSensor, RestoreSensor):
    """Hood filter use that holds while the hood sends no hood blob.

    Only a hood blob decides the value, so a limit of 0 in it still turns the
    sensor unknown. An empty or foreign ExtendedState keeps the last value,
    also across a restart.
    """

    def __init__(
        self, coordinator: MieleLanCoordinator, description: MieleLanSensorDescription
    ) -> None:
        super().__init__(coordinator, description)
        self._last_value: int | float | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, (int, float)):
            self._last_value = last.native_value

    @property
    def native_value(self) -> Any:
        data = self.coordinator.data
        if not data or not is_dop1_hood_extended_state(data.state.get("ExtendedState")):
            return self._last_value
        self._last_value = super().native_value
        return self._last_value


class MieleLanFinishTimeSensor(MieleLanSensor):
    """Finish time that holds through a one-minute wobble.

    RemainingTime is in whole minutes and the appliance counts it down out of
    step with the clock, so now + remaining alternates between two adjacent
    minutes for most of a programme (#76). A larger change, such as a new
    programme or delayed start, comes through on the next update.
    """

    def __init__(
        self, coordinator: MieleLanCoordinator, description: MieleLanSensorDescription
    ) -> None:
        super().__init__(coordinator, description)
        self._last_value: _dt.datetime | None = None

    @property
    def native_value(self) -> Any:
        value = super().native_value
        if (
            value is None
            or self._last_value is None
            or abs(value - self._last_value) > FINISH_TIME_WOBBLE
        ):
            self._last_value = value
        return self._last_value


class MieleLanProgramSensor(MieleLanEntity, SensorEntity):
    """ProgramID / ProgramPhase sensor that maps the raw int through the
    per-device-type enum table at read-time, and gates the result on Status
    so stale firmware-cached values don't leak when the appliance is off.

    For ProgramPhase, the secondary `phase==0` ("not_running" sentinel) gate
    mirrors Oven.UI.1.dll:46043 — even within Running, phase 0 hides the text.
    """

    entity_description: MieleLanSensorDescription

    def __init__(
        self, coordinator: MieleLanCoordinator, description: MieleLanSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        state = self.coordinator.data.state
        if is_idle_state(state):
            return None
        key = self.entity_description.key
        if key == "program_id":
            return _program_name(self.coordinator, state)
        if key == "program_phase":
            phase = state.get("ProgramPhase")
            if phase == 0:
                return None
            return _phase_name(self.coordinator, state)
        return None


class MieleLanProgramRawSensor(MieleLanEntity, SensorEntity):
    """Diagnostic sibling of MieleLanProgramSensor — exposes the firmware's
    raw cached enum value without any status gating. Useful for debugging
    "why is my phase stale" questions and for users who explicitly want the
    last-cycle value to persist after a program ends.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    entity_description: MieleLanSensorDescription

    def __init__(
        self, coordinator: MieleLanCoordinator, description: MieleLanSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        state = self.coordinator.data.state
        key = self.entity_description.key
        if key == "program_id_raw":
            return _program_name(self.coordinator, state)
        if key == "program_phase_raw":
            return _phase_name(self.coordinator, state)
        return None


class MieleLanIdentSensor(MieleLanEntity, SensorEntity):
    entity_description: MieleLanIdentSensorDescription

    def __init__(
        self,
        coordinator: MieleLanCoordinator,
        description: MieleLanIdentSensorDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        return self._miele_read(
            self.entity_description.value_fn, self.coordinator.data.ident, ReadLog.TYPE_ONLY
        )


class MieleLanWlanSensor(MieleLanEntity, SensorEntity):
    entity_description: MieleLanWlanSensorDescription

    def __init__(
        self,
        coordinator: MieleLanCoordinator,
        description: MieleLanWlanSensorDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        return self._miele_read(
            self.entity_description.value_fn, self.coordinator.data.wlan, ReadLog.TYPE_ONLY
        )


class MieleLanDop2Sensor(MieleLanEntity, SensorEntity):
    entity_description: MieleLanDop2SensorDescription

    def __init__(
        self,
        coordinator: MieleLanCoordinator,
        description: MieleLanDop2SensorDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        return self._miele_read(
            self.entity_description.value_fn, self.coordinator.data.dop2, ReadLog.ERROR_AND_INPUT
        )


class MieleLanDeviceContextSensor(MieleLanEntity, SensorEntity):
    entity_description: MieleLanDeviceContextSensorDescription

    def __init__(
        self,
        coordinator: MieleLanCoordinator,
        description: MieleLanDeviceContextSensorDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        return self._miele_read(
            self.entity_description.value_fn, self.coordinator.data.device_context, ReadLog.ERROR_AND_INPUT
        )


class MieleLanRestorableDeviceContextSensor(MieleLanDeviceContextSensor, RestoreSensor):
    """DOP2 energy or water total that keeps its last value.

    2/1585 is read only while a washer or dryer is awake, and a missed read
    can empty the device context. The sensor keeps the last total it read,
    also across a restart, so temporary data gaps do not erase it.
    """

    def __init__(
        self,
        coordinator: MieleLanCoordinator,
        description: MieleLanDeviceContextSensorDescription,
    ) -> None:
        super().__init__(coordinator, description)
        self._last_value: int | float | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, (int, float)):
            self._last_value = last.native_value

    @property
    def native_value(self) -> Any:
        value = super().native_value
        if value is not None:
            self._last_value = value
        return self._last_value


class MieleLanLifetimeTotalSensor(MieleLanRestorableDeviceContextSensor):
    """Lifetime energy or water total that survives sleep and restarts."""


class MieleLanDeviceContextConsumptionSensor(MieleLanRestorableDeviceContextSensor):
    """Current or last programme total that survives sleep and restarts.

    The coordinator zeroes a current counter when a programme-end read shows
    the same total under Last programme. Any lower value, including zero, is
    otherwise passed through as a reset whenever the appliance reports it.
    """


class MieleLanLastProgrammeSensor(MieleLanLifetimeTotalSensor):
    """Completed-programme total that remains meaningful while asleep.

    Shares the lifetime totals' retention behaviour: the last programme stays
    visible when 2/1585 is unavailable and across a Home Assistant restart.
    """


class MieleLanAveragePowerSensor(MieleLanDeviceContextSensor):
    """Average power derived from DOP2 energy-counter changes.

    Unlike the energy total, the calculated value is not restored. Before the
    first calculation and after a counter reset it is available but Unknown.
    A previously calculated measurement becomes Unavailable when it is stale;
    coordinator failure keeps the entity's normal unavailable behaviour. A
    confirmed Off state is genuine zero power, not a stale measurement.
    """

    @property
    def _reported_off(self) -> bool:
        return bool(self.coordinator.data) and usable_status(
            self.coordinator.data.state
        ) == STATUS_OFF

    @property
    def native_value(self) -> Any:
        if self._reported_off:
            return 0.0
        value = super().native_value
        if not self.coordinator.data:
            return None
        calculated_at = self.coordinator.data.device_context.get("average_power_calculated_at")
        if (
            value is None
            or not isinstance(calculated_at, (int, float))
            or time.monotonic() - calculated_at > AVERAGE_POWER_STALE_AFTER
        ):
            return None
        return value

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if self._reported_off:
            return True
        if not self.coordinator.data:
            return True
        calculated_at = self.coordinator.data.device_context.get("average_power_calculated_at")
        # No calculation yet (or a reset) means Unknown, not Unavailable.
        if not isinstance(calculated_at, (int, float)):
            return True
        return time.monotonic() - calculated_at <= AVERAGE_POWER_STALE_AFTER

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self._reported_off or self.native_value is None:
            return {}
        period_s = self.coordinator.data.device_context.get("average_power_period_s")
        return {"averaging_period_seconds": round(period_s)} if period_s else {}


class MieleLanForecastSensor(MieleLanDeviceContextSensor, RestoreSensor):
    """Energy or water forecast that shows its last value after a restart.

    The forecast describes the selected programme, so the restored value
    shows only until the first device context of this run; from then on the
    sensor shows what 2/1585 says, None included. A latch before that first
    context leaves the restored value showing.
    """

    def __init__(
        self,
        coordinator: MieleLanCoordinator,
        description: MieleLanDeviceContextSensorDescription,
    ) -> None:
        super().__init__(coordinator, description)
        self._restored: int | float | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, (int, float)):
            self._restored = last.native_value

    @property
    def native_value(self) -> Any:
        if self._restored is not None:
            if not self.coordinator.data.device_context:
                return self._restored
            self._restored = None
        return super().native_value


class MieleLanNotificationSensor(MieleLanEntity, SensorEntity):
    """What a dishwasher (#15) or a CM7 coffee machine (#121) is telling the
    user, from DOP2 2/131.

    The state is the first notification in the appliance's list; the
    attributes carry all of them. Error ids have no text table, so they
    are only listed. A CM7 is read only while it shows a message, and its
    queries count as notifications too. The state names what the app's CM7
    table means by an id, which need not be the exact text on the panel.
    """

    _attr_translation_key = "notification"
    _attr_device_class = SensorDeviceClass.ENUM

    def __init__(self, coordinator: MieleLanCoordinator) -> None:
        super().__init__(coordinator, "notification")
        self._cm7 = coordinator.is_cm7
        self._labels = notification_labels(self._cm7)
        self._attr_options = ["none", *notification_keys(self._labels)]

    def _ids(self) -> tuple[int, ...]:
        notifications = self.coordinator.data.notifications
        if self._cm7:
            return notifications.info_ids + notifications.query_ids
        return notifications.info_ids

    @property
    def native_value(self) -> str:
        ids = self._ids()
        return notification_key(ids[0], self._labels) if ids else "none"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        notifications = self.coordinator.data.notifications
        ids = self._ids()
        attributes: dict[str, Any] = {
            "active": [notification_key(i, self._labels) for i in ids],
            "ids": list(ids),
            "error_ids": list(notifications.error_ids),
        }
        if self._cm7:
            attributes["query_ids"] = list(notifications.query_ids)
        return attributes


class MieleLanPushStateSensor(MieleLanEntity, SensorEntity):
    """Diagnostic: shows whether this device is on push or polling."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "push_mode"
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENUM
    # coordinator.push_mode values with ":" replaced, which state keys can't hold.
    _attr_options = ["push_active", "push_ready", "subs_ready", "polling"]

    def __init__(self, coordinator: MieleLanCoordinator) -> None:
        super().__init__(coordinator, "push_mode")

    @property
    def native_value(self) -> str:
        return self.coordinator.push_mode.replace(":", "_")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        e = self.coordinator.enrollment
        last = self.coordinator.last_push_at
        return {
            "supervision_ok": bool(e and e.supervision_ok),
            "subscription_routes": list(e.subscriptions_ok) if e else [],
            "push_count": self.coordinator.push_count,
            "last_push_at": (
                _dt.datetime.fromtimestamp(last, tz=_dt.timezone.utc).isoformat()
                if last else None
            ),
            "host_ip": e.host_ip if e else None,
            "fab": self.coordinator.fab,
        }
