"""Local client for one provisioned appliance, on top of the signed transport.

What this module owns
---------------------
1. Action responses come back as JSON lists (e.g. ``[{"Success":{"DeviceAction":0}}]``).
   We unwrap them when possible.
2. GLOBAL_USER_REQ is **not** the /State ``UserRequest`` field (washer-only,
   12141/12142). It's a binary write to DOP2 leaf ``2/1583``. We provide it here.

Signing, encryption and padding live in transport.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import struct
import time
from typing import Any, NamedTuple

from homeassistant.exceptions import HomeAssistantError

from .const import (
    APPLIANCE_STATE_LEAF,
    APPLIANCE_STATE_OFF,
    APPLIANCE_STATE_ON,
    APPLIANCE_STATE_UNIT,
    DEVICE_ACTION_WAKE,
    DEVICE_CONTEXT_LEAF,
    DISHWASHER_FAMILY,
    DOP1_DEVICE_ACTION_OBJECT_ID,
    DOP1_DEVICE_ACTION_STRUKTUR_VERSION,
    DOP1_DEVICE_ACTION_SWITCH_OFF,
    DOP1_DEVICE_ACTION_SWITCH_ON,
    DOP1_GSD_PROGRAMMWAHL_LESEN_OBJECT_ID,
    DOP1_LIGHTINGMODE_COOKING,
    DOP1_LIGHTINGMODE_OFF,
    DOP1_LUEFTERSTEUERUNG_OBJECT_ID,
    DOP1_NACHLAUFZEIT_OBJECT_ID,
    DOP1_REQUEST_TYPE_READ,
    DOP1_REQUEST_TYPE_WRITE,
    DOP1_SETTING_PF_OBJECT_ID,
    DOP1_SWITCHLIGHT_LICHTQUELLE_MAIN,
    DOP1_SWITCHLIGHT_OBJECT_ID,
    DOP1_SWITCHLIGHT_STRUKTUR_VERSION,
    DOP2_ERROR_MOBILE_START_INACTIVE,
    DOP2_ERROR_TEMPERATURE_OUT_OF_RANGE,
    GENTLE_STOP_REQUESTS,
    LAUNDRY_FAMILY,
    NOTIFICATION_ACK_LEAF,
    NOTIFICATION_ACK_UNIT,
    NOTIFICATIONS_LEAF,
    OPCODE_LIGHT_OFF,
    OPCODE_LIGHT_ON,
    OPCODE_STOP,
    OPCODE_SWITCH_OFF,
    OPCODE_SWITCH_ON,
    OVEN_ABORT_QUERY_ACK_OPTION,
    OVEN_ABORT_QUERY_IDS,
    OVEN_DEVICE_CONTEXT_UNIT,
    OVEN_NOTIFICATIONS_UNIT,
    OVEN_STOP_WATCH_DEADLINE,
    OVEN_STOP_WATCH_FIRST_DELAY,
    OVEN_STOP_WATCH_INTERVAL,
    PROCESS_ACTION_PAUSE,
    PROCESS_ACTION_START,
    PROCESS_ACTION_STOP,
    PROGRAM_PARAMETER_TARGET_TEMPERATURE,
    PROGRAM_SELECT_LEAF,
    PROGRAM_SELECT_UNIT,
    RUN_ON_TIME_MINUTES,
    SELECTION_TYPE_PARAMETER,
    STATUS_IN_USE,
    STATUS_PAUSE,
    STATUS_PROGRAM_ENDED,
    STATUS_PROGRAMMED,
    STATUS_WAITING_TO_START,
    USER_REQUEST_LEAF,
    USER_REQUEST_UNIT,
    MieleAppliance,
    parse_minutes_field,
    usable_status,
)
from .dop2 import _walk_fields, parse_notifications, parse_supported_user_requests
from .transport import (
    MieleTransport,
    MieleTransportError,
    NetworkConnectionError,
    NetworkTimeoutError,
    ParseError,
    ResponseError,
    json_object,
)

_LOGGER = logging.getLogger(__name__)

POWER_ON_DEADLINE_SECONDS = 45.0


# 16-byte prefix for DOP2 leaf 2/1583 writes. Decoded:
#   0010  declared length 16
#   0001  unit position, holding 1
#   062f  leaf 1583
#   0000  idx1
#   0000  idx2
#   0001  attribute count 1
#   0001  attribute 1
#   07    type E16
#   00    value high byte; the opcode follows as the low byte
# Kept verbatim on purpose: it follows neither the rule the other writes
# use (declared length = total - 2) nor unit 2, and works on hardware as it
# is. Do not rebuild it from that rule.
_OVEN_REQ_PREFIX = bytes.fromhex("00100001062f00000000000100010700")
_OVEN_REQ_SUFFIX = b"\x20" * 15  # padding


def build_user_request_payload(opcode: int) -> bytes:
    """Build the 32-byte DOP2 write payload for a GLOBAL_USER_REQ opcode."""
    if not 0 <= opcode <= 0xFF:
        raise ValueError(f"opcode out of range: {opcode}")
    return _OVEN_REQ_PREFIX + bytes([opcode]) + _OVEN_REQ_SUFFIX


def build_appliance_state_payload(on: bool) -> bytes:
    """Build the 32-byte DOP2 write payload for leaf 2/1586 (appliance state).

    Single-attribute write of an E8 (one-byte enum): 14-byte header (length,
    unit, leaf, idx1, idx2, attribute count, attribute id), then a DataType
    byte and the value byte, padded with 0x20 to a 32-byte block.
    """
    value = APPLIANCE_STATE_ON if on else APPLIANCE_STATE_OFF
    body = struct.pack(
        ">HHHHHHHBB",
        14,  # declared length: 6-byte attribute object (count+id+type+value) + 8-byte unit/leaf/idx1/idx2
        APPLIANCE_STATE_UNIT,
        APPLIANCE_STATE_LEAF,
        0,  # idx1
        0,  # idx2
        1,  # attribute count
        1,  # attribute id
        0x04,  # DataType E8 (one byte)
        value,
    )
    return body + b"\x20" * (32 - len(body))


def build_program_select_payload(current: bytes, program_id: int) -> bytes:
    """Build the DOP2 2/1577 write that selects `program_id`.

    Read-modify-write, as the app's laundry `SelectProgramAction` does it:
    take the appliance's own GLOBAL_PS_Select read, set attr 1 ProgId (E16)
    and attr 3 SelectionType (E8, 0 = select), and send the whole object
    back. Every other byte, including the nested SelectionParaDW, stays as
    read, so no encoder for those structs is needed.
    """
    if not 0 <= program_id <= 0xFFFF:
        raise ValueError(f"program id out of range: {program_id}")
    if len(current) < 12:
        raise ValueError("2/1577 read is shorter than a DOP2 header")
    length, unit, leaf, _, _, count = struct.unpack_from(">HHHHHH", current)
    if (unit, leaf) != (PROGRAM_SELECT_UNIT, PROGRAM_SELECT_LEAF):
        raise ValueError(f"not a 2/1577 read: {unit}/{leaf}")
    if len(current) < length + 2:
        raise ValueError("2/1577 read is shorter than its declared length")
    body = bytearray(current[: length + 2])
    patched: set[int] = set()
    off = 12
    for _ in range(count):
        if off + 3 > len(body):
            raise ValueError("2/1577 read ends before its last attribute")
        attr, dtype = struct.unpack_from(">HB", body, off)
        if attr == 1 and dtype == 0x07:
            struct.pack_into(">H", body, off + 3, program_id)
            patched.add(1)
        elif attr == 3 and dtype == 0x04:
            body[off + 3] = 0
            patched.add(3)
        _, off = _walk_fields(bytes(body), off, 1)
    if off != len(body) or patched != {1, 3}:
        raise ValueError("2/1577 read does not have the expected layout")
    return bytes(body)


def _value_offset(body: bytes, path: tuple[int, ...], dtype: int) -> int:
    """Offset of the value at `path` (attribute ids through nested MStructs)
    in a DOP2 object, checking it has DataType `dtype`."""
    off = 12
    count = struct.unpack_from(">H", body, 10)[0]
    for depth, wanted in enumerate(path):
        for _ in range(count):
            if off + 3 > len(body):
                raise ValueError("DOP2 object ends before its last attribute")
            attr, kind = struct.unpack_from(">HB", body, off)
            if attr != wanted:
                _, off = _walk_fields(body, off, 1)
                continue
            if depth == len(path) - 1:
                if kind != dtype:
                    raise ValueError(f"attribute {path} has DataType {kind:#x}")
                return off + 3
            if kind != 0x10:
                raise ValueError(f"attribute {path[: depth + 1]} is not a struct")
            count = struct.unpack_from(">H", body, off + 3)[0]
            off += 5
            break
        else:
            raise ValueError(f"attribute {path[: depth + 1]} not found")
    raise ValueError(f"attribute {path} not found")


# A dryer's GLOBAL_PS_Select keeps its options in attr 5: sub-attr 3 the
# drying step (U16, one bit of dop2.parse_dryer_options' mask) and sub-attr 6
# one Bool per extra slot.
_DRYING_STEP_PATH = (5, 3)
_EXTRAS_PATH = (5, 6)


def build_dryer_option_payload(
    current: bytes, *, drying_step: int | None = None, extra: tuple[int, bool] | None = None
) -> bytes:
    """Build the DOP2 2/1577 write that sets a dryer's drying step or one extra.

    Read-modify-write, the way the app leaves 2/1577 after a change: attr 3
    SelectionType 2 (parameter), and the drying step bit or the extra's Bool
    in attr 5. Every other byte stays as read. On a TWH780WP, hand iron to
    extra dry and DryCare 40 (slot 10) on and off were each answered 204
    and taken over by the dryer.
    """
    if len(current) < 12:
        raise ValueError("2/1577 read is shorter than a DOP2 header")
    length, unit, leaf = struct.unpack_from(">HHH", current)
    if (unit, leaf) != (PROGRAM_SELECT_UNIT, PROGRAM_SELECT_LEAF):
        raise ValueError(f"not a 2/1577 read: {unit}/{leaf}")
    if len(current) < length + 2:
        raise ValueError("2/1577 read is shorter than its declared length")
    body = bytearray(current[: length + 2])
    body[_value_offset(body, (3,), 0x04)] = SELECTION_TYPE_PARAMETER
    if drying_step is not None:
        if not 0 < drying_step <= 0xFFFF or drying_step & (drying_step - 1):
            raise ValueError(f"drying step must be one bit: {drying_step}")
        struct.pack_into(">H", body, _value_offset(body, _DRYING_STEP_PATH, _DOP2_U16), drying_step)
    if extra is not None:
        slot, on = extra
        body[_value_offset(body, (*_EXTRAS_PATH, slot), 0x01)] = int(on)
    return bytes(body)


def selected_program_id(selection: bytes) -> int:
    """Attr 1 ProgId of a 2/1577 read; 0 when no programme is selected."""
    return struct.unpack_from(">H", selection, _value_offset(selection, (1,), 0x07))[0]


_DOP2_U16 = 0x05
_DOP2_U32 = 0x08
_PARAMETER_FORMATS = {_DOP2_U16: ">H", _DOP2_U32: ">I"}


def build_program_parameter_payload(
    program_id: int, parameter_id: int, dtype: int, value: int
) -> bytes:
    """Build the DOP2 2/1577 write that sets one parameter of a programme.

    What the app's oven `PsSelectMessage` sends: attr 1 ProgId (E16), attr 3
    SelectionType (E8, 2 = parameter), attr 2 the parameter's id (U16) and
    attr 7 a struct holding only that parameter. An oven answers HTTP 500 to
    the read object written back, which is what `build_program_select_payload`
    does for dishwashers (#61).
    """
    attributes = (
        struct.pack(">HBH", 1, 0x07, program_id)
        + struct.pack(">HBB", 3, 0x04, SELECTION_TYPE_PARAMETER)
        + struct.pack(">HBH", 2, _DOP2_U16, parameter_id)
        + struct.pack(">HBHHB", 7, 0x10, 1, parameter_id, dtype)
        + struct.pack(_PARAMETER_FORMATS[dtype], value)
    )
    header = struct.pack(">HHHHH", PROGRAM_SELECT_UNIT, PROGRAM_SELECT_LEAF, 0, 0, 4)
    return struct.pack(">H", len(header) + len(attributes)) + header + attributes


def build_notification_acknowledge_payload(query_id: int, option: int) -> bytes:
    """Build the DOP2 2/138 write that answers a query the appliance shows.

    What the app's `NotificationAcknowledgeMessage` sends for a query: attr 1
    info id (E16), attr 2 message id (E16) and attr 3 error id (U32), all 0,
    then attr 4 the query id (E16) and attr 5 the answer (E8,
    GLOBAL_EnumNTFCTNAckOptions).
    """
    attributes = (
        struct.pack(">HBH", 1, 0x07, 0)
        + struct.pack(">HBH", 2, 0x07, 0)
        + struct.pack(">HBI", 3, _DOP2_U32, 0)
        + struct.pack(">HBH", 4, 0x07, query_id)
        + struct.pack(">HBB", 5, 0x04, option)
    )
    header = struct.pack(">HHHHH", NOTIFICATION_ACK_UNIT, NOTIFICATION_ACK_LEAF, 0, 0, 5)
    return struct.pack(">H", len(header) + len(attributes)) + header + attributes


def _check_dishwasher_precondition(state: dict[str, Any], action: int) -> str | None:
    """Dishwasher's own `RemoteEnable`/`Status` gate is native-only code we
    can't decompile, so we only refuse Start/Pause/Resume when `RemoteEnable[0]`
    is positively known to be 0. Stop is never refused locally — the app never
    gates it either.
    """
    if action == PROCESS_ACTION_STOP:
        return None
    remote_enable = state.get("RemoteEnable")
    if (
        isinstance(remote_enable, list)
        and remote_enable
        and isinstance(remote_enable[0], int)
        and remote_enable[0] == 0
    ):
        return f"Remote control is off on this appliance (RemoteEnable={remote_enable!r})."
    return None


def _check_laundry_precondition(state: dict[str, Any], action: int) -> str | None:
    """The Miele app's `/State` gate for ProtocolVersion 2 laundry
    (`UserRequestsDopSource` / `DeviceStateExtensions`), applied to all
    laundry because the app has no `/State` gate for DOP2 laundry.
    Pause/Resume don't exist on this family at all (no button is wired for
    them), so this only ever sees Start/Stop.

    Stop needs no `RemoteEnable` check whatsoever — only `Status` in
    {waiting_to_start, in_use}. Start at "programmed" with mobile start on
    (`RemoteEnable[2]` bit 0) and a delay already set is what the app sends
    as DelayStart, with no remote-control term. Otherwise Start needs remote
    control on (`RemoteEnable[0]` bit 0), and while a programme is merely
    "programmed" (not yet waiting), mobile start not known off.
    """
    status = state.get("Status")
    if action == PROCESS_ACTION_STOP:
        if not isinstance(status, int) or status in (STATUS_WAITING_TO_START, STATUS_IN_USE):
            return None
        return (
            f"Stop is not available right now (Status={status}). Stop works while a "
            "programme is waiting to start or running (Status 4 or 5)."
        )
    if action != PROCESS_ACTION_START:
        return None

    remote_enable = state.get("RemoteEnable")
    remote2 = (
        remote_enable[2]
        if isinstance(remote_enable, list) and len(remote_enable) > 2
        else None
    )
    if (
        isinstance(status, int)
        and status == STATUS_PROGRAMMED
        and isinstance(remote2, int)
        and remote2 & 1
        and (parse_minutes_field(state.get("StartTime")) or 0) > 0
    ):
        return None

    remote0 = remote_enable[0] if isinstance(remote_enable, list) and remote_enable else None
    if isinstance(remote0, int) and not remote0 & 1:
        return f"Remote control is off on this appliance (RemoteEnable={remote_enable!r})."

    if not isinstance(status, int):
        return None
    if status == STATUS_WAITING_TO_START:
        return None
    if status == STATUS_PROGRAMMED and not (isinstance(remote2, int) and not remote2 & 1):
        return None

    return (
        f"Start is not available right now (Status={status}, RemoteEnable={remote_enable!r}). "
        "Start works when a programme is waiting to start (Status 4), or is programmed "
        "(Status 3) with Mobile start on."
    )


def check_process_action_precondition(
    state: dict[str, Any], action: int, device_type: MieleAppliance
) -> str | None:
    """Whether a cached `/State` rules out a `ProcessAction` write before we send it.

    Pure and I/O-free so it can be tested without a device. Returns ``None``
    when nothing known here rules the write out — that is *not* a guarantee
    of success: upstream has reports of Start being refused by the
    appliance's physical control panel with every `/State` field already
    correct, so a clean result only means "we have no local reason to
    expect a refusal". A non-``None`` result names the actual field value
    so the resulting error is never a guessed cause.

    Fields absent or not the expected type are treated as "unknown" and
    never block the write — we only refuse locally when we have positive
    evidence it will fail. The rule itself is per appliance family: laundry
    and the dishwasher expose very different gating over `/State` (see
    `_check_laundry_precondition` / `_check_dishwasher_precondition`), and
    ovens get no `ProcessAction` buttons at all.
    """
    if device_type in DISHWASHER_FAMILY:
        return _check_dishwasher_precondition(state, action)
    if device_type in LAUNDRY_FAMILY:
        return _check_laundry_precondition(state, action)
    return None


_OVEN_STARTED_STATUSES = frozenset({STATUS_WAITING_TO_START, STATUS_IN_USE, STATUS_PROGRAM_ENDED})
# The app's stop waits until the oven reports 2 or 7; after a stop request
# the H7264B showed 6 while it asked whether to cancel (#61).
_OVEN_STOPPING_STATUSES = frozenset({STATUS_WAITING_TO_START, STATUS_IN_USE, STATUS_PAUSE})


def oven_program_started(state: dict[str, Any] | None) -> bool:
    """Whether an oven's programme counts as started for choosing the stop request.

    The app counts waiting to start, running, paused and ended as started.
    An H7264B also reports Status 6 for a programme that is selected and not
    started yet (#61), so 6 counts only once some time has elapsed.
    """
    if not state:
        return False
    status = usable_status(state)
    if status in _OVEN_STARTED_STATUSES:
        return True
    if status == STATUS_PAUSE:
        return (parse_minutes_field(state.get("ElapsedTime")) or 0) > 0
    return False


# --- Dop1 request builders --------------------------------------------------
# A Dop1 request is the hex string "{ObjectId}{RequestType}00{struct}", posted
# as {"Request": ...} to /Devices/{fab}/DOP/. Kept pure (no I/O) so the wire
# format can be tested without hardware — see tests/test_dop1_hood_payloads.py.
# Layouts are documented per-object in const.py.


def _dop1_request(object_id: str, request_type: str, section: bytes) -> str:
    return f"{object_id}{request_type}00{section.hex().upper()}"


def build_dop1_fan_level_request(level: int) -> str:
    """ServiceDataExt_Lueftersteuerung write — set the hood fan to `level`."""
    if not 0 <= level <= 5:
        raise ValueError(f"fan level out of range: {level}")
    section = bytes([0, 0xFF, level, 0])
    return _dop1_request(
        DOP1_LUEFTERSTEUERUNG_OBJECT_ID, DOP1_REQUEST_TYPE_WRITE, section
    )


def build_dop1_run_on_time_request(minutes: int) -> str:
    """ServiceDataExt_Nachlaufzeit write — set the hood fan run-on time."""
    if minutes not in RUN_ON_TIME_MINUTES:
        raise ValueError(
            f"run-on time must be one of {RUN_ON_TIME_MINUTES}: {minutes}"
        )
    return _dop1_request(
        DOP1_NACHLAUFZEIT_OBJECT_ID, DOP1_REQUEST_TYPE_WRITE, bytes([0, minutes])
    )


def build_dop1_main_light_request(on: bool, dim_value: int = 0xFFFF) -> str:
    """SwitchLight_W write — switch the hood's main light on or off.

    `dim_value` is the brightness while on, 0xFFFF being full.
    """
    if not 0 < dim_value <= 0xFFFF:
        raise ValueError(f"dim value out of range: {dim_value}")
    section = bytearray(13)
    section[0] = DOP1_SWITCHLIGHT_STRUKTUR_VERSION
    section[1] = DOP1_SWITCHLIGHT_LICHTQUELLE_MAIN
    section[2] = DOP1_LIGHTINGMODE_COOKING if on else DOP1_LIGHTINGMODE_OFF
    # Rot/Gruen/Blau_Dimmwert (offsets 3, 5, 7) stay 0.
    struct.pack_into(">H", section, 9, dim_value if on else 0)  # WW_Dimmwert
    struct.pack_into(">H", section, 11, 0)  # KW_Dimmwert
    return _dop1_request(
        DOP1_SWITCHLIGHT_OBJECT_ID, DOP1_REQUEST_TYPE_WRITE, bytes(section)
    )


def build_dop1_device_action_request(on: bool) -> str:
    """DeviceAction write — switch the appliance on or off at the panel."""
    action = DOP1_DEVICE_ACTION_SWITCH_ON if on else DOP1_DEVICE_ACTION_SWITCH_OFF
    return _dop1_request(
        DOP1_DEVICE_ACTION_OBJECT_ID,
        DOP1_REQUEST_TYPE_WRITE,
        bytes([DOP1_DEVICE_ACTION_STRUKTUR_VERSION, action]),
    )


def build_dop1_setting_pf_read_request(pf_id: int) -> str:
    """Setting_PF_Lesen_BE — ask for a Programmierfunktion's current value."""
    if not 0 <= pf_id <= 0xFFFF:
        raise ValueError(f"PF id out of range: {pf_id}")
    section = bytearray(3)
    struct.pack_into(">H", section, 1, pf_id)
    return _dop1_request(
        DOP1_SETTING_PF_OBJECT_ID, DOP1_REQUEST_TYPE_READ, bytes(section)
    )


def build_dop1_dishwasher_selection_read_request() -> str:
    """SmartControl_GSD_Programmwahl_Lesen — the dishwasher's chosen
    programme and options."""
    return _dop1_request(
        DOP1_GSD_PROGRAMMWAHL_LESEN_OBJECT_ID, DOP1_REQUEST_TYPE_READ, b""
    )


def build_dop1_read_request(object_id: str) -> str:
    """Read of any Dop1 object with an empty section, for the
    `dump_dop1_object` debug service.

    The section is always empty because a read that carries data can change
    the appliance: the app selects a dishwasher programme by sending 0x8906
    with the read request type and the selection as its section (#132).
    """
    return _dop1_request(object_id.upper(), DOP1_REQUEST_TYPE_READ, b"")


DOP1_ACK_SUCCESS = 1
DOP1_ACK_NOT_SUCCESSFUL = 2
DOP1_ACK_BUSY = 5
DOP1_ACK_NAMES = {
    0: "not used",
    1: "success",
    2: "not successful",
    3: "invalid object",
    4: "invalid message",
    5: "busy",
    6: "timeout",
    7: "broken",
}


def dop1_response_hex(raw: bytes) -> str:
    """The hex string of a Dop1 answer body `{"Response": "<hex>"}`, or the
    body itself as hex if it does not have that shape."""
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return raw.hex()
    response = parsed.get("Response") if isinstance(parsed, dict) else None
    return response if isinstance(response, str) else ""


_DOP1_ACK = re.compile(r"[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})")


def parse_dop1_ack(raw: bytes) -> int | None:
    """The acknowledge byte of a Dop1 answer `{"Response": "<hex>"}`
    (characters 6-7 after the object id and message type, as the app reads
    it), or None for any answer not in that shape."""
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    response = parsed.get("Response") if isinstance(parsed, dict) else None
    match = _DOP1_ACK.match(response) if isinstance(response, str) else None
    return int(match.group(1), 16) if match else None


class DishwasherSelection(NamedTuple):
    """A dishwasher's programme and options from Dop1 0x8907. The masks carry
    one bit per option, bit 0 Short to bit 6 Additional drying."""

    program_id: int
    selected: int
    selectable: int


_DISHWASHER_OPTION_BITS = 0x7F


def parse_dop1_dishwasher_selection(response_hex: str) -> DishwasherSelection | None:
    """Programme and options from a SmartControl_GSD_Programmwahl_Lesen
    answer, or None unless it is that object's answer with ack Success and
    the option bytes (layout in const.py)."""
    try:
        raw = bytes.fromhex(response_hex)
    except ValueError:
        return None
    if (
        raw[:2] != bytes.fromhex(DOP1_GSD_PROGRAMMWAHL_LESEN_OBJECT_ID)
        or len(raw) < 10
        or raw[3] != DOP1_ACK_SUCCESS
    ):
        return None
    data = raw[4:]
    return DishwasherSelection(
        program_id=data[1],
        selected=data[2] & _DISHWASHER_OPTION_BITS,
        selectable=data[4] & _DISHWASHER_OPTION_BITS,
    )


def parse_dop1_setting_pf_value(response_hex: str, pf_id: int) -> int | None:
    """Pull the `Wert` (U32) out of a Setting_PF read response.

    The response carries a framing prefix (object id + message type) whose
    exact width isn't pinned down, so instead of assuming an offset we locate
    the echoed PF_ID and read the U32 that follows it. To avoid matching the
    same two bytes somewhere inside the framing, a candidate only counts if
    it sits on a byte boundary and the full 12 trailing bytes of the read
    section (Wert + Min + Max) still fit.

    Returns None when the value isn't locatable — callers treat that as
    "this appliance doesn't expose this setting".
    """
    digits = response_hex.strip().upper()
    if len(digits) % 2:  # not whole bytes — not something we can index into
        return None
    needle = f"{pf_id & 0xFFFF:04X}"
    start = 0
    while (idx := digits.find(needle, start)) != -1:
        if idx % 2 == 0 and idx + 4 + 24 <= len(digits):
            return int(digits[idx + 4 : idx + 12], 16)
        start = idx + 2
    return None


class DopWritesBlockedError(HomeAssistantError):
    """The appliance answered HTTP 404 to a DOP2 write.

    Raised so callers can tell "this firmware has no DOP2 write path" apart
    from other refusals and try the /State fallback where one exists.
    """


class ActionRejectedError(HomeAssistantError):
    """A /State write was acknowledged with HTTP 200 but carried a `Failure` entry.

    The appliance understood the request and refused it, so this is not a
    connection problem. Callers that only wake the appliance can carry on.
    """


def _raise_on_failure(raw: bytes) -> None:
    """Raise when a /State write answered HTTP 200 with a `Failure` entry.

    The appliance acknowledges a field it does not have as
    ``[{"Failure":{"DeviceAction":null}}]`` with a 200 status, so the status
    alone says nothing about whether the command was carried out.
    """
    text = raw.decode("utf-8", errors="replace").strip() if raw else ""
    if not text:
        return
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return
    items = parsed if isinstance(parsed, list) else [parsed]
    failed: list[str] = []
    for item in items:
        failure = item.get("Failure") if isinstance(item, dict) else None
        if isinstance(failure, dict):
            failed.extend(str(key) for key in failure)
        elif failure:
            failed.append(str(failure))
    if failed:
        raise ActionRejectedError(
            "The appliance does not support this action "
            f"({', '.join(failed)} was rejected)."
        )


class MieleLanClient:
    """High-level local client for one provisioned Miele appliance.

    Wraps a :class:`MieleTransport`. Use as an async context manager.

    >>> async with MieleLanClient.from_hex(host, group_id_hex, group_key_hex, route) as c:
    ...     state = await c.get_state()
    """

    def __init__(self, client: MieleTransport, route: str) -> None:
        self._client = client
        self._route = route

    @classmethod
    def from_hex(
        cls,
        host: str,
        group_id_hex: str,
        group_key_hex: str,
        route: str,
        *,
        timeout: float = 10.0,
    ) -> "MieleLanClient":
        """Build a client from hex credentials and a known device route."""
        client = MieleTransport.from_hex(host, group_id_hex, group_key_hex, timeout=timeout)
        return cls(client, route)

    async def __aenter__(self) -> "MieleLanClient":
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._client.__aexit__(*exc_info)

    @property
    def route(self) -> str:
        return self._route

    @property
    def host(self) -> str:
        return self._client.host

    @property
    def clock_offset(self) -> float:
        """Seconds the Date of a signed request is set ahead (see MieleTransport)."""
        return self._client.clock_offset

    @property
    def clock_reading(self) -> float | None:
        """Seconds the appliance's clock was last read ahead, if it was read."""
        return self._client.clock_reading

    async def request(
        self,
        method: str,
        resource: str,
        *,
        body: bytes | str | dict[str, Any] | None = None,
        allowed_status: tuple[int, ...] = (200,),
    ) -> tuple[int, bytes]:
        """One signed request; returns (status, decrypted body)."""
        return await self._client.request(
            method, resource, body=body, allowed_status=allowed_status
        )

    # --- reads ---------------------------------------------------------------

    async def get_devices(self) -> dict[str, Any]:
        return await self._client.get_devices()

    async def get_ident(self) -> dict[str, Any]:
        """/Ident of this appliance as sent; the provisioning tool reads it."""
        resource = f"/Devices/{self._route}/Ident"
        _, raw = await self.request("GET", resource)
        return json_object(raw, resource)

    async def get_state(self) -> dict[str, Any]:
        """/State as the appliance sent it, the same shape a push carries."""
        _, raw = await self.request("GET", f"/Devices/{self._route}/State")
        text = raw.decode("utf-8").strip()
        if not text:
            return {}
        state = json.loads(text)
        if not isinstance(state, dict):
            raise ParseError(f"/State is not a JSON object: {type(state).__name__}")
        return state

    async def read_dop2(self, unit: int, attr: int, idx1: int = 0, idx2: int = 0) -> bytes:
        """Raw DOP2 leaf read. Returns the decrypted body verbatim."""
        resource = f"/Devices/{self._route}/DOP2/{unit}/{attr}?idx1={idx1}&idx2={idx2}"
        status, raw = await self._client.request("GET", resource, allowed_status=(200,))
        if status != 200:
            raise ResponseError(status, f"DOP2 read {unit}/{attr} returned {status}")
        return raw

    # --- writes --------------------------------------------------------------

    async def _send(
        self,
        method: str,
        resource: str,
        *,
        body: bytes | dict[str, Any] | None = None,
        allowed_status: tuple[int, ...],
    ) -> tuple[int, bytes]:
        """One request of a command, with network failures as readable errors.

        A ResponseError passes through: what a status means differs per
        command, so each caller maps its own.
        """
        try:
            return await self._client.request(
                method, resource, body=body, allowed_status=allowed_status
            )
        except NetworkTimeoutError as exc:
            raise HomeAssistantError(
                "The appliance did not respond to the command (timeout)."
            ) from exc
        except NetworkConnectionError as exc:
            raise HomeAssistantError("Could not connect to the appliance.") from exc

    async def _put_state(self, body: dict[str, Any]) -> dict[str, Any]:
        """PUT /State and parse the (list-wrapped) response.

        The device rejects no-op writes (writing the current value) with HTTP 400.
        We treat that as success — the caller's intent is satisfied.
        """
        try:
            status, raw = await self._send(
                "PUT",
                f"/Devices/{self._route}/State",
                body=body,
                allowed_status=(200, 204),
            )
        except ResponseError as exc:
            if exc.status_code == 400:
                _LOGGER.debug("/State write %r returned 400 (likely no-op)", body)
                return {}
            raise HomeAssistantError(
                f"The appliance refused this command (HTTP {exc.status_code})."
            ) from exc
        if status == 204 or not raw:
            return {}
        _raise_on_failure(raw)
        text = raw.decode("utf-8", errors="replace").strip()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {"raw": text}
        if isinstance(parsed, list):
            merged: dict[str, Any] = {}
            for item in parsed:
                if isinstance(item, dict):
                    merged.update(item)
            return merged
        return parsed if isinstance(parsed, dict) else {"raw": parsed}

    async def wake(self) -> dict[str, Any]:
        """Wake the appliance from sleep. Returns the device's action ack."""
        return await self._put_state({"DeviceAction": DEVICE_ACTION_WAKE})

    async def send_process_action(
        self,
        action: int,
        *,
        device_type: MieleAppliance | None = None,
        precondition_state: dict[str, Any] | None = None,
    ) -> None:
        """PUT /State {"ProcessAction": action} — start/stop/pause/resume a programme.

        This is the only control surface some appliances expose at all: a
        whole hardware/firmware family (EK057) answers HTTP 404 to every
        DOP2 leaf, including GLOBAL_USER_REQ (`write_user_request`), so
        `/State` is not a fallback here — it's the sole path for those
        devices. Confirmed against the reference implementation
        (MieleRESTServer), which performs remote start the same way.

        Unlike `_put_state` (used by `wake`/`light_on`/`light_off`), a
        refused process action is a real failure rather than a re-assertion
        of an already-current value, so HTTP 400 is not treated as success
        here — doing so previously produced a misleading "it worked" for a
        command the appliance actually rejected.

        `precondition_state` is the caller's last-known `/State` (no network
        round trip) and `device_type` selects which family's gate applies —
        when both are given, a write we already have positive evidence will
        fail is rejected locally with the actual field values named, instead
        of firing a request that's certain to be refused. See
        `check_process_action_precondition` for what "positive evidence"
        means and why a clean result is not a success guarantee.
        """
        if precondition_state is not None and device_type is not None:
            reason = check_process_action_precondition(precondition_state, action, device_type)
            if reason:
                raise HomeAssistantError(reason)
        try:
            _, raw = await self._send(
                "PUT",
                f"/Devices/{self._route}/State",
                body={"ProcessAction": action},
                allowed_status=(200, 204),
            )
        except ResponseError as exc:
            raise HomeAssistantError(
                f"The appliance refused this command (HTTP {exc.status_code})."
            ) from exc
        _raise_on_failure(raw)

    async def start_process(
        self,
        *,
        device_type: MieleAppliance | None = None,
        precondition_state: dict[str, Any] | None = None,
    ) -> None:
        await self.send_process_action(
            PROCESS_ACTION_START, device_type=device_type, precondition_state=precondition_state
        )

    async def stop_process(
        self,
        *,
        device_type: MieleAppliance | None = None,
        precondition_state: dict[str, Any] | None = None,
    ) -> None:
        await self.send_process_action(
            PROCESS_ACTION_STOP, device_type=device_type, precondition_state=precondition_state
        )

    async def pause_process(
        self,
        *,
        device_type: MieleAppliance | None = None,
        precondition_state: dict[str, Any] | None = None,
    ) -> None:
        await self.send_process_action(
            PROCESS_ACTION_PAUSE, device_type=device_type, precondition_state=precondition_state
        )

    async def resume_process(
        self,
        *,
        device_type: MieleAppliance | None = None,
        precondition_state: dict[str, Any] | None = None,
    ) -> None:
        """Resume a paused programme.

        There is no Resume opcode — the app resumes by resending Start (1),
        and so do we.
        """
        await self.send_process_action(
            PROCESS_ACTION_START, device_type=device_type, precondition_state=precondition_state
        )

    async def write_user_request(self, opcode: int) -> None:
        """Send a GLOBAL_USER_REQ opcode via DOP2 leaf 2/1583.

        Works across oven, laundry, and dishwasher device classes.
        Some firmwares (e.g. EK057 FW 08.32) block all DOP2 writes
        unconditionally and return HTTP 404. A 403 means the appliance
        rejected the request as unauthorized (e.g. "Remote control" /
        "Mobile controllable" disabled in its settings menu). A 500 is the
        appliance failing to execute the command — it does not indicate a
        settings problem; the appliance may be in a state that doesn't accept
        this command right now, or this model may not support it locally.
        """
        payload = build_user_request_payload(opcode)
        resource = (
            f"/Devices/{self._route}/DOP2/"
            f"{USER_REQUEST_UNIT}/{USER_REQUEST_LEAF}?idx1=0&idx2=0"
        )
        await self._put_dop2(resource, payload)

    async def _put_dop2(self, resource: str, payload: bytes) -> None:
        """PUT a DOP2 write and map refusals to readable errors.

        A 404 means the firmware blocks DOP2 writes altogether, a 403 that
        remote control is off, a 500 that the appliance can't carry the
        command out in its current state.
        """
        try:
            await self._send("PUT", resource, body=payload, allowed_status=(200, 204))
        except ResponseError as exc:
            status = exc.status_code
            if status == 404:
                raise DopWritesBlockedError(
                    "This appliance's firmware does not accept remote commands "
                    "over the local API (DOP2 writes are blocked on this hardware/firmware)."
                ) from exc
            if status == 403:
                raise HomeAssistantError(
                    "Remote control was refused. Enable 'Remote control' / "
                    "'Mobile controllable' in the appliance's settings menu and try again."
                ) from exc
            if status == 500:
                if getattr(exc, "error_code", None) == DOP2_ERROR_MOBILE_START_INACTIVE:
                    raise HomeAssistantError(
                        "Mobile Start is not active on the appliance. Choose Mobile Start "
                        "and press Start on the machine, then try again."
                    ) from exc
                if getattr(exc, "error_code", None) == DOP2_ERROR_TEMPERATURE_OUT_OF_RANGE:
                    raise HomeAssistantError(
                        "The appliance rejected the temperature: it is outside "
                        "the range the selected programme allows."
                    ) from exc
                raise HomeAssistantError(
                    "The appliance rejected the command (HTTP 500). This can happen "
                    "if it isn't in a state that accepts it right now, or if this "
                    "model doesn't support this command over the local API."
                ) from exc
            raise HomeAssistantError(
                f"Remote command failed (HTTP {status})."
            ) from exc

    async def _read_program_selection(self) -> tuple[str, bytes]:
        """GET DOP2 2/1577 (GLOBAL_PS_Select): its resource and the read."""
        resource = (
            f"/Devices/{self._route}/DOP2/"
            f"{PROGRAM_SELECT_UNIT}/{PROGRAM_SELECT_LEAF}?idx1=0&idx2=0"
        )
        try:
            _, current = await self._send("GET", resource, allowed_status=(200,))
        except ResponseError as exc:
            raise HomeAssistantError(
                f"Reading the current programme selection failed (HTTP {exc.status_code})."
            ) from exc
        return resource, current

    async def select_program(self, program_id: int) -> None:
        """Select a programme via DOP2 2/1577 without starting it.

        Read-modify-write of GLOBAL_PS_Select (`build_program_select_payload`).
        Verified on a G7655: Eco to Intensive, 204, read-back identical to
        the write, panel showing Intensive programmed (#61).
        """
        resource, current = await self._read_program_selection()
        try:
            payload = build_program_select_payload(current, program_id)
        except ValueError as exc:
            raise HomeAssistantError(
                f"Unexpected programme selection data from the appliance ({exc})."
            ) from exc
        await self._put_dop2(resource, payload)

    async def set_dryer_option(
        self, *, drying_step: int | None = None, extra: tuple[int, bool] | None = None
    ) -> None:
        """Set a dryer's drying step (one bit) or switch one extra slot.

        Read-modify-write of GLOBAL_PS_Select (`build_dryer_option_payload`).
        The programme stays selected and nothing starts.
        """
        resource, current = await self._read_program_selection()
        try:
            payload = build_dryer_option_payload(current, drying_step=drying_step, extra=extra)
            program_id = selected_program_id(payload)
        except ValueError as exc:
            raise HomeAssistantError(
                f"Unexpected programme selection data from the appliance ({exc})."
            ) from exc
        if program_id == 0:
            raise HomeAssistantError(
                "The dryer reports no selected programme. Choose a programme first."
            )
        await self._put_dop2(resource, payload)

    async def set_target_temperature(self, program_id: int, celsius: int) -> None:
        """Set the target temperature of an oven's selected or running programme.

        One parameter write to DOP2 2/1577 (`build_program_parameter_payload`),
        with `program_id` taken from /State.ProgramID. On an H7264B (XKM
        EK037, FW 04.05) it was answered 204 before the start and while the
        programme ran, where the new temperature applied in place (#61).
        """
        payload = build_program_parameter_payload(
            program_id, PROGRAM_PARAMETER_TARGET_TEMPERATURE, _DOP2_U16, celsius * 100
        )
        resource = (
            f"/Devices/{self._route}/DOP2/"
            f"{PROGRAM_SELECT_UNIT}/{PROGRAM_SELECT_LEAF}?idx1=0&idx2=0"
        )
        await self._put_dop2(resource, payload)

    # --- light / power convenience ------------------------------------------

    async def stop_program(self, state: dict[str, Any] | None = None) -> None:
        """Stop the programme of an oven, choosing the request as the app does.

        `state` is the caller's last-known `/State`. When the programme counts
        as started (`oven_program_started`), the oven's DeviceContext is read
        once and the first of GENTLE_STOP_REQUESTS it offers in field 9 is
        sent; a timed programme on an H7264B resumed after a plain STOP (#61).
        Otherwise, and whenever that read fails, the request is STOP.

        The request goes to DOP2 2/1583. An oven whose firmware answers HTTP
        404 to every DOP2 write (an H6800BMX did) falls back to
        `PUT /State {"ProcessAction": 2}`, which it carried out: Status went
        from 5 (in use) to 2 and the programme ended. Other refusals, such as
        403 or 500, are reported as they are.

        Once the request to 2/1583 of a started programme is accepted, the
        press finishes the stop as the app's Stop quick action does
        (StopProgramHelper with forceStop): an H7264B with a duration set
        asks Continue or Cancel and resumes when nobody answers (#61), so
        `_answer_oven_abort_query` watches the oven's 1/131 for that query
        and answers it on 2/138. Neither the not-started path nor the
        ProcessAction fallback does this.
        """
        started = oven_program_started(state)
        opcode = OPCODE_STOP
        offered: list[int] | str | None = None
        if started:
            try:
                offered = parse_supported_user_requests(
                    await self.read_dop2(OVEN_DEVICE_CONTEXT_UNIT, DEVICE_CONTEXT_LEAF)
                )
            except MieleTransportError as exc:
                offered = f"read failed: {exc!r}"
            else:
                opcode = next((r for r in GENTLE_STOP_REQUESTS if r in offered), OPCODE_STOP)
        _LOGGER.debug(
            "Stop program: Status %s, started %s, offered %s, sending user request %d",
            state.get("Status") if state else None,
            started,
            offered,
            opcode,
        )
        try:
            await self.write_user_request(opcode)
        except DopWritesBlockedError:
            await self.send_process_action(PROCESS_ACTION_STOP)
            return
        if started:
            await self._answer_oven_abort_query()

    async def _answer_oven_abort_query(self) -> None:
        """Answer the question an oven asks after a stop request, as the app does.

        The first round starts OVEN_STOP_WATCH_FIRST_DELAY after the stop
        request, the next ones OVEN_STOP_WATCH_INTERVAL apart, and none
        starts once its wait would pass OVEN_STOP_WATCH_DEADLINE. Each round
        reads /State and goes on only while Status is 4, 5 or 6; the app's
        stop waits for 2 or 7. It then reads 1/131 and answers each query in
        OVEN_ABORT_QUERY_IDS it has not answered yet with
        OVEN_ABORT_QUERY_ACK_OPTION on 2/138. An oven that ends the programme
        straight away costs one /State read and nothing else.

        Reads never fail the press: a failed /State read ends the watch, and
        1/131 is given up for the press on any refusal or network error, or
        on a second HTTP 500 or unreadable answer. Only an answer the oven
        refuses raises, and never reaches the ProcessAction fallback: the
        stop request has been taken by then. A stop that does not end within
        the window returns quietly, as today.
        """
        ack_resource = (
            f"/Devices/{self._route}/DOP2/"
            f"{NOTIFICATION_ACK_UNIT}/{NOTIFICATION_ACK_LEAF}?idx1=0&idx2=0"
        )
        deadline = time.monotonic() + OVEN_STOP_WATCH_DEADLINE
        delay = OVEN_STOP_WATCH_FIRST_DELAY
        acknowledged: list[int] = []
        misses = 0
        rounds = 0

        def log_round(status: Any, queries: str, ack: str) -> None:
            _LOGGER.debug(
                "Oven stop watch round %d: Status %s, queries %s, ack %s",
                rounds,
                status,
                queries,
                ack,
            )

        while True:
            if time.monotonic() + delay > deadline:
                outcome = "window ran out"
                break
            await asyncio.sleep(delay)
            delay = OVEN_STOP_WATCH_INTERVAL
            rounds += 1
            try:
                status = (await self.get_state()).get("Status")
            except (MieleTransportError, ValueError) as exc:
                log_round(f"read failed: {exc!r}", "not read", "none")
                outcome = "/State read failed"
                break
            if not isinstance(status, int) or status not in _OVEN_STOPPING_STATUSES:
                log_round(status, "not read", "none")
                outcome = "programme ended"
                break
            try:
                body = await self.read_dop2(OVEN_NOTIFICATIONS_UNIT, NOTIFICATIONS_LEAF)
            except MieleTransportError as exc:
                log_round(status, f"1/131 read failed: {exc!r}", "none")
                if isinstance(exc, ResponseError) and exc.status_code == 500 and not misses:
                    misses += 1
                    continue
                outcome = "1/131 unavailable"
                break
            notifications = parse_notifications(body)
            if notifications is None:
                log_round(status, f"1/131 unreadable ({len(body)} bytes)", "none")
                if not misses:
                    misses += 1
                    continue
                outcome = "1/131 unavailable"
                break
            answers: list[str] = []
            for query_id in notifications.query_ids:
                if query_id not in OVEN_ABORT_QUERY_IDS or query_id in acknowledged:
                    continue
                acknowledged.append(query_id)
                answer = f"query {query_id} option {OVEN_ABORT_QUERY_ACK_OPTION}"
                try:
                    await self._put_dop2(
                        ack_resource,
                        build_notification_acknowledge_payload(
                            query_id, OVEN_ABORT_QUERY_ACK_OPTION
                        ),
                    )
                except HomeAssistantError as exc:
                    cause = exc.__cause__
                    detail = (
                        f"HTTP {cause.status_code}" if isinstance(cause, ResponseError) else str(exc)
                    )
                    answers.append(f"{answer} not taken ({detail})")
                    log_round(status, str(list(notifications.query_ids)), ", ".join(answers))
                    raise HomeAssistantError(
                        "The oven took the stop request but not the answer to its "
                        f"cancel question ({detail}). Cancel the programme at the oven."
                    ) from exc
                answers.append(f"{answer} accepted")
            log_round(status, str(list(notifications.query_ids)), ", ".join(answers) or "none")
        _LOGGER.debug(
            "Oven stop watch: %s after round %d, acknowledged %s",
            outcome,
            rounds,
            acknowledged,
        )

    async def light_on(self) -> None:
        """Turn interior light on via the clean /State JSON API (no DOP2 needed)."""
        await self._put_state({"Light": 1})

    async def light_off(self) -> None:
        """Turn interior light off via the clean /State JSON API."""
        await self._put_state({"Light": 2})

    async def set_power(self, on: bool) -> None:
        """Switch appliance power via DOP2 leaf 2/1586 (appliance state).

        This is the mechanism the official Miele app itself uses for its
        power toggle (`SetApplianceStateAsync`), not GLOBAL_USER_REQ
        SWITCH_ON/SWITCH_OFF. Hardware-verified: a write while the
        appliance's network is asleep answers HTTP 500; the app's own
        recovery is to wake it (`PUT /State {"DeviceAction": 2}`), wait 3s,
        and retry — we do the same. One round is not always enough: a G7310
        dishwasher deep in standby (issue #16) needed a second round to
        switch on.

        Switching on repeats the wake-and-retry round while the write
        answers HTTP 500, as the app's switch-on does within its 45s action
        timeout. The deadline (POWER_ON_DEADLINE_SECONDS) runs from the
        start of the call and is checked only before a new round starts, so
        a started round always finishes. Switching off keeps at most two
        rounds, as before; the app writes switch-off once.

        Only a repeated HTTP 500 earns another round — a non-500 HTTP status
        or a network error, on the first try or any retry, falls back to the
        existing GLOBAL_USER_REQ write immediately so the user still sees
        today's mapped error messages if that also fails; so does running
        out of rounds or out of the deadline. The common case is ~3-7s,
        dominated by the 3s sleeps. The worst case for switching on is
        ~78s: the deadline, one round started just before it (wake and
        retry can each hit the 10s client timeout, plus the 3s sleep), and
        the fallback write's 10s timeout.
        """
        payload = build_appliance_state_payload(on)
        resource = (
            f"/Devices/{self._route}/DOP2/"
            f"{APPLIANCE_STATE_UNIT}/{APPLIANCE_STATE_LEAF}?idx1=0&idx2=0"
        )
        fallback_opcode = OPCODE_SWITCH_ON if on else OPCODE_SWITCH_OFF
        max_rounds = 2
        started = time.monotonic()

        async def _write() -> int:
            status, _ = await self._client.request(
                "PUT", resource, body=payload, allowed_status=(200, 204)
            )
            return status

        try:
            status = await _write()
            _LOGGER.debug(
                "appliance-state write (2/%d, on=%s) accepted with HTTP %d",
                APPLIANCE_STATE_LEAF,
                on,
                status,
            )
            return
        except ResponseError as exc:
            if exc.status_code != 500:
                _LOGGER.debug(
                    "appliance-state write (2/%d, on=%s) returned HTTP %d, "
                    "falling back to GLOBAL_USER_REQ",
                    APPLIANCE_STATE_LEAF,
                    on,
                    exc.status_code,
                )
                await self.write_user_request(fallback_opcode)
                return
        except (NetworkTimeoutError, NetworkConnectionError) as exc:
            _LOGGER.debug(
                "appliance-state write (2/%d, on=%s) failed (%s), falling back "
                "to GLOBAL_USER_REQ",
                APPLIANCE_STATE_LEAF,
                on,
                exc,
            )
            await self.write_user_request(fallback_opcode)
            return

        round_num = 0
        while True:
            if on:
                elapsed = time.monotonic() - started
                if elapsed >= POWER_ON_DEADLINE_SECONDS:
                    _LOGGER.debug(
                        "appliance-state write (2/%d, on=%s) still answered "
                        "HTTP 500 when the %gs switch-on deadline ran out "
                        "(%.1fs elapsed, %d rounds), falling back to "
                        "GLOBAL_USER_REQ",
                        APPLIANCE_STATE_LEAF,
                        on,
                        POWER_ON_DEADLINE_SECONDS,
                        elapsed,
                        round_num,
                    )
                    await self.write_user_request(fallback_opcode)
                    return
            round_num += 1
            progress = str(round_num) if on else f"{round_num}/{max_rounds}"
            _LOGGER.debug(
                "appliance-state write (2/%d, on=%s) returned HTTP 500, waking "
                "appliance and retrying (round %s)",
                APPLIANCE_STATE_LEAF,
                on,
                progress,
            )
            try:
                await self.wake()
            except (ResponseError, HomeAssistantError):
                pass
            await asyncio.sleep(3)

            try:
                status = await _write()
            except ResponseError as exc:
                if exc.status_code == 500 and (on or round_num < max_rounds):
                    continue
                _LOGGER.debug(
                    "appliance-state write (2/%d, on=%s) failed again after "
                    "wake (round %s, %s), falling back to GLOBAL_USER_REQ",
                    APPLIANCE_STATE_LEAF,
                    on,
                    progress,
                    exc,
                )
                await self.write_user_request(fallback_opcode)
                return
            except (NetworkTimeoutError, NetworkConnectionError) as exc:
                _LOGGER.debug(
                    "appliance-state write (2/%d, on=%s) failed again after "
                    "wake (round %s, %s), falling back to GLOBAL_USER_REQ",
                    APPLIANCE_STATE_LEAF,
                    on,
                    progress,
                    exc,
                )
                await self.write_user_request(fallback_opcode)
                return
            else:
                _LOGGER.debug(
                    "appliance-state write (2/%d, on=%s) accepted with HTTP %d "
                    "after wake and retry (round %s)",
                    APPLIANCE_STATE_LEAF,
                    on,
                    status,
                    progress,
                )
                return

    # --- legacy Dop1 writes (hood ventilation / light / settings) -----------

    async def _dop1_post(self, request: str, *, what: str) -> bytes:
        """POST a signed Dop1 request to /DOP/ and return the decrypted body.

        HTTP 400 is the firmware's way of rejecting a no-op (re-asserting the
        value the appliance already holds), the same convention `_put_state`
        already tolerates for /State writes. An automation re-sending the
        current fan level shouldn't surface as an error, so treat it as
        success with an empty body.
        """
        try:
            _, raw = await self._send(
                "POST",
                f"/Devices/{self._route}/DOP/",
                body={"Request": request},
                allowed_status=(200, 204),
            )
            if raw:
                _LOGGER.debug(
                    "%s: Dop1 %r answered %s", what, request, dop1_response_hex(raw)
                )
            return raw or b""
        except ResponseError as exc:
            if exc.status_code == 400:
                _LOGGER.debug("%s: Dop1 %r returned 400 (likely no-op)", what, request)
                return b""
            raise HomeAssistantError(
                f"{what} failed (HTTP {exc.status_code})."
            ) from exc

    async def set_fan_level(self, level: int) -> None:
        """Set the hood's ventilation level (0 = off, 1-3, 4 = boost, 5 = boost 2).

        Hood-only, and only on ProtocolVersion==2 appliances — the same gate
        the official app applies (see const.py). Returns as soon as the
        appliance acks: turning on takes a few seconds to show up in
        /State.VentilationStep while the motor spins up, and the push channel
        delivers that update when it lands.
        """
        await self._dop1_post(
            build_dop1_fan_level_request(level), what="Fan level write"
        )

    async def set_power_dop1(self, on: bool) -> None:
        """Switch a warming drawer or coffee machine on the older protocol
        on or off via Dop1 DeviceAction, as the app does. Not yet confirmed
        on an appliance.

        Like the app, a written answer whose acknowledge byte is not Success
        is an error. An empty answer (HTTP 204, or 400 for a no-op) counts as
        accepted.
        """
        raw = await self._dop1_post(
            build_dop1_device_action_request(on), what="Power write"
        )
        if not raw:
            return
        ack = parse_dop1_ack(raw)
        if ack is not None and ack != DOP1_ACK_SUCCESS:
            raise HomeAssistantError(
                "The appliance did not accept the power command "
                f"({DOP1_ACK_NAMES.get(ack, f'code {ack}')})."
            )

    async def set_fan_run_on_time(self, minutes: int) -> None:
        """Set the hood fan's run-on time (Nachlaufzeit) in minutes."""
        await self._dop1_post(
            build_dop1_run_on_time_request(minutes), what="Fan run-on time write"
        )

    async def set_main_light_dop1(self, on: bool, dim_value: int = 0xFFFF) -> None:
        """Switch the hood's main light via Dop1 SwitchLight_W.

        Same result as `light_on()`/`light_off()` but much faster to apply on
        hood firmware; callers keep the /State path as a fallback. Only this
        write carries a brightness (`dim_value`, 0xFFFF is full).
        """
        await self._dop1_post(
            build_dop1_main_light_request(on, dim_value), what="Main-light write"
        )

    async def read_setting_pf(self, pf_id: int) -> int | None:
        """Read a Programmierfunktion setting's current value.

        Returns None when the appliance doesn't answer with a value for this
        setting, which is how callers detect an unsupported one.
        """
        raw = await self._dop1_post(
            build_dop1_setting_pf_read_request(pf_id), what=f"Setting {pf_id} read"
        )
        if not raw:
            return None
        return parse_dop1_setting_pf_value(dop1_response_hex(raw), pf_id)

    # Cooling-family target-temperature writes are not supported via the LAN
    # protocol: the fridge's LAN HTTP server rejects every PUT/POST with 403
    # regardless of signature, so any cooling entity is read-only by design.
