"""Shared helpers for the test suite: fixture files, a scripted transport and
a coordinator builder. Fixtures that need pytest live in conftest.py."""
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.miele_lan import MieleLanRuntimeData
from custom_components.miele_lan.coordinator import MieleLanCoordinator, MieleLanData

FIXTURES = Path(__file__).parent / "fixtures"


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text()


def fixture_bytes(name: str) -> bytes:
    """A .hex capture as bytes; whitespace and line breaks are ignored."""
    return bytes.fromhex(fixture_text(name))


def fixture_json(name: str) -> Any:
    return json.loads(fixture_text(name))


class Call(NamedTuple):
    method: str
    resource: str
    body: Any


class ScriptedTransport:
    """Stands in for the MieleTransport underneath MieleLanClient, or for
    a coordinator's client where only `request` is used.

    `script` decides each answer, an answer being a `(status, body)` tuple or
    an exception to raise:
      * dict keyed by `(method, resource)`: that request's answer, or a list
        of answers consumed in order;
      * list: answers consumed in call order, whatever the request;
      * callable `(method, resource, body, **kwargs)`: returns the answer;
      * anything else: the answer to every request.
    """

    def __init__(self, script: Any = (200, b"")) -> None:
        self.script = list(script) if isinstance(script, list) else script
        self.calls: list[Call] = []

    @property
    def resources(self) -> list[str]:
        return [call.resource for call in self.calls]

    async def request(self, method: str, resource: str, *, body=None, **kwargs):
        self.calls.append(Call(method, resource, body))
        script = self.script
        if isinstance(script, dict):
            answer = script[(method, resource)]
            if isinstance(answer, list):
                answer = answer.pop(0)
        elif isinstance(script, list):
            answer = script.pop(0)
        elif callable(script):
            answer = script(method, resource, body, **kwargs)
        else:
            answer = script
        if isinstance(answer, BaseException):
            raise answer
        return answer


class WireRequest(NamedTuple):
    method: str
    url: str
    headers: dict[str, str]
    data: bytes | None

    @property
    def path(self) -> str:
        return "/" + self.url.split("://", 1)[1].split("/", 1)[1]


class _WireResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.status = status
        self.headers = headers
        self._body = body

    async def read(self) -> bytes:
        return self._body

    async def __aenter__(self) -> "_WireResponse":
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class FakeSession:
    """Stands in for the aiohttp session underneath a MieleTransport
    (attach it with `attach_wire`) or the one enrollment POSTs with.

    Records every request as it would go on the wire. `respond(request)`
    answers it with `(status, body)` or `(status, body, headers)`; a body
    without an X-Signature header reaches the caller as sent.
    """

    closed = False

    def __init__(self, respond: Any = None) -> None:
        self._respond = respond or (lambda request: (204, b""))
        self.requests: list[WireRequest] = []

    def request(self, method, url, *, data=None, headers=None, timeout=None) -> _WireResponse:
        request = WireRequest(method, url, dict(headers or {}), data)
        self.requests.append(request)
        status, body, *rest = self._respond(request)
        return _WireResponse(status, body, rest[0] if rest else {})

    def post(self, url, **kwargs) -> _WireResponse:
        return self.request("POST", url, **kwargs)

    async def close(self) -> None:
        self.closed = True


def attach_wire(client: Any, session: Any) -> Any:
    """Make `session` the aiohttp session a MieleLanClient sends through, so
    its requests are signed and encrypted for real but never leave the test."""
    client._client._session = session
    return client


def decrypt_request(request: WireRequest, group_key_hex: str) -> bytes:
    """The plaintext of a signed request body: AES-CBC under the first half of
    the group key, IV = first 16 bytes of the signature in Authorization."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    signature = bytes.fromhex(request.headers["Authorization"].rsplit(":", 1)[1])
    key = bytes.fromhex(group_key_hex)
    decryptor = Cipher(algorithms.AES(key[: len(key) // 2]), modes.CBC(signature[:16])).decryptor()
    return decryptor.update(request.data) + decryptor.finalize()


class _RecordingZeroconf:
    """Stands in for Home Assistant's shared AsyncZeroconf: `live` holds the
    registrations not yet withdrawn, `events` gets "advertise" per register.
    `fail_on` makes the registration with that index raise."""

    def __init__(self, events: list[str], fail_on: int | None = None) -> None:
        self.events = events
        self.fail_on = fail_on
        self.live: list = []

    async def async_register_service(self, info, allow_name_change=False):
        if self.fail_on is not None and len(self.live) == self.fail_on:
            raise RuntimeError("zeroconf refused the registration")
        self.events.append("advertise")
        self.live.append(info)

    async def async_unregister_service(self, info):
        self.live.remove(info)


def new_hass(config_dir: Path | str) -> HomeAssistant:
    """A fresh HomeAssistant with a loaded, empty entity registry, as the
    platforms find it at setup. Nothing is loaded from disk."""
    hass = HomeAssistant(str(config_dir))
    registry = er.async_get(hass)
    try:
        registry.entities = er.EntityRegistryItems(hass)
    except TypeError:  # older Home Assistant releases take no argument
        registry.entities = er.EntityRegistryItems()
    registry._entities_data = registry.entities.data
    registry.deleted_entities = {}
    if hasattr(er, "EntityRegistrySettings"):  # newer releases load these too
        registry.settings = er.EntityRegistrySettings()
    return hass


def fake_entry(entry_id: str = "test", unloads: list | None = None) -> SimpleNamespace:
    """The parts of a ConfigEntry that a coordinator bound to it and the
    platforms use. `unloads` collects what is registered with async_on_unload."""
    return SimpleNamespace(
        entry_id=entry_id,
        title=entry_id,
        pref_disable_polling=False,
        async_on_unload=unloads.append if unloads is not None else lambda unsub: None,
    )


def run_unloads(unloads: list) -> None:
    """Call what was registered with a `fake_entry`'s async_on_unload. A bound
    coordinator registers its async_shutdown there too; it only cancels
    timers these tests do not start, so its coroutine is closed unawaited."""
    for unsub in unloads:
        if inspect.isawaitable(result := unsub()):
            result.close()


def make_coordinator(
    config_dir: Path,
    client: Any,
    fab: str = "000000000001",
    *,
    entry: Any = None,
    publish: bool = False,
    register: str | None = None,
    **data: Any,
) -> MieleLanCoordinator:
    """A real MieleLanCoordinator on a fresh HomeAssistant, as most coordinator
    tests build it.

    `data` fields go into the coordinator's MieleLanData, `publish` also sets
    `coord.data`, and `register` puts the coordinator under that key into the
    entry's runtime data so platform setup finds it.
    """
    entry = entry or fake_entry()
    coord = MieleLanCoordinator(new_hass(config_dir), entry, client, fab)
    if data:
        coord._data = MieleLanData(**data)
    if publish:
        coord.data = coord._data
    if register is not None:
        entry.runtime_data = MieleLanRuntimeData(coordinators={register: coord})
    return coord
