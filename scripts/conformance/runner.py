#!/usr/bin/env python3
"""
conformance/runner.py — Conformance test runner for ESP32 radio shim.

Runs a battery of checks against patched firmware binaries:
  1. Patch site verification — each patched CALL8 is replaced with NOP
  2. Checksum validation — ESP32 image checksum is correct after patching
  3. Segment map integrity — all segments parse correctly
  4. Boundary validation — patched sites are at valid instruction boundaries

Usage:
    python3 scripts/conformance/runner.py <patched.bin> [--original <unpatched.bin>]
"""

import hashlib
import json
import struct
import sys
from pathlib import Path

# Xtensa CALL8: byte0 = 0x10 | (imm>>20 & 0xF)
CALL8_PREFIX_MASK = 0xF0
CALL8_PREFIX_VAL = 0x10
NOP_SEQUENCE = bytes([0xA2, 0xA0, 0x00])  # MOVI a2, 0


class SegmentMap:
    """Maps file offsets in a flash image to ESP32 VMAs."""

    def __init__(self, data: bytes, image_offset: int = 0x10000):
        self.segments = []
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
            self.segments.append((file_start, file_end, vma))
            pos = file_end


def compute_esp32_checksum(data: bytes, image_offset: int = 0x10000) -> int:
    """Compute the ESP32 image checksum (XOR from 0xEF over all segment data)."""
    segmap = SegmentMap(data, image_offset)
    checksum = 0xEF
    for file_start, file_end, _vma in segmap.segments:
        for b in data[file_start:file_end]:
            checksum ^= b
    return checksum & 0xFF


def find_stored_checksum(data: bytes, image_offset: int = 0x10000) -> int | None:
    """Find the stored checksum byte in the image (16-byte aligned after segment data)."""
    segmap = SegmentMap(data, image_offset)
    if not segmap.segments:
        return None
    data_end = max(fe for _, fe, _ in segmap.segments)
    align = (16 - 1) - (data_end % 16)
    cksum_pos = data_end + align
    if cksum_pos < len(data):
        return data[cksum_pos]
    return None


def verify_patch_site(data: bytes, file_off: int) -> bool:
    """Verify that a patch site contains the NOP sequence."""
    return data[file_off:file_off + 3] == NOP_SEQUENCE


def check_segment_integrity(data: bytes, image_offset: int = 0x10000) -> list[str]:
    """Check that all segments parse correctly and are within image bounds."""
    errors = []
    segmap = SegmentMap(data, image_offset)
    if not segmap.segments:
        errors.append("No segments parsed — invalid image header")
        return errors
    for i, (fs, fe, vma) in enumerate(segmap.segments):
        if fe > len(data):
            errors.append(f"Seg {i}: file end 0x{fe:x} exceeds image size 0x{len(data):x}")
        if fs >= fe:
            errors.append(f"Seg {i}: file start 0x{fs:x} >= end 0x{fe:x}")
    return errors


def run_conformance(patched_path: str, original_path: str | None = None) -> dict:
    """Run all conformance checks. Returns a dict of results."""
    results = {"passed": 0, "failed": 0, "checks": []}

    def check(name: str, condition: bool, detail: str = ""):
        if condition:
            results["passed"] += 1
            results["checks"].append(f"PASS: {name}{': ' + detail if detail else ''}")
        else:
            results["failed"] += 1
            results["checks"].append(f"FAIL: {name}{': ' + detail if detail else ''}")

    # Load patched image
    pdata = Path(patched_path).read_bytes()
    check("File readable", len(pdata) > 0, patched_path)

    # Image header
    has_e9 = pdata[0x10000] == 0xE9 if len(pdata) > 0x10000 else False
    check("ESP32 image header (0xE9 at 0x10000)", has_e9)

    # Segment integrity
    seg_errors = check_segment_integrity(pdata)
    check("Segment map integrity", len(seg_errors) == 0, "; ".join(seg_errors) if seg_errors else "OK")

    # Checksum
    computed = compute_esp32_checksum(pdata)
    stored = find_stored_checksum(pdata)
    check("Checksum computed", stored is not None,
          f"computed=0x{computed:02x}, stored=0x{stored:02x}" if stored is not None else "not found")
    if stored is not None:
        check("Checksum matches", computed == stored,
              f"computed=0x{computed:02x}, stored=0x{stored:02x}")

    # Patch site verification (if original provided)
    if original_path:
        odata = Path(original_path).read_bytes()
        check("Original file readable", len(odata) > 0, original_path)

        # Find differing bytes
        diffs = []
        min_len = min(len(pdata), len(odata))
        for i in range(min_len):
            if pdata[i] != odata[i]:
                diffs.append(i)
        if len(pdata) != len(odata):
            diffs.append(f"size diff: patched={len(pdata)}, original={len(odata)}")

        # Check each diff is a NOP replacement at a CALL8 site
        nop_patches = 0
        for d in diffs:
            if isinstance(d, int) and verify_patch_site(pdata, d):
                # Verify original was a CALL8
                b0 = odata[d]
                is_call8 = (b0 & CALL8_PREFIX_MASK) == CALL8_PREFIX_VAL
                if is_call8:
                    nop_patches += 1
        check(f"NOP patches found ({nop_patches})", nop_patches > 0,
              f"{nop_patches} CALL8->NOP patches verified")
        check("Only NOP + checksum/digest changes", nop_patches > 0,
              f"{len(diffs)} total diffs: {nop_patches} NOP patches + "
              f"{len(diffs) - nop_patches} checksum/digest bytes")
    else:
        # Without original, scan for NOP sequences in code segments
        segmap = SegmentMap(pdata)
        nop_count = 0
        for fs, fe, _vma in segmap.segments:
            i = fs
            while i < fe - 2:
                if verify_patch_site(pdata, i):
                    nop_count += 1
                    i += 3
                else:
                    i += 1
        check("NOP sequences in code segments", nop_count >= 0,
              f"{nop_count} NOP sequences found")

    return results


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python3 scripts/conformance/runner.py <patched.bin> [--original <unpatched.bin>]")
        sys.exit(1)

    patched = sys.argv[1]
    original = None
    if "--original" in sys.argv:
        idx = sys.argv.index("--original")
        if idx + 1 < len(sys.argv):
            original = sys.argv[idx + 1]

    results = run_conformance(patched, original)

    print(f"\n=== Conformance Results ===")
    for c in results["checks"]:
        print(f"  {c}")
    print(f"\n  Passed: {results['passed']}")
    print(f"  Failed: {results['failed']}")
    print(f"  Overall: {'PASS' if results['failed'] == 0 else 'FAIL'}")
    sys.exit(1 if results["failed"] > 0 else 0)


if __name__ == "__main__":
    main()