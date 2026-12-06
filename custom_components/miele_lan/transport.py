"""Signed HTTP to a Miele appliance: MieleH256 signing, AES-CBC bodies,
padding and the errors callers catch. No Home Assistant imports.

The header constants, the exception classes, `sign_request`, `encrypt` and
`decrypt_response` are adapted from asyncmiele 0.2.6
(Copyright (c) 2023 AsyncMiele Contributors, MIT License; full text in
LICENSE.asyncmiele next to this file).
"""

from __future__ import annotations

import asyncio
import binascii
import datetime as dt
import hashlib
import hmac
import json
import logging
import time
from email.utils import format_datetime, parsedate_to_datetime
from typing import Any

import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

ACCEPT = "application/vnd.miele.v1+json"
USER_AGENT = "Miele@mobile 2.3.3 iOS"
# The spaces are part of what appliances have always been sent and signed with.
CONTENT_TYPE = "application / vnd.miele.v1 + json; charset = utf - 8"

# From this deviation on, an appliance's clock counts as off. One that keeps
# time is within a few seconds; an EK039W module refuses a Date some 5 to 10
# minutes behind its own clock with HTTP 403 (#105).
CLOCK_DEVIATION_SECONDS = 120
# A reading further ahead than this is not believed: the Date comes from an
# unsigned answer.
MAX_CLOCK_OFFSET_SECONDS = 2 * 24 * 3600
# How long a reading of the appliance's clock is reused.
_CLOCK_READING_SECONDS = 60

_LOGGER = logging.getLogger(__name__)


class MieleTransportError(Exception):
    """A signed request to an appliance failed."""


class NetworkConnectionError(MieleTransportError):
    """The appliance could not be reached, or dropped the connection."""


class NetworkTimeoutError(MieleTransportError):
    """The appliance did not answer in time."""


class ParseError(MieleTransportError):
    """The appliance's answer does not have the expected shape."""


class ResponseError(MieleTransportError):
    """The appliance answered with a status the caller does not accept.

    `error_code` is the appliance's own reason from an `{"Error": n}` body.
    """

    def __init__(self, status_code: int, message: str | None = None) -> None:
        self.status_code = status_code
        self.message = message
        self.error_code: int | None = None
        super().__init__(f"HTTP error {status_code}{': ' + message if message else ''}")


def http_date() -> str:
    """The current time as the Date header every signature covers.

    Not strftime: its weekday and month names follow the process locale,
    which another integration may have changed.
    """
    return format_datetime(dt.datetime.now(dt.UTC), usegmt=True)


def seconds_ahead(date: str | None) -> float | None:
    """Seconds an HTTP Date header is ahead of the local clock; None when it
    is not a date."""
    try:
        theirs = parsedate_to_datetime(date)
    except (TypeError, ValueError):
        return None
    if theirs.tzinfo is None:
        theirs = theirs.replace(tzinfo=dt.UTC)
    return (theirs - dt.datetime.now(dt.UTC)).total_seconds()


def sign_request(
    method: str,
    host: str,
    resource: str,
    date: str,
    group_id: bytes,
    group_key: bytes,
    *,
    content_type: str = "",
    body: bytes = b"",
) -> tuple[str, bytes]:
    """The MieleH256 Authorization header of a request, and the IV its body
    is encrypted with: the first 16 bytes of the signature."""
    canonical = (
        f"{method.upper()}\n{host}/{resource.lstrip('/')}\n{content_type}\n{ACCEPT}\n{date}\n"
    ).encode("utf-8") + body
    digest = hmac.new(group_key, canonical, hashlib.sha256).digest()
    return f"MieleH256 {group_id.hex().upper()}:{digest.hex().upper()}", digest[:16]


def encrypt(plaintext: bytes, key: bytes, iv: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(plaintext) + encryptor.finalize()


def _decrypt(body: bytes, signature: bytes, group_key: bytes) -> bytes:
    key = group_key[: len(group_key) // 2]
    iv = signature[: len(signature) // 2]
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return decryptor.update(body) + decryptor.finalize()


def decrypt_response(body: bytes, signature: bytes, group_key: bytes) -> bytes:
    """Decrypt a signed body and strip every trailing 0x20.

    The IV is the first half of the signature, so only a 32-byte signature
    gives a valid one.
    """
    return _decrypt(body, signature, group_key).rstrip(b"\x20")


def _pad_request_body(raw: bytes, blocksize: int = 16, json_min: int = 64) -> bytes:
    """Padding of the requests MieleLanClient signs: every body to the next
    16-byte boundary for AES-CBC, a JSON body to at least 64 bytes with the
    spaces before its closing brace, as the reference implementation does.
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


def _miele_pad(body: bytes) -> bytes:
    """Padding of the peer messages: the /Subscriptions POST and push replies."""
    if not body:
        return body
    if body[:1] == b"{" and body[-1:] == b"}" and len(body) < 64:
        return body[:-1] + b" " * (64 - len(body)) + b"}"
    rem = len(body) % 16
    if rem == 0 and len(body) >= 64:
        return body
    needed = max(64 - len(body), 0) or (16 - rem)
    return body + b" " * needed


def _decrypt_body(raw: bytes, signature: bytes, group_key: bytes, resource: str) -> bytes:
    """Decrypt a response and drop its 0x20 padding.

    `decrypt_response` strips every trailing 0x20, which also eats the end
    of a binary DOP2 leaf whose last byte is 32. A DOP2 leaf declares its
    length (excluding the 2-byte length field), so it is cut there instead;
    JSON bodies, DOP2 error bodies included, keep the plain strip.
    """
    plain = _decrypt(raw, signature, group_key)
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


def json_object(raw: bytes, resource: str) -> dict[str, Any]:
    """A decrypted JSON body that must be an object; an empty body is {}."""
    try:
        text = raw.decode("utf-8").strip()
        data = json.loads(text) if text else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParseError(f"Failed to parse response: {exc}") from exc
    if not isinstance(data, dict):
        raise ParseError(f"{resource} is not a JSON object: {type(data).__name__}")
    return data


class MieleTransport:
    """Signed requests to one appliance address over its own aiohttp session.

    The session is opened on enter or on the first request and closed on exit.

    `clock_offset` is how far ahead of the local clock the Date of every
    signed request is set, so that an appliance whose clock runs ahead still
    accepts it. `clock_reading` is the last reading of the appliance's clock
    (seconds ahead), None when it could not be read. Neither is kept beyond
    this instance.
    """

    def __init__(self, host: str, group_id: bytes, group_key: bytes, timeout: float) -> None:
        self.host = host
        self.group_id = group_id
        self.group_key = group_key
        self.timeout = timeout
        self.clock_offset: float = 0
        self.clock_reading: float | None = None
        self._clock_read_at: float | None = None
        self._clock_lock = asyncio.Lock()
        self._refused_offset: float | None = None
        self._session: aiohttp.ClientSession | None = None

    @classmethod
    def from_hex(
        cls, host: str, group_id_hex: str, group_key_hex: str, *, timeout: float
    ) -> MieleTransport:
        return cls(host, bytes.fromhex(group_id_hex), bytes.fromhex(group_key_hex), timeout)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    async def __aenter__(self) -> MieleTransport:
        await self._get_session()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def request(
        self,
        method: str,
        resource: str,
        *,
        body: bytes | str | dict[str, Any] | None = None,
        allowed_status: tuple[int, ...] = (200,),
    ) -> tuple[int, bytes]:
        """One signed request; returns (status, decrypted body, or the raw
        body when the answer carries no signature).

        A refusal with HTTP 403 is retried once, signed with the appliance's
        own time, when its clock turns out to run ahead: an EK039W module
        refuses a Date too far behind its clock (#105).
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

        offset = self.clock_offset
        try:
            return await self._send(method, resource, raw_body, allowed_status, offset)
        except ResponseError as err:
            if err.status_code != 403:
                raise
            ahead = await self._clock_ahead_of(offset)
            if ahead is None:
                raise
        # The reading comes from an unsigned answer, so it is only trusted
        # once a request signed with it has been accepted.
        try:
            result = await self._send(method, resource, raw_body, allowed_status, ahead)
        except ResponseError as err:
            if err.status_code == 403:
                self._refused_offset = ahead
            raise
        if abs(ahead - self.clock_offset) >= CLOCK_DEVIATION_SECONDS:
            self.clock_offset = ahead
            _LOGGER.debug(
                "%s: clock is %.0f s ahead, signing with its time from now on", self.host, ahead
            )
        return result

    async def _clock_ahead_of(self, offset: float) -> float | None:
        """How far the appliance's clock is ahead when that explains a refusal
        of a request signed with `offset`; None when it does not."""
        ahead = await self._read_clock()
        if (
            ahead is None
            or not CLOCK_DEVIATION_SECONDS <= ahead <= MAX_CLOCK_OFFSET_SECONDS
            or abs(ahead - offset) < CLOCK_DEVIATION_SECONDS
            or (
                self._refused_offset is not None
                and abs(ahead - self._refused_offset) < CLOCK_DEVIATION_SECONDS
            )
        ):
            return None
        return ahead

    async def _read_clock(self) -> float | None:
        """Seconds the appliance's clock is ahead, from the Date header of an
        unsigned GET /; a reading is reused for a minute."""
        async with self._clock_lock:
            now = time.monotonic()
            if self._clock_read_at is None or now - self._clock_read_at >= _CLOCK_READING_SECONDS:
                self.clock_reading = await self._fetch_clock()
                self._clock_read_at = now
            return self.clock_reading

    async def _fetch_clock(self) -> float | None:
        session = await self._get_session()
        try:
            async with session.request("GET", f"http://{self.host}/", timeout=5) as resp:
                return seconds_ahead(resp.headers.get("Date"))
        except (aiohttp.ClientError, TimeoutError):
            return None

    async def _send(
        self,
        method: str,
        resource: str,
        raw_body: bytes,
        allowed_status: tuple[int, ...],
        offset: float,
    ) -> tuple[int, bytes]:
        if offset:
            date_str = format_datetime(
                dt.datetime.now(dt.UTC) + dt.timedelta(seconds=offset), usegmt=True
            )
        else:
            date_str = http_date()
        # Methods that carry a request body: PUT and POST. The official Miele cloud
        # uses POST with the same Content-Type + encrypted-body protocol as PUT
        # (verified via APK decompile of ISubscriptionApi).
        body_method = method in ("PUT", "POST")
        content_type_header = CONTENT_TYPE if body_method else ""

        if body_method and raw_body:
            signed_body = _pad_request_body(raw_body)
        else:
            signed_body = raw_body

        auth_header, iv = sign_request(
            method,
            self.host,
            resource,
            date_str,
            self.group_id,
            self.group_key,
            content_type=content_type_header,
            body=signed_body,
        )

        if body_method and signed_body:
            aes_key = self.group_key[: len(self.group_key) // 2]
            data_to_send: bytes | None = encrypt(signed_body, aes_key, iv)
        else:
            data_to_send = None

        headers = {
            "Accept": ACCEPT,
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
                try:
                    return status, _plain_body(raw, sig_header, self.group_key, resource)
                except (ValueError, IndexError) as exc:
                    raise ParseError(f"Could not decrypt the answer for {resource}") from exc
        except asyncio.TimeoutError as exc:
            raise NetworkTimeoutError(str(exc)) from exc
        except aiohttp.ClientError as exc:
            # Dropped keep-alive, reset or truncated body: every caller maps
            # NetworkConnectionError to a readable error and set_power falls back.
            raise NetworkConnectionError(str(exc)) from exc

    async def get_devices(self) -> dict[str, Any]:
        """The appliance's /Devices/ listing, keyed by fab number, as sent."""
        _, raw = await self.request("GET", "/Devices/")
        return json_object(raw, "/Devices/")
