"""The shared test helpers in tests/support.py and tests/conftest.py."""
import asyncio
from types import SimpleNamespace

import pytest

from tests.support import (
    ScriptedTransport,
    fake_entry,
    fixture_bytes,
    fixture_json,
    fixture_text,
    make_coordinator,
    run_unloads,
)

GET_STATE = ("GET", "/Devices/000000000001/State")


def _send(transport: ScriptedTransport, method: str, resource: str, **kwargs):
    return asyncio.run(transport.request(method, resource, **kwargs))


def test_constant_answer_and_call_log() -> None:
    transport = ScriptedTransport((404, b""))
    assert _send(transport, *GET_STATE) == (404, b"")
    assert _send(transport, "PUT", "/x", body={"a": 1}, allowed_status=(200, 204)) == (404, b"")
    assert transport.calls == [(*GET_STATE, None), ("PUT", "/x", {"a": 1})]
    assert transport.resources == [GET_STATE[1], "/x"]


def test_default_answer_is_an_empty_200() -> None:
    assert _send(ScriptedTransport(), *GET_STATE) == (200, b"")


def test_list_is_consumed_in_order_and_exceptions_raise() -> None:
    transport = ScriptedTransport([(200, b"a"), TimeoutError()])
    assert _send(transport, *GET_STATE) == (200, b"a")
    with pytest.raises(TimeoutError):
        _send(transport, *GET_STATE)
    assert len(transport.calls) == 2


def test_dict_answers_per_request() -> None:
    transport = ScriptedTransport({
        GET_STATE: (200, b"{}"),
        ("PUT", "/x"): [(204, b""), (400, b"")],
    })
    assert _send(transport, "PUT", "/x") == (204, b"")
    assert _send(transport, *GET_STATE) == (200, b"{}")
    assert _send(transport, "PUT", "/x") == (400, b"")
    with pytest.raises(KeyError):
        _send(transport, "GET", "/unscripted")


def test_callable_gets_the_request() -> None:
    seen = []

    def answer(method, resource, body, **kwargs):
        seen.append((method, resource, body, kwargs))
        return 200, resource.encode()

    transport = ScriptedTransport(answer)
    assert _send(transport, "PUT", "/x", body=b"1", allowed_status=(204,)) == (200, b"/x")
    assert seen == [("PUT", "/x", b"1", {"allowed_status": (204,)})]


def test_fixture_loaders() -> None:
    text = fixture_text("g7197_dop2_1585_door_closed.hex")
    assert "\n" in text
    assert fixture_bytes("g7197_dop2_1585_door_closed.hex") == bytes.fromhex("".join(text.split()))
    assert isinstance(fixture_json("g6992_dishwasher.json"), list)


@pytest.mark.asyncio
async def test_make_coordinator_binds_the_entry_and_its_shutdown(tmp_path) -> None:
    unloads: list = []
    entry = fake_entry("e", unloads)
    coord = make_coordinator(tmp_path, SimpleNamespace(), entry=entry)
    assert coord.config_entry is entry
    assert unloads == [coord.async_shutdown]
    run_unloads(unloads)


@pytest.mark.asyncio
async def test_new_coordinator_fills_publishes_and_registers(new_coordinator) -> None:
    entry = fake_entry("e")
    client = SimpleNamespace()
    coord = new_coordinator(
        client, "000000000002", entry=entry, state={"Status": 5}, publish=True, register="dev"
    )
    assert (coord.client, coord.fab, coord.entry) == (client, "000000000002", entry)
    assert coord.data is coord._data
    assert coord._data.state == {"Status": 5}
    assert coord._data.ident == {}
    assert entry.runtime_data.coordinators == {"dev": coord}


@pytest.mark.asyncio
async def test_new_coordinator_defaults(new_coordinator) -> None:
    coord = new_coordinator(SimpleNamespace())
    assert coord.fab == "000000000001"
    assert coord.entry.entry_id == "test"
    assert coord.data is None
    assert not hasattr(coord.entry, "runtime_data")
