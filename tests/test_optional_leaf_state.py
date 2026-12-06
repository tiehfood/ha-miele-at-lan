"""The answer classes and miss counting shared by the optional DOP2 reads."""
from __future__ import annotations

import aiohttp
import pytest

from custom_components.miele_lan.coordinator import (
    LEAF_MAX_MISSES,
    LeafState,
    ReadOutcome,
    classify_read,
)


@pytest.mark.parametrize(
    ("result", "outcome"),
    [
        ((200, b"\x00\x04"), ReadOutcome.OK),
        ((200, b""), ReadOutcome.OK),
        ((204, b""), ReadOutcome.OTHER),
        ((403, b""), ReadOutcome.UNSUPPORTED),
        ((404, b""), ReadOutcome.UNSUPPORTED),
        ((500, b""), ReadOutcome.EMPTY_500),
        ((500, b'{"Error": 20660}'), ReadOutcome.OTHER),
        (TimeoutError(), ReadOutcome.OTHER),
        (aiohttp.ClientError(), ReadOutcome.OTHER),
    ],
    ids=["200", "200-empty", "204", "403", "404", "500-empty", "500-body", "timeout", "client-error"],
)
def test_classify_read(result, outcome: ReadOutcome) -> None:
    assert classify_read(result) is outcome


def test_misses_before_the_first_answer_stop_the_leaf() -> None:
    leaf = LeafState()
    for _ in range(LEAF_MAX_MISSES - 1):
        leaf.miss()
    assert not leaf.stopped
    leaf.miss()
    assert leaf.stopped
    assert LEAF_MAX_MISSES == 3


def test_misses_after_an_answer_are_not_counted() -> None:
    leaf = LeafState(answered=True)
    for _ in range(LEAF_MAX_MISSES + 1):
        leaf.miss()
    assert leaf.misses == 0
    assert not leaf.stopped


@pytest.mark.parametrize("answered", [False, True])
def test_unsupported_stops_the_leaf(answered: bool) -> None:
    leaf = LeafState(answered=answered)
    leaf.unsupported()
    assert leaf.stopped
    assert leaf.misses == LEAF_MAX_MISSES
