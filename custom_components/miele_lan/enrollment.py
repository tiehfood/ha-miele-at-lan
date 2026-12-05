"""Per-device enrollment for SuperVision push.

For each cloud-paired appliance in the household, we:
  1. Resolve its LAN IP (mDNS-discovered or stored config).
  2. Verify the household key still works with a signed GET /Devices.
  3. PUT /Devices/{fab}/SuperVision/{ha_fab} {"Show": true, "Signal": true}
     — flips the firmware's dispatch flag for our peer entry.
  4. POST /Subscriptions/ x4 for /State/, /State/Light/, /State/Status/, /Ident/
     — registers our hostname-based Callback URLs.

Idempotent: re-running cleanly on HA restart just overwrites existing slots.
Designed to be called once per device at integration startup, plus on
re-enrollment events (config change, refresh-token rotation, …).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp
from asyncmiele.exceptions.network import (
    NetworkConnectionError,
    NetworkTimeoutError,
    ResponseError,
)

from .api import MieleLanClient
from .const import MIELE_SERVICE_TYPES
from .enrollment_report import FailedDevice

_LOGGER = logging.getLogger(__name__)

# Sub-resources we want the firmware to push to us. Order matters only for log
# clarity — registration order doesn't affect dispatch.
PUSH_RESOURCES: tuple[str, ...] = (
    "/State/",
    "/State/Light/",
    "/State/Status/",
    "/Ident/",
)


@dataclass(frozen=True)
class EnrolledDevice:
    """Result of an enrollment attempt — what worked, what didn't."""

    fab: str
    host_ip: str
    route: str  # asyncmiele's "route" is just the device's fab number here
    supervision_ok: bool        # PUT /SuperVision/{ha_fab} {Show,Signal} accepted
    subscriptions_ok: list[str]  # resources for which /Subscriptions/ returned 2xx
    enrolled_at: float           # epoch seconds when enrollment completed


@dataclass(frozen=True)
class EnrollmentResult:
    """Outcome of enroll_all() — what worked, what didn't, and why."""

    enrolled: list[EnrolledDevice]
    failed: list[FailedDevice]


def _miele_pad(body: bytes) -> bytes:
    if not body:
        return body
    if body[:1] == b"{" and body[-1:] == b"}" and len(body) < 64:
        return body[:-1] + b" " * (64 - len(body)) + b"}"
    rem = len(body) % 16
    if rem == 0 and len(body) >= 64:
        return body
    needed = max(64 - len(body), 0) or (16 - rem)
    return body + b" " * needed


async def _signed_subscription_post(
    session: aiohttp.ClientSession,
    *,
    host_ip: str,
    full_resource: str,
    callback_url: str,
    group_id_hex: str,
    group_key_hex: str,
) -> tuple[int, str]:
    """POST /Subscriptions to a peer — MieleH256-signed, padded body."""
    from asyncmiele.utils import crypto as _crypto  # type: ignore

    gid = bytes.fromhex(group_id_hex)
    gk = bytes.fromhex(group_key_hex)
    body = (
        "{\n"
        f'\t"Resource": "{full_resource}",\n'
        f'\t"Callback":"{callback_url}"\n'
        "}"
    ).encode("utf-8")
    padded = _miele_pad(body)
    date = dt.datetime.now(dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    auth, iv = _crypto.build_auth_header(
        method="POST",
        host=host_ip,
        resource="/Subscriptions",
        date=date,
        group_id=gid,
        group_key=gk,
        content_type_header="application/vnd.miele.v1+json; charset=utf-8",
        body=padded,
    )
    encrypted = _crypto.encrypt_payload(padded, gk[:32], iv)
    headers = {
        "Accept": "application/vnd.miele.v1+json",
        "Date": date,
        "Authorization": auth,
        "Host": host_ip,
        "Content-Type": "application/vnd.miele.v1+json; charset=utf-8",
    }
    async with session.post(
        f"http://{host_ip}/Subscriptions",
        headers=headers,
        data=encrypted,
        timeout=aiohttp.ClientTimeout(total=10),
    ) as r:
        return r.status, r.headers.get("Location", "")


def is_transient_failure(err: BaseException) -> bool:
    """Whether a failed request says nothing about the appliance's setup.

    True when it did not answer, or answered that it was busy: a 5xx, such
    as the 503 two appliances gave to a reload that came right after the
    previous one. A wrong key or a household mismatch answers differently.
    """
    if isinstance(
        err,
        (NetworkTimeoutError, NetworkConnectionError, TimeoutError, aiohttp.ClientConnectionError),
    ):
        return True
    status = getattr(err, "status_code", None) if isinstance(err, ResponseError) else None
    return isinstance(status, int) and status >= 500


# From this deviation on, a clock is named as the likely cause of a refused
# signed request. An appliance that keeps time is within a few seconds.
CLOCK_DEVIATION_SECONDS = 120


async def appliance_clock_offset(
    session: aiohttp.ClientSession, host_ip: str
) -> float | None:
    """Seconds the appliance's clock is ahead of Home Assistant's, from the
    Date header it puts on any answer. None when that cannot be read."""
    try:
        async with session.get(
            f"http://{host_ip}/", timeout=aiohttp.ClientTimeout(total=5)
        ) as r:
            date = r.headers.get("Date")
    except (aiohttp.ClientError, TimeoutError):
        return None
    try:
        theirs = parsedate_to_datetime(date)
    except (TypeError, ValueError):
        return None
    if theirs.tzinfo is None:
        theirs = theirs.replace(tzinfo=dt.UTC)
    return (theirs - dt.datetime.now(dt.UTC)).total_seconds()


def _span(seconds: float) -> str:
    seconds = abs(seconds)
    if seconds < 2 * 3600:
        return f"{round(seconds / 60)} minutes"
    if seconds < 2 * 86400:
        return f"{round(seconds / 3600)} hours"
    return f"{round(seconds / 86400)} days"


def clock_deviation_reason(offset: float) -> str:
    """The failure reason for a signed request refused with HTTP 403 while
    the appliance's clock is off. The request carries the time it was
    signed at, and three appliances refused it this way until a power
    cycle had set their clock again (#105)."""
    return (
        f"its clock is {_span(offset)} {'ahead of' if offset > 0 else 'behind'} "
        "Home Assistant's, which is the likely reason it refused the signed "
        "request (HTTP 403). Switch the appliance off at the mains for a "
        "minute and give it a few minutes to set its clock"
    )


async def enroll_device(
    *,
    fab: str,
    host_ip: str,
    group_id_hex: str,
    group_key_hex: str,
    ha_fab: str,
    ha_hostname: str,
    ha_port: int,
    session: aiohttp.ClientSession,
    push: bool = True,
) -> EnrolledDevice | FailedDevice:
    """Run the full enrollment dance against one appliance.

    Returns a FailedDevice on any failure; logs the reason at WARNING level.
    Successful enrollment is logged at INFO. With `push` off only the key
    is verified: nothing is registered on the appliance and it is polled.
    """
    sv_ok = False
    # 1. Verify the household key works with a signed read.
    try:
        async with MieleLanClient.from_hex(
            host_ip, group_id_hex, group_key_hex, fab, timeout=8.0
        ) as client:
            try:
                devices = await client.get_devices()
            except Exception as err:
                if getattr(err, "status_code", None) == 403:
                    offset = await appliance_clock_offset(session, host_ip)
                    if offset is not None and abs(offset) >= CLOCK_DEVIATION_SECONDS:
                        reason = clock_deviation_reason(offset)
                        _LOGGER.warning("[%s @ %s] signed verify failed: %s", fab, host_ip, reason)
                        return FailedDevice(fab=fab, reason=reason)
                _LOGGER.warning(
                    "[%s @ %s] signed verify failed — key wrong, device offline, "
                    "or not cloud-paired: %s",
                    fab, host_ip, err,
                )
                return FailedDevice(
                    fab=fab,
                    reason=(
                        "signed verify failed — wrong key, appliance offline, "
                        "or not paired into this household"
                    ),
                    transient=is_transient_failure(err),
                )
            if fab not in devices:
                _LOGGER.warning(
                    "[%s @ %s] device responded but fab not in /Devices listing (got %s)",
                    fab, host_ip, list(devices),
                )
                return FailedDevice(
                    fab=fab,
                    reason="appliance answered but does not list this fab number",
                )

            if not push:
                _LOGGER.info(
                    "[%s @ %s] enrolled (polling only, push updates are switched off)",
                    fab, host_ip,
                )
                return EnrolledDevice(
                    fab=fab,
                    host_ip=host_ip,
                    route=fab,
                    supervision_ok=False,
                    subscriptions_ok=[],
                    enrolled_at=time.time(),
                )

            # 2. SuperVision peer entry — Show=true, Signal=true.
            sv_body = json.dumps({"Show": True, "Signal": True}).encode("utf-8")
            try:
                status, raw = await client.raw._request_bytes(
                    "PUT",
                    f"/Devices/{fab}/SuperVision/{ha_fab}",
                    body=sv_body,
                    allowed_status=(200, 201, 202, 204, 400, 404),
                )
                if 200 <= status < 300:
                    sv_ok = True
                    _LOGGER.info(
                        "[%s] SuperVision Show=true Signal=true accepted (%d)",
                        fab, status,
                    )
                elif status == 404:
                    _LOGGER.info(
                        "[%s] no /SuperVision endpoint (basic device) — falling back to /Subscriptions only",
                        fab,
                    )
                else:
                    _LOGGER.warning(
                        "[%s] SuperVision PUT returned %d — %s",
                        fab, status, raw[:200],
                    )
            except Exception as err:
                _LOGGER.warning("[%s] SuperVision PUT raised: %s", fab, err)
    except Exception as err:
        _LOGGER.warning("[%s @ %s] enrollment dance failed: %s", fab, host_ip, err)
        return FailedDevice(
            fab=fab, reason=f"enrollment failed: {err}", transient=is_transient_failure(err)
        )

    # 3. Subscriptions — POST /Subscriptions to register our callback URLs.
    ok_resources: list[str] = []
    for res in PUSH_RESOURCES:
        full_resource = f"/Devices/{fab}{res}"
        callback = (
            f"http://{ha_hostname}:{ha_port}"
            f"/Devices/{ha_fab}/SuperVision/{fab}{res}"
        )
        try:
            status, location = await _signed_subscription_post(
                session,
                host_ip=host_ip,
                full_resource=full_resource,
                callback_url=callback,
                group_id_hex=group_id_hex,
                group_key_hex=group_key_hex,
            )
        except Exception as err:
            _LOGGER.warning("[%s] subscription POST for %s failed: %s", fab, res, err)
            continue
        if 200 <= status < 300:
            ok_resources.append(res)
            _LOGGER.debug(
                "[%s] /Subscriptions for %s → %d (slot=%s)",
                fab, res, status, location,
            )
        else:
            _LOGGER.warning("[%s] /Subscriptions for %s → %d", fab, res, status)

    if sv_ok and ok_resources:
        _LOGGER.info("[%s @ %s] enrolled (push-capable) — routes: %s",
                     fab, host_ip, ", ".join(ok_resources))
    elif ok_resources:
        _LOGGER.info("[%s @ %s] enrolled (subs only — may polling-fallback)", fab, host_ip)
    elif sv_ok:
        _LOGGER.info("[%s @ %s] enrolled (sv only, no subs)", fab, host_ip)
    else:
        _LOGGER.warning("[%s @ %s] enrolled with no push channels — polling only", fab, host_ip)
    # Always return — coordinator falls back to polling. Returning None would
    # hide the device from HA, which is worse than push-less.
    return EnrolledDevice(
        fab=fab,
        host_ip=host_ip,
        route=fab,
        supervision_ok=sv_ok,
        subscriptions_ok=ok_resources,
        enrolled_at=time.time(),
    )


async def _list_subscription_slots(client: Any) -> list[int] | None:
    """Slot numbers from one signed `GET /Subscriptions/`, or None if the
    appliance answers it with something other than a JSON object.

    A timeout or refused connection is raised instead: an appliance that does
    not answer this request will not answer one per slot number either, and
    scanning it cost up to 16 timeouts in a row.

    Seen on WWV980, TWV680WP and PG8133 firmware: the body maps each live slot
    number to its entry, e.g. `{"1": {...}, "2": {...}}`, or `{}` when empty.
    """
    try:
        status, body = await client.raw._request_bytes(
            "GET", "/Subscriptions/", allowed_status=(200,),
        )
        listing = json.loads(body.decode("utf-8", errors="replace").strip() or "{}")
    except (NetworkTimeoutError, NetworkConnectionError):
        raise
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("GET /Subscriptions/ listing failed, scanning slots: %s", err)
        return None
    if status != 200 or not isinstance(listing, dict):
        return None
    return sorted(int(k) for k in listing if str(k).isdigit())


async def cleanup_stale_subscriptions(
    *,
    host_ip: str,
    fab: str,
    group_id_hex: str,
    group_key_hex: str,
    our_ha_fab: str,
    remove_ours: bool = False,
    only_ours: bool = False,
) -> int:
    """Walk an appliance's `/Subscriptions/` and delete orphan HA-listener slots.

    With `remove_ours` (push updates switched off) our own slots go too, and
    our SuperVision entry is withdrawn first, so the appliance has nothing
    left to send us.

    With `only_ours` (the entry is being removed) our SuperVision entry is
    withdrawn and only the slots whose entry names our HA fab are deleted;
    other installs' slots are left to their own setup sweep. A refused
    withdrawal does not stop the slot deletion.

    A slot is "stale" when:
      - Callback is an `http://Miele-…local.:18082/Devices/000999XXXXXX/…` URL, and
      - the fab in that URL is a HA-listener fab (starts with `000999`) that is
        NOT our own (`our_ha_fab`).

    Always preserves:
      - `Callback="Cloud"` (firmware-installed cloud-tier subscription)
      - peer appliance callbacks (Miele-…:80 / non-`000999` fabs)
      - OUR own callbacks (so reload doesn't break our push)

    Returns the number of slots deleted. Best-effort; failures are logged
    but don't abort.
    """
    deleted = 0
    try:
        client = MieleLanClient.from_hex(host_ip, group_id_hex, group_key_hex, fab,
                                          timeout=6.0)
        async with client as c:
            if remove_ours or only_ours:
                try:
                    await c.raw._request_bytes(
                        "PUT", f"/Devices/{fab}/SuperVision/{our_ha_fab}",
                        body=json.dumps({"Show": False, "Signal": False}).encode(),
                        allowed_status=(200, 201, 202, 204, 400, 404),
                    )
                except Exception as err:
                    if not only_ours or isinstance(
                        err, (NetworkTimeoutError, NetworkConnectionError)
                    ):
                        raise
                    _LOGGER.debug("[%s] SuperVision withdrawal refused: %s", fab, err)
            listed = await _list_subscription_slots(c)
            # `GET /Subscriptions/` names every live slot in one request. Only
            # if an appliance does not answer it, fall back to probing slot
            # numbers: they are monotonic and never reused, so scan a wide
            # range (live observation: typical max ≤ 32) and stop after many
            # consecutive 404s to bound the scan.
            misses = 0
            slots = ours = 0
            for n in listed if listed is not None else range(1, 64):
                try:
                    st, body = await c.raw._request_bytes(
                        "GET", f"/Subscriptions/{n}/",
                        allowed_status=(200, 404),
                    )
                except Exception:
                    misses += 1
                    if misses >= 16:
                        break
                    continue
                if st != 200:
                    misses += 1
                    if misses >= 16:
                        break
                    continue
                misses = 0
                slots += 1
                txt = body.decode("utf-8", errors="replace")
                # HA-listener-fab regex: contains "Devices/000999XXXXXX/" but
                # not Devices/{our_ha_fab}/
                import re
                ha_fabs = set(re.findall(r"Devices/(000999\d{6})/", txt))
                ours += our_ha_fab in ha_fabs
                if only_ours:
                    stale = our_ha_fab in txt
                elif remove_ours:
                    stale = bool(ha_fabs)
                else:
                    stale = any(f != our_ha_fab for f in ha_fabs)
                if not stale:
                    continue
                try:
                    await c.raw._request_bytes(
                        "DELETE", f"/Subscriptions/{n}/",
                        allowed_status=(200, 204, 404),
                    )
                    deleted += 1
                    _LOGGER.info(
                        "[%s] deleted stale subscription slot %d (HA fab %s)",
                        fab, n, ",".join(ha_fabs),
                    )
                except Exception as err:
                    _LOGGER.debug(
                        "[%s] couldn't delete stale slot %d: %s", fab, n, err,
                    )
            _LOGGER.debug(
                "[%s] subscription slots found %s: %d, %d with our "
                "callback, %d deleted",
                fab, "on entry removal" if only_ours else "after setup",
                slots, ours, deleted,
            )
    except (NetworkTimeoutError, NetworkConnectionError) as err:
        # The sweep runs in the background and is retried on the next setup;
        # an appliance that does not answer right now is not worth a warning.
        _LOGGER.debug(
            "[%s @ %s] stale-subscription cleanup skipped, appliance did not "
            "answer: %s", fab, host_ip, type(err).__name__,
        )
    except Exception as err:
        _LOGGER.warning(
            "[%s @ %s] stale-subscription cleanup failed: %s: %s",
            fab, host_ip, type(err).__name__, err,
        )
    return deleted


async def enroll_all(
    devices: list[dict[str, str]],
    *,
    group_id_hex: str,
    group_key_hex: str,
    ha_fab: str,
    ha_hostname: str,
    ha_port: int,
    resolver: "DeviceIpResolver",
    session: aiohttp.ClientSession,
    push: bool = True,
) -> EnrollmentResult:
    """Enroll every cloud-listed device that we can reach on the LAN.

    Devices we can't resolve (offline, mDNS slow, different VLAN) are skipped
    with a WARNING; enrollment can be retried later when they come online.
    """
    async def _enroll_one(fab: str) -> EnrolledDevice | FailedDevice:
        host_ip = await resolver.resolve(fab)
        if not host_ip:
            _LOGGER.warning("could not resolve LAN IP for %s", fab)
            return FailedDevice(
                fab=fab,
                reason="no LAN IP found (mDNS did not answer and no static IP is configured)",
                transient=True,
            )
        return await enroll_device(
            fab=fab,
            host_ip=host_ip,
            group_id_hex=group_id_hex,
            group_key_hex=group_key_hex,
            ha_fab=ha_fab,
            ha_hostname=ha_hostname,
            ha_port=ha_port,
            session=session,
            push=push,
        )

    fabs: list[str] = []
    for d in devices:
        fab = d.get("fabNr") or d.get("fab")
        if not fab:
            _LOGGER.warning(
                "enrollment worklist entry has no fab number, skipping: %s", d
            )
            continue
        fabs.append(fab)

    # Each appliance is independent, and one in standby can take the full
    # signed-request timeout to answer, so enrolling them one after another
    # made setup as slow as the sum of every appliance's wait.
    results = await asyncio.gather(*(_enroll_one(fab) for fab in fabs))
    enrolled = [r for r in results if isinstance(r, EnrolledDevice)]
    failed = [r for r in results if isinstance(r, FailedDevice)]
    return EnrollmentResult(enrolled=enrolled, failed=failed)


def _decode_txt_group(info: Any) -> str:
    """Decode the `group=` TXT value from a resolved zeroconf ServiceInfo.

    Miele's TXT record values arrive as bytes or str depending on the
    zeroconf library version — this is the one decode dance, shared by
    every mDNS helper in this module that needs `group=`.
    """
    props = {
        (k.decode("ascii", errors="ignore") if isinstance(k, bytes) else k):
        (v.decode("utf-8", errors="ignore") if isinstance(v, bytes) else v)
        for k, v in (info.properties or {}).items()
    }
    return (props.get("group") or "").upper()


class DeviceIpResolver:
    """Resolve a fab number to a LAN IP.

    Tries (in order): explicit cache → static config map (which setup fills
    from the mDNS discovery browse).

    There is no per-fab mDNS lookup: a real appliance's hostname is derived
    from its Wi-Fi MAC (`Miele-<EUI-64>.local.`), which the fab number does
    not encode, so guessing it from the fab never matched and cost a 4 s
    browse per unresolved appliance.
    """

    def __init__(
        self,
        *,
        static: dict[str, str] | None = None,
    ) -> None:
        self._static = static or {}
        self._cache: dict[str, str] = {}

    def remember(self, fab: str, ip: str) -> None:
        self._cache[fab] = ip

    async def resolve(self, fab: str) -> str | None:
        if fab in self._cache:
            return self._cache[fab]
        if fab in self._static:
            self._cache[fab] = self._static[fab]
            return self._static[fab]
        return None


async def mdns_household_ids(
    *,
    timeout: float = 4.0,
    zeroconf: Any | None = None,
) -> set[str]:
    """Group IDs advertised by Miele services (`MIELE_SERVICE_TYPES`) on this LAN.

    The `group=` TXT record needs no credentials to read, unlike
    `mdns_discover_household()` which signs a GET /Devices and therefore needs
    the GroupKey already. That makes this usable *before* setup has a key, to
    tell which household the appliances in front of us actually belong to —
    the cloud can list several, and only the LAN knows which one is live.
    """
    try:
        from zeroconf import IPVersion, ServiceStateChange
        from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf
    except ImportError:
        _LOGGER.warning("zeroconf not installed — cannot discover Miele appliances")
        return set()

    groups: set[str] = set()
    owns_zc = zeroconf is None
    zc = zeroconf if zeroconf is not None else AsyncZeroconf(ip_version=IPVersion.V4Only)
    pending: list[asyncio.Task] = []

    async def _resolve(service_type: str, name: str) -> None:
        info = await zc.async_get_service_info(service_type, name, timeout=2000)
        if info is None:
            return
        group = _decode_txt_group(info)
        if group:
            groups.add(group)

    def _on_state(zeroconf, service_type, name, state_change):  # type: ignore[no-untyped-def]
        if state_change is ServiceStateChange.Added:
            pending.append(asyncio.create_task(_resolve(service_type, name)))

    browser = AsyncServiceBrowser(
        zc.zeroconf, list(MIELE_SERVICE_TYPES), handlers=[_on_state]
    )
    try:
        await asyncio.sleep(timeout)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    finally:
        await browser.async_cancel()
        if owns_zc:
            await zc.async_close()

    _LOGGER.debug("mDNS sees Miele household(s) on this LAN: %s", sorted(groups) or "none")
    return groups


async def mdns_discover_household(
    group_id_hex: str,
    group_key_hex: str,
    *,
    timeout: float = 4.0,
    zeroconf: Any | None = None,
    exclude_ha_fab: str | None = None,
    exclude_ip: str | None = None,
    exclude_ip_is_configured: bool = False,
) -> list[dict[str, Any]]:
    """Browse the LAN for Miele services (`MIELE_SERVICE_TYPES`) whose `group=`
    TXT matches `group_id_hex`, then signed-GET `/Devices` on each to learn
    the device's fab number(s). Returns one dict per discovered fab:

        {"fabNr": "...", "deviceType": <int>, "deviceName": "",
         "host": "<ip>", "hostname": "Miele-<eui64>.local."}

    Real Miele appliances advertise as `Miele <model>.<service type>`
    (no fab in the service name), so we cannot extract fab from mDNS alone.
    The signed GET /Devices is the canonical source.

    `exclude_ip_is_configured` tells the `exclude_ip` hit-skip whether that
    address came from the user-set advertise-address option rather than
    auto-detection, so a typo'd appliance IP surfaces at WARNING instead of
    vanishing behind a DEBUG line that claims it was "our own IP".
    """
    try:
        from zeroconf import IPVersion, ServiceStateChange
        from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf
    except ImportError:
        _LOGGER.warning("zeroconf not installed — cannot discover Miele appliances")
        return []

    from .push_listener import DEFAULT_DEVICE_TYPE

    want_group = group_id_hex.upper()
    hits: dict[str, dict[str, Any]] = {}  # key = ip; value = mDNS hit
    owns_zc = zeroconf is None
    zc = zeroconf if zeroconf is not None else AsyncZeroconf(ip_version=IPVersion.V4Only)
    seen_lock = asyncio.Lock()
    pending: list[asyncio.Task] = []

    async def _resolve(service_type: str, name: str) -> None:
        info = await zc.async_get_service_info(service_type, name, timeout=2000)
        if info is None:
            return
        props = {
            (k.decode("ascii", errors="ignore") if isinstance(k, bytes) else k):
            (v.decode("utf-8", errors="ignore") if isinstance(v, bytes) else v)
            for k, v in (info.properties or {}).items()
        }
        group = (props.get("group") or "").upper()
        if group != want_group:
            return
        addrs = info.parsed_addresses()
        ip = addrs[0] if addrs else ""
        if not ip:
            return
        if exclude_ip and ip == exclude_ip:
            if exclude_ip_is_configured:
                _LOGGER.warning(
                    "ignoring mDNS hit at %s — it matches the configured "
                    "advertise_address option; if this is an appliance rather "
                    "than Home Assistant, that option is wrong", ip,
                )
            else:
                _LOGGER.debug("ignoring self-advertised mDNS hit at our own IP %s", ip)
            return
        # Skip our own listener: instance name contains "HomeAssistant <ha_fab>"
        # or the synthetic fab.
        if exclude_ha_fab and exclude_ha_fab in name:
            _LOGGER.debug("ignoring self-advertised mDNS hit (ha_fab=%s)", exclude_ha_fab)
            return
        devicetype = (
            int(props["devicetype"]) if (props.get("devicetype") or "").isdigit() else 0
        )
        if devicetype == DEFAULT_DEVICE_TYPE:
            _LOGGER.debug(
                "ignoring mDNS hit at %s advertising DEFAULT_DEVICE_TYPE — a Home "
                "Assistant push listener, not an appliance", ip,
            )
            return
        async with seen_lock:
            if ip in hits:
                return
            hits[ip] = {
                "ip": ip,
                "hostname": (info.server or "").rstrip("."),
                "devicetype": devicetype,
            }

    def _on_state(zeroconf, service_type, name, state_change):  # type: ignore[no-untyped-def]
        if state_change is ServiceStateChange.Added:
            pending.append(asyncio.create_task(_resolve(service_type, name)))

    browser = AsyncServiceBrowser(
        zc.zeroconf, list(MIELE_SERVICE_TYPES), handlers=[_on_state]
    )
    try:
        await asyncio.sleep(timeout)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    finally:
        await browser.async_cancel()
        if owns_zc:
            await zc.async_close()

    if not hits:
        _LOGGER.warning(
            "mDNS browse found no Miele services (%s) matching "
            "group=%s — HA on the same LAN as the appliances?",
            ", ".join(MIELE_SERVICE_TYPES), want_group,
        )
        return []

    _LOGGER.info(
        "mDNS found %d Miele service(s) matching household %s — probing for fabs",
        len(hits), want_group,
    )

    # Signed GET /Devices on each hit to learn the actual fab number(s), all at
    # once: signed_get_fabs() retries once with a 15s timeout, and awaiting
    # the hits one after another would add up to 30s per unreachable appliance
    # on top of every other hit's probe.
    hit_list = list(hits.values())
    fabs_per_hit = await asyncio.gather(
        *(
            signed_get_fabs(
                ip=hit["ip"], group_id_hex=group_id_hex, group_key_hex=group_key_hex
            )
            for hit in hit_list
        )
    )

    results: list[dict[str, Any]] = []
    for hit, fabs in zip(hit_list, fabs_per_hit):
        if not fabs:
            _LOGGER.warning(
                "[%s] discovered via mDNS but signed GET /Devices returned no fabs "
                "— wrong household key or device offline?", hit["ip"],
            )
            continue
        for fab in fabs:
            results.append({
                "fabNr": fab,
                "deviceType": hit["devicetype"],
                "deviceName": "",
                "host": hit["ip"],
                "hostname": hit["hostname"],
            })
            _LOGGER.info("[%s] fab %s confirmed", hit["ip"], fab)
    return results


async def signed_get_fabs(
    *,
    ip: str,
    group_id_hex: str,
    group_key_hex: str,
    failure_level: int = logging.WARNING,
) -> list[str]:
    """Signed GET /Devices to learn the fab number(s) at this IP.

    An appliance in standby can take longer than a few seconds to answer the
    first request (it has to wake its network module), so a single short
    attempt reports "no devices" for a household whose key is fine. Try twice
    with a generous timeout and keep the reason of the last failure visible.

    `failure_level` is the level that failure is logged at. Setup wants a
    warning; the recovery watcher's repeated checks of an appliance that is
    switched off pass DEBUG, since failing there is the expected outcome.
    """
    err: Exception | None = None
    for _attempt in range(2):
        try:
            async with MieleLanClient.from_hex(
                ip, group_id_hex, group_key_hex, "_probe_", timeout=15.0,
            ) as client:
                devices = await client.get_devices()
                return [k for k in devices.keys() if k]
        except Exception as exc:  # noqa: BLE001
            err = exc
    _LOGGER.log(
        failure_level,
        "[%s] signed GET /Devices failed: %s: %s",
        ip, type(err).__name__, err,
    )
    return []


__all__ = [
    "EnrolledDevice",
    "EnrollmentResult",
    "FailedDevice",
    "DeviceIpResolver",
    "enroll_device",
    "enroll_all",
    "mdns_discover_household",
    "signed_get_fabs",
    "PUSH_RESOURCES",
]
