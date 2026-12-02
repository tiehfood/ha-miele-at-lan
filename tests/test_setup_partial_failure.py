"""One appliance failing its first refresh must not take the others down.

Seen with a flaky dryer: it was enrolled, then answered `GET /State` with
404 during the first refresh. That raised out of `_setup_cloud`, the whole
entry became "not ready", and every appliance stayed unavailable until Home
Assistant's retry, which the dryer could fail again.
"""

import asyncio
import sys
from pathlib import Path
from types import MappingProxyType

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import custom_components.miele_lan as miele_lan  # noqa: E402
from custom_components.miele_lan.enrollment import (  # noqa: E402
    EnrolledDevice,
    EnrollmentResult,
)
from homeassistant.exceptions import ConfigEntryNotReady  # noqa: E402

GOOD = "000100000001"
FLAKY = "000100000002"


def _enrolled(fab: str, ip: str) -> EnrolledDevice:
    return EnrolledDevice(
        fab=fab, host_ip=ip, route=fab, supervision_ok=False,
        subscriptions_ok=["/State/"], enrolled_at=0.0,
    )


class _Listener:
    hostname = "Miele-fake.local."

    def __init__(self, **kwargs) -> None:
        pass

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


class _Client:
    closed: list[str] = []

    def __init__(self, host: str) -> None:
        self.host = host

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        _Client.closed.append(self.host)


class _Coordinator:
    def __init__(self, hass, entry, client, *, fab, enrollment) -> None:
        self.fab = fab

    async def async_config_entry_first_refresh(self) -> None:
        if self.fab == FLAKY:
            raise ConfigEntryNotReady("ResponseError: HTTP error 404: API error for /State")

    async def async_ensure_ident_ready(self) -> None:
        return None


class _Watcher:
    created: list[set[str]] = []

    def __init__(self, *, missing_fabs, enrolled_ips, **kwargs) -> None:
        _Watcher.created.append(set(missing_fabs))
        self.enrolled_ips = enrolled_ips

    async def async_start(self) -> None:
        return None


class _ConfigEntries:
    def __init__(self, entries=()) -> None:
        self._entries = list(entries)

    async def async_forward_entry_setups(self, entry, platforms) -> None:
        return None

    def async_entries(self, domain) -> list:
        return self._entries


class _Hass:
    def __init__(self, entries=()) -> None:
        self.data: dict = {}
        self.config_entries = _ConfigEntries(entries)


class _Entry:
    entry_id = "entry1"
    data = {
        "group_id": "0123456789ABCDEF",
        "group_key": "00" * 64,
        "devices": [{"fabNr": GOOD}, {"fabNr": FLAKY}],
        "ha_fab": "000999000001",
    }
    options = MappingProxyType({"advertise_address": "203.0.113.226"})

    def add_update_listener(self, cb):
        return lambda: None

    def async_create_background_task(self, hass, coro, name):
        return asyncio.get_running_loop().create_task(coro)


DELETED_ISSUES: list[str] = []


def _patch_setup(monkeypatch, *, failed=(), watcher=_Watcher) -> list[dict]:
    """Patch everything `_setup_cloud` touches on the network: GOOD and FLAKY
    enrol (FLAKY then fails its first refresh), `failed` could not be
    enrolled. Returns the repair issues raised; DELETED_ISSUES collects the
    ids of the ones deleted."""
    issues: list[dict] = []
    DELETED_ISSUES.clear()

    async def _zc(hass):
        return object()

    async def _discover(**kwargs):
        return []

    async def _enroll_all(*args, **kwargs):
        return EnrollmentResult(
            enrolled=[_enrolled(GOOD, "203.0.113.1"), _enrolled(FLAKY, "203.0.113.2")],
            failed=list(failed),
        )

    async def _cleanup(**kwargs):
        return 0

    monkeypatch.setattr(miele_lan.ha_zeroconf, "async_get_async_instance", _zc)
    monkeypatch.setattr(miele_lan, "mdns_discover_household", _discover)
    monkeypatch.setattr(miele_lan, "enroll_all", _enroll_all)
    monkeypatch.setattr(miele_lan, "cleanup_stale_subscriptions", _cleanup)
    monkeypatch.setattr(miele_lan, "MielePushListener", _Listener)
    monkeypatch.setattr(miele_lan, "MieleLanCoordinator", _Coordinator)
    monkeypatch.setattr(miele_lan, "MissedApplianceWatcher", watcher)
    monkeypatch.setattr(miele_lan, "async_get_clientsession", lambda hass: None)
    monkeypatch.setattr(
        miele_lan.MieleLanClient, "from_hex",
        classmethod(lambda cls, *, host, **kwargs: _Client(host)),
    )
    monkeypatch.setattr(
        miele_lan.ir, "async_create_issue",
        lambda hass, domain, issue_id, **kwargs: issues.append({"issue_id": issue_id, **kwargs}),
    )
    monkeypatch.setattr(
        miele_lan.ir, "async_delete_issue",
        lambda hass, domain, issue_id: DELETED_ISSUES.append(issue_id),
    )
    monkeypatch.setattr(miele_lan, "registered_appliance_name", lambda hass, entry_id, fab: None)
    _Client.closed.clear()
    _Watcher.created.clear()
    return issues


def test_flaky_first_refresh_leaves_only_that_appliance_out(monkeypatch) -> None:
    issues = _patch_setup(monkeypatch)
    hass = _Hass()

    async def _main():
        ok = await miele_lan._setup_cloud(hass, _Entry())
        await asyncio.sleep(0)  # let the background cleanup run
        return ok

    assert asyncio.run(_main()) is True

    bundle = hass.data[miele_lan.DOMAIN]["entry1"]
    assert list(bundle["coordinators"]) == [GOOD]
    assert [c.host for c in bundle["clients"]] == ["203.0.113.1"]
    assert _Client.closed == ["203.0.113.2"]
    assert _Watcher.created == [{FLAKY}]
    assert [i["issue_id"] for i in issues] == [f"unenrolled_entry1_{FLAKY}"]
    assert issues[0]["translation_placeholders"]["appliance"] == FLAKY
    assert "first refresh failed" in issues[0]["translation_placeholders"]["reason"]


def test_setup_tells_the_recovery_backoff_what_it_missed(monkeypatch) -> None:
    """The recovery reload was for FLAKY, and setup missed it again: the gap
    before the next recovery reload has to grow."""
    from custom_components.miele_lan.recovery import (
        DATA_RECOVERY_RELOADS,
        RecoveryReloads,
    )

    _patch_setup(monkeypatch)
    hass = _Hass()
    hass.data[DATA_RECOVERY_RELOADS] = {
        "entry1": RecoveryReloads(last=0.0, gap=300.0, pending=frozenset({FLAKY})),
    }

    assert asyncio.run(miele_lan._setup_cloud(hass, _Entry())) is True

    assert hass.data[DATA_RECOVERY_RELOADS]["entry1"].gap == 600.0


def test_watcher_gets_the_known_addresses_of_missed_appliances(monkeypatch) -> None:
    """Where mDNS does not reach Home Assistant, addresses are configured by
    hand and no announcement will come; the watcher has to probe those."""
    from custom_components.miele_lan.const import CONF_STATIC_IPS
    from custom_components.miele_lan.enrollment_report import FailedDevice

    off = "000100000003"
    seen: list[dict] = []

    class _RecordingWatcher(_Watcher):
        def __init__(self, *, known_addresses, **kwargs) -> None:
            super().__init__(**kwargs)
            seen.append(known_addresses)

    class _StaticEntry(_Entry):
        data = {**_Entry.data, "devices": [{"fabNr": GOOD}, {"fabNr": FLAKY}, {"fabNr": off}]}
        options = MappingProxyType({
            "advertise_address": "203.0.113.226",
            CONF_STATIC_IPS: {off: "203.0.113.3"},
        })

    _patch_setup(
        monkeypatch,
        failed=[FailedDevice(fab=off, reason="signed verify failed")],
        watcher=_RecordingWatcher,
    )

    assert asyncio.run(miele_lan._setup_cloud(_Hass(), _StaticEntry())) is True

    # The configured address of the appliance that could not be enrolled, and
    # the enrolled address of the one whose first refresh failed. Not the
    # working appliance's.
    assert seen == [{off: "203.0.113.3", FLAKY: "203.0.113.2"}]


def test_watcher_probes_quietly(monkeypatch) -> None:
    """An appliance that stays off fails every periodic check; each failure
    must log at debug, not warn every 10 minutes."""
    import logging

    probes: list = []
    levels: list[int] = []

    class _ProbeWatcher(_Watcher):
        def __init__(self, *, probe, **kwargs) -> None:
            super().__init__(**kwargs)
            probes.append(probe)

    async def _signed_get_fabs(*, ip, group_id_hex, group_key_hex, failure_level):
        levels.append(failure_level)
        return []

    _patch_setup(monkeypatch, watcher=_ProbeWatcher)
    monkeypatch.setattr(miele_lan, "signed_get_fabs", _signed_get_fabs)

    async def _main():
        assert await miele_lan._setup_cloud(_Hass(), _Entry()) is True
        await probes[0]("203.0.113.2")

    asyncio.run(_main())

    assert levels == [logging.DEBUG]


class _TypedEntry(_Entry):
    data = {
        **_Entry.data,
        "devices": [
            {"fabNr": GOOD, "deviceType": 1},
            {"fabNr": FLAKY, "deviceType": 2},
            {"fabNr": "000100000003", "deviceType": 7},
        ],
    }


def _issues_by_id(issues: list[dict]) -> dict[str, dict]:
    return {i["issue_id"]: i for i in issues}


def test_issue_names_appliances_like_home_assistant_does(monkeypatch) -> None:
    """The user's own device name first, then the type from the cloud list."""
    from custom_components.miele_lan.enrollment_report import FailedDevice

    off = "000100000003"
    issues = _patch_setup(
        monkeypatch,
        failed=[FailedDevice(fab=off, reason="appliance answered but does not list this fab number")],
    )
    monkeypatch.setattr(
        miele_lan, "registered_appliance_name",
        lambda hass, entry_id, fab: "Downstairs dishwasher" if fab == off else None,
    )

    assert asyncio.run(miele_lan._setup_cloud(_Hass(), _TypedEntry())) is True

    by_id = _issues_by_id(issues)
    assert by_id[f"unenrolled_entry1_{off}"]["translation_placeholders"]["appliance"] == (
        f"Downstairs dishwasher ({off})"
    )
    assert by_id[f"unenrolled_entry1_{FLAKY}"]["translation_placeholders"]["appliance"] == (
        f"Tumble Dryer ({FLAKY})"
    )


def test_unreachable_appliance_that_is_set_up_raises_no_issue(monkeypatch) -> None:
    """Seen with a PG8133 on a spotty connection: every reload that missed it
    raised the issue, the next one cleared it. Its device and entities are in
    Home Assistant, unavailable until it answers, and the watcher brings it
    back; there is nothing for the user to fix. Its issue from before, if
    any, is neither deleted nor raised again."""
    issues = _patch_setup(monkeypatch)  # FLAKY fails its first refresh
    monkeypatch.setattr(miele_lan, "registered_appliance_name", lambda hass, entry_id, fab: "Dryer")

    assert asyncio.run(miele_lan._setup_cloud(_Hass(), _Entry())) is True

    assert issues == []
    assert f"unenrolled_entry1_{FLAKY}" not in DELETED_ISSUES


def test_unreachable_appliance_never_set_up_raises_the_unreachable_issue(monkeypatch) -> None:
    """Nothing else in Home Assistant shows that this appliance exists."""
    from custom_components.miele_lan.enrollment_report import FailedDevice

    off = "000100000003"
    issues = _patch_setup(
        monkeypatch, failed=[FailedDevice(fab=off, reason="no LAN IP found", transient=True)],
    )

    assert asyncio.run(miele_lan._setup_cloud(_Hass(), _TypedEntry())) is True

    issue = _issues_by_id(issues)[f"unenrolled_entry1_{off}"]
    assert issue["translation_key"] == "appliance_unreachable"
    assert issue["translation_placeholders"]["name"] == "Dishwasher"


def test_failure_the_user_can_fix_raises_an_issue_even_when_set_up(monkeypatch) -> None:
    from custom_components.miele_lan.enrollment_report import FailedDevice

    off = "000100000003"
    reason = "appliance belongs to household 1111111111111111, but this entry is 0123456789ABCDEF"
    issues = _patch_setup(monkeypatch, failed=[FailedDevice(fab=off, reason=reason)])
    monkeypatch.setattr(miele_lan, "registered_appliance_name", lambda hass, entry_id, fab: "Dishwasher")

    assert asyncio.run(miele_lan._setup_cloud(_Hass(), _TypedEntry())) is True

    by_id = _issues_by_id(issues)
    assert list(by_id) == [f"unenrolled_entry1_{off}"]  # not FLAKY, which is only unreachable
    assert by_id[f"unenrolled_entry1_{off}"]["translation_key"] == "appliance_not_set_up"
    assert by_id[f"unenrolled_entry1_{off}"]["translation_placeholders"]["reason"] == reason


def test_only_an_appliance_that_set_up_has_its_issue_deleted(monkeypatch) -> None:
    """Deleting an issue and creating it again shows it as a new one and
    forgets that the user ignored it, so a missing appliance's issue is left
    alone. The issue that used to list every appliance goes away."""
    issues = _patch_setup(monkeypatch)

    assert asyncio.run(miele_lan._setup_cloud(_Hass(), _Entry())) is True

    assert sorted(DELETED_ISSUES) == ["unenrolled_devices_entry1", f"unenrolled_entry1_{GOOD}"]
    assert [i["issue_id"] for i in issues] == [f"unenrolled_entry1_{FLAKY}"]


def test_registered_appliance_name_prefers_the_users_name(monkeypatch) -> None:
    from types import SimpleNamespace

    def device(fab, name, name_by_user=None, domain=miele_lan.DOMAIN):
        return SimpleNamespace(
            identifiers={(domain, fab)}, name=name, name_by_user=name_by_user
        )

    other = "000100000008"
    by_entry = {
        "entry1": [
            device(GOOD, "Washing Machine", "Basement washer"),
            device(FLAKY, "Tumble Dryer"),
            # Same serial under another integration's domain is not ours.
            device("000100000007", "Oven", domain="miele"),
        ],
        "entry2": [device(other, "Hob")],
    }
    registry = object()
    monkeypatch.setattr(miele_lan.dr, "async_get", lambda hass: registry)

    def entries_for_config_entry(reg, entry_id):
        assert reg is registry
        return by_entry.get(entry_id, [])

    monkeypatch.setattr(
        miele_lan.dr, "async_entries_for_config_entry", entries_for_config_entry
    )

    assert miele_lan.registered_appliance_name(None, "entry1", GOOD) == "Basement washer"
    assert miele_lan.registered_appliance_name(None, "entry1", FLAKY) == "Tumble Dryer"
    assert miele_lan.registered_appliance_name(None, "entry1", "000100000009") is None
    assert miele_lan.registered_appliance_name(None, "entry1", "000100000007") is None
    # An identifier is unique per config entry, so another entry's device
    # does not count as set up here.
    assert miele_lan.registered_appliance_name(None, "entry1", other) is None
    assert miele_lan.registered_appliance_name(None, "entry2", other) == "Hob"


# ------------------------------------------------- other households on the LAN
# An appliance commissioned into another household can't be named per
# appliance (its signed request fails, and its mDNS hostname comes from its
# Wi-Fi MAC, not its fab), so setup gives one entry-level hint instead.
OUR_GROUP = _Entry.data["group_id"]
OTHER_GROUP = "FEDCBA9876543210"


def _hint(monkeypatch, caplog, lan_groups, configured_groups=()) -> list[str]:
    async def _household_ids(*, timeout, zeroconf):
        if isinstance(lan_groups, Exception):
            raise lan_groups
        return set(lan_groups)

    monkeypatch.setattr(miele_lan, "mdns_household_ids", _household_ids)
    with caplog.at_level("DEBUG", logger=miele_lan.__name__):
        asyncio.run(miele_lan._hint_other_households(
            group_id=OUR_GROUP.lower(), unenrolled=["000100000003"], zeroconf=object(),
            configured_groups=configured_groups,
        ))
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


def test_hint_names_the_other_household(monkeypatch, caplog) -> None:
    warnings = _hint(monkeypatch, caplog, {OUR_GROUP, OTHER_GROUP})

    assert len(warnings) == 1
    assert "1 appliance(s) could not be set up (000100000003)" in warnings[0]
    assert f"household {OTHER_GROUP}, which is not this entry's household {OUR_GROUP}" in warnings[0]


def test_no_hint_when_only_our_household_is_on_the_lan(monkeypatch, caplog) -> None:
    assert _hint(monkeypatch, caplog, {OUR_GROUP}) == []


def test_no_hint_for_a_household_another_entry_is_set_up_for(monkeypatch, caplog) -> None:
    """Two households on one LAN, each with its own entry, are a normal install."""
    lan = {OUR_GROUP, OTHER_GROUP}

    assert _hint(monkeypatch, caplog, lan, {OUR_GROUP, OTHER_GROUP}) == []


def test_hint_still_names_a_household_no_entry_is_set_up_for(monkeypatch, caplog) -> None:
    stranger = "1111222233334444"
    lan = {OUR_GROUP, OTHER_GROUP, stranger}

    warnings = _hint(monkeypatch, caplog, lan, {OUR_GROUP, OTHER_GROUP})

    assert len(warnings) == 1
    assert f"household {stranger}, which is not" in warnings[0]
    assert OTHER_GROUP not in warnings[0]


def test_a_failed_household_browse_is_not_a_warning(monkeypatch, caplog) -> None:
    assert _hint(monkeypatch, caplog, OSError("no multicast")) == []
    assert "household check after failed enrollment failed" in caplog.text


def _setup_with_hint_spy(monkeypatch, failed, entries=()) -> list[dict]:
    calls: list[dict] = []

    async def _spy(**kwargs) -> None:
        calls.append(kwargs)

    _patch_setup(monkeypatch, failed=failed)
    monkeypatch.setattr(miele_lan, "_hint_other_households", _spy)

    async def _main():
        assert await miele_lan._setup_cloud(_Hass(entries), _Entry()) is True
        await asyncio.sleep(0)  # let the background check run

    asyncio.run(_main())
    return calls


def test_setup_checks_for_other_households_when_enrollment_failed(monkeypatch) -> None:
    from custom_components.miele_lan.enrollment_report import FailedDevice

    off = "000100000003"
    calls = _setup_with_hint_spy(monkeypatch, [FailedDevice(fab=off, reason="no LAN IP found")])

    assert [(c["group_id"], c["unenrolled"]) for c in calls] == [(OUR_GROUP, [off])]


def test_setup_passes_the_households_of_all_entries_to_the_check(monkeypatch) -> None:
    from custom_components.miele_lan.enrollment_report import FailedDevice

    class _OtherEntry:
        entry_id = "entry2"
        data = {"group_id": OTHER_GROUP.lower()}

    calls = _setup_with_hint_spy(
        monkeypatch,
        [FailedDevice(fab="000100000003", reason="no LAN IP found")],
        entries=[_Entry(), _OtherEntry()],
    )

    assert [c["configured_groups"] for c in calls] == [{OUR_GROUP, OTHER_GROUP}]


def test_a_failed_first_refresh_alone_does_not_check_households(monkeypatch) -> None:
    """FLAKY answered a signed request during enrollment, so it is ours."""
    assert _setup_with_hint_spy(monkeypatch, []) == []
