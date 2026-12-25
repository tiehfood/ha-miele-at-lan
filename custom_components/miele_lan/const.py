"""Miele@LAN — constants."""

from __future__ import annotations

from enum import IntEnum
from typing import Any, Callable

DOMAIN = "miele_lan"
# hass.data key: entry_id -> {fab: host} of the appliances enrolled in this run.
DATA_ENROLLED_HOSTS = f"{DOMAIN}_enrolled_hosts"
DEFAULT_NAME = "Miele@LAN"

# mDNS service types Miele appliances advertise themselves under. Household
# appliances use `_mieleathome`; semi-professional ones (e.g. the PG8133
# dishwasher) use `_mielesemiprof`, with the same TXT records (`group=`,
# `devicetype=`, ...) and the same signed REST API on port 80. Keep this list
# in sync with the `zeroconf` entries in manifest.json. Our push listener
# advertises under every type too: a semi-professional appliance browses only
# its own type when looking for household peers (seen on a PG8133).
MIELE_SERVICE_TYPES: tuple[str, ...] = (
    "_mieleathome._tcp.local.",
    "_mielesemiprof._tcp.local.",
)

# Status values where program/phase/time fields are stale and should be hidden
# from the user. Mirrors the official Miele app's gating (RE'd from
# Oven.UI.1.dll:45992 BuildStateFor(OvenState) and
# LaundryCareMappi.UI.dll:38047 GetActionBarLeftText): the app's action bar
# only shows ProgramPhase when state == Running (5). We extend this to also
# hide for Off / On / Idle / Service / Default / Locked / NotConnected — the firmware
# keeps the last ProgramID/ProgramPhase cached until the next cycle starts.
IDLE_STATUSES = {1, 2, 8, 10, 12, 144, 145, 255}


def is_idle_state(state: dict[str, Any]) -> bool:
    """Whether `/State.Status` reflects an idle/no-programme appliance.

    Shared by sensor.py (gates stale program/phase/time fields) and
    coordinator.py (adaptive polling cadence) — both need the same
    "nothing interesting is currently happening" gate. A Status that
    `usable_status` rejects counts as idle.
    """
    status = usable_status(state)
    return status is None or status in IDLE_STATUSES


def usable_status(state: dict[str, Any]) -> int | None:
    """`/State.Status`, or None when it is missing, not an int or the reserved 0."""
    status = state.get("Status")
    if not isinstance(status, int) or status == STATUS_RESERVED:
        return None
    return status


def parse_minutes_field(field: Any) -> int | None:
    """Convert /State.RemainingTime/ElapsedTime/StartTime to total minutes.

    Appliances send [hours, minutes], both in a polled and in a pushed
    /State. A plain int of minutes is accepted too, kept for safety: no
    appliance is known to send one. The int shape earlier reports showed came
    out of asyncmiele's /State model, which no longer sits on the poll path.
    Negative values (e.g. the -32768 sentinel used elsewhere in /State) are
    not a meaningful duration and are treated as unsupported.

    Shared by sensor.py (RemainingTime/ElapsedTime/StartTime sensors) and
    api.py (the laundry Start precondition's delay-already-set check).
    """
    if (
        isinstance(field, list)
        and len(field) == 2
        and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in field)
    ):
        return field[0] * 60 + field[1]
    if isinstance(field, int) and not isinstance(field, bool) and field >= 0:
        return field
    return None


def remote_enable_slot[T](
    state: dict[str, Any], slot: int, convert: Callable[[Any], T], absent: T | None
) -> T | None:
    """`convert` of one slot of /State RemoteEnable.

    RemoteEnable is [fullRemoteControl, smartGrid, mobileStart]. `absent`
    when the field is missing or empty. None when it is not a list or is too
    short to hold the slot, so a shape nobody has seen is not shown as off.
    """
    value = state.get("RemoteEnable")
    if not value:
        return absent
    if not isinstance(value, list) or len(value) <= slot:
        return None
    return convert(value[slot])


def mobile_start_on(state: dict[str, Any]) -> bool | None:
    """Mobile Start from /State RemoteEnable slot 2.

    W2/T2 appliances report no RemoteEnable but RemoteStatus.IsActivated,
    which follows the Mobile Start setting; only a bool True counts as on.
    """
    remote_status = state.get("RemoteStatus")
    activated = isinstance(remote_status, dict) and remote_status.get("IsActivated") is True
    return remote_enable_slot(state, 2, bool, absent=activated)


def remote_control_off(state: dict[str, Any]) -> bool:
    """True when /State RemoteEnable reports full remote control as off.

    Only an int 0 in slot 0 counts; a bool, a string or a shape nobody has
    seen does not.
    """
    return bool(
        remote_enable_slot(
            state,
            0,
            lambda v: isinstance(v, int) and not isinstance(v, bool) and v == 0,
            False,
        )
    )


CONF_GROUP_ID = "group_id"
CONF_GROUP_KEY = "group_key"
CONF_ROUTE = "route"

# Cloud-pair config-entry keys.
CONF_COUNTRY = "country"
CONF_REGION = "region"              # EU / AS / EU2 (sales-company region)
CONF_REFRESH_TOKEN = "refresh_token"
CONF_DEVICES = "devices"            # list[{fabNr, deviceType, deviceName}] from cloud
CONF_HA_FAB = "ha_fab"              # our synthetic fab number
CONF_HA_PORT = "ha_port"            # which unprivileged port our listener uses
CONF_STATIC_IPS = "static_ips"      # optional dict fab→ip for users whose mDNS is flaky
STATIC_IPS_TEXT_FIELD = "static_ips_text"  # options-flow free-form fab=ip textarea field
CONF_ADVERTISE_ADDRESS = "advertise_address"  # optional override for the mDNS-advertised push-listener IP (issue #45)
CONF_PUSH_UPDATES = "push_updates"  # False: appliances are only polled, nothing is registered on them (#104)

DEFAULT_HA_PUSH_PORT = 18082

# /State action keys. There is no Resume value — the app resumes a paused
# programme by resending Start (1); see MieleLanClient.resume_process.
DEVICE_ACTION_WAKE = 2
PROCESS_ACTION_START = 1
PROCESS_ACTION_STOP = 2
PROCESS_ACTION_PAUSE = 3

# /State.Status values used by the per-family `ProcessAction` preconditions
# (see api.check_process_action_precondition). Sourced from the
# official app's own laundry gate (UserRequestsDopSource /
# DeviceStateExtensions): Stop needs Status in {waiting_to_start, in_use};
# Start needs Status == waiting_to_start, or Status == programmed with
# mobile start on, and a delay already set there skips the remote-control
# check (the app's DelayStart). 0 is reserved in the app's enum and has not
# been observed, so it is read like a missing Status.
STATUS_RESERVED = 0
STATUS_OFF = 1
STATUS_ON = 2
STATUS_PROGRAMMED = 3
STATUS_WAITING_TO_START = 4
STATUS_IN_USE = 5
STATUS_PAUSE = 6
STATUS_PROGRAM_ENDED = 7

# A programme can be picked while the appliance is on or already has one
# programmed, never while it waits for a delayed start, runs or is paused.
PROGRAM_SELECTABLE_STATUSES = frozenset({STATUS_ON, STATUS_PROGRAMMED})

# DOP2 GLOBAL_USER_REQ leaf — universal across oven, laundry, dishwasher.
USER_REQUEST_UNIT = 2
USER_REQUEST_LEAF = 1583

# DOP2 GLOBAL_PS_Select leaf — programme selection (#61).
PROGRAM_SELECT_UNIT = 2
PROGRAM_SELECT_LEAF = 1577
# DOP2 GLOBAL_ProgramList leaf — the programmes the appliance offers.
PROGRAM_LIST_LEAF = 1584
# DOP2 leaf with what a dryer's selected programme allows and uses: its
# drying steps and extras (see dop2.parse_dryer_options).
PROGRAM_OPTIONS_LEAF = 1574
# DOP2 GLOBAL_DeviceContext leaf. An H7264B oven answers it under unit 1
# (#61); laundry and dishwashers use unit 2.
DEVICE_CONTEXT_LEAF = 1585
OVEN_DEVICE_CONTEXT_UNIT = 1
# DOP2 leaf with the counters of a CM6: one item per counter, addressed by the
# counter's id. The ids are the ones Home Assistant's official Miele
# integration lists for the machine's menu.
CM6_COUNTERS_LEAF = 240
CM6_DRINK_COUNTERS: dict[int, str] = {
    24549: "all_coffees_count",
    24550: "all_teas_count",
    24551: "ristretto_count",
    24552: "cappuccino_count",
    24553: "espresso_count",
    24554: "coffee_count",
    24555: "long_coffee_count",
    24556: "cappuccino_italiano_count",
    24557: "latte_macchiato_count",
    24558: "caffe_latte_count",
    24560: "espresso_macchiato_count",
    24562: "flat_white_count",
    24563: "coffee_with_milk_count",
    24400: "coffee_pot_count",
    24564: "black_tea_count",
    24565: "herbal_tea_count",
    24566: "fruit_tea_count",
    24567: "green_tea_count",
    24568: "white_tea_count",
    24569: "japanese_tea_count",
    24571: "milk_foam_count",
    24572: "hot_milk_count",
    24573: "hot_water_count",
    24574: "very_hot_water_count",
}
CM6_COUNTERS: dict[int, str] = {
    24575: "drinks_until_descaling",
    24576: "drinks_until_brew_unit_degreasing",
    **CM6_DRINK_COUNTERS,
}

# Drying step bits of 2/1574 and 2/1577, named as the /State DryingStep a
# TWH780WP reported for each (64 -> 0, 16 -> 2, 4 -> 4, 512 -> 7).
DRYING_STEP_BITS: dict[int, str] = {
    4: "hand_iron_1",
    16: "normal",
    64: "extra_dry",
    512: "hygiene_dry",
}
# The 2/1577 and 2/1574 slot of a dryer's DryCare 40 extra (TWH780WP).
DRYCARE_40_SLOT = 10

# DOP2 GLOBAL_NTFCTN_Show leaf — what the appliance is telling the user (#15).
NOTIFICATIONS_LEAF = 131
# Info ids of a dishwasher, as the Miele app's dishwasher module maps them to
# texts. The id space is per appliance family: an oven uses the same numbers
# for other things.
DISHWASHER_NOTIFICATION_LABELS: dict[int, str] = {
    **dict.fromkeys((1, 2, 25, 601), "fault_restart"),
    **dict.fromkeys(
        (18, 19, 24, 26, 36, 38, 40, 42, 51, 78, 84, 85, 179, 594, 595, 600),
        "technical_fault",
    ),
    11: "water_drain_fault",
    **dict.fromkeys((12, 13, 14), "water_inlet_fault"),
    15: "intake_temperature_fault",
    33: "open_door_manually",
    70: "waterproof",
    92: "hygiene_info",
    170: "add_rinse_aid",
    171: "add_salt",
    173: "open_water_tap",
    177: "clean_filters",
    562: "door_open",
    604: "powerdisk_almost_empty",
    606: "insert_powerdisk",
    608: "autodos_cleaning",
    990: "close_door",
    991: "dishes_can_be_added",
    992: "remote_update",
    993: "demo_mode",
    994: "press_start",
    995: "powerdisk_change",
    **dict.fromkeys((6021, 6022), "autodos_fault"),
    6023: "powerdisk_empty",
    **dict.fromkeys((6051, 6052), "autodos_lid_open"),
    **dict.fromkeys((6070, 6071), "spray_arm_blocked"),
}
# Info and query ids of a CM7 coffee machine that ask the owner to do
# something, keyed by what the Miele app's CM7 table means by them (#121).
# Ids the app gives the same text key share a label.
CM7_NOTIFICATION_LABELS: dict[int, str] = {
    25000: "close_door",
    25001: "empty_drip_tray",
    25002: "insert_drip_tray",
    25007: "fill_water_container",
    25009: "insert_central_spout",
    25010: "fit_central_spout_cover",
    25011: "insert_brew_unit",
    25012: "close_ground_coffee_chute",
    **dict.fromkeys((25021, 25400), "water_container_empty"),
    # The panel shows the check-levels text for it, and removing the tank does not change it (#121).
    25025: "check_container_levels",
    **dict.fromkeys((25027, 25029), "empty_drip_tray_and_waste_container"),
    25028: "insert_drip_tray_and_waste_container",
    **dict.fromkeys((25030, 25412), "fill_bean_container"),
    25032: "open_door",
    25202: "descale",
    **dict.fromkeys((25203, 25805), "degrease_brew_unit"),
    **dict.fromkeys((25204, 25806), "clean_milk_pipework"),
    25245: "check_container_levels",
    25802: "water_container_empty_continue",
    25804: "start_descaling",
    25808: "fill_and_insert_bean_container",
    25809: "empty_waste_container",
}
# The /State ProgramPhase of a CM7 waiting on the owner at the appliance.
CM7_MESSAGE_PHASES = (10001, 10003)
NOTIFICATION_OTHER = "other"  # an id the table does not know


def notification_labels(cm7: bool) -> dict[int, str]:
    """The id table of the appliance family; ids mean other things in another."""
    return CM7_NOTIFICATION_LABELS if cm7 else DISHWASHER_NOTIFICATION_LABELS


def notification_keys(labels: dict[int, str]) -> list[str]:
    return [*sorted(set(labels.values())), NOTIFICATION_OTHER]


NOTIFICATION_KEYS: list[str] = notification_keys(DISHWASHER_NOTIFICATION_LABELS)
CM7_NOTIFICATION_KEYS: list[str] = notification_keys(CM7_NOTIFICATION_LABELS)


def notification_key(
    info_id: int, labels: dict[int, str] = DISHWASHER_NOTIFICATION_LABELS
) -> str:
    return labels.get(info_id, NOTIFICATION_OTHER)


# An oven takes one programme parameter per 2/1577 write: SelectionType 2 and
# the parameter's id, as the app's oven PsSelectMessage sends it (#61).
SELECTION_TYPE_PARAMETER = 2
PROGRAM_PARAMETER_TARGET_TEMPERATURE = 6  # U16, °C × 100
# `{"Error": n}` in the HTTP 500 an H7264B answers to a temperature outside
# the range of the selected programme; the old value stays.
DOP2_ERROR_TEMPERATURE_OUT_OF_RANGE = 29270
# `{"Error": n}` in the HTTP 500 a TWH780WP dryer answered to a 2/1577
# programme selection while Mobile Start was not active; the same write was
# accepted once Mobile Start was chosen and Start pressed at the machine.
DOP2_ERROR_MOBILE_START_INACTIVE = 28678

# Opcode → label.  Sourced from MieleDop2Structures.UserRequestOven (akappner/MieleRESTServer)
# and confirmed working on the H7560BP oven via DOP2 writes (light, switch on/off). Not
# universal: on a G7310 dishwasher (issue #16) the same opcodes answer HTTP 500 and have
# never switched the appliance — see set_power's leaf 2/1586 path in api.py.
OPCODE_STOP = 0x02
OPCODE_LIGHT_ON = 0x0D
OPCODE_LIGHT_OFF = 0x0E
OPCODE_SWITCH_ON = 0x10
OPCODE_SWITCH_OFF = 0x13
# The app's DetermineStopRequestHelper: a started oven that offers one of
# these user requests in DeviceContext field 9 is stopped with the first one
# it offers, in this order, instead of with STOP.
GENTLE_STOP_REQUESTS: tuple[int, ...] = (55, 56, 57)

# DOP2 leaf 2/1586 (GLOBAL_EnumApplianceState) — what the official Miele app
# actually calls for its power toggle (SetApplianceStateAsync), not
# GLOBAL_USER_REQ SWITCH_ON/SWITCH_OFF above. Hardware-verified on a Backoven
# H7560BP, firmware 09.14: on 500 (device asleep) the app wakes it, waits 3s,
# and retries once before giving up — see MieleLanClient.set_power.
APPLIANCE_STATE_UNIT = 2
APPLIANCE_STATE_LEAF = 1586
APPLIANCE_STATE_ON = 4    # GLOBAL_EnumApplianceState.NORMAL
APPLIANCE_STATE_OFF = 1   # GLOBAL_EnumApplianceState.OFF

# ---------------------------------------------------------------------------
# Legacy "Dop1" objects (hood ventilation, hood light, hood settings)
# ---------------------------------------------------------------------------
# Dop1 is a separate, older write mechanism from DOP2/GLOBAL_USER_REQ: a signed
# `POST /Devices/{fab}/DOP/` carrying {"Request": "<hex>"}, where the hex is
# "{ObjectId}{RequestType}00" followed by the object's own packed struct.
#
# It is the mechanism the official Miele app itself picks for hoods: its action
# providers try [Dop1, OpCode, Dop2, Default] in order and the Dop1 variant's
# `IsApplianceSpecificallySupported` is `ProtocolVersion == 2`, so on a
# ProtocolVersion==2 hood the app never reaches the DOP2 path. That matters
# here because GLOBAL_USER_REQ (leaf 2/1583) answers HTTP 404 outright on
# these hoods — see `MieleLanClient.write_user_request`. Everything below was
# recovered from the app's own action classes and then confirmed against real
# hardware; `coordinator.hood_dop1_supported` mirrors the app's gate.
DOP1_REQUEST_TYPE_READ = "01"
DOP1_REQUEST_TYPE_WRITE = "02"

# "ServiceDataExt_Lueftersteuerung" (ventilation control), from the app's
# SetFanPowerLevelBaseAction. 4-byte write section:
#   [0] Struktur_Version  = 0
#   [1] Luefterauswahl    = 0xFF (all/default fan)
#   [2] Luefterstufe      = 0..5 (FanPowerLevel: Off, 1, 2, 3, Booster, Interval;
#                           the app shows 5 as the second booster level)
#   [3] Luefterleistung   = 0
# Confirmed live: turning ON takes ~4s before /State.VentilationStep reflects
# it (motor spin-up); turning OFF is near-instant (<1s). No keep-alive needed.
DOP1_LUEFTERSTEUERUNG_OBJECT_ID = "8E01"

# "ServiceDataExt_Nachlaufzeit" — fan run-on time, from SetFanRunOnTimeBaseAction.
# 2-byte write section: [0] Struktur_Version = 0, [1] Nachlaufzeit in minutes.
# The app itself only offers the discrete RunOnTimeLevel values below.
DOP1_NACHLAUFZEIT_OBJECT_ID = "8E06"
RUN_ON_TIME_MINUTES: tuple[int, ...] = (0, 5, 15)

# "SwitchLight_W" — the hood's main cavity light, from the app's
# LightingDop1Actions / ToggleLightSourceAsync(MainLightsource, ...).
# 13-byte write section, all U16s big-endian:
#   [0]     Struktur_Version = 2 (VersionEnum.Version_2_BE)
#   [1]     Lichtquelle      = 1 (TypeLightSource.Licht_Kochfeld_ — main light)
#   [2]     Betriebszustand  = LightingMode: 4 (CookingMode) on, 0 (Off) off
#   [3:9]   Rot/Gruen/Blau_Dimmwert = 0
#   [9:11]  WW_Dimmwert      = brightness when on (0xFFFF full), 0 when off
#   [11:13] KW_Dimmwert      = 0
# Worth having alongside the plain `PUT /State {"Light":1|2}` path because it
# applies far faster on this firmware — measured ~0.8s vs ~4.9s to turn on.
DOP1_SWITCHLIGHT_OBJECT_ID = "1400"
DOP1_SWITCHLIGHT_STRUKTUR_VERSION = 2
DOP1_SWITCHLIGHT_LICHTQUELLE_MAIN = 1
DOP1_LIGHTINGMODE_OFF = 0
DOP1_LIGHTINGMODE_COOKING = 4

# "DeviceAction" — panel power, from the app's SwitchPowerStateAction for
# warming drawers and ApplianceStateAction for coffee machines. 2-byte write
# section: [0] Struktur_Version = 1, [1] Action (2 switch on, 3 switch off).
# On the older protocol the DOP2 power write answers 404, as on an ESW7010
# that the Miele cloud could still switch (#105).
DOP1_DEVICE_ACTION_OBJECT_ID = "1101"
DOP1_DEVICE_ACTION_STRUKTUR_VERSION = 1
DOP1_DEVICE_ACTION_SWITCH_ON = 2
DOP1_DEVICE_ACTION_SWITCH_OFF = 3

# Generic "Programmierfunktion" settings object (Setting_PF_Lesen/Schreiben_BE).
# One object id for both directions, distinguished by the request-type byte.
# Only the read is used here:
#   read  request: [0] Version = 0, [1:3] PF_ID (U16 BE)
#   read  section: [0] Version, [1:3] PF_ID, [3:7] Wert, [7:11] Min, [11:15] Max
#   write section: [0] Version = 0, [1:3] PF_ID (U16 BE), [3:7] Wert (U32 BE)
DOP1_SETTING_PF_OBJECT_ID = "1201"

# "SmartControl_GSD_Programmwahl_Lesen" — the programme and options chosen on
# a dishwasher, from the app's ExtrasForDop1Source. Read with an empty
# section. The answer's data after the 4-byte header (object id, message
# type, ack):
#   [0]      Version
#   [1]      Programm_ID, 0 when no programme is chosen
#   [2:4]    Extras: the options chosen, bits 0-6 Kurz, Sparsam, Trocken,
#            Unten_Intensiv, Einweichen, Vorspuelen, Zusatztrocknung
#   [4:6]    MoeglicheExtras: the options that can be chosen now, same bits
#   [6]      MoeglicheSTVWTypen (delayed start types)
#   [7:13]   Prognose: remaining minutes and hours, energy, water, longest run
#   [13:15]  Extras_unterstuetzt, used by the app on ProfiLine models only
# A G6840 (EK039W 02.72) answered ack 3 without data while off, ack 2 while
# on without a programme, and kept programme and options through the run
# and after its end (#125).
DOP1_GSD_PROGRAMMWAHL_LESEN_OBJECT_ID = "8907"

# Hood Programmierfunktion ids (ProgrammierfunktionEnum; DA_* = Dunstabzug).
PF_DA_FETTFILTER_GRENZE_AKTUELL = 40010   # current grease-filter saturation grade
PF_DA_KOHLEFILTER_GRENZE_AKTUELL = 40011  # current charcoal-filter saturation grade

# ---------------------------------------------------------------------------
# Appliance taxonomy
# ---------------------------------------------------------------------------
# Mirror of HA core `miele.const.MieleAppliance`, which itself mirrors the
# Miele API enum. We use this to filter per-entity availability — not every
# entity makes sense for every device type.


class MieleAppliance(IntEnum):
    """Miele device-type enum (matches the cloud's `deviceType` field)."""

    WASHING_MACHINE = 1
    TUMBLE_DRYER = 2
    WASHING_MACHINE_SEMI_PROFESSIONAL = 3
    TUMBLE_DRYER_SEMI_PROFESSIONAL = 4
    WASHING_MACHINE_PROFESSIONAL = 5
    DRYER_PROFESSIONAL = 6
    DISHWASHER = 7
    DISHWASHER_SEMI_PROFESSIONAL = 8
    DISHWASHER_PROFESSIONAL = 9
    OVEN = 12
    OVEN_MICROWAVE = 13
    HOB_HIGHLIGHT = 14
    STEAM_OVEN = 15
    MICROWAVE = 16
    COFFEE_SYSTEM = 17
    HOOD = 18
    FRIDGE = 19
    FREEZER = 20
    FRIDGE_FREEZER = 21
    ROBOT_VACUUM_CLEANER = 23
    WASHER_DRYER = 24
    DISH_WARMER = 25
    HOB_INDUCTION = 27
    STEAM_OVEN_COMBI = 31
    WINE_CABINET = 32
    WINE_CONDITIONING_UNIT = 33
    WINE_STORAGE_CONDITIONING_UNIT = 34
    STEAM_OVEN_MICRO = 45
    DIALOG_OVEN = 67
    WINE_CABINET_FREEZER = 68
    STEAM_OVEN_MK2 = 73
    HOB_INDUCT_EXTR = 74
    UNKNOWN = 2147483647  # int.MaxValue sentinel — our own HA peer uses this


# Pre-computed family tuples so per-platform entity tables stay readable.
OVEN_FAMILY: tuple[MieleAppliance, ...] = (
    MieleAppliance.OVEN,
    MieleAppliance.OVEN_MICROWAVE,
    MieleAppliance.STEAM_OVEN,
    MieleAppliance.MICROWAVE,
    MieleAppliance.STEAM_OVEN_COMBI,
    MieleAppliance.STEAM_OVEN_MICRO,
    MieleAppliance.DIALOG_OVEN,
    MieleAppliance.STEAM_OVEN_MK2,
)

# Ovens that heat to a set temperature. A plain microwave only has power levels.
TARGET_TEMPERATURE_FAMILY: tuple[MieleAppliance, ...] = tuple(
    t for t in OVEN_FAMILY if t is not MieleAppliance.MICROWAVE
)

LAUNDRY_FAMILY: tuple[MieleAppliance, ...] = (
    MieleAppliance.WASHING_MACHINE,
    MieleAppliance.WASHING_MACHINE_SEMI_PROFESSIONAL,
    MieleAppliance.WASHING_MACHINE_PROFESSIONAL,
    MieleAppliance.TUMBLE_DRYER,
    MieleAppliance.TUMBLE_DRYER_SEMI_PROFESSIONAL,
    MieleAppliance.DRYER_PROFESSIONAL,
    MieleAppliance.WASHER_DRYER,
)

# Washing machines only (no dryers or washer-dryers): what the 2/1585
# lifetime energy and water sensors are verified for in the laundry family.
WASHER_TYPES: tuple[MieleAppliance, ...] = (
    MieleAppliance.WASHING_MACHINE,
    MieleAppliance.WASHING_MACHINE_SEMI_PROFESSIONAL,
    MieleAppliance.WASHING_MACHINE_PROFESSIONAL,
)

# Tumble dryers only: they keep a 2/1585 lifetime energy total but no water.
DRYER_TYPES: tuple[MieleAppliance, ...] = (
    MieleAppliance.TUMBLE_DRYER,
    MieleAppliance.TUMBLE_DRYER_SEMI_PROFESSIONAL,
    MieleAppliance.DRYER_PROFESSIONAL,
)

# Dryers have no TwinDos; their 2/1585 slot is neither inserted nor supported.
TWINDOS_TYPES: tuple[MieleAppliance, ...] = (
    *WASHER_TYPES,
    MieleAppliance.WASHER_DRYER,
)

DISHWASHER_FAMILY: tuple[MieleAppliance, ...] = (
    MieleAppliance.DISHWASHER,
    MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL,
    MieleAppliance.DISHWASHER_PROFESSIONAL,
)

# Dishwashers whose ExtendedState on the old protocol carries the cycle's
# energy and water (the app's DeviceState_Redesign layout, extended_state.py).
DOP1_DISHWASHER_TYPES: tuple[MieleAppliance, ...] = (
    MieleAppliance.DISHWASHER,
    MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL,
)

# Cycle devices = devices that run a "program" with phases, remaining time, etc.
CYCLE_FAMILY: tuple[MieleAppliance, ...] = (
    *OVEN_FAMILY, *LAUNDRY_FAMILY, *DISHWASHER_FAMILY,
)

# Devices that get the /State ProcessAction Start/Stop buttons (button.py:
# start_process, stop_process). Mirrors what the official app actually
# offers over `/State`: laundry's UserRequestsDopSource offers Start(1)/
# Stop(2) this way, and the dishwasher's app UI offers Start/Stop too
# (its wire path is native code we couldn't decompile, so not verified
# to also go through `/State`). Ovens are deliberately excluded — DOP1
# ovens hardcode Start as unavailable and
# DOP2 ovens use DOP2 GLOBAL_USER_REQ requests instead (the existing
# stop_program button), so a second, unproven `/State` Start/Stop pair
# would just leave an oven owner guessing which button to press.
START_STOP_PROCESS_FAMILY: tuple[MieleAppliance, ...] = (
    *LAUNDRY_FAMILY, *DISHWASHER_FAMILY,
)

# Appliances whose power the app switches with the Dop1 DeviceAction object
# when they are on the older protocol (ProtocolVersion 2).
DOP1_POWER_FAMILY: tuple[MieleAppliance, ...] = (
    MieleAppliance.DISH_WARMER,
    MieleAppliance.COFFEE_SYSTEM,
)

HOB_FAMILY: tuple[MieleAppliance, ...] = (
    MieleAppliance.HOB_HIGHLIGHT,
    MieleAppliance.HOB_INDUCTION,
    MieleAppliance.HOB_INDUCT_EXTR,
)


COOLING_FAMILY: tuple[MieleAppliance, ...] = (
    MieleAppliance.FRIDGE,
    MieleAppliance.FREEZER,
    MieleAppliance.FRIDGE_FREEZER,
)

WINE_FAMILY: tuple[MieleAppliance, ...] = (
    MieleAppliance.WINE_CABINET,
    MieleAppliance.WINE_CONDITIONING_UNIT,
    MieleAppliance.WINE_STORAGE_CONDITIONING_UNIT,
    MieleAppliance.WINE_CABINET_FREEZER,
)

# No programme to follow, so no fast mid-programme poll: cooling and wine
# appliances report Status 5 all the time, and a hood reports it while the fan
# runs; a DAS 4920 dropped off Wi-Fi under the fast poll and stayed up without it (#104).
NO_PROGRAMME_FAMILY: tuple[MieleAppliance, ...] = (
    *COOLING_FAMILY,
    *WINE_FAMILY,
    MieleAppliance.HOOD,
)

# Devices that have a cavity / cabinet light controllable via /State.Light.
LIGHTABLE_FAMILY: tuple[MieleAppliance, ...] = (
    *OVEN_FAMILY,
    MieleAppliance.COFFEE_SYSTEM,
    MieleAppliance.HOOD,
    *WINE_FAMILY,
)

# Devices with deep-standby (need a Wake action before remote control wakes them).
#
# RE notes (from live /State probes 2026-05-21):
#  - oven: has DeviceAction + StandbyState   → Wake supported ✓
#  - dryer: has DeviceAction + StandbyState  → Wake supported ✓
#  - hob: no DeviceAction in /State          → Wake DOES NOT apply ✗
#  - fridge: no DeviceAction (always running)→ Wake DOES NOT apply ✗
#
# Wake is meaningful only for appliances that genuinely go to deep standby
# (cycle devices + coffee). Not the dish warmer: the app's warming-drawer
# module never writes /State DeviceAction and a drawer rejects it.
WAKEABLE_FAMILY: tuple[MieleAppliance, ...] = (
    *CYCLE_FAMILY,
    MieleAppliance.COFFEE_SYSTEM,
)

# Devices that physically have a door we can sense.
DOORED_FAMILY: tuple[MieleAppliance, ...] = (
    *OVEN_FAMILY, *LAUNDRY_FAMILY, *DISHWASHER_FAMILY,
    *COOLING_FAMILY, *WINE_FAMILY,
    MieleAppliance.DISH_WARMER,
)

# Power switch — devices that can be switched on/off remotely (panel power),
# not the same as Start/Stop of a program (which is heat-gated).
POWERABLE_FAMILY: tuple[MieleAppliance, ...] = (
    *OVEN_FAMILY, *DISHWASHER_FAMILY,
    # Laundry: set_power switched a WTR870 washer-dryer (EK037, FW 04.05)
    # off, and on again from off. Only once 2/1585 has answered, see
    # MieleLanCoordinator.device_context_answered.
    *LAUNDRY_FAMILY,
    MieleAppliance.DISH_WARMER,
    MieleAppliance.COFFEE_SYSTEM,
    MieleAppliance.HOOD,
)


def wants_power_switch(device_type: MieleAppliance, *, hood_dop1_supported: bool) -> bool:
    """Whether `device_type` should get the power switch entity.

    Dop1-capable hoods (ProtocolVersion 2) are the one POWERABLE_FAMILY
    exception: GLOBAL_USER_REQ answers 404 on them outright (see the
    DOP1_* leaf comment above), and the fan entity already covers on/off
    via `set_fan_level(0)` — a second, permanently-broken entity would
    only confuse users. Non-Dop1 hoods (ProtocolVersion 3/4) get no fan
    entity at all, and we have no evidence either way on whether they
    accept a DOP2 power write, so they keep the switch rather than lose
    their only remaining power control. This gate only decides whether
    the entity exists — `set_power` prefers leaf 2/1586 (what the
    official app itself uses) with leaf 2/1583 as a fallback, and neither
    is guaranteed to work on every model in the family.
    """
    if device_type not in POWERABLE_FAMILY:
        return False
    if device_type is MieleAppliance.HOOD:
        return not hood_dop1_supported
    return True
