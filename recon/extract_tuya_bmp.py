"""Extract Tuya app_key from assets/t_s.bmp (pure Python port of read_keys.c)."""

from __future__ import annotations

import ctypes
import zipfile
from fractions import Fraction
from pathlib import Path


def java_string_hash(s: str) -> int:
    acc = 0
    for ch in s.encode("utf-8"):
        acc = (acc * 31 + ch) & 0xFFFFFFFF
    return ctypes.c_int32(acc).value


def solve_coeffs(pairs: list[tuple[int, int]]) -> str | None:
    mul = len(pairs)
    mat: list[list[Fraction]] = []
    for a_val, b_val in pairs:
        row = [Fraction(pow(a_val, exp)) for exp in range(mul - 1, -1, -1)]
        row.append(Fraction(b_val))
        mat.append(row)

    for r in range(mul):
        if mat[r][r] == 0:
            for r2 in range(r + 1, mul):
                if mat[r2][r] != 0:
                    mat[r], mat[r2] = mat[r2], mat[r]
                    break
            else:
                return None
        pivot = mat[r][r]
        for y in range(r + 1, mul):
            if mat[y][r] != 0:
                ratio = mat[y][r] / pivot
                for c in range(r, mul + 1):
                    mat[y][c] = mat[y][c] - ratio * mat[r][c]

    res = mat[mul - 1][mul] / mat[mul - 1][mul - 1]
    if res.denominator != 1:
        return None
    hex_str = format(res.numerator, "x")
    if len(hex_str) % 2:
        hex_str = "0" + hex_str
    try:
        return bytes.fromhex(hex_str).decode("ascii")
    except Exception:
        return hex_str


def extract_from_bmp(app_id: str, bmp_bytes: bytes) -> list[str]:
    pixel_data = bmp_bytes[0x36:]
    n = len(pixel_data)
    h = java_string_hash(app_id)
    if h < 0:
        h = -h
    h = (h % n) // 2

    keys_cnt = pixel_data[(h + 1) % n]
    coeffs_cnt = pixel_data[(h + 2) % n]
    if not (1 <= keys_cnt <= 4) or coeffs_cnt == 0 or coeffs_cnt > 16:
        raise ValueError(f"Header mismatch for {app_id}: keys_cnt={keys_cnt}, coeffs_cnt={coeffs_cnt}")

    magic = (
        (pixel_data[(h + 3) % n] << 24)
        | (pixel_data[(h + 4) % n] << 16)
        | (pixel_data[(h + 5) % n] << 8)
        | pixel_data[(h + 6) % n]
    )
    offs = h ^ magic

    pairs: list[tuple[int, int]] = []
    for _ in range(coeffs_cnt * keys_cnt):
        v1_off = offs % n
        v1_len = pixel_data[v1_off]
        a_bytes = bytes(pixel_data[(v1_off + 1 + i) % n] for i in range(v1_len))
        v2_off = (v1_off + v1_len + 1) % n
        v2_len = pixel_data[v2_off]
        b_bytes = bytes(pixel_data[(v2_off + 1 + i) % n] for i in range(v2_len))
        vnext_off = (v2_off + v2_len + 1) % n
        vnext = (
            (pixel_data[vnext_off] << 24)
            | (pixel_data[(vnext_off + 1) % n] << 16)
            | (pixel_data[(vnext_off + 2) % n] << 8)
            | pixel_data[(vnext_off + 3) % n]
        )
        offs = v1_off ^ vnext
        pairs.append((int.from_bytes(a_bytes, "big"), int.from_bytes(b_bytes, "big")))

    out: list[str] = []
    for i in range(keys_cnt):
        solved = solve_coeffs(pairs[i * coeffs_cnt : (i + 1) * coeffs_cnt])
        if solved:
            out.append(solved)
    return out


def main() -> None:
    apk = Path("recon/captures/carrier.apk")
    candidates = ["qp8y5n484nmwe74c4cm9", "s8mvfvpmfdj8yu9hqktf", "q5ce33g779xwnuumt5we"]
    with zipfile.ZipFile(apk) as z:
        for asset in ["assets/t_s.bmp", "assets/fixed_key.bmp"]:
            data = z.read(asset)
            for app_id in candidates:
                try:
                    keys = extract_from_bmp(app_id, data)
                    print(f"[HIT] {asset} + {app_id} -> {keys}")
                except Exception as exc:
                    print(f"[MISS] {asset} + {app_id} -> {exc}")


if __name__ == "__main__":
    main()
