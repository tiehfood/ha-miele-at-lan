"""The log line for a push listener that cannot bind its port says what to do.

It used to tell the user to reconfigure the entry with another port, which
nothing in the integration offers.
"""
import asyncio
import errno
import logging

import custom_components.miele_lan as miele_lan
from tests.test_static_ip_appliances import LISTED, LISTED_IP, _Entry, _Listener, _Setup


def test_bind_failure_log_says_how_to_fix_it(monkeypatch, caplog) -> None:
    setup = _Setup(monkeypatch, answers={(LISTED, LISTED_IP)})
    _Listener.start_error = OSError(errno.EADDRINUSE, "address already in use")
    entry = _Entry(devices=[LISTED], static_ips={LISTED: LISTED_IP})

    with caplog.at_level(logging.ERROR, logger=miele_lan.__name__):
        assert asyncio.run(setup.run(entry)) is False

    (record,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    message = record.getMessage()
    assert "port 18082" in message
    assert "Another program on this host is using the port" in message
    assert "free it, or switch off 'Push updates' under Configure and reload Miele@LAN" in message
    assert "reconfigur" not in message.lower()
    assert _Listener.started == []
    assert entry.runtime_data.listener is None
