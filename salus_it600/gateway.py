"""Salus iT600 gateway API."""

import asyncio
import json
import logging
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Self, TypeVar

import aiohttp
from aiohttp import client_exceptions

from .comfort_warm_floor import (
    COMFORT_PENDING_SECONDS,
    NON_SETTINGS_RESPONSE,
    build_comfort_warm_floor_command,
    comfort_command_matches,
    comfort_command_response,
    validated_comfort_settings,
)
from .const import (
    COVER_POSITION_MAX,
    COVER_POSITION_MIN,
    FAN_MODE_AUTO,
    FAN_MODE_HIGH,
    FAN_MODE_LOW,
    FAN_MODE_MEDIUM,
    HVAC_MODE_AUTO,
    HVAC_MODE_COOL,
    HVAC_MODE_DRY,
    HVAC_MODE_FAN_ONLY,
    HVAC_MODE_HEAT,
    HVAC_MODE_OFF,
    PRESET_AWAY,
    PRESET_ECO,
    PRESET_OFF,
    PRESET_PERMANENT_HOLD,
    PRESET_SCHEDULE_OVERRIDE,
    TEMPERATURE_SCALE,
    FanMode,
    HoldType,
    MiniTrvMode,
    SystemMode,
)
from .device_models import (
    MODEL_EL600T,
    MODEL_MINI_TRV,
    is_altech_model,
    is_binary_sensor_summary,
    is_fan_coil_model,
    is_sq610_model,
    is_trv_model,
)
from .display_resolution import (
    DISPLAY_RESOLUTION_PENDING_SECONDS,
    build_display_resolution_command,
    display_resolution_applied,
    validated_display_settings,
)
from .encryptor import IT600Encryptor
from .exceptions import (
    IT600AuthenticationError,
    IT600CommandError,
    IT600ConnectionError,
    IT600DeviceNotFoundError,
    IT600UnsupportedFirmwareError,
    IT600ValidationError,
)
from .models import (
    BinarySensorDevice,
    ClimateDevice,
    CoverDevice,
    GatewayDevice,
    SensorDevice,
    SwitchDevice,
    active_climate_system_mode,
    active_temperature_range,
)
from .parsers import (
    PARSING_EXCEPTIONS,
    decode_mini_trv_report,
    device_short_id,
    is_control_box_summary,
    is_control_box_zone_summary,
    is_mini_trv_missing_status,
    parse_binary_diagnostic_devices,
    parse_binary_relay_sensor_devices,
    parse_binary_sensor_device,
    parse_climate_binary_sensor_devices,
    parse_climate_device,
    parse_climate_sensor_devices,
    parse_control_box_sensor_devices,
    parse_control_box_zone_sensor_devices,
    parse_cover_device,
    parse_meter_sensor_devices,
    parse_sensor_devices,
    parse_switch_device,
    parse_switch_sensor_devices,
    parse_wiring_centre_binary_sensor_devices,
    parse_wiring_centre_device,
    parse_wiring_centre_sensor_devices,
)
from .protocol import (
    GatewayProtocol,
    ProtocolDecryptFailed,
    ProtocolRejected,
    ProtocolUnsupported,
    parse_frame_33,
)
from .protocol_aes_cbc import AesCbcProtocol
from .protocol_aes_ccm import AesCcmProtocol

_LOGGER = logging.getLogger("salus_it600")

DEVICE_NOT_FOUND_ERROR = "{device_type} device not found with id: {device_id}"
_SQ610_WRITE_HEATING_SETPOINT = "SetHeatingSetpoint_x100"
_SQ610_WRITE_COOLING_SETPOINT = "SetCoolingSetpoint_x100"
_SQ610_WRITE_HOLD_TYPE = "SetHoldType"
_SQ610_WRITE_SYSTEM_MODE = "SetSystemMode"
_SQ610_WRITE_LOCK_KEY = "SetLockKey"
# it600MINITRV commands are raw strings written to `sIT600I.SetCommand_d`, as
# space-separated hex bytes. These are the ones the vendor app sends. After a
# mode change the app waits 4 seconds and asks the TRV for a status report
# (`B37`); this client does the same. The wait matters: a request
# written straight after the command cancels it. The gateway accepts any
# SetCommand_d string, so a wrong command fails silently.
_MINI_TRV_MODE_COMMANDS = {
    MiniTrvMode.AUTO: "42 33 38 31",
    MiniTrvMode.MANUAL_ON: "42 33 38 37",
    MiniTrvMode.MANUAL_OFF: "42 33 38 38",
}
_MINI_TRV_STATUS_REQUEST = "42 33 37 00 00 00 00 00 00 00 00 78"
_MINI_TRV_STATUS_REQUEST_DELAY = 4.0
# Exponential backoff for the status request sent to an online it600MINITRV
# with no `sIT600I` block (after a gateway restart), whatever
# `mini_trv_request_report_after` is. A failed write or an unanswered request
# is retried after the base delay, doubling each time, up to the retry limit.
# The base is about twice the longest reply time seen (about 15 seconds).
# Requests are only sent during polls, so each wait ends at the next poll.
_MINI_TRV_MISSING_STATUS_BACKOFF_BASE = 30.0
_MINI_TRV_MISSING_STATUS_MAX_RETRIES = 4
# The gateway drops idle keep-alive connections without telling the client, so
# the next request on a reused connection fails with ServerDisconnectedError.
# One retry opens a fresh connection for ordinary requests. Sequenced settings
# commands explicitly disable replay because their outcome can be uncertain.
_DISCONNECT_RETRY_ATTEMPTS = 2
_DISCONNECT_RETRY_DELAY = 0.2
# Consecutive connection failures on the combined detail request before the
# client stops trying it and keeps using one request per device family.
_COMBINED_DETAIL_FAILURE_LIMIT = 3
_FAN_COIL_PRESET_HOLD_TYPES = {
    PRESET_OFF: HoldType.STANDBY,
    PRESET_ECO: HoldType.ECO,
    PRESET_PERMANENT_HOLD: HoldType.PERMANENT_HOLD,
}
_HEAT_ONLY_PRESET_HOLD_TYPES = {
    PRESET_OFF: HoldType.STANDBY,
    PRESET_AWAY: HoldType.AWAY,
    PRESET_PERMANENT_HOLD: HoldType.PERMANENT_HOLD,
}
_SQ610_PRESET_HOLD_TYPES = {
    PRESET_OFF: HoldType.STANDBY,
    PRESET_AWAY: HoldType.AWAY,
    PRESET_PERMANENT_HOLD: HoldType.PERMANENT_HOLD,
}
_FAN_COIL_HVAC_MODES = {
    HVAC_MODE_HEAT: SystemMode.HEAT,
    HVAC_MODE_COOL: SystemMode.COOL,
}
_ALTH_HVAC_MODES = {
    HVAC_MODE_HEAT: SystemMode.HEAT,
    HVAC_MODE_COOL: SystemMode.COOL,
    HVAC_MODE_AUTO: SystemMode.AUTO,
    HVAC_MODE_FAN_ONLY: SystemMode.FAN_ONLY,
    HVAC_MODE_DRY: SystemMode.DRY,
}


# sTimeH.TimeHold as the Altech app writes it for a holiday (docs/altech-sq800.md):
# a header, then 14-character YYYYMMDDhhmmss slots, "f" when empty: start,
# empty, end, then five empty slots (120 characters).
_ALTH_TIME_HOLD_HEADER = "08ffffff"
_ALTH_TIME_HOLD_SLOT_FORMAT = "%Y%m%d%H%M%S"
_ALTH_TIME_HOLD_EMPTY_SLOT = "f" * 14
_ALTH_HOLIDAY_MIN_TEMPERATURE = 5.0
_ALTH_HOLIDAY_MAX_TEMPERATURE = 35.0


def _alth_time_hold(start: datetime, end: datetime) -> str:
    """Encode the TimeHold of an Altech holiday from ``start`` to ``end``."""
    return (
        _ALTH_TIME_HOLD_HEADER
        + start.strftime(_ALTH_TIME_HOLD_SLOT_FORMAT)
        + _ALTH_TIME_HOLD_EMPTY_SLOT
        + end.strftime(_ALTH_TIME_HOLD_SLOT_FORMAT)
        + _ALTH_TIME_HOLD_EMPTY_SLOT * 5
    )


def _altech_master(devices: dict[str, ClimateDevice]) -> ClimateDevice | None:
    """Return the Altech master zone: a gateway has one control box, so one master."""
    masters = [d for d in devices.values() if is_altech_model(d.model) and d.hvac_master]
    return masters[0] if len(masters) == 1 else None


def _restrict_altech_follower_modes(devices: dict[str, ClimateDevice]) -> dict[str, ClimateDevice]:
    """Offer an Altech follower zone only off and the master's mode, as the Altech app does."""
    master = _altech_master(devices)
    if master is None:
        return devices
    restricted = dict(devices)
    for unique_id, device in devices.items():
        if not is_altech_model(device.model) or device.hvac_master:
            continue
        # The follower's own mode stays listed while it catches up with the master.
        modes = dict.fromkeys(
            mode
            for mode in (HVAC_MODE_OFF, master.hvac_mode, device.hvac_mode)
            if mode in device.hvac_modes
        )
        restricted[unique_id] = replace(device, hvac_modes=tuple(modes))
    return restricted


_SQ610_HVAC_MODES = {
    HVAC_MODE_HEAT: SystemMode.HEAT,
    HVAC_MODE_COOL: SystemMode.COOL,
}
_HEAT_ONLY_HVAC_HOLD_TYPES = {
    HVAC_MODE_OFF: HoldType.STANDBY,
    HVAC_MODE_HEAT: HoldType.PERMANENT_HOLD,
}
_FAN_MODES = {
    FAN_MODE_AUTO: FanMode.AUTO,
    FAN_MODE_HIGH: FanMode.HIGH,
    FAN_MODE_MEDIUM: FanMode.MEDIUM,
    FAN_MODE_LOW: FanMode.LOW,
}
DeviceT = TypeVar(
    "DeviceT",
    ClimateDevice,
    BinarySensorDevice,
    SwitchDevice,
    CoverDevice,
    SensorDevice,
)


def _validate_non_empty_string(value: str, field_name: str) -> str:
    """Validate a public string argument and return its stripped value."""
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")

    normalized = value.strip()
    if not normalized:
        raise IT600ValidationError(f"{field_name} must not be empty")

    return normalized


def _validate_positive_number(value: float, field_name: str) -> int | float:
    """Validate a positive numeric argument."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} must be a number")
    if not math.isfinite(value) or value <= 0:
        raise IT600ValidationError(f"{field_name} must be a finite number greater than 0")
    return value


def _validate_mini_trv_request_report_after(
    value: float | None,
) -> int | float | None:
    """Validate `mini_trv_request_report_after`: None, or seconds greater than 0."""
    if value is None:
        return None
    return _validate_positive_number(value, "mini_trv_request_report_after")


def _validate_int_range(
    value: int,
    field_name: str,
    min_value: int,
    max_value: int,
) -> int:
    """Validate an integer argument against inclusive bounds."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer")
    if value < min_value or value > max_value:
        raise IT600ValidationError(
            f"{field_name} must be between {min_value} and {max_value} "
            "(both bounds inclusive)"
        )
    return value


def _validate_supported_value(
    value: str,
    field_name: str,
    supported_values: Sequence[str] | None,
) -> str:
    """Validate that a string argument is supported by the target device."""
    normalized = _validate_non_empty_string(value, field_name)
    if supported_values is not None and normalized not in supported_values:
        raise IT600ValidationError(
            f"{field_name} must be one of {sorted(supported_values)}, got "
            f"{normalized!r}"
        )
    return normalized


def _validate_setpoint(
    value: float,
    min_temp: float,
    max_temp: float,
) -> float:
    """Validate a temperature setpoint against the device-supported range."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("setpoint_celsius must be a number")

    setpoint = float(value)
    if not all(math.isfinite(item) for item in (setpoint, min_temp, max_temp)) or min_temp > max_temp:
        raise IT600ValidationError("setpoint and temperature bounds must be finite and ordered")
    if setpoint < min_temp or setpoint > max_temp:
        raise IT600ValidationError(f"setpoint_celsius must be between {min_temp} and {max_temp}")
    return setpoint


def _uses_cooling_setpoint(device: ClimateDevice) -> bool:
    """Return whether writes should target the cooling setpoint."""
    return active_climate_system_mode(
        system_mode=device.system_mode,
        hvac_mode=device.hvac_mode,
        running_state=device.running_state,
    ) == int(SystemMode.COOL)


def _active_temperature_write_range(device: ClimateDevice) -> tuple[float, float]:
    """Return the active heat/cool setpoint bounds with device min/max fallback."""
    min_temp, max_temp = active_temperature_range(
        system_mode=device.system_mode,
        min_heat_temp=device.min_heat_temp,
        max_heat_temp=device.max_heat_temp,
        min_cool_temp=device.min_cool_temp,
        max_cool_temp=device.max_cool_temp,
        hvac_mode=device.hvac_mode,
        running_state=device.running_state,
    )
    return (
        device.min_temp if min_temp is None else min_temp,
        device.max_temp if max_temp is None else max_temp,
    )


def _gateway_mac_from_readall(response: dict[str, Any]) -> str | None:
    """Return gateway MAC from a readall response, if present."""
    devices = response.get("id", [])
    if not isinstance(devices, list):
        return None

    for device in devices:
        if not isinstance(device, dict):
            continue
        gateway_mac = device.get("sGateway", {}).get("NetworkLANMAC")
        if isinstance(gateway_mac, str) and gateway_mac:
            return gateway_mac
    return None


def _validate_gateway_response(response: Any, context: str) -> dict[str, Any]:
    """Validate that a gateway response is a JSON object with a status field."""
    if not isinstance(response, dict):
        raise IT600CommandError(
            f"Gateway {context} response must be an object, got "
            f"{type(response).__name__}"
        )

    if "status" not in response:
        raise IT600CommandError(
            f"Gateway {context} response is missing 'status'. "
            f"Got keys: {sorted(response)}"
        )

    return response


def _validate_http_status(status: int, context: str) -> None:
    """Raise a typed exception for non-successful gateway HTTP responses."""
    if status == 200:
        return

    raise IT600ConnectionError(
        f"Gateway {context} request failed with HTTP status {status}"
    )


def _raise_for_gateway_frame(raw: bytes, context: str) -> None:
    """Raise a typed exception for known fixed-length gateway protocol frames."""
    frame = parse_frame_33(raw)
    if frame is None:
        return

    raise IT600UnsupportedFirmwareError(
        f"Gateway returned a {frame.trailer_name} frame during {context} request"
    )


def _response_items(response: Any, context: str) -> list[dict[str, Any]]:
    """Return and validate the device list from a gateway response."""
    response = _validate_gateway_response(response, context)
    items = response.get("id")
    if not isinstance(items, list):
        raise IT600CommandError(
            f"Gateway {context} response is missing list field 'id'. "
            f"Got keys: {sorted(response)}"
        )

    invalid_indexes = [
        index for index, item in enumerate(items) if not isinstance(item, dict)
    ]
    if invalid_indexes:
        raise IT600CommandError(
            f"Gateway {context} response contains non-object device entries "
            f"at indexes {invalid_indexes}"
        )

    return items


def _device_status_request_items(
    devices: list[Any],
    device_type: str,
) -> list[dict[str, dict[str, Any]]]:
    """Build deviceid request items, skipping malformed discovery entries."""
    request_items = []
    for device in devices:
        data = device.get("data") if isinstance(device, dict) else None
        if not isinstance(data, dict):
            _LOGGER.warning(
                "Skipping %s discovery entry without a data object: %r",
                device_type,
                device,
            )
            continue
        request_items.append({"data": data})

    return request_items


DetailIndex = dict[Any, list[dict[str, Any]]]


def _detail_items_by_device(items: list[dict[str, Any]]) -> DetailIndex:
    """Group detail payloads by UniID, keeping one per (UniID, Endpoint)."""
    grouped: DetailIndex = {}
    seen: set[tuple[Any, Any]] = set()
    for item in items:
        data = item.get("data")
        if not isinstance(data, dict):
            continue
        key = (data.get("UniID"), data.get("Endpoint"))
        if key in seen:
            continue
        seen.add(key)
        grouped.setdefault(key[0], []).append(item)
    return grouped


def _find_detail_items(
    grouped: Mapping[Any, list[dict[str, Any]]],
    request_data: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Return the detail payloads that answer one deviceid request item.

    Discovery summaries do not always carry an Endpoint while detail payloads
    do. Without an Endpoint the gateway answers with every endpoint of the
    device (for example both channels of a two-channel switch), so all of them
    are returned. With an Endpoint only that endpoint matches.
    """
    items = grouped.get(request_data.get("UniID"), [])
    if "Endpoint" not in request_data:
        return list(items)
    endpoint = request_data["Endpoint"]
    return [item for item in items if item["data"].get("Endpoint") == endpoint]


def _select_detail_items(
    grouped: Mapping[Any, list[dict[str, Any]]],
    request_items: list[dict[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Return the detail payloads for a family, each payload at most once.

    Overlapping discovery entries (one with and one without an Endpoint) match
    the same payload, which must not be parsed twice.
    """
    selected: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any]] = set()
    for request_item in request_items:
        for item in _find_detail_items(grouped, request_item["data"]):
            key = (item["data"].get("UniID"), item["data"].get("Endpoint"))
            if key not in seen:
                seen.add(key)
                selected.append(item)
    return selected


def _flatten_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Flatten nested gateway payload dictionaries into a single key/value map."""
    flattened: dict[str, Any] = {}

    def _walk(value: Any) -> None:
        if not isinstance(value, dict):
            return

        for nested_key, nested_value in value.items():
            if isinstance(nested_value, dict):
                _walk(nested_value)
            else:
                flattened[nested_key] = nested_value

    _walk(data)
    return flattened


@dataclass(frozen=True, slots=True, kw_only=True)
class _SettingsWrite:
    """One kind of B11 settings write: its checks, encoder and wording."""

    label: str
    setting: str
    title: str
    validate: Callable[..., bytes]
    build: Callable[[dict[str, Any], bool], str | None]
    applied: Callable[[dict[str, Any], str], bool]
    pending_seconds: float


@dataclass(frozen=True, slots=True, kw_only=True)
class _PendingSettingsWrite:
    """A sent settings command and how to tell that the device applied it."""

    command: str
    expires_at: float
    applied: Callable[[dict[str, Any], str], bool]


@dataclass
class _MiniTrvReportState:
    """When one it600MINITRV last reported, and when it was last asked to."""

    # The last `CommandResponse_d` seen. A changed value that decodes is a new
    # report; a poll that omits the field changes nothing.
    response: str | None = None
    # Loop times; None means unknown. The report already present on the first
    # poll has an unknown age, so it does not set `reported_at`.
    reported_at: float | None = None
    requested_at: float | None = None
    # Whether the last status request failed, so repeats are logged at debug.
    request_failed: bool = False
    # Status requests sent, including failed writes, since the TRV's record
    # lost its `sIT600I` block. The first is sent straight away and logged at
    # info; retries back off exponentially, then follow
    # `mini_trv_request_report_after`.
    missing_status_attempts: int = 0


class IT600Gateway:
    """Async client for one Salus UG600 local gateway."""

    def __init__(
        self,
        euid: str,
        host: str,
        port: int = 80,
        request_timeout: float = 5,
        session: aiohttp.ClientSession | None = None,
        debug: bool = False,
        mini_trv_request_report_after: float | None = None,
    ) -> None:
        """Create a gateway client.

        Args:
            euid: Gateway EUID printed on the gateway label, or the fallback
                zero EUID accepted by some installations.
            host: Gateway hostname or local IP address.
            port: Local gateway HTTP port.
            request_timeout: Per-request timeout in seconds.
            session: Optional externally managed aiohttp session.
            debug: Log raw encrypted-command JSON before encryption and after
                decryption.
            mini_trv_request_report_after: Seconds an it600MINITRV can go
                without a new report, or a request for one, before
                `poll_status()` asks it for one. None (default) turns this off;
                a TRV with no status after a gateway restart is still asked
                once.
        """
        euid = _validate_non_empty_string(euid, "euid")
        host = _validate_non_empty_string(host, "host")
        port = _validate_int_range(port, "port", 1, 65535)
        request_timeout = _validate_positive_number(
            request_timeout,
            "request_timeout",
        )
        mini_trv_request_report_after = _validate_mini_trv_request_report_after(
            mini_trv_request_report_after
        )

        self._euid = euid
        self._encryptor = IT600Encryptor(euid)
        self._protocol: GatewayProtocol | None = None
        self._host = host
        self._port = port
        self._request_timeout = request_timeout
        self._disconnect_retry_delay = _DISCONNECT_RETRY_DELAY
        self._debug = debug
        self._mini_trv_request_report_after = mini_trv_request_report_after
        self._lock = asyncio.Lock()  # Gateway supports very few concurrent requests
        # Every B11 settings write sends the whole settings body, so all of
        # them share one lock and one pending command per device.
        self._settings_write_lock = asyncio.Lock()
        self._pending_settings_writes: dict[str, _PendingSettingsWrite] = {}

        self._session = session
        self._close_session = False

        self._gateway_device: GatewayDevice | None = None

        self._climate_devices: dict[str, ClimateDevice] = {}
        # Climate device IDs by ZigBee short address, so an it600MINITRV can
        # name the thermostat it is paired to.
        self._climate_device_ids_by_short_id: dict[int, str] = {}

        self._binary_sensor_devices: dict[str, BinarySensorDevice] = {}
        self._climate_binary_sensor_devices: dict[str, BinarySensorDevice] = {}
        self._binary_sensor_diagnostic_devices: dict[str, BinarySensorDevice] = {}
        self._wiring_centre_binary_sensor_devices: dict[str, BinarySensorDevice] = {}

        self._switch_devices: dict[str, SwitchDevice] = {}

        self._cover_devices: dict[str, CoverDevice] = {}

        self._sensor_devices: dict[str, SensorDevice] = {}
        # Devices whose parse failure was already logged with a traceback.
        self._logged_parse_failures: set[tuple[str, str]] = set()
        # Detail payloads fetched for the whole poll in one deviceid request.
        self._prefetched_details: DetailIndex | None = None
        self._combined_detail_requests = True
        self._combined_detail_failures = 0
        self._climate_sensor_devices: dict[str, SensorDevice] = {}
        self._switch_sensor_devices: dict[str, SensorDevice] = {}
        self._meter_sensor_devices: dict[str, SensorDevice] = {}
        self._wiring_centre_sensor_devices: dict[str, SensorDevice] = {}
        self._control_box_sensor_devices: dict[str, SensorDevice] = {}
        # Damper angles written since the last control box poll, failed writes included.
        self._pending_damper_angles: dict[str, list[int]] = {}
        # UniID -> device "data" envelope for every ALTHRCU800 control box.
        self._control_boxes: dict[str, dict[str, Any]] = {}
        self._binary_sensor_sensor_devices: dict[str, SensorDevice] = {}
        # One lock per mini TRV, shared by every command sequence sent to it.
        # Ensures a command is executed to completion prior to commencing
        # the next for the same TRV.
        self._mini_trv_command_locks: dict[str, asyncio.Lock] = {}
        self._mini_trv_report_states: dict[str, _MiniTrvReportState] = {}
        # Online it600MINITRVs whose record in the last poll had no `sIT600I`
        # block, as unique ID -> the record's `data` envelope for writes.
        self._mini_trv_missing_status: dict[str, dict[str, Any]] = {}

    async def connect(self) -> str:
        """Validate gateway access and return the gateway MAC address.

        Raises:
            IT600ConnectionError: If the gateway cannot be reached or its
                device API is not ready.
            IT600AuthenticationError: If protocol detection receives only
                undecryptable replies, usually due to an invalid EUID.
            IT600CommandError: If the gateway response has no gateway device.
        """

        _LOGGER.debug("Trying to connect to gateway at %s", self._host)

        if self._session is None:
            self._session = aiohttp.ClientSession()
            self._close_session = True

        if self._protocol is None:
            return await self._connect_with_protocol_detection()

        # A responding web root does not establish that the encrypted device API
        # is ready. Preserve transport errors so callers can retry this connection.
        all_devices = await self._make_encrypted_request(
            "read", {"requestAttr": "readall"}
        )

        gateway = next(
            filter(
                lambda x: len(x.get("sGateway", {}).get("NetworkLANMAC", "")) > 0,
                _response_items(all_devices, "gateway discovery"),
            ),
            None,
        )

        if gateway is None:
            raise IT600CommandError(
                "Error occurred while communicating with iT600 gateway: "
                "response did not contain gateway information"
            )

        gateway_mac = gateway["sGateway"]["NetworkLANMAC"]
        if not isinstance(gateway_mac, str):
            raise IT600CommandError(
                "Gateway discovery response contained an invalid MAC address"
            )
        return gateway_mac

    def _log_parse_failure(
        self,
        device_type: str,
        unique_id: Any,
        err: Exception,
    ) -> None:
        """Log a device parse failure.

        A malformed device fails on every poll, so the traceback is logged once
        per device and later failures go to debug level.
        """
        key = (device_type, str(unique_id))
        if key in self._logged_parse_failures:
            _LOGGER.debug(
                "Failed to parse %s device %s: %r", device_type, unique_id, err
            )
            return
        self._logged_parse_failures.add(key)
        _LOGGER.error(
            "Failed to parse %s device %s; repeats are logged at debug level",
            device_type,
            unique_id,
            exc_info=err,
        )

    def _protocol_candidates(self) -> list[GatewayProtocol]:
        """Return protocol candidates in the order they should be attempted."""
        candidates: list[GatewayProtocol] = [
            AesCbcProtocol(self._euid),
            AesCbcProtocol(self._euid, aes128=True),
        ]
        try:
            candidates.append(AesCcmProtocol(self._euid))
        except ValueError:
            _LOGGER.debug("Skipping AES-CCM candidate because EUID is not hex")
        return candidates

    async def _connect_with_protocol_detection(self) -> str:
        """Detect the gateway encryption protocol and return the gateway MAC."""
        assert self._session is not None
        result: dict[str, Any] | None = None
        saw_reject = False
        saw_unsupported_protocol = False
        authentication_error: ProtocolDecryptFailed | None = None
        connection_error: Exception | None = None

        for protocol in self._protocol_candidates():
            try:
                _LOGGER.debug("Trying Salus protocol: %s", protocol.name)
                result = await protocol.connect(
                    self._session,
                    self._host,
                    self._port,
                    self._request_timeout,
                )
                self._protocol = protocol
                _LOGGER.debug("Salus protocol %s succeeded", protocol.name)
                break
            except (ProtocolRejected, ProtocolUnsupported) as exc:
                _LOGGER.debug("Salus protocol %s failed: %s", protocol.name, exc)
                if isinstance(exc, ProtocolRejected):
                    saw_reject = True
                else:
                    saw_unsupported_protocol = True
            except ProtocolDecryptFailed as exc:
                authentication_error = exc
                _LOGGER.debug("Salus protocol %s failed: %s", protocol.name, exc)
            except Exception as exc:  # noqa: BLE001 - keep probing the next protocol
                # A timeout or an unavailable device API says nothing about the
                # EUID, even if another candidate received an undecryptable reply.
                connection_error = exc
                _LOGGER.debug("Salus protocol %s failed: %s", protocol.name, exc)

        if result is not None:
            gateway_mac = _gateway_mac_from_readall(result)
            if gateway_mac is not None:
                return gateway_mac
            raise IT600CommandError(
                "Error occurred while communicating with iT600 gateway: "
                "response did not contain gateway information"
            )

        try:
            await self._probe_gateway_root()
        except (TimeoutError, client_exceptions.ClientError) as exc:
            raise IT600ConnectionError(
                "Error occurred while communicating with iT600 gateway: "
                "check if you have specified host/IP address correctly"
            ) from exc

        if saw_reject or saw_unsupported_protocol:
            raise IT600UnsupportedFirmwareError(
                "Gateway is reachable but uses an unsupported encryption protocol"
            )

        if authentication_error is not None and connection_error is None:
            raise IT600AuthenticationError(
                "Error occurred while communicating with iT600 gateway: "
                "check if you have specified EUID correctly"
            ) from authentication_error

        raise IT600ConnectionError(
            "Error occurred while communicating with iT600 gateway: "
            "device API is unavailable; try connecting again"
        ) from connection_error

    def _client_timeout(self) -> aiohttp.ClientTimeout:
        """Return the per-request timeout used for gateway HTTP calls."""
        return aiohttp.ClientTimeout(total=self._request_timeout)

    async def _probe_gateway_root(self) -> None:
        """Probe the gateway root endpoint with normal response cleanup."""
        if self._session is None:
            raise IT600ConnectionError("Gateway session has not been initialized")

        async with self._session.get(
            f"http://{self._host}:{self._port}/",
            timeout=self._client_timeout(),
        ) as resp:
            await resp.read()

    @property
    def combined_detail_requests(self) -> bool:
        """Return whether polls fetch all device details in one request.

        Starts True and switches to False for the rest of this client's life
        if the gateway rejects the combined request, leaves devices out of the
        answer, or drops it repeatedly.
        """
        return self._combined_detail_requests

    @property
    def mini_trv_request_report_after(self) -> int | float | None:
        """Seconds an it600MINITRV can go without a report before one is requested.

        None means `poll_status()` never asks on a schedule; it still asks a TRV
        once when its record has no `sIT600I` block after a gateway restart. It
        can be changed at any time and the next poll uses the new value. Each
        TRV's wait is measured from its last new report or request, so after a
        change the next poll asks every TRV that has already waited longer than
        the new value.
        """
        return self._mini_trv_request_report_after

    @mini_trv_request_report_after.setter
    def mini_trv_request_report_after(self, value: float | None) -> None:
        self._mini_trv_request_report_after = _validate_mini_trv_request_report_after(
            value
        )

    async def poll_status(self) -> None:
        """Refresh all known device collections from the gateway.

        The method performs a `readall` discovery request, then fetches the
        detailed status of every device. It asks for all devices in one
        `deviceid` request and falls back to one request per device family when
        the gateway does not handle that. Invalid individual devices are logged
        and skipped; gateway communication errors propagate to the caller.

        Afterwards, each online it600MINITRV whose record has no `sIT600I`
        block (after a gateway restart) is asked once for a status report,
        whatever `mini_trv_request_report_after` is. If that is set, each online
        it600MINITRV that has gone that many seconds without a new report or a
        request for one is asked too (see `_request_mini_trv_reports`). The
        reply shows up in a later poll.
        """

        all_devices = await self._make_encrypted_request(
            "read", {"requestAttr": "readall"}
        )

        device_items = _response_items(all_devices, "readall")

        gateway_devices = list(filter(lambda x: "sGateway" in x, device_items))
        climate_devices = list(
            filter(lambda x: ("sIT600TH" in x) or ("sTherS" in x), device_items)
        )
        wiring_centres = list(filter(lambda x: "sIT600WC" in x, device_items))
        control_boxes = list(filter(is_control_box_summary, device_items))
        control_box_ids = {
            box["data"]["UniID"]
            for box in control_boxes
            if isinstance(box.get("data"), dict) and "UniID" in box["data"]
        }
        control_box_zones = [
            item
            for item in device_items
            if isinstance(item, dict) and is_control_box_zone_summary(item, control_box_ids)
        ]
        binary_sensors = list(filter(is_binary_sensor_summary, device_items))
        sensors = list(filter(lambda x: "sTempS" in x, device_items))
        switches = list(filter(lambda x: "sOnOffS" in x, device_items))
        covers = list(filter(lambda x: "sLevelS" in x, device_items))
        meters = list(
            filter(
                lambda x: "sMeterS" in x and "sOnOffS" not in x,
                device_items,
            )
        )
        families = [
            gateway_devices,
            climate_devices,
            wiring_centres,
            control_boxes,
            control_box_zones,
            binary_sensors,
            sensors,
            switches,
            covers,
            meters,
        ]

        self._prefetched_details = await self._prefetch_device_details(families)
        try:
            await self._refresh_gateway_device(gateway_devices)
            await self._refresh_climate_devices(climate_devices)
            await self._refresh_wiring_centre_devices(wiring_centres)
            await self._refresh_control_box_devices(control_boxes, control_box_zones)
            await self._refresh_binary_sensor_devices(binary_sensors)
            await self._refresh_sensor_devices(sensors)
            await self._refresh_switch_devices(switches)
            await self._refresh_cover_devices(covers)
            await self._refresh_meter_devices(meters)
        finally:
            self._prefetched_details = None

        await self._request_mini_trv_reports()

    async def _prefetch_device_details(
        self,
        families: list[list[Any]],
    ) -> DetailIndex | None:
        """Fetch every device's detail payload in one deviceid request.

        Returns None, so each family is requested separately, when combined
        requests are disabled, when there is nothing to gain, or when the
        combined request fails. A rejected or incomplete answer disables the
        combined request for good; dropped connections disable it after a few
        consecutive failures.
        """
        if not self._combined_detail_requests:
            return None
        if sum(1 for family in families if family) < 2:
            return None

        request_items: list[dict[str, dict[str, Any]]] = []
        seen: set[tuple[Any, Any]] = set()
        for family in families:
            for device in family:
                data = device.get("data") if isinstance(device, dict) else None
                if not isinstance(data, dict):
                    continue
                key = (data.get("UniID"), data.get("Endpoint"))
                if key in seen:
                    continue
                seen.add(key)
                request_items.append({"data": data})
        if not request_items:
            return None

        try:
            response = await self._make_encrypted_request(
                "read",
                {"requestAttr": "deviceid", "id": request_items},
            )
            items = _response_items(response, "combined device detail")
        except IT600CommandError as err:
            self._disable_combined_detail_requests(f"gateway rejected it: {err}")
            return None
        except IT600ConnectionError as err:
            self._combined_detail_failures += 1
            _LOGGER.debug(
                "Combined device detail request failed (%s/%s): %s",
                self._combined_detail_failures,
                _COMBINED_DETAIL_FAILURE_LIMIT,
                err,
            )
            if self._combined_detail_failures >= _COMBINED_DETAIL_FAILURE_LIMIT:
                self._disable_combined_detail_requests("repeated connection failures")
            return None

        indexed = _detail_items_by_device(items)
        missing = [
            item["data"].get("UniID")
            for item in request_items
            if not _find_detail_items(indexed, item["data"])
        ]
        if missing:
            self._disable_combined_detail_requests(
                f"answer left out {len(missing)} of {len(request_items)} devices"
            )
            return None

        self._combined_detail_failures = 0
        return indexed

    def _disable_combined_detail_requests(self, reason: str) -> None:
        """Switch to one deviceid request per device family."""
        self._combined_detail_requests = False
        _LOGGER.info(
            "Requesting Salus device details per device family from now on "
            "because the combined request did not work (%s)",
            reason,
        )

    async def _refresh_device_collection(
        self,
        devices: list[Any],
        device_type: str,
        state_attr: str,
        parser: Callable[[dict[str, Any]], Any | None],
    ) -> None:
        """Refresh one device collection using a parser for that device type."""
        local_devices: dict[str, Any] = {}

        for device_status in await self._device_detail_statuses(devices, device_type):
            unique_id = device_status.get("data", {}).get("UniID")
            try:
                device = parser(device_status)
            except PARSING_EXCEPTIONS as err:
                self._log_parse_failure(device_type, unique_id, err)
                continue

            if device is None:
                continue

            local_devices[device.unique_id] = device

        setattr(self, state_attr, local_devices)
        _LOGGER.debug(
            "Refreshed %s %s devices",
            len(local_devices),
            device_type,
        )

    async def _device_detail_statuses(
        self,
        devices: list[Any],
        device_type: str,
    ) -> list[dict[str, Any]]:
        """Fetch detailed status payloads for one device family."""
        if not devices:
            return []

        request_items = _device_status_request_items(devices, device_type)
        if not request_items:
            return []

        prefetched = self._prefetched_details
        if prefetched is not None:
            return _select_detail_items(prefetched, request_items)

        status = await self._make_encrypted_request(
            "read",
            {"requestAttr": "deviceid", "id": request_items},
        )
        return _response_items(status, f"{device_type} device detail")

    async def _refresh_gateway_device(
        self,
        devices: list[Any],
    ) -> None:
        local_device: GatewayDevice | None = None

        for device_status in await self._device_detail_statuses(devices, "gateway"):
            unique_id = device_status.get("sGateway", {}).get("NetworkLANMAC", None)

            if unique_id is None:
                continue

            model: str | None = device_status.get("sGateway", {}).get(
                "ModelIdentifier", None
            )

            try:
                local_device = GatewayDevice(
                    name=model or unique_id,
                    unique_id=unique_id,
                    data=device_status["data"],
                    manufacturer=device_status.get("sBasicS", {}).get(
                        "ManufactureName", "SALUS"
                    ),
                    model=model,
                    sw_version=device_status.get("sOTA", {}).get(
                        "OTAFirmwareVersion_d", None
                    ),
                )
            except PARSING_EXCEPTIONS as err:
                self._log_parse_failure("gateway", unique_id, err)

        self._gateway_device = local_device
        _LOGGER.debug("Refreshed gateway device")

    async def _refresh_cover_devices(
        self,
        devices: list[Any],
    ) -> None:
        await self._refresh_device_collection(
            devices,
            "cover",
            "_cover_devices",
            parse_cover_device,
        )

    async def _refresh_switch_devices(
        self,
        devices: list[Any],
    ) -> None:
        local_devices: dict[str, SwitchDevice] = {}
        sensor_devices: dict[str, SensorDevice] = {}

        for device_status in await self._device_detail_statuses(devices, "switch"):
            unique_id = device_status.get("data", {}).get("UniID")
            try:
                device = parse_switch_device(device_status)
                sensors = parse_switch_sensor_devices(device_status)
            except PARSING_EXCEPTIONS as err:
                self._log_parse_failure("switch", unique_id, err)
                continue

            if device is not None:
                local_devices[device.unique_id] = device

            for sensor in sensors:
                sensor_devices[sensor.unique_id] = sensor

        self._switch_devices = local_devices
        self._switch_sensor_devices = sensor_devices
        _LOGGER.debug("Refreshed %s switch devices", len(local_devices))

    async def _refresh_sensor_devices(
        self,
        devices: list[Any],
    ) -> None:
        local_devices: dict[str, SensorDevice] = {}

        for device_status in await self._device_detail_statuses(devices, "sensor"):
            unique_id = device_status.get("data", {}).get("UniID")
            try:
                sensors = parse_sensor_devices(device_status)
            except PARSING_EXCEPTIONS as err:
                self._log_parse_failure("sensor", unique_id, err)
                continue

            for sensor in sensors:
                local_devices[sensor.unique_id] = sensor

        self._sensor_devices = local_devices
        _LOGGER.debug("Refreshed %s sensor devices", len(local_devices))

    async def _refresh_meter_devices(
        self,
        devices: list[Any],
    ) -> None:
        sensor_devices: dict[str, SensorDevice] = {}

        for device_status in await self._device_detail_statuses(devices, "meter"):
            unique_id = device_status.get("data", {}).get("UniID")
            try:
                sensors = parse_meter_sensor_devices(device_status)
            except PARSING_EXCEPTIONS as err:
                self._log_parse_failure("meter", unique_id, err)
                continue

            for sensor in sensors:
                sensor_devices[sensor.unique_id] = sensor

        self._meter_sensor_devices = sensor_devices
        _LOGGER.debug("Refreshed %s meter sensor devices", len(sensor_devices))

    async def _refresh_binary_sensor_devices(
        self,
        devices: list[Any],
    ) -> None:
        local_devices: dict[str, BinarySensorDevice] = {}
        diagnostic_devices: dict[str, BinarySensorDevice] = {}
        sensor_devices: dict[str, SensorDevice] = {}
        missing_status: dict[str, dict[str, Any]] = {}

        # Signal-quality and MiniTRV temperature readings are not in every
        # poll, so the previous collection is handed to the parser to carry
        # the last known value forward.
        previous_sensors = self._binary_sensor_sensor_devices
        # Climate devices are refreshed first in each poll, so this matches
        # the thermostats of the current poll.
        paired_thermostats = {
            short_id: self._climate_devices[device_id]
            for short_id, device_id in self._climate_device_ids_by_short_id.items()
            if device_id in self._climate_devices
        }

        for device_status in await self._device_detail_statuses(
            devices,
            "binary sensor",
        ):
            unique_id = device_status.get("data", {}).get("UniID")
            try:
                device = parse_binary_sensor_device(
                    device_status,
                    paired_thermostats,
                )
                diagnostics = parse_binary_diagnostic_devices(device_status)
                sensors = parse_binary_relay_sensor_devices(
                    device_status,
                    previous_sensors,
                )
            except PARSING_EXCEPTIONS as err:
                self._log_parse_failure("binary sensor", unique_id, err)
                continue

            if device is not None:
                local_devices[device.unique_id] = device
                if device.model == MODEL_MINI_TRV:
                    self._note_mini_trv_report(device.unique_id, device_status)
                    self._mini_trv_report_state(
                        device.unique_id
                    ).missing_status_attempts = 0
            elif is_mini_trv_missing_status(device_status):
                missing_status[unique_id] = device_status["data"]

            for diagnostic in diagnostics:
                diagnostic_devices[diagnostic.unique_id] = diagnostic

            for sensor in sensors:
                sensor_devices[sensor.unique_id] = sensor

        self._binary_sensor_devices = local_devices
        self._binary_sensor_diagnostic_devices = diagnostic_devices
        self._mini_trv_missing_status = missing_status
        # Forget report state for TRVs missing from this poll (offline ones are
        # still listed), so the dict doesn't keep removed devices. A TRV that
        # returns is treated like one seen at startup and asked straight away.
        # A TRV whose record has no `sIT600I` block keeps its state, so the
        # request that brings the block back also starts its wait.
        for device_id in (
            self._mini_trv_report_states.keys()
            - local_devices.keys()
            - missing_status.keys()
        ):
            del self._mini_trv_report_states[device_id]
        self._binary_sensor_sensor_devices = sensor_devices
        _LOGGER.debug("Refreshed %s binary sensor devices", len(local_devices))

    async def _refresh_climate_devices(
        self,
        devices: list[Any],
    ) -> None:
        local_devices: dict[str, ClimateDevice] = {}
        sensor_devices: dict[str, SensorDevice] = {}
        binary_devices: dict[str, BinarySensorDevice] = {}
        device_ids_by_short_id: dict[int, str] = {}

        # Signal-quality readings are absent from most polls even for healthy
        # devices, so the previous collection is handed to the parser to carry
        # the last known value forward.
        previous_sensors = self._climate_sensor_devices

        for device_status in await self._device_detail_statuses(devices, "climate"):
            unique_id = device_status.get("data", {}).get("UniID")
            try:
                device = parse_climate_device(device_status)
                if device is None:
                    continue
                sensors = parse_climate_sensor_devices(
                    device_status,
                    device,
                    previous_sensors,
                )
                binary_sensors = parse_climate_binary_sensor_devices(
                    device_status,
                    device,
                )
            except PARSING_EXCEPTIONS as err:
                self._log_parse_failure("climate", unique_id, err)
                continue

            local_devices[device.unique_id] = device

            short_id = device_short_id(device_status)
            if short_id is not None:
                device_ids_by_short_id[short_id] = device.unique_id

            for sensor in sensors:
                sensor_devices[sensor.unique_id] = sensor

            for binary_sensor in binary_sensors:
                binary_devices[binary_sensor.unique_id] = binary_sensor

        self._climate_devices = _restrict_altech_follower_modes(local_devices)
        self._climate_device_ids_by_short_id = device_ids_by_short_id
        self._climate_sensor_devices = sensor_devices
        self._climate_binary_sensor_devices = binary_devices
        _LOGGER.debug("Refreshed %s climate devices", len(local_devices))

    async def _refresh_control_box_devices(
        self,
        devices: list[Any],
        zones: list[Any] | None = None,
    ) -> None:
        thermostat_names = {
            device.unique_id.lower(): device.name
            for device in self._climate_devices.values()
            if isinstance(device.unique_id, str) and isinstance(device.name, str)
        }
        sensor_devices: dict[str, SensorDevice] = {}
        control_boxes: dict[str, dict[str, Any]] = {}

        for device_status in await self._device_detail_statuses(
            devices,
            "control box",
        ):
            data = device_status.get("data")
            unique_id = data.get("UniID") if isinstance(data, dict) else None
            try:
                sensors = parse_control_box_sensor_devices(
                    device_status,
                    thermostat_names,
                )
            except PARSING_EXCEPTIONS as err:
                self._log_parse_failure("control box", unique_id, err)
                continue

            if unique_id is not None and isinstance(data, dict):
                control_boxes[unique_id] = data
            for sensor in sensors:
                sensor_devices[sensor.unique_id] = sensor

        for zone_status in await self._device_detail_statuses(
            zones or [],
            "control box zone",
        ):
            box_name = None
            zone_data = zone_status.get("data")
            box_id = zone_data.get("UniID") if isinstance(zone_data, dict) else None
            box_sensor = sensor_devices.get(box_id) if isinstance(box_id, str) else None
            if box_sensor is not None:
                box_name = box_sensor.name
            try:
                zone_sensors = parse_control_box_zone_sensor_devices(
                    zone_status,
                    thermostat_names,
                    box_name,
                )
            except PARSING_EXCEPTIONS as err:
                self._log_parse_failure("control box zone", box_id, err)
                continue
            for sensor in zone_sensors:
                sensor_devices[sensor.unique_id] = sensor

        self._control_boxes = control_boxes
        self._control_box_sensor_devices = sensor_devices
        self._pending_damper_angles = {}
        _LOGGER.debug("Refreshed %s control box devices", len(control_boxes))

    async def _refresh_wiring_centre_devices(
        self,
        devices: list[Any],
    ) -> None:
        binary_devices: dict[str, BinarySensorDevice] = {}
        sensor_devices: dict[str, SensorDevice] = {}

        # Signal-quality readings are absent from most polls even for healthy
        # devices, so the previous collection is handed to the parser to carry
        # the last known value forward.
        previous_sensors = self._wiring_centre_sensor_devices

        for device_status in await self._device_detail_statuses(
            devices,
            "wiring centre",
        ):
            unique_id = device_status.get("data", {}).get("UniID")
            try:
                connectivity = parse_wiring_centre_device(device_status)
                problem_sensors = parse_wiring_centre_binary_sensor_devices(
                    device_status,
                )
                signal_sensors = parse_wiring_centre_sensor_devices(
                    device_status,
                    previous_sensors,
                )
            except PARSING_EXCEPTIONS as err:
                self._log_parse_failure("wiring centre", unique_id, err)
                continue

            if connectivity is not None:
                binary_devices[connectivity.unique_id] = connectivity

            for problem_sensor in problem_sensors:
                binary_devices[problem_sensor.unique_id] = problem_sensor

            for signal_sensor in signal_sensors:
                sensor_devices[signal_sensor.unique_id] = signal_sensor

        self._wiring_centre_binary_sensor_devices = binary_devices
        self._wiring_centre_sensor_devices = sensor_devices
        _LOGGER.debug("Refreshed %s wiring centre devices", len(binary_devices))

    @staticmethod
    def _validate_device_id(device_id: str) -> str:
        return _validate_non_empty_string(device_id, "device_id")

    def _mini_trv_command_lock(self, device_id: str) -> asyncio.Lock:
        """Return the lock that serializes command sequences for one mini TRV.

        Every multi-step command sent to a mini TRV must hold this lock, so an
        in-progress request cannot be cut short by another command.
        """

        return self._mini_trv_command_locks.setdefault(device_id, asyncio.Lock())

    def _mini_trv_report_time(self) -> float:
        return asyncio.get_running_loop().time()

    def _mini_trv_report_state(self, device_id: str) -> _MiniTrvReportState:
        return self._mini_trv_report_states.setdefault(device_id, _MiniTrvReportState())

    def _note_mini_trv_report(
        self,
        device_id: str,
        device_status: dict[str, Any],
    ) -> None:
        """Record when an it600MINITRV's `CommandResponse_d` holds a new report.

        The gateway keeps the last report, so a new one shows up as a changed
        value. A value that does not decode, such as another kind of response,
        is not a status report and does not count.
        """
        sit600i = device_status.get("sIT600I")
        response = sit600i.get("CommandResponse_d") if isinstance(sit600i, dict) else None
        state = self._mini_trv_report_state(device_id)
        if not isinstance(response, str) or not response or response == state.response:
            return

        first_seen = state.response is None
        state.response = response
        if not first_seen and decode_mini_trv_report(response) is not None:
            state.reported_at = self._mini_trv_report_time()
            state.request_failed = False

    def _mini_trv_report_request_due(self, state: _MiniTrvReportState, now: float) -> bool:
        request_after = self._mini_trv_request_report_after
        if request_after is None:
            return False
        times = [t for t in (state.reported_at, state.requested_at) if t is not None]
        return not times or now - max(times) >= request_after

    def _mini_trv_missing_status_request_due(
        self,
        state: _MiniTrvReportState,
        now: float,
    ) -> bool:
        """Return whether a TRV with no `sIT600I` block should be asked again.

        Retries back off exponentially from the last request; once they are
        used up, only `mini_trv_request_report_after` applies.
        """
        attempts = state.missing_status_attempts
        if attempts == 0 or state.requested_at is None:
            return True
        if attempts <= _MINI_TRV_MISSING_STATUS_MAX_RETRIES:
            backoff = _MINI_TRV_MISSING_STATUS_BACKOFF_BASE * 2 ** (attempts - 1)
            if now - state.requested_at >= backoff:
                return True
        return self._mini_trv_report_request_due(state, now)

    async def _request_mini_trv_reports(self) -> None:
        """Ask it600MINITRVs for a status report where one is needed.

        Two cases, each TRV at most once per poll:

        - An online TRV whose record has no `sIT600I` block, which happens
          after a gateway restart, has no device until the TRV sends a
          message. Whatever `mini_trv_request_report_after` is, it is asked
          straight away and, while the block is still missing, retried with
          exponential backoff, since a write can fail or go unanswered. After
          the last retry it follows the schedule below; with None it is not
          asked again.
        - When `mini_trv_request_report_after` is set, an online TRV that has
          gone that long without a new report or a request is asked.

        A TRV is skipped while another command sequence for it holds its lock:
        `set_mini_trv_mode()` asks for a report itself, and a request written
        during its pause would cancel the mode command. A failed request is
        logged and counts as a request for the schedule; it does not fail the
        poll.
        """
        for device_id, data in list(self._mini_trv_missing_status.items()):
            state = self._mini_trv_report_state(device_id)
            lock = self._mini_trv_command_lock(device_id)
            if lock.locked() or not self._mini_trv_missing_status_request_due(
                state, self._mini_trv_report_time()
            ):
                continue

            async with lock:
                state.missing_status_attempts += 1
                if await self._send_mini_trv_status_request(device_id, data, state):
                    log = _LOGGER.info if state.missing_status_attempts == 1 else _LOGGER.debug
                    log(
                        "it600MINITRV %s has no status on the gateway (usually after "
                        "a gateway restart); asked it for a status report (attempt %s)",
                        device_id,
                        state.missing_status_attempts,
                    )

        if self._mini_trv_request_report_after is None:
            return

        for device_id, device in list(self._binary_sensor_devices.items()):
            if device.model != MODEL_MINI_TRV or not device.available:
                continue
            state = self._mini_trv_report_state(device_id)
            lock = self._mini_trv_command_lock(device_id)
            if lock.locked() or not self._mini_trv_report_request_due(
                state, self._mini_trv_report_time()
            ):
                continue

            async with lock:
                if await self._send_mini_trv_status_request(
                    device_id, device.data, state
                ):
                    _LOGGER.debug("Asked it600MINITRV %s for a status report", device_id)

    async def _send_mini_trv_status_request(
        self,
        device_id: str,
        data: dict[str, Any],
        state: _MiniTrvReportState,
    ) -> bool:
        """Write the status request to one it600MINITRV; return whether it was sent.

        The caller holds the TRV's command lock. The gateway answers `success`
        to any `SetCommand_d`, so only a later poll shows whether it worked.
        """
        state.requested_at = self._mini_trv_report_time()
        try:
            await self._write_device_data(
                data,
                {"sIT600I": {"SetCommand_d": _MINI_TRV_STATUS_REQUEST}},
            )
        except (IT600CommandError, IT600ConnectionError) as err:
            log = _LOGGER.debug if state.request_failed else _LOGGER.warning
            log(
                "Could not ask it600MINITRV %s for a status report: %s",
                device_id,
                err,
            )
            state.request_failed = True
            return False
        state.request_failed = False
        return True

    def _require_device(
        self,
        device_id: str,
        devices: Mapping[str, DeviceT],
        device_type: str,
    ) -> DeviceT:
        device_id = self._validate_device_id(device_id)
        device = devices.get(device_id)
        if device is None:
            raise IT600DeviceNotFoundError(
                DEVICE_NOT_FOUND_ERROR.format(
                    device_type=device_type,
                    device_id=device_id,
                )
            )
        return device

    def get_gateway_device(self) -> GatewayDevice | None:
        """Return the cached gateway device, if `poll_status()` has found it."""

        return self._gateway_device

    def get_climate_devices(self) -> dict[str, ClimateDevice]:
        """Return cached climate devices keyed by unique device ID."""

        return self._climate_devices

    def get_climate_device(self, device_id: str) -> ClimateDevice | None:
        """Return one cached climate device, or None if it is not loaded."""

        device_id = self._validate_device_id(device_id)
        return self._climate_devices.get(device_id)

    def get_binary_sensor_devices(self) -> dict[str, BinarySensorDevice]:
        """Return cached binary sensor devices keyed by unique device ID."""

        return {
            **self._binary_sensor_devices,
            **self._climate_binary_sensor_devices,
            **self._binary_sensor_diagnostic_devices,
            **self._wiring_centre_binary_sensor_devices,
        }

    def get_binary_sensor_device(self, device_id: str) -> BinarySensorDevice | None:
        """Return one cached binary sensor device, or None if it is not loaded."""

        device_id = self._validate_device_id(device_id)
        return (
            self._binary_sensor_devices.get(device_id)
            or self._climate_binary_sensor_devices.get(device_id)
            or self._binary_sensor_diagnostic_devices.get(device_id)
            or self._wiring_centre_binary_sensor_devices.get(device_id)
        )

    def get_switch_devices(self) -> dict[str, SwitchDevice]:
        """Return cached switch devices keyed by unique device ID."""

        return self._switch_devices

    def get_switch_device(self, device_id: str) -> SwitchDevice | None:
        """Return one cached switch device, or None if it is not loaded."""

        device_id = self._validate_device_id(device_id)
        return self._switch_devices.get(device_id)

    def get_cover_devices(self) -> dict[str, CoverDevice]:
        """Return cached cover devices keyed by unique device ID."""

        return self._cover_devices

    def get_cover_device(self, device_id: str) -> CoverDevice | None:
        """Return one cached cover device, or None if it is not loaded."""

        device_id = self._validate_device_id(device_id)
        return self._cover_devices.get(device_id)

    def get_sensor_devices(self) -> dict[str, SensorDevice]:
        """Return cached sensor devices keyed by unique device ID."""

        return {
            **self._sensor_devices,
            **self._climate_sensor_devices,
            **self._switch_sensor_devices,
            **self._meter_sensor_devices,
            **self._wiring_centre_sensor_devices,
            **self._control_box_sensor_devices,
            **self._binary_sensor_sensor_devices,
        }

    def get_sensor_device(self, device_id: str) -> SensorDevice | None:
        """Return one cached sensor device, or None if it is not loaded."""

        device_id = self._validate_device_id(device_id)
        return (
            self._sensor_devices.get(device_id)
            or self._climate_sensor_devices.get(device_id)
            or self._switch_sensor_devices.get(device_id)
            or self._meter_sensor_devices.get(device_id)
            or self._wiring_centre_sensor_devices.get(device_id)
            or self._control_box_sensor_devices.get(device_id)
            or self._binary_sensor_sensor_devices.get(device_id)
        )

    async def fetch_sq610_properties(
        self,
        device_ids: Sequence[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Fetch flattened raw gateway properties for cached SQ610 devices.

        Args:
            device_ids: Optional SQ610 climate device IDs. When omitted, all
                cached SQ610 climate devices are fetched.

        Raises:
            IT600DeviceNotFoundError: If a requested device is not in the
                climate cache.
            IT600ValidationError: If a requested device is not an SQ610 model.
            IT600ConnectionError: If the gateway cannot be reached.
            IT600CommandError: If the gateway response is invalid or rejected.
        """
        if isinstance(device_ids, str):
            raise TypeError("device_ids must be a sequence of strings, not a string")

        if device_ids is None:
            devices = [
                device
                for device in self._climate_devices.values()
                if is_sq610_model(device.model)
            ]
        else:
            devices = []
            for device_id in device_ids:
                device = self._require_device(
                    device_id,
                    self._climate_devices,
                    "climate",
                )
                if not is_sq610_model(device.model):
                    raise IT600ValidationError(f"climate device {device_id!r} is not an SQ610")
                devices.append(device)

        if not devices:
            return {}

        response = await self._make_encrypted_request(
            "read",
            {
                "requestAttr": "deviceid",
                "id": [{"data": device.data} for device in devices],
            },
        )

        raw_properties: dict[str, dict[str, Any]] = {}
        for device_status in _response_items(response, "SQ610 device detail"):
            unique_id = device_status.get("data", {}).get("UniID")
            if isinstance(unique_id, str):
                raw_properties[unique_id] = _flatten_dict(device_status)

        return raw_properties

    def _settings_write_time(self) -> float:
        return asyncio.get_running_loop().time()

    async def _read_settings_status(
        self, device: ClimateDevice, write: _SettingsWrite,
    ) -> dict[str, Any]:
        """Read one fresh matching online device; never replay a settings write."""
        response = await self._make_encrypted_request(
            "read", {"requestAttr": "deviceid", "id": [{"data": device.data}]},
        )
        matches = [item for item in _response_items(response, f"{write.label} detail")
                   if item.get("data") == device.data and item.get("status") == "success"]
        if len(matches) != 1:
            raise IT600CommandError(f"Expected one successful {write.label} device response")
        status = matches[0]
        if status.get("sZDOInfo", {}).get("OnlineStatus_i") != 1:
            raise IT600ValidationError(f"Cannot change {write.setting} on an offline device")
        write.validate(status, check_command=False)
        return status

    @staticmethod
    def _pending_write_applied(status: dict[str, Any], pending: _PendingSettingsWrite) -> bool:
        """Return whether the device reports a pending write, of either kind.

        Another kind's check may reject the fresh snapshot, for example after a
        mode change. That is not confirmation; the pending expiry still applies.
        """
        try:
            return pending.applied(status, pending.command)
        except IT600ValidationError:
            return False

    async def _write_settings_body(self, device: ClimateDevice, write: _SettingsWrite) -> None:
        """Send one B11 settings write under the shared per-device pending guard.

        Any local settings write the device has not applied blocks every other
        one until it is applied or expires, because each write carries the whole
        body and would restore the settings the device still reports.
        """
        if not device.available:
            raise IT600ValidationError(f"Cannot change {write.setting} on an offline device")
        async with self._settings_write_lock:
            status = await self._read_settings_status(device, write)
            pending = self._pending_settings_writes.get(device.unique_id)
            expired_command = None
            if pending is not None:
                if self._pending_write_applied(status, pending):
                    del self._pending_settings_writes[device.unique_id]
                elif self._settings_write_time() < pending.expires_at:
                    raise IT600ValidationError("Previous settings command is still pending or uncertain")
                else:
                    # Expiry ends blocking, but keep the local identity until
                    # recovery succeeds. A failed stability read must not turn
                    # this known echo into an unknown external command.
                    expired_command = pending.command
            echo = comfort_command_response(status)
            # Only a known, expired local echo may bypass the in-flight echo
            # check. Unknown external commands still use the strict guard.
            stale_local_echo = expired_command is not None and echo == expired_command.lower() + "00"
            original = write.validate(status, check_command=not stale_local_echo)
            if stale_local_echo or echo == NON_SETTINGS_RESPONSE:
                await asyncio.sleep(2)
                stable = await self._read_settings_status(device, write)
                if write.validate(stable, check_command=False) != original:
                    raise IT600ValidationError(f"{write.title} settings changed during stability check")
                if comfort_command_response(stable) != echo:
                    stale_local_echo = False
                    write.validate(stable)
                status = stable
            command = write.build(status, not stale_local_echo)
            if command is None:
                return
            self._pending_settings_writes[device.unique_id] = _PendingSettingsWrite(
                command=command,
                expires_at=self._settings_write_time() + write.pending_seconds,
                applied=write.applied,
            )
            result = await self._make_encrypted_request(
                "write", {"requestAttr": "write", "id": [
                    {"data": device.data, "sIT600I": {"SetCommand_d": command}},
                ]}, retry_disconnect=False,
            )
            items = _response_items(result, f"{write.label} write")
            if (len(items) != 1 or items[0].get("status") != "success"
                    or items[0].get("data", {}).get("UniID") != device.unique_id
                    or items[0].get("data", {}).get("Endpoint") != device.data.get("Endpoint")):
                raise IT600CommandError(f"Gateway did not acknowledge the {write.label} write")

    async def set_climate_device_comfort_warm_floor(self, device_id: str, level: int) -> None:
        """Send one profile-gated settings write; return on gateway acknowledgement.

        Acknowledgement is not device confirmation. Poll normally to observe the
        device. The local pending guard expires after 120 seconds; it never
        replays a command or restores a stale snapshot. Schedule-driven runtime
        fields and replacement app echoes do not prevent resolution.
        """
        level = _validate_int_range(level, "comfort warm floor level", 0, 3)
        device = self._require_device(device_id, self._climate_devices, "climate")
        await self._write_settings_body(device, _SettingsWrite(
            label="floor-comfort", setting="floor comfort", title="Floor-comfort",
            validate=validated_comfort_settings,
            build=lambda status, check: build_comfort_warm_floor_command(status, level, check_command=check),
            applied=comfort_command_matches,
            pending_seconds=COMFORT_PENDING_SECONDS,
        ))

    async def set_climate_device_display_resolution(
        self,
        device_id: str,
        resolution: int,
    ) -> None:
        """Send one profile-gated display resolution write: 0 is 0.5 °C, 1 is 0.1 °C.

        Acknowledgement is not device confirmation. Poll normally to observe the
        device. The local pending guard expires after 120 seconds; it never
        replays a command or restores a stale snapshot.
        """
        resolution = _validate_int_range(resolution, "display resolution", 0, 1)
        device = self._require_device(device_id, self._climate_devices, "climate")
        await self._write_settings_body(device, _SettingsWrite(
            label="display-resolution", setting="display resolution", title="Display resolution",
            validate=validated_display_settings,
            build=lambda status, check: build_display_resolution_command(status, resolution, check_command=check),
            applied=display_resolution_applied,
            pending_seconds=DISPLAY_RESOLUTION_PENDING_SECONDS,
        ))

    async def _write_sq610_property(
        self,
        device: ClimateDevice,
        prop: str,
        value: int,
    ) -> None:
        """Write one validated SQ610 `sIT600TH` property for a cached device."""
        await self._write_device(device, {"sIT600TH": {prop: int(value)}})

    async def _write_device(
        self,
        device: Any,
        request_data: dict[str, dict[str, Any]],
    ) -> None:
        """Write one encrypted command envelope for a cached device."""
        await self._write_device_data(device.data, request_data)

    async def _write_device_data(
        self,
        data: dict[str, Any],
        request_data: dict[str, dict[str, Any]],
    ) -> None:
        """Write one encrypted command envelope addressed by a `data` envelope."""
        await self._make_encrypted_request(
            "write",
            {
                "requestAttr": "write",
                "id": [{"data": data, **request_data}],
            },
        )

    async def set_control_box_zone_damper(self, sensor_id: str, angle: int) -> None:
        """Set the minimum or maximum opening angle (0-90°) of an Altech control box zone damper.

        ``sensor_id`` is the zone's ``..._damper_min`` or ``..._damper_max`` sensor: it carries the
        zone endpoint to write. The minimum cannot go above the maximum, nor the other way round:
        until the next poll, a write is checked against the polled angles, the last accepted
        write, and any failed write since, as the gateway may have applied it.
        """

        if isinstance(angle, bool) or not isinstance(angle, int) or not 0 <= angle <= 90:
            raise IT600ValidationError("angle must be an int between 0 and 90")
        if not isinstance(sensor_id, str):
            raise IT600ValidationError("sensor_id must be a string")
        if sensor_id.endswith("_damper_min"):
            field, sibling_id = "SetDamMinP", sensor_id.removesuffix("_min") + "_max"
        elif sensor_id.endswith("_damper_max"):
            field, sibling_id = "SetDamMaxP", sensor_id.removesuffix("_max") + "_min"
        else:
            raise IT600ValidationError(f"{sensor_id} is not a control box damper sensor")
        sensor = self._control_box_sensor_devices.get(sensor_id)
        if sensor is None:
            raise IT600DeviceNotFoundError(
                DEVICE_NOT_FOUND_ERROR.format(device_type="control box damper", device_id=sensor_id)
            )
        sibling = self._control_box_sensor_devices.get(sibling_id)
        sibling_angles = list(self._pending_damper_angles.get(sibling_id, []))
        if sibling is not None and isinstance(sibling.state, int) and not isinstance(sibling.state, bool):
            sibling_angles.append(sibling.state)
        if sibling_angles and field == "SetDamMinP" and angle > (limit := min(sibling_angles)):
            raise IT600ValidationError(f"The minimum angle cannot exceed the maximum ({limit}°)")
        if sibling_angles and field == "SetDamMaxP" and angle < (limit := max(sibling_angles)):
            raise IT600ValidationError(f"The maximum angle cannot be below the minimum ({limit}°)")

        # A failed write may still have been applied, so it stays a possible angle until the
        # next poll; once the gateway accepts a write, the angle is known.
        self._pending_damper_angles.setdefault(sensor_id, []).append(angle)
        await self._make_encrypted_request(
            "write",
            {"requestAttr": "write", "id": [{"data": sensor.data, "sComm": {field: angle}}]},
        )
        self._pending_damper_angles[sensor_id] = [angle]

    async def _set_switch_device_state(self, device_id: str, is_on: bool) -> None:
        """Set a switch or relay device state."""
        device = self._require_device(device_id, self._switch_devices, "switch")
        await self._write_device(device, {"sOnOffS": {"SetOnOff": int(is_on)}})

    async def set_cover_position(self, device_id: str, position: int) -> None:
        """Move a cover to a position where 0 is closed and 100 is open."""

        position = _validate_int_range(
            position,
            "position",
            COVER_POSITION_MIN,
            COVER_POSITION_MAX,
        )
        device = self._require_device(device_id, self._cover_devices, "cover")

        await self._write_device(
            device,
            {"sLevelS": {"SetMoveToLevel": f"{format(position, '02x')}FFFF"}},
        )

    async def open_cover(self, device_id: str) -> None:
        """Open a cover fully."""

        await self.set_cover_position(device_id, COVER_POSITION_MAX)

    async def close_cover(self, device_id: str) -> None:
        """Close a cover fully."""

        await self.set_cover_position(device_id, COVER_POSITION_MIN)

    async def turn_on_switch_device(self, device_id: str) -> None:
        """Turn on a switch or relay device."""

        await self._set_switch_device_state(device_id, True)

    async def turn_off_switch_device(self, device_id: str) -> None:
        """Turn off a switch or relay device."""

        await self._set_switch_device_state(device_id, False)

    async def set_climate_device_preset(self, device_id: str, preset: str) -> None:
        """Set a climate preset/hold mode supported by the target device."""

        device = self._require_device(device_id, self._climate_devices, "climate")
        preset = _validate_supported_value(preset, "preset", device.preset_modes)
        if preset == PRESET_SCHEDULE_OVERRIDE:
            return
        request_data: dict[str, dict[str, Any]]

        if is_altech_model(device.model) and preset == PRESET_OFF:
            # The Altech app switches a zone off with SystemMode 0, not the standby hold.
            await self._set_altech_system_mode(device, 0)
            return

        if is_altech_model(device.model) and preset == PRESET_AWAY:
            raise IT600ValidationError(
                "Away is the Altech holiday: it needs an end date, use set_climate_holiday"
            )

        if is_altech_model(device.model) and device.holiday_end is not None:
            # Leaving a holiday through another preset clears its dates too.
            await self._write_device(device, {"sTimeH": {"SetTimeHoldEnable": 0}})
        elif is_altech_model(device.model) and device.system_mode == 0:
            # A preset turns an off zone back on: a follower in the master's mode, the master
            # only once a mode is chosen, as it is never guessed.
            await self._set_altech_system_mode(device, self._altech_resume_system_mode(device))

        if is_fan_coil_model(device.model) or is_altech_model(device.model):
            hold_value = _FAN_COIL_PRESET_HOLD_TYPES.get(
                preset,
                HoldType.FOLLOW_SCHEDULE,
            )
            request_data = {
                "sComm": {"SetHoldType": hold_value}
            }
        elif is_trv_model(device.model):
            request_data = {
                "sComm": {"SetHoldType": _HEAT_ONLY_PRESET_HOLD_TYPES.get(
                    preset,
                    HoldType.FOLLOW_SCHEDULE,
                )}
            }
        elif is_sq610_model(device.model):
            hold_value = _SQ610_PRESET_HOLD_TYPES.get(
                preset,
                HoldType.FOLLOW_SCHEDULE,
            )
            request_data = {
                "sIT600TH": {_SQ610_WRITE_HOLD_TYPE: hold_value}
            }
        else:
            request_data = {
                "sIT600TH": {"SetHoldType": _HEAT_ONLY_PRESET_HOLD_TYPES.get(
                    preset,
                    HoldType.FOLLOW_SCHEDULE,
                )}
            }

        await self._write_device(device, request_data)

    def _altech_resume_system_mode(self, device: ClimateDevice) -> int:
        """Return the system mode an off Altech zone turns back on in: the master's."""
        master = _altech_master(self._climate_devices)
        if device.hvac_master or master is None:
            raise IT600ValidationError(f"Climate device {device.unique_id} is off: choose an HVAC mode")
        if not master.system_mode:
            raise IT600ValidationError(
                f"Climate device {device.unique_id} cannot turn on while the master zone is off"
            )
        return int(master.system_mode)

    async def _set_altech_system_mode(self, device: Any, system_mode: int) -> None:
        """Write the system mode of an Altech SQ800 zone, as the Altech app does.

        Off is SystemMode 0, and the hold is left alone, except that leaving
        standby (hold 7) also writes permanent hold. On the master zone,
        ManualSysMode is written too: it makes the other zones follow. It is a
        separate request, as the writes confirmed on hardware were.
        """
        request_data: dict[str, dict[str, Any]] = {"sTherS": {"SetSystemMode": system_mode}}
        if system_mode and device.hold_type == HoldType.STANDBY:
            request_data["sComm"] = {"SetHoldType": HoldType.PERMANENT_HOLD}
        await self._write_device(device, request_data)
        if device.hvac_master:
            await self._write_device(device, {"sComm": {"SetManualSysMode": system_mode}})

    async def set_climate_device_mode(self, device_id: str, mode: str) -> None:
        """Set a climate HVAC mode supported by the target device."""

        device = self._require_device(device_id, self._climate_devices, "climate")
        mode = _validate_supported_value(mode, "mode", device.hvac_modes)
        request_data: dict[str, dict[str, Any]]

        if is_altech_model(device.model):
            await self._set_altech_system_mode(
                device, 0 if mode == HVAC_MODE_OFF else int(_ALTH_HVAC_MODES[mode])
            )
            return
        if is_fan_coil_model(device.model):
            request_data = {
                "sTherS": {"SetSystemMode": _FAN_COIL_HVAC_MODES.get(
                    mode,
                    SystemMode.AUTO,
                )}
            }
        elif is_sq610_model(device.model):
            if mode == HVAC_MODE_OFF:
                request_data = {
                    "sIT600TH": {_SQ610_WRITE_HOLD_TYPE: HoldType.STANDBY}
                }
            elif mode in _SQ610_HVAC_MODES:
                payload: dict[str, Any] = {
                    _SQ610_WRITE_SYSTEM_MODE: _SQ610_HVAC_MODES[mode]
                }
                if device.hold_type == int(HoldType.STANDBY):
                    payload[_SQ610_WRITE_HOLD_TYPE] = HoldType.PERMANENT_HOLD
                request_data = {
                    "sIT600TH": payload
                }
            else:
                raise IT600ValidationError(
                    "mode must be one of ['cool', 'heat', 'off'] for SQ610 devices"
                )
        elif is_trv_model(device.model):
            request_data = {
                "sComm": {"SetHoldType": _HEAT_ONLY_HVAC_HOLD_TYPES.get(
                    mode,
                    HoldType.FOLLOW_SCHEDULE,
                )}
            }
        else:
            request_data = {
                "sIT600TH": {"SetHoldType": _HEAT_ONLY_HVAC_HOLD_TYPES.get(
                    mode,
                    HoldType.FOLLOW_SCHEDULE,
                )}
            }

        await self._write_device(device, request_data)

    async def set_climate_device_fan_mode(self, device_id: str, mode: str) -> None:
        """Set an FC600 fan mode supported by the target device."""

        device = self._require_device(device_id, self._climate_devices, "climate")
        if device.fan_modes is None:
            raise IT600ValidationError(f"climate device {device_id!r} does not support fan modes")
        mode = _validate_supported_value(mode, "mode", device.fan_modes)

        request_data = {"sFanS": {"SetFanMode": _FAN_MODES.get(mode, FanMode.OFF)}}

        await self._write_device(device, request_data)

    async def set_climate_device_locked(self, device_id: str, locked: bool) -> None:
        """Enable or disable a climate-device keypad lock."""

        if not isinstance(locked, bool):
            raise TypeError("locked must be a bool")

        device = self._require_device(device_id, self._climate_devices, "climate")
        if is_sq610_model(device.model):
            await self._write_sq610_property(
                device,
                _SQ610_WRITE_LOCK_KEY,
                1 if locked else 0,
            )
            return

        await self._write_device(device, {"sTherUIS": {"SetLockKey": int(locked)}})

    async def set_climate_schedule_enabled(self, device_id: str, enabled: bool) -> None:
        """Enable or disable the mode schedule of an Altech master thermostat."""

        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a bool")

        device = self._require_device(device_id, self._climate_devices, "climate")
        if device.schedule_enabled is None:
            raise IT600ValidationError(
                f"Climate device {device_id} does not support the mode schedule"
            )

        await self._write_device(device, {"sTimeH": {"SetModeScheduleEnable": int(enabled)}})

    async def set_climate_holiday(
        self,
        device_id: str,
        end: datetime,
        *,
        hvac_mode: str | None = None,
        temperature: float | None = None,
        start: datetime | None = None,
    ) -> None:
        """Start a holiday on an Altech thermostat, now (or at ``start``) until ``end``.

        Dates must be naive, in the gateway's local time. ``hvac_mode`` (off, heat or cool) and
        ``temperature`` (5-35 °C) change the holiday settings the thermostat applies during the
        holiday; a temperature needs ``hvac_mode``, and goes to the cooling setpoint when it is
        cool, to the heating setpoint otherwise (the app pairs off with a heating setpoint).
        Writes the same fields the Altech app sets once a holiday is in effect, one field per
        request as in the captures.
        """

        device = self._require_device(device_id, self._climate_devices, "climate")
        if not is_altech_model(device.model):
            raise IT600ValidationError(f"Climate device {device_id} does not support holidays")
        for name, moment in (("end", end), ("start", start)):
            if moment is not None and not isinstance(moment, datetime):
                raise IT600ValidationError(f"{name} must be a datetime")
            if isinstance(moment, datetime) and moment.tzinfo is not None:
                raise IT600ValidationError(f"{name} must be a naive datetime in the gateway's local time")
        if temperature is not None and (
            isinstance(temperature, bool)
            or not isinstance(temperature, int | float)
            or not math.isfinite(temperature)
            or not _ALTH_HOLIDAY_MIN_TEMPERATURE <= temperature <= _ALTH_HOLIDAY_MAX_TEMPERATURE
        ):
            raise IT600ValidationError(
                f"temperature must be between {_ALTH_HOLIDAY_MIN_TEMPERATURE} and "
                f"{_ALTH_HOLIDAY_MAX_TEMPERATURE} °C"
            )
        start = start or datetime.now().replace(microsecond=0)
        if end <= start:
            raise IT600ValidationError("The holiday must end after it starts")
        if hvac_mode is not None and hvac_mode not in (HVAC_MODE_OFF, HVAC_MODE_HEAT, HVAC_MODE_COOL):
            raise IT600ValidationError(f"Unsupported holiday mode: {hvac_mode}")
        if temperature is not None and hvac_mode is None:
            # The setpoint the temperature goes to depends on the mode, so it is not guessed.
            raise IT600ValidationError("A holiday temperature needs an hvac_mode")

        settings: dict[str, int] = {}
        if hvac_mode is not None:
            settings["SetHolidaySysMode"] = 0 if hvac_mode == HVAC_MODE_OFF else int(_ALTH_HVAC_MODES[hvac_mode])
        if temperature is not None:
            field = "SetHolidayCoolingSetpoint" if hvac_mode == HVAC_MODE_COOL else "SetHolidayHeatingSetpoint"
            settings[field] = round(temperature * 100)
        for field, value in settings.items():
            await self._write_device(device, {"sComm": {field: value}})

        await self._write_device(device, {"sTimeH": {"SetTimeHold": _alth_time_hold(start, end)}})
        await self._write_device(device, {"sTimeH": {"SetTimeHoldEnable": 1}})
        await self._write_device(device, {"sComm": {"SetHoldType": int(HoldType.HOLIDAY)}})

    async def cancel_climate_holiday(self, device_id: str) -> None:
        """End the holiday of an Altech thermostat: back to its schedule."""

        device = self._require_device(device_id, self._climate_devices, "climate")
        if not is_altech_model(device.model):
            raise IT600ValidationError(f"Climate device {device_id} does not support holidays")
        await self._write_device(device, {"sTimeH": {"SetTimeHoldEnable": 0}})
        await self._write_device(device, {"sComm": {"SetHoldType": int(HoldType.FOLLOW_SCHEDULE)}})

    async def set_climate_optimum_start(self, device_id: str, enabled: bool) -> None:
        """Enable or disable optimum start on an Altech thermostat."""
        await self._set_alth_flag(device_id, enabled, "optimum_start", "SetOptimizeStart")

    async def set_climate_optimum_stop(self, device_id: str, enabled: bool) -> None:
        """Enable or disable optimum stop on an Altech thermostat."""
        await self._set_alth_flag(device_id, enabled, "optimum_stop", "SetOptimizeStop")

    async def _set_alth_flag(self, device_id: str, enabled: bool, attribute: str, field: str) -> None:
        """Write one 0/1 sComm setting of an Altech thermostat that reports ``attribute``."""

        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a bool")

        device = self._require_device(device_id, self._climate_devices, "climate")
        if getattr(device, attribute) is None:
            label = attribute.replace("_", " ")
            raise IT600ValidationError(f"Climate device {device_id} does not support {label}")

        await self._write_device(device, {"sComm": {field: int(enabled)}})

    async def set_climate_temperature_offset(self, device_id: str, offset: float) -> None:
        """Set the temperature offset (-3.0 to 3.0 °C, 0.1 steps) of an Altech thermostat."""

        if isinstance(offset, bool) or not isinstance(offset, int | float) or not -3 <= offset <= 3:
            raise IT600ValidationError("offset must be between -3.0 and 3.0 °C")

        device = self._require_device(device_id, self._climate_devices, "climate")
        if device.temperature_offset is None:
            raise IT600ValidationError(f"Climate device {device_id} does not support a temperature offset")

        await self._write_device(device, {"sTherS": {"SetTempCalibration_x10": round(offset * 10)}})

    async def set_mini_trv_mode(self, device_id: str, mode: MiniTrvMode) -> None:
        """Set an it600MINITRV to Auto, Manual On (open) or Manual Off (closed).

        Takes about 4 seconds: after the mode command, the TRV needs a pause
        before it is asked for a status report, or it drops the command.
        """

        # Typed as object so the runtime check is not narrowed away by mypy.
        raw_mode: object = mode
        if isinstance(raw_mode, bool) or not isinstance(raw_mode, int):
            raise TypeError("mode must be a MiniTrvMode")
        try:
            mode = MiniTrvMode(raw_mode)
        except ValueError as err:
            raise IT600ValidationError(
                f"mode must be one of {[m.value for m in MiniTrvMode]}, "
                f"got {raw_mode!r}"
            ) from err

        device = self._require_device(
            device_id, self._binary_sensor_devices, "binary sensor"
        )
        if device.model != MODEL_MINI_TRV:
            raise IT600ValidationError(
                f"binary sensor device {device_id!r} is not an it600MINITRV"
            )

        # Overlapping calls for the same TRV must not interleave: another mode
        # command sent during the pause would get too little time before the
        # status request and could be dropped.
        async with self._mini_trv_command_lock(device.unique_id):
            await self._write_device(
                device, {"sIT600I": {"SetCommand_d": _MINI_TRV_MODE_COMMANDS[mode]}}
            )
            await asyncio.sleep(_MINI_TRV_STATUS_REQUEST_DELAY)
            # So the next poll does not send a second request straight after.
            self._mini_trv_report_state(device.unique_id).requested_at = (
                self._mini_trv_report_time()
            )
            # The mode command has already been sent, and the TRV reports its new
            # mode without this request, so failing here would misreport the change.
            try:
                await self._write_device(
                    device, {"sIT600I": {"SetCommand_d": _MINI_TRV_STATUS_REQUEST}}
                )
            except (IT600CommandError, IT600ConnectionError) as err:
                _LOGGER.warning(
                    "Sent mode %s to it600MINITRV %s, but its status request "
                    "failed: %s",
                    mode.name,
                    device_id,
                    err,
                )

    async def set_climate_device_temperature(
        self, device_id: str, setpoint_celsius: float
    ) -> None:
        """Set a climate target temperature in Celsius."""

        device = self._require_device(device_id, self._climate_devices, "climate")
        min_temp, max_temp = _active_temperature_write_range(device)
        setpoint_celsius = _validate_setpoint(
            setpoint_celsius,
            min_temp,
            max_temp,
        )
        rounded_celsius = self.round_to_half(setpoint_celsius)
        try:
            _validate_setpoint(rounded_celsius, min_temp, max_temp)
        except IT600ValidationError as err:
            raise IT600ValidationError(
                f"Rounded setpoint {rounded_celsius} °C from requested "
                f"{setpoint_celsius} °C is outside the device range "
                f"{min_temp} to {max_temp} °C"
            ) from err
        rounded_setpoint = int(rounded_celsius * TEMPERATURE_SCALE)
        request_data: dict[str, dict[str, int]]
        is_cooling = _uses_cooling_setpoint(device)

        if is_fan_coil_model(device.model) or is_altech_model(device.model):
            if is_cooling:
                request_data = {"sTherS": {"SetCoolingSetpoint_x100": rounded_setpoint}}
            else:
                request_data = {"sTherS": {"SetHeatingSetpoint_x100": rounded_setpoint}}
        elif is_trv_model(device.model) or device.model == MODEL_EL600T:
            request_data = {"sTherS": {"SetHeatingSetpoint_x100": rounded_setpoint}}
        elif is_sq610_model(device.model):
            request_data = {
                "sIT600TH": {
                    _SQ610_WRITE_COOLING_SETPOINT
                    if is_cooling
                    else _SQ610_WRITE_HEATING_SETPOINT: rounded_setpoint
                }
            }
        else:
            request_data = {"sIT600TH": {"SetHeatingSetpoint_x100": rounded_setpoint}}

        await self._write_device(device, request_data)

    @staticmethod
    def round_to_half(number: float) -> float:
        """Round a number to the nearest half step."""

        return round(number * 2) / 2

    async def _make_encrypted_request(
        self,
        command: str,
        request_body: dict[str, Any],
        *,
        retry_disconnect: bool = True,
    ) -> dict[str, Any]:
        """Makes encrypted Salus iT600 json request, decrypts and returns response."""

        async with self._lock:
            if self._session is None:
                self._session = aiohttp.ClientSession()
                self._close_session = True

            request_url = f"http://{self._host}:{self._port}/deviceid/{command}"
            request_body_json = json.dumps(request_body)
            retry_attempts = _DISCONNECT_RETRY_ATTEMPTS if retry_disconnect else 1

            if self._debug:
                _LOGGER.debug(
                    "Gateway request: POST %s\n%s\n", request_url, request_body_json
                )

            if self._protocol is not None:
                request_payload = self._protocol.wrap_request(request_body_json)
            else:
                request_payload = self._encryptor.encrypt(request_body_json)

            for attempt in range(retry_attempts):
                if attempt:
                    _LOGGER.debug(
                        "Gateway disconnected during %s request; retrying once",
                        command,
                    )
                    if self._disconnect_retry_delay > 0:
                        await asyncio.sleep(self._disconnect_retry_delay)

                try:
                    async with self._session.post(
                        request_url,
                        data=request_payload,
                        headers={"content-type": "application/json"},
                        timeout=self._client_timeout(),
                    ) as resp:
                        response_bytes = await resp.read()
                        response_status = getattr(resp, "status", 200)

                    _validate_http_status(
                        response_status,
                        command,
                    )
                    _raise_for_gateway_frame(response_bytes, command)

                    try:
                        if self._protocol is not None:
                            response_json_string = self._protocol.unwrap_response(
                                response_bytes
                            )
                        else:
                            response_json_string = self._encryptor.decrypt(
                                response_bytes
                            )
                    except Exception as e:
                        raise IT600CommandError(
                            f"Failed to decrypt gateway response for '{command}' "
                            f"request"
                        ) from e

                    if self._debug:
                        _LOGGER.debug("Gateway response:\n%s\n", response_json_string)

                    response_json = _validate_gateway_response(
                        json.loads(response_json_string),
                        command,
                    )

                    if response_json["status"] != "success":
                        repr_request_body = repr(request_body)
                        repr_response_body = repr(response_json)

                        _LOGGER.debug("%s failed: %s", command, repr_request_body)
                        raise IT600CommandError(
                            f"iT600 gateway rejected '{command}' command with "
                            f"content '{repr_request_body}' and response "
                            f"'{repr_response_body}'"
                        )

                    return response_json
                except client_exceptions.ServerDisconnectedError as e:
                    if attempt < retry_attempts - 1:
                        continue
                    raise IT600ConnectionError(
                        "Error occurred while communicating with iT600 gateway"
                    ) from e
                except TimeoutError as e:
                    _LOGGER.debug("Timeout during %s request to gateway", command)
                    raise IT600ConnectionError(
                        "Error occurred while communicating with iT600 gateway: timeout"
                    ) from e
                except client_exceptions.ClientConnectorError as e:
                    raise IT600ConnectionError(
                        "Error occurred while communicating with iT600 gateway: "
                        "check if you have specified host/IP address correctly"
                    ) from e
                except client_exceptions.ClientError as e:
                    raise IT600ConnectionError(
                        "Error occurred while communicating with iT600 gateway"
                    ) from e
                except json.JSONDecodeError as e:
                    _LOGGER.debug("Gateway returned invalid JSON for %s command", command)
                    raise IT600CommandError(
                        "Invalid JSON response received from iT600 gateway"
                    ) from e
                except (
                    IT600CommandError,
                    IT600ConnectionError,
                    IT600UnsupportedFirmwareError,
                ):
                    raise
                except Exception:
                    _LOGGER.exception(
                        "Unexpected error while communicating with iT600 gateway"
                    )
                    raise

            raise IT600ConnectionError(
                "Error occurred while communicating with iT600 gateway"
            )

    async def close(self) -> None:
        """Close the internally owned aiohttp session, if one was created."""

        if self._session and self._close_session:
            await self._session.close()

    async def __aenter__(self) -> Self:
        """Return this gateway for use as an async context manager."""

        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close internally owned resources on async context-manager exit."""

        await self.close()
