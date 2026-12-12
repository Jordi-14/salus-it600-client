"""Save the state of every Altech thermostat and control box (read-only).

Usage, from the salus-it600-client folder:

    python scripts/dump_altech.py --host GATEWAY_IP --euid GATEWAY_EUID --out before.json

Dumps saved at the repo root are git-ignored (*.json, *.csv).

Nothing is written to the gateway. For every Altech thermostat (ALTHRSQ800) and control
box (ALTHRCU800) endpoint, every block is saved, from readall and the deviceid detail,
to look for unknown fields (static pressure, humidity...). PINLockCode is removed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

# Run from a checkout without installing the client.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from salus_it600.gateway import IT600Gateway  # noqa: E402

REDACTED = {"PINLockCode"}


def _model(item: dict) -> str:
    for block in ("DeviceL", "sBasicS"):
        for key in ("ModelIdentifier_i", "ModelIdentifier"):
            value = item.get(block, {}).get(key)
            if isinstance(value, str):
                return value
    return ""


def _name(item: dict) -> str:
    raw = item.get("sZDO", {}).get("DeviceName")
    try:
        return json.loads(raw)["deviceName"]
    except (TypeError, ValueError, KeyError):
        return ""


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True)
    parser.add_argument("--euid", required=True)
    parser.add_argument("--out", default="altech.json")
    args = parser.parse_args()

    async with IT600Gateway(host=args.host, euid=args.euid) as gateway:
        await gateway.connect()
        response = await gateway._make_encrypted_request("read", {"requestAttr": "readall"})
        items = response.get("id", [])
        box_ids = {
            item.get("data", {}).get("UniID")
            for item in items
            if "sCtrBox" in item or _model(item).upper().startswith("ALTHRCU")
        }
        alth_items = [
            i
            for i in items
            if _model(i).upper().startswith("ALTH") or i.get("data", {}).get("UniID") in box_ids
        ]
        details = {}
        if alth_items:
            detail = await gateway._make_encrypted_request(
                "read", {"requestAttr": "deviceid", "id": [{"data": i["data"]} for i in alth_items]}
            )
            for item in detail.get("id", []):
                data = item.get("data", {})
                details[(data.get("UniID"), data.get("Endpoint"))] = item

    snapshot = {}
    for item in alth_items:
        data = item.get("data", {})
        unique_id = data.get("UniID")
        # The deviceid detail completes the readall summary.
        merged = {**item, **details.get((unique_id, data.get("Endpoint")), {})}
        blocks = {
            block: (
                {k: v for k, v in merged[block].items() if k not in REDACTED}
                if isinstance(merged[block], dict)
                else merged[block]
            )
            for block in merged
            if block != "data"
        }
        if not blocks:
            continue
        key = f"{unique_id}/{data.get('Endpoint')}"
        snapshot[key] = {"name": _name(item), "model": _model(item), **blocks}

    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(snapshot, handle, indent=2, sort_keys=True)
    print(f"Saved {args.out}: {len(snapshot)} endpoints")
    for key, value in snapshot.items():
        mode = value.get("sTherS", {}).get("SystemMode")
        print(f"  {key} {value['name'] or value['model']}: SystemMode={mode}")


if __name__ == "__main__":
    asyncio.run(main())
