"""Interval-average power derived from DOP2 current-programme energy."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.const import EntityCategory, UnitOfPower
from homeassistant.helpers import entity_registry as er

from custom_components.miele_lan import sensor as sensor_mod
from custom_components.miele_lan.const import (
    DISHWASHER_FAMILY,
    DOMAIN,
    DRYER_TYPES,
    WASHER_TYPES,
    MieleAppliance,
)
from custom_components.miele_lan.coordinator import (
    AVERAGE_POWER_STALE_AFTER,
    MieleLanCoordinator,
    MieleLanData,
)
from custom_components.miele_lan.dop2 import parse_global_device_context
from tests.support import fake_entry, fixture_bytes, run_unloads

FAB = "000000000001"
AVERAGE_POWER_ID = f"{FAB}_dop2_average_power"


def _coordinator() -> MieleLanCoordinator:
    coord = MieleLanCoordinator.__new__(MieleLanCoordinator)
    coord._data = MieleLanData()
    coord._average_power_sample = None
    return coord


def _sample(coord: MieleLanCoordinator, energy_wh, now: float) -> dict:
    context = {} if energy_wh is ... else {"current_energy_wh": energy_wh}
    coord._update_average_power(context, now)
    return context


def test_counter_changes_use_the_actual_elapsed_time() -> None:
    coord = _coordinator()
    first = _sample(coord, 37, 100.0)
    assert first["average_power_w"] is None
    assert first["average_power_calculated_at"] is None

    second = _sample(coord, 381, 160.0)
    assert second["average_power_w"] == 20640.0
    assert second["average_power_period_s"] == 60.0
    assert second["average_power_calculated_at"] == 160.0

    # 65, not an assumed 60 seconds.
    third = _sample(coord, 430, 225.0)
    assert third["average_power_w"] == 2713.8
    assert third["average_power_period_s"] == 65.0


def test_unchanged_counter_holds_briefly_then_zeroes_and_rebases() -> None:
    coord = _coordinator()
    _sample(coord, 381, 100.0)
    calculated = _sample(coord, 430, 160.0)
    assert calculated["average_power_w"] == 2940.0

    # One short unchanged reading may just be integer-Wh quantisation.
    held = _sample(coord, 430, 220.0)
    assert held["average_power_w"] == 2940.0
    assert held["average_power_period_s"] == 60.0
    assert held["average_power_calculated_at"] == 160.0

    zero = _sample(coord, 430, 280.0)
    assert zero["average_power_w"] == 0.0
    assert zero["average_power_period_s"] == 120.0
    assert zero["average_power_calculated_at"] == 280.0

    # The zero rebased the sample: this is 1 Wh over 60 seconds, not over
    # the whole period since the original 430 Wh reading.
    incremented = _sample(coord, 431, 340.0)
    assert incremented["average_power_w"] == 60.0
    assert incremented["average_power_period_s"] == 60.0


def test_unchanged_counter_can_establish_zero_without_a_prior_average() -> None:
    coord = _coordinator()
    _sample(coord, 381, 100.0)
    assert _sample(coord, 381, 160.0)["average_power_w"] is None
    zero = _sample(coord, 381, 220.0)
    assert zero["average_power_w"] == 0.0
    assert zero["average_power_period_s"] == 120.0


def test_an_increase_after_unchanged_samples_uses_the_whole_interval() -> None:
    coord = _coordinator()
    _sample(coord, 37, 100.0)
    _sample(coord, 38, 160.0)
    _sample(coord, 38, 220.0)  # held, before the zero threshold
    result = _sample(coord, 39, 280.0)
    assert result["average_power_w"] == 30.0
    assert result["average_power_period_s"] == 120.0


def test_a_reset_establishes_a_new_baseline_without_negative_power() -> None:
    coord = _coordinator()
    _sample(coord, 19, 0.0)
    assert _sample(coord, 855, 60.0)["average_power_w"] == 50160.0
    reset = _sample(coord, 0, 120.0)
    assert reset["average_power_w"] is None
    assert reset["average_power_period_s"] is None
    assert _sample(coord, 19, 180.0)["average_power_w"] is None
    assert _sample(coord, 37, 240.0)["average_power_w"] == 1080.0


def test_a_stale_baseline_cannot_span_time_between_programmes() -> None:
    coord = _coordinator()
    _sample(coord, 37, 0.0)
    assert _sample(coord, 381, AVERAGE_POWER_STALE_AFTER + 1)["average_power_w"] is None
    assert _sample(coord, 430, AVERAGE_POWER_STALE_AFTER + 61)["average_power_w"] == 2940.0


@pytest.mark.parametrize("invalid", [None, True, "381"])
def test_a_missing_or_invalid_counter_discards_the_baseline(invalid) -> None:
    coord = _coordinator()
    _sample(coord, 37, 100.0)
    context = _sample(coord, invalid, 160.0)
    assert context["average_power_w"] is None
    assert _sample(coord, 381, 220.0)["average_power_w"] is None


def test_zero_elapsed_time_produces_no_value() -> None:
    coord = _coordinator()
    _sample(coord, 37, 100.0)
    assert _sample(coord, 381, 100.0)["average_power_w"] is None


def test_a_three_minute_gap_with_jitter_keeps_the_baseline() -> None:
    """The live WCI660 produced a valid reading just over 180 seconds."""
    coord = _coordinator()
    _sample(coord, 168, 100.0)
    result = _sample(coord, 169, 281.0)
    assert result["average_power_w"] == 19.9
    assert result["average_power_period_s"] == 181.0


def _def(key: str) -> sensor_mod.MieleLanDeviceContextSensorDef:
    return next(d for d in sensor_mod.DEVICE_CONTEXT_SENSORS if d.description.key == key)


def _entity(coord) -> sensor_mod.MieleLanAveragePowerSensor:
    return sensor_mod.MieleLanAveragePowerSensor(
        coord, _def("dop2_average_power").description,
    )


def test_average_power_sensor_definition() -> None:
    definition = _def("dop2_average_power")
    description = definition.description
    assert set(definition.types) == {
        *DISHWASHER_FAMILY, *WASHER_TYPES, *DRYER_TYPES, MieleAppliance.WASHER_DRYER,
    }
    assert description.translation_key == "average_power"
    assert description.native_unit_of_measurement == UnitOfPower.WATT
    assert description.device_class == sensor_mod.SensorDeviceClass.POWER
    assert description.state_class == sensor_mod.SensorStateClass.MEASUREMENT
    assert description.entity_category == EntityCategory.DIAGNOSTIC


@pytest.mark.asyncio
async def test_average_power_entity_expires_and_exposes_its_interval(
    new_coordinator, monkeypatch
) -> None:
    context = {
        "average_power_w": 2940.0,
        "average_power_period_s": 60.0,
        "average_power_calculated_at": 1000.0,
    }
    coord = new_coordinator(
        SimpleNamespace(route=FAB), FAB, device_context=context, publish=True,
    )
    entity = _entity(coord)
    monkeypatch.setattr(sensor_mod.time, "monotonic", lambda: 1060.0)
    assert entity.native_value == 2940.0
    assert entity.available
    assert entity.extra_state_attributes == {"averaging_period_seconds": 60}

    monkeypatch.setattr(
        sensor_mod.time, "monotonic", lambda: 1000.0 + AVERAGE_POWER_STALE_AFTER + 1,
    )
    assert entity.native_value is None
    assert not entity.available
    assert entity.extra_state_attributes == {}


@pytest.mark.asyncio
async def test_confirmed_off_is_zero_even_when_the_last_calculation_is_stale(
    new_coordinator, monkeypatch
) -> None:
    context = {
        "average_power_w": 358.6,
        "average_power_period_s": 60.0,
        "average_power_calculated_at": 1000.0,
    }
    coord = new_coordinator(
        SimpleNamespace(route=FAB),
        FAB,
        state={"Status": 1},
        device_context=context,
        publish=True,
    )
    entity = _entity(coord)
    monkeypatch.setattr(
        sensor_mod.time, "monotonic", lambda: 1000.0 + AVERAGE_POWER_STALE_AFTER + 1,
    )
    assert entity.native_value == 0.0
    assert entity.available
    assert entity.extra_state_attributes == {}

    # A confirmed Off value must not hide an actual coordinator failure.
    coord.last_update_success = False
    assert not entity.available


@pytest.mark.asyncio
async def test_switching_back_on_does_not_restore_the_previous_wash_average(
    new_coordinator, monkeypatch
) -> None:
    coord = new_coordinator(
        SimpleNamespace(route=FAB),
        FAB,
        ident={"device_type": int(MieleAppliance.WASHING_MACHINE)},
        state={"Status": 5},
        publish=True,
    )
    entity = _entity(coord)
    monkeypatch.setattr(sensor_mod.time, "monotonic", lambda: 100.0)

    _sample(coord, 37, 100.0)
    coord._data.device_context = _sample(coord, 381, 160.0)
    assert entity.native_value == 20640.0

    coord._set_state({"Status": 1})
    assert entity.native_value == 0.0
    assert coord._average_power_sample is None
    assert coord._data.device_context["average_power_w"] is None

    # A DOP2 answer already in flight when Off arrived cannot recreate it.
    late_answer = _sample(coord, 381, 220.0)
    assert late_answer["average_power_w"] is None
    assert coord._average_power_sample is None

    coord._set_state({"Status": 2})
    assert entity.native_value is None
    assert entity.available

    assert _sample(coord, 40, 280.0)["average_power_w"] is None
    assert _sample(coord, 60, 340.0)["average_power_w"] == 1200.0


@pytest.mark.asyncio
async def test_no_calculation_is_unknown_rather_than_unavailable(new_coordinator) -> None:
    coord = new_coordinator(
        SimpleNamespace(route=FAB),
        FAB,
        device_context={
            "current_energy_wh": 37,
            "average_power_w": None,
            "average_power_period_s": None,
            "average_power_calculated_at": None,
        },
        publish=True,
    )
    entity = _entity(coord)
    assert entity.native_value is None
    assert entity.available
    assert entity.extra_state_attributes == {}


@pytest.mark.asyncio
async def test_late_creation_requires_evidence_of_the_energy_counter(new_coordinator) -> None:
    coord = new_coordinator(
        SimpleNamespace(route=FAB, wake=AsyncMock()),
        FAB,
        ident={"device_type": int(MieleAppliance.WASHING_MACHINE)},
        publish=True,
    )

    def average_entities(fixture: str):
        coord._data.device_context = parse_global_device_context(fixture_bytes(fixture))
        created = {
            d.description.key
            for d in sensor_mod.DEVICE_CONTEXT_SENSORS
            if d.description.key != sensor_mod.AVERAGE_POWER
        }
        return [
            entity for entity in sensor_mod._new_late_entities(coord, created)
            if entity.unique_id == AVERAGE_POWER_ID
        ]

    assert average_entities("wej885_dop2_1585.hex") == []
    [entity] = average_entities("wci660_dop2_1585_running.hex")
    assert isinstance(entity, sensor_mod.MieleLanAveragePowerSensor)
    assert entity.native_value is None  # a second sample is still needed
    assert entity.available


@pytest.mark.asyncio
async def test_registered_sensor_reappears_without_restoring_a_stale_value(new_coordinator) -> None:
    client = SimpleNamespace(wake=AsyncMock(return_value={}), route=FAB)
    unloads = []
    entry = fake_entry("e", unloads)
    coord = new_coordinator(
        client, FAB,
        entry=entry,
        ident={"device_type": int(MieleAppliance.WASHING_MACHINE)},
        device_context={},
        publish=True,
        register=FAB,
    )
    er.async_get(coord.hass).async_get_or_create("sensor", DOMAIN, AVERAGE_POWER_ID)
    batches = []
    try:
        await sensor_mod.async_setup_entry(coord.hass, entry, batches.append)
        entity = next(e for e in batches[0] if e.unique_id == AVERAGE_POWER_ID)
        assert isinstance(entity, sensor_mod.MieleLanAveragePowerSensor)
        assert entity.native_value is None
        assert entity.available
    finally:
        run_unloads(unloads)
        coord._async_unsub_refresh()
