"""Shared helpers for the test suite: fixture files, a scripted transport and
a coordinator builder. Fixtures that need pytest live in conftest.py."""
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

from homeassistant.core import HomeAssistant

from custom_components.miele_lan.const import DOMAIN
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
    """Stands in for asyncmiele's MieleClient underneath MieleLanClient or a
    coordinator's `client.raw`.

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

    async def _request_bytes(self, method: str, resource: str, *, body=None, **kwargs):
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
    tests build it. Needs the `report_usage_ignored` fixture.

    `data` fields go into the coordinator's MieleLanData, `publish` also sets
    `coord.data`, and `register` puts the coordinator under that key into
    `hass.data[DOMAIN]` so platform setup finds it.
    """
    entry = entry or SimpleNamespace(entry_id="test")
    coord = MieleLanCoordinator(HomeAssistant(str(config_dir)), entry, client, fab)
    if data:
        coord._data = MieleLanData(**data)
    if publish:
        coord.data = coord._data
    if register is not None:
        coord.hass.data[DOMAIN] = {entry.entry_id: {"coordinators": {register: coord}}}
    return coord
