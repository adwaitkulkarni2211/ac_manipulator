"""CarrierAC client powered by Tuya Cloud v2.0 OpenAPI."""

from __future__ import annotations

import json
import logging
from typing import Any

import tinytuya

from ac_controller.config import get_config, get_secret

from .dps import DP_BY_CODE
from .models import ACState

logger = logging.getLogger(__name__)

TUYA_DEVICE_OFFLINE_CODE = "40000801"


class CarrierACError(RuntimeError):
    """Raised when a Tuya Cloud AC operation fails."""


class RetryablePhaseError(CarrierACError):
    """Base error for transient phase failures that the external scheduler should retry."""


class DeviceOfflineError(RetryablePhaseError):
    """Raised when Tuya Cloud reports the AC is offline (code 40000801)."""


class CarrierAC:
    """High-level controller for the Carrier Wi-Fi AC via Tuya Cloud v2.0."""

    def __init__(
        self,
        *,
        device_id: str | None = None,
        region: str | None = None,
        access_id: str | None = None,
        access_secret: str | None = None,
        cloud_client: Any = None,
    ) -> None:
        self.device_id = (device_id if device_id is not None else get_secret("TUYA_DEVICE_ID")).strip()
        self.region = str(region if region is not None else get_config()["tuya"]["region"]).strip()
        self.access_id = (access_id if access_id is not None else get_secret("TUYA_ACCESS_ID")).strip()
        self.access_secret = (
            access_secret if access_secret is not None else get_secret("TUYA_ACCESS_SECRET")
        ).strip()

        self._cloud = cloud_client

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
            logger.error("Tuya Cloud authentication failed for device %s: %s", self.device_id, cloud.error)
            raise CarrierACError(f"Tuya Cloud authentication failed: {cloud.error}")
        self._cloud = cloud
        return cloud

    @staticmethod
    def _raise_for_tuya_error(action: str, resp: Any) -> None:
        if isinstance(resp, dict) and resp.get("success"):
            return
        if isinstance(resp, dict):
            code = str(resp.get("code", "")).strip()
            msg = str(resp.get("msg", "")).strip()
            if code == TUYA_DEVICE_OFFLINE_CODE or "device offline" in msg.lower():
                logger.warning("Tuya Cloud %s reported device offline: %s", action, resp)
                raise DeviceOfflineError(f"Tuya Cloud {action} failed ({code or 'offline'}): {msg or resp}")
        logger.error("Tuya Cloud %s failed: %s", action, resp)
        raise CarrierACError(f"Tuya Cloud {action} failed: {resp}")

    def get_status(self) -> ACState:
        """Read the current state of all AC properties in a single stateless request pair."""
        cloud = self._get_cloud()
        info = cloud.cloudrequest(f"/v2.0/cloud/thing/{self.device_id}")
        online = info.get("result", {}).get("is_online") if isinstance(info, dict) and info.get("success") else None
        if online is False:
            logger.warning("Tuya Cloud reports AC device is currently offline (is_online=False).")
        resp = cloud.cloudrequest(f"/v2.0/cloud/thing/{self.device_id}/shadow/properties")
        self._raise_for_tuya_error("shadow properties query", resp)
        props_list = resp.get("result", {}).get("properties", [])
        mapped = {item["code"]: item.get("value") for item in props_list if "code" in item}
        state = ACState.from_properties(mapped, online=online)
        logger.info(
            "Fetched AC status: online=%s power=%s temp_set=%s mode=%s windspeed=%s digit_light=%s count_on=%s count_off=%s",
            state.online,
            state.power,
            state.temp_set,
            state.mode,
            state.fan_speed,
            state.digit_light,
            state.count_on_min,
            state.count_off_min,
        )
        return state

    def set_properties(self, properties: dict[str, Any]) -> dict[str, Any]:
        """Validate and send one or more DP updates in a single stateless Tuya Cloud request."""
        if not properties:
            raise ValueError("At least one property must be specified.")

        validated: dict[str, Any] = {}
        for key, value in properties.items():
            spec = DP_BY_CODE.get(key)
            if spec is None:
                raise KeyError(f"Unknown AC DP code: {key!r}")
            validated[spec.code] = spec.coerce(value)

        logger.info("Issuing Tuya DP payload: %s", json.dumps(validated, separators=(",", ":")))
        resp = self._send_cloud(validated)
        logger.info("Tuya DP issue succeeded: %s", resp)
        return resp

    def _send_cloud(self, validated: dict[str, Any]) -> dict[str, Any]:
        cloud = self._get_cloud()
        resp = cloud.cloudrequest(
            f"/v2.0/cloud/thing/{self.device_id}/shadow/properties/issue",
            action="POST",
            post={"properties": json.dumps(validated, separators=(",", ":"))},
        )
        self._raise_for_tuya_error("v2.0 command", resp)
        return resp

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
        step: bool | None = None,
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
        if step is not None:
            payload["step"] = step
        return self.set_properties(payload)


__all__ = [
    "ACState",
    "CarrierAC",
    "CarrierACError",
    "DeviceOfflineError",
    "RetryablePhaseError",
    "TUYA_DEVICE_OFFLINE_CODE",
]
