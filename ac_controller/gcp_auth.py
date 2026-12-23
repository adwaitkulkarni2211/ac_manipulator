"""Shared GCP OAuth access token acquisition helper (ADC via google-auth or Metadata Server)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

import httpx

logger = logging.getLogger(__name__)

DEFAULT_GCP_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/cloud-platform",)
METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)

TokenProvider = Callable[[], str]


class GCPAuthError(RuntimeError):
    """Raised when a GCP OAuth access token cannot be acquired."""


def get_gcp_access_token(
    *,
    scopes: Sequence[str] | None = None,
    http_client: httpx.Client | None = None,
) -> str:
    """Obtain a GCP OAuth access token via google-auth ADC or the GCE/Cloud Run Metadata Server."""
    effective_scopes = list(scopes) if scopes else list(DEFAULT_GCP_SCOPES)

    try:
        import google.auth
        from google.auth.exceptions import GoogleAuthError
        from google.auth.transport.requests import Request as GoogleAuthRequest
    except ImportError:
        logger.debug("google-auth is not installed; falling back to GCP Metadata Server.")
    else:
        try:
            creds, _ = google.auth.default(scopes=effective_scopes)
            creds.refresh(GoogleAuthRequest())
            token = getattr(creds, "token", None)
            if token:
                logger.info("Acquired GCP access token via google-auth ADC.")
                return str(token)
            logger.warning("google-auth ADC returned credentials without an access token.")
        except (GoogleAuthError, OSError, RuntimeError, ValueError) as exc:
            logger.warning(
                "google-auth ADC token acquisition failed (%s); falling back to GCP Metadata Server.",
                type(exc).__name__,
            )

    headers = {"Metadata-Flavor": "Google"}
    try:
        if http_client is not None:
            resp = http_client.get(METADATA_TOKEN_URL, headers=headers, timeout=5.0)
        else:
            with httpx.Client(timeout=5.0) as client:
                resp = client.get(METADATA_TOKEN_URL, headers=headers)
    except httpx.RequestError as exc:
        logger.error(
            "Unable to acquire GCP access token from google-auth ADC or Metadata Server: %s",
            type(exc).__name__,
        )
        raise GCPAuthError(
            "Unable to obtain GCP access token from google-auth or GCP Metadata Server."
        ) from exc

    if resp.status_code >= 400:
        logger.error(
            "GCP Metadata Server returned HTTP %d while fetching access token.",
            resp.status_code,
        )
        raise GCPAuthError(
            f"GCP Metadata Server returned HTTP {resp.status_code} while fetching access token."
        )

    try:
        body = resp.json()
    except ValueError as exc:
        logger.error("GCP Metadata Server returned non-JSON token response.")
        raise GCPAuthError("GCP Metadata Server returned invalid JSON token response.") from exc

    token = body.get("access_token", "") if isinstance(body, dict) else ""
    if not token:
        logger.error("GCP Metadata Server response missing access_token.")
        raise GCPAuthError("GCP Metadata Server response missing access_token.")

    logger.info("Acquired GCP access token via GCP Metadata Server.")
    return str(token)


__all__ = [
    "DEFAULT_GCP_SCOPES",
    "GCPAuthError",
    "METADATA_TOKEN_URL",
    "TokenProvider",
    "get_gcp_access_token",
]
