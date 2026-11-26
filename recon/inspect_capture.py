"""Inspect captured mitmproxy traffic from recon/captures/mitm_traffic.jsonl."""

from __future__ import annotations

import json
from pathlib import Path

CAPTURE = Path("recon/captures/mitm_traffic.jsonl")


def main() -> None:
    if not CAPTURE.exists():
        print("No capture file found.")
        return

    skip = (
        "mitm.it",
        "google",
        "youtube",
        "ytimg",
        "doubleclick",
        "duolingo",
        "cloudfront",
        "linkedin",
        "ggpht",
        "192.168.1.59",
        "whatsapp",
        "itunes",
        "apple",
        "icloud",
    )

    records = []
    for idx, line in enumerate(CAPTURE.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        host = (r.get("host") or "").lower()
        if any(s in host for s in skip):
            continue
        records.append((idx, r))

    print(f"Found {len(records)} relevant entries.")
    for idx, r in records:
        if r.get("event") == "http_connect":
            print(f"{idx:03d} [{r['ts']}] CONNECT {r.get('host')}:{r.get('port')}")
        else:
            print(f"\n=== Entry {idx:03d} [{r['ts']}] {r.get('method')} {r.get('url')} -> {r.get('status_code')} ===")
            print(json.dumps({
                "request_headers": r.get("request_headers"),
                "request_body": r.get("request_body"),
                "response_headers": r.get("response_headers"),
                "response_body": r.get("response_body"),
            }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
