"""EL600T endpoint 1 on a UG800, reduced to non-identifying fields."""

import json
from dataclasses import replace

import pytest

from salus_it600.parsers import parse_climate_device, parse_climate_sensor_devices
from tests.test_gateway_request import FakeSession, make_gateway


@pytest.fixture
def status():
    return {
        "data": {"DeviceType": 100, "Endpoint": 1, "UniID": "elypso"},
        "DeviceL": {"ModelIdentifier_i": "EL600T"},
        "sZDOInfo": {"OnlineStatus_i": 1},
        "sTherS": {
            "HeatingSetpoint_x100": 2300,
            "LocalTemperature_x100": 2350,
            "MinHeatSetpoint_x100": 500,
            "MaxHeatSetpoint_x100": 3500,
            "SystemMode": 4,
            "RunningState": 0,
        },
        "sComm": {"HoldType": 2},
        "sHumiS": {"MeasuredValue_x100": 4784},
        "sPowerS": {"BatteryVoltage_x10": 38, "BatteryRemaining": 0},
        "sDiadS": {"LastMessageRSSI_d": -52, "LastMessageLQI_d": 192},
    }


@pytest.mark.parametrize(
    "model, section", [("EL600T", "sTherS"), ("other", "sIT600TH")]
)
async def test_setpoint_preserves_address_and_hold(status, model, section):
    session = FakeSession({"status": "success", "id": [{"status": "success"}]})
    gateway = make_gateway(session)
    device = parse_climate_device(status)
    assert device is not None
    assert device.model == "EL600T" and device.target_temperature == 23
    gateway._climate_devices[device.unique_id] = replace(device, model=model)
    await gateway.set_climate_device_temperature(device.unique_id, 22.5)
    assert len(session.post_calls) == 1
    assert json.loads(session.post_calls[0][1]["data"]) == {
        "requestAttr": "write",
        "id": [
            {
                "data": {"DeviceType": 100, "Endpoint": 1, "UniID": "elypso"},
                section: {"SetHeatingSetpoint_x100": 2250},
            }
        ],
    }


def sensors(status, previous=None):
    device = parse_climate_device(status)
    assert device is not None
    return {
        child.unique_id: child
        for child in parse_climate_sensor_devices(status, device, previous)
    }


@pytest.mark.parametrize(
    "raw, expected", [(4784, 47.84), (0, 0), (50, 0.5), (10000, 100)]
)
def test_humidity_is_always_hundredths(status, raw, expected):
    status["sHumiS"]["MeasuredValue_x100"] = raw
    device = parse_climate_device(status)
    assert device is not None and device.current_humidity == expected
    sensor = sensors(status)["elypso_humidity"]
    assert (sensor.state, sensor.unit_of_measurement) == (expected, "%")


@pytest.mark.parametrize("raw", [True, -1, 10001, 65535, "bad", None])
def test_invalid_humidity_is_absent(status, raw):
    status["sHumiS"] = {"MeasuredValue_x100": raw}
    device = parse_climate_device(status)
    assert device is not None and device.current_humidity is None
    assert "elypso_humidity" not in sensors(status)


def test_el600t_signal_uses_diagnostics_and_retains_previous_reading(status):
    first = sensors(status)
    assert first["elypso_rssi"].state == -52
    assert first["elypso_lqi"].state == 192
    status["sDiadS"] = {"LastMessageRSSI_d": -59}
    current = sensors(status, first)
    assert current["elypso_rssi"].state == -59
    assert current["elypso_lqi"].state == 192
    assert current["elypso_lqi"].parent_unique_id == "elypso"
    assert current["elypso_rssi"].entity_category == "diagnostic"


def test_el600t_signal_prefers_valid_existing_fields(status):
    status["sIT600I"] = {"LastMessageRSSI_d": -40, "LastMessageLQI_d": None}
    current = sensors(status)
    assert current["elypso_rssi"].state == -40
    assert current["elypso_lqi"].state == 192


def test_el600t_exposes_voltage_instead_of_door_sensor_estimate(status):
    current = sensors(status)
    sensor = current["elypso_battery_voltage"]
    assert (sensor.state, sensor.unit_of_measurement, sensor.device_class) == (
        3.8,
        "V",
        "voltage",
    )
    assert sensor.parent_unique_id == "elypso"
    assert sensor.entity_category == "diagnostic"
    assert "elypso_battery" not in current


@pytest.mark.parametrize("value", [None, "38", True, -1, 0, 255, float("nan")])
def test_invalid_el600t_voltage_is_absent(status, value):
    status["sPowerS"]["BatteryVoltage_x10"] = value
    current = sensors(status)
    assert "elypso_battery_voltage" not in current
    assert "elypso_battery" not in current
    assert current["elypso_humidity"].state == 47.84


def test_missing_or_malformed_sections(status):
    status.update(sPowerS=None, sHumiS=[], sDiadS="bad")
    assert not sensors(status)


def test_other_models_keep_existing_sensor_behavior(status):
    status["DeviceL"]["ModelIdentifier_i"] = "TRV3RF"
    assert set(sensors(status)) == {"elypso_battery"}
