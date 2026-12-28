"""Pure helpers for the read-only dump debug services.

No Home Assistant imports here — this module is exercised directly by
tests/test_dop2_dump.py without booting HA.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# Every HTTP status a device might plausibly answer with. The dump service is
# explicitly interested in the non-200 cases (403/404/500 tell a user whether
# their firmware exposes a leaf at all), so nothing here should raise.
ANY_HTTP_STATUS: tuple[int, ...] = tuple(range(100, 600))


def build_dop2_resource(
    fab: str, unit: int, attribute: int, idx1: int = 0, idx2: int = 0
) -> str:
    """Build the DOP2 leaf resource path."""
    return f"/Devices/{fab}/DOP2/{unit}/{attribute}?idx1={idx1}&idx2={idx2}"


def bytes_to_hex(data: bytes) -> str:
    """Lowercase hex dump of a leaf body, safe to paste into a GitHub issue."""
    return data.hex()


SERIAL_PLACEHOLDER = b"X"
_FAB_NUMBER_VALUE = re.compile(rb'"FabNumber"\s*:\s*"([^"]*)"')
# A known serial is replaced wherever it occurs (SuperVision keys, Index
# links, DOP2 strings). A short one would also hit unrelated bytes, so it is
# only replaced where it stands as a FabNumber value.
_MIN_GLOBAL_SERIAL_LENGTH = 6
# The SuperVision roster names every appliance of the household by its fab,
# as a key and in a link, including ones Miele@LAN does not know.
_DIGITS_STRING = re.compile(rb'"(\d{10,})(?=["/])')


def redact_serials(body: bytes, serials: Iterable[str]) -> bytes:
    """Replace serial numbers in a dumped body with a same-length run of X.

    Every `"FabNumber":"..."` value and every JSON string that starts with
    ten or more digits is replaced in place, and every known serial wherever
    it occurs. Length and every other byte stay as they
    were, so offsets in a pasted dump still match the appliance's data.
    """
    redacted = bytearray(body)
    for pattern in (_FAB_NUMBER_VALUE, _DIGITS_STRING):
        for match in pattern.finditer(body):
            start, end = match.span(1)
            redacted[start:end] = SERIAL_PLACEHOLDER * (end - start)
    for serial in sorted(
        {s for s in serials if len(s) >= _MIN_GLOBAL_SERIAL_LENGTH}, key=len, reverse=True
    ):
        needle = serial.encode()
        redacted = redacted.replace(needle, SERIAL_PLACEHOLDER * len(needle))
    return bytes(redacted)


# What the `dump_rest_resource` debug service offers in its dropdown. Any other
# path below the appliance is accepted too, because a new protocol generation
# links resources nobody has seen yet from its index.
REST_RESOURCE_INDEX = "Index"
REST_RESOURCE_SUGGESTIONS: tuple[str, ...] = (
    "Ident", "State", "State.ExtendedState", REST_RESOURCE_INDEX,
)

_REST_PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*/?")
_REST_PATH_MAX_LENGTH = 200


def rest_resource_name(value: object) -> str:
    """Validate the `resource` input of `dump_rest_resource`.

    The path stays below `/Devices/{fab}/`: the household key and the Wi-Fi
    credentials live on host-scoped resources, and a result of this service
    is meant to be pasted into a public issue. So no leading slash, no `..`
    segment, no query string and no percent-encoding.
    """
    if (
        not isinstance(value, str)
        or len(value) > _REST_PATH_MAX_LENGTH
        or not _REST_PATH.fullmatch(value)
        or any(not segment.strip(".") for segment in value.rstrip("/").split("/"))
    ):
        raise ValueError(f"unsupported resource: {value!r}")
    return value


def build_rest_resource(fab: str, resource_name: str) -> str:
    """Build a plain `/Devices/{fab}/{resource_name}` REST resource path.

    Some appliances (notably some hobs) don't implement DOP2 at all and
    answer 404 to every `/DOP2/...` leaf, while still answering fine on the
    plain REST resources such as `/State`. This lets users capture the raw
    JSON straight from the appliance for debugging — e.g. to see the actual
    length/shape of the hex-encoded `ExtendedState` blob on a model that
    isn't yet covered by `extended_state.py`.

    `Index` is the device root: the appliance's own list of the resources it
    serves, which is the first thing to look at on a protocol generation
    that answers 404 on every DOP2 leaf. The names it links can be read by
    passing them as `resource_name`, exactly as typed (a trailing slash is
    kept, since the index writes its links with one).
    """
    if resource_name == REST_RESOURCE_INDEX:
        return f"/Devices/{fab}"
    return f"/Devices/{fab}/{rest_resource_name(resource_name)}"


_DOP1_OBJECT_ID = re.compile(r"(?:0[xX])?([0-9A-Fa-f]{4})")


def dop1_object_id(value: object) -> str:
    """Validate the `object_id` input of `dump_dop1_object`: four hex digits.

    Only text is accepted. Unquoted in YAML, 8907 and 0x8907 are both numbers
    and could not be told apart, so the wrong object would be read.
    """
    match = _DOP1_OBJECT_ID.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(
            f"object_id must be four hex digits in quotes, like \"8907\": {value!r}"
        )
    return match.group(1).upper()


_ASCII_SERIAL = re.compile(rb"\d{10,}")


def redact_dop1_serials(data: bytes, serials: Iterable[str]) -> bytes:
    """Replace serial numbers in a decoded Dop1 answer, keeping its length.

    `redact_serials` is for text: run over the JSON around a Dop1 answer it
    would blank any hex string that happens to hold only decimal digits, such
    as "890711020002". Here the bytes themselves are searched, for any ASCII
    run of ten or more digits and for every known serial as ASCII, as packed
    decimal digits and as a number in either byte order.
    """
    redacted = _ASCII_SERIAL.sub(lambda m: SERIAL_PLACEHOLDER * len(m.group()), data)
    needles: set[bytes] = set()
    for serial in serials:
        if len(serial) < _MIN_GLOBAL_SERIAL_LENGTH:
            continue
        needles.add(serial.encode())
        if not (serial.isascii() and serial.isdigit()):
            continue
        number = int(serial)
        needles.add(bytes.fromhex(serial.zfill(len(serial) + len(serial) % 2)))
        size = (number.bit_length() + 7) // 8
        needles.update(number.to_bytes(size, order) for order in ("big", "little"))
    for needle in sorted(needles, key=len, reverse=True):
        # Fewer than four bytes would also hit unrelated data.
        if len(needle) >= 4:
            redacted = redacted.replace(needle, SERIAL_PLACEHOLDER * len(needle))
    return redacted
