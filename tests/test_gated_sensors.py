"""Cycle sensors gated on Status keep their own label rule per sensor."""
from types import SimpleNamespace

import pytest

from custom_components.miele_lan.sensor import SENSOR_TYPES


def _description(key: str):
    return next(d.description for d in SENSOR_TYPES if d.description.key == key)


def _drying_step(key: str, protocol, status: int, step: int):
    data = SimpleNamespace(
        ident={"protocol_version": protocol}, state={"Status": status, "DryingStep": step}
    )
    return _description(key).data_value_fn(data)


@pytest.mark.parametrize("protocol", [3, 4])
def test_hygiene_dry_reads_through_the_gate(protocol) -> None:
    assert _drying_step("drying_step", protocol, 5, 7) == "hygiene_dry"
    assert _drying_step("drying_step", protocol, 1, 7) is None
    assert _drying_step("drying_step_raw", protocol, 1, 7) == "hygiene_dry"


def test_unmapped_drying_step_reads_its_number() -> None:
    assert _drying_step("drying_step", 4, 5, 42) == "42"
    assert _description("drying_step").value_fn({"Status": 5, "DryingStep": 42}) == "42"


@pytest.mark.parametrize("key", ["program_type", "program_type_raw"])
def test_unmapped_program_type_reads_unknown(key) -> None:
    value = _description(key).value_fn({"Status": 5, "ProgramType": 42})
    assert value == "unknown"
    assert value in _description(key).options


def test_program_type_is_hidden_while_idle() -> None:
    assert _description("program_type").value_fn({"Status": 1, "ProgramType": 1}) is None
    assert _description("program_type_raw").value_fn({"Status": 1, "ProgramType": 1}) == "own_program"
