"""Unified CarrierAC client supporting Tuya Cloud v2.0 and Local LAN v3.4."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from dotenv import load_dotenv
import tinytuya

from .dps import DP_BY_CODE, DP_BY_ID, resolve_dp_code

TransportMode = Literal["cloud", "local", "auto"]

# Mapping from canonical Thing-Model codes to Tuya v1.0 Standard Instruction codes.
V1_STANDARD_CODES: dict[str, str] = {
    "Power": "switch",
    "temp_set": "temp_set",
    "mode": "mode",
    "windspeed": "windspeed",
}


class CarrierACError(RuntimeError):
    """Raised when a Tuya Cloud or Local LAN AC operation fails."""


@dataclass(frozen=True)
class ACState:
    """Snapshot of the Carrier AC state parsed from Tuya DPs."""

    online: bool | None = None
    power: bool | None = None
    temp_set: int | None = None
    temp_current: int | None = None
    mode: str | None = None
    fan_speed: str | None = None
    digit_light: bool | None = None
    xled: bool | None = None
    mute: bool | None = None
    vertical_swing: bool | None = None
    horizontal_swing: bool | None = None
    turbo: bool | None = None
    eco: bool | None = None
    sleep: bool | None = None
    flexicool: str | None = None
    count_on_min: int | None = None
    count_off_min: int | None = None
    power_consumption_kwh: float | None = None
    raw_properties: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_properties(cls, props: dict[str, Any], *, online: bool | None = None) -> ACState:
        """Build an ACState from a mapping of canonical DP codes to values."""
        raw_kwh = props.get("power_consumption")
        kwh = round(float(raw_kwh) / 100.0, 2) if raw_kwh is not None else None
        v_shake = props.get("vertical_shake")
        h_shake = props.get("horizontal_shake")
        return cls(
            online=online,
            power=props.get("Power"),
            temp_set=props.get("temp_set"),
            temp_current=props.get("environment_temp"),
            mode=props.get("mode"),
            fan_speed=props.get("windspeed"),
            digit_light=props.get("digit_light"),
            xled=props.get("xled"),
            mute=props.get("mute"),
            vertical_swing=(v_shake == "1") if v_shake is not None else None,
            horizontal_swing=(h_shake == "1") if h_shake is not None else None,
            turbo=props.get("turbo"),
            eco=props.get("eco"),
            sleep=props.get("sleep"),
            flexicool=props.get("flexicool"),
            count_on_min=props.get("count_on"),
            count_off_min=props.get("count_off"),
            power_consumption_kwh=kwh,
            raw_properties=dict(props),
        )


class CarrierAC:
    """High-level controller for the Carrier Wi-Fi AC via Tuya Cloud v2.0 or Local LAN."""

    def __init__(
        self,
        *,
        device_id: str | None = None,
        region: str | None = None,
        access_id: str | None = None,
        access_secret: str | None = None,
        local_ip: str | None = None,
        local_key: str | None = None,
        local_version: float = 3.4,
        transport: TransportMode = "cloud",
        cloud_client: Any = None,
        local_device: Any = None,
    ) -> None:
        load_dotenv()
        self.device_id = (device_id or os.getenv("TUYA_DEVICE_ID", "")).strip()
        self.region = (region or os.getenv("TUYA_REGION", "in")).strip()
        self.access_id = (access_id or os.getenv("TUYA_ACCESS_ID", "")).strip()
        self.access_secret = (access_secret or os.getenv("TUYA_ACCESS_SECRET", "")).strip()
        self.local_ip = (local_ip or os.getenv("TUYA_LOCAL_IP", "")).strip()
        self.local_key = (local_key or os.getenv("TUYA_LOCAL_KEY", "")).strip()
        self.local_version = float(os.getenv("TUYA_LOCAL_VERSION", str(local_version)))
        self.transport: TransportMode = transport

        self._cloud = cloud_client
        self._local = local_device

        if not self.device_id:
            raise CarrierACError("TUYA_DEVICE_ID is required.")

    def _get_cloud(self) -> Any:
        if self._cloud is not None:
            return self._cloud
        if not self.access_id or not self.access_secret:
            raise CarrierACError(
                "TUYA_ACCESS_ID and TUYA_ACCESS_SECRET are required for cloud transport."
            )
        cloud = tinytuya.Cloud(
            apiRegion=self.region,
            apiKey=self.access_id,
            apiSecret=self.access_secret,
            apiDeviceID=self.device_id,
        )
        if cloud.error:
            raise CarrierACError(f"Tuya Cloud authentication failed: {cloud.error}")
        self._cloud = cloud
        return cloud

    def _get_local(self) -> Any:
        if self._local is not None:
            return self._local
        if not self.local_ip:
            scanned = tinytuya.deviceScan(verbose=False, maxretry=5)
            for ip, info in scanned.items():
                if info.get("gwId") == self.device_id or info.get("id") == self.device_id:
                    self.local_ip = ip
                    break
        if not self.local_key and self.access_id and self.access_secret:
            cloud = self._get_cloud()
            devices = cloud.getdevices(verbose=False)
            for dev in devices:
                if dev.get("id") == self.device_id and dev.get("key"):
                    self.local_key = dev["key"]
                    break
        if not self.local_ip or not self.local_key:
            raise CarrierACError(
                "TUYA_LOCAL_IP and TUYA_LOCAL_KEY (or cloud credentials to fetch key) "
                "are required for local transport."
            )
        dev = tinytuya.Device(
            self.device_id,
            self.local_ip,
            self.local_key,
            version=self.local_version,
        )
        dev.set_socketTimeout(5)
        self._local = dev
        return dev

    def _use_local(self) -> bool:
        if self.transport == "local":
            return True
        if self.transport == "cloud":
            return False
        return bool(self.local_ip and (self.local_key or (self.access_id and self.access_secret)))

    def get_status(self) -> ACState:
        """Read the current state of all AC properties."""
        if self._use_local():
            return self._get_local_status()
        return self._get_cloud_status()

    def _get_cloud_status(self) -> ACState:
        cloud = self._get_cloud()
        info = cloud.cloudrequest(f"/v1.0/devices/{self.device_id}")
        online = info.get("result", {}).get("online") if isinstance(info, dict) and info.get("success") else None
        resp = cloud.cloudrequest(f"/v2.0/cloud/thing/{self.device_id}/shadow/properties")
        if not resp or not resp.get("success"):
            raise CarrierACError(f"Failed to query Tuya Cloud shadow properties: {resp}")
        props_list = resp.get("result", {}).get("properties", [])
        mapped = {item["code"]: item.get("value") for item in props_list if "code" in item}
        return ACState.from_properties(mapped, online=online)

    def _get_local_status(self) -> ACState:
        dev = self._get_local()
        resp = dev.status()
        if not resp or "dps" not in resp:
            raise CarrierACError(f"Failed to read local Tuya status: {resp}")
        mapped: dict[str, Any] = {}
        for raw_id, val in resp["dps"].items():
            spec = DP_BY_ID.get(int(raw_id))
            if spec:
                mapped[spec.code] = val
        return ACState.from_properties(mapped, online=True)

    def set_properties(
        self,
        properties: dict[str, Any],
        *,
        retries: int = 3,
        backoff_s: float = 1.0,
    ) -> dict[str, Any]:
        """Validate and send one or more DP updates with exponential-backoff retries."""
        if not properties:
            raise ValueError("At least one property must be specified.")

        validated: dict[str, Any] = {}
        for key, value in properties.items():
            spec = resolve_dp_code(key)
            validated[spec.code] = spec.coerce(value)

        last_err: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                if self._use_local():
                    return self._send_local(validated)
                return self._send_cloud(validated)
            except Exception as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(backoff_s * (2 ** (attempt - 1)))
        raise CarrierACError(f"Failed to send properties {validated} after {retries} attempts: {last_err}")

    def _send_cloud(self, validated: dict[str, Any]) -> dict[str, Any]:
        cloud = self._get_cloud()
        v1_cmds = [
            {"code": V1_STANDARD_CODES[code], "value": val}
            for code, val in validated.items()
            if code in V1_STANDARD_CODES
        ]
        v2_props = {
            code: val
            for code, val in validated.items()
            if code not in V1_STANDARD_CODES
        }

        responses: dict[str, Any] = {}
        if v1_cmds:
            resp_v1 = cloud.sendcommand(self.device_id, {"commands": v1_cmds})
            if not resp_v1 or not resp_v1.get("success") or resp_v1.get("result") is False:
                raise CarrierACError(f"Tuya Cloud v1.0 command failed: {resp_v1}")
            responses["v1"] = resp_v1

        if v2_props:
            resp_v2 = cloud.cloudrequest(
                f"/v2.0/cloud/thing/{self.device_id}/shadow/properties/issue",
                action="POST",
                post={"properties": json.dumps(v2_props, separators=(",", ":"))},
            )
            if not resp_v2 or not resp_v2.get("success"):
                raise CarrierACError(f"Tuya Cloud v2.0 command failed: {resp_v2}")
            responses["v2"] = resp_v2

        return responses

    def _send_local(self, validated: dict[str, Any]) -> dict[str, Any]:
        dev = self._get_local()
        dp_payload = {str(DP_BY_CODE[code].dp_id): val for code, val in validated.items()}
        resp = dev.set_multiple_values(dp_payload)
        if isinstance(resp, dict) and resp.get("Error"):
            raise CarrierACError(f"Local Tuya command failed: {resp}")
        return resp if isinstance(resp, dict) else {"result": resp}

    def set_state(
        self,
        *,
        power: bool | None = None,
        temp_c: int | None = None,
        mode: str | None = None,
        fan_speed: str | int | None = None,
        vertical_swing: bool | None = None,
        horizontal_swing: bool | None = None,
        digit_light: bool | None = None,
        xled: bool | None = None,
        mute: bool | None = None,
        turbo: bool | None = None,
        eco: bool | None = None,
        sleep: bool | None = None,
        flexicool: str | None = None,
        count_on_min: int | None = None,
        count_off_min: int | None = None,
    ) -> dict[str, Any]:
        """Set multiple AC parameters in a single atomic command."""
        payload: dict[str, Any] = {}
        if power is not None:
            payload["Power"] = power
        if temp_c is not None:
            payload["temp_set"] = temp_c
        if mode is not None:
            payload["mode"] = mode
        if fan_speed is not None:
            payload["windspeed"] = str(fan_speed)
        if vertical_swing is not None:
            payload["vertical_shake"] = "1" if vertical_swing else "0"
        if horizontal_swing is not None:
            payload["horizontal_shake"] = "1" if horizontal_swing else "0"
        if digit_light is not None:
            payload["digit_light"] = digit_light
        if xled is not None:
            payload["xled"] = xled
        if mute is not None:
            payload["mute"] = mute
        if turbo is not None:
            payload["turbo"] = turbo
        if eco is not None:
            payload["eco"] = eco
        if sleep is not None:
            payload["sleep"] = sleep
        if flexicool is not None:
            payload["flexicool"] = flexicool
        if count_on_min is not None:
            payload["count_on"] = count_on_min
        if count_off_min is not None:
            payload["count_off"] = count_off_min
        return self.set_properties(payload)

    def step_louver(self, steps: int = 1, *, delay_s: float = 0.7) -> None:
        """Pulse the louver step DP `steps` times to adjust vent position."""
        if steps < 1:
            raise ValueError("steps must be >= 1")
        for idx in range(steps):
            self.set_properties({"step": True})
            if idx + 1 < steps and delay_s > 0:
                time.sleep(delay_s)

    def turn_on(
        self,
        *,
        temp_c: int | None = None,
        mode: str | None = None,
        fan_speed: str | int | None = None,
        digit_light: bool | None = False,
        xled: bool | None = None,
        mute: bool | None = None,
        louver_steps: int = 0,
        post_on_delay_s: float = 16.0,
    ) -> dict[str, Any]:
        """Power on the AC, apply display-off after power-on reset, then step louvers."""
        res = self.set_state(
            power=True,
            temp_c=temp_c,
            mode=mode,
            fan_speed=fan_speed,
            mute=mute,
        )
        # AC firmware resets digit_light=True on every power transition; wait then blank it.
        follow_up: dict[str, Any] = {}
        if digit_light is not None:
            follow_up["digit_light"] = digit_light
        if xled is not None:
            follow_up["xled"] = xled
        if follow_up:
            if post_on_delay_s > 0:
                time.sleep(post_on_delay_s)
            res["display"] = self.set_properties(follow_up)

        if louver_steps > 0:
            time.sleep(0.7)
            self.step_louver(louver_steps)
        return res

    def turn_off(
        self,
        *,
        keep_leds_off: bool = True,
        post_off_delay_s: float = 2.0,
    ) -> dict[str, Any]:
        """Power off the AC and re-blank digit_light in standby to suppress the Wi-Fi LED."""
        res = self.set_state(power=False)
        if keep_leds_off:
            if post_off_delay_s > 0:
                time.sleep(post_off_delay_s)
            res["standby_led"] = self.set_properties({"digit_light": False})
        return res
