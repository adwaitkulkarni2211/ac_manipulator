"""Configuration (local TOML or GCS) and secret resolution (.env or GCP Secret Manager)."""

from __future__ import annotations

import base64
import os
import time
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from dotenv import load_dotenv

_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = _REPO_ROOT / "config.toml"
_METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)


class ConfigError(RuntimeError):
    """Raised when configuration or secrets cannot be loaded or parsed."""


def _parse_gs_uri(uri: str) -> tuple[str, str]:
    without_scheme = uri[len("gs://") :]
    if "/" not in without_scheme:
        raise ConfigError(f"Invalid GCS URI {uri!r}; expected gs://<bucket>/<object>.")
    bucket, obj = without_scheme.split("/", 1)
    if not bucket or not obj:
        raise ConfigError(f"Invalid GCS URI {uri!r}; expected gs://<bucket>/<object>.")
    return bucket, obj


def _get_gcp_access_token(http_client: httpx.Client | None = None) -> str:
    """Obtain a GCP OAuth access token from google-auth (if installed) or Metadata Server."""
    try:
        import google.auth  # type: ignore[import-not-found]
        from google.auth.transport.requests import Request as GoogleAuthRequest  # type: ignore[import-not-found]

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(GoogleAuthRequest())
        if creds.token:
            return str(creds.token)
    except ImportError:
        pass

    headers = {"Metadata-Flavor": "Google"}
    try:
        if http_client is not None:
            resp = http_client.get(_METADATA_TOKEN_URL, headers=headers, timeout=5.0)
        else:
            with httpx.Client(timeout=5.0) as client:
                resp = client.get(_METADATA_TOKEN_URL, headers=headers)
        if resp.status_code >= 400:
            raise ConfigError(
                f"GCP Metadata Server returned HTTP {resp.status_code} while fetching access token."
            )
        token = resp.json().get("access_token", "")
        if not token:
            raise ConfigError("GCP Metadata Server response missing access_token.")
        return str(token)
    except httpx.RequestError as exc:
        raise ConfigError(
            "Unable to obtain GCP access token from google-auth or GCP Metadata Server."
        ) from exc


def _fetch_gcs_text(uri: str, *, http_client: httpx.Client | None = None) -> str:
    bucket, obj = _parse_gs_uri(uri)
    token = _get_gcp_access_token(http_client=http_client)
    url = f"https://storage.googleapis.com/storage/v1/b/{quote(bucket, safe='')}/o/{quote(obj, safe='')}?alt=media"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        if http_client is not None:
            resp = http_client.get(url, headers=headers, timeout=10.0)
        else:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(url, headers=headers)
    except httpx.RequestError as exc:
        raise ConfigError(f"Failed to fetch config from {uri}: {exc}") from exc

    if resp.status_code >= 400:
        raise ConfigError(f"GCS returned HTTP {resp.status_code} for {uri}: {resp.text[:200]}")
    return resp.text


def load_config(
    *,
    config_uri: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Load config.toml from local disk or a GCS `gs://bucket/object` URI as a dict."""
    load_dotenv()
    target = (
        config_uri
        or os.getenv("AC_CONFIG_URI")
        or os.getenv("AC_CONFIG_PATH")
        or str(DEFAULT_CONFIG_PATH)
    ).strip()

    if target.startswith("gs://"):
        raw_text = _fetch_gcs_text(target, http_client=http_client)
    else:
        path = Path(target)
        if not path.is_file():
            raise ConfigError(f"Config file not found: {path}")
        raw_text = path.read_text(encoding="utf-8")

    try:
        return tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {target}: {exc}") from exc


_cached_config: dict[str, Any] | None = None
_cached_config_target: str | None = None
_cached_config_at: float = 0.0
_cached_secrets: dict[str, str] = {}


def get_config(*, force_reload: bool = False) -> dict[str, Any]:
    """Return cached TOML config dict, refreshing automatically after AC_CONFIG_CACHE_TTL_S."""
    global _cached_config, _cached_config_target, _cached_config_at
    load_dotenv()
    target = (
        os.getenv("AC_CONFIG_URI")
        or os.getenv("AC_CONFIG_PATH")
        or str(DEFAULT_CONFIG_PATH)
    ).strip()
    ttl_s = float(os.getenv("AC_CONFIG_CACHE_TTL_S", "60"))
    now = time.monotonic()

    if (
        not force_reload
        and _cached_config is not None
        and _cached_config_target == target
        and (ttl_s < 0 or (now - _cached_config_at) < ttl_s)
    ):
        return _cached_config

    cfg = load_config(config_uri=target)
    _cached_config = cfg
    _cached_config_target = target
    _cached_config_at = now
    return cfg


def clear_config_cache() -> None:
    """Clear in-memory config and secret caches (mainly for testing or manual reload)."""
    global _cached_config, _cached_config_target, _cached_config_at
    _cached_config = None
    _cached_config_target = None
    _cached_config_at = 0.0
    _cached_secrets.clear()


def _fetch_secret_manager(
    secret_name: str,
    *,
    project_id: str,
    version: str = "latest",
    http_client: httpx.Client | None = None,
) -> str:
    token = _get_gcp_access_token(http_client=http_client)
    url = (
        f"https://secretmanager.googleapis.com/v1/projects/{quote(project_id, safe='')}"
        f"/secrets/{quote(secret_name, safe='')}/versions/{quote(version, safe='')}:access"
    )
    headers = {"Authorization": f"Bearer {token}"}
    try:
        if http_client is not None:
            resp = http_client.get(url, headers=headers, timeout=10.0)
        else:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(url, headers=headers)
    except httpx.RequestError as exc:
        raise ConfigError(f"Failed to access Secret Manager secret {secret_name!r}: {exc}") from exc

    if resp.status_code >= 400:
        raise ConfigError(
            f"Secret Manager returned HTTP {resp.status_code} for {secret_name!r}: {resp.text[:200]}"
        )
    encoded = resp.json().get("payload", {}).get("data", "")
    if not encoded:
        raise ConfigError(f"Secret Manager returned empty payload for {secret_name!r}.")
    return base64.b64decode(encoded).decode("utf-8").strip()


def get_secret(
    name: str,
    *,
    default: str = "",
    http_client: httpx.Client | None = None,
) -> str:
    """Resolve a secret from env (.env locally / Cloud Run --set-secrets) or GCP Secret Manager."""
    load_dotenv()
    env_val = os.getenv(name, "").strip()
    if env_val:
        return env_val

    if name in _cached_secrets:
        return _cached_secrets[name]

    use_sm = os.getenv("USE_SECRET_MANAGER", "").strip().lower() in ("1", "true", "yes")
    project_id = (os.getenv("SECRET_MANAGER_PROJECT_ID") or os.getenv("GCP_PROJECT_ID") or "").strip()
    if use_sm and project_id:
        secret_id = os.getenv(f"SECRET_NAME_{name}", name).strip()
        val = _fetch_secret_manager(secret_id, project_id=project_id, http_client=http_client)
        _cached_secrets[name] = val
        return val

    return default
