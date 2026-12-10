"""Altech ALTHRCU800 control box: detection and polling next to the zone thermostats."""

from __future__ import annotations

import copy
import unittest

from salus_it600.parsers.control_box import is_control_box_summary
from tests.test_polling import make_gateway_with_responses

BOX = "001e5e0902c5be47"
THERMOSTAT = "001e5e0902ca5389"


def _thermostat() -> dict:
    return {
        "data": {"UniID": THERMOSTAT, "Endpoint": 1},
        "DeviceL": {"ModelIdentifier_i": "ALTHRSQ800WRF"},
        "sBasicS": {"ModelIdentifier": "ALTHRSQ800WRF"},
        "sZDO": {"DeviceName": '{"deviceName":"Cuisine"}', "FirmwareVersion": "00000013"},
        "sZDOInfo": {"OnlineStatus_i": 1},
        "sTherS": {
            "SystemMode": 4, "RunningState": 0, "LocalTemperature_x100": 1900,
            "HeatingSetpoint_x100": 1900, "CoolingSetpoint_x100": 2400,
            "MinHeatSetpoint_x100": 1700, "MaxHeatSetpoint_x100": 3100,
            "MinCoolSetpoint_x100": 1600, "MaxCoolSetpoint_x100": 2500,
        },
        "sComm": {"HoldType": 0, "HVACMaster": 1, "DeviceErrorCode": "0" * 16, "DisableOnOffSwitch": 0},
        "sDiadS": {"LastMessageRSSI_d": -41},
    }


def _box() -> dict:
    return {
        "data": {"UniID": BOX, "Endpoint": 1},
        "DeviceL": {"ModelIdentifier_i": "ALTHRCU800"},
        "sZDO": {"DeviceName": '{"deviceName":"ALTHCU800 Control Box 1"}'},
        "sZDOInfo": {"OnlineStatus_i": 1},
        "sCtrBox": {"MasterMode": 4, "MasterFan": 2, "MasterEUID": THERMOSTAT.upper()},
        "sIntCtr": {"RunningStatus": 2322, "ErrorStatus": 0},
        "sComm": {"DeviceErrorCode": "0" * 16, "DisableOnOffSwitch": 0},
    }


def _zone() -> dict:
    return {
        "data": {"UniID": BOX, "Endpoint": 2},
        "sBindS": {"BindingList1": "8953ca02095e1e00" + "0" * 96},
        "sComm": {"ZoneOutputPercentage": 40, "DamMinP": 5, "DamMaxP": 90},
    }


class ControlBoxDetectionTest(unittest.TestCase):
    def test_zone_thermostats_are_not_control_boxes(self) -> None:
        self.assertFalse(is_control_box_summary(_thermostat()))
        summary = {"data": {"UniID": THERMOSTAT}, "sBasicS": {"ModelIdentifier": "ALTHRSQ800WRF"}}
        self.assertFalse(is_control_box_summary(summary))

    def test_control_box_by_blocks_or_model(self) -> None:
        self.assertTrue(is_control_box_summary(_box()))
        self.assertTrue(is_control_box_summary({"data": {"UniID": BOX}, "DeviceL": {"ModelIdentifier_i": "althrcu800"}}))


class ControlBoxPollingTest(unittest.IsolatedAsyncioTestCase):
    async def test_poll_keeps_thermostats_and_control_box_apart(self) -> None:
        readall = {"status": "success", "id": [_thermostat(), _box(), _zone()]}
        details = {"status": "success", "id": [_thermostat(), _box(), _zone()]}
        gateway, _ = make_gateway_with_responses(readall, details)

        await gateway.poll_status()

        self.assertIn(THERMOSTAT, gateway.get_climate_devices())
        self.assertEqual(list(gateway._control_boxes), [BOX])
        sensors = gateway.get_sensor_devices()
        self.assertEqual(sensors[BOX].state, 4)  # master mode, the primary sensor
        self.assertEqual(sensors[f"{BOX}_zone2_damper_max"].state, 90)
        self.assertNotIn(f"{THERMOSTAT}_device_error_code", sensors)
        self.assertNotIn(f"{THERMOSTAT}_onoff_switch_disabled", sensors)

    async def test_malformed_control_box_data_does_not_abort_the_poll(self) -> None:
        broken = copy.deepcopy(_box())
        broken["data"] = "not a dict"
        readall = {"status": "success", "id": [_thermostat(), _box(), broken]}
        details = {"status": "success", "id": [_thermostat(), _box(), broken]}
        gateway, _ = make_gateway_with_responses(readall, details)

        await gateway.poll_status()

        self.assertIn(THERMOSTAT, gateway.get_climate_devices())
        self.assertIn(f"{BOX}_master_fan", gateway.get_sensor_devices())


if __name__ == "__main__":
    unittest.main()
