"""Tiny DOP2 binary leaf parser.

Implements just enough of the DOP2 TLV structure to extract specific
attribute fields from known leaves on the oven. We do NOT aim to be a
general-purpose DOP2 parser — asyncmiele covers more of that space but
its registered parsers are stub implementations for many leaves.

Wire format observed live on H7560BP (firmware 09.14, EK057S) — matches
the RootNode encoding in akappner/dop2rs:

    Root header (12 bytes):
        u16  declared length (bytes that follow this u16)
        u16  unit
        u16  attribute
        u16  idx1                  (struct iterator index, 0 for atomic)
        u16  idx2                  (struct iterator end,   0 for atomic)
        u16  attribute count

    Each attribute (variable):
        u16  index
        u8   type
        ...  type-dependent value bytes

    Type codes (matched against akappner/dop2rs Dop2PayloadsKind enum):
        0x01 Bool (1B)   0x02 U8  (1B)   0x03 I8  (1B)   0x04 E8  (1B)
        0x05 U16  (2B)   0x06 I16 (2B)   0x07 E16 (2B)
        0x08 U32  (4B)   0x09 I32 (4B)   0x0a E32 (4B)
        0x0b U64  (8B)   0x0c I64 (8B)   0x0d E64 (8B)

    Nested/container type codes:
        0x10 MStruct   — u16 field_count, then field_count × (u16 idx, u8 type, value)
        0x11-0x1d arrays — u16 element_count, then the elements (see _ARRAY_TYPES)
        0x20 MString   — u16 byte_length, then byte_length bytes UTF-8
        0x21 AStruct   — u16 element_count, then element_count × (u16 field_count, fields...)
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Dop2Attribute:
    index: int
    type_code: int
    value: int | bool | None


_FIXED_SIZE_TYPES: dict[int, tuple[int, str]] = {
    0x01: (1, ">?"),   # Bool
    0x02: (1, ">B"),   # U8
    0x03: (1, ">b"),   # I8
    0x04: (1, ">B"),   # E8 (enum, treated as u8)
    0x05: (2, ">H"),   # U16
    0x06: (2, ">h"),   # I16
    0x07: (2, ">H"),   # E16
    0x08: (4, ">I"),   # U32
    0x09: (4, ">i"),   # I32
    0x0a: (4, ">I"),   # E32
    0x0b: (8, ">Q"),   # U64
    0x0c: (8, ">q"),   # I64
    0x0d: (8, ">Q"),   # E64
}

# Arrays: u16 element count, then the elements. Codes follow dop2rs
# Dop2Payloads; ArrayI64 and the float arrays are left out because their
# element size is not settled there.
_ARRAY_TYPES: dict[int, tuple[int, str]] = {
    0x11: (1, ">?"),   # ArrayBool
    0x12: (1, ">B"),   # ArrayU8
    0x13: (1, ">b"),   # ArrayI8
    0x14: (1, ">B"),   # ArrayE8
    0x15: (2, ">H"),   # ArrayU16
    0x16: (2, ">h"),   # ArrayI16
    0x17: (2, ">H"),   # ArrayE16
    0x18: (4, ">I"),   # ArrayU32
    0x19: (4, ">i"),   # ArrayI32
    0x1a: (4, ">I"),   # ArrayE32
    0x1b: (8, ">Q"),   # ArrayU64
    0x1d: (8, ">Q"),   # ArrayE64
}


def parse_simple_leaf(payload: bytes) -> tuple[int, int, list[Dop2Attribute]]:
    """Decode a DOP2 root leaf consisting of fixed-size tagged scalars.

    Returns (unit, attribute, attributes). Stops at the first variable-length
    field (struct / array / string) — those require a richer walker.
    """
    if len(payload) < 12:
        raise ValueError(f"payload too short ({len(payload)} bytes)")
    unit = struct.unpack_from(">H", payload, 2)[0]
    attribute = struct.unpack_from(">H", payload, 4)[0]
    # offsets 6-9 are idx1/idx2 (struct iterator), 10-11 is u16 declared_fields.
    count = struct.unpack_from(">H", payload, 10)[0]
    attrs: list[Dop2Attribute] = []
    off = 12
    for _ in range(count):
        if off + 3 > len(payload):
            break
        idx = struct.unpack_from(">H", payload, off)[0]
        t = payload[off + 2]
        off += 3
        size_fmt = _FIXED_SIZE_TYPES.get(t)
        if size_fmt is None:
            attrs.append(Dop2Attribute(index=idx, type_code=t, value=None))
            break
        size, fmt = size_fmt
        if off + size > len(payload):
            break
        v = struct.unpack_from(fmt, payload, off)[0]
        off += size
        attrs.append(Dop2Attribute(index=idx, type_code=t, value=v))
    return unit, attribute, attrs


# ---------------------------------------------------------------------------
# Nested MStruct walker
# ---------------------------------------------------------------------------

def _walk_fields(buf: bytes, off: int, count: int) -> tuple[dict[int, tuple[int, Any]], int]:
    """Walk `count` DOP2 fields starting at `off`, returning (field_dict, new_off).

    field_dict maps field_index → (type_tag, decoded_value).
    Decoded value for MStruct is a nested dict; for AStruct a list of dicts;
    for arrays a list; for MString a str; for scalars an int/bool.
    An unknown type tag is stored with value None and ends the walk.
    """
    result: dict[int, tuple[int, Any]] = {}
    for _ in range(count):
        if off + 3 > len(buf):
            break
        idx = struct.unpack_from(">H", buf, off)[0]
        t = buf[off + 2]
        off += 3

        if t in _FIXED_SIZE_TYPES:
            sz, fmt = _FIXED_SIZE_TYPES[t]
            if off + sz > len(buf):
                break
            v = struct.unpack_from(fmt, buf, off)[0]
            off += sz
            result[idx] = (t, v)

        elif t == 0x10:  # MStruct
            if off + 2 > len(buf):
                break
            inner_count = struct.unpack_from(">H", buf, off)[0]
            off += 2
            sub, off = _walk_fields(buf, off, inner_count)
            result[idx] = (t, sub)

        elif t == 0x21:  # AStruct
            if off + 2 > len(buf):
                break
            elem_count = struct.unpack_from(">H", buf, off)[0]
            off += 2
            elems: list[dict[int, tuple[int, Any]]] = []
            for _ in range(elem_count):
                if off + 2 > len(buf):
                    break
                fc = struct.unpack_from(">H", buf, off)[0]
                off += 2
                elem_dict, off = _walk_fields(buf, off, fc)
                elems.append(elem_dict)
            result[idx] = (t, elems)

        elif t in _ARRAY_TYPES:
            if off + 2 > len(buf):
                break
            arr_len = struct.unpack_from(">H", buf, off)[0]
            off += 2
            sz, fmt = _ARRAY_TYPES[t]
            if off + arr_len * sz > len(buf):
                break
            arr = [struct.unpack_from(fmt, buf, off + i * sz)[0] for i in range(arr_len)]
            off += arr_len * sz
            result[idx] = (t, arr)

        elif t == 0x20:  # MString
            if off + 2 > len(buf):
                break
            str_len = struct.unpack_from(">H", buf, off)[0]
            off += 2
            s = buf[off:off + str_len].decode("utf-8", errors="replace")
            off += str_len
            result[idx] = (t, s)

        else:
            # The size of an unknown type is unknown too: stop rather than
            # read the following bytes at a wrong offset.
            result[idx] = (t, None)
            break

    return result, off


# ---------------------------------------------------------------------------
# Typed convenience helper for GLOBAL_DeviceContext (DOP2 2/1585)
# ---------------------------------------------------------------------------

_WASH2DRY_LABELS: dict[int, str] = {
    0: "not_active",
    1: "activatable",
    2: "active",
    3: "ready_to_receive",
    4: "program_received",
    5: "no_program_available",
}


def _decode_dos_container(c: dict[int, tuple[int, Any]]) -> dict[str, Any]:
    bitmask = c.get(2, (None, 0))[1] or 0
    filling_level_struct = c.get(6, (None, {}))[1] or {}
    fill_pct = (filling_level_struct.get(2, (None, None))[1]
                if isinstance(filling_level_struct, dict) else None)
    return {
        "bitmask_inserted": bool(bitmask & 0x01),
        "bitmask_empty": bool(bitmask & 0x02),
        "bitmask_supported": bool(bitmask & 0x04),
        "bitmask_active": bool(bitmask & 0x08),
        "bitmask_low_level": bool(bitmask & 0x10),
        "container_size_ml": c.get(3, (None, None))[1],
        "initial_dosage_ml": c.get(4, (None, None))[1],
        "current_dosage_ml": c.get(5, (None, None))[1],
        "filling_level_pct": fill_pct,
    }


def _lifetime_total(
    device_attributes: dict[int, tuple[int, Any]] | None,
    attr: int,
    int_type: int | tuple[int, ...],
) -> int | None:
    """Consumption total from DWTDWM attrs 3/4 or lifetime attrs 5/6.

    Attrs 3/4 hold the last programme as GLOBAL_GenericParameterValueU16;
    attrs 5/6 hold lifetime totals as GLOBAL_GenericParameterValueU32. Both
    layouts put CurrentValue in field 4 and IntType in field 6. The tag must
    be 121 (GLOBAL_VALINT_ENERGY_WH) / 44 (GLOBAL_VALINT_ECO_WATER_LITER),
    or another accepted unit passed as a tuple; an unexpected unit such as
    45 (GLOBAL_VALINT_ECO_ENERGY_KWH) is never guessed.

    RequestMask is deliberately not checked. The app reads these counters
    only with mask 8 or 9, but the WCI660 reports its completed 855 Wh with
    mask 0, exactly matching the lifetime counter's increase over that wash.

    Several laundry appliances leave IntType at 0 although their values are
    Wh / litres, so untagged nonzero totals are accepted too. An untagged 0
    does not demonstrate support and returns None; it could be a counter the
    appliance does not keep, such as water on a dryer.
    """
    if not device_attributes:
        return None
    m = device_attributes.get(attr)
    if m and isinstance(m[1], dict):
        sub = m[1]
        accepted = int_type if isinstance(int_type, tuple) else (int_type,)
        tag = sub.get(6, (None, None))[1]
        if tag != 0 and tag not in accepted:
            return None
        total = sub.get(4, (None, None))[1]
        if isinstance(total, int) and (tag != 0 or total):
            return total
    return None


def _eco_current(
    prog: dict[int, tuple[int, Any]] | None,
    field: int,
    int_type: int | tuple[int, ...],
) -> int | None:
    """Current-programme consumption from prog field 10 (energy) / 11 (water).

    The value layout mirrors the forecasts (1 RequestMask, 2 CurrentValue,
    3 IntType). The app displays values only with RequestMask 8 or 9, but we
    deliberately accept mask 0 too: the WCI660 reports real energy values with
    mask and IntType both 0, progressing from 19 to 785 to 855 Wh in one wash.
    Explicitly tagged dishwasher values are accepted as well. An unexpected
    unit is never guessed.
    """
    if not prog:
        return None
    m = prog.get(field)
    if not (m and isinstance(m[1], dict)):
        return None
    sub = m[1]
    if sub.get(1, (None, None))[1] not in (0, 8, 9):
        return None
    accepted = int_type if isinstance(int_type, tuple) else (int_type,)
    if sub.get(3, (None, None))[1] not in (0, *accepted):
        return None
    value = sub.get(2, (None, None))[1]
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def cycle_consumption_advertised(
    context: dict[str, Any], value_key: str, field: int
) -> bool:
    """Whether 2/1585 has shown evidence of a current-cycle counter.

    Some machines idle with an untagged zero whether or not they ever update
    the counter. A tagged zero is explicit evidence, as is any nonzero value.
    Entity creation and active polling share this check so an appliance with
    no running energy counter is not read more often for Average power.
    """
    value = context.get(value_key)
    if value is None:
        return False
    if value != 0:
        return True
    prog = context.get("prog") or {}
    node = prog.get(field)
    if not (node and isinstance(node[1], dict)):
        return False
    return node[1].get(3, (None, None))[1] != 0


def _eco_forecast(prog: dict[int, tuple[int, Any]] | None, field: int) -> int | None:
    """EcoFeedback forecast from prog field 8 (energy) / 9 (water).

    GLOBAL_GenericParameterValueReadOnlyU8: 1 RequestMask, 2 CurrentValue,
    3 IntType. Appliances without the forecast send mask 0 and value 0, so
    only a mask of 8 or 9 counts. Dishwashers tag their water forecast 44
    (GLOBAL_VALINT_ECO_WATER_LITER), whose scale is unknown, so only an
    untagged or percent (1) value is read.
    """
    if not prog:
        return None
    m = prog.get(field)
    if not (m and isinstance(m[1], dict)):
        return None
    sub = m[1]
    if sub.get(1, (None, None))[1] not in (8, 9) or sub.get(3, (None, None))[1] not in (0, 1):
        return None
    value = sub.get(2, (None, None))[1]
    return value if isinstance(value, int) else None


def parse_program_list(payload: bytes) -> list[int]:
    """DOP2 2/1584 — GLOBAL_ProgramList: the programme ids the appliance offers.

    Field 1 ValidElements counts the used slots of field 2 ProgramIds (AU16);
    the rest of the array is zero padding. Verified on a G7655 (12 of 15
    slots, #61). Returns [] for anything that is not a 2/1584 read.
    """
    if len(payload) < 12:
        return []
    unit, leaf = struct.unpack_from(">HH", payload, 2)
    if (unit, leaf) != (2, 1584):
        return []
    root, _ = _walk_fields(payload, 12, struct.unpack_from(">H", payload, 10)[0])
    valid = root.get(1, (None, None))[1]
    ids = root.get(2, (None, None))[1]
    if not isinstance(valid, int) or not isinstance(ids, list):
        return []
    return [i for i in ids[:valid] if isinstance(i, int) and i > 0]


def parse_supported_user_requests(payload: bytes) -> list[int]:
    """GLOBAL_DeviceContext field 9 SupportedUserRequests, in field order.

    The user requests the appliance accepts right now, an AE16 zero padded
    to a fixed length; the padding is dropped. Any unit is accepted, since
    an oven answers the leaf under unit 1 and other appliances under unit 2.
    Returns [] for anything that is not a 1585 read or has no field 9.
    """
    if len(payload) < 12:
        return []
    if struct.unpack_from(">H", payload, 4)[0] != 1585:
        return []
    root, _ = _walk_fields(payload, 12, struct.unpack_from(">H", payload, 10)[0])
    offered = root.get(9, (None, None))[1]
    if not isinstance(offered, list):
        return []
    return [r for r in offered if isinstance(r, int) and r > 0]


@dataclass(frozen=True)
class DryerOptions:
    """What a dryer's selected programme allows and uses (DOP2 2/1574).

    `drying_steps` is the bitmask of the drying steps the programme allows,
    `drying_step` the one bit the dryer uses, which an extra such as
    DryCare 40 can change from the one chosen. `extras` maps the slot of
    each extra the programme offers to whether it is on. Bits and slots are
    the ones 2/1577 writes.
    """

    drying_steps: int = 0
    drying_step: int | None = None
    extras: dict[int, bool] = field(default_factory=dict)


def parse_dryer_options(payload: bytes) -> DryerOptions | None:
    """DOP2 2/1574 of a dryer: the drying steps and extras of its programme.

    Field 2 holds the options: sub-field 7 the drying step (1 nonzero when
    offered, 2 the allowed steps, 4 the step in use, both bitmasks) and
    sub-field 6 one struct per extra slot (1 nonzero when offered, 2 on).
    Decoded on a TWH780WP (EK057S, FW 09.14) against the app: Cottons
    allowed 4, 16, 64 and 512 (596), and DryCare 40 in slot 10 narrowed
    them to 20 and turned a chosen extra dry (64) into normal (16).
    None for anything that is not a complete 2/1574 read.
    """
    if len(payload) < 12:
        return None
    length, unit, leaf = struct.unpack_from(">HHH", payload)
    if (unit, leaf) != (2, 1574) or len(payload) < length + 2:
        return None
    root, _ = _walk_fields(payload, 12, struct.unpack_from(">H", payload, 10)[0])
    options = root.get(2, (None, None))[1]
    if not isinstance(options, dict):
        return None
    drying_steps = 0
    drying_step: int | None = None
    step = options.get(7, (None, None))[1]
    if isinstance(step, dict) and step.get(1, (None, 0))[1]:
        allowed = step.get(2, (None, 0))[1]
        current = step.get(4, (None, None))[1]
        if isinstance(allowed, int):
            drying_steps = allowed
        if isinstance(current, int) and current & drying_steps:
            drying_step = current
    extras: dict[int, bool] = {}
    slots = options.get(6, (None, None))[1]
    if isinstance(slots, dict):
        for slot, (_, entry) in slots.items():
            if isinstance(entry, dict) and entry.get(1, (None, 0))[1]:
                extras[slot] = bool(entry.get(2, (None, False))[1])
    return DryerOptions(drying_steps, drying_step, extras)


@dataclass(frozen=True)
class Notifications:
    """Active entries of DOP2 2/131, in the order the appliance lists them."""

    info_ids: tuple[int, ...] = ()
    error_ids: tuple[int, ...] = ()
    query_ids: tuple[int, ...] = ()


def parse_notifications(payload: bytes) -> Notifications | None:
    """DOP2 2/131 — GLOBAL_NTFCTN_Show: what the appliance is telling the user.

    Field 1 Infos, field 3 Errors and field 4 Queries are lists of slots whose
    field 1 is the Id (E16 for an info or a query, U32 for an error); an empty
    slot has Id 0. Seen on a G7310 (five info slots, one error slot of two
    fields) and a G7655 (the error slot has a third field), #15, and on a
    CM7750 (one slot each, #121). Returns None for anything that is not a
    2/131 read.
    """
    if len(payload) < 12:
        return None
    unit, leaf = struct.unpack_from(">HH", payload, 2)
    if (unit, leaf) != (2, 131):
        return None
    root, _ = _walk_fields(payload, 12, struct.unpack_from(">H", payload, 10)[0])

    def ids(field: int) -> tuple[int, ...]:
        slots = root.get(field, (None, None))[1]
        if not isinstance(slots, list):
            return ()
        found = (slot.get(1, (None, None))[1] for slot in slots if isinstance(slot, dict))
        return tuple(i for i in found if isinstance(i, int) and i > 0)

    return Notifications(info_ids=ids(1), error_ids=ids(3), query_ids=ids(4))


def parse_global_device_context(payload: bytes) -> dict[str, Any]:
    """DOP2 2/1585 — GLOBAL_DeviceContext.

    Strips the 12-byte root header and walks the nested MStruct, returning
    a typed convenience dict with the fields relevant to sensor entities.
    Returns an empty dict on any structural error.
    """
    if len(payload) < 12:
        return {}
    root_count = struct.unpack_from(">H", payload, 10)[0]
    root, _ = _walk_fields(payload, 12, root_count)

    device_state: dict[str, int] | None = None
    f1 = root.get(1)
    if f1 and f1[0] == 0x10 and isinstance(f1[1], dict):
        inner = f1[1]
        device_state = {
            "appliance_state": inner.get(1, (None, 0))[1],
            "operation_state": inner.get(2, (None, 0))[1],
            "process_state": inner.get(3, (None, 0))[1],
        }

    prog: dict | None = None
    f5 = root.get(5)
    if f5 and f5[0] == 0x10 and isinstance(f5[1], dict):
        prog = f5[1]

    device_attributes: dict | None = None
    dos_containers: list[dict] | None = None

    f6 = root.get(6)
    if f6 and f6[0] == 0x10 and isinstance(f6[1], dict):
        device_attributes = f6[1]
        f7 = device_attributes.get(7)
        if f7 and f7[0] == 0x21 and isinstance(f7[1], list):
            dos_containers = [_decode_dos_container(c) for c in f7[1]]

    wash2dry_raw: int | None = None
    f16 = root.get(16)
    if f16 is not None:
        wash2dry_raw = f16[1]

    # GLOBAL_DeviceAttributesCCA on a CM7 coffee machine (#121): fields 5
    # DrinksTillDescaling, 6 DrinksTillBrewUnitDegrease and 7
    # StateDescalingCartridge, the ones the app reads.
    coffee_attributes: dict = {}
    f8 = root.get(8)
    if f8 and f8[0] == 0x10 and isinstance(f8[1], dict):
        coffee_attributes = f8[1]

    return {
        "device_state": device_state,
        "prog": prog,
        "device_attributes_dwtdwm": device_attributes,
        "dos_containers": dos_containers,
        # DW-and-TDW-M (dishwasher family) consumable levels, from
        # GLOBAL_DeviceAttributesDWTDWM fields 8/9 — see the verification
        # note in sensor.py::_consumable_percent (verified live on a
        # G7655 against the Miele cloud API, issue #15).
        "salt_percent": (
            device_attributes.get(8, (None, None))[1]
            if device_attributes else None
        ),
        "rinse_aid_percent": (
            device_attributes.get(9, (None, None))[1]
            if device_attributes else None
        ),
        # GLOBAL_EnumDoorState: 0 unknown, 1 open, 2 closed, 3 locked,
        # 4 drying plus. Follows the door on a G7197 whose SignalDoor
        # never changes (issue #59).
        "door_state": (
            device_attributes.get(1, (None, None))[1]
            if device_attributes else None
        ),
        # GLOBAL_GenericParameterValueU32 with IntType field 6 =
        # 121 (GLOBAL_VALINT_ENERGY_WH) / 44 (GLOBAL_VALINT_ECO_WATER_LITER).
        # A WEJ885 washer tags its energy 46 (GLOBAL_VALINT_ECO_ENERGY_WATT);
        # its total tracks the Miele app's yearly kWh as Wh, the same
        # ratio as its water litres do (see test_dop2_lifetime_consumption).
        "lifetime_energy_wh": _lifetime_total(device_attributes, 5, (121, 46)),
        "lifetime_water_l": _lifetime_total(device_attributes, 6, 44),
        # Previous programme totals from DWTDWM attrs 3/4. Their layout and
        # units match the lifetime counters, including untagged laundry values.
        "last_energy_wh": _lifetime_total(device_attributes, 3, (121, 46)),
        "last_water_l": _lifetime_total(device_attributes, 4, 44),
        "current_energy_wh": _eco_current(prog, 10, (121, 46)),
        "current_water_l": _eco_current(prog, 11, 44),
        "energy_forecast_pct": _eco_forecast(prog, 8),
        "water_forecast_pct": _eco_forecast(prog, 9),
        "wash2dry_state": (
            _WASH2DRY_LABELS.get(wash2dry_raw) if wash2dry_raw is not None else None
        ),
        "drinks_until_descaling": coffee_attributes.get(5, (None, None))[1],
        "drinks_until_brew_unit_degreasing": coffee_attributes.get(6, (None, None))[1],
        "descaling_cartridge_raw": coffee_attributes.get(7, (None, None))[1],
    }


# ---------------------------------------------------------------------------
# Per-leaf convenience helpers (semantic interpretation)
# ---------------------------------------------------------------------------

def parse_hours_of_operation(payload: bytes) -> dict[str, int]:
    """DOP2 2/119 — `CS_HoursOfOperation` (akappner annotation).

    Attribute layout: 5 U32s indexed 1..5
      1 → hoursOfOperation
      2 → hoursOfOperationBeforeReplacement
      3 → hoursOfOperationSinceLastMaintenance
      4 → hoursOfOperationMode1
      5 → hoursOfOperationMode2

    All five raw U32 values are in **minutes**, not hours. The
    ValueInterpretation enum in the firmware defines DurationMin=6 but has
    no DurationHours entry; observed evidence (3302→3337 over ~14 h of
    wall-clock time, ~35 min of actual cooking) confirms the unit. On a
    washer and a dryer the total grew by the programme runtime in minutes
    (#87, see test_hours_of_operation_laundry).
    The sensor layer is responsible for converting to hours for display.
    """
    _, _, attrs = parse_simple_leaf(payload)
    labels = {
        1: "total",
        2: "before_replacement",
        3: "since_last_maintenance",
        4: "mode1",
        5: "mode2",
    }
    return {labels[a.index]: a.value for a in attrs
            if a.index in labels and isinstance(a.value, int)}
