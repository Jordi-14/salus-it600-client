"""One pending guard per device for every B11 settings write.

Floor comfort and display resolution both send the whole settings body. While
one write is unconfirmed, a write of the other kind would be built from the
old body and restore the setting the first write changed.
"""

import asyncio
import copy
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from salus_it600.comfort_warm_floor import (
    COMFORT_PENDING_SECONDS,
    NON_SETTINGS_RESPONSE,
    build_comfort_warm_floor_command,
)
from salus_it600.display_resolution import build_display_resolution_command
from salus_it600.exceptions import (
    IT600CommandError,
    IT600ConnectionError,
    IT600ValidationError,
)
from tests.test_comfort_warm_floor import replace_blob, setup_gateway, status_fixture
from tests.test_floor_command_lifecycle import confirmed, envelope
from tests.test_gateway_request import make_climate_device

ACK = {"status": "success", "id": [{"status": "success", "data": {"UniID": "device-1", "Endpoint": 9}}]}
FLOOR_BYTE = 39
RESOLUTION_BYTE = 11


async def set_floor(gateway, device_id="device-1"):
    await gateway.set_climate_device_comfort_warm_floor(device_id, 3)


async def set_resolution(gateway, device_id="device-1"):
    await gateway.set_climate_device_display_resolution(device_id, 1)


ORDERS = {
    "floor_then_resolution": (set_floor, set_resolution),
    "resolution_then_floor": (set_resolution, set_floor),
}


def first_command(order, status):
    if order == "floor_then_resolution":
        return build_comfort_warm_floor_command(status, 3)
    return build_display_resolution_command(status, 1)


def writes(gateway):
    return [
        bytes.fromhex(call.args[1]["id"][0]["sIT600I"]["SetCommand_d"])[3:]
        for call in gateway._make_encrypted_request.call_args_list
        if call.args[0] == "write"
    ]


@pytest.mark.parametrize("order", ORDERS)
async def test_unconfirmed_write_blocks_the_other_kind(order):
    """The reviewer's case: the gateway still reports the old settings."""
    gateway, status = setup_gateway()
    first, second = ORDERS[order]
    gateway._make_encrypted_request = AsyncMock(return_value=envelope(status))
    await first(gateway)
    with pytest.raises(IT600ValidationError, match="^Previous settings command is still pending or uncertain$"):
        await second(gateway)
    assert len(writes(gateway)) == 1


@pytest.mark.parametrize("order", ORDERS)
async def test_applied_write_releases_the_other_kind_and_is_kept(order):
    gateway, status = setup_gateway()
    first, second = ORDERS[order]
    gateway._make_encrypted_request = AsyncMock(return_value=envelope(status))
    await first(gateway)
    gateway._make_encrypted_request = AsyncMock(
        return_value=envelope(confirmed(status, first_command(order, status))),
    )
    await second(gateway)
    [body] = writes(gateway)
    assert (body[FLOOR_BYTE], body[RESOLUTION_BYTE]) == (3, 1)


@pytest.mark.parametrize("order", ORDERS)
async def test_concurrent_writes_of_both_kinds_are_serialized(order):
    gateway, status = setup_gateway()
    first, second = ORDERS[order]
    write_started = asyncio.Event()
    finish_write = asyncio.Event()
    calls = []

    async def request(command, body, **kwargs):
        calls.append(command)
        if command == "read":
            return envelope(copy.deepcopy(status))
        write_started.set()
        await finish_write.wait()
        return ACK

    gateway._make_encrypted_request = request
    first_task = asyncio.create_task(first(gateway))
    await write_started.wait()
    second_task = asyncio.create_task(second(gateway))
    await asyncio.sleep(0)
    assert calls == ["read", "write"]
    finish_write.set()
    await first_task
    with pytest.raises(IT600ValidationError, match="still pending"):
        await second_task
    assert calls == ["read", "write", "read"]


@pytest.mark.parametrize("order", ORDERS)
async def test_lost_write_reply_blocks_the_other_kind_until_expiry(order, monkeypatch):
    gateway, status = setup_gateway()
    first, second = ORDERS[order]
    clock = [0.0]
    monkeypatch.setattr(gateway, "_settings_write_time", lambda: clock[0])
    gateway._make_encrypted_request = AsyncMock(side_effect=[envelope(status), IT600ConnectionError("lost")])
    with pytest.raises(IT600ConnectionError):
        await first(gateway)
    gateway._make_encrypted_request = AsyncMock(return_value=envelope(status))
    clock[0] = COMFORT_PENDING_SECONDS - 1
    with pytest.raises(IT600ValidationError, match="still pending"):
        await second(gateway)
    clock[0] = COMFORT_PENDING_SECONDS
    await second(gateway)
    # Expiry never replays the lost write: the new body is built from the
    # settings the device reports, so only the second change is sent.
    [body] = writes(gateway)
    expected = (0, 1) if order == "floor_then_resolution" else (3, 0)
    assert (body[FLOOR_BYTE], body[RESOLUTION_BYTE]) == expected


# The shared helper words each failure from the kind's labels. Pin the full
# text so the refactor keeps the floor-comfort wording unchanged.
KINDS = {
    "floor-comfort": (set_floor, "floor comfort", "Floor-comfort"),
    "display-resolution": (set_resolution, "display resolution", "Display resolution"),
}


@pytest.mark.parametrize("kind", KINDS)
async def test_failures_name_the_kind_of_write(kind, monkeypatch):
    setter, setting, title = KINDS[kind]
    monkeypatch.setattr("salus_it600.gateway.asyncio.sleep", AsyncMock())

    gateway, status = setup_gateway()
    device = gateway._climate_devices["device-1"]
    gateway._climate_devices["device-1"] = replace(device, available=False)
    gateway._make_encrypted_request = AsyncMock()
    with pytest.raises(IT600ValidationError, match=f"^Cannot change {setting} on an offline device$"):
        await setter(gateway)
    gateway._make_encrypted_request.assert_not_called()

    gateway, status = setup_gateway()
    status["sZDOInfo"]["OnlineStatus_i"] = 0
    gateway._make_encrypted_request = AsyncMock(return_value=envelope(status))
    with pytest.raises(IT600ValidationError, match=f"^Cannot change {setting} on an offline device$"):
        await setter(gateway)

    gateway, _ = setup_gateway()
    gateway._make_encrypted_request = AsyncMock(return_value={"status": "success", "id": []})
    with pytest.raises(IT600CommandError, match=f"^Expected one successful {kind} device response$"):
        await setter(gateway)

    gateway, status = setup_gateway()
    other = {"status": "success", "id": [{"status": "success", "data": {"UniID": "other", "Endpoint": 9}}]}
    gateway._make_encrypted_request = AsyncMock(side_effect=[envelope(status), other])
    with pytest.raises(IT600CommandError, match=f"^Gateway did not acknowledge the {kind} write$"):
        await setter(gateway)

    gateway, status = setup_gateway()
    status["sIT600I"]["CommandResponse_d"] = NON_SETTINGS_RESPONSE
    changed = copy.deepcopy(status)
    replace_blob(changed, 2, "00")
    gateway._make_encrypted_request = AsyncMock(side_effect=[envelope(status), envelope(changed)])
    with pytest.raises(IT600ValidationError, match=f"^{title} settings changed during stability check$"):
        await setter(gateway)
    assert writes(gateway) == []


@pytest.mark.parametrize("order", ORDERS)
async def test_malformed_acknowledgement_blocks_the_other_kind(order):
    gateway, status = setup_gateway()
    first, second = ORDERS[order]
    other = {"status": "success", "id": [{"status": "success", "data": {"UniID": "other", "Endpoint": 9}}]}
    gateway._make_encrypted_request = AsyncMock(side_effect=[envelope(status), other])
    with pytest.raises(IT600CommandError, match="did not acknowledge"):
        await first(gateway)
    gateway._make_encrypted_request = AsyncMock(return_value=envelope(status))
    with pytest.raises(IT600ValidationError, match="still pending"):
        await second(gateway)
    assert writes(gateway) == []


async def test_other_kind_rejecting_the_snapshot_is_not_confirmation(monkeypatch):
    """Leaving heating mode fails the floor-comfort check, not the guard."""
    gateway, status = setup_gateway()
    clock = [0.0]
    monkeypatch.setattr(gateway, "_settings_write_time", lambda: clock[0])
    gateway._make_encrypted_request = AsyncMock(return_value=envelope(status))
    await set_floor(gateway)
    cooling = copy.deepcopy(status)
    cooling["sIT600TH"]["SystemMode"] = 2
    gateway._make_encrypted_request = AsyncMock(return_value=envelope(cooling))
    with pytest.raises(IT600ValidationError, match="still pending"):
        await set_resolution(gateway)
    clock[0] = COMFORT_PENDING_SECONDS
    await set_resolution(gateway)
    [body] = writes(gateway)
    assert (body[FLOOR_BYTE], body[RESOLUTION_BYTE]) == (0, 1)


@pytest.mark.parametrize("order", ORDERS)
async def test_expired_echo_of_the_other_kind_is_recognized(order, monkeypatch):
    """The gateway recorded a command of the first kind the device never applied."""
    gateway, status = setup_gateway()
    first, second = ORDERS[order]
    clock = [0.0]
    monkeypatch.setattr(gateway, "_settings_write_time", lambda: clock[0])
    monkeypatch.setattr("salus_it600.gateway.asyncio.sleep", AsyncMock())
    command = first_command(order, status)
    gateway._make_encrypted_request = AsyncMock(return_value=envelope(status))
    await first(gateway)
    status["sIT600I"]["CommandResponse_d"] = command + "00"
    clock[0] = COMFORT_PENDING_SECONDS
    gateway._make_encrypted_request = AsyncMock(return_value=envelope(status))
    await second(gateway)
    assert [c.args[0] for c in gateway._make_encrypted_request.call_args_list] == ["read", "read", "write"]
    # The unapplied first change is not carried into the second write.
    [body] = writes(gateway)
    expected = (0, 1) if order == "floor_then_resolution" else (3, 0)
    assert (body[FLOOR_BYTE], body[RESOLUTION_BYTE]) == expected
    assert gateway._pending_settings_writes["device-1"].command != command


async def test_noop_write_leaves_no_pending_command():
    gateway, status = setup_gateway()
    gateway._make_encrypted_request = AsyncMock(return_value=envelope(status))
    await gateway.set_climate_device_comfort_warm_floor("device-1", 0)
    assert "device-1" not in gateway._pending_settings_writes
    await set_resolution(gateway)
    assert len(writes(gateway)) == 1


async def test_pending_write_on_one_device_does_not_block_another():
    gateway, _ = setup_gateway()
    statuses = {}
    for device_id in ("device-1", "device-2"):
        statuses[device_id] = status_fixture()
        statuses[device_id]["data"]["UniID"] = device_id
        gateway._climate_devices[device_id] = replace(
            make_climate_device(device_id), data=statuses[device_id]["data"],
            model="SQ610RFNH", sw_version="00000054",
        )

    async def request(command, body, **kwargs):
        device_id = body["id"][0]["data"]["UniID"]
        if command == "read":
            return envelope(copy.deepcopy(statuses[device_id]))
        return {"status": "success", "id": [{"status": "success", "data": {"UniID": device_id, "Endpoint": 9}}]}

    gateway._make_encrypted_request = AsyncMock(side_effect=request)
    await set_floor(gateway, "device-1")
    await set_resolution(gateway, "device-2")
    with pytest.raises(IT600ValidationError, match="still pending"):
        await set_resolution(gateway, "device-1")
    assert set(gateway._pending_settings_writes) == {"device-1", "device-2"}
