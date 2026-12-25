"""Programme-name tables that depend on the protocol generation.

Appliances on the older protocol (ProtocolVersion 2) number their
programmes differently from the newer ones (3 and 4), and the Miele app
picks its name table accordingly. The tables per appliance type in
`sensor.py` stay the fallback for every case not listed here, including an
appliance whose protocol version is not known yet.
"""

from __future__ import annotations

import re

from . import enums, laundry_programs, oven_programs_dop1
from .const import DISHWASHER_FAMILY, MieleAppliance

OLD_PROTOCOL = 2
NEW_PROTOCOLS = (3, 4)

# Ids that mean one programme on a newer dishwasher and another on an older
# one. Every other id is the same on both, or exists on one of them only.
DISHWASHER_NEW: dict[int, str] = enums.DishWasherProgramId | {
    8: "automatic",
    26: "short",
    27: "universal",
    28: "intensive",
    29: "glasses",
    30: "hygiene",
    31: "eco",
    32: "plastics",
    33: "cold_pre_wash",
    34: "eco",
    35: "eco",
    42: "rice_special",
    44: "power_wash",
}
DISHWASHER_OLD: dict[int, str] = enums.DishWasherProgramId | {
    8: "solar_save",
    9: "automatic",
    33: "automatic",
}

# Newer ovens of every kind share one id space; the two tables only differ
# in which name wins for the few ids both hold.
_OVEN_NEW: dict[int, str] = enums.SteamOvenMicroProgramId | enums.OvenProgramId
_STEAM_OVEN_MICRO_NEW: dict[int, str] = enums.OvenProgramId | enums.SteamOvenMicroProgramId
_OVEN_NEW_TYPES = frozenset({
    MieleAppliance.OVEN,
    MieleAppliance.OVEN_MICROWAVE,
    MieleAppliance.STEAM_OVEN,
    MieleAppliance.STEAM_OVEN_COMBI,
    MieleAppliance.STEAM_OVEN_MK2,
    MieleAppliance.DIALOG_OVEN,
    MieleAppliance.MICROWAVE,
})

_WASHER_NEW: dict[int, str] = enums.WashingMachineProgramId | laundry_programs.WASHER_NEW_PROTOCOL
_WASHER_OLD: dict[int, str] = enums.WashingMachineProgramId | laundry_programs.WASHER_OLD_PROTOCOL
_WASHER_SEMI: dict[int, str] = _WASHER_NEW | laundry_programs.WASHER_SEMI_PROFESSIONAL
_WASHER_TYPES = frozenset({MieleAppliance.WASHING_MACHINE, MieleAppliance.WASHER_DRYER})

# The table per appliance type mixes both numberings for 1 to 259: keep only
# what lies outside, then add the names of one generation.
_DRYER_OTHER_IDS = {
    i: name for i, name in enums.TumbleDryerProgramId.items() if not 1 <= i <= 259
}
_DRYER_NEW: dict[int, str] = _DRYER_OTHER_IDS | laundry_programs.DRYER_NEW_PROTOCOL
_DRYER_SEMI: dict[int, str] = _DRYER_NEW | laundry_programs.DRYER_SEMI_PROFESSIONAL
# An older dryer reports ten times the programme number plus a variant digit.
# Ids below 10 and the two variants owners have reported keep their names.
_DRYER_OLD: dict[int, str] = (
    _DRYER_OTHER_IDS
    | {i: name for i, name in enums.TumbleDryerProgramId.items() if 1 <= i <= 9}
    | {
        tens * 10 + variant: name
        for tens, name in laundry_programs.DRYER_OLD_PROTOCOL_TENS.items()
        for variant in range(10)
    }
    | {26: "cottons_eco", 131: "gentle_denim"}
)
# The TMV84x models report 24 for Cottons hygiene.
_DRYER_OLD_TMV84: dict[int, str] = _DRYER_OLD | {24: "cottons_hygiene"}

# Coffee machines of the CM7 series. Other coffee families number their
# drinks differently, so these names hold for CM7 only.
CM7_PROGRAMS: dict[int, str] = {
    24000: "no_program",
    24001: "ristretto",
    24002: "espresso",
    24003: "coffee",
    24004: "long_coffee",
    24005: "cappuccino",
    24006: "cappuccino_italiano",
    24007: "latte_macchiato",
    24008: "caffe_latte",
    24009: "caffe_americano",
    24010: "espresso_macchiato",
    24011: "long_black",
    24012: "flat_white",
    24013: "cafe_au_lait",
    24014: "green_tea",
    24015: "black_tea",
    24016: "herbal_tea",
    24017: "fruit_tea",
    24018: "hot_water",
    24019: "milk_froth",
    24020: "hot_milk",
    24030: "coffee_pot",
    24031: "teapot",
    # The machine shows a message and waits for an answer at the appliance.
    24060: "waiting_at_appliance",
}
CM7_PHASES: dict[int, str] = {
    10000: "not_running",
    10001: "waiting_at_appliance",
    10003: "waiting_at_appliance",
    24001: "heating_up",
    24002: "espresso",
    24003: "espresso",
    24004: "hot_milk",
    24005: "milk_froth",
    24006: "hot_water",
}

# Coffee machines of the CM6 series on the newer protocol. The names are the
# ones Home Assistant core's official Miele integration uses.
CM6_CHECK_APPLIANCE = 17004
CM6_PROGRAMS: dict[int, str] = {
    **dict.fromkeys((
        0, -1,
    ), "no_program"),
    CM6_CHECK_APPLIANCE: "check_appliance",
    **dict.fromkeys((
        24000, 24032, 24064, 24096, 24128,
    ), "ristretto"),
    **dict.fromkeys((
        24001, 24033, 24065, 24097, 24129,
    ), "espresso"),
    **dict.fromkeys((
        24002, 24034, 24066, 24098, 24130,
    ), "coffee"),
    **dict.fromkeys((
        24003, 24035, 24067, 24099, 24131,
    ), "long_coffee"),
    **dict.fromkeys((
        24004, 24036, 24068, 24100, 24132,
    ), "cappuccino"),
    **dict.fromkeys((
        24005, 24037, 24069, 24101, 24133,
    ), "cappuccino_italiano"),
    **dict.fromkeys((
        24006, 24038, 24070, 24102, 24134,
    ), "latte_macchiato"),
    **dict.fromkeys((
        24007, 24039, 24071, 24135,
    ), "espresso_macchiato"),
    **dict.fromkeys((
        24008, 24040, 24072, 24104, 24136,
    ), "cafe_au_lait"),
    **dict.fromkeys((
        24009, 24041, 24073, 24105, 24137,
    ), "caffe_latte"),
    24010: "caffe_americano",
    24011: "long_black",
    **dict.fromkeys((
        24012, 24044, 24076, 24108, 24140,
    ), "flat_white"),
    **dict.fromkeys((
        24013, 24045, 24077, 24109, 24141,
    ), "very_hot_water"),
    **dict.fromkeys((
        24014, 24046, 24078, 24110, 24142,
    ), "hot_water"),
    **dict.fromkeys((
        24015, 24047, 24079, 24111, 24143,
    ), "hot_milk"),
    **dict.fromkeys((
        24016, 24048, 24080, 24112, 24144,
    ), "milk_foam"),
    **dict.fromkeys((
        24017, 24049, 24081, 24113, 24145,
    ), "black_tea"),
    **dict.fromkeys((
        24018, 24050, 24082, 24114, 24146,
    ), "herbal_tea"),
    **dict.fromkeys((
        24019, 24051, 24083, 24115, 24147,
    ), "fruit_tea"),
    **dict.fromkeys((
        24020, 24052, 24084, 24116, 24148,
    ), "green_tea"),
    **dict.fromkeys((
        24021, 24053, 24085, 24117, 24149,
    ), "white_tea"),
    **dict.fromkeys((
        24022, 24086, 24118, 24150, 24054,
    ), "japanese_tea"),
    24023: "chai_latte",
    24400: "coffee_pot",
    24407: "barista_assistant",
    **dict.fromkeys((
        16016, 16018, 16019, 16020, 16021, 16027, 16033, 16035,
        16037, 24500, 24502, 24503, 24504, 24506, 24513, 24516,
        24537, 24542, 24549, 24550, 24551, 24552, 24553, 24554,
        24555, 24556, 24557, 24558, 24560, 24562, 24563, 24564,
        24565, 24566, 24567, 24568, 24569, 24571, 24572, 24573,
        24574, 24575, 24576, 24800, 24801, 24813,
    ), "appliance_settings"),
    **dict.fromkeys((
        24750, 24759, 24773, 24787, 24788,
    ), "appliance_rinse"),
    24758: "intermediate_rinsing",
    24778: "automatic_maintenance",
    24751: "descaling",
    24753: "brewing_unit_degrease",
    24754: "milk_pipework_rinse",
    24789: "milk_pipework_clean",
}
CM6_PHASES: dict[int, str] = {
    **dict.fromkeys((
        0, 4352, 65535,
    ), "not_running"),
    3073: "heating_up",
    4353: "espresso",
    4354: "hot_milk",
    4355: "milk_foam",
    **dict.fromkeys((
        4361, 4404,
    ), "dispensing"),
    4369: "pre_brewing",
    4377: "grinding",
    4385: "second_espresso",
    4393: "second_pre_brewing",
    4401: "second_grinding",
    4405: "rinse",
}

# "H6860BP" -> generation 6, class 8.
_MODEL_CLASS = re.compile(r"^\D+\d(\d)\d\d")


def _model_class(model: str) -> int | None:
    match = _MODEL_CLASS.match(model)
    return int(match.group(1)) if match else None


def _old_oven_table(device_type: MieleAppliance, model: str) -> dict[int, str] | None:
    if device_type is MieleAppliance.OVEN:
        if _model_class(model) in (1, 2):
            return oven_programs_dop1.OVEN_CLASS_1_2
        return oven_programs_dop1.OVEN
    if device_type is MieleAppliance.OVEN_MICROWAVE:
        return oven_programs_dop1.OVEN_MICROWAVE
    if device_type is MieleAppliance.STEAM_OVEN:
        return oven_programs_dop1.STEAM_OVEN
    if device_type is MieleAppliance.STEAM_OVEN_COMBI:
        if _model_class(model) in (3, 4):
            return oven_programs_dop1.STEAM_OVEN_COMBI_CLASS_3_4
        return oven_programs_dop1.STEAM_OVEN_COMBI
    if device_type is MieleAppliance.STEAM_OVEN_MICRO:
        return oven_programs_dop1.STEAM_OVEN_MICRO
    return None


def is_cm7(device_type: MieleAppliance, protocol_version: int | None, model: str) -> bool:
    """A CM7 coffee machine, as the Miele app tells it apart. `model` is the
    TechType without whitespace, upper case."""
    return (
        device_type is MieleAppliance.COFFEE_SYSTEM
        and protocol_version in NEW_PROTOCOLS
        and model.startswith("CM7")
    )


def is_cm6(device_type: MieleAppliance, protocol_version: int | None, model: str) -> bool:
    """A CM6 coffee machine on the newer protocol."""
    return (
        device_type is MieleAppliance.COFFEE_SYSTEM
        and protocol_version in NEW_PROTOCOLS
        and model.startswith("CM6")
    )


def program_id_table(
    device_type: MieleAppliance, protocol_version: int | None, model: str
) -> dict[int, str] | None:
    """The ProgramID names for this appliance, or None when the table per
    appliance type applies. `model` is the TechType without whitespace."""
    if is_cm7(device_type, protocol_version, model):
        return CM7_PROGRAMS
    if is_cm6(device_type, protocol_version, model):
        return CM6_PROGRAMS
    if device_type is MieleAppliance.WASHING_MACHINE_SEMI_PROFESSIONAL:
        return _WASHER_SEMI
    if device_type is MieleAppliance.TUMBLE_DRYER_SEMI_PROFESSIONAL:
        return _DRYER_SEMI
    if protocol_version == OLD_PROTOCOL:
        if device_type in DISHWASHER_FAMILY:
            return DISHWASHER_OLD
        if device_type in _WASHER_TYPES:
            return _WASHER_OLD
        if device_type is MieleAppliance.TUMBLE_DRYER:
            return _DRYER_OLD_TMV84 if "TMV84" in model else _DRYER_OLD
        return _old_oven_table(device_type, model)
    if protocol_version in NEW_PROTOCOLS:
        if device_type in DISHWASHER_FAMILY:
            return DISHWASHER_NEW
        if device_type in _WASHER_TYPES:
            return _WASHER_NEW
        if device_type is MieleAppliance.TUMBLE_DRYER:
            return _DRYER_NEW
        if device_type in _OVEN_NEW_TYPES:
            return _OVEN_NEW
        if device_type is MieleAppliance.STEAM_OVEN_MICRO:
            return _STEAM_OVEN_MICRO_NEW
    return None


def program_phase_table(
    device_type: MieleAppliance, protocol_version: int | None, model: str
) -> dict[int, str] | None:
    """The ProgramPhase names for this appliance, or None when the table per
    appliance type applies. `model` is the TechType without whitespace."""
    if is_cm7(device_type, protocol_version, model):
        return CM7_PHASES
    if is_cm6(device_type, protocol_version, model):
        return CM6_PHASES
    return None
