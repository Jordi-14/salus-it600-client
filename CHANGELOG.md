# Changelog

## Unreleased

- **Altech air-to-air heat pump (ALTHRSQ800WRF zone thermostats + ALTHRCU800
  control box).** Based on real captures of the Altech app on a UG800 /
  ALTHCU800 installation (see `docs/altech-sq800.md`):
  - Fan only (`SystemMode` 7) and dry (8) modes.
  - The master zone (`sComm.HVACMaster`) also gets `SetManualSysMode` on a mode
    change, as the app does, so the other zones follow it.
  - Mode schedule of the master (`sTimeH.ModeScheduleEnable`):
    `schedule_enabled`, `set_climate_schedule_enabled()`.
  - Humidity (`sHumiS`), battery level (`sPowerS.BatteryRemaining`, instead of a
    door-sensor voltage curve that always read 100 %) and a battery problem
    binary sensor.
  - Optimum start / stop (`sComm.OptimizeStart` / `OptimizeStop`) and
    temperature offset (`sTherS.TempCalibration_x10`), with setters.
  - Holiday: `HoldType` 3, shown as the `Away` preset while active, with
    `holiday_start` / `holiday_end` decoded from `sTimeH.TimeHold`;
    `set_climate_holiday()` / `cancel_climate_holiday()`.
  - ALTHRCU800 control box: read-only sensors (master mode and fan, running and
    error status, running time, master thermostat, signal), per-zone damper
    output and min / max angles, and `set_control_box_zone_damper()`.
  - `scripts/dump_altech.py`: read-only dump of every Altech block, to compare
    before / after a change made in the Altech app.

## 0.9.0b2 - 2026-12-09

- **Fix: it600MINITRVs could stay unavailable for hours after a gateway
  restart.** After a restart the UG600 keeps an online TRV's record but has no
  `sIT600I` status block for it until the TRV next sends a message. The client
  skipped such records, so every entity for the TRV (heat, battery, problem,
  temperature, signal and Mode) stayed unavailable in Home Assistant, sometimes
  for hours. `poll_status()` now sends these TRVs the `B37` status request, which
  brings the block back within about 15 seconds; the device returns on a later
  poll. Whatever `mini_trv_request_report_after` is set to, including the
  default `None`, the request is sent straight away and, while the block is
  still missing, retried up to four times with exponential backoff, so a failed write
  or an unanswered request does not leave the TRV unavailable. After that, the
  TRV is asked again on the `mini_trv_request_report_after` schedule, or not at
  all when that is `None`. Offline TRVs, and TRVs in the middle of a mode change, are
  skipped. The first request for each TRV is logged at info.
- Add `IT600Gateway(mini_trv_request_report_after=seconds)` to ask each
  it600MINITRV for a status report when it has gone that long without sending
  one. When set, `poll_status()` writes
  the same `B37` status request the vendor app uses, once at startup (or when a
  TRV the gateway left out of a poll comes back) and then whenever a TRV has
  gone that long without a new report or a request; the reply shows up in a
  later poll. Offline TRVs and TRVs in the middle of a mode
  change are skipped, and a failed request is logged without failing the poll.
  Off by default (`None`), because the effect on the TRV's battery life has not
  been measured. The `IT600Gateway.mini_trv_request_report_after` property
  reads and changes the setting at runtime; the next poll uses the new value.
- `set_mini_trv_mode()` now keys its per-TRV lock on the device's unique ID, so a
  padded `device_id` shares the lock with the poll's report requests.

## 0.9.0b1 - 2026-12-06

- Add ALTHRSQ800WRF preset and mode commands through `sComm`/`sTherS`, and
  separate heating/cooling setpoints. Leaving standby clears the hold while
  active mode changes preserve the schedule or Eco preset.
- Recognize Altech thermostat data without requiring a fan section. Expose
  fan controls only when the payload reports a recognized fan mode. Preserve
  reported standby temperatures and normal write bounds (#76 in the integration).
- Add experimental `set_climate_device_display_resolution()` (0.5 °C / 0.1 °C)
  and `ClimateDevice.supports_display_resolution` for SQ610RFNH firmware
  00000054.
- Share one pending guard per device between Comfort Warm Floor and display
  resolution writes, which both send the whole B11 settings body. A pending
  write of either kind refuses the other with "Previous settings command is
  still pending or uncertain".

## 0.8.0 - 2026-11-08

- Promote 0.8.0b3 to stable with no runtime changes beyond the version bump.
- Includes MiniTRV temperature, mode and diagnostic support, retryable gateway
  startup failures, stricter setpoint validation and complete settings aliases.
- Comfort Warm Floor remains experimental and restricted to the verified
  SQ610RFNH / firmware 00000054 profile.

## 0.8.0b3 - 2026-11-08

- Keep gateway startup timeouts and connection failures retryable instead of
  reporting an invalid EUID when the web server responds before the device API.
  Preserve connection errors when reusing an already detected protocol too.

## 0.8.0b2 - 2026-11-05

- Add it600MINITRV entities: the TRV's own temperature (decoded from
  `sIT600I.CommandResponse_d`), RSSI and LQI diagnostic sensors, and a problem
  binary sensor for the `TRVError01`/`23`/`30`/`31` fault flags. The TRV
  temperature is decoded for both paired and unpaired TRVs, and keeps its last
  reading when a poll omits the report, as the
  signal sensors already do. it600Receiver also gets RSSI and LQI sensors when
  its payload carries them.
- The it600MINITRV heat sensor's attributes name the paired thermostat
  (`paired_thermostat_short_id`, plus `paired_thermostat_id` and
  `paired_thermostat_name` when that thermostat is on the same gateway).
- Add `IT600Gateway.set_mini_trv_mode()` and the `MiniTrvMode` enum to set an
  it600MINITRV to Auto, Manual On (open) or Manual Off (closed). The reported
  `sIT600I.Mode` is exposed as `BinarySensorDevice.mini_trv_mode`.
- Serialize overlapping mode changes for the same TRV, including the pause
  before its status request. Different TRVs can run independently.
- Export `decode_mini_trv_report()`, `MiniTrvReport` and `device_short_id()`
  from `salus_it600.parsers`.

## 0.8.0b1 - 2026-11-01

- Decode a complete Schedule alias when Status_2_d is present but incomplete.
- Reject non-finite numeric values and revalidate temperature limits after half-degree rounding.
- Add experimental, profile-gated SQ610RFNH/00000054 Comfort Warm Floor control.
  Preserve device-owned metadata, read fresh state and never replay B11 writes.
- Return on gateway acknowledgement; normal polling provides device confirmation.
  Resolve local pending writes from the controlled settings body and bound them
  to 120 seconds. Schedule changes and overwritten echoes do not trap commands.
- Include anonymized 75-write historical and two comfort-only hardware fixtures;
  actual stored-counter rollover remains unobserved.

## 0.7.0 - 2026-10-26

- Promote the tested 0.7.0b1 beta to stable with no runtime changes.

## 0.7.0b1 - 2026-10-22

Breaking changes (release as 0.7.0):

- Remove the unused update-callback API (`add_*_update_callback()` and
  `poll_status(send_callback=...)`). Call `poll_status()` and read the
  `get_*_devices()` caches instead.

Improvements:

- Add `IT600ValidationError` (also a `ValueError`) for command arguments the
  target device does not support, and `IT600DeviceNotFoundError` (also a
  `KeyError`) for device IDs missing from the cache. Existing `except
  ValueError` / `except KeyError` handlers keep working. `IT600Error` and both
  new exceptions are exported from `salus_it600`.
- `connect()` reuses an already-detected protocol instead of probing again.
- Fetch every device's details in one `deviceid` request per poll instead of
  one per device family (usually 2 requests per poll instead of up to 9). If
  the gateway rejects the combined request, leaves devices out, or drops it 3
  times in a row, the client goes back to per-family requests and logs this
  once at info level. `IT600Gateway.combined_detail_requests` shows which mode
  is active.
- Retry read requests once after the gateway drops the connection, as writes
  already were.
- Log timeouts, rejected commands and invalid JSON at debug level; the raised
  exceptions carry the detail. Log a device parse failure's traceback once,
  then at debug level, and warn about implausible SQ610 humidity only once.
- Use the vendor's fault descriptions for the it600WC wiring centre registers.

## 0.6.2 - 2026-10-07

- Add RSSI and LQI diagnostic sensors for thermostats, retaining the last reading
  when a poll omits these fields and following the parent device's availability.
- Add diagnostic-only connectivity, fault, RSSI and LQI data for it600WC wiring
  centres.
- Decode SQ610 advanced settings into a typed read-only model. PIN bytes and
  unverified fields remain excluded, with no write path.

## 0.6.1 - 2026-06-28

Bug fixes:

- Treat `RunningState` as a bitmask when deriving active heat/cool state, so
  FC600 fan-stage values such as `6`, `34`, and `66` report cooling instead of
  idle.
- Cover additional FC600 values observed during beta testing, including
  `129`/`193` for heat demand and `192` for no demand.

## 0.6.0 - 2026-05-23

Device support:

- Add SQ610 Away hold support.
- Report SQ610 and FC600 temporary schedule overrides as `Schedule Override`.
- Expose `Schedule Override` only while the gateway reports hold type `1`;
  selecting it is treated as a reported-state no-op rather than a command.

## 0.5.1 - 2026-05-08

Best-practice hardening:

- Use aiohttp response context managers with explicit per-request
  `ClientTimeout` handling for gateway probes, protocol detection, and
  encrypted command requests.
- Replace protocol-detection string matching with typed protocol errors for
  rejected or unsupported frames, HTTP errors, decrypt failures, and invalid
  decrypted responses.
- Make the demo CLI read-only by default, require `--yes` for write commands,
  and document the safe read-only and explicit write flows.
- Mark the package as typed with `py.typed` and include the marker in wheel and
  source distributions.

## 0.5.0 - 2026-05-04

Normalized climate model:

- Expose one richer `ClimateDevice` model for SQ610, FC600, TRV, and standard
  thermostats, including hold/system/running state, heat/cool setpoints,
  active ranges, controls, cooling capability source, online status, and
  whitelisted diagnostic fields.
- Route generic climate temperature, mode, preset, and lock writes through the
  correct device-family protocol path, removing the SQ610-specific public write
  methods.
- Select active heat/cool setpoints and ranges through shared normalized helper
  logic so all thermostat families follow the same rules where their protocol
  data overlaps.
- Treat `CoolingControl: 0` as valid proof that an SQ610 supports cooling; the
  value means cooling control is currently inactive, not unsupported.
- Include shared climate support fields for diagnostics across thermostat
  families without requiring Home Assistant to call `fetch_sq610_properties()`
  during normal polling.

## 0.4.9 - 2026-05-03

Bug fixes:

- Parse SQ610/SQ610NH keypad lock state from `sIT600TH.LockKey` so Home
  Assistant can create lock entities for Quantum thermostats.
- Send SQ610/SQ610NH keypad lock writes through `sIT600TH.SetLockKey` instead
  of the FC600-style `sTherUIS` path.

## 0.4.8 - 2026-05-03

Device support:

- Treat SR600 as a dry relay switch instead of a cover device.
- Keep RS600 cover payloads as covers while preserving separate RS600 relay
  endpoints as switches when the gateway exposes them.
- Allow SR600 relay payloads that also include level data to parse as switches
  rather than being skipped as cover-like payloads.

## 0.4.7 - 2026-05-03

Device support:

- Add ECM600 energy meter parsing from `sMeterS` payloads, exposing per-endpoint
  power, energy, and diagnostic battery sensors.
- Treat FC600 model variants such as `FC600NH` as fan-coil thermostats for
  parsing and climate write commands.

## 0.4.6 - 2026-05-02

Bug fixes:

- Send FC600 fan mode writes as `sFanS.SetFanMode`, matching the official
  Salus local app payload.

## 0.4.4 - 2026-04-29

Device metadata:

- Mark RS600/SR600 cover devices as Home Assistant `shutter` covers.

## 0.4.3 - 2026-04-29

P3 command reliability:

- Retry a transient gateway server disconnect once for encrypted write requests.
  Read requests are not retried, and writes still fail after the single retry.

## 0.4.2 - 2026-04-29

P2 maintainability:

- Add higher-level SQ610 client write methods for setpoint, HVAC mode, and
  preset/hold state so Home Assistant does not need to pass raw gateway
  property names.
- Remove the public raw SQ610 property write helper; SQ610 writes now go through
  semantic client methods only.
- Split gateway detail payload parsing into device-family modules under
  `salus_it600.parsers`.
- Add realistic JSON payload fixtures and parser regression tests for SQ610,
  FC600, TRV3RF, WLS600, TS600, SPE600, and RS600 devices.
- Document the model-shape decision to keep public device models as
  `NamedTuple` classes for now.

## 0.4.1 - 2026-04-29

P1 near-term hardening:

- Normalize ongoing gateway request failures before decrypting responses:
  non-200 HTTP responses now raise `IT600ConnectionError`, fixed-length gateway
  protocol frames now raise `IT600UnsupportedFirmwareError`, and decrypt
  failures now raise `IT600CommandError`.
- Add unit coverage for ongoing request HTTP errors, protocol frames, and
  decrypt failures.
- Add a GitHub issue form for client protocol, parsing, and command support
  reports.

P0 release hardening for the current `salus-it600-client 0.4.0` client line.

- Require the full Ruff check in CI instead of only syntax-critical rules.
- Require strict mypy in CI and the PyPI publish workflow.
- Tighten protocol connect typing by validating decrypted protocol responses
  are JSON objects before returning them.
