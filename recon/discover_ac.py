"""Phase 1: Non-invasive local network discovery for Carrier/Midea/Tuya AC units."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


def get_local_ipv4() -> str | None:
    """Determine the primary local IPv4 address used for LAN routing."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.1.1", 80))
            return s.getsockname()[0]
    except OSError:
        try:
            hostname = socket.gethostname()
            for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
                ip = info[4][0]
                if not ip.startswith("127."):
                    return ip
        except OSError:
            pass
    return None


def get_arp_table() -> list[dict[str, str]]:
    """Parse `arp -a` on Windows to see active LAN IPs and MAC addresses."""
    entries: list[dict[str, str]] = []
    try:
        proc = subprocess.run(
            ["arp", "-a"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[2] in ("dynamic", "static"):
                entries.append({"ip": parts[0], "mac": parts[1], "type": parts[2]})
    except Exception as exc:
        print(f"[arp] Error reading ARP table: {exc!r}", flush=True)
    return entries


def _check_tcp(ip: str, port: int, timeout: float = 0.35) -> tuple[str, int, int]:
    """Return (ip, port, errno) using a blocking non-hanging connect_ex."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        err = sock.connect_ex((ip, port))
        return ip, port, err


def scan_subnet_ports(subnet_cidr: str, ports: list[int]) -> dict[str, Any]:
    """Fast threaded TCP scan on the local /24 subnet for known AC control ports."""
    network = ipaddress.ip_network(subnet_cidr, strict=False)
    targets = [(str(ip), port) for ip in network.hosts() for port in ports]
    hits: dict[str, list[int]] = {}
    permission_errors = 0

    with ThreadPoolExecutor(max_workers=64) as pool:
        for ip, port, err in pool.map(lambda t: _check_tcp(t[0], t[1]), targets):
            if err == 0:
                hits.setdefault(ip, []).append(port)
            elif err == 10013:
                permission_errors += 1

    return {"open_ports": hits, "permission_errors": permission_errors}


async def run_msmart_discover(target_ips: list[str] | None = None) -> list[dict[str, Any]]:
    """Run msmart-ng discovery (broadcast + targeted IP checks)."""
    results: list[dict[str, Any]] = []
    try:
        from msmart.discover import Discover
    except ImportError as exc:
        print(f"[msmart-ng] Not installed or import error: {exc}", flush=True)
        return results

    print("[msmart-ng] Running broadcast discovery...", flush=True)
    try:
        devices = await asyncio.wait_for(Discover.discover(timeout=4, auto_connect=False), timeout=7.0)
        for dev in devices:
            results.append({
                "source": "msmart-broadcast",
                "ip": getattr(dev, "ip", None),
                "port": getattr(dev, "port", None),
                "device_id": getattr(dev, "id", getattr(dev, "device_id", None)),
                "type": hex(getattr(dev, "type", 0)) if isinstance(getattr(dev, "type", None), int) else getattr(dev, "type", None),
                "version": getattr(dev, "version", None),
                "sn": getattr(dev, "sn", None),
                "ssid": getattr(dev, "ssid", None),
                "supported": getattr(dev, "supported", None),
            })
    except Exception as exc:
        print(f"[msmart-ng] Broadcast discovery error: {exc!r}", flush=True)

    for ip in target_ips or []:
        print(f"[msmart-ng] Probing single IP {ip}...", flush=True)
        try:
            dev = await asyncio.wait_for(Discover.discover_single(ip, timeout=3, auto_connect=False), timeout=5.0)
            if dev:
                results.append({
                    "source": "msmart-single",
                    "ip": getattr(dev, "ip", None),
                    "port": getattr(dev, "port", None),
                    "device_id": getattr(dev, "id", getattr(dev, "device_id", None)),
                    "type": hex(getattr(dev, "type", 0)) if isinstance(getattr(dev, "type", None), int) else getattr(dev, "type", None),
                    "version": getattr(dev, "version", None),
                    "sn": getattr(dev, "sn", None),
                    "ssid": getattr(dev, "ssid", None),
                    "supported": getattr(dev, "supported", None),
                })
        except Exception as exc:
            print(f"[msmart-ng] Single IP {ip} probe error: {exc!r}", flush=True)

    return results


async def run_midealocal_discover(target_ips: list[str] | None = None) -> dict[str, Any]:
    """Run midea-local broadcast discovery and optional targeted IP probe."""
    try:
        from midealocal.discover import discover
    except ImportError as exc:
        print(f"[midea-local] Not installed or import error: {exc}", flush=True)
        return {}

    found: dict[str, Any] = {}
    print("[midea-local] Running broadcast discovery...", flush=True)
    try:
        devices = await asyncio.wait_for(discover(), timeout=6.0)
        for k, v in (devices or {}).items():
            found[f"broadcast:{k}"] = v
    except Exception as exc:
        print(f"[midea-local] Broadcast discovery error: {exc!r}", flush=True)

    for ip in target_ips or []:
        print(f"[midea-local] Probing IP {ip}...", flush=True)
        try:
            devices = await asyncio.wait_for(discover(ip_address=ip), timeout=5.0)
            for k, v in (devices or {}).items():
                found[f"ip:{ip}:{k}"] = v
        except Exception as exc:
            print(f"[midea-local] Single IP {ip} error: {exc!r}", flush=True)

    return found


async def listen_tuya_udp(duration: float = 3.0) -> list[dict[str, Any]]:
    """Listen briefly on UDP 6666/6667 for Tuya smart appliance broadcasts."""
    found: list[dict[str, Any]] = []

    class TuyaProto(asyncio.DatagramProtocol):
        def __init__(self, port: int) -> None:
            self.port = port

        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            found.append({
                "port": self.port,
                "from": addr[0],
                "length": len(data),
                "preview": data[:48].hex(),
            })

    loop = asyncio.get_running_loop()
    transports = []
    for port in (6666, 6667):
        try:
            transport, _ = await loop.create_datagram_endpoint(
                lambda p=port: TuyaProto(p),
                local_addr=("0.0.0.0", port),
            )
            transports.append(transport)
        except OSError:
            pass

    if transports:
        print(f"[tuya-udp] Listening on UDP 6666/6667 for {duration}s...", flush=True)
        await asyncio.sleep(duration)
        for t in transports:
            t.close()
    return found


async def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)

    local_ip = get_local_ipv4()
    print(f"Local IPv4: {local_ip or 'unknown'}", flush=True)

    scan_result: dict[str, Any] = {"open_ports": {}, "permission_errors": 0}
    if local_ip:
        prefix = ".".join(local_ip.split(".")[:3]) + ".0/24"
        print(f"[tcp-scan] Scanning {prefix} for Midea (6444) and Tuya (6668)...", flush=True)
        scan_result = await asyncio.to_thread(scan_subnet_ports, prefix, [6444, 6668])
        print(f"[tcp-scan] Result: {json.dumps(scan_result)}", flush=True)

    open_ports: dict[str, list[int]] = scan_result["open_ports"]
    midea_candidate_ips = [ip for ip, ports in open_ports.items() if 6444 in ports]

    msmart_results, midealocal_results, tuya_results = await asyncio.gather(
        run_msmart_discover(midea_candidate_ips),
        run_midealocal_discover(midea_candidate_ips),
        listen_tuya_udp(duration=3.0),
    )

    arp_entries = get_arp_table()

    report = {
        "local_ip": local_ip,
        "tcp_scan": scan_result,
        "msmart_results": msmart_results,
        "midealocal_results": midealocal_results,
        "tuya_udp_results": tuya_results,
        "arp_table": arp_entries,
    }

    out_dir = Path("recon/captures")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "discovery_report.json"
    out_file.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")

    print("\n=== DISCOVERY REPORT ===", flush=True)
    print(json.dumps(report, indent=2, default=str), flush=True)
    print(f"\nSaved report to {os.fspath(out_file)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
