"""LLM command planning and hardware-aware plan validation."""

from .llm import DEFAULT_FALLBACK_MODELS, DEFAULT_GEMINI_MODEL, GEMINI_API_BASE, GeminiProvider, LLMError, LLMProvider
from .planner import (
    COMMAND_PLAN_SCHEMA,
    DEFAULT_TIMEZONE,
    VALID_PLAN_STATUSES,
    ACCommandPlan,
    ACPlanner,
    PlannedCommand,
    build_user_prompt,
    resolve_timezone,
    sanitize_state_for_prompt,
)
from .validator import (
    MIN_COUNT_OFF_MINUTES,
    POST_ON_CL_WINDOW_SECONDS,
    POST_WAKE_BUFFER_SECONDS,
    PlanValidationError,
    ValidatedPlan,
    validate_plan,
)

__all__ = [
    "ACCommandPlan",
    "ACPlanner",
    "COMMAND_PLAN_SCHEMA",
    "DEFAULT_FALLBACK_MODELS",
    "DEFAULT_GEMINI_MODEL",
    "DEFAULT_TIMEZONE",
    "GEMINI_API_BASE",
    "GeminiProvider",
    "LLMError",
    "LLMProvider",
    "MIN_COUNT_OFF_MINUTES",
    "POST_ON_CL_WINDOW_SECONDS",
    "POST_WAKE_BUFFER_SECONDS",
    "PlanValidationError",
    "PlannedCommand",
    "VALID_PLAN_STATUSES",
    "ValidatedPlan",
    "build_user_prompt",
    "resolve_timezone",
    "sanitize_state_for_prompt",
    "validate_plan",
]
