"""Which form a push's signature matches: checked, logged and counted only.

The appliance side is simulated with the same signing the integration uses
for its own requests (transport.sign_request).
"""

import asyncio
import datetime as dt
import json
from email.utils import format_datetime
from types import SimpleNamespace

from custom_components.miele_lan.push_listener import (
    MielePushListener,
    _decrypt_padded,
    _miele_pad,
    date_offset,
    push_signature_variant,
)
from custom_components.miele_lan.transport import encrypt, sign_request

GROUP_ID = "AB" * 8
GROUP_KEY = "5A" * 64
PEER = "000123456789"
PATH = f"/Devices/000999000001/SuperVision/{PEER}/State"
HOST = "192.0.2.10:18082"
CTYPE = "application/vnd.miele.v1+json; charset=utf-8"
ACCEPT = "application/vnd.miele.v1+json"
DATE = "Sat, 28 Nov 2026 23:00:00 GMT"
BODY = json.dumps({"Resource": "/State", "Content": {"Status": 5}}).encode()


def _signed_push(*, host: str = HOST, plain: bytes = BODY):
    """A push as an appliance would send it, signed like the integration signs."""
    padded = _miele_pad(plain)
    auth, iv = sign_request(
        "PUT", host,
        resource=PATH,
        date=DATE,
        group_id=bytes.fromhex(GROUP_ID),
        group_key=bytes.fromhex(GROUP_KEY),
        content_type=CTYPE,
        body=padded,
    )
    gk = bytes.fromhex(GROUP_KEY)
    body = encrypt(padded, gk[: len(gk) // 2], iv)
    headers = {
        "Host": HOST,
        "Content-Type": CTYPE,
        "Accept": ACCEPT,
        "Date": DATE,
        "Authorization": auth,
    }
    return headers, body, auth.split(":", 1)[1]


def _variant(headers, body, sig):
    return push_signature_variant(
        method="PUT", path_qs=PATH, headers=headers,
        padded=_decrypt_padded(GROUP_KEY, sig, body), group_key=GROUP_KEY, sig_hex=sig,
    )


def test_a_push_signed_like_our_requests_is_recognised() -> None:
    headers, body, sig = _signed_push()
    assert _variant(headers, body, sig) == "host,ctype,accept,padded"


def test_a_push_signed_without_the_port_names_that_form() -> None:
    headers, body, sig = _signed_push(host=HOST.rsplit(":", 1)[0])
    assert _variant(headers, body, sig) == "host-no-port,ctype,accept,padded"


def test_a_changed_header_or_signature_matches_nothing() -> None:
    headers, body, sig = _signed_push()
    assert _variant({**headers, "Date": "Sun, 29 Nov 2026 23:00:00 GMT"}, body, sig) is None
    assert _variant(headers, body, sig[:-2] + ("00" if sig[-2:] != "00" else "11")) is None


def _listener() -> MielePushListener:
    return MielePushListener(
        our_fab="000999000001", group_id=GROUP_ID, group_key=GROUP_KEY,
        host_ip="192.0.2.1", port=18082, on_push=lambda event: asyncio.sleep(0),
    )


def _request(headers):
    return SimpleNamespace(
        method="PUT", path=PATH, path_qs=PATH, headers=headers,
        match_info={"peerfab": PEER},
    )


def test_results_are_counted_per_appliance_and_nothing_secret_is_kept() -> None:
    listener = _listener()
    headers, body, sig = _signed_push()
    padded = _decrypt_padded(GROUP_KEY, sig, body)

    listener._check_signature(_request(headers), headers, padded, sig)
    listener._check_signature(_request(headers), {**headers, "Date": "x"}, padded, sig)

    counts = listener.signature_checks[PEER]
    assert counts["verified"] == 1
    assert counts["mismatched"] == 1
    assert counts["forms"] == {"host,ctype,accept,padded": 1}
    kept = json.dumps(listener.signature_checks)
    assert sig not in kept and GROUP_KEY not in kept and "Authorization" not in kept


def test_a_failing_check_never_raises() -> None:
    listener = _listener()
    listener._check_signature(_request({}), {}, b"not a multiple of 16", "zz")
    assert listener.signature_checks == {}


def test_how_far_the_module_clock_is_off_is_measured() -> None:
    ahead = format_datetime(dt.datetime.now(dt.UTC) + dt.timedelta(seconds=30), usegmt=True)
    assert 28 <= date_offset(ahead) <= 31
    assert date_offset("not a date") is None
    assert date_offset("") is None
    assert date_offset("Mon, 01 Jan 99999999999999999999 00:00:00 GMT") is None
