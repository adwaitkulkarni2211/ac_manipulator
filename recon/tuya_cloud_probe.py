"""Phase 2/3: Probe Tuya Cloud API for the Carrier AC's DPs, status, and local key."""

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
    device_id = os.getenv("TUYA_DEVICE_ID", "d72b6c794ec4acb222tfib").strip()

    if not access_id or not access_secret:
        print("ERROR: Set TUYA_ACCESS_ID and TUYA_ACCESS_SECRET in .env first.")
        return 1

    cloud = tinytuya.Cloud(
        apiRegion=region,
        apiKey=access_id,
        apiSecret=access_secret,
        apiDeviceID=device_id,
    )
    if cloud.error:
        print("Cloud init error:", json.dumps(cloud.error, indent=2))
        return 1

    devices = cloud.getdevices(verbose=False, include_map=True)
    status = cloud.getstatus(device_id)
    functions = cloud.getfunctions(device_id)
    dps_spec = cloud.getdps(device_id)

    report = {
        "device_id": device_id,
        "devices": devices,
        "status": status,
        "functions": functions,
        "dps_spec": dps_spec,
    }

    out_dir = Path("recon/captures")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "tuya_cloud_probe.json"
    out_file.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print("=== DEVICES ===")
    print(json.dumps(devices, indent=2))
    print("\n=== FUNCTIONS ===")
    print(json.dumps(functions, indent=2))
    print("\n=== DPS SPEC ===")
    print(json.dumps(dps_spec, indent=2))
    print("\n=== LIVE STATUS ===")
    print(json.dumps(status, indent=2))
    print(f"\nSaved full report to {out_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
