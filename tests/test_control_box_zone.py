"""Altech ALTHRCU800 control box: damper sensors of a zone endpoint."""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock

from salus_it600.exceptions import IT600ValidationError
from salus_it600.gateway import IT600Gateway
from salus_it600.parsers.control_box import parse_control_box_zone_sensor_devices

ZONE = {
    "data": {"UniID": "001e5e0902c5be47", "Endpoint": 2},
    "sBindS": {"BindingList1": "8953ca02095e1e00" + "0" * 96},
    "sComm": {"DamMaxP": 90, "DamMinP": 5, "ZoneOutputPercentage": 40, "HVACMaster": 1},
}


class ControlBoxZoneTest(unittest.TestCase):
    def test_damper_angles_are_in_degrees(self) -> None:
        sensors = {
            s.unique_id.split("_zone2_")[1]: s
            for s in parse_control_box_zone_sensor_devices(ZONE, {"001e5e0902ca5389": "Cuisine"})
        }
        self.assertEqual((sensors["output"].state, sensors["output"].unit_of_measurement), (40, "%"))
        self.assertEqual((sensors["damper_max"].state, sensors["damper_max"].unit_of_measurement), (90, "°"))
        self.assertEqual((sensors["damper_min"].state, sensors["damper_min"].unit_of_measurement), (5, "°"))
        self.assertIn("Cuisine damper min", sensors["damper_min"].name)

    def test_unbound_zone_has_no_sensors(self) -> None:
        zone = {**ZONE, "sBindS": {"BindingList1": "0" * 112}}
        self.assertEqual(parse_control_box_zone_sensor_devices(zone), [])



class ControlBoxDamperWriteTest(unittest.IsolatedAsyncioTestCase):
    async def _gateway(self) -> tuple[IT600Gateway, AsyncMock]:
        gateway = IT600Gateway(host="1.2.3.4", euid="001E5E0D32906128")
        sensors = parse_control_box_zone_sensor_devices(ZONE, {"001e5e0902ca5389": "Cuisine"})
        gateway._control_box_sensor_devices = {s.unique_id: s for s in sensors}
        request = AsyncMock()
        gateway._make_encrypted_request = request
        return gateway, request

    async def test_writes_the_zone_endpoint(self) -> None:
        gateway, request = await self._gateway()
        await gateway.set_control_box_zone_damper("001e5e0902c5be47_zone2_damper_max", 60)
        await gateway.set_control_box_zone_damper("001e5e0902c5be47_zone2_damper_min", 10)
        items = [call.args[1]["id"][0] for call in request.call_args_list]
        self.assertEqual(
            items,
            [
                {"data": {"UniID": "001e5e0902c5be47", "Endpoint": 2}, "sComm": {"SetDamMaxP": 60}},
                {"data": {"UniID": "001e5e0902c5be47", "Endpoint": 2}, "sComm": {"SetDamMinP": 10}},
            ],
        )

    async def test_rejects_bad_angles(self) -> None:
        gateway, request = await self._gateway()
        for sensor_id, angle in (
            ("001e5e0902c5be47_zone2_damper_max", 91),
            ("001e5e0902c5be47_zone2_damper_max", 4),  # below the 5° minimum
            ("001e5e0902c5be47_zone2_damper_min", 95),
            ("001e5e0902c5be47_zone2_output", 50),
            (None, 50),
        ):
            with self.assertRaises(IT600ValidationError):
                await gateway.set_control_box_zone_damper(sensor_id, angle)
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
