"""Altech ALTHRSQ800WRF air-to-air heat pump: zone thermostat features, from real gateway captures."""

from __future__ import annotations

import copy
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

from salus_it600.exceptions import IT600ValidationError
from salus_it600.gateway import IT600Gateway, _restrict_altech_follower_modes
from salus_it600.parsers import parse_climate_device
from salus_it600.parsers.climate import (
    parse_climate_binary_sensor_devices,
    parse_climate_sensor_devices,
)

ZONE_1 = {
    "data": {"DeviceType": 100, "Endpoint": 1, "UniID": "001e5e0900000002"},
    "DeviceL": {"DeviceType": 100, "DeviceSubType": 769, "ModelIdentifier_i": "ALTHRSQ800WRF"},
    "sFanS": {"FanMode": 5, "FanMode_a": 5},
    "sZDO": {
        "FirmwareVersion": "00000013",
        "DeviceName": '{"deviceName":"Zone 1","ShortID_d":12345}',
    },
    "sBasicS": {"ManufactureName": "Salus", "ModelIdentifier": "ALTHRSQ800WRF"},
    "sZDOInfo": {"OnlineStatus_i": 1},
    "sTherS": {
        "RunningState": 0,
        "LocalTemperature_x100": 1700,
        "MinCoolSetpoint_x100": 1600,
        "CoolingSetpoint_x100": 2300,
        "SystemMode": 0,
        "HeatingSetpoint_x100": 1700,
        "MaxHeatSetpoint_x100": 3100,
        "MinHeatSetpoint_x100": 1700,
        "MaxCoolSetpoint_x100": 2500,
    },
    "sTherUIS": {"LockKey": 0},
    "sComm": {"HoldType": 0, "HVACMaster": 1, "ManualSysMode": 0},
}


def _device(system_mode: int = 0, hold_type: int = 0, master: int = 0):
    payload = copy.deepcopy(ZONE_1)
    payload["sTherS"]["SystemMode"] = system_mode
    payload["sComm"]["HoldType"] = hold_type
    payload["sComm"]["HVACMaster"] = master
    return parse_climate_device(payload)


def _master(system_mode: int):
    payload = copy.deepcopy(ZONE_1)
    payload["data"]["UniID"] = "001e5e0900000003"
    payload["sTherS"]["SystemMode"] = system_mode
    payload["sComm"]["HVACMaster"] = 1
    return parse_climate_device(payload)


class AlthParsingTest(unittest.TestCase):
    def test_system_mode_zero_is_off(self) -> None:
        device = _device(system_mode=0)
        self.assertEqual(device.hvac_mode, "off")
        self.assertEqual(device.hvac_action, "off")
        self.assertIn("off", device.hvac_modes)

    def test_off_zone_reports_the_off_preset_outside_a_holiday(self) -> None:
        self.assertEqual(_device(system_mode=0).preset_mode, "Off")
        self.assertEqual(_device(system_mode=4).preset_mode, "Follow Schedule")
        holiday = parse_climate_device(_holiday_payload())
        self.assertEqual(holiday.preset_mode, "Away")

    def test_heat_cool_fan_and_dry_modes(self) -> None:
        self.assertEqual(_device(system_mode=4).hvac_mode, "heat")
        self.assertEqual(_device(system_mode=3).hvac_mode, "cool")
        self.assertEqual(_device(system_mode=7).hvac_mode, "fan_only")
        self.assertEqual(_device(system_mode=8).hvac_mode, "dry")

    def test_fan_only_and_dry_actions(self) -> None:
        self.assertEqual(_device(system_mode=7).hvac_action, "fan")
        self.assertEqual(_device(system_mode=8).hvac_action, "drying")

    def test_modes_offered(self) -> None:
        self.assertEqual(
            set(_device().hvac_modes),
            {"off", "heat", "cool", "fan_only", "dry", "auto"},
        )


class AlthHumidityAndBatteryTest(unittest.TestCase):
    def _payload(self) -> dict:
        payload = copy.deepcopy(ZONE_1)
        payload["sHumiS"] = {"MaxMeasuredValue": 7539, "MeasuredValue_x100": 6508, "MinMeasuredValue": 0}
        # Captured: BatteryRemaining is a plain percentage, 85 to 94 at 3.9-4.0 V, as the Altech app shows.
        payload["sPowerS"] = {
            "BatteryRemaining": 87,
            "BatteryVoltage_x10": 39,
            "BatteryVolThreshold_x10_d": 33,
            "ErrorPowerSLowBattery": 0,
            "ErrorBatteryAlarmState_d": 0,
        }
        return payload

    def test_humidity_comes_from_shumis(self) -> None:
        self.assertAlmostEqual(parse_climate_device(self._payload()).current_humidity, 65.08)
        self.assertIsNone(_device().current_humidity)

    def test_sensors_use_battery_remaining(self) -> None:
        payload = self._payload()
        device = parse_climate_device(payload)
        sensors = {s.unique_id: s for s in parse_climate_sensor_devices(payload, device)}
        self.assertAlmostEqual(sensors["001e5e0900000002_humidity"].state, 65.08)
        battery = [s for s in sensors.values() if s.unique_id.endswith("_battery")]
        self.assertEqual([b.state for b in battery], [87])

    def test_battery_alarm(self) -> None:
        for low, alarm, expected in ((0, 0, False), (1, 0, True), (0, 1, True)):
            payload = self._payload()
            payload["sPowerS"].update(ErrorPowerSLowBattery=low, ErrorBatteryAlarmState_d=alarm)
            device = parse_climate_device(payload)
            binaries = {s.unique_id: s for s in parse_climate_binary_sensor_devices(payload, device)}
            self.assertIs(binaries["001e5e0900000002_battery_error"].is_on, expected)

    def test_no_battery_alarm_without_power_block(self) -> None:
        device = _device()
        payload = copy.deepcopy(ZONE_1)
        ids = [s.unique_id for s in parse_climate_binary_sensor_devices(payload, device)]
        self.assertNotIn("001e5e0900000002_battery_error", ids)

    def test_optimum_stop_and_temperature_offset(self) -> None:
        payload = copy.deepcopy(ZONE_1)
        payload["sComm"]["OptimizeStop"] = 1
        payload["sTherS"]["TempCalibration_x10"] = -15
        device = parse_climate_device(payload)
        self.assertIs(device.optimum_stop, True)
        self.assertEqual(device.temperature_offset, -1.5)
        self.assertIsNone(_device().optimum_stop)
        self.assertIsNone(_device().temperature_offset)

    def test_optimum_start(self) -> None:
        for raw, expected in ((1, True), (0, False)):
            payload = copy.deepcopy(ZONE_1)
            payload["sComm"]["OptimizeStart"] = raw
            self.assertIs(parse_climate_device(payload).optimum_start, expected)
        self.assertIsNone(_device().optimum_start)


HOLIDAY_TIME_HOLD = "08ffffff20300101163100ffffffffffffff20300101164000" + "f" * 70


def _holiday_payload() -> dict:
    payload = copy.deepcopy(ZONE_1)
    payload["sComm"].update(HoldType=3, HolidaySysMode=0, HolidayHeatingSetpoint=1900)
    payload["sTimeH"] = {"TimeHoldEnable": 1, "TimeHold": HOLIDAY_TIME_HOLD}
    return payload


class AlthHolidayParsingTest(unittest.TestCase):
    def test_holiday_is_the_away_preset_with_its_dates(self) -> None:
        device = parse_climate_device(_holiday_payload())
        self.assertEqual(device.preset_mode, "Away")
        self.assertIn("Away", device.preset_modes)
        self.assertEqual(device.holiday_start, datetime(2030, 1, 1, 16, 31))
        self.assertEqual(device.holiday_end, datetime(2030, 1, 1, 16, 40))

    def test_no_holiday(self) -> None:
        device = _device(system_mode=4)
        self.assertEqual(device.preset_mode, "Follow Schedule")
        self.assertNotIn("Away", device.preset_modes)
        self.assertIsNone(device.holiday_end)

    def test_disabled_time_hold_has_no_dates(self) -> None:
        payload = _holiday_payload()
        payload["sTimeH"]["TimeHoldEnable"] = 0
        self.assertIsNone(parse_climate_device(payload).holiday_start)


class AlthWriteTest(unittest.IsolatedAsyncioTestCase):
    async def _gateway(self, device, *, master=None) -> tuple[IT600Gateway, AsyncMock]:
        gateway = IT600Gateway(host="1.2.3.4", euid="001E5E0D32906128")
        gateway._climate_devices = {device.unique_id: device}
        if master is not None:
            gateway._climate_devices[master.unique_id] = master
        request = AsyncMock()
        gateway._make_encrypted_request = request
        return gateway, request

    @staticmethod
    def _writes(request: AsyncMock) -> list[dict]:
        return [
            {k: v for k, v in call.args[1]["id"][0].items() if k != "data"}
            for call in request.call_args_list
        ]

    async def test_mode_change_leaves_hold_type_alone(self) -> None:
        for hold_type in (0, 2):
            device = _device(system_mode=0, hold_type=hold_type)
            gateway, request = await self._gateway(device)
            await gateway.set_climate_device_mode(device.unique_id, "heat")
            self.assertEqual(self._writes(request), [{"sTherS": {"SetSystemMode": 4}}])

    async def test_fan_only_and_dry_modes(self) -> None:
        for mode, code in (("fan_only", 7), ("dry", 8), ("cool", 3)):
            device = _device(system_mode=0, hold_type=0)
            gateway, request = await self._gateway(device)
            await gateway.set_climate_device_mode(device.unique_id, mode)
            self.assertEqual(self._writes(request), [{"sTherS": {"SetSystemMode": code}}])

    async def test_off_preset_writes_system_mode_zero(self) -> None:
        device = _device(system_mode=4, hold_type=0)
        gateway, request = await self._gateway(device)
        await gateway.set_climate_device_preset(device.unique_id, "Off")
        self.assertEqual(self._writes(request), [{"sTherS": {"SetSystemMode": 0}}])


    async def test_master_off_preset_also_writes_manual_sys_mode(self) -> None:
        device = _device(system_mode=4, master=1)
        gateway, request = await self._gateway(device)
        await gateway.set_climate_device_preset(device.unique_id, "Off")
        self.assertEqual(
            self._writes(request),
            [{"sTherS": {"SetSystemMode": 0}}, {"sComm": {"SetManualSysMode": 0}}],
        )


    async def test_preset_turns_an_off_follower_back_on_in_the_master_mode(self) -> None:
        follower = _device(system_mode=0)
        gateway, request = await self._gateway(follower, master=_master(system_mode=3))
        await gateway.set_climate_device_preset(follower.unique_id, "Permanent Hold")
        self.assertEqual(
            self._writes(request),
            [{"sTherS": {"SetSystemMode": 3}}, {"sComm": {"SetHoldType": 2}}],
        )

    async def test_preset_does_not_guess_a_mode(self) -> None:
        follower = _device(system_mode=0)
        for device, master in (
            (follower, _master(system_mode=0)),  # master off: the follower cannot turn on
            (follower, None),  # no master known
            (_master(system_mode=0), None),  # the master itself
        ):
            gateway, request = await self._gateway(device, master=master)
            with self.assertRaises(IT600ValidationError):
                await gateway.set_climate_device_preset(device.unique_id, "Permanent Hold")
            request.assert_not_called()

    async def test_master_mode_change_also_writes_manual_sys_mode(self) -> None:
        for mode, code in (("heat", 4), ("cool", 3), ("off", 0)):
            device = _device(system_mode=4, master=1)
            self.assertTrue(device.hvac_master)
            gateway, request = await self._gateway(device)
            await gateway.set_climate_device_mode(device.unique_id, mode)
            self.assertEqual(
                self._writes(request),
                [{"sTherS": {"SetSystemMode": code}}, {"sComm": {"SetManualSysMode": code}}],
            )

    async def test_writes_the_mode_schedule(self) -> None:
        for enabled, value in ((True, 1), (False, 0)):
            device = _schedule_device(1 - value)
            gateway, request = await self._gateway(device)
            await gateway.set_climate_schedule_enabled(device.unique_id, enabled)
            self.assertEqual(self._writes(request), [{"sTimeH": {"SetModeScheduleEnable": value}}])

    async def test_writes_optimum_start(self) -> None:
        for enabled, value in ((True, 1), (False, 0)):
            payload = copy.deepcopy(ZONE_1)
            payload["sComm"]["OptimizeStart"] = 1 - value
            device = parse_climate_device(payload)
            gateway, request = await self._gateway(device)
            await gateway.set_climate_optimum_start(device.unique_id, enabled)
            self.assertEqual(self._writes(request), [{"sComm": {"SetOptimizeStart": value}}])

    async def test_writes_optimum_stop(self) -> None:
        payload = copy.deepcopy(ZONE_1)
        payload["sComm"]["OptimizeStop"] = 0
        device = parse_climate_device(payload)
        gateway, request = await self._gateway(device)
        await gateway.set_climate_optimum_stop(device.unique_id, True)
        self.assertEqual(self._writes(request), [{"sComm": {"SetOptimizeStop": 1}}])

    async def test_writes_temperature_offset(self) -> None:
        payload = copy.deepcopy(ZONE_1)
        payload["sTherS"]["TempCalibration_x10"] = 0
        device = parse_climate_device(payload)
        gateway, request = await self._gateway(device)
        await gateway.set_climate_temperature_offset(device.unique_id, -1.5)
        await gateway.set_climate_temperature_offset(device.unique_id, 0.7)
        self.assertEqual(
            self._writes(request),
            [{"sTherS": {"SetTempCalibration_x10": -15}}, {"sTherS": {"SetTempCalibration_x10": 7}}],
        )
        with self.assertRaises(IT600ValidationError):
            await gateway.set_climate_temperature_offset(device.unique_id, 3.5)

    async def test_rejects_optimum_start_when_unsupported(self) -> None:
        device = _device()
        gateway, request = await self._gateway(device)
        with self.assertRaises(IT600ValidationError):
            await gateway.set_climate_optimum_start(device.unique_id, True)
        request.assert_not_called()

    async def test_holiday_writes_what_the_app_sets(self) -> None:
        device = _device()
        gateway, request = await self._gateway(device)
        await gateway.set_climate_holiday(
            device.unique_id,
            datetime(2030, 1, 1, 16, 40),
            start=datetime(2030, 1, 1, 16, 31),
            hvac_mode="off",
            temperature=19,
        )
        self.assertEqual(
            self._writes(request),
            [
                {"sComm": {"SetHolidaySysMode": 0}},
                {"sComm": {"SetHolidayHeatingSetpoint": 1900}},
                {"sTimeH": {"SetTimeHold": HOLIDAY_TIME_HOLD}},
                {"sTimeH": {"SetTimeHoldEnable": 1}},
                {"sComm": {"SetHoldType": 3}},
            ],
        )

    async def test_holiday_temperature_needs_a_mode(self) -> None:
        device = _device()
        gateway, request = await self._gateway(device)
        with self.assertRaises(IT600ValidationError):
            await gateway.set_climate_holiday(device.unique_id, datetime(2099, 1, 1), temperature=25)
        request.assert_not_called()

    async def test_holiday_cool_temperature_goes_to_the_cooling_setpoint(self) -> None:
        device = _device()
        gateway, request = await self._gateway(device)
        await gateway.set_climate_holiday(
            device.unique_id, datetime(2099, 1, 1), hvac_mode="cool", temperature=26.5
        )
        self.assertEqual(
            self._writes(request)[:2],
            [{"sComm": {"SetHolidaySysMode": 3}}, {"sComm": {"SetHolidayCoolingSetpoint": 2650}}],
        )

    def test_time_hold_round_trip(self) -> None:
        from salus_it600.gateway import _alth_time_hold
        from salus_it600.parsers.climate import _alth_holiday_window

        start, end = datetime(2027, 1, 2, 8, 30), datetime(2027, 1, 9, 18, 0)
        status = {"sTimeH": {"TimeHoldEnable": 1, "TimeHold": _alth_time_hold(start, end)}}
        self.assertEqual(_alth_holiday_window(status), (start, end))
        self.assertEqual(_alth_time_hold(datetime(2030, 1, 1, 16, 31), datetime(2030, 1, 1, 16, 40)), HOLIDAY_TIME_HOLD)

    async def test_holiday_rejects_aware_dates_and_bad_temperatures(self) -> None:
        device = _device()
        gateway, request = await self._gateway(device)
        aware = datetime(2099, 1, 1, tzinfo=UTC)
        for kwargs in (
            {"end": aware},
            {"end": datetime(2099, 1, 1), "start": datetime(2098, 1, 1, tzinfo=UTC)},
            {"end": "2099-01-01"},
            {"end": datetime(2099, 1, 1), "temperature": float("nan")},
            {"end": datetime(2099, 1, 1), "temperature": 80},
            {"end": datetime(2099, 1, 1), "temperature": True},
        ):
            with self.assertRaises(IT600ValidationError, msg=str(kwargs)):
                await gateway.set_climate_holiday(device.unique_id, **kwargs)
        request.assert_not_called()

    async def test_holiday_rejects_bad_input(self) -> None:
        device = _device()
        gateway, request = await self._gateway(device)
        with self.assertRaises(IT600ValidationError):
            await gateway.set_climate_holiday(device.unique_id, datetime(2000, 1, 1))
        with self.assertRaises(IT600ValidationError):
            await gateway.set_climate_holiday(device.unique_id, datetime(2099, 1, 1), hvac_mode="dry")
        request.assert_not_called()

    async def test_cancel_holiday(self) -> None:
        device = parse_climate_device(_holiday_payload())
        gateway, request = await self._gateway(device)
        await gateway.cancel_climate_holiday(device.unique_id)
        self.assertEqual(
            self._writes(request),
            [{"sTimeH": {"SetTimeHoldEnable": 0}}, {"sComm": {"SetHoldType": 0}}],
        )

    async def test_follow_schedule_during_a_holiday_clears_it(self) -> None:
        device = parse_climate_device(_holiday_payload())
        gateway, request = await self._gateway(device)
        await gateway.set_climate_device_preset(device.unique_id, "Follow Schedule")
        self.assertEqual(
            self._writes(request),
            [{"sTimeH": {"SetTimeHoldEnable": 0}}, {"sComm": {"SetHoldType": 0}}],
        )

    async def test_away_preset_points_to_set_climate_holiday(self) -> None:
        device = parse_climate_device(_holiday_payload())
        gateway, request = await self._gateway(device)
        with self.assertRaisesRegex(IT600ValidationError, "set_climate_holiday"):
            await gateway.set_climate_device_preset(device.unique_id, "Away")
        request.assert_not_called()

    async def test_rejects_a_zone_without_mode_schedule(self) -> None:
        device = _schedule_device(1, master=0)
        gateway, request = await self._gateway(device)
        with self.assertRaises(IT600ValidationError):
            await gateway.set_climate_schedule_enabled(device.unique_id, True)
        request.assert_not_called()


def _schedule_device(enabled: int | None, *, master: int = 1):
    payload = copy.deepcopy(ZONE_1)
    payload["sComm"]["HVACMaster"] = master
    if enabled is not None:
        payload["sTimeH"] = {"ModeScheduleEnable": enabled, "ModeScheduleStatus": 1}
    return parse_climate_device(payload)


class AlthModeScheduleParsingTest(unittest.TestCase):
    def test_master_reports_the_mode_schedule(self) -> None:
        self.assertIs(_schedule_device(1).schedule_enabled, True)
        self.assertIs(_schedule_device(0).schedule_enabled, False)

    def test_other_zones_do_not_expose_it(self) -> None:
        self.assertIsNone(_schedule_device(1, master=0).schedule_enabled)

    def test_missing_block_is_unsupported(self) -> None:
        self.assertIsNone(_schedule_device(None).schedule_enabled)


if __name__ == "__main__":
    unittest.main()


class AlthFollowerModesTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _devices(*devices) -> dict:
        return _restrict_altech_follower_modes({d.unique_id: d for d in devices})

    def test_follower_offers_off_and_the_master_mode(self) -> None:
        devices = self._devices(_device(system_mode=3), _master(system_mode=3))
        self.assertEqual(devices["001e5e0900000002"].hvac_modes, ("off", "cool"))
        self.assertEqual(len(devices["001e5e0900000003"].hvac_modes), 6)

    def test_follower_offers_only_off_while_the_master_is_off(self) -> None:
        devices = self._devices(_device(system_mode=0), _master(system_mode=0))
        self.assertEqual(devices["001e5e0900000002"].hvac_modes, ("off",))

    def test_follower_keeps_its_own_mode_while_catching_up(self) -> None:
        devices = self._devices(_device(system_mode=4), _master(system_mode=3))
        self.assertEqual(devices["001e5e0900000002"].hvac_modes, ("off", "cool", "heat"))

    def test_without_a_single_master_nothing_changes(self) -> None:
        follower = _device(system_mode=4)
        other = _master(system_mode=3)
        second = parse_climate_device({**copy.deepcopy(ZONE_1), "data": {**ZONE_1["data"], "UniID": "x"}})
        for devices in ((follower,), (follower, other, replace(second, hvac_master=True))):
            self.assertEqual(self._devices(*devices)["001e5e0900000002"].hvac_modes, follower.hvac_modes)

    async def test_follower_rejects_another_mode_than_the_master(self) -> None:
        gateway = IT600Gateway(host="1.2.3.4", euid="001E5E0D32906128")
        gateway._climate_devices = self._devices(_device(system_mode=3), _master(system_mode=3))
        request = AsyncMock()
        gateway._make_encrypted_request = request
        with self.assertRaises(IT600ValidationError):
            await gateway.set_climate_device_mode("001e5e0900000002", "heat")
        request.assert_not_called()
