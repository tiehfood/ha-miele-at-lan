"""Setup must not wait for appliances one after another.

An appliance in standby can take the full signed-request timeout to answer.
Enrolling (and later cleaning up) appliances sequentially made setup as slow
as the sum of those waits; these tests pin the concurrent behaviour.
"""

import asyncio
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from custom_components.miele_lan import enrollment as enrollment_mod  # noqa: E402
from custom_components.miele_lan.enrollment import (  # noqa: E402
    DeviceIpResolver,
    EnrolledDevice,
    FailedDevice,
    enroll_all,
)

# Generous: only reached when enrolment runs one appliance at a time, in
# which case the barrier below never fills and the test fails instead of
# hanging.
NOT_CONCURRENT = 5.0


def _run_enroll_all(monkeypatch, devices, static, *, barrier=None):
    async def _slow_enroll_device(*, fab, host_ip, **_kwargs):
        if barrier is not None:
            # Every resolvable appliance must be in flight at once to pass.
            await asyncio.wait_for(barrier.wait(), NOT_CONCURRENT)
        return EnrolledDevice(
            fab=fab, host_ip=host_ip, route=fab, supervision_ok=False,
            subscriptions_ok=["/State/"], enrolled_at=0.0,
        )

    monkeypatch.setattr(enrollment_mod, "enroll_device", _slow_enroll_device)

    start = time.monotonic()
    result = asyncio.run(enroll_all(
        devices,
        group_id_hex="00" * 8,
        group_key_hex="00" * 64,
        ha_fab="000999000001",
        ha_hostname="ha.local.",
        ha_port=18082,
        resolver=DeviceIpResolver(static=static),
        session=None,  # type: ignore[arg-type]
    ))
    return result, time.monotonic() - start


def test_enroll_all_waits_for_the_slowest_appliance_not_the_sum(monkeypatch) -> None:
    devices = [{"fabNr": f"00000000000{i}"} for i in range(1, 5)]
    static = {d["fabNr"]: f"203.0.113.{i}" for i, d in enumerate(devices, start=1)}

    # Proves the overlap without timing it: no appliance finishes until all
    # four have started.
    barrier = asyncio.Barrier(len(devices))

    result, _ = _run_enroll_all(monkeypatch, devices, static, barrier=barrier)

    assert [e.fab for e in result.enrolled] == [d["fabNr"] for d in devices]


def test_enroll_all_keeps_unresolvable_appliances_as_failures(monkeypatch) -> None:
    devices = [{"fabNr": "000000000001"}, {"fabNr": "000000000002"}]

    result, _ = _run_enroll_all(monkeypatch, devices, {"000000000001": "203.0.113.1"})

    assert [e.fab for e in result.enrolled] == ["000000000001"]
    assert [f.fab for f in result.failed] == ["000000000002"]
    assert isinstance(result.failed[0], FailedDevice)


def test_resolver_answers_unknown_fab_without_an_mdns_browse() -> None:
    """A fab number does not encode the appliance's MAC-based hostname, so a
    per-fab mDNS lookup cannot succeed; it used to cost a 4 s browse anyway."""
    resolver = DeviceIpResolver(static={"000000000001": "203.0.113.1"})

    async def _resolve():
        start = time.monotonic()
        known = await resolver.resolve("000000000001")
        unknown = await resolver.resolve("000000000002")
        return known, unknown, time.monotonic() - start

    known, unknown, elapsed = asyncio.run(_resolve())

    assert known == "203.0.113.1"
    assert unknown is None
    # The browse it replaces took 4 s; anything well under that is fine and
    # leaves room for a busy runner.
    assert elapsed < 1.0


class _FakeRaw:
    def __init__(self, listing: bytes | None, live: dict[int, str]) -> None:
        self._listing = listing
        self._live = live
        self.requests: list[tuple[str, str]] = []

    async def _request_bytes(self, method, resource, allowed_status=(200,), body=None):
        self.requests.append((method, resource))
        if resource == "/Subscriptions/":
            if self._listing is None:
                raise RuntimeError("no listing on this firmware")
            return 200, self._listing
        if "/SuperVision/" in resource:
            return 200, b""
        n = int(resource.strip("/").split("/")[-1])
        if method == "GET":
            return (200, self._live[n].encode()) if n in self._live else (404, b"")
        self._live.pop(n, None)
        return 204, b""


class _FakeClient:
    def __init__(self, raw: _FakeRaw) -> None:
        self.raw = raw

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None


def _cleanup(monkeypatch, listing, live, **kwargs):
    raw = _FakeRaw(listing, live)
    monkeypatch.setattr(
        enrollment_mod.MieleLanClient, "from_hex",
        classmethod(lambda cls, *a, **k: _FakeClient(raw)),
    )
    deleted = asyncio.run(enrollment_mod.cleanup_stale_subscriptions(
        host_ip="203.0.113.1", fab="000000000001",
        group_id_hex="00" * 8, group_key_hex="00" * 64, our_ha_fab="000999000001",
        **kwargs,
    ))
    return deleted, raw


OURS = '{"Callback":"http://Miele-x.local.:18082/Devices/000999000001/SuperVision/1/State/"}'
STALE = '{"Callback":"http://Miele-y.local.:18082/Devices/000999000002/SuperVision/1/State/"}'


def test_cleanup_with_push_off_withdraws_everything_of_ours(monkeypatch) -> None:
    listing = b'{\n\t"1":{"href":"1/"},\n\t"7":{"href":"7/"},\n\t"9":{"href":"9/"}\n}  '
    cloud = '{"Callback":"Cloud"}'
    live = {1: OURS, 7: STALE, 9: cloud}
    deleted, raw = _cleanup(monkeypatch, listing, live, remove_ours=True)

    assert deleted == 2
    assert live == {9: cloud}
    assert raw.requests[0] == ("PUT", "/Devices/000000000001/SuperVision/000999000001")


def test_cleanup_reads_only_the_listed_slots(monkeypatch) -> None:
    listing = b'{\n\t"1":{"href":"1/"},\n\t"7":{"href":"7/"}\n}  '
    deleted, raw = _cleanup(monkeypatch, listing, {1: OURS, 7: STALE})

    assert deleted == 1
    assert raw.requests == [
        ("GET", "/Subscriptions/"),
        ("GET", "/Subscriptions/1/"),
        ("GET", "/Subscriptions/7/"),
        ("DELETE", "/Subscriptions/7/"),
    ]


def test_cleanup_logs_the_slot_count(monkeypatch, caplog) -> None:
    listing = b'{"1":{"href":"1/"},"2":{"href":"2/"},"7":{"href":"7/"}}'
    caplog.set_level(logging.DEBUG, logger=enrollment_mod.__name__)
    _cleanup(monkeypatch, listing, {1: OURS, 2: OURS, 7: STALE})

    assert (
        "[000000000001] subscription slots found after setup: 3, 2 with our "
        "callback, 1 deleted"
    ) in caplog.text


def test_cleanup_scans_slot_numbers_when_the_listing_fails(monkeypatch) -> None:
    deleted, raw = _cleanup(monkeypatch, None, {1: OURS, 7: STALE})

    assert deleted == 1
    gets = [r for m, r in raw.requests if m == "GET" and r != "/Subscriptions/"]
    assert len(gets) == 7 + 16  # up to the last live slot, then 16 misses


def test_cleanup_does_not_scan_an_appliance_that_does_not_answer(monkeypatch) -> None:
    from asyncmiele.exceptions.network import NetworkTimeoutError

    class _SilentRaw(_FakeRaw):
        async def _request_bytes(self, method, resource, allowed_status=(200,), body=None):
            self.requests.append((method, resource))
            raise NetworkTimeoutError("")

    raw = _SilentRaw(None, {})
    monkeypatch.setattr(
        enrollment_mod.MieleLanClient, "from_hex",
        classmethod(lambda cls, *a, **k: _FakeClient(raw)),
    )
    deleted = asyncio.run(enrollment_mod.cleanup_stale_subscriptions(
        host_ip="203.0.113.1", fab="000000000001",
        group_id_hex="00" * 8, group_key_hex="00" * 64, our_ha_fab="000999000001",
    ))

    assert deleted == 0
    assert raw.requests == [("GET", "/Subscriptions/")]
