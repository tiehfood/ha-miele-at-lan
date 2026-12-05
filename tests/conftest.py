from functools import partial

import pytest
from homeassistant.helpers import frame

from tests.support import make_coordinator


@pytest.fixture
def report_usage_ignored(monkeypatch):
    """MieleLanCoordinator leaves config_entry to DataUpdateCoordinator's
    ContextVar fallback, which calls frame.report_usage. Outside a running HA
    the frame helper is not set up and that call raises RuntimeError."""
    monkeypatch.setattr(frame, "report_usage", lambda *args, **kwargs: None)


@pytest.fixture
def new_coordinator(tmp_path, report_usage_ignored):
    """`make_coordinator` bound to this test's tmp_path as HA config dir."""
    return partial(make_coordinator, tmp_path)
