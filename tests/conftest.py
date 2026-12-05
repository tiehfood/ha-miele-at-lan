from functools import partial

import pytest

from tests.support import make_coordinator


@pytest.fixture
def new_coordinator(tmp_path):
    """`make_coordinator` bound to this test's tmp_path as HA config dir."""
    return partial(make_coordinator, tmp_path)
