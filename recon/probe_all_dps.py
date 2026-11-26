"""Read-only probe of all Cloud v2.0 Thing Model / Shadow properties and Local LAN raw DPs."""

from __future__ import annotations

import json
import os
from pathlib import Path

from dotenv import load_dotenv
import tinytuya


def main() -> int:
    load_dotenv()
    region = os.getenv("TUYA_REGION", "in").strip()
    access_id = os.getenv("TUYA_ACCESS_ID", "").strip()
    access_secret = os.getenv("TUYA_ACCESS_SECRET", "").strip()
    device_id = os.getenv("TUYA_DEVICE_ID", "").strip()

    cloud = tinytuya.Cloud(
        apiRegion=region,
        apiKey=access_id,
        apiSecret=access_secret,
        apiDeviceID=device_id,
    )

    devices = cloud.getdevices(verbose=False, include_map=True)
    dev_meta = next((d for d in devices if d.get("id") == device_id), devices[0] if devices else {})
    local_key = dev_meta.get("key", "")

    shadow = cloud.cloudrequest(f"/v2.0/cloud/thing/{device_id}/shadow/properties")
    model = cloud.cloudrequest(f"/v2.0/cloud/thing/{device_id}/model")
    dev_info = cloud.cloudrequest(f"/v1.0/devices/{device_id}")

    print("=== CLOUD v2.0 SHADOW PROPERTIES ===")
    print(json.dumps(shadow, indent=2))
    print("\n=== CLOUD v2.0 THING MODEL ===")
    print(json.dumps(model, indent=2))
    print("\n=== CLOUD v1.0 DEVICE INFO ===")
    print(json.dumps(dev_info, indent=2))

    # Local LAN discovery + raw DP status
    local_ip = os.getenv("TUYA_LOCAL_IP", "").strip()
    if not local_ip:
        scanned = tinytuya.deviceScan(verbose=False, maxretry=2)
        for ip, info in scanned.items():
            if info.get("gwId") == device_id or info.get("id") == device_id:
                local_ip = ip
                break

    local_status = {}
    if local_ip and local_key:
        print(f"\n=== LOCAL LAN RAW DPS ({local_ip}) ===")
        dev = tinytuya.Device(device_id, local_ip, local_key, version=3.4)
        dev.set_socketTimeout(4)
        local_status = dev.status()
        print(json.dumps(local_status, indent=2))
    else:
        print("\n[local] Skipped local scan (missing local IP or local key)")

    out = {
        "local_ip": local_ip,
        "shadow_properties": shadow,
        "thing_model": model,
        "device_info": dev_info,
        "local_status": local_status,
    }
    Path("recon/captures/all_dps.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
