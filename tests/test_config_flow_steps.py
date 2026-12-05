"""The setup steps a new user walks, with the cloud and the LAN faked.

Characterisation tests: every branch of the user menu, cloud login, pasted
tokens and pasted household keys, the entry data each path creates, and
the household unique id that stops a second entry for the same household.
"""
import re
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import AbortFlow

from custom_components.miele_lan import config_flow
from custom_components.miele_lan.cloud import GroupKey, PKCEChallenge
from custom_components.miele_lan.config_flow import MieleLanConfigFlow, _validate_keys
from custom_components.miele_lan.const import DOMAIN

GROUP_ID = "00" * 8
GROUP_KEY = "11" * 64
LAN_GROUP = "0A" * 8
FAB = "000000000001"
FAB_2 = "000000000002"
FAB_3 = "000000000003"
AUTHORIZE_URL = "https://login.invalid/authorize?state=state-1"
STATE = "state-1"
CLOUD_DEVICES = [{"fabNr": FAB, "deviceType": 1, "deviceName": "Oven"}]
SESSION = object()
ZEROCONF = object()


class _Flows:
    def async_progress_by_handler(self, handler, include_uninitialized=False, match_context=None):
        return []


class _ConfigEntries:
    def __init__(self, existing: dict[str, object]) -> None:
        self.flow = _Flows()
        self.existing = existing

    def async_entry_for_domain_unique_id(self, domain: str, unique_id: str):
        assert domain == DOMAIN
        return self.existing.get(unique_id)


def _existing_entry():
    return SimpleNamespace(
        entry_id="existing", source="user", state=ConfigEntryState.LOADED, data={},
    )


class _Cloud:
    """The Miele cloud and the LAN as the flow sees them."""

    def __init__(self, monkeypatch, *, group_id: str = GROUP_ID) -> None:
        self.groupkey = GroupKey(
            group_id=group_id, group_key=GROUP_KEY, devices=list(CLOUD_DEVICES), region="EU",
        )
        self.tokens: dict | Exception = {"access_token": "access-1", "refresh_token": "refresh-1"}
        self.fetch_error: Exception | None = None
        self.mdns: list[dict] | Exception = []
        self.exchanged: list[tuple] = []
        self.fetched: list[tuple] = []
        self.browsed: list[tuple] = []
        self.authorized: list[tuple] = []
        cloud = self

        async def _authorize_url(session, cc):
            cloud.authorized.append((session, cc))
            return AUTHORIZE_URL, PKCEChallenge(
                verifier="verifier", challenge="challenge", state=STATE, nonce="nonce",
                cc=cc, client_id="client",
            )

        async def _exchange_code(session, challenge, code):
            cloud.exchanged.append((session, challenge.state, code))
            if isinstance(cloud.tokens, Exception):
                raise cloud.tokens
            return cloud.tokens

        async def _fetch_groupkey(session, access, *, cc, prefer_group_ids):
            cloud.fetched.append((session, access, cc, prefer_group_ids))
            if cloud.fetch_error is not None:
                raise cloud.fetch_error
            return cloud.groupkey

        async def _shared_zc(hass):
            return ZEROCONF

        async def _household_ids(*, timeout, zeroconf):
            assert zeroconf is ZEROCONF
            return {LAN_GROUP}

        async def _discover(g_id, g_key, *, timeout, zeroconf, exclude_ip):
            cloud.browsed.append((g_id, g_key, zeroconf, exclude_ip))
            if isinstance(cloud.mdns, Exception):
                raise cloud.mdns
            return cloud.mdns

        monkeypatch.setattr(config_flow, "async_build_authorize_url", _authorize_url)
        monkeypatch.setattr(config_flow, "exchange_code", _exchange_code)
        monkeypatch.setattr(config_flow, "fetch_groupkey", _fetch_groupkey)
        monkeypatch.setattr(config_flow, "async_get_clientsession", lambda hass: SESSION)
        monkeypatch.setattr(config_flow.zeroconf, "async_get_async_instance", _shared_zc)
        monkeypatch.setattr(config_flow, "mdns_household_ids", _household_ids)
        monkeypatch.setattr(config_flow, "mdns_discover_household", _discover)
        monkeypatch.setattr(config_flow, "detect_lan_ip", lambda target: "203.0.113.200")


def _flow(existing: dict[str, object] | None = None) -> MieleLanConfigFlow:
    flow = MieleLanConfigFlow()
    flow.hass = SimpleNamespace(config_entries=_ConfigEntries(existing or {}))
    flow.handler = DOMAIN
    flow.flow_id = "flow1"
    flow.context = {"source": "user"}
    return flow


def _created(result) -> dict:
    """The entry data, with the random HA fab checked and taken out."""
    assert result["type"] == "create_entry"
    data = dict(result["data"])
    assert re.fullmatch(r"000999\d{6}", data.pop("ha_fab"))
    return data


async def _authorize(flow: MieleLanConfigFlow, country: str = "de"):
    return await flow.async_step_cloud_country({"country": country})


REDIRECT = f"miele://oauth2-code/?code=code-1&state={STATE}"


# --- menu ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_user_menu_offers_the_three_setup_paths() -> None:
    result = await _flow().async_step_user()

    assert result["type"] == "menu"
    assert result["step_id"] == "user"
    assert result["menu_options"] == ["cloud_country", "cloud_tokens", "direct_keys"]


# --- cloud login -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_cloud_country_shows_its_form_first(monkeypatch) -> None:
    _Cloud(monkeypatch)

    result = await _flow().async_step_cloud_country()

    assert (result["type"], result["step_id"]) == ("form", "cloud_country")


@pytest.mark.asyncio
async def test_cloud_country_leads_to_the_authorize_form(monkeypatch) -> None:
    cloud = _Cloud(monkeypatch)

    result = await _authorize(_flow(), "at")

    assert (result["type"], result["step_id"]) == ("form", "cloud_authorize")
    assert result["description_placeholders"] == {"authorize_url": AUTHORIZE_URL}
    assert result["errors"] == {}
    assert cloud.authorized == [(SESSION, "at")]


@pytest.mark.asyncio
async def test_cloud_login_creates_the_household_entry(monkeypatch) -> None:
    cloud = _Cloud(monkeypatch)
    flow = _flow()
    await _authorize(flow)

    result = await flow.async_step_cloud_authorize({"redirect_url": f"  {REDIRECT}\n"})

    assert result["title"] == "Miele@LAN (household 000000…)"
    assert _created(result) == {
        "flow_kind": "cloud",
        "country": "de",
        "region": "EU",
        "group_id": GROUP_ID,
        "group_key": GROUP_KEY,
        "devices": CLOUD_DEVICES,
        "ha_port": 18082,
    }
    assert cloud.exchanged == [(SESSION, STATE, "code-1")]
    assert cloud.fetched == [(SESSION, "access-1", "de", {LAN_GROUP})]


@pytest.mark.parametrize(
    "redirect",
    [
        "not a redirect",
        "miele://oauth2-code/?state=state-1",
        "miele://oauth2-code/?code=code-1&state=someone-elses",
        "miele://oauth2-code/?error=access_denied&state=state-1",
    ],
    ids=["garbage", "no-code", "state-mismatch", "oauth-error"],
)
@pytest.mark.asyncio
async def test_bad_redirect_shows_the_authorize_form_again(monkeypatch, redirect) -> None:
    cloud = _Cloud(monkeypatch)
    flow = _flow()
    await _authorize(flow)

    result = await flow.async_step_cloud_authorize({"redirect_url": redirect})

    assert (result["type"], result["step_id"]) == ("form", "cloud_authorize")
    assert result["errors"] == {"redirect_url": "invalid_redirect"}
    assert result["description_placeholders"] == {"authorize_url": AUTHORIZE_URL}
    assert cloud.exchanged == []


@pytest.mark.parametrize(
    "tokens",
    [
        {"access_token": "access-1"},
        {"access_token": "access-1", "refresh_token": ""},
    ],
    ids=["no-refresh-token", "empty-refresh-token"],
)
@pytest.mark.asyncio
async def test_cloud_login_needs_only_the_access_token(monkeypatch, tokens) -> None:
    """The refresh token was stored and never used; a token response without
    one used to abort the login."""
    cloud = _Cloud(monkeypatch)
    cloud.tokens = tokens
    flow = _flow()
    await _authorize(flow)

    result = await flow.async_step_cloud_authorize({"redirect_url": REDIRECT})

    assert "refresh_token" not in _created(result)
    assert cloud.fetched == [(SESSION, "access-1", "de", {LAN_GROUP})]


@pytest.mark.parametrize(
    "tokens",
    [
        RuntimeError("token endpoint said 400"),
        {"refresh_token": "refresh-1"},
    ],
    ids=["exchange-raises", "no-access-token"],
)
@pytest.mark.asyncio
async def test_failed_code_exchange_aborts_oauth_failed(monkeypatch, tokens) -> None:
    cloud = _Cloud(monkeypatch)
    cloud.tokens = tokens
    flow = _flow()
    await _authorize(flow)

    result = await flow.async_step_cloud_authorize({"redirect_url": REDIRECT})

    assert (result["type"], result["reason"]) == ("abort", "oauth_failed")
    assert cloud.fetched == []


@pytest.mark.asyncio
async def test_empty_access_token_aborts_oauth_failed(monkeypatch) -> None:
    cloud = _Cloud(monkeypatch)
    cloud.tokens = {"access_token": "", "refresh_token": "refresh-1"}
    flow = _flow()
    await _authorize(flow)

    result = await flow.async_step_cloud_authorize({"redirect_url": REDIRECT})

    assert (result["type"], result["reason"]) == ("abort", "oauth_failed")
    assert cloud.fetched == []


@pytest.mark.asyncio
async def test_cloud_login_aborts_groupkey_failed_when_the_household_fetch_fails(
    monkeypatch,
) -> None:
    cloud = _Cloud(monkeypatch)
    cloud.fetch_error = RuntimeError("no household")
    flow = _flow()
    await _authorize(flow)

    result = await flow.async_step_cloud_authorize({"redirect_url": REDIRECT})

    assert (result["type"], result["reason"]) == ("abort", "groupkey_failed")


@pytest.mark.asyncio
async def test_cloud_login_for_a_configured_household_aborts(monkeypatch) -> None:
    _Cloud(monkeypatch)
    flow = _flow({GROUP_ID: _existing_entry()})
    await _authorize(flow)

    with pytest.raises(AbortFlow) as aborted:
        await flow.async_step_cloud_authorize({"redirect_url": REDIRECT})

    assert aborted.value.reason == "already_configured"


# --- pasted tokens ---------------------------------------------------------------

TOKENS = {"country": "ch", "access_token": "\taccess-1\n"}


@pytest.mark.asyncio
async def test_cloud_tokens_shows_its_form_first(monkeypatch) -> None:
    _Cloud(monkeypatch)

    result = await _flow().async_step_cloud_tokens()

    assert (result["type"], result["step_id"], result["errors"]) == ("form", "cloud_tokens", {})


@pytest.mark.asyncio
async def test_cloud_tokens_asks_only_for_country_and_access_token(monkeypatch) -> None:
    _Cloud(monkeypatch)

    result = await _flow().async_step_cloud_tokens()

    assert [str(key) for key in result["data_schema"].schema] == ["country", "access_token"]


@pytest.mark.parametrize(
    "tokens",
    [
        {**TOKENS, "access_token": ""},
    ],
    ids=["empty-access"],
)
@pytest.mark.asyncio
async def test_cloud_tokens_with_an_empty_token_shows_invalid_token(monkeypatch, tokens) -> None:
    cloud = _Cloud(monkeypatch)

    result = await _flow().async_step_cloud_tokens(tokens)

    assert (result["type"], result["step_id"]) == ("form", "cloud_tokens")
    assert result["errors"] == {"base": "invalid_token"}
    assert cloud.fetched == []


@pytest.mark.asyncio
async def test_cloud_tokens_with_a_blank_access_token_shows_invalid_token(monkeypatch) -> None:
    cloud = _Cloud(monkeypatch)

    result = await _flow().async_step_cloud_tokens({**TOKENS, "access_token": " \t\n"})

    assert result["errors"] == {"base": "invalid_token"}
    assert cloud.fetched == []


@pytest.mark.asyncio
async def test_cloud_tokens_create_the_household_entry(monkeypatch) -> None:
    cloud = _Cloud(monkeypatch)

    result = await _flow().async_step_cloud_tokens(dict(TOKENS))

    assert result["title"] == "Miele@LAN (household 000000…)"
    assert _created(result) == {
        "flow_kind": "cloud",
        "country": "ch",
        "region": "EU",
        "group_id": GROUP_ID,
        "group_key": GROUP_KEY,
        "devices": CLOUD_DEVICES,
        "ha_port": 18082,
    }
    assert cloud.fetched == [(SESSION, "access-1", "ch", {LAN_GROUP})]


@pytest.mark.asyncio
async def test_cloud_tokens_abort_groupkey_failed_when_the_household_fetch_fails(
    monkeypatch,
) -> None:
    cloud = _Cloud(monkeypatch)
    cloud.fetch_error = RuntimeError("401")

    result = await _flow().async_step_cloud_tokens(dict(TOKENS))

    assert (result["type"], result["reason"]) == ("abort", "groupkey_failed")


@pytest.mark.asyncio
async def test_cloud_tokens_for_a_configured_household_abort(monkeypatch) -> None:
    _Cloud(monkeypatch)

    with pytest.raises(AbortFlow) as aborted:
        await _flow({GROUP_ID: _existing_entry()}).async_step_cloud_tokens(dict(TOKENS))

    assert aborted.value.reason == "already_configured"


# --- pasted household keys -------------------------------------------------------

PASTED = {"group_id": "0a" * 8, "group_key": "ab" * 64}
MDNS_DEVICES = [
    {"fabNr": FAB, "deviceType": 1, "deviceName": "Oven", "host": "203.0.113.10"},
    {"fabNr": FAB_2, "host": "203.0.113.11"},
    {"fabNr": FAB_3, "deviceType": 7, "deviceName": None},
]


@pytest.mark.asyncio
async def test_direct_keys_shows_its_form_first(monkeypatch) -> None:
    _Cloud(monkeypatch)

    result = await _flow().async_step_direct_keys()

    assert (result["type"], result["step_id"], result["errors"]) == ("form", "direct_keys", {})


@pytest.mark.asyncio
async def test_direct_keys_with_invalid_keys_shows_invalid_credentials(monkeypatch) -> None:
    cloud = _Cloud(monkeypatch)

    result = await _flow().async_step_direct_keys({"group_id": "00" * 7, "group_key": GROUP_KEY})

    assert (result["type"], result["step_id"]) == ("form", "direct_keys")
    assert result["errors"] == {"base": "invalid_credentials"}
    assert cloud.browsed == []


@pytest.mark.parametrize("mdns", [[], OSError("no multicast")], ids=["nothing-found", "browse-raises"])
@pytest.mark.asyncio
async def test_direct_keys_without_appliances_on_mdns_shows_no_devices(monkeypatch, mdns) -> None:
    cloud = _Cloud(monkeypatch)
    cloud.mdns = mdns

    result = await _flow().async_step_direct_keys(dict(PASTED))

    assert (result["type"], result["step_id"]) == ("form", "direct_keys")
    assert result["errors"] == {"base": "no_devices"}


@pytest.mark.asyncio
async def test_direct_keys_create_the_household_entry_from_mdns(monkeypatch) -> None:
    cloud = _Cloud(monkeypatch)
    cloud.mdns = MDNS_DEVICES

    result = await _flow().async_step_direct_keys(
        {"group_id": "  0A" + "0a" * 7 + " ", "group_key": "\n" + "AB" * 64}
    )

    assert result["title"] == "Miele@LAN (household 0A0A0A…)"
    assert _created(result) == {
        "flow_kind": "cloud",
        "country": "",
        "region": "",
        "group_id": "0A" * 8,
        "group_key": "AB" * 64,
        "devices": [
            {"fabNr": FAB, "deviceType": 1, "deviceName": "Oven"},
            {"fabNr": FAB_2, "deviceType": 0, "deviceName": ""},
            {"fabNr": FAB_3, "deviceType": 7, "deviceName": ""},
        ],
        "ha_port": 18082,
        "static_ips": {FAB: "203.0.113.10", FAB_2: "203.0.113.11"},
    }
    # The browse gets the keys as validated, lower case.
    assert cloud.browsed == [("0a" * 8, "ab" * 64, ZEROCONF, "203.0.113.200")]


@pytest.mark.asyncio
async def test_direct_keys_for_a_configured_household_abort(monkeypatch) -> None:
    cloud = _Cloud(monkeypatch)
    cloud.mdns = MDNS_DEVICES

    with pytest.raises(AbortFlow) as aborted:
        await _flow({"0A" * 8: _existing_entry()}).async_step_direct_keys(dict(PASTED))

    assert aborted.value.reason == "already_configured"


# --- household unique id ---------------------------------------------------------

async def _cloud_unique_id(monkeypatch, group_id: str) -> str:
    _Cloud(monkeypatch, group_id=group_id)
    flow = _flow()
    await flow.async_step_cloud_tokens(dict(TOKENS))
    return flow.unique_id


async def _direct_unique_id(monkeypatch, pasted_group_id: str) -> str:
    cloud = _Cloud(monkeypatch)
    cloud.mdns = MDNS_DEVICES
    flow = _flow()
    await flow.async_step_direct_keys({"group_id": pasted_group_id, "group_key": GROUP_KEY})
    return flow.unique_id


@pytest.mark.asyncio
async def test_unique_id_is_the_cloud_group_id_as_returned_and_the_pasted_one_upper_cased(
    monkeypatch,
) -> None:
    """The two paths agree on a household's unique id only while the cloud
    returns its groupId in upper case: nothing on the cloud path normalises it."""
    assert await _cloud_unique_id(monkeypatch, "0a" * 8) == "0a" * 8
    assert await _direct_unique_id(monkeypatch, "0a" * 8) == "0A" * 8

    assert await _cloud_unique_id(monkeypatch, "0A" * 8) == await _direct_unique_id(
        monkeypatch, "0a" * 8
    )


# --- key validation --------------------------------------------------------------

@pytest.mark.parametrize(
    ("group_id", "group_key", "expected"),
    [
        ("0A" * 8, "AB" * 64, ("0a" * 8, "ab" * 64)),
        (f"  {'0a' * 8}\n", f"\t{'ab' * 64} ", ("0a" * 8, "ab" * 64)),
        ("00" * 7, GROUP_KEY, None),
        ("00" * 9, GROUP_KEY, None),
        (GROUP_ID, "11" * 63, None),
        (GROUP_ID, "11" * 65, None),
        ("0" * 15, GROUP_KEY, None),
        ("zz" * 8, GROUP_KEY, None),
        (GROUP_ID, "zz" * 64, None),
        ("0x" + "00" * 8, GROUP_KEY, None),
        (GROUP_ID, "0x" + "11" * 64, None),
        ("", "", None),
    ],
    ids=[
        "upper-case", "surrounding-whitespace", "id-7-bytes", "id-9-bytes",
        "key-63-bytes", "key-65-bytes", "id-odd-length", "id-not-hex",
        "key-not-hex", "id-0x-prefix", "key-0x-prefix", "empty",
    ],
)
def test_validate_keys(group_id, group_key, expected) -> None:
    assert _validate_keys(group_id, group_key) == expected


@pytest.mark.parametrize(
    ("group_id", "group_key"),
    [
        ("0000 0000 0000 0000", GROUP_KEY),
        (GROUP_ID, " ".join(["11" * 16] * 4)),
        ("00\t00 00\n00 0000\r\n0000", "\n".join(["11" * 32] * 2)),
        (GROUP_ID, "\t".join("11" * 64)),
    ],
    ids=["id-spaced", "key-spaced", "id-tabs-and-newlines", "key-every-char-tabbed"],
)
def test_validate_keys_removes_whitespace_inside_the_hex(group_id, group_key) -> None:
    assert _validate_keys(group_id, group_key) == (GROUP_ID, GROUP_KEY)


@pytest.mark.asyncio
async def test_direct_keys_with_spaced_keys_browse_and_store_them_contiguous(monkeypatch) -> None:
    cloud = _Cloud(monkeypatch)
    cloud.mdns = MDNS_DEVICES
    flow = _flow()

    result = await flow.async_step_direct_keys(
        {"group_id": "0a0a 0a0a\t0a0a 0a0a", "group_key": " ".join(["ab" * 16] * 4)}
    )

    assert cloud.browsed == [("0a" * 8, "ab" * 64, ZEROCONF, "203.0.113.200")]
    data = _created(result)
    assert (data["group_id"], data["group_key"]) == ("0A" * 8, "AB" * 64)
    assert flow.unique_id == "0A" * 8


@pytest.mark.asyncio
async def test_direct_keys_with_a_spaced_id_of_a_configured_household_abort(monkeypatch) -> None:
    cloud = _Cloud(monkeypatch)
    cloud.mdns = MDNS_DEVICES

    with pytest.raises(AbortFlow) as aborted:
        await _flow({"0A" * 8: _existing_entry()}).async_step_direct_keys(
            {"group_id": "0A0A 0A0A 0A0A 0A0A", "group_key": GROUP_KEY}
        )

    assert aborted.value.reason == "already_configured"


# --- one entry builder -----------------------------------------------------------

@pytest.mark.asyncio
async def test_every_setup_path_builds_its_entry_with_the_one_helper(monkeypatch) -> None:
    cloud = _Cloud(monkeypatch)
    cloud.mdns = MDNS_DEVICES
    built: list[str] = []
    helper = MieleLanConfigFlow._async_create_household_entry

    async def _spy(self, **kwargs):
        built.append(self.flow_id)
        return await helper(self, **kwargs)

    monkeypatch.setattr(MieleLanConfigFlow, "_async_create_household_entry", _spy)

    login = _flow()
    login.flow_id = "login"
    await _authorize(login)
    pasted_tokens = _flow()
    pasted_tokens.flow_id = "tokens"
    pasted_keys = _flow()
    pasted_keys.flow_id = "keys"
    results = [
        await login.async_step_cloud_authorize({"redirect_url": REDIRECT}),
        await pasted_tokens.async_step_cloud_tokens(dict(TOKENS)),
        await pasted_keys.async_step_direct_keys(dict(PASTED)),
    ]

    assert built == ["login", "tokens", "keys"]
    assert all("refresh_token" not in _created(result) for result in results)
