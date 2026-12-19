"""Switch device parsers."""

from __future__ import annotations

import math
from typing import Any

from ..device_models import (
    MODEL_SPE600,
    MODEL_SR600,
    model_identifier,
    switch_device_class,
)
from ..models import SensorDevice, SwitchDevice
from .common import (
    _child_sensor_device,
    _common_device_args,
    _device_name,
    _numeric_value,
)


def _is_cover_payload_for_switch_parser(device_status: dict[str, Any]) -> bool:
    """Return whether a payload should stay cover-only in switch parsing."""
    return (
        device_status.get("sLevelS") is not None
        and model_identifier(device_status) != MODEL_SR600
    )


def parse_switch_device(device_status: dict[str, Any]) -> SwitchDevice | None:
    """Parse one switch (relay) device from gateway payload."""
    base_unique_id = device_status.get("data", {}).get("UniID")
    endpoint = device_status.get("data", {}).get("Endpoint")
    if base_unique_id is None or endpoint is None:
        return None

    if _is_cover_payload_for_switch_parser(device_status):
        return None

    is_on = device_status.get("sOnOffS", {}).get("OnOff")
    if is_on is None:
        return None

    unique_id = f"{base_unique_id}_{endpoint}"
    model = model_identifier(device_status)
    return SwitchDevice(
        **_common_device_args(device_status, unique_id),
        is_on=is_on == 1,
        device_class=switch_device_class(model),
    )


def parse_switch_sensor_devices(device_status: dict[str, Any]) -> list[SensorDevice]:
    """Parse derived power/energy sensors from a switch payload."""
    base_unique_id = device_status.get("data", {}).get("UniID")
    endpoint = device_status.get("data", {}).get("Endpoint")
    if base_unique_id is None or endpoint is None:
        return []

    if _is_cover_payload_for_switch_parser(device_status):
        return []

    unique_id = f"{base_unique_id}_{endpoint}"
    metering = device_status.get("sMeteringS")
    if not isinstance(metering, dict):
        if model_identifier(device_status) == MODEL_SPE600:
            return _parse_spe600_meter_sensors(device_status, unique_id)
        return []

    parent = _common_device_args(device_status, unique_id)
    sensors: list[SensorDevice] = []

    power_raw = metering.get("InstantaneousDemand")
    if power_raw is not None:
        sensors.append(
            SensorDevice(
                **{
                    **parent,
                    "name": f"{parent['name']} Power",
                    "unique_id": f"{unique_id}_power",
                },
                state=power_raw,
                unit_of_measurement="W",
                device_class="power",
                parent_unique_id=unique_id,
            )
        )

    energy_raw = metering.get("CurrentSummationDelivered")
    if energy_raw is not None:
        sensors.append(
            SensorDevice(
                **{
                    **parent,
                    "name": f"{parent['name']} Energy",
                    "unique_id": f"{unique_id}_energy",
                },
                state=energy_raw / 1000,
                unit_of_measurement="kWh",
                device_class="energy",
                parent_unique_id=unique_id,
            )
        )

    return sensors


def _parse_spe600_meter_sensors(
    device_status: dict[str, Any], unique_id: str
) -> list[SensorDevice]:
    """Parse the SPE600 sMeterS variant captured on UGE600.

    DemandDelivered_x10k is kW times 10000 (divide by 10 for watts).
    Cumulative energy uses the meter's independent multiplier/divisor.
    Keep the switch endpoint as parent and use the existing power/energy IDs.
    """
    metering = device_status.get("sMeterS")
    if not isinstance(metering, dict):
        return []
    name = _device_name(device_status, unique_id)
    sensors: list[SensorDevice] = []

    def add(suffix: str, label: str, value: float, unit: str, device_class: str) -> None:
        if not math.isfinite(value):
            return
        sensors.append(_child_sensor_device(
            device_status, f"{unique_id}_{suffix}", f"{name} {label}",
            state=value, unit_of_measurement=unit, device_class=device_class,
            parent_unique_id=unique_id,
            entity_category="diagnostic" if device_class == "voltage" else None,
        ))

    power = _numeric_value(metering.get("DemandDelivered_x10k"))
    if power is not None and power >= 0:
        add("power", "Power", power / 10, "W", "power")

    energy = _numeric_value(metering.get("CurrentSummationDelivered"))
    multiplier = _numeric_value(metering.get("Multiplier", 1))
    divisor = _numeric_value(metering.get("Divisor"))
    if (energy is not None and energy >= 0
            and multiplier is not None and multiplier > 0
            and divisor is not None and divisor > 0):
        add("energy", "Energy", energy * multiplier / divisor, "kWh", "energy")

    supply = device_status.get("sPowerS")
    voltage = _numeric_value(supply.get("MainsVoltage_x10")) if isinstance(supply, dict) else None
    if voltage is not None and 0 < voltage < 65535:
        add("mains_voltage", "Mains voltage", voltage / 10, "V", "voltage")
    return sensors
