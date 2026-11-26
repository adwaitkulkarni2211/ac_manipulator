"""Phase 2 (Track B): mitmproxy addon to capture Carrier Wi-Fi-CMI app API traffic.

Run via:
    .\\.venv\\Scripts\\mitmdump.exe -p 8080 -s recon\\iphone_mitm_logger.py
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mitmproxy import http

CAPTURE_FILE = Path("recon/captures/mitm_traffic.jsonl")
TLS_ERROR_FILE = Path("recon/captures/mitm_tls_errors.jsonl")

IGNORED_HOST_SUBSTRINGS = (
    "apple.com",
    "icloud.com",
    "mzstatic.com",
    "aaplimg.com",
    "cdn-apple.com",
    "googleapis.com",
    "gstatic.com",
    "google-analytics.com",
    "firebase",
    "crashlytics",
    "app-measurement.com",
    "facebook.com",
    "doubleclick.net",
    "appsflyer",
    "adjust.com",
    "umeng.com",
)


def _is_ignored(host: str) -> bool:
    lowered = host.lower()
    return any(part in lowered for part in IGNORED_HOST_SUBSTRINGS)


def _decode_body(raw: bytes | None) -> Any:
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        return text[:4000]


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


class CarrierTrafficLogger:
    """Logs non-noise HTTP(S) traffic, CONNECT tunnels, and TLS pinning failures."""

    def http_connect(self, flow: http.HTTPFlow) -> None:
        host = flow.request.host
        if _is_ignored(host):
            return
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": "http_connect",
            "host": host,
            "port": flow.request.port,
        }
        _append_jsonl(CAPTURE_FILE, record)
        print(f"[CONNECT] {host}:{flow.request.port}", flush=True)

    def response(self, flow: http.HTTPFlow) -> None:
        host = flow.request.pretty_host
        if _is_ignored(host):
            return

        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "method": flow.request.method,
            "url": flow.request.pretty_url,
            "host": host,
            "path": flow.request.path,
            "request_headers": dict(flow.request.headers),
            "request_body": _decode_body(flow.request.raw_content),
            "status_code": flow.response.status_code if flow.response else None,
            "response_headers": dict(flow.response.headers) if flow.response else {},
            "response_body": _decode_body(flow.response.raw_content) if flow.response else None,
        }
        _append_jsonl(CAPTURE_FILE, record)
        status = flow.response.status_code if flow.response else "?"
        print(f"[CAPTURE] {flow.request.method} {flow.request.pretty_url} -> {status}", flush=True)

    def tls_failed_client(self, data: Any) -> None:
        conn = getattr(data, "context", None)
        sni = getattr(getattr(conn, "client", None), "sni", None)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": "tls_failed_client",
            "sni": sni,
            "error": str(getattr(data, "error", "")),
        }
        if sni and not _is_ignored(sni):
            _append_jsonl(TLS_ERROR_FILE, record)
            print(f"[TLS-FAIL] Possible cert pinning on {sni}: {record['error']}", flush=True)


addons = [CarrierTrafficLogger()]
