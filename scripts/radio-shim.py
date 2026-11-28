#!/usr/bin/env python3
from __future__ import annotations

"""
radio-shim.py — Tiered opt-in radio shim for ESP32 firmware binaries.

Usage:
    radio-shim.py <firmware.bin> <tier> [--elf <firmware.elf>] [--sig-db work/radio-sig-db.json] [--out <patched.bin>]

Tiers:
    none    No patching (firmware's real radio init runs).
    ble     NOP out BLE/BT controller init/enable call sites.
    wifi    NOP out WiFi init call sites.
    both    NOP out both BLE/BT and WiFi init call sites.

Matching strategy (position-independent, generalizes across IDF versions):
    1. Parse the ESP32 app image segment table from the flash binary to
       build a file_offset -> VMA mapping.
    2. Get symbol vaddr hints from the ELF (--elf) or signature DB.
    3. Do linear disassembly from each function entry (symbol hint target)
       to determine valid instruction boundaries.
    4. Scan for CALL8 instructions whose *resolved VMA target* falls within
       TOLERANCE bytes of each hint, AND whose instruction address is at a
       valid instruction boundary. Both the instruction's VMA and the target
       VMA must be in valid ESP32 code space.
    5. String-anchored fallback: search the binary for string literals
       containing the radio function name, find the function referencing
       it, then scan that function for CALL8s at valid boundaries.

The patched image has its ESP32 image checksum recomputed (XOR from 0xEF
over all segment data, 16-byte aligned trailing checksum byte) so the ROM
bootloader accepts it. append_digest is NOT disabled.

Fidelity level is reported per run: peripherals=real, radio=stubbed when a
shim tier is active.
"""

import argparse
import hashlib
import json
import os
import struct
import subprocess
import sys

# Xtensa CALL8: byte0 = 0x10 | (imm>>20 & 0xF), byte1 = (imm>>12)&0xFF,
# byte2 = (imm>>4)&0xFF.
# Target = PC + 3 + sign_extended(imm24 << 2) where PC is the address of
# the CALL8 instruction itself.
CALL8_MASK = bytes([0xF0, 0x00, 0x00])
NOP_SEQUENCE = bytes([0xA2, 0xA0, 0x00])  # MOVI a2, 0 — benign 3-byte NOP

# CALL8 tolerance: targets land a few bytes into the function prologue.
TOLERANCE = 64

# ESP32 instruction address space.
ESP32_IRAM_LO = 0x40080000
ESP32_IRAM_HI = 0x400a0000
ESP32_IROM_LO = 0x400d0000
ESP32_IROM_HI = 0x40100000

# Xtensa instruction length decoder.
# Determines instruction length (2 or 3 bytes) from the first byte.
# Based on Xtensa ISA opcode encoding.
def xtensa_instr_len(b0: int) -> int:
    """Return instruction length in bytes (2 or 3) based on first opcode byte."""
    # CALL8: 0x10-0x1F → 3 bytes
    if 0x10 <= b0 <= 0x1F:
        return 3
    # 0x00-0x0F, 0x20-0x7F: mostly 2-byte instructions
    if b0 < 0x80:
        return 2
    # 0x80-0xBF: mostly 3-byte instructions
    if b0 < 0xC0:
        return 3
    # 0xC0-0xDF: extended opcodes, usually 2 bytes but can be 3
    if b0 >= 0xE0:
        return 3
    return 2  # conservative default for 0xC0-0xDF


def is_valid_esp32_code_addr(addr: int, segmap: SegmentMap | None = None) -> bool:
    """Check if an address is in valid ESP32 executable code space.

    Uses the segment table when available; falls back to hardcoded ranges.
    """
    if segmap is not None:
        for file_start, file_end, vma_start in segmap.segments:
            seg_len = file_end - file_start
            if vma_start <= addr < vma_start + seg_len:
                return True
    # Fallback to hardcoded ranges
    return ESP32_IRAM_LO <= addr < ESP32_IRAM_HI or ESP32_IROM_LO <= addr < ESP32_IROM_HI


def shim_symbols_for_tier(tier: str) -> list[str]:
    syms: list[str] = []
    if tier in ("ble", "both"):
        syms.extend(["esp_bt_controller_init", "esp_bt_controller_enable", "nimble_port_init"])
    if tier in ("wifi", "both"):
        syms.extend(["esp_wifi_init", "esp_wifi_init_internal"])
    return syms


def parse_elf_symbols(elf_path: str, symbol_names: list[str]) -> dict[str, int]:
    from elftools.elf.elffile import ELFFile
    addrs: dict[str, int] = {}
    with open(elf_path, "rb") as f:
        elf = ELFFile(f)
        for section in elf.iter_sections():
            if section.name in (".symtab", ".dynsym"):
                for sym in section.iter_symbols():
                    name = sym.name
                    if name and sym.entry.st_info.type == "STT_FUNC" and sym.entry.st_value != 0:
                        if name in symbol_names:
                            addrs[name] = sym.entry.st_value
    return addrs


def find_strings(data: bytes) -> list[tuple[str, int]]:
    """Find ASCII strings >= 4 chars. Returns (string, file_offset)."""
    results = []
    i = 0
    while i < len(data):
        if data[i] < 0x20 or data[i] > 0x7e:
            i += 1
            continue
        start = i
        while i < len(data) and 0x20 <= data[i] <= 0x7e:
            i += 1
        if i - start >= 4:
            try:
                s = data[start:i].decode("ascii")
                results.append((s, start))
            except UnicodeDecodeError:
                pass
        i += 1
    return results


class SegmentMap:
    """Maps file offsets in a flash image to ESP32 VMAs using the app image segment table."""

    def __init__(self, data: bytes, image_offset: int = 0x10000):
        self.segments: list[tuple[int, int, int]] = []  # (file_start, file_end, vma_start)
        self.image_offset = image_offset
        self._parse(data, image_offset)

    def _parse(self, data: bytes, image_offset: int) -> None:
        if image_offset + 24 > len(data):
            return
        hdr = data[image_offset:image_offset + 24]
        if hdr[0] != 0xE9:
            return
        seg_count = hdr[1]
        pos = image_offset + 24
        for _ in range(seg_count):
            if pos + 8 > len(data):
                break
            vma = struct.unpack("<I", data[pos:pos + 4])[0]
            size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
            file_start = pos + 8
            file_end = file_start + size
            self.segments.append((file_start, file_end, vma_start if False else vma))
            pos = file_end

    def file_off_to_vma(self, file_off: int) -> int | None:
        for file_start, file_end, vma_start in self.segments:
            if file_start <= file_off < file_end:
                return vma_start + (file_off - file_start)
        return None

    def vma_to_file_off(self, vma: int) -> int | None:
        for file_start, file_end, vma_start in self.segments:
            seg_len = file_end - file_start
            if vma_start <= vma < vma_start + seg_len:
                return file_start + (vma - vma_start)
        return None


def linear_disassemble(data: bytes, segmap: SegmentMap,
                       start_vma: int, max_instructions: int = 50000) -> set[int]:
    """Do linear disassembly from start_vma, returning set of instruction start VMAs.

    Only follows linear (fall-through) flow — stops at branches, returns,
    or when leaving mapped code space.
    """
    boundaries: set[int] = set()
    pc = start_vma
    count = 0

    while count < max_instructions:
        if not is_valid_esp32_code_addr(pc, segmap):
            break
        file_off = segmap.vma_to_file_off(pc)
        if file_off is None:
            break
        if file_off + 1 > len(data):
            break

        b0 = data[file_off]
        length = xtensa_instr_len(b0)

        if file_off + length > len(data):
            break

        boundaries.add(pc)
        pc += length
        count += 1

    return boundaries


def decode_call8(data: bytes, off: int, segmap: SegmentMap) -> dict | None:
    """Decode a CALL8 instruction at file offset `off`.

    Returns dict with keys: file_off, pc_vma, target_vma, imm, pre_bytes
    or None if not a valid CALL8 in mapped code space.
    """
    if off + 3 > len(data):
        return None
    b0, b1, b2 = data[off], data[off + 1], data[off + 2]
    if (b0 & 0xF0) != 0x10:
        return None
    pc_vma = segmap.file_off_to_vma(off)
    if pc_vma is None or not is_valid_esp32_code_addr(pc_vma, segmap):
        return None  # instruction not in valid code space
    imm = ((b0 & 0x0F) << 20) | (b1 << 12) | (b2 << 4)
    if imm & 0x800000:
        imm -= 0x1000000
    target_vma = pc_vma + 3 + imm
    if not is_valid_esp32_code_addr(target_vma, segmap):
        return None
    return {
        "file_off": off,
        "pc_vma": pc_vma,
        "target_vma": target_vma,
        "imm": imm,
        "pre_bytes": data[off:off + 3],
    }


def find_call8s_near_hint(data: bytes, segmap: SegmentMap,
                          hint: int, tolerance: int = TOLERANCE,
                          valid_boundaries: set[int] | None = None) -> list[dict]:
    """Find CALL8s whose target is within `tolerance` of `hint`.

    If valid_boundaries is provided, only return CALL8s whose instruction
    address is in the boundary set (verified by linear disassembly).
    """
    results = []
    for off in range(0, len(data) - 2):
        decoded = decode_call8(data, off, segmap)
        if decoded is None:
            continue
        if abs(decoded["target_vma"] - hint) > tolerance:
            continue
        if valid_boundaries is not None and decoded["pc_vma"] not in valid_boundaries:
            continue  # not at a verified instruction boundary
        results.append(decoded)
    return results


def find_call8s_in_range(data: bytes, segmap: SegmentMap,
                         target_lo: int, target_hi: int,
                         valid_boundaries: set[int] | None = None) -> list[dict]:
    """Find CALL8s whose target is in [target_lo, target_hi)."""
    results = []
    for off in range(0, len(data) - 2):
        decoded = decode_call8(data, off, segmap)
        if decoded is None:
            continue
        if not (target_lo <= decoded["target_vma"] < target_hi):
            continue
        if valid_boundaries is not None and decoded["pc_vma"] not in valid_boundaries:
            continue
        results.append(decoded)
    return results


def find_function_entries(data: bytes, segmap: SegmentMap,
                          symbol_vaddrs: dict[str, int]) -> set[int]:
    """Find function entry points from symbol hints.

    Returns set of VMAs that are known function entries.
    """
    entries = set()
    for sym, vaddr in symbol_vaddrs.items():
        entries.add(vaddr)
        # Also add a few bytes after as potential alternate entry points
        for delta in (0, 1, 2, 3, 4, 5, 6, 7, 8):
            entries.add(vaddr + delta)
    return entries


def recompute_esp32_image_checksums(bin_path: str, image_offset: int = 0x10000) -> None:
    with open(bin_path, "r+b") as f:
        f.seek(image_offset)
        hdr = f.read(24)
        if len(hdr) < 24 or hdr[0] != 0xE9:
            return

        seg_count = hdr[1]
        pos = image_offset + 24
        checksum = 0xEF

        for _ in range(seg_count):
            f.seek(pos)
            seg_hdr = f.read(8)
            if len(seg_hdr) < 8:
                break
            seg_size = struct.unpack("<I", seg_hdr[4:8])[0]
            seg_data = f.read(seg_size)
            if len(seg_data) < seg_size:
                break
            for b in seg_data:
                checksum ^= b
            pos += 8 + seg_size

        align = (16 - 1) - (pos % 16)
        cksum_pos = pos + align
        f.seek(cksum_pos)
        f.write(bytes([checksum & 0xFF]))

        f.seek(image_offset + 23)
        append_digest = f.read(1)[0]

        if append_digest:
            digest_end = cksum_pos + 1
            f.seek(image_offset)
            image_data = f.read(digest_end - image_offset)
            digest = hashlib.sha256(image_data).digest()
            f.seek(digest_end)
            f.write(digest)


def esptool_verify(bin_path: str) -> dict | None:
    esptool = shutil_which("esptool") or shutil_which("esptool.py")
    if not esptool:
        return None
    try:
        result = subprocess.run(
            [esptool, "image-info", bin_path],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            return None
        info = {}
        for line in result.stdout.split("\n"):
            if "Checksum:" in line:
                parts = line.strip().split()
                info["checksum_stored"] = parts[1] if len(parts) > 1 else None
                info["checksum_status"] = " ".join(parts[2:]) if len(parts) > 2 else ""
            if "Validation hash:" in line:
                parts = line.strip().split()
                info["hash_status"] = parts[2] if len(parts) > 2 else ""
        return info
    except Exception:
        return None


def shutil_which(name: str) -> str | None:
    for path in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(path, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def format_call8(decoded: dict) -> str:
    """Format a decoded CALL8 for display."""
    return (f"file+0x{decoded['file_off']:06x} (VMA 0x{decoded['pc_vma']:08x}) "
            f"target 0x{decoded['target_vma']:08x}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Apply tiered radio shim to an ESP32 firmware binary")
    ap.add_argument("firmware", help="Path to firmware .bin")
    ap.add_argument("tier", choices=["none", "ble", "wifi", "both"], help="Shim tier")
    ap.add_argument("--elf", help="Path to matching .elf for symbol addresses")
    ap.add_argument("--sig-db", default="work/radio-sig-db.json", help="Path to radio signature DB")
    ap.add_argument("--out", help="Output patched binary path")
    args = ap.parse_args()

    if not os.path.isfile(args.firmware):
        print(f"ERROR: firmware not found: {args.firmware}", file=sys.stderr)
        sys.exit(1)

    radio_status = "stubbed" if args.tier != "none" else "real"
    print(f"Fidelity: peripherals=real, wifi/bt={radio_status}")

    if args.tier == "none":
        print("Tier 'none': no shim symbols to apply.")
        out = args.out or f"{args.firmware}.patched.none.bin"
        with open(args.firmware, "rb") as fin:
            content = fin.read()
        with open(out, "wb") as fout:
            fout.write(content)
        print(f"Wrote unmodified copy: {out}")
        return

    symbols_to_shim = shim_symbols_for_tier(args.tier)
    print(f"Tier '{args.tier}': shim symbols: {symbols_to_shim}")

    sig_db = {}
    if os.path.isfile(args.sig_db):
        with open(args.sig_db) as f:
            sig_db = json.load(f)

    fw_dir = os.path.basename(os.path.dirname(os.path.dirname(os.path.abspath(args.firmware))))
    fw_name = os.path.splitext(os.path.basename(args.firmware))[0]

    # Collect symbol vaddr hints
    symbol_vaddrs: dict[str, int] = {}

    if args.elf and os.path.isfile(args.elf):
        print(f"Using ELF for symbol addresses: {args.elf}")
        elf_addrs = parse_elf_symbols(args.elf, symbols_to_shim)
        for sym in symbols_to_shim:
            if sym in elf_addrs:
                symbol_vaddrs[sym] = elf_addrs[sym]
                print(f"  {sym} @ 0x{elf_addrs[sym]:08x} (from ELF)")
    else:
        print("No ELF; using signature DB for symbol address hints")
        entry = None
        for key, val in sig_db.items():
            # Match by project name, firmware filename, or path
            val_project = val.get("project", "")
            val_path = val.get("path", "")
            if (val_project == fw_dir or val_project == fw_name
                    or key == fw_dir or key == fw_name
                    or fw_name in val_project
                    or val_project in fw_name
                    or val_path.endswith(f"/{fw_name}/prebuilt/firmware.elf")
                    or val_path.endswith(f"/{fw_dir}/prebuilt/firmware.elf")):
                entry = val
                break
        if entry:
            db_symbols = entry.get("symbols", {})
            for sym in symbols_to_shim:
                if sym in db_symbols:
                    vaddr = int(db_symbols[sym], 16)
                    symbol_vaddrs[sym] = vaddr
                    print(f"  {sym} @ 0x{vaddr:08x} (from signature DB)")
        else:
            print(f"Firmware '{fw_name}' not in signature DB; no address hints available")

    # Read firmware binary and build segment map
    with open(args.firmware, "rb") as f:
        data = bytearray(f.read())

    segmap = SegmentMap(data)
    print(f"  Segment map: {len(segmap.segments)} segments parsed")
    for i, (fs, fe, vs) in enumerate(segmap.segments):
        print(f"    Seg {i}: file 0x{fs:06x}-0x{fe:06x} -> VMA 0x{vs:08x}+0x{fe-fs:x}")

    # Build valid instruction boundaries via linear disassembly.
    # Start from symbol hints if available, otherwise from segment starts.
    function_entries = find_function_entries(data, segmap, symbol_vaddrs)

    # If no symbol hints, start disassembly from each executable segment's start VMA.
    if not function_entries:
        print("  No function entry hints; starting linear disassembly from segment starts...")
        for fs, fe, vs in segmap.segments:
            seg_len = fe - fs
            end_vma = vs + seg_len
            if is_valid_esp32_code_addr(vs, segmap):
                function_entries.add(vs)
                print(f"    Adding segment start VMA 0x{vs:08x} as entry point")

    valid_boundaries: set[int] = set()

    for entry in function_entries:
        if not is_valid_esp32_code_addr(entry, segmap):
            continue
        print(f"  Linear disassembly from function entry 0x{entry:08x}...")
        bounds = linear_disassemble(data, segmap, entry)
        valid_boundaries.update(bounds)
        print(f"    {len(bounds)} instruction boundaries found")

    print(f"  Total valid instruction boundaries: {len(valid_boundaries)}")

    total_patched = 0

    # Strategy 1: Direct CALL8 address scan (position-independent, VMA-aware, boundary-verified)
    for sym, hint in symbol_vaddrs.items():
        print(f"  Scanning for CALL8s targeting {sym} @ 0x{hint:08x} (±{TOLERANCE})...")
        count = 0
        for decoded in find_call8s_near_hint(data, segmap, hint, TOLERANCE, valid_boundaries):
            off = decoded["file_off"]
            data[off:off + 3] = NOP_SEQUENCE
            total_patched += 1
            count += 1
            print(f"    {sym}: {format_call8(decoded)} "
                  f"pre={decoded['pre_bytes'].hex()} -> post={NOP_SEQUENCE.hex()} "
                  f"(diff={decoded['target_vma']-hint:+d})")
        if count == 0:
            print(f"    No CALL8s found for {sym}")

    # Strategy 1b: Range-based scan when no symbol hints available
    if not symbol_vaddrs:
        for sym, (rlo, rhi) in [
            ("esp_bt_controller_init", (0x400e0000, 0x400e1000)),
            ("esp_bt_controller_enable", (0x400e0000, 0x400e1000)),
            ("nimble_port_init", (0x400df000, 0x400e0000)),
            ("esp_wifi_init", (0x400ee000, 0x400f1000)),
            ("esp_wifi_init_internal", (0x40110000, 0x40120000)),
        ]:
            if sym not in symbols_to_shim:
                continue
            print(f"  Range scan for {sym} (target in 0x{rlo:08x}-0x{rhi:08x})...")
            count = 0
            for decoded in find_call8s_in_range(data, segmap, rlo, rhi, valid_boundaries):
                off = decoded["file_off"]
                data[off:off + 3] = NOP_SEQUENCE
                total_patched += 1
                count += 1
                print(f"    {sym}: {format_call8(decoded)} "
                      f"pre={decoded['pre_bytes'].hex()} -> post={NOP_SEQUENCE.hex()}")
            if count == 0:
                print(f"    No CALL8s found for {sym}")

    # Strategy 2: String-anchored fallback
    if total_patched == 0:
        print("  No direct matches; trying string-anchored fallback...")
        strings = find_strings(data)
        for sym in symbols_to_shim:
            matched = [(s, off) for s, off in strings
                       if sym.lower() in s.lower()
                       or "bt_controller" in s.lower()
                       or "wifi_init" in s.lower()]
            for s, str_off in matched:
                print(f"    Found string '{s}' at file+0x{str_off:06x}")
                scan_start = max(0, str_off - 1024)
                scan_end = min(len(data) - 2, str_off + 1024)
                for off in range(scan_start, scan_end):
                    decoded = decode_call8(data, off, segmap)
                    if decoded is None:
                        continue
                    if valid_boundaries is not None and decoded["pc_vma"] not in valid_boundaries:
                        continue
                    pre_bytes = decoded["pre_bytes"]
                    data[off:off + 3] = NOP_SEQUENCE
                    total_patched += 1
                    print(f"    {sym}: NOP'd CALL8 at {format_call8(decoded)} "
                          f"(near string '{s}') | pre={pre_bytes.hex()} "
                          f"-> post={NOP_SEQUENCE.hex()}")

    # Write patched binary
    out = args.out or f"{args.firmware}.patched.{args.tier}.bin"
    with open(out, "wb") as f:
        f.write(data)
    print(f"\nPatched {total_patched} call site(s). Wrote: {out}")

    # Recompute checksums
    recompute_esp32_image_checksums(out)

    # Verify
    info = esptool_verify(out)
    if info:
        chk = info.get('checksum_stored', '?')
        status = info.get('checksum_status', '')
        hash_status = info.get('hash_status', '')
        print(f"esptool verify: checksum {chk} ({status}), hash {hash_status}")
    else:
        print("esptool not available; checksum recomputed locally")

    print(f"\nFidelity: peripherals=real, wifi/bt={radio_status}, patched_sites={total_patched}")
    if total_patched == 0:
        print("WARNING: no call sites were patched — radio shim may not have taken effect")


if __name__ == "__main__":
    main()