# Altech SQ800 controllers

`ALTHRSQ800WRF` room controllers use `sTherS` for system mode and heating/cooling
setpoints, and `sComm` for hold/preset commands. The generic `sIT600TH` write
format is rejected even though discovery and temperature readings work.

The model gate is specific to ALTHRSQ800WRF and does not classify it as an
FC600. The parser shares the thermostat-section handling, allowing an absent
fan section. Fan controls require an actually reported, recognized fan mode.

Mode Off and the `Off` preset write `SystemMode 0`, as the Altech app does (see
below). A heat/cool/auto request made while in standby writes
the numeric system mode and hold 2 together. Active mode changes preserve the
existing schedule or Eco hold. A caller can restore a desired preset after
leaving standby; the HA integration uses this to remember the previous preset.

The diagnostics in [integration #76](https://github.com/Jordi-14/homeassistant_salus/issues/76)
show two standby targets of 4.5 °C with normal 19–31 °C limits. The client keeps
the reported value, but validates normal temperature commands against the
reported limits. It does not infer a lower adjustable range from standby.

Command-family evidence comes from @awfvantets' hardware-tested
[upstream PR #55](https://github.com/epoplavskis/pyit600/pull/55). The regression
fixtures use anonymized diagnostic values from #76 in a synthetic section
layout; they are not raw captures. Validation on the reporter's current
UG800/ALTHCU800 installation is pending a beta test.

## Air-to-air heat pump installations (ALTHRCU800 control box)

The fields below come from real captures of an installation with six
ALTHRSQ800WRF zone thermostats and an ALTHCU800 control box on a UG800,
taken with `scripts/dump_altech.py` before and after each change made in the
Altech app. Reading them is confirmed by those captures; write keys follow the
gateway's `Set<Field>` convention and the mode schedule one
(`SetModeScheduleEnable`) is confirmed on hardware.

### Zone thermostats

| Feature | Fields |
|---|---|
| Modes | `sTherS.SystemMode`: 0, 3 cool, 4 heat, 7 fan only, 8 dry |
| Master zone | `sComm.HVACMaster = 1`. The app writes `SystemMode` and `sComm.ManualSysMode` on the master; the other zones then switch to the same mode |
| Mode schedule (master only) | `sTimeH.ModeScheduleEnable` (0 / 1); the schedules themselves are in `Schedule1..7`, `DailyModeSchedule1..7` |
| Humidity | `sHumiS.MeasuredValue_x100` (only in the `deviceid` detail, not in `readall`) |
| Battery | `sPowerS.BatteryRemaining` (%), alarms `ErrorPowerSLowBattery`, `ErrorBatteryAlarmState_d` |
| Optimum start / stop | `sComm.OptimizeStart`, `OptimizeStop` |
| Temperature offset | `sTherS.TempCalibration_x10` |
| Holiday | see below |

**Off.** In every capture, the Altech app switches a zone off with
`SystemMode = 0` (and `ManualSysMode = 0` on the master), leaving `HoldType`
untouched (0, follow schedule). So `SystemMode 0` reads as off (as does the
standby hold 7), and HVAC mode off writes `SetSystemMode 0` (plus
`SetManualSysMode 0` on the master), from HVAC mode off and from the `Off`
preset alike.

**Holiday.** Scheduling a holiday in the app writes nothing holiday-related to
the thermostats: the app sends it, to every zone, when the holiday starts. While
it is in effect each zone has `sComm.HoldType = 3`, `sTimeH.TimeHoldEnable = 1`
and `sTimeH.TimeHold` = `08ffffff`, then 14-character `YYYYMMDDhhmmss` slots
(local time, `f` when empty): start, empty, end, then empty slots, 120
characters in total. The zone then applies `HolidaySysMode` and
`HolidayHeatingSetpoint` / `HolidayCoolingSetpoint` (holiday mode off: the frost
setpoint, 4.5 °C). `HolidayActive` stays 0.

### Control box (ALTHRCU800)

It has no `sIT600TH` / `sTherS` block. Endpoint 1 reports `sCtrBox`
(`MasterMode`, `MasterFan`, `MasterEUID`, `HeatPumpRunningTime`), `sIntCtr`
(its Modbus link to the heat pump: `RunningStatus`, `ErrorStatus`, `Baudrate`,
`SlaveAddress`...) and `sComm`. Endpoints 2-9 are the zones: `sComm`
`ZoneOutputPercentage`, `DamMinP` / `DamMaxP` (damper opening angles, 0-90°, not
percentages) and `sBindS.BindingList1`, the bound thermostat (byte-reversed
UniID; zeros when the zone is unused).

Not decoded yet: `RunningStatus` (bit 4 always on, bits 0-1 a slow state, the
byte from bit 8 a smoothly varying value between 4 and 16) and
`HeatPumpRunningTime` (not a counter: `15030100` → `15020101` → `15010101` over
two days). The heat pump's static pressure is not reported.
