"""Light, second booster level and filter use of a hood on the old protocol (#88).

The samples are `/State.ExtendedState` reads of a DAS 4630 with the light
set from its own button (three steps) and from the Miele app. The layout is
the Miele app's: dim value at bytes 8-9, grease filter limit and hours at
16-19, charcoal filter limit and hours at 20-23, feature words at 34-35 and
37-38. A DAS 4640 sends only the first 37 bytes.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.light import ATTR_BRIGHTNESS, ColorMode
from homeassistant.components.sensor import SensorStateClass
from homeassistant.const import PERCENTAGE, EntityCategory

from custom_components.miele_lan import sensor
from custom_components.miele_lan.api import build_dop1_main_light_request
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.extended_state import (
    dop1_hood_has_booster_2,
    dop1_hood_light_dimmable,
    parse_dop1_hood_charcoal_filter_percent,
    parse_dop1_hood_grease_filter_percent,
    parse_dop1_hood_light_dim_value,
)
from custom_components.miele_lan.fan import MieleLanFan
from custom_components.miele_lan.light import MieleLanLight
from tests.support import fake_entry

BUTTON_1 = "001201010400000055550000000000000032002900B4002900000000000009000100C0131001C0000000000000000000000000000000000000000000000009000000"
BUTTON_2 = "0012010103000000AAAA0000000000000032002900B4002900000000000009000300C0131001C0000000000000000000000000000000000000000000000009000000"
BUTTON_3 = "0012010103000000FFFF0000000000000032002900B4002900000000000009000300C0131001C0000000000000000000000000000000000000000000000009000000"
APP_MINIMUM = "00120101040000000C0C0000000000000032002900B4002900000000000009000100C0131001C0000000000000000000000000000000000000000000000009000000"


def _with_u16(hex_str: str, offset: int, value: int) -> str:
    payload = bytearray(bytes.fromhex(hex_str))
    payload[offset:offset + 2] = value.to_bytes(2, "big")
    return payload.hex()


NOT_DIMMABLE = _with_u16(BUTTON_3, 34, 0xC003)
NO_BOOSTER_2 = _with_u16(BUTTON_3, 37, 0x0140)

# A second hood on the same protocol (#104), both filters at their limit.
FILTERS_AT_LIMIT = "001201000000000000000000000000000014001400B400B400000000000007000100C013000100000000000000000000000000000000000000000000000001000000"
NO_GREASE_LIMIT = _with_u16(BUTTON_1, 16, 0)
GREASE_OVERDUE = _with_u16(BUTTON_1, 18, 60)
# A DAS 4640 read (#88): ends before the second feature word, filters 11 of
# 30 and 100 of 180 hours, light at full brightness.
SHORT_37 = "001201020B000000FFFF000000000000001E000B00B4006400000000000009000100C01310"


# --- parser -----------------------------------------------------------------

def test_samples_are_66_bytes() -> None:
    assert len(bytes.fromhex(BUTTON_1)) == 66


@pytest.mark.parametrize(
    ("sample", "dim_value"),
    [(BUTTON_1, 0x5555), (BUTTON_2, 0xAAAA), (BUTTON_3, 0xFFFF), (APP_MINIMUM, 0x0C0C)],
)
def test_dim_value_follows_the_light(sample, dim_value) -> None:
    assert parse_dop1_hood_light_dim_value(sample) == dim_value


def test_feature_bits_of_the_das4630() -> None:
    assert dop1_hood_light_dimmable(BUTTON_1)
    assert dop1_hood_has_booster_2(BUTTON_1)


def test_feature_bits_can_be_absent() -> None:
    assert not dop1_hood_light_dimmable(NOT_DIMMABLE)
    assert dop1_hood_has_booster_2(NOT_DIMMABLE)
    assert dop1_hood_light_dimmable(NO_BOOSTER_2)
    assert not dop1_hood_has_booster_2(NO_BOOSTER_2)


@pytest.mark.parametrize(
    "blob",
    [
        None,
        "",
        "zz",
        "0012",
        BUTTON_1[:16],
        "0001" + BUTTON_1[4:],  # a washing machine's header
    ],
)
def test_anything_else_is_not_read(blob) -> None:
    assert parse_dop1_hood_light_dim_value(blob) is None
    assert not dop1_hood_light_dimmable(blob)
    assert not dop1_hood_has_booster_2(blob)
    assert parse_dop1_hood_grease_filter_percent(blob) is None
    assert parse_dop1_hood_charcoal_filter_percent(blob) is None


@pytest.mark.parametrize(
    ("sample", "grease", "charcoal"),
    [(BUTTON_1, 82, 23), (FILTERS_AT_LIMIT, 100, 100), (GREASE_OVERDUE, 120, 23)],
)
def test_filter_use_is_hours_over_the_limit(sample, grease, charcoal) -> None:
    assert parse_dop1_hood_grease_filter_percent(sample) == grease
    assert parse_dop1_hood_charcoal_filter_percent(sample) == charcoal


def test_a_short_blob_reads_the_fields_it_has() -> None:
    assert len(bytes.fromhex(SHORT_37)) == 37
    assert parse_dop1_hood_grease_filter_percent(SHORT_37) == 37
    assert parse_dop1_hood_charcoal_filter_percent(SHORT_37) == 56
    assert parse_dop1_hood_light_dim_value(SHORT_37) == 0xFFFF
    assert dop1_hood_light_dimmable(SHORT_37)
    assert not dop1_hood_has_booster_2(SHORT_37)


def test_a_limit_of_zero_gives_no_value_for_that_filter_only() -> None:
    assert parse_dop1_hood_grease_filter_percent(NO_GREASE_LIMIT) is None
    assert parse_dop1_hood_charcoal_filter_percent(NO_GREASE_LIMIT) == 23


def test_filter_sample_is_66_bytes() -> None:
    assert len(bytes.fromhex(FILTERS_AT_LIMIT)) == 66


# --- light write ------------------------------------------------------------

def test_main_light_write_carries_the_dim_value() -> None:
    assert build_dop1_main_light_request(True, 0x5555) == (
        "14000200" + "0201040000000000005555" + "0000"
    )


def test_main_light_off_ignores_the_dim_value() -> None:
    assert build_dop1_main_light_request(False, 0x5555) == build_dop1_main_light_request(False)


@pytest.mark.parametrize("bad", [0, -1, 0x10000])
def test_main_light_rejects_a_dim_value_out_of_range(bad) -> None:
    with pytest.raises(ValueError):
        build_dop1_main_light_request(True, bad)


# --- entities ---------------------------------------------------------------

def _coordinator(extended, *, hood_dop1=True, light=1, step=1):
    state = {"Light": light, "VentilationStep": step}
    if extended is not None:
        state["ExtendedState"] = extended
    return SimpleNamespace(
        data=SimpleNamespace(state=state),
        hood_dop1_supported=hood_dop1,
        client=SimpleNamespace(
            route="000000000001",
            set_main_light_dop1=AsyncMock(),
            set_fan_level=AsyncMock(),
            light_on=AsyncMock(),
            light_off=AsyncMock(),
        ),
        async_request_refresh=AsyncMock(),
    )


def test_fan_offers_boost_2_only_when_the_hood_reports_it() -> None:
    assert MieleLanFan(_coordinator(BUTTON_1)).preset_modes == ["1", "2", "3", "boost", "boost_2"]
    assert MieleLanFan(_coordinator(NO_BOOSTER_2)).preset_modes == ["1", "2", "3", "boost"]
    assert MieleLanFan(_coordinator(None)).preset_modes == ["1", "2", "3", "boost"]


def test_fan_reports_step_5_as_boost_2() -> None:
    assert MieleLanFan(_coordinator(BUTTON_1, step=5)).preset_mode == "boost_2"
    assert MieleLanFan(_coordinator(NO_BOOSTER_2, step=5)).preset_mode is None
    assert MieleLanFan(_coordinator(BUTTON_1, step=4)).preset_mode == "boost"


def test_fan_writes_level_5_for_boost_2() -> None:
    coord = _coordinator(BUTTON_1)
    asyncio.run(MieleLanFan(coord).async_set_preset_mode("boost_2"))
    coord.client.set_fan_level.assert_awaited_once_with(5)


@pytest.mark.parametrize(
    ("sample", "brightness"),
    [(BUTTON_1, 85), (BUTTON_2, 170), (BUTTON_3, 255), (APP_MINIMUM, 12)],
)
def test_dimmable_hood_light_reports_brightness(sample, brightness) -> None:
    light = MieleLanLight(_coordinator(sample))
    assert light.color_mode is ColorMode.BRIGHTNESS
    assert light.supported_color_modes == {ColorMode.BRIGHTNESS}
    assert light.brightness == brightness


@pytest.mark.parametrize(
    "coord",
    [
        _coordinator(NOT_DIMMABLE),
        _coordinator(None),
        _coordinator(BUTTON_1, hood_dop1=False),
    ],
)
def test_other_lights_stay_on_off(coord) -> None:
    light = MieleLanLight(coord)
    assert light.color_mode is ColorMode.ONOFF
    assert light.supported_color_modes == {ColorMode.ONOFF}
    assert light.brightness is None


def test_turn_on_with_brightness_writes_the_dim_value() -> None:
    coord = _coordinator(BUTTON_3)
    asyncio.run(MieleLanLight(coord).async_turn_on(**{ATTR_BRIGHTNESS: 85}))
    coord.client.set_main_light_dop1.assert_awaited_once_with(True, 0x5555)


def test_turn_on_without_brightness_restores_the_last_one(monkeypatch) -> None:
    monkeypatch.setattr(MieleLanLight, "async_write_ha_state", lambda self: None)
    coord = _coordinator(BUTTON_1)
    light = MieleLanLight(coord)
    light._handle_coordinator_update()
    coord.data.state.update({"Light": 2, "ExtendedState": _with_u16(BUTTON_1, 8, 0)})
    light._handle_coordinator_update()

    asyncio.run(light.async_turn_on())

    coord.client.set_main_light_dop1.assert_awaited_once_with(True, 0x5555)


def test_turn_on_without_a_known_brightness_is_full() -> None:
    coord = _coordinator(None)
    asyncio.run(MieleLanLight(coord).async_turn_on())
    coord.client.set_main_light_dop1.assert_awaited_once_with(True, 0xFFFF)


def test_turn_off_fade_out_does_not_overwrite_last_brightness(monkeypatch) -> None:
    monkeypatch.setattr(MieleLanLight, "async_write_ha_state", lambda self: None)
    coord = _coordinator(BUTTON_3)
    light = MieleLanLight(coord)
    light._handle_coordinator_update()

    asyncio.run(light.async_turn_off())
    # Hood keeps Light=1 while fading out through intermediate brightnesses.
    coord.data.state.update({"Light": 1, "ExtendedState": _with_u16(BUTTON_3, 8, 0x5454)})
    light._handle_coordinator_update()
    coord.data.state.update({"Light": 2, "ExtendedState": _with_u16(BUTTON_3, 8, 0)})
    light._handle_coordinator_update()

    coord.client.set_main_light_dop1.reset_mock()
    asyncio.run(light.async_turn_on())

    coord.client.set_main_light_dop1.assert_awaited_once_with(True, 0xFFFF)


def test_turn_off_ignores_mid_fade_push_during_refresh(monkeypatch) -> None:
    monkeypatch.setattr(MieleLanLight, "async_write_ha_state", lambda self: None)
    coord = _coordinator(BUTTON_3)
    light = MieleLanLight(coord)
    light._handle_coordinator_update()

    async def refresh_with_mid_fade() -> None:
        coord.data.state.update({"Light": 1, "ExtendedState": _with_u16(BUTTON_3, 8, 0x1E1E)})
        light._handle_coordinator_update()

    coord.async_request_refresh = AsyncMock(side_effect=refresh_with_mid_fade)
    asyncio.run(light.async_turn_off())

    coord.data.state.update({"Light": 2, "ExtendedState": _with_u16(BUTTON_3, 8, 0)})
    light._handle_coordinator_update()

    coord.client.set_main_light_dop1.reset_mock()
    asyncio.run(light.async_turn_on())

    coord.client.set_main_light_dop1.assert_awaited_once_with(True, 0xFFFF)


def test_turn_on_fade_in_does_not_overwrite_last_brightness(monkeypatch) -> None:
    monkeypatch.setattr(MieleLanLight, "async_write_ha_state", lambda self: None)
    coord = _coordinator(_with_u16(BUTTON_3, 8, 0), light=2)
    light = MieleLanLight(coord)

    asyncio.run(light.async_turn_on())
    # Hood pushes an intermediate fade-in brightness before reaching 0xFFFF.
    coord.data.state.update({"Light": 1, "ExtendedState": _with_u16(BUTTON_3, 8, 0x5151)})
    light._handle_coordinator_update()

    asyncio.run(light.async_turn_off())
    coord.data.state.update({"Light": 2, "ExtendedState": _with_u16(BUTTON_3, 8, 0)})
    light._handle_coordinator_update()

    coord.client.set_main_light_dop1.reset_mock()
    asyncio.run(light.async_turn_on())

    coord.client.set_main_light_dop1.assert_awaited_once_with(True, 0xFFFF)


def test_brightness_change_from_appliance_after_ramp_is_kept(monkeypatch) -> None:
    monkeypatch.setattr(MieleLanLight, "async_write_ha_state", lambda self: None)
    now = [100.0]
    monkeypatch.setattr("custom_components.miele_lan.light.time.monotonic", lambda: now[0])
    coord = _coordinator(_with_u16(BUTTON_3, 8, 0), light=2)
    light = MieleLanLight(coord)

    asyncio.run(light.async_turn_on())
    coord.data.state.update({"Light": 1, "ExtendedState": BUTTON_3})
    light._handle_coordinator_update()

    # User dims at the hood's own button after the turn-on ramp window passes.
    now[0] = 106.0
    coord.data.state.update({"Light": 1, "ExtendedState": BUTTON_1})
    light._handle_coordinator_update()

    asyncio.run(light.async_turn_off())
    coord.data.state.update({"Light": 2, "ExtendedState": _with_u16(BUTTON_1, 8, 0)})
    light._handle_coordinator_update()

    coord.client.set_main_light_dop1.reset_mock()
    asyncio.run(light.async_turn_on())

    coord.client.set_main_light_dop1.assert_awaited_once_with(True, 0x5555)


def test_slow_dop1_timeout_fallback_still_gets_full_settle_window(monkeypatch) -> None:
    monkeypatch.setattr(MieleLanLight, "async_write_ha_state", lambda self: None)
    now = [100.0]
    monkeypatch.setattr("custom_components.miele_lan.light.time.monotonic", lambda: now[0])
    coord = _coordinator(BUTTON_3)
    light = MieleLanLight(coord)
    light._handle_coordinator_update()

    async def slow_dop1_failure(*_args) -> None:
        now[0] += 10.0  # simulate a 10 s Dop1 write timeout before /State fallback
        raise TimeoutError("timed out")

    async def refresh_mid_fade() -> None:
        coord.data.state.update({"Light": 1, "ExtendedState": _with_u16(BUTTON_3, 8, 0x5454)})
        light._handle_coordinator_update()

    coord.client.set_main_light_dop1 = AsyncMock(side_effect=slow_dop1_failure)
    coord.async_request_refresh = AsyncMock(side_effect=refresh_mid_fade)

    asyncio.run(light.async_turn_off())

    # Still within 5 s after the /State fallback finished at t=110.0.
    now[0] = 113.0
    coord.data.state.update({"Light": 1, "ExtendedState": _with_u16(BUTTON_3, 8, 0x1E1E)})
    light._handle_coordinator_update()

    coord.data.state.update({"Light": 2, "ExtendedState": _with_u16(BUTTON_3, 8, 0)})
    light._handle_coordinator_update()

    coord.client.set_main_light_dop1 = AsyncMock()
    asyncio.run(light.async_turn_on())
    coord.client.set_main_light_dop1.assert_awaited_once_with(True, 0xFFFF)


def test_non_dimmable_and_non_dop1_lights_are_unaffected(monkeypatch) -> None:
    monkeypatch.setattr(MieleLanLight, "async_write_ha_state", lambda self: None)

    # Non-Dop1 light (oven, coffee machine, wine cabinet, or protocol 3/4 hood).
    non_dop1 = _coordinator(BUTTON_1, hood_dop1=False, light=2)
    other_light = MieleLanLight(non_dop1)
    asyncio.run(other_light.async_turn_on())
    non_dop1.data.state["Light"] = 1
    other_light._handle_coordinator_update()
    asyncio.run(other_light.async_turn_off())
    non_dop1.data.state["Light"] = 2
    other_light._handle_coordinator_update()
    non_dop1.client.light_on.assert_awaited_once()
    non_dop1.client.light_off.assert_awaited_once()
    non_dop1.client.set_main_light_dop1.assert_not_awaited()

    # Protocol-2 hood without dimmable flag stays full-brightness on/off.
    fixed_hood = _coordinator(NOT_DIMMABLE, light=2)
    fixed_light = MieleLanLight(fixed_hood)
    asyncio.run(fixed_light.async_turn_on())
    fixed_hood.data.state["Light"] = 1
    fixed_light._handle_coordinator_update()
    asyncio.run(fixed_light.async_turn_off())
    fixed_hood.data.state["Light"] = 2
    fixed_light._handle_coordinator_update()
    fixed_hood.client.set_main_light_dop1.reset_mock()
    asyncio.run(fixed_light.async_turn_on())
    fixed_hood.client.set_main_light_dop1.assert_awaited_once_with(True, 0xFFFF)


# --- filter sensors -----------------------------------------------------------

FILTER_KEYS = ("grease_filter", "charcoal_filter")


@pytest.fixture
def filter_sensors(new_coordinator):
    async def build(extended="", *, protocol=2, device_type=MieleAppliance.HOOD):
        state = {"Status": 5, "Light": 1, "VentilationStep": 1}
        if extended is not None:
            state["ExtendedState"] = extended
        coord = new_coordinator(
            SimpleNamespace(route="000000000001", host="192.0.2.1"),
            entry=fake_entry(),
            ident={"device_type": int(device_type), "protocol_version": protocol},
            state=state,
            publish=True,
            register="hood",
        )
        out = []
        await sensor.async_setup_entry(coord.hass, coord.entry, out.extend)
        by_key = {
            e.unique_id.removeprefix("000000000001_"): e
            for e in out
            if e.unique_id.removeprefix("000000000001_") in FILTER_KEYS
        }
        return coord, by_key

    return build


async def _noop():
    return None


def _restore(monkeypatch, entity, value) -> None:
    async def _last():
        return SimpleNamespace(native_value=value)

    monkeypatch.setattr(entity, "async_get_last_sensor_data", _last)
    # Skip the registry and state-machine plumbing, only the restore step matters.
    monkeypatch.setattr(
        sensor.MieleLanSensor, "async_added_to_hass", lambda self: _noop(), raising=False
    )


@pytest.mark.asyncio
async def test_protocol_2_hood_gets_both_filter_sensors(filter_sensors) -> None:
    _, by_key = await filter_sensors(BUTTON_1)
    assert set(by_key) == set(FILTER_KEYS)
    grease, charcoal = by_key["grease_filter"], by_key["charcoal_filter"]
    assert isinstance(grease, sensor.MieleLanHoodFilterSensor)
    assert (grease.native_value, charcoal.native_value) == (82, 23)
    for entity in (grease, charcoal):
        assert entity.translation_key in FILTER_KEYS
        assert entity.native_unit_of_measurement == PERCENTAGE
        assert entity.state_class is SensorStateClass.MEASUREMENT
        assert entity.entity_category is EntityCategory.DIAGNOSTIC
        assert entity.device_class is None
        assert entity.entity_registry_enabled_default


@pytest.mark.asyncio
async def test_short_blob_gives_filter_values(filter_sensors) -> None:
    _, by_key = await filter_sensors(SHORT_37)
    assert (by_key["grease_filter"].native_value, by_key["charcoal_filter"].native_value) == (37, 56)


@pytest.mark.asyncio
async def test_filter_sensors_exist_with_an_empty_blob_at_setup(filter_sensors) -> None:
    coord, by_key = await filter_sensors("")
    assert set(by_key) == set(FILTER_KEYS)
    assert by_key["grease_filter"].native_value is None
    coord._data.state["ExtendedState"] = FILTERS_AT_LIMIT
    assert by_key["grease_filter"].native_value == 100


@pytest.mark.parametrize(
    ("extended", "protocol", "device_type"),
    [
        (None, 2, MieleAppliance.HOOD),
        (BUTTON_1, 4, MieleAppliance.HOOD),
        (BUTTON_1, 2, MieleAppliance.WASHING_MACHINE),
    ],
)
@pytest.mark.asyncio
async def test_no_filter_sensors_elsewhere(filter_sensors, extended, protocol, device_type) -> None:
    _, by_key = await filter_sensors(extended, protocol=protocol, device_type=device_type)
    assert by_key == {}


@pytest.mark.parametrize("blob", ["", BUTTON_1[:46], "0001" + BUTTON_1[4:]])
@pytest.mark.asyncio
async def test_filter_value_is_kept_without_a_hood_blob(filter_sensors, blob) -> None:
    coord, by_key = await filter_sensors(BUTTON_1)
    grease, charcoal = by_key["grease_filter"], by_key["charcoal_filter"]
    assert (grease.native_value, charcoal.native_value) == (82, 23)
    coord._data.state["ExtendedState"] = blob
    assert (grease.native_value, charcoal.native_value) == (82, 23)


@pytest.mark.asyncio
async def test_a_limit_of_zero_clears_the_kept_value(filter_sensors) -> None:
    coord, by_key = await filter_sensors(BUTTON_1)
    grease, charcoal = by_key["grease_filter"], by_key["charcoal_filter"]
    assert grease.native_value == 82
    coord._data.state["ExtendedState"] = NO_GREASE_LIMIT
    assert (grease.native_value, charcoal.native_value) == (None, 23)
    coord._data.state["ExtendedState"] = ""
    assert grease.native_value is None


@pytest.mark.asyncio
async def test_restored_value_is_used_until_a_hood_blob_arrives(filter_sensors, monkeypatch) -> None:
    coord, by_key = await filter_sensors("")
    grease = by_key["grease_filter"]
    _restore(monkeypatch, grease, 64)
    await grease.async_added_to_hass()
    assert grease.native_value == 64
    coord._data.state["ExtendedState"] = BUTTON_1
    assert grease.native_value == 82


@pytest.mark.asyncio
async def test_a_limit_of_zero_overrides_the_restored_value(filter_sensors, monkeypatch) -> None:
    coord, by_key = await filter_sensors("")
    grease = by_key["grease_filter"]
    _restore(monkeypatch, grease, 64)
    await grease.async_added_to_hass()
    coord._data.state["ExtendedState"] = NO_GREASE_LIMIT
    assert grease.native_value is None


@pytest.mark.asyncio
async def test_a_restored_non_number_is_ignored(filter_sensors, monkeypatch) -> None:
    _, by_key = await filter_sensors("")
    grease = by_key["grease_filter"]
    _restore(monkeypatch, grease, "unknown")
    await grease.async_added_to_hass()
    assert grease.native_value is None
