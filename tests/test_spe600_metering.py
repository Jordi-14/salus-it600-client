"""SPE600 metering captured in integration #72; names and IDs anonymized."""

import copy
import json
from pathlib import Path

import pytest

from salus_it600.parsers import parse_switch_device, parse_switch_sensor_devices
from tests.test_polling import make_gateway_with_responses


@pytest.fixture
def capture():
    return json.loads((Path(__file__).parent / "fixtures/spe600_smeters_capture.json").read_text())


@pytest.mark.parametrize("group", ["readall", "deviceid"])
@pytest.mark.parametrize("index,power,energy,voltage", [
    (0, 59, 384.2705, 226.2), (1, 0.3, 444.5814, 226.7),
])
def test_captured_plugs_keep_the_switch_parent(capture, group, index, power, energy, voltage):
    payload = capture[group][index]
    switch = parse_switch_device(payload)
    sensors = {s.device_class: s for s in parse_switch_sensor_devices(payload)}
    assert switch is not None and switch.is_on
    assert sensors["power"].state == pytest.approx(power)
    assert sensors["energy"].state == pytest.approx(energy)
    assert sensors["voltage"].state == pytest.approx(voltage)
    for kind, suffix, unit in [("power", "power", "W"), ("energy", "energy", "kWh"),
                               ("voltage", "mains_voltage", "V")]:
        sensor = sensors[kind]
        assert sensor.unique_id == f"{switch.unique_id}_{suffix}"
        assert sensor.parent_unique_id == switch.unique_id
        assert sensor.data == switch.data
        assert sensor.unit_of_measurement == unit
    assert sensors["voltage"].entity_category == "diagnostic"


@pytest.mark.parametrize("bad", [None, True, "590", -1, float("nan"), float("inf")])
def test_bad_power_does_not_hide_other_readings(capture, bad):
    payload = capture["deviceid"][0]
    payload["sMeterS"]["DemandDelivered_x10k"] = bad
    assert {s.device_class for s in parse_switch_sensor_devices(payload)} == {"energy", "voltage"}


@pytest.mark.parametrize("field", ["Divisor", "Multiplier"])
@pytest.mark.parametrize("bad", [0, -1, None, True, "10000", float("nan"), float("inf")])
def test_bad_energy_scale_does_not_hide_power(capture, field, bad):
    payload = capture["deviceid"][0]
    payload["sMeterS"][field] = bad
    assert {s.device_class for s in parse_switch_sensor_devices(payload)} == {"power", "voltage"}


def test_energy_scaling_is_independent_of_fixed_power_units(capture):
    payload = capture["deviceid"][0]
    payload["sMeterS"].update(Multiplier=2, Divisor=1000)
    sensors = {s.device_class: s for s in parse_switch_sensor_devices(payload)}
    assert sensors["power"].state == 59
    assert sensors["energy"].state == pytest.approx(7685.41)


def test_zero_power_and_energy_are_valid(capture):
    payload = capture["deviceid"][0]
    payload["sMeterS"].update(DemandDelivered_x10k=0, CurrentSummationDelivered=0)
    sensors = {s.device_class: s for s in parse_switch_sensor_devices(payload)}
    assert sensors["power"].state == sensors["energy"].state == 0


@pytest.mark.parametrize("bad", [None, True, "3842705", -1, float("nan"), float("inf")])
def test_bad_energy_does_not_hide_power(capture, bad):
    payload = capture["deviceid"][0]
    payload["sMeterS"]["CurrentSummationDelivered"] = bad
    assert {s.device_class for s in parse_switch_sensor_devices(payload)} == {"power", "voltage"}


def test_overflowed_energy_does_not_create_invalid_statistics(capture):
    payload = capture["deviceid"][0]
    payload["sMeterS"].update(CurrentSummationDelivered=1e308, Multiplier=1e308, Divisor=1)
    assert {s.device_class for s in parse_switch_sensor_devices(payload)} == {"power", "voltage"}


@pytest.mark.parametrize("bad", [None, True, "2262", -1, 0, 65535, float("nan")])
def test_bad_voltage_does_not_hide_metering(capture, bad):
    payload = capture["deviceid"][0]
    payload["sPowerS"]["MainsVoltage_x10"] = bad
    assert {s.device_class for s in parse_switch_sensor_devices(payload)} == {"power", "energy"}


def test_missing_sections_and_offline_status(capture):
    payload = capture["deviceid"][0]
    payload["sZDOInfo"]["OnlineStatus_i"] = 0
    assert all(not s.available for s in parse_switch_sensor_devices(payload))
    payload["sPowerS"] = None
    assert len(parse_switch_sensor_devices(payload)) == 2
    payload["sMeterS"] = None
    assert parse_switch_sensor_devices(payload) == []


def test_legacy_fields_keep_their_units_and_ids(capture):
    payload = capture["deviceid"][0]
    payload["sMeteringS"] = {"InstantaneousDemand": 123, "CurrentSummationDelivered": 4500}
    sensors = {s.device_class: s for s in parse_switch_sensor_devices(payload)}
    assert set(sensors) == {"power", "energy"}
    assert sensors["power"].state == 123
    assert sensors["energy"].state == 4.5
    assert sensors["power"].unique_id == "PLUG_A_ID_9_power"


def test_other_models_do_not_gain_unverified_scaling(capture):
    payload = copy.deepcopy(capture["deviceid"][0])
    payload["DeviceL"]["ModelIdentifier_i"] = "SP600"
    assert parse_switch_sensor_devices(payload) == []


async def test_complete_poll_discovers_switches_and_metering_without_extra_requests(capture):
    gateway, calls = make_gateway_with_responses(
        {"status": "success", "id": capture["readall"]},
        {"status": "success", "id": capture["deviceid"]},
    )
    await gateway.poll_status()
    assert set(gateway.get_switch_devices()) == {"PLUG_A_ID_9", "PLUG_B_ID_9"}
    sensors = gateway.get_sensor_devices()
    assert len(sensors) == 6
    assert sensors["PLUG_A_ID_9_power"].state == 59
    assert sensors["PLUG_B_ID_9_energy"].state == pytest.approx(444.5814)
    assert [(command, body["requestAttr"]) for command, body in calls] == [
        ("read", "readall"), ("read", "deviceid"),
    ]
