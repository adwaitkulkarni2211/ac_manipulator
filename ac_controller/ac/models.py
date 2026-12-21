"""Pure hardware state model decoupled from Tuya transport dependencies."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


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


__all__ = ["ACState"]
