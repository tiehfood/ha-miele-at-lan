"""Parser for the hob's `/State.ExtendedState` binary blob.

Layout RE'd from `MACI_DS_HobExtendedData` in the InfoControl APK
(`Miele.Modules.Hobs.ApplianceCommunication.ApplianceData.Dop1.dll`, the same
struct also exposed as DOP2 object id 31). The blob is a hex-encoded byte
array; on a 6-zone induction hob (KM-series) it is 62 bytes long.

Field offsets (verified live 2026-05-22 on KM7576 with Boost I active on
zone 3: byte 14 = 0x11 (=level 9), byte 15 = 0x48 → bit 3 = pot detected,
bits 6-7 = 01 = Boost I):

    Offset  Type  Field
       0    u8    MainState (0x05 active / 0x0D idle on KM7576)
       1    u8    TimerSeconds (cooktop-wide cook timer countdown)
       2    u8    TimerMinutes
       3    u8    TimerHours
       4    u8    Type
       5    u8    CommonError
       6    u8    CommonInformation             — bitfield (see below)
       7    u8    Kochfeldinformationen         — bitfield (see below)
     8+3n   u8    PowerLevelZone<n+1>           (n = 0..5)
     9+3n   u8    InfoZone<n+1>                 — bitfield (see below)
    10+3n   u8    ErrorHintZone<n+1>
    26+4n   u16   StartTimeZone<n+1>            (minutes from midnight)
    28+4n   u16   DurationZone<n+1>             (minutes programmed)
    50+n    u8    KeyZone<n+1>                  — last sensor pressed

The InfoZone byte is a `Info_Kochstelle_Kochstelle_<n>` bitfield (LSB-numbered):

    bit 0   Ankochautomatik    — auto pre-boil ("boost to set point")
    bit 1   Variozone_1        — bridged zone half 1 active
    bit 2   Variozone_2        — bridged zone half 2 active
    bit 3   Topf_erkannt       — pot detected on the zone
    bit 4   Topfgroesse_VZ1    — pot fits VarioZone 1
    bit 5   Topfgroesse_VZ2    — pot fits VarioZone 2
    bit 6-7 Boosterfunktion    — 0 off, 1 Boost I, 2 Boost II, 3 Boost III

The Kochfeldinformationen byte (offset 7) is a bitfield too; the only part
the official app reads from it (`GetExistingCooktops()` in the same DLL) is:

    bits 1-4  Anzahl_der_Kochstellen  — number of installed cooking zones

The app gates `Cooktop1..6` purely on this count, no model lookup. We mirror
that — see `_station_count`. A KM8684 capture confirms it (byte 7 = 0x0B,
five zones); a decoded 0 or >6 still falls back to 6 zones as a guard.

The CommonInformation byte (offset 6) is the `Allg_Kochfeldinformationen`
bitfield:

    bit 2   STOP_Zustand                — Stop&Go active
    bit 3   Kochfeld_verriegelt         — hob locked
    bit 4   Leistungsstufenverdopplung  — power-level doubling

Bits 0 Second_Control, 1 Local_Control, 5 Messebetrieb and 6
Anzahl_Leistungsstufen_pro_Kochzone complete it. The app reads only bits 2
and 4; the parser reads bit 4 (`power_levels_doubled`). A KM8684 capture
sets it and has half steps.

Offset 56+n is the `TempControl` byte for zone n+1 (n = 0..5):

    bits 0-3  Benutzereinstellung     — TempControl setting
    bit 4     Zieltemperatur          — target temperature reached
    bit 5     Konflikt
    bit 6     Bestaetigung_notwendig  — confirmation needed
    bit 7     Spulenkonflikt

The app puts 22 bytes in front of the blob and reads it as the DOP1
DeviceState, so offsets 0-55 map to `Geraetespezifische_Informationen` and
56-61 to `TempControl`. The byte-6 bits and the 56-61 layout come from that
app struct, not from a capture, and the parser does not decode 56-61.
"""

from __future__ import annotations

from dataclasses import dataclass


# ---------------------------------------------------------------------------
# InfoZone bitfield helpers
# ---------------------------------------------------------------------------

def _bit(byte: int, n: int) -> bool:
    return bool((byte >> n) & 1)


def _station_count(kochfeldinformationen: int) -> int:
    """Number of cooking zones from Anzahl_der_Kochstellen (bits 1-4).

    Confirmed on a KM8684 capture: byte 7 = 0x0B gives five zones. Falls
    back to 6 for 0 or >6, so firmware that reports a count we can't trust
    keeps behaving as it always has.
    """
    count = (kochfeldinformationen >> 1) & 0x0F
    return count if 1 <= count <= 6 else 6


@dataclass(frozen=True)
class HobZone:
    """One cooking zone's decoded fields. All 0 / False / None when the
    zone is off or not installed on the model."""

    power_level: int             # raw 0..23 (or 100..107 residual, etc.)
    booster: int                 # 0/1/2/3 (off, I, II, III)
    pot_detected: bool
    ankochautomatik: bool
    variozone_1: bool
    variozone_2: bool
    pot_fits_variozone_1: bool
    pot_fits_variozone_2: bool
    error_hint: int              # raw u8
    start_time_minutes: int      # 0..1439 minutes from midnight (programmed start)
    duration_minutes: int        # 0..1439 minutes
    key: int                     # raw u8 of last touched key


@dataclass(frozen=True)
class HobExtended:
    """Decoded view of `MACI_DS_HobExtendedData`."""

    main_state: int
    timer_seconds: int
    timer_minutes: int
    timer_hours: int
    type_code: int
    common_error: int
    common_information: int
    kochfeldinformationen: int
    zones: tuple[HobZone, ...]   # index 0 = zone 1; len() == station count

    @property
    def power_levels_doubled(self) -> bool:
        """Whether the power codes count half steps (CommonInformation bit 4).

        Without it the app reads code n as the whole level n (#115).
        """
        return _bit(self.common_information, 4)

    @property
    def cooktop_timer_minutes(self) -> int:
        """Cooktop-wide cook timer countdown, normalised to minutes."""
        return self.timer_hours * 60 + self.timer_minutes


def _zone_minutes(pair: bytes) -> int:
    """A zone start or end time: minutes in the low six bits of the first
    byte, hours in the second. The top two bits of the first byte are the
    time type and not part of the value."""
    if len(pair) < 2:
        return 0
    return pair[1] * 60 + (pair[0] & 0x3F)


def parse_hob_extended_state(hex_str: str | None) -> HobExtended | None:
    """Decode the hex-encoded `/State.ExtendedState` blob into a `HobExtended`.

    Returns None when the blob is missing, malformed, or too short.
    """
    if not isinstance(hex_str, str) or not hex_str:
        return None
    try:
        b = bytes.fromhex(hex_str)
    except ValueError:
        return None
    if len(b) < 56:
        return None

    zones: list[HobZone] = []
    for n in range(_station_count(b[7])):
        power = b[8 + 3 * n]
        info = b[9 + 3 * n]
        err = b[10 + 3 * n]
        start = _zone_minutes(b[26 + 4 * n:28 + 4 * n])
        dur = _zone_minutes(b[28 + 4 * n:30 + 4 * n])
        key = b[50 + n] if 50 + n < len(b) else 0
        zones.append(HobZone(
            power_level=power,
            booster=(info >> 6) & 0x3,
            ankochautomatik=_bit(info, 0),
            variozone_1=_bit(info, 1),
            variozone_2=_bit(info, 2),
            pot_detected=_bit(info, 3),
            pot_fits_variozone_1=_bit(info, 4),
            pot_fits_variozone_2=_bit(info, 5),
            error_hint=err,
            start_time_minutes=start,
            duration_minutes=dur,
            key=key,
        ))
    return HobExtended(
        main_state=b[0],
        timer_seconds=b[1],
        timer_minutes=b[2],
        timer_hours=b[3],
        type_code=b[4],
        common_error=b[5],
        common_information=b[6],
        kochfeldinformationen=b[7],
        zones=tuple(zones),
    )


def hob_zone_count(state: dict) -> int:
    """Number of cooking zones for gating per-zone entities, from `/State`.

    5 on the KM8684 capture (byte 7 = 0x0B). 6 when `ExtendedState` is
    missing or unparseable — the same default `_station_count` falls back
    to for a count of 0 or >6.
    """
    ext = parse_hob_extended_state(state.get("ExtendedState"))
    return len(ext.zones) if ext else 6


# Observed on KMDA7634 and KMDA7876 / EK039W firmware 02.80. Keep the exact layout
# restriction until other payload versions have been captured and verified.
KMDA7876_EXTENDED_STATE_LENGTH = 66
KMDA7876_EXTRACTOR_SPEED_OFFSET = 62
EXTRACTOR_SPEED_LABELS = {0: "off", 1: "1", 2: "2", 3: "3", 4: "boost"}


def parse_kmda7876_extractor_speed(hex_str: str | None) -> str | None:
    """Read KMDA7634 and KMDA7876 extractor speed (byte 62).

    Verified with off, levels 1/2/3 and Boost captures. Byte 63 is an
    unverified flag, not part of the speed. Auto mode is not decoded.
    The caller must gate this device-specific layout by model.
    """
    if not isinstance(hex_str, str):
        return None
    try:
        payload = bytes.fromhex(hex_str)
    except ValueError:
        return None
    if len(payload) != KMDA7876_EXTENDED_STATE_LENGTH:
        return None
    return EXTRACTOR_SPEED_LABELS.get(payload[KMDA7876_EXTRACTOR_SPEED_OFFSET])


# The blob of a washing machine on the old protocol (ProtocolVersion 2), as
# the Miele app decodes it: a 3-byte header (appliance kind, layout version)
# and a 64-byte data section, the same for every model. Both counters are
# big-endian u16. Checked on a WMV960 WPS (XKM3100W, firmware 02.72) against
# the Miele app every few seconds during a 60 C cotton cycle, 2026-11-03:
# water rose 23 -> 68 litres, energy went 14 -> 15 (1.4 -> 1.5 kWh), and both
# kept their final values after the cycle ended. The blob is 67 bytes
# whenever the machine is powered on (both counters read zero until a
# programme runs) and empty once it is switched off. A tumble dryer on this
# protocol sends 16 bytes without a counter, hence the exact length check.
DOP1_WASHER_EXTENDED_STATE_LENGTH = 67
DOP1_WASHER_ENERGY_OFFSET = 50
DOP1_WASHER_WATER_OFFSET = 52


def _dop1_washer_u16(hex_str: str | None, offset: int) -> int | None:
    if not isinstance(hex_str, str):
        return None
    try:
        payload = bytes.fromhex(hex_str)
    except ValueError:
        return None
    if len(payload) != DOP1_WASHER_EXTENDED_STATE_LENGTH:
        return None
    return int.from_bytes(payload[offset:offset + 2], "big")


def parse_dop1_washer_energy_kwh(hex_str: str | None) -> float | None:
    """Read the washer's cycle energy counter (bytes 50-51, tenths of a kWh).

    The caller must gate this layout by appliance type and protocol.
    """
    raw = _dop1_washer_u16(hex_str, DOP1_WASHER_ENERGY_OFFSET)
    return None if raw is None else raw / 10


def parse_dop1_washer_water_litres(hex_str: str | None) -> int | None:
    """Read the washer's cycle water counter (bytes 52-53, litres).

    The caller must gate this layout by appliance type and protocol.
    """
    return _dop1_washer_u16(hex_str, DOP1_WASHER_WATER_OFFSET)


# A hood on the old protocol (ProtocolVersion 2) sends the layout the Miele
# app reads for it: a 3-byte header (appliance type 18, layout version) and
# the hood's own data, big-endian. The offsets are bytes of the whole blob.
# Checked on a DAS 4630 (66 bytes): the three brightness steps of its light
# button read 0x5555, 0xAAAA and 0xFFFF, and the two feature words carry the
# bits the app tests before it offers dimming and a second booster level.
DOP1_HOOD_APPLIANCE_TYPE = 18
DOP1_HOOD_LIGHT_DIM_OFFSET = 8
DOP1_HOOD_FEATURES_1_OFFSET = 34
DOP1_HOOD_FEATURES_2_OFFSET = 37
DOP1_HOOD_FEATURE_1_LIGHT_DIMMABLE = 1 << 4
DOP1_HOOD_FEATURE_2_BOOSTER_2 = 1 << 7
DOP1_HOOD_MAX_DIM_VALUE = 0xFFFF
# Each filter is a pair of u16: the hood's limit in operating hours, then the
# hours the filter has run. The app shows hours / limit as the saturation;
# checked against it on two hoods (80 %/22 % for 40/50 and 40/180).
DOP1_HOOD_GREASE_FILTER_OFFSET = 16
DOP1_HOOD_CHARCOAL_FILTER_OFFSET = 20


def _dop1_hood_u16(hex_str: str | None, offset: int) -> int | None:
    if not isinstance(hex_str, str):
        return None
    try:
        payload = bytes.fromhex(hex_str)
    except ValueError:
        return None
    # Each field is checked on its own: a DAS 4640 sends 37 bytes, ending
    # before the second feature word (#88).
    if len(payload) < offset + 2:
        return None
    if int.from_bytes(payload[:2], "big") != DOP1_HOOD_APPLIANCE_TYPE:
        return None
    return int.from_bytes(payload[offset:offset + 2], "big")


def parse_dop1_hood_light_dim_value(hex_str: str | None) -> int | None:
    """Read the main light's dim value (bytes 8-9, 0xFFFF is full brightness).

    The caller must gate this layout by appliance type and protocol.
    """
    return _dop1_hood_u16(hex_str, DOP1_HOOD_LIGHT_DIM_OFFSET)


def dop1_hood_light_dimmable(hex_str: str | None) -> bool:
    """Whether the hood reports its main light as dimmable."""
    features = _dop1_hood_u16(hex_str, DOP1_HOOD_FEATURES_1_OFFSET)
    return bool(features and features & DOP1_HOOD_FEATURE_1_LIGHT_DIMMABLE)


def dop1_hood_has_booster_2(hex_str: str | None) -> bool:
    """Whether the hood reports a second booster level (fan level 5)."""
    features = _dop1_hood_u16(hex_str, DOP1_HOOD_FEATURES_2_OFFSET)
    return bool(features and features & DOP1_HOOD_FEATURE_2_BOOSTER_2)


def is_dop1_hood_extended_state(hex_str: str | None) -> bool:
    """Whether the blob has the hood layout (type 18 header) up to the filters."""
    return _dop1_hood_u16(hex_str, DOP1_HOOD_CHARCOAL_FILTER_OFFSET + 2) is not None


def _dop1_hood_filter_percent(hex_str: str | None, offset: int) -> int | None:
    threshold = _dop1_hood_u16(hex_str, offset)
    if not threshold:
        return None
    hours = _dop1_hood_u16(hex_str, offset + 2)
    return round(100 * hours / threshold)


def parse_dop1_hood_grease_filter_percent(hex_str: str | None) -> int | None:
    """Grease filter hours as % of the hood's limit (bytes 16-19), None at limit 0.

    The caller must gate this layout by appliance type and protocol.
    """
    return _dop1_hood_filter_percent(hex_str, DOP1_HOOD_GREASE_FILTER_OFFSET)


def parse_dop1_hood_charcoal_filter_percent(hex_str: str | None) -> int | None:
    """Charcoal filter hours as % of the hood's limit (bytes 20-23), None at limit 0.

    The caller must gate this layout by appliance type and protocol.
    """
    return _dop1_hood_filter_percent(hex_str, DOP1_HOOD_CHARCOAL_FILTER_OFFSET)


# The Miele app reads one 24 byte DeviceState_Redesign layout for every
# dishwasher on the old protocol (ProtocolVersion 2): a big-endian u16
# appliance type of 7 or 8 at bytes 0-1, then energy in tenths of a kWh at
# bytes 15-16 and water in tenths of a litre at bytes 17-18, both big-endian
# u16. Checked on a G6992 (EK039W, firmware 02.72) through a Quick PowerWash
# and an Automatic cycle, 2026-11-03: water matched the app at 3.7, 5.3 and
# 10.7 l, energy at 0.4 and 0.5 kWh. The counters reset when a new programme
# starts and keep the finished cycle's totals until then; the blob is empty
# once the machine is switched off. The older 53 byte dishwasher DeviceState
# shares the same object id with a different layout, so only the exact
# length is accepted.
DOP1_DISHWASHER_EXTENDED_STATE_LENGTH = 24
DOP1_DISHWASHER_APPLIANCE_TYPES = frozenset({7, 8})
DOP1_DISHWASHER_ENERGY_OFFSET = 15
DOP1_DISHWASHER_WATER_OFFSET = 17


def _dop1_dishwasher_u16(hex_str: str | None, offset: int) -> int | None:
    if not isinstance(hex_str, str):
        return None
    try:
        payload = bytes.fromhex(hex_str)
    except ValueError:
        return None
    if len(payload) != DOP1_DISHWASHER_EXTENDED_STATE_LENGTH:
        return None
    if int.from_bytes(payload[:2], "big") not in DOP1_DISHWASHER_APPLIANCE_TYPES:
        return None
    return int.from_bytes(payload[offset:offset + 2], "big")


def is_dop1_dishwasher_extended_state(hex_str: str | None) -> bool:
    """Whether the blob has the dishwasher layout (24 bytes, type 7 or 8 header)."""
    return _dop1_dishwasher_u16(hex_str, 0) is not None


def parse_dop1_dishwasher_energy_kwh(hex_str: str | None) -> float | None:
    """Read the cycle energy (bytes 15-16, tenths of a kWh).

    The caller must gate this layout by appliance type and protocol.
    """
    value = _dop1_dishwasher_u16(hex_str, DOP1_DISHWASHER_ENERGY_OFFSET)
    return None if value is None else value / 10


def parse_dop1_dishwasher_water_litres(hex_str: str | None) -> float | None:
    """Read the cycle water (bytes 17-18, tenths of a litre).

    The caller must gate this layout by appliance type and protocol.
    """
    value = _dop1_dishwasher_u16(hex_str, DOP1_DISHWASHER_WATER_OFFSET)
    return None if value is None else value / 10


# The app reads the cavity temperature (TemperaturAnzeigeGarraum) and the food
# probe (TemperaturKern) from the ExtendedState of every DOP1 oven, without a
# model check (TemperatureSource in Miele.Modules.Oven's DOP1 sources). Both
# are big-endian s16 in hundredths of a degree, -32768 and -32767 mean empty.
#
# The offsets were verified on a H6800BMX oven (XKM3100W, firmware 02.72),
# 2026-11-03. Its /State.Temperature stays at the -32768 sentinel, while bytes
# 45-46 of its 49 byte ExtendedState followed the Miele app from 27 C up to
# the 30 C and 100 C targets and stopped there. While the oven is off they
# hold -32768.
#
# The food probe follows in bytes 47-48. It matched the oven display at 21,
# 22, 23, 24, 26 and 27 C on the Auto roasting programme and holds -32768
# while no probe is plugged in. The probe target is not in the blob, and
# /State.Temperature[1] and TargetTemperature[1] stay empty.
DOP1_OVEN_EXTENDED_STATE_MIN_LENGTH = 49
DOP1_OVEN_CAVITY_TEMPERATURE_OFFSET = 45
DOP1_OVEN_CORE_TEMPERATURE_OFFSET = 47


def _parse_dop1_oven_temperature(hex_str: str | None, offset: int) -> float | None:
    if not isinstance(hex_str, str):
        return None
    try:
        payload = bytes.fromhex(hex_str)
    except ValueError:
        return None
    if len(payload) < DOP1_OVEN_EXTENDED_STATE_MIN_LENGTH:
        return None
    raw = int.from_bytes(payload[offset:offset + 2], "big", signed=True)
    return None if raw in (-32768, -32767) else raw / 100


def parse_dop1_oven_cavity_temperature(hex_str: str | None) -> float | None:
    """Read the protocol-2 oven cavity temperature in degrees Celsius.

    Returns None for the empty sentinels. The caller must gate this layout
    by appliance family and protocol.
    """
    return _parse_dop1_oven_temperature(hex_str, DOP1_OVEN_CAVITY_TEMPERATURE_OFFSET)


def parse_dop1_oven_core_temperature(hex_str: str | None) -> float | None:
    """Read the protocol-2 oven food probe temperature in degrees Celsius.

    Returns None while no probe is plugged in (the empty sentinels). The
    caller must gate this layout by appliance family and protocol.
    """
    return _parse_dop1_oven_temperature(hex_str, DOP1_OVEN_CORE_TEMPERATURE_OFFSET)
