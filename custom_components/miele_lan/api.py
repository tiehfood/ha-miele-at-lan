"""Thin facade over asyncmiele — fixes the bugs that broke writes on real devices.

What this module owns
---------------------
1. The MieleH256 PUT signing: device computes HMAC over the **padded** body, but
   upstream asyncmiele <=0.2.6 signs over the unpadded body and only pads at
   encrypt time → 403. We sign the padded body.
2. Action responses come back as JSON lists (e.g. ``[{"Success":{"DeviceAction":0}}]``).
   asyncmiele expects dicts → pydantic error. We unwrap when possible.
3. GLOBAL_USER_REQ is **not** the /State ``UserRequest`` field (washer-only,
   12141/12142). It's a binary write to DOP2 leaf ``2/1583``. We provide it here.

Everything else (crypto helpers, MieleClient class, response decryption) is
reused from asyncmiele.
"""

from __future__ import annotations

import asyncio
import binascii
import json
import logging
import struct
from typing import Any

import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from homeassistant.exceptions import HomeAssistantError

from asyncmiele import MieleClient
from asyncmiele.api import client as _client_mod
from asyncmiele.exceptions.network import (
    NetworkConnectionError,
    NetworkTimeoutError,
    ResponseError,
)
from asyncmiele.utils import crypto as _crypto
from asyncmiele.utils.http_consts import (
    ACCEPT_HEADER,
    CONTENT_TYPE_JSON,
    USER_AGENT,
)

from .const import (
    APPLIANCE_STATE_LEAF,
    APPLIANCE_STATE_OFF,
    APPLIANCE_STATE_ON,
    APPLIANCE_STATE_UNIT,
    DEVICE_ACTION_WAKE,
    DISHWASHER_FAMILY,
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
    LAUNDRY_FAMILY,
    OPCODE_LIGHT_OFF,
    OPCODE_LIGHT_ON,
    OPCODE_STOP,
    OPCODE_SWITCH_OFF,
    OPCODE_SWITCH_ON,
    PROCESS_ACTION_PAUSE,
    PROCESS_ACTION_START,
    PROCESS_ACTION_STOP,
    PROGRAM_PARAMETER_TARGET_TEMPERATURE,
    PROGRAM_SELECT_LEAF,
    PROGRAM_SELECT_UNIT,
    PROGRAM_SELECTABLE_STATUSES,
    RUN_ON_TIME_MINUTES,
    SELECTION_TYPE_PARAMETER,
    STATUS_IN_USE,
    STATUS_PROGRAMMED,
    STATUS_WAITING_TO_START,
    USER_REQUEST_LEAF,
    USER_REQUEST_UNIT,
    MieleAppliance,
    parse_minutes_field,
)
from .dop2 import _walk_fields

_LOGGER = logging.getLogger(__name__)


# 16-byte prefix for DOP2 leaf 2/1583 writes. Decoded:
#   0010 (len=16)  0001 (struct id?)  062f (leaf=1583)  0000 (idx)
#   00 00 00 01 00 01 07 00  (struct header — field 1, type 0x07/e16)
_OVEN_REQ_PREFIX = bytes.fromhex("00100001062f00000000000100010700")
_OVEN_REQ_SUFFIX = b"\x20" * 15  # padding


def _pad_request_body(raw: bytes, blocksize: int = 16, json_min: int = 64) -> bytes:
    """Padding that satisfies both the MieleRESTServer convention and AES-CBC.

    asyncmiele's ``pad_payload`` returns JSON bodies >= 64 chars unchanged,
    which then blow up AES-CBC for non-16-aligned lengths. We always pad to
    the next 16-byte boundary, and additionally keep the ``>= 64-byte``
    minimum for JSON so the device behaves identically to the reference.
    """
    if not raw:
        return raw
    target = max(json_min if raw[:1] == b"{" and raw[-1:] == b"}" else 0, len(raw))
    if target % blocksize:
        target = target + (blocksize - (target % blocksize))
    if raw[:1] == b"{" and raw[-1:] == b"}":
        spaces = target - len(raw)
        if spaces > 0:
            return raw[:-1] + b" " * spaces + b"}"
        return raw
    if target == len(raw):
        return raw
    return raw + b"\x20" * (target - len(raw))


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


# Where a dryer's GLOBAL_PS_Select keeps its options: attr 5 holds the
# parameters, with sub-attr 3 the drying step (U16 bitmask) and sub-attr 6
# one Bool per extra slot. See dop2.parse_dryer_options for the bits.
_DRYING_STEP_PATH = (5, 3)
_EXTRAS_PATH = (5, 6)


def build_dryer_option_payload(
    current: bytes, *, drying_step: int | None = None, extra: tuple[int, bool] | None = None
) -> bytes:
    """Build the DOP2 2/1577 write that sets a dryer's drying step or one extra.

    Read-modify-write, as the app leaves 2/1577 after a change: attr 3
    SelectionType 2 (parameter), and the drying step bit or the extra's
    Bool changed in attr 5. Verified on a TWH780WP: hand iron to extra dry,
    and DryCare 40 (slot 10) on and off, each answered 204 and taken over
    by the dryer as the app does it.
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
        struct.pack_into(">H", body, _value_offset(body, _DRYING_STEP_PATH, 0x05), drying_step)
    if extra is not None:
        slot, on = extra
        body[_value_offset(body, (*_EXTRAS_PATH, slot), 0x01)] = int(on)
    return bytes(body)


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


MOBILE_START_INACTIVE_MESSAGE = (
    "Mobile Start is not active. On the washing machine or dryer, choose "
    "Mobile Start and press Start on the machine, then try again."
)


def mobile_start_known_off(state: dict[str, Any]) -> bool:
    """Whether /State positively shows Mobile Start off (`RemoteEnable[2]`
    bit 0 clear). Unknown or malformed values count as not known off."""
    remote_enable = state.get("RemoteEnable")
    remote2 = (
        remote_enable[2]
        if isinstance(remote_enable, list) and len(remote_enable) > 2
        else None
    )
    return isinstance(remote2, int) and not remote2 & 1


def check_selection_precondition(
    state: dict[str, Any], device_type: MieleAppliance
) -> str | None:
    """Why a programme or option cannot be chosen now, or None.

    A programme and its options can be chosen while the appliance is on or
    programmed. A washer or dryer refuses the write with Error 28678 until
    Mobile Start is active (seen on a TWH780WP).
    """
    status = state.get("Status")
    if status not in PROGRAM_SELECTABLE_STATUSES:
        return (
            "A programme or option can only be chosen while the appliance is on "
            f"and not running (Status={status})."
        )
    if device_type in LAUNDRY_FAMILY and mobile_start_known_off(state):
        return MOBILE_START_INACTIVE_MESSAGE
    return None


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
    """Laundry's exact `/State`-based gate (`UserRequestsDopSource` /
    `DeviceStateExtensions`). Pause/Resume don't exist on this family at all
    (no button is wired for them), so this only ever sees Start/Stop.

    Stop needs no `RemoteEnable` check whatsoever — only `Status` in
    {waiting_to_start, in_use}. Start additionally needs remote control on
    (`RemoteEnable[0]` bit 0), and while a programme is merely "programmed"
    (not yet waiting), needs mobile start on (`RemoteEnable[2]` bit 0) with
    no delayed start queued.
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
    remote0 = remote_enable[0] if isinstance(remote_enable, list) and remote_enable else None
    if isinstance(remote0, int) and not remote0 & 1:
        return f"Remote control is off on this appliance (RemoteEnable={remote_enable!r})."

    if not isinstance(status, int):
        return None
    if status == STATUS_WAITING_TO_START:
        return None
    if status == STATUS_PROGRAMMED:
        minutes = parse_minutes_field(state.get("StartTime"))
        start_time_known_positive = isinstance(minutes, int) and minutes > 0
        if not mobile_start_known_off(state) and not start_time_known_positive:
            return None

    return (
        f"Start is not available right now (Status={status}, RemoteEnable={remote_enable!r}). "
        "Start works when a programme is waiting to start (Status 4), or is programmed "
        "(Status 3) with Mobile start on and no delayed start."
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


def build_dop1_setting_pf_read_request(pf_id: int) -> str:
    """Setting_PF_Lesen_BE — ask for a Programmierfunktion's current value."""
    if not 0 <= pf_id <= 0xFFFF:
        raise ValueError(f"PF id out of range: {pf_id}")
    section = bytearray(3)
    struct.pack_into(">H", section, 1, pf_id)
    return _dop1_request(
        DOP1_SETTING_PF_OBJECT_ID, DOP1_REQUEST_TYPE_READ, bytes(section)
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


def _decrypt_body(raw: bytes, signature: bytes, group_key: bytes, resource: str) -> bytes:
    """Decrypt a response and drop its 0x20 padding.

    asyncmiele strips every trailing 0x20, which also eats the end of a
    binary DOP2 leaf whose last byte is 32. A DOP2 leaf declares its length
    (excluding the 2-byte length field), so it is cut there instead; JSON
    bodies, DOP2 error bodies included, keep the plain strip.
    """
    key = group_key[: len(group_key) // 2]
    iv = signature[: len(signature) // 2]
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    plain = decryptor.update(raw) + decryptor.finalize()
    if "/DOP2/" in resource and len(plain) >= 2:
        end = int.from_bytes(plain[:2], "big") + 2
        if end <= len(plain):
            return plain[:end]
    return plain.rstrip(b"\x20")


def _plain_body(raw: bytes, sig_header: str | None, group_key: bytes, resource: str) -> bytes:
    """A response body as sent, or decrypted when it came with a signature."""
    if not sig_header:
        return raw  # unencrypted error/text body
    sig_hex = sig_header.split(":", 1)[1]
    if len(sig_hex) % 2:
        sig_hex = "0" + sig_hex
    return _decrypt_body(raw, binascii.a2b_hex(sig_hex), group_key, resource)


def _error_code(
    raw: bytes, sig_header: str | None, group_key: bytes, resource: str
) -> int | None:
    """The code of a refused request, if its body is `{"Error": n}`.

    The appliance says there why it refused, which the HTTP status alone
    does not: an oven answers 500 both to a command it cannot run now and
    to a value outside the programme's range.
    """
    try:
        body = json.loads(_plain_body(raw, sig_header, group_key, resource))
    except (ValueError, IndexError):
        return None
    code = body.get("Error") if isinstance(body, dict) else None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


async def _patched_request_bytes(
    self: MieleClient,
    method: str,
    resource: str,
    *,
    body: bytes | str | dict[str, Any] | None = None,
    allowed_status: tuple[int, ...] = (200,),
) -> tuple[int, bytes]:
    """Drop-in replacement for MieleClient._request_bytes that signs the padded body.

    Returns (status_code, decrypted_bytes_or_raw).
    """
    method = method.upper()

    if body is None:
        raw_body: bytes = b""
    elif isinstance(body, bytes):
        raw_body = body
    elif isinstance(body, str):
        raw_body = body.encode("utf-8")
    else:
        raw_body = json.dumps(body).encode("utf-8")

    date_str = self._get_date_str()
    # Methods that carry a request body: PUT and POST. The official Miele cloud
    # uses POST with the same Content-Type + encrypted-body protocol as PUT
    # (verified via APK decompile of ISubscriptionApi).
    body_method = method in ("PUT", "POST")
    content_type_header = CONTENT_TYPE_JSON if body_method else ""

    if body_method and raw_body:
        signed_body = _pad_request_body(raw_body)
    else:
        signed_body = raw_body

    auth_header, iv = _crypto.build_auth_header(
        method=method,
        host=self.host,
        resource=resource,
        date=date_str,
        group_id=self.group_id,
        group_key=self.group_key,
        content_type_header=content_type_header,
        body=signed_body,
    )

    if body_method and signed_body:
        aes_key = self.group_key[: len(self.group_key) // 2]
        data_to_send: bytes | None = _crypto.encrypt_payload(signed_body, aes_key, iv)
    else:
        data_to_send = None

    headers = {
        "Accept": ACCEPT_HEADER,
        "User-Agent": USER_AGENT,
        "Host": self.host,
        "Date": date_str,
        "Authorization": auth_header,
    }
    if content_type_header:
        headers["Content-Type"] = content_type_header

    url = f"http://{self.host}{resource}"
    session = await self._get_session()

    try:
        async with session.request(
            method, url, data=data_to_send, headers=headers, timeout=self.timeout
        ) as resp:
            raw = await resp.read()
            status = resp.status

            sig_header = resp.headers.get("X-Signature")
            if status not in allowed_status:
                err = ResponseError(status, f"API error for {resource}")
                err.error_code = _error_code(raw, sig_header, self.group_key, resource)
                raise err
            if status == 204 or not raw:
                return status, b""
            return status, _plain_body(raw, sig_header, self.group_key, resource)
    except asyncio.TimeoutError as exc:
        raise NetworkTimeoutError(str(exc)) from exc
    except aiohttp.ClientError as exc:
        # Dropped keep-alive, reset or truncated body: every caller maps
        # NetworkConnectionError to a readable error and set_power falls back.
        raise NetworkConnectionError(str(exc)) from exc


def _install_patches() -> None:
    """Monkey-patch asyncmiele's MieleClient with our PUT-signing fix.

    Idempotent — safe to call repeatedly.
    """
    if getattr(_client_mod.MieleClient._request_bytes, "_miele_lan_patched", False):
        return
    _patched_request_bytes._miele_lan_patched = True  # type: ignore[attr-defined]
    _client_mod.MieleClient._request_bytes = _patched_request_bytes  # type: ignore[assignment]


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

    Wraps :class:`asyncmiele.MieleClient`. Use as an async context manager.

    >>> async with MieleLanClient.from_hex(host, group_id_hex, group_key_hex, route) as c:
    ...     state = await c.get_state()
    """

    def __init__(self, client: MieleClient, route: str) -> None:
        _install_patches()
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
        _install_patches()
        client = MieleClient.from_hex(host, group_id_hex, group_key_hex, timeout=timeout)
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
    def raw(self) -> MieleClient:
        """Escape hatch to the underlying asyncmiele client for unwrapped calls."""
        return self._client

    # --- reads ---------------------------------------------------------------

    async def get_devices(self) -> dict[str, Any]:
        return await self._client.get_devices()

    async def get_ident(self) -> Any:
        return await self._client.get_device_ident(self._route)

    async def get_state(self) -> Any:
        return await self._client.get_device_state(self._route)

    async def read_dop2(self, unit: int, attr: int, idx1: int = 0, idx2: int = 0) -> bytes:
        """Raw DOP2 leaf read. Returns the decrypted body verbatim."""
        resource = f"/Devices/{self._route}/DOP2/{unit}/{attr}?idx1={idx1}&idx2={idx2}"
        status, raw = await self._client._request_bytes("GET", resource, allowed_status=(200,))
        if status != 200:
            raise ResponseError(status, f"DOP2 read {unit}/{attr} returned {status}")
        return raw

    # --- writes --------------------------------------------------------------

    async def _put_state(self, body: dict[str, Any]) -> dict[str, Any]:
        """PUT /State and parse the (list-wrapped) response.

        The device rejects no-op writes (writing the current value) with HTTP 400.
        We treat that as success — the caller's intent is satisfied.
        """
        try:
            status, raw = await self._client._request_bytes(
                "PUT",
                f"/Devices/{self._route}/State",
                body=body,
                allowed_status=(200, 204),
            )
        except ResponseError as e:
            if "HTTP error 400" in str(e):
                _LOGGER.debug("/State write %r returned 400 (likely no-op)", body)
                return {}
            raise
        except NetworkTimeoutError as exc:
            raise HomeAssistantError(
                "The appliance did not respond to the command (timeout)."
            ) from exc
        except NetworkConnectionError as exc:
            raise HomeAssistantError("Could not connect to the appliance.") from exc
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
            _, raw = await self._client._request_bytes(
                "PUT",
                f"/Devices/{self._route}/State",
                body={"ProcessAction": action},
                allowed_status=(200, 204),
            )
        except ResponseError as exc:
            raise HomeAssistantError(
                f"The appliance refused this command (HTTP {exc.status_code})."
            ) from exc
        except NetworkTimeoutError as exc:
            raise HomeAssistantError(
                "The appliance did not respond to the command (timeout)."
            ) from exc
        except NetworkConnectionError as exc:
            raise HomeAssistantError("Could not connect to the appliance.") from exc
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
            await self._client._request_bytes(
                "PUT", resource, body=payload, allowed_status=(200, 204)
            )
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
                    raise HomeAssistantError(MOBILE_START_INACTIVE_MESSAGE) from exc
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
        except NetworkTimeoutError as exc:
            raise HomeAssistantError(
                "The appliance did not respond to the command (timeout)."
            ) from exc
        except NetworkConnectionError as exc:
            raise HomeAssistantError("Could not connect to the appliance.") from exc

    async def _read_program_selection(self) -> tuple[str, bytes]:
        """GET DOP2 2/1577 (GLOBAL_PS_Select): its resource and the read."""
        resource = (
            f"/Devices/{self._route}/DOP2/"
            f"{PROGRAM_SELECT_UNIT}/{PROGRAM_SELECT_LEAF}?idx1=0&idx2=0"
        )
        try:
            _, current = await self._client._request_bytes(
                "GET", resource, allowed_status=(200,)
            )
        except ResponseError as exc:
            raise HomeAssistantError(
                f"Reading the current programme selection failed (HTTP {exc.status_code})."
            ) from exc
        except NetworkTimeoutError as exc:
            raise HomeAssistantError(
                "The appliance did not respond to the command (timeout)."
            ) from exc
        except NetworkConnectionError as exc:
            raise HomeAssistantError("Could not connect to the appliance.") from exc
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
            payload = build_dryer_option_payload(
                current, drying_step=drying_step, extra=extra
            )
        except ValueError as exc:
            raise HomeAssistantError(
                f"Unexpected programme selection data from the appliance ({exc})."
            ) from exc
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

    async def stop_program(self) -> None:
        """Stop the running programme of an oven.

        DOP2 STOP first, which is what ovens with a DOP2 write path accept.
        An oven whose firmware answers HTTP 404 to every DOP2 write (an
        H6800BMX did) falls back to `PUT /State {"ProcessAction": 2}`, which
        it carried out: Status went from 5 (in use) to 2 and the programme
        ended. Other refusals, such as 403 or 500, are reported as they are.
        """
        try:
            await self.write_user_request(OPCODE_STOP)
        except DopWritesBlockedError:
            await self.send_process_action(PROCESS_ACTION_STOP)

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
        and retry — we do the same, and repeat that wake-and-retry round up
        to twice before giving up. One round is not always enough: a G7310
        dishwasher deep in standby (issue #16) needed a second round to
        switch on. Only a repeated HTTP 500 earns another round — a
        non-500 HTTP status or a network error, on the first try or any
        retry, falls back to the existing GLOBAL_USER_REQ write immediately
        so the user still sees today's mapped error messages if that also
        fails. The common case is ~6-7s, dominated by the two 3s sleeps.
        The reachable ceiling is ~46s: round 1's wake, round 2's wake,
        round 2's retry, and the fallback write can each hit the 10s
        client timeout, on top of the two fixed 3s sleeps — a timeout on
        the initial write or on round 1's retry can't add to this ceiling,
        since either falls back immediately instead of continuing.
        """
        payload = build_appliance_state_payload(on)
        resource = (
            f"/Devices/{self._route}/DOP2/"
            f"{APPLIANCE_STATE_UNIT}/{APPLIANCE_STATE_LEAF}?idx1=0&idx2=0"
        )
        fallback_opcode = OPCODE_SWITCH_ON if on else OPCODE_SWITCH_OFF
        max_rounds = 2

        async def _write() -> int:
            status, _ = await self._client._request_bytes(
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

        for round_num in range(1, max_rounds + 1):
            _LOGGER.debug(
                "appliance-state write (2/%d, on=%s) returned HTTP 500, waking "
                "appliance and retrying (round %d/%d)",
                APPLIANCE_STATE_LEAF,
                on,
                round_num,
                max_rounds,
            )
            try:
                await self.wake()
            except (ResponseError, HomeAssistantError):
                pass
            await asyncio.sleep(3)

            try:
                status = await _write()
            except ResponseError as exc:
                if exc.status_code == 500 and round_num < max_rounds:
                    continue
                _LOGGER.debug(
                    "appliance-state write (2/%d, on=%s) failed again after "
                    "wake (round %d/%d, %s), falling back to GLOBAL_USER_REQ",
                    APPLIANCE_STATE_LEAF,
                    on,
                    round_num,
                    max_rounds,
                    exc,
                )
                await self.write_user_request(fallback_opcode)
                return
            except (NetworkTimeoutError, NetworkConnectionError) as exc:
                _LOGGER.debug(
                    "appliance-state write (2/%d, on=%s) failed again after "
                    "wake (round %d/%d, %s), falling back to GLOBAL_USER_REQ",
                    APPLIANCE_STATE_LEAF,
                    on,
                    round_num,
                    max_rounds,
                    exc,
                )
                await self.write_user_request(fallback_opcode)
                return
            else:
                _LOGGER.debug(
                    "appliance-state write (2/%d, on=%s) accepted with HTTP %d "
                    "after wake and retry (round %d/%d)",
                    APPLIANCE_STATE_LEAF,
                    on,
                    status,
                    round_num,
                    max_rounds,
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
            _, raw = await self._client._request_bytes(
                "POST",
                f"/Devices/{self._route}/DOP/",
                body={"Request": request},
                allowed_status=(200, 204),
            )
            return raw or b""
        except ResponseError as exc:
            if exc.status_code == 400:
                _LOGGER.debug("%s: Dop1 %r returned 400 (likely no-op)", what, request)
                return b""
            raise HomeAssistantError(
                f"{what} failed (HTTP {exc.status_code})."
            ) from exc
        except NetworkTimeoutError as exc:
            raise HomeAssistantError(
                "The appliance did not respond to the command (timeout)."
            ) from exc
        except NetworkConnectionError as exc:
            raise HomeAssistantError("Could not connect to the appliance.") from exc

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
        # The device answers with JSON {"Response": "<hex>"}; fall back to
        # treating the body itself as the section if that shape ever changes.
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            response_hex = parsed.get("Response", "") if isinstance(parsed, dict) else ""
        except json.JSONDecodeError:
            response_hex = raw.hex()
        _LOGGER.debug("setting %d read response: %s", pf_id, response_hex)
        return parse_dop1_setting_pf_value(response_hex, pf_id)

    # Cooling-family target-temperature writes are not supported via the LAN
    # protocol: the fridge's LAN HTTP server rejects every PUT/POST with 403
    # regardless of signature, so any cooling entity is read-only by design.
