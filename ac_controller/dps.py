"""Hardware Data Point (DP) schema for the Carrier CMI AC (product ce7qqw1tuudhos3q)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DPSpec:
    """Metadata and validation constraints for one Tuya Data Point."""

    dp_id: int
    code: str
    dp_type: str  # "bool", "value", "enum", "bitmap"
    writable: bool
    description: str
    min_val: int | None = None
    max_val: int | None = None
    choices: tuple[str, ...] | None = None
    scale: int = 0

    def coerce(self, raw: Any) -> Any:
        """Coerce and validate a user-supplied value for this DP."""
        if not self.writable:
            raise ValueError(f"DP '{self.code}' (id={self.dp_id}) is read-only.")

        if self.dp_type == "bool":
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, (int, float)) and raw in (0, 1):
                return bool(raw)
            if isinstance(raw, str):
                norm = raw.strip().lower()
                if norm in ("true", "1", "yes", "on"):
                    return True
                if norm in ("false", "0", "no", "off"):
                    return False
            raise ValueError(f"DP '{self.code}' expects a boolean, got {raw!r}.")

        if self.dp_type == "value":
            val = int(round(float(raw)))
            if self.min_val is not None and val < self.min_val:
                raise ValueError(f"DP '{self.code}' minimum is {self.min_val}, got {val}.")
            if self.max_val is not None and val > self.max_val:
                raise ValueError(f"DP '{self.code}' maximum is {self.max_val}, got {val}.")
            return val

        if self.dp_type == "enum":
            val_str = str(raw).strip()
            if self.choices and val_str not in self.choices:
                raise ValueError(
                    f"DP '{self.code}' must be one of {self.choices}, got {val_str!r}."
                )
            return val_str

        raise ValueError(f"Unsupported writable DP type {self.dp_type!r} for '{self.code}'.")


DP_SPECS: tuple[DPSpec, ...] = (
    DPSpec(1, "Power", "bool", True, "Main AC power switch"),
    DPSpec(2, "temp_set", "value", True, "Target temperature (°C)", min_val=16, max_val=31),
    DPSpec(
        4,
        "mode",
        "enum",
        True,
        "Operating mode",
        choices=("auto", "cold", "hot", "wet", "wind"),
    ),
    DPSpec(
        5,
        "windspeed",
        "enum",
        True,
        "Fan speed (1=low, 2=med, 3=high, 4=auto)",
        choices=("1", "2", "3", "4"),
    ),
    DPSpec(20, "Fault", "bitmap", False, "Primary fault bitmap"),
    DPSpec(101, "temp_unit", "bool", True, "Temperature unit (True=C, False=F)"),
    DPSpec(102, "clear_power_consum", "bool", True, "Reset cumulative power consumption"),
    DPSpec(103, "turbo", "bool", True, "Turbo cooling mode"),
    DPSpec(104, "eco", "bool", True, "ECO energy saving mode"),
    DPSpec(105, "children_clock", "bool", True, "Child lock"),
    DPSpec(106, "sleep", "bool", True, "Sleep curve mode"),
    DPSpec(107, "health", "bool", True, "Health mode"),
    DPSpec(108, "mute", "bool", True, "Mute / ultra-quiet mode"),
    DPSpec(109, "environment_temp", "value", False, "Indoor ambient temperature (°C)", min_val=-40, max_val=100),
    DPSpec(110, "count_on", "value", True, "Hardware countdown power-on timer (minutes)", min_val=0, max_val=1440),
    DPSpec(111, "type", "enum", False, "Hardware type flag (1=cool-only, 2=heat-cool)", choices=("1", "2")),
    DPSpec(112, "power_consumption", "value", False, "Cumulative energy usage (scale=2 -> kWh)", scale=2),
    DPSpec(113, "digit_light", "bool", True, "Indoor unit numeric LED display"),
    DPSpec(114, "vertical_shake", "enum", True, "Vertical louver swing (0=off, 1=on)", choices=("0", "1")),
    DPSpec(115, "horizontal_shake", "enum", True, "Horizontal louver swing (0=off, 1=on)", choices=("0", "1")),
    DPSpec(116, "mildew_prevent", "bool", True, "Anti-mildew drying"),
    DPSpec(117, "ele_heat", "bool", True, "Auxiliary electric heat"),
    DPSpec(118, "auto_clean", "bool", True, "Auto clean"),
    DPSpec(119, "count_off", "value", True, "Hardware countdown power-off timer (minutes)", min_val=0, max_val=1440),
    DPSpec(120, "Fault2", "bitmap", False, "Secondary fault bitmap"),
    DPSpec(
        121,
        "flexicool",
        "enum",
        True,
        "Carrier FlexiCool capacity mode",
        choices=("FC0", "FC1", "FC2", "FC3", "FC4", "FC5"),
    ),
    DPSpec(122, "followme", "bool", True, "Follow Me remote temp sensing"),
    DPSpec(123, "selfclean", "bool", True, "Self clean cycle"),
    DPSpec(124, "step", "bool", True, "Louver step pulse (increments vent angle)"),
    DPSpec(125, "xled", "bool", True, "Secondary / extended LED indicator"),
    DPSpec(126, "plasma", "bool", True, "Plasma ionizer"),
)

DP_BY_CODE: dict[str, DPSpec] = {spec.code: spec for spec in DP_SPECS}
DP_BY_ID: dict[int, DPSpec] = {spec.dp_id: spec for spec in DP_SPECS}

# Aliases accepted by CLI/API callers for convenience.
CODE_ALIASES: dict[str, str] = {
    "switch": "Power",
    "power": "Power",
    "temp": "temp_set",
    "fan": "windspeed",
    "led": "digit_light",
    "display": "digit_light",
    "vertical_swing": "vertical_shake",
    "horizontal_swing": "horizontal_shake",
}


def resolve_dp_code(name: str) -> DPSpec:
    """Resolve a canonical DP code or friendly alias to its DPSpec."""
    canonical = CODE_ALIASES.get(name, name)
    if canonical in DP_BY_CODE:
        return DP_BY_CODE[canonical]
    for key, spec in DP_BY_CODE.items():
        if key.lower() == canonical.lower():
            return spec
    raise KeyError(f"Unknown AC DP code: {name!r}")
