"""Altech/Salus air-to-air heat-pump control box (ALTHRCU800) parsers.

The control box is a UG800 device that reports no ``sIT600TH``, ``sTherS`` or
``sOnOffS`` block, so it is recognised through its own ``sCtrBox`` /
``sIntCtr`` blocks (or its ``ALTHRCU`` model identifier).

The control box itself is read-only: the field that switches the system on
and off has not been identified yet. Its zone endpoints carry the damper
angles, which ``IT600Gateway.set_control_box_zone_damper`` writes.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..device_models import MODEL_ALTH_CONTROL_BOX_PREFIX, model_identifier
from ..models import SensorDevice
from .common import (
    _child_sensor_device,
    _common_device_args,
    _device_name,
    _numeric_value,
)

_CONTROL_BOX_BLOCKS = ("sCtrBox", "sIntCtr")


def is_control_box_summary(device_status: dict[str, Any]) -> bool:
    """Return whether a readall/deviceid item describes a control box."""
    if any(isinstance(device_status.get(block), dict) for block in _CONTROL_BOX_BLOCKS):
        return True
    model = model_identifier(device_status)
    if model is None:
        basic = device_status.get("sBasicS")
        model = basic.get("ModelIdentifier") if isinstance(basic, dict) else None
    # ALTHRCU only: the ALTHRSQ800WRF zone thermostats share the ALTH prefix.
    return isinstance(model, str) and model.upper().startswith(MODEL_ALTH_CONTROL_BOX_PREFIX)


# (id suffix, name, block, payload field, unit, entity category)
_SENSOR_SPECS: tuple[tuple[str, str, str, str, str | None, str | None], ...] = (
    ("master_mode", "Master mode", "sCtrBox", "MasterMode", None, None),
    ("master_fan", "Master fan", "sCtrBox", "MasterFan", None, None),
    ("running_time", "Heat pump running time", "sCtrBox", "HeatPumpRunningTime", None, "diagnostic"),
    ("running_status", "Running status", "sIntCtr", "RunningStatus", None, None),
    ("error_status", "Error status", "sIntCtr", "ErrorStatus", None, "diagnostic"),
    ("zone_output", "Zone output", "sComm", "ZoneOutputPercentage", "%", None),
    ("onoff_switch_disabled", "On/off switch disabled", "sComm", "DisableOnOffSwitch", None, "diagnostic"),
    ("device_error_code", "Device error code", "sComm", "DeviceErrorCode", None, "diagnostic"),
)


def parse_control_box_sensor_devices(
    device_status: dict[str, Any],
    thermostat_names: Mapping[str, str] | None = None,
) -> list[SensorDevice]:
    """Parse sensors for one ALTHRCU800 control box.

    The master mode is the primary sensor: it is keyed by the bare UniID and
    carries the control box's own name, which makes Home Assistant create the
    parent device. Every other value is a child sensor named
    ``<control box name> <label>``.
    """
    base_unique_id = device_status.get("data", {}).get("UniID")
    if base_unique_id is None:
        return []

    parent_name = _device_name(device_status, base_unique_id)
    sensors: list[SensorDevice] = []
    for suffix, name, block, field, unit, category in _SENSOR_SPECS:
        section = device_status.get(block)
        if not isinstance(section, dict) or field not in section:
            continue
        if suffix == "master_mode":
            sensors.append(
                SensorDevice(
                    **_common_device_args(device_status, base_unique_id),
                    state=section[field],
                    unit_of_measurement=None,
                    device_class=None,
                )
            )
            continue
        sensors.append(
            _child_sensor_device(
                device_status,
                f"{base_unique_id}_{suffix}",
                f"{parent_name} {name}",
                state=section[field],
                unit_of_measurement=unit,
                device_class=None,
                parent_unique_id=base_unique_id,
                entity_category=category,
            )
        )

    ctr_box = device_status.get("sCtrBox")
    master_euid = ctr_box.get("MasterEUID") if isinstance(ctr_box, dict) else None
    if isinstance(master_euid, str) and master_euid:
        master_name = (thermostat_names or {}).get(master_euid.lower(), master_euid)
        sensors.append(
            _child_sensor_device(
                device_status,
                f"{base_unique_id}_master_thermostat",
                f"{parent_name} Master thermostat",
                state=master_name,
                unit_of_measurement=None,
                device_class=None,
                parent_unique_id=base_unique_id,
                entity_category="diagnostic",
            )
        )

    rssi = _numeric_value(device_status.get("sDiadS", {}).get("LastMessageRSSI_d"))
    if rssi is not None:
        sensors.append(
            _child_sensor_device(
                device_status,
                f"{base_unique_id}_rssi",
                f"{parent_name} Signal strength",
                state=int(rssi),
                unit_of_measurement="dBm",
                device_class="signal_strength",
                parent_unique_id=base_unique_id,
                entity_category="diagnostic",
            )
        )
    return sensors


def is_control_box_zone_summary(
    device_status: dict[str, Any],
    control_box_ids: set[str],
) -> bool:
    """Return whether an item is a zone (damper) endpoint of a control box.

    The control box exposes one extra endpoint per zone under its own UniID.
    They carry no model name, only ``sComm.ZoneOutputPercentage``.
    """
    data = device_status.get("data")
    if not isinstance(data, dict) or data.get("UniID") not in control_box_ids:
        return False
    if data.get("Endpoint") == 1:
        return False
    comm = device_status.get("sComm")
    return isinstance(comm, dict) and "ZoneOutputPercentage" in comm


def _bound_thermostat_id(device_status: dict[str, Any]) -> str | None:
    """Return the UniID of the thermostat bound to a zone, from its binding.

    A binding entry starts with the 8-byte EUI64 of the bound device in
    reversed byte order, followed by the remote endpoint.
    """
    binding = device_status.get("sBindS", {}).get("BindingList1")
    if not isinstance(binding, str) or len(binding) < 16:
        return None
    try:
        euid = bytes.fromhex(binding[:16])[::-1].hex()
    except ValueError:
        return None
    return None if euid == "0" * 16 else euid


def parse_control_box_zone_sensor_devices(
    zone_status: dict[str, Any],
    thermostat_names: Mapping[str, str] | None = None,
    parent_name: str | None = None,
) -> list[SensorDevice]:
    """Parse the damper sensors of one control box zone endpoint."""
    data = zone_status.get("data", {})
    base_unique_id = data.get("UniID")
    endpoint = data.get("Endpoint")
    comm = zone_status.get("sComm")
    if base_unique_id is None or endpoint is None or not isinstance(comm, dict):
        return []

    parent_name = parent_name or _device_name(zone_status, base_unique_id)
    bound = _bound_thermostat_id(zone_status)
    if bound is None:
        # Unused zone endpoint: no thermostat is bound to it.
        return []
    label = (thermostat_names or {}).get(bound, f"Zone {endpoint}")

    specs = (
        ("output", "output", "ZoneOutputPercentage", "%", None),
        # DamMinP / DamMaxP are the damper's opening angles (0-90°), not percentages.
        ("damper_max", "damper max", "DamMaxP", "°", "diagnostic"),
        ("damper_min", "damper min", "DamMinP", "°", "diagnostic"),
    )
    sensors: list[SensorDevice] = []
    for suffix, name, field, unit, category in specs:
        value = _numeric_value(comm.get(field))
        if value is None:
            continue
        sensors.append(
            _child_sensor_device(
                zone_status,
                f"{base_unique_id}_zone{endpoint}_{suffix}",
                f"{parent_name} {label} {name}",
                state=int(value),
                unit_of_measurement=unit,
                device_class=None,
                parent_unique_id=base_unique_id,
                entity_category=category,
            )
        )
    return sensors
