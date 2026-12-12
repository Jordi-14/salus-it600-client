"""Altech SQ800 commands, based on issue #76 and upstream pyit600 PR #55.

These are synthetic protocol fixtures using the diagnostic values from #76.
The original diagnostics flatten the sections; this is not a raw wire capture.
"""

import copy
import json

import pytest

from salus_it600 import device_models
from salus_it600.const import (
    HVAC_MODE_AUTO,
    HVAC_MODE_COOL,
    HVAC_MODE_HEAT,
    HVAC_MODE_OFF,
    PRESET_ECO,
    PRESET_FOLLOW_SCHEDULE,
    PRESET_OFF,
    PRESET_PERMANENT_HOLD,
)
from salus_it600.exceptions import IT600ValidationError
from salus_it600.parsers.climate import parse_climate_device
from tests.test_gateway_request import FakeSession, make_gateway


def altech_status(*, hold=2, mode=4, fan=5):
    """Return an anonymized thermostat with the reported 19–31 °C limits."""
    status = {
        "status": "success",
        "data": {"UniID": "altech-1", "Endpoint": 1, "DeviceType": 100},
        "DeviceL": {"ModelIdentifier_i": "ALTHRSQ800WRF"},
        "sZDO": {"FirmwareVersion": "00000013"},
        "sZDOInfo": {"OnlineStatus_i": 1},
        "sTherS": {
            "LocalTemperature_x100": 1900,
            "HeatingSetpoint_x100": 450 if hold == 7 else 1900,
            "CoolingSetpoint_x100": 2400,
            "MinHeatSetpoint_x100": 1900, "MaxHeatSetpoint_x100": 3100,
            "MinCoolSetpoint_x100": 1900, "MaxCoolSetpoint_x100": 3100,
            "SystemMode": mode, "RunningState": 0,
        },
        "sComm": {"HoldType": hold},
        "sTherUIS": {"LockKey": 0},
    }
    if fan is not None:
        status["sFanS"] = {"FanMode": fan}
    return status


def gateway_with(status):
    session = FakeSession({"status": "success", "id": [{"status": "success"}]})
    gateway = make_gateway(session)
    device = parse_climate_device(status)
    assert device is not None
    gateway._climate_devices[device.unique_id] = device
    return gateway, session


def payload(session):
    item = json.loads(session.post_calls[-1][1]["data"])["id"][0]
    assert item.pop("data") == {"UniID": "altech-1", "Endpoint": 1, "DeviceType": 100}
    assert "sIT600TH" not in item
    return item


@pytest.mark.parametrize("model,expected", [
    ("ALTHRSQ800WRF", True), ("althrsq800wrf", True),
    ("SQ610RF", False), ("FC600", False), ("SQ800", False), (None, False),
])
def test_model_gate_is_specific(model, expected):
    assert device_models.is_altech_model(model) is expected
    assert device_models.is_fan_coil_model("ALTHRSQ800WRF") is False


def test_standby_reading_preserves_the_reported_value_and_normal_limits():
    device = parse_climate_device(altech_status(hold=7))
    assert device.hvac_mode == HVAC_MODE_OFF
    assert device.hvac_action == "off"
    assert device.target_temperature == 4.5
    assert (device.min_temp, device.max_temp) == (19.0, 31.0)
    assert HVAC_MODE_OFF in device.hvac_modes


@pytest.mark.parametrize("fan", [None, "unknown", 4, True, False])
def test_missing_or_unrecognized_fan_does_not_invent_fan_controls(fan):
    device = parse_climate_device(altech_status(mode=3, fan=fan))
    assert device.hvac_mode == HVAC_MODE_COOL
    assert device.target_temperature == 24.0
    assert device.supports_cooling
    assert not device.supports_fan
    assert device.fan_modes is None
    assert device.fan_mode is None


def test_reported_fan_keeps_existing_controls():
    device = parse_climate_device(altech_status(fan=2))
    assert device.supports_fan
    assert device.fan_mode == "Medium"


@pytest.mark.parametrize("preset,hold", [
    (PRESET_PERMANENT_HOLD, 2), (PRESET_FOLLOW_SCHEDULE, 0), (PRESET_ECO, 10),
])
async def test_presets_use_scomm(preset, hold):
    gateway, session = gateway_with(altech_status())
    await gateway.set_climate_device_preset("altech-1", preset)
    assert payload(session) == {"sComm": {"SetHoldType": hold}}


@pytest.mark.parametrize("mode,system_mode", [
    (HVAC_MODE_HEAT, 4), (HVAC_MODE_COOL, 3), (HVAC_MODE_AUTO, 1),
])
async def test_leaving_standby_sets_mode_and_clears_hold(mode, system_mode):
    gateway, session = gateway_with(altech_status(hold=7))
    await gateway.set_climate_device_mode("altech-1", mode)
    assert payload(session) == {
        "sTherS": {"SetSystemMode": system_mode}, "sComm": {"SetHoldType": 2},
    }


@pytest.mark.parametrize("hold", [0, 2, 10])
async def test_active_mode_change_preserves_schedule_or_eco(hold):
    gateway, session = gateway_with(altech_status(hold=hold))
    await gateway.set_climate_device_mode("altech-1", HVAC_MODE_COOL)
    assert payload(session) == {"sTherS": {"SetSystemMode": 3}}


async def test_off_preset_writes_system_mode_zero_like_the_altech_app():
    gateway, session = gateway_with(altech_status())
    await gateway.set_climate_device_preset("altech-1", PRESET_OFF)
    assert payload(session) == {"sTherS": {"SetSystemMode": 0}}


async def test_direct_off_writes_system_mode_zero_like_the_altech_app():
    gateway, session = gateway_with(altech_status())
    await gateway.set_climate_device_mode("altech-1", HVAC_MODE_OFF)
    assert payload(session) == {"sTherS": {"SetSystemMode": 0}}


def test_system_mode_zero_reads_as_off_without_standby():
    device = parse_climate_device(altech_status(hold=0, mode=0))
    assert device.hvac_mode == HVAC_MODE_OFF
    assert device.hvac_action == "off"


@pytest.mark.parametrize("mode,key", [
    (4, "SetHeatingSetpoint_x100"), (3, "SetCoolingSetpoint_x100"),
])
async def test_temperature_uses_active_sthers_setpoint(mode, key):
    gateway, session = gateway_with(altech_status(mode=mode))
    await gateway.set_climate_device_temperature("altech-1", 21.5)
    assert payload(session) == {"sTherS": {key: 2150}}


async def test_standby_target_is_not_a_valid_normal_write():
    gateway, session = gateway_with(altech_status(hold=7))
    with pytest.raises(IT600ValidationError):
        await gateway.set_climate_device_temperature("altech-1", 4.5)
    assert not session.post_calls


def test_other_thermostats_without_fan_keep_heat_only_parsing():
    status = copy.deepcopy(altech_status(fan=None))
    status["DeviceL"]["ModelIdentifier_i"] = "TRV3RF"
    device = parse_climate_device(status)
    assert not device.supports_cooling
    assert device.fan_modes is None
