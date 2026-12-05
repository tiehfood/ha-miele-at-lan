"""The push listener logs every request with the number of connections the
peer holds open, to tell whether a hood's drop-outs (#104) follow piled-up
connections."""
import asyncio
import logging
import socket

import aiohttp

from custom_components.miele_lan import push_listener
from custom_components.miele_lan.push_listener import MielePushListener


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_requests_are_logged_with_open_connection_count(caplog) -> None:
    async def _noop(_event) -> None:
        return None

    port = _free_port()
    listener = MielePushListener(
        our_fab="000999000001", group_id="00" * 8, group_key="00" * 64,
        host_ip="127.0.0.1", port=port, on_push=_noop, zeroconf=object(),
    )
    caplog.set_level(logging.DEBUG, logger=push_listener.__name__)

    async def _run() -> None:
        await listener._start_http()
        try:
            async with aiohttp.ClientSession() as session:
                for _ in range(2):
                    async with session.get(f"http://127.0.0.1:{port}/x") as resp:
                        assert resp.status == 204
        finally:
            await listener._runner.cleanup()

    asyncio.run(_run())

    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("listener:")]
    assert lines == ["listener: GET /x from 127.0.0.1 (open connections from it: 1)"] * 2


def test_count_rises_with_a_second_connection_and_drops_when_it_closes(caplog) -> None:
    async def _noop(_event) -> None:
        return None

    port = _free_port()
    listener = MielePushListener(
        our_fab="000999000001", group_id="00" * 8, group_key="00" * 64,
        host_ip="127.0.0.1", port=port, on_push=_noop, zeroconf=object(),
    )
    caplog.set_level(logging.DEBUG, logger=push_listener.__name__)
    url = f"http://127.0.0.1:{port}/x"

    async def _run() -> None:
        await listener._start_http()
        try:
            async with aiohttp.ClientSession() as first:
                async with first.get(url):
                    pass
                async with aiohttp.ClientSession() as second:
                    async with second.get(url):
                        pass
                await asyncio.sleep(0.05)
                async with first.get(url):
                    pass
        finally:
            await listener._runner.cleanup()

    asyncio.run(_run())

    counts = [
        int(r.getMessage().rsplit(" ", 1)[-1].rstrip(")"))
        for r in caplog.records
        if r.getMessage().startswith("listener:")
    ]
    assert counts == [1, 2, 1]
