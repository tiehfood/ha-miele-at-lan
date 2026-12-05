"""A /State push merged while the poll's GET is in flight must survive the poll.

The poll answer can predate the push (the appliance answered before the
change, the push for the change arrived while the answer was on its way), so
storing it as a full replace lost the push until the next poll: a wrong status
for up to a poll interval and possibly a second 'finished' transition.
"""
import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.push_listener import PushEvent

FAB = "000000000001"


def _event(content, *, fab=FAB, resource=None) -> PushEvent:
    return PushEvent(
        peer_fab=fab, resource=resource or f"/Devices/{fab}/State/",
        content=content, host_name=None, raw_plain="",
    )


@pytest.fixture
def make(new_coordinator):
    def build(get_state, *, request=None, state=None):
        async def no_answer(*a, **k):
            return (200, b"{}")

        client = SimpleNamespace(get_state=get_state, request=request or no_answer)
        coord = new_coordinator(
            client, FAB,
            ident={"device_type": int(MieleAppliance.OVEN), "protocol_version": 4},
            state={"Status": 5} if state is None else state,
            publish=True,
        )
        coord._ident_loaded = True
        return coord

    return build


@pytest.mark.asyncio
async def test_push_during_get_survives_the_poll(make) -> None:
    holder = {}

    async def get_state():
        holder["c"].apply_push(_event({"Status": 7}))
        return {"Status": 5}

    coord = holder["c"] = make(get_state)

    data = await coord._async_update_data()

    assert data.state["Status"] == 7
    assert coord._pushed_during_poll is None


@pytest.mark.asyncio
async def test_state_is_poll_overlaid_with_pushes_later_one_wins(make) -> None:
    holder = {}

    async def get_state():
        holder["c"].apply_push(_event({"Status": 7, "RemainingTime": [0, 30]}))
        holder["c"].apply_push(_event({"Status": 9}))
        return {"Status": 5, "RemainingTime": [0, 31], "ProgramID": 13, "Light": 2}

    coord = holder["c"] = make(get_state, state={"Status": 5, "Stale": 1})

    data = await coord._async_update_data()

    assert data.state == {
        "Status": 9, "RemainingTime": [0, 30], "ProgramID": 13, "Light": 2,
    }
    assert coord.push_count == 2


@pytest.mark.asyncio
async def test_push_after_get_returned_is_kept(make) -> None:
    holder = {}

    async def get_state():
        return {"Status": 5}

    async def request(*a, **k):
        holder["c"].apply_push(_event({"Status": 7}))
        return (200, b"{}")

    coord = holder["c"] = make(get_state, request=request)

    data = await coord._async_update_data()

    assert data.state["Status"] == 7
    assert coord._pushed_during_poll is None


@pytest.mark.asyncio
async def test_push_between_polls_is_kept_until_next_poll(make) -> None:
    async def get_state():
        return {"Status": 5}

    coord = make(get_state)
    await coord._async_update_data()

    coord.apply_push(_event({"Status": 7}))

    assert coord._pushed_during_poll is None
    assert coord.data.state["Status"] == 7


@pytest.mark.asyncio
async def test_poll_without_push_replaces_state_wholesale(make) -> None:
    async def get_state():
        return {"Status": 1}

    coord = make(get_state, state={"Status": 5, "Gone": True})
    coord.apply_push(_event({"FromPush": 3}))

    data = await coord._async_update_data()

    assert data.state == {"Status": 1}


@pytest.mark.parametrize("ever_succeeded", [True, False])
@pytest.mark.asyncio
async def test_get_state_failure_keeps_pushed_value(make, ever_succeeded) -> None:
    holder = {"fail": True}

    async def get_state():
        if holder["fail"]:
            holder["c"].apply_push(_event({"Status": 7}))
            raise TimeoutError
        return {"Status": 1}

    coord = holder["c"] = make(get_state)
    coord._poll_ever_succeeded = ever_succeeded

    if ever_succeeded:
        data = await coord._async_update_data()
        assert data.state["Status"] == 7
    else:
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()
    assert coord._data.state["Status"] == 7
    assert coord._consecutive_poll_failures == 1
    assert coord._pushed_during_poll is None

    holder["fail"] = False
    data = await coord._async_update_data()

    assert data.state == {"Status": 1}


@pytest.mark.asyncio
async def test_cancelled_get_state_resets_the_buffer(make) -> None:
    async def get_state():
        raise asyncio.CancelledError

    coord = make(get_state)

    with pytest.raises(asyncio.CancelledError):
        await coord._async_update_data()

    assert coord._pushed_during_poll is None


@pytest.mark.parametrize(
    "event",
    [
        _event({"Status": 7}, resource=f"/Devices/{FAB}/Ident/"),
        _event({"Status": 7}, fab="000000000002"),
        _event({}),
        _event(None),
        _event([{"Status": 7}]),
    ],
    ids=["ident", "foreign_fab", "empty", "none", "non_dict"],
)
@pytest.mark.asyncio
async def test_pushes_that_do_not_merge_are_not_buffered(make, event) -> None:
    holder = {}

    async def get_state():
        holder["c"].apply_push(event)
        holder["seen"] = dict(holder["c"]._pushed_during_poll)
        return {"Status": 5}

    coord = holder["c"] = make(get_state)

    data = await coord._async_update_data()

    assert holder["seen"] == {}
    assert data.state == {"Status": 5}
