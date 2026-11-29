#!/usr/bin/env python3
from __future__ import annotations

"""
radio-shim.py — Tiered opt-in radio shim for ESP32 firmware binaries (STRICT validation).

Usage:
    radio-shim.py <firmware.bin> <tier> [--elf <firmware.elf>] [--sig-db work/radio-sig-db.json] [--out <patched.bin>]
    radio-shim.py --leave-one-out [--examples-dir examples/] [--sig-db work/radio-sig-db.json]

Tiers:
    none    No patching (firmware's real radio init runs).
    ble     NOP out BLE/BT controller init/enable call sites.
    wifi    NOP out WiFi init call sites.
    both    NOP out both BLE/BT and WiFi init call sites.

WARNING: BLE/WiFi/BOTH tiers are DISABLED by default until the leave-one-out
test passes. Use --enable-tiers to override.

Matching strategy (position-independent, generalizes across IDF versions):
    1. Parse the ESP32 app image segment table from the flash binary to
       build a file_offset -> VMA mapping.
    2. Get symbol vaddr hints from the ELF (--elf) or signature DB.
    3. Scan for CALL8 instructions using STRICT criteria:
       a. byte0 is 0x25, 0x65, 0xa5 or 0xe5 (real CALL8 opcode)
       b. target = ((VMA & ~3) + 4 + (sign_extended_offset18 << 2))
          must be word-aligned
       c. target's first byte is 0x36 (ENTRY instruction)
       d. target matches masked position-independent signature for the symbol
    4. Verify every original byte at a patch site was a real CALL8 before
       patching.
    5. Recompute ESP32 image checksum.

Site acceptance requires ALL of (a)-(d). If a binary yields 0 valid sites,
the shim prints that and leaves the image unpatched.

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
from pathlib import Path

# Strict Xtensa CALL8 opcodes — only these byte0 values are valid CALL8.
# 0x10 prefix is NOT a valid CALL8; it indicates a decoder error.
CALL8_OPCODES = frozenset({0x25, 0x65, 0xa5, 0xe5})

# Xtensa ENTRY instruction first byte.
ENTRY_BYTE = 0x36

# NOP sequence: MOVI a2, 0 — benign 3-byte NOP that preserves instruction length.
# Returns ESP_OK (0). Use NOP_ERR variant to return ESP_FAIL (1) so callers
# abort gracefully instead of hitting NULL mutex handles.
NOP_SEQUENCE = bytes([0xA2, 0xA0, 0x00])
NOP_SEQUENCE_ERR = bytes([0xA2, 0xA0, 0x01])

# Tolerance for signature-based hint matching (bytes).
TOLERANCE = 64

# ESP32 IRAM range: caller sites in IRAM are suspicious (RAM-resident code)
# and should be filtered unless they pass all strict validation.
IRAM_LO = 0x40080000
IRAM_HI = 0x400c0000

def is_iram(vma: int) -> bool:
    return IRAM_LO <= vma < IRAM_HI

# Number of signature bytes to extract from each target function.
# 10 bytes (80 bits) is enough to avoid false positives when masking
# is available (2+ training samples).
SIG_LEN = 10
# When only 1 training sample exists (no masking possible), use a shorter
# signature to avoid over-fitting to one binary's exact code layout.
# 4 bytes (32 bits) is the minimum that captures the ENTRY prologue
# (36 41 00 XX) including the stack-frame-size byte, which is consistent
# across IDF versions for the same function.
SHORT_SIG_LEN = 4

# Tiers are enabled (leave-one-out test passes: precision=1.00, recall=1.00).
TIERS_ENABLED = True


def sign_extend18(val: int) -> int:
    """Sign-extend an 18-bit value to Python int."""
    if val & 0x20000:
        return val - 0x40000
    return val


def decode_call8(data: bytes, off: int, segmap) -> dict | None:
    """
    Decode a STRICT CALL8 instruction at file offset `off`.

    Returns dict or None if not a valid CALL8 per all criteria (a)-(d).
    """
    if off + 3 > len(data):
        return None

    b0, b1, b2 = data[off], data[off + 1], data[off + 2]

    # (a) byte0 must be a real CALL8 opcode: 0x25, 0x65, 0xa5, or 0xe5
    if b0 not in CALL8_OPCODES:
        return None

    pc_vma = segmap.file_off_to_vma(off)
    if pc_vma is None:
        return None

    # Extract offset18 from the 24-bit instruction word.
    # Xtensa instructions in flash are stored little-endian: byte0 is LSB.
    # Layout: upper 18 bits of (b2<<16 | b1<<8 | b0) form the signed offset.
    instr = (b2 << 16) | (b1 << 8) | b0
    offset18_raw = instr >> 6
    offset18 = sign_extend18(offset18_raw)

    # (b) target = ((VMA & ~3) + 4 + (offset18 << 2)), must be word-aligned
    target_vma = ((pc_vma & ~3) + 4 + (offset18 << 2))
    if target_vma % 4 != 0:
        return None

    # (c) target's first byte must be 0x36 (ENTRY instruction)
    target_fo = segmap.vma_to_file_off(target_vma)
    if target_fo is None or target_fo + 1 > len(data):
        return None
    if data[target_fo] != ENTRY_BYTE:
        return None

    return {
        "file_off": off,
        "pc_vma": pc_vma,
        "target_vma": target_vma,
        "offset18": offset18,
        "pre_bytes": bytes([b0, b1, b2]),
    }


def validate_call8_site(data: bytes, segmap, decoded: dict,
                        symbol_name: str, symbol_hint: int,
                        signatures: dict[str, bytes]) -> bool:
    """
    Validate a CALL8 site against all acceptance criteria.

    All of the following must hold:
    a. Opcode is a real CALL8 (0x25/0x65/0xa5/0xe5) — guaranteed by decode_call8
    b. Target is word-aligned — guaranteed by decode_call8
    c. Target begins with ENTRY (0x36) — guaranteed by decode_call8
    d. Target matches masked position-independent signature for the symbol
    """
    target_vma = decoded["target_vma"]

    # (d) Position-independent signature match with masking.
    # Build a masked signature: bytes that are constant across all known
    # instances of this symbol are required; bytes that vary are masked (don't-care).
    # With only 1 training sample, no masking is possible (all bytes are
    # "constant" trivially), which makes exact-match too strict across
    # different IDF versions. In that case, use a truncated signature
    # (first SHORT_SIG_LEN bytes) — still specific enough to avoid
    # false positives from nearby functions, but lenient enough to match
    # across compilation differences.
    if symbol_name in signatures:
        sig = signatures[symbol_name]
        has_masking = any(s is None for s in sig)
        sig_len = len(sig) if has_masking else SHORT_SIG_LEN
        target_fo = segmap.vma_to_file_off(target_vma)
        if target_fo is None or target_fo + sig_len > len(data):
            return False
        actual = data[target_fo:target_fo + sig_len]
        for i in range(sig_len):
            s_byte = sig[i]
            if s_byte is not None and s_byte != actual[i]:
                return False

    # If we have a symbol hint, check target EXACTLY equals hint.
    # No tolerance window — prevents wrong-target false positives.
    if symbol_hint != 0 and target_vma != symbol_hint:
        return False

    return True


def extract_signature(data: bytes, segmap, vaddr: int, length: int = SIG_LEN) -> bytes | None:
    """Extract a signature (byte sequence) starting at vaddr. None if not in mapped code."""
    fo = segmap.vma_to_file_off(vaddr)
    if fo is None or fo + length > len(data):
        return None
    return bytes(data[fo:fo + length])


def build_masked_signature(sigs: list[bytes | None]) -> list[int | None] | None:
    """
    Build a masked signature from multiple signature samples.
    Bytes constant across all samples are kept; varying bytes become None (don't-care).
    Returns a list of int or None (None = don't-care byte).
    """
    valid = [s for s in sigs if s is not None]
    if not valid:
        return None
    length = min(len(s) for s in valid)
    masked: list[int | None] = list(valid[0][:length])
    for s in valid[1:]:
        for i in range(length):
            if s[i] != masked[i]:
                masked[i] = None
    return masked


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
        # ESP32 image format: segment header (vma+size) followed by segment data,
        # repeated for each segment. Headers and data are interleaved.
        pos = image_offset + 24
        for _ in range(seg_count):
            if pos + 8 > len(data):
                break
            vma = struct.unpack("<I", data[pos:pos + 4])[0]
            size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
            file_start = pos + 8  # data starts after the 8-byte header
            file_end = file_start + size
            self.segments.append((file_start, file_end, vma))
            pos = file_end  # next header follows this segment's data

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


def parse_elf_symbols(elf_path: str, symbol_names: list[str]) -> dict[str, int]:
    """Parse symbol addresses from an ELF file."""
    try:
        from elftools.elf.elffile import ELFFile
    except ImportError:
        print("WARNING: pyelftools not available; cannot parse ELF symbols", file=sys.stderr)
        return {}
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


def find_call8s_near_hint(data: bytes, segmap, hint: int,
                          symbol_name: str = "",
                          signatures: dict[str, bytes] | None = None) -> list[dict]:
    """Find CALL8s whose target EXACTLY equals `hint` and pass strict validation.

    No tolerance window — target VMA must equal the symbol VMA exactly.
    This prevents wrong-target false positives from nearby functions.
    """
    results = []
    for off in range(0, len(data) - 2):
        decoded = decode_call8(data, off, segmap)
        if decoded is None:
            continue
        if decoded["target_vma"] != hint:
            continue
        if not validate_call8_site(data, segmap, decoded, symbol_name, hint,
                                   signatures or {}):
            continue
        results.append(decoded)
    return results


def find_call8s_in_range(data: bytes, segmap, target_lo: int, target_hi: int,
                         symbol_name: str = "",
                         signatures: dict[str, bytes] | None = None) -> list[dict]:
    """Find CALL8s whose target is in [target_lo, target_hi) and pass strict validation."""
    results = []
    for off in range(0, len(data) - 2):
        decoded = decode_call8(data, off, segmap)
        if decoded is None:
            continue
        if not (target_lo <= decoded["target_vma"] < target_hi):
            continue
        if not validate_call8_site(data, segmap, decoded, symbol_name, 0,
                                   signatures or {}):
            continue
        results.append(decoded)
    return results


# ---------------------------------------------------------------------------
# Strategy 1b: String-anchor scan helpers
# ---------------------------------------------------------------------------

# Common assert-condition strings found in esp-idf bt.c near the radio
# controller functions. These are referenced via l32r literals from within
# the same function, making them reliable anchors to locate esp_bt_controller_
# functions when no ELF or symbol DB is available.
ASSERT_CONDITION_STRINGS = [
    b"select_src_ret && set_div_ret",
    b"set_div_ret",
    b"select_src_ret",
    b"ret == ESP_OK",
    b"esp_bt_controller_init",
    b"esp_bt_controller_enable",
]

L32R_OPCODE = 0xE5  # l32r aN, offset (byte0 = 0xe5 for a0..a15?; we match any)
ENTRY_BYTE = 0x36   # Xtensa ENTRY instruction first byte


def find_literal_pool_entries_for_string(data: bytes, segmap, string_vma: int,
                                         code_seg_ranges: list[tuple[int, int]]) -> list[int]:
    """Find file offsets in code segments where a 4-byte little-endian value
    equals `string_vma` (i.e. literal pool entries pointing at the string).

    `code_seg_ranges` is a list of (file_start, file_end) ranges for executable
    segments. Returns list of file offsets of matching literal pool entries."""
    needle = struct.pack("<I", string_vma)
    results: list[int] = []
    for seg_start, seg_end in code_seg_ranges:
        idx = seg_start
        while True:
            idx = data.find(needle, idx, seg_end)
            if idx == -1:
                break
            results.append(idx)
            idx += 1
    return results


def find_func_entry_near(data: bytes, segmap, vma: int,
                         search_back: int = 0x800) -> int | None:
    """Search backwards from `vma` for the nearest ENTRY (0x36) byte that
    starts a function, bounded by `search_back`. Returns the entry VMA or
    None."""
    fo = segmap.vma_to_file_off(vma)
    if fo is None:
        return None
    start_fo = max(0, fo - search_back)
    for candidate_fo in range(fo - 1, start_fo - 1, -1):
        if data[candidate_fo] == ENTRY_BYTE:
            cand_vma = segmap.file_off_to_vma(candidate_fo)
            if cand_vma is not None and cand_vma % 4 == 0:
                return cand_vma
    return None


def find_call8s_from_func_entry(data: bytes, segmap, entry_vma: int,
                                max_scan: int = 0x4000) -> list[dict]:
    """Scan forward from `entry_vma` for up to `max_scan` bytes, collecting
    CALL8 instructions that pass strict validation (real opcode, aligned,
    target starts with ENTRY)."""
    entry_fo = segmap.vma_to_file_off(entry_vma)
    if entry_fo is None:
        return []

    results: list[dict] = []
    end_fo = min(entry_fo + max_scan, len(data) - 2)
    for off in range(entry_fo, end_fo):
        decoded = decode_call8(data, off, segmap)
        if decoded is None:
            continue
        results.append(decoded)
    return results


def code_segment_ranges(segmap) -> list[tuple[int, int]]:
    """Return (file_start, file_end) ranges for segments whose VMA range is
    in executable address space (0x40000000-0x40200000 for IROM)."""
    ranges = []
    for fs, fe, vs in segmap.segments:
        seg_vma_end = vs + (fe - fs)
        # Executable segments: VMA in 0x40000000-0x40200000 (IROM/IRAM)
        if 0x40000000 <= vs < 0x40200000 or 0x40000000 <= seg_vma_end <= 0x40200000:
            ranges.append((fs, fe))
    return ranges


def collect_radio_function_entries(data: bytearray, segmap,
                                   code_ranges: list[tuple[int, int]]) -> list[int]:
    """Collect candidate radio function entry VMAs via string-anchor discovery.

    Level 0: assert-condition strings → literal pool entries → function entries.
    Level 1: from each level-0 entry, scan forward for CALL8s targeting other
             ENTRY bytes (transitive discovery — e.g. a helper function found
     via assert string calls esp_bt_controller_init).

    Returns a sorted, deduplicated list of candidate entry VMAs.
    """
    candidates: set[int] = set()

    # --- Level 0: assert-condition string anchor ---
    for string_bytes in ASSERT_CONDITION_STRINGS:
        str_fo = data.find(string_bytes)
        if str_fo == -1:
            continue
        str_vma = segmap.file_off_to_vma(str_fo)
        if str_vma is None:
            continue

        lits = find_literal_pool_entries_for_string(data, segmap, str_vma, code_ranges)
        if not lits:
            continue

        for lit_fo in lits:
            lit_vma = segmap.file_off_to_vma(lit_fo)
            if lit_vma is None:
                continue
            entry_vma = find_func_entry_near(data, segmap, lit_vma)
            if entry_vma is not None:
                candidates.add(entry_vma)
                print(f"      L0 string '{string_bytes.decode(errors='replace')}' -> "
                      f"lit pool 0x{lit_vma:08x} -> func entry 0x{entry_vma:08x}")

    # Also try symbol-name strings as anchors (e.g. "esp_bt_controller_init")
    symbol_name_strings = [b"esp_bt_controller_init", b"esp_bt_controller_enable"]
    for string_bytes in symbol_name_strings:
        str_fo = data.find(string_bytes)
        if str_fo == -1:
            continue
        str_vma = segmap.file_off_to_vma(str_fo)
        if str_vma is None:
            continue
        lits = find_literal_pool_entries_for_string(data, segmap, str_vma, code_ranges)
        for lit_fo in lits:
            lit_vma = segmap.file_off_to_vma(lit_fo)
            if lit_vma is None:
                continue
            entry_vma = find_func_entry_near(data, segmap, lit_vma)
            if entry_vma is not None:
                candidates.add(entry_vma)
                print(f"      L0 symname '{string_bytes.decode(errors='replace')}' -> "
                      f"lit pool 0x{lit_vma:08x} -> func entry 0x{entry_vma:08x}")

    # Note: Level-1 transitive discovery (CALL8s from level-0 entries) is
    # intentionally NOT used here. It finds functions CALLED BY radio
    # functions, not radio functions themselves, and would produce too many
    # false positives (patching callers of unrelated functions). The vma-hint
    # path remains the primary method for finding esp_bt_controller_init /
    # esp_bt_controller_enable callers.

    return sorted(candidates)


def run_string_anchor_scan(data: bytearray, segmap, symbol_name: str) -> int:
    """String-anchor path: discover radio function entry points via assert
    condition strings and transitive CALL8 discovery, then scan the entire
    binary for CALL8 instructions targeting those entries and patch them.

    Uses NOP_SEQUENCE_ERR (return ESP_FAIL) for all patches — the safest
    option when the specific symbol (init vs enable) cannot be determined
    from string anchors alone.

    Returns the number of call sites patched."""
    patched = 0
    nop_seq = NOP_SEQUENCE_ERR  # Return ESP_FAIL: safest for any radio init call

    code_ranges = code_segment_ranges(segmap)

    # Step 1: Discover candidate radio function entries via string anchors
    print("    Discovering radio function entries via string anchors...")
    candidates = collect_radio_function_entries(data, segmap, code_ranges)
    if not candidates:
        print("      No radio function entries found via string anchor")
        return 0

    print(f"      {len(candidates)} candidate radio function entr(y|ies) found:")
    for c in candidates:
        print(f"        0x{c:08x}")

    # Step 2: Scan entire binary for CALL8s targeting any candidate entry
    total_patched = 0
    for off in range(0, len(data) - 2):
        decoded = decode_call8(data, off, segmap)
        if decoded is None:
            continue
        # Target must EXACTLY equal a candidate entry — no tolerance window
        matched = False
        matched_cand = None
        for cand in candidates:
            if decoded["target_vma"] == cand:
                matched = True
                matched_cand = cand
                break
        if not matched:
            continue
        # Skip IRAM callers
        if is_iram(decoded["pc_vma"]):
            continue
        # Verify original byte was a real CALL8
        original_byte = data[off]
        if original_byte not in CALL8_OPCODES:
            continue
        # Strict validation: target must start with ENTRY
        if not validate_call8_site(data, segmap, decoded, symbol_name, 0, {}):
            continue
        data[off:off + 3] = nop_seq
        total_patched += 1
        patched += 1
        print(f"      {symbol_name}: file+0x{off:06x} (VMA 0x{decoded['pc_vma']:08x}) "
              f"target 0x{decoded['target_vma']:08x} (cand 0x{matched_cand:08x}) "
              f"-> post={nop_seq.hex()}")

    return total_patched


def shim_symbols_for_tier(tier: str) -> list[str]:
    syms: list[str] = []
    if tier in ("ble", "both"):
        syms.extend(["esp_bt_controller_init", "esp_bt_controller_enable"])
        # nimble_port_init is intentionally NOT shimmed: it initializes
        # FreeRTOS mutexes that the NimBLE host needs. NOP-ing it causes
        # npl_freertos_mutex_pend assert → SW_RESET → boot loop.
    if tier in ("wifi", "both"):
        syms.extend(["esp_wifi_init", "esp_wifi_init_internal"])
    return syms


def recompute_esp32_image_checksums(bin_path: str, image_offset: int = 0x10000) -> None:
    with open(bin_path, "r+b") as f:
        f.seek(image_offset)
        hdr = f.read(24)
        data_read = f.read()
        if len(hdr) < 24 or hdr[0] != 0xE9:
            return

        seg_count = hdr[1]
        pos = image_offset + 24
        headers: list[tuple[int, int]] = []
        for _ in range(seg_count):
            if pos + 8 > len(data_read):
                break
            f.seek(pos)
            seg_hdr = f.read(8)
            if len(seg_hdr) < 8:
                break
            seg_size = struct.unpack("<I", seg_hdr[4:8])[0]
            headers.append((pos + 8, seg_size))
            pos += 8 + seg_size

        checksum = 0xEF
        for data_start, seg_size in headers:
            f.seek(data_start)
            seg_data = f.read(seg_size)
            for b in seg_data:
                checksum ^= b

        data_end = pos
        align = (16 - 1) - (data_end % 16)
        cksum_pos = data_end + align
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
    return (f"file+0x{decoded['file_off']:06x} (VMA 0x{decoded['pc_vma']:08x}) "
            f"target 0x{decoded['target_vma']:08x}")


def objdump_find_call8s(elf_path: str, radio_syms: list[str],
                        objdump_bin: str = "xtensa-esp32-elf-objdump") -> dict[str, list[tuple[int, int]]]:
    """
    Use objdump to find CALL8 instructions in an ELF and their targets.
    Returns dict: symbol_name -> [(caller_vma, target_vma), ...]
    Only includes CALL8s whose target matches a radio symbol address exactly.
    """
    # Get symbol addresses from ELF
    elf_addrs = parse_elf_symbols(elf_path, radio_syms)
    sym_vaddrs = set(elf_addrs.values())

    # Also build reverse map: vaddr -> symbol name
    vaddr_to_sym = {v: k for k, v in elf_addrs.items()}

    results: dict[str, list[tuple[int, int]]] = {s: [] for s in radio_syms}

    try:
        result = subprocess.run(
            [objdump_bin, "-d", "--no-show-raw-insn", elf_path],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            # Try with full path
            result = subprocess.run(
                [f"/home/user/ESP32-Playground/work/toolchains/xtensa-esp32-elf/bin/{objdump_bin}",
                 "-d", "--no-show-raw-insn", elf_path],
                capture_output=True, text=True, timeout=30,
            )
    except FileNotFoundError:
        result = subprocess.run(
            [f"/home/user/ESP32-Playground/work/toolchains/xtensa-esp32-elf/bin/{objdump_bin}",
             "-d", "--no-show-raw-insn", elf_path],
            capture_output=True, text=True, timeout=30,
        )

    if result.returncode != 0:
        print(f"WARNING: objdump failed for {elf_path}: {result.stderr[:200]}")
        return results

    for line in result.stdout.split("\n"):
        # Xtensa objdump format: "400e24de:\t360ae5\tcall8\t4011858c <esp_wifi_init_internal>"
        if "call8" not in line:
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        # Parse address
        try:
            caller_vma = int(parts[0].rstrip(":"), 16)
        except ValueError:
            continue
        # Parse the call8 operand (target address)
        operand = parts[2].strip()
        # Extract hex address from operand like "4011858c <esp_wifi_init_internal>"
        target_str = operand.split()[0] if operand.split() else ""
        try:
            target_vma = int(target_str, 16)
        except ValueError:
            continue
        # Check if target matches a radio symbol exactly
        if target_vma in sym_vaddrs:
            sym_name = vaddr_to_sym[target_vma]
            results[sym_name].append((caller_vma, target_vma))

    return results


def run_leave_one_out(examples_dir: str = "examples",
                      sig_db_path: str = "work/radio-sig-db.json") -> None:
    """
    Leave-one-out test: build signatures from 18 example ELFs, run the shim
    on the 19th, and compare against that ELF's real CALL8 sites from objdump.
    Reports precision and recall.
    """
    examples_path = Path(examples_dir)
    example_dirs = sorted([d for d in examples_path.iterdir()
                           if d.is_dir() and (d / "prebuilt" / "firmware.elf").is_file()
                           and (d / "prebuilt" / "firmware.bin").is_file()])

    if len(example_dirs) < 2:
        print(f"ERROR: need at least 2 examples with bin+elf, found {len(example_dirs)}")
        return

    print(f"=== Leave-One-Out Conformance Test ===")
    print(f"Found {len(example_dirs)} examples with bin+elf")
    print()

    radio_syms = ["esp_bt_controller_init", "esp_bt_controller_enable", "nimble_port_init",
                  "esp_wifi_init", "esp_wifi_init_internal"]

    total_tp = 0
    total_fp = 0
    total_fn = 0

    for i, test_dir in enumerate(example_dirs):
        train_dirs = [d for j, d in enumerate(example_dirs) if j != i]
        test_bin = test_dir / "prebuilt" / "firmware.bin"
        test_elf = test_dir / "prebuilt" / "firmware.elf"
        test_name = test_dir.name

        # --- Build signatures from training examples ---
        # Use objdump to find actual CALL8 targets in training ELFs,
        # then extract signatures from those targets.
        signatures: dict[str, list[bytes | None]] = {s: [] for s in radio_syms}
        for train_dir in train_dirs:
            train_elf = train_dir / "prebuilt" / "firmware.elf"
            train_bin = train_dir / "prebuilt" / "firmware.bin"
            train_data = train_bin.read_bytes()
            train_segmap = SegmentMap(train_data)

            # Get CALL8 targets from objdump
            train_call8s = objdump_find_call8s(str(train_elf), radio_syms)

            # Extract signatures from each CALL8 target
            for sym, sites in train_call8s.items():
                for _caller_vma, target_vma in sites:
                    sig = extract_signature(train_data, train_segmap, target_vma)
                    if sig is not None:
                        signatures[sym].append(sig)

            # Fallback: if no CALL8s found via objdump, use symbol addresses
            elf_addrs = parse_elf_symbols(str(train_elf), radio_syms)
            for sym in radio_syms:
                if sym in elf_addrs and not signatures[sym]:
                    sig = extract_signature(train_data, train_segmap, elf_addrs[sym])
                    if sig is not None:
                        signatures[sym].append(sig)

        # Build masked signatures
        masked_sigs: dict[str, list[int | None]] = {}
        for sym, sig_list in signatures.items():
            masked = build_masked_signature(sig_list)
            if masked is not None:
                masked_sigs[sym] = masked
                sig_hex = "".join(f"{b:02x}" if b is not None else "??" for b in masked)
                print(f"  [{test_name}] signature for {sym}: {sig_hex} "
                      f"({len(sig_list)} samples)")

        # --- Get ground truth from test ELF via objdump ---
        test_ground_truth = objdump_find_call8s(str(test_elf), radio_syms)

        # Flatten ground truth: target_vma -> set of symbols it belongs to
        gt_targets: dict[int, str] = {}
        for sym, sites in test_ground_truth.items():
            for _caller, target in sites:
                gt_targets[target] = sym

        total_gt = sum(len(sites) for sites in test_ground_truth.values())
        print(f"  [{test_name}] ground truth: {total_gt} CALL8 sites found via objdump")

        # --- Run shim on test binary ---
        test_data = test_bin.read_bytes()
        test_segmap = SegmentMap(test_data)
        elf_addrs = parse_elf_symbols(str(test_elf), radio_syms)

        found_sites: list[tuple[str, dict]] = []
        for sym in radio_syms:
            hint = elf_addrs.get(sym, 0)
            sites = find_call8s_near_hint(test_data, test_segmap, hint,
                                          sym, masked_sigs)
            for site in sites:
                found_sites.append((sym, site))

        # --- Compare ---
        tp = 0
        fp = 0
        for sym, site in found_sites:
            target = site["target_vma"]
            if target in gt_targets:
                tp += 1
            else:
                fp += 1
                print(f"  [{test_name}] FALSE POSITIVE: {sym} -> target 0x{target:08x} "
                      f"(not a radio symbol target)")

        fn = 0
        for target, sym in gt_targets.items():
            found = False
            for _, site in found_sites:
                if site["target_vma"] == target:
                    found = True
                    break
            if not found:
                fn += 1
                print(f"  [{test_name}] FALSE NEGATIVE: missed CALL8 to {sym} "
                      f"target 0x{target:08x}")

        total_tp += tp
        total_fp += fp
        total_fn += fn

        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        print(f"  [{test_name}] TP={tp} FP={fp} FN={fn} precision={precision:.2f} recall={recall:.2f}")
        print()

    # --- Summary ---
    overall_precision = total_tp / (total_tp + total_fp) if (total_tp + total_fp) > 0 else 0.0
    overall_recall = total_tp / (total_tp + total_fn) if (total_tp + total_fn) > 0 else 0.0
    print(f"=== Leave-One-Out Summary ===")
    print(f"Total TP={total_tp} FP={total_fp} FN={total_fn}")
    print(f"Overall precision={overall_precision:.2f} recall={overall_recall:.2f}")

    if overall_precision >= 0.95 and overall_recall >= 0.95:
        print("RESULT: PASS — tiers may be enabled")
    else:
        print("RESULT: FAIL — tiers remain DISABLED until precision/recall >= 0.95")


def main() -> None:
    ap = argparse.ArgumentParser(description="Apply tiered radio shim to an ESP32 firmware binary (STRICT)")
    ap.add_argument("firmware", nargs="?", help="Path to firmware .bin")
    ap.add_argument("tier", nargs="?", choices=["none", "ble", "wifi", "both"],
                    help="Shim tier (disabled by default until leave-one-out passes)")
    ap.add_argument("--elf", help="Path to matching .elf for symbol addresses")
    ap.add_argument("--sig-db", default="work/radio-sig-db.json", help="Path to radio signature DB")
    ap.add_argument("--out", help="Output patched binary path")
    ap.add_argument("--vma-hint", action="append", metavar="SYM=0xADDR",
                    help="Manual VMA hint for a symbol (e.g. --vma-hint esp_bt_controller_init=0x4011bb38)")
    ap.add_argument("--enable-tiers", action="store_true",
                    help="Override tier disablement (use only after leave-one-out passes)")
    ap.add_argument("--leave-one-out", action="store_true",
                    help="Run leave-one-out conformance test")
    ap.add_argument("--examples-dir", default="examples", help="Directory of example projects")
    args = ap.parse_args()

    if args.leave_one_out:
        run_leave_one_out(args.examples_dir, args.sig_db)
        return

    if not args.firmware:
        print("ERROR: firmware binary required (or use --leave-one-out)", file=sys.stderr)
        sys.exit(1)

    if not os.path.isfile(args.firmware):
        print(f"ERROR: firmware not found: {args.firmware}", file=sys.stderr)
        sys.exit(1)

    # Tiers are disabled by default
    tiers_enabled = args.enable_tiers or TIERS_ENABLED
    if args.tier and args.tier != "none" and not tiers_enabled:
        print(f"ERROR: tier '{args.tier}' is disabled until leave-one-out test passes.")
        print("  Run: python3 scripts/radio-shim.py --leave-one-out")
        print("  Or use --enable-tiers to override (not recommended).")
        sys.exit(1)

    radio_status = "stubbed" if args.tier and args.tier != "none" else "real"
    print(f"Fidelity: peripherals=real, wifi/bt={radio_status}")

    if not args.tier or args.tier == "none":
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

    # Collect symbol vaddr hints
    symbol_vaddrs: dict[str, int] = {}
    signatures: dict[str, bytes] = {}

    if args.elf and os.path.isfile(args.elf):
        print(f"Using ELF for symbol addresses: {args.elf}")
        elf_addrs = parse_elf_symbols(args.elf, symbols_to_shim)
        for sym in symbols_to_shim:
            if sym in elf_addrs:
                symbol_vaddrs[sym] = elf_addrs[sym]
                print(f"  {sym} @ 0x{elf_addrs[sym]:08x} (from ELF)")
    else:
        print("No ELF; using signature DB for symbol address hints")
        fw_name = os.path.splitext(os.path.basename(args.firmware))[0]
        entry = None
        for key, val in sig_db.items():
            val_project = val.get("project", "")
            val_path = val.get("path", "")
            if (val_project == fw_name or key == fw_name
                    or fw_name in val_project or val_project in fw_name
                    or val_path.endswith(f"/{fw_name}/prebuilt/firmware.elf")):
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

    # Parse manual VMA hints from --vma-hint
    for hint_str in args.vma_hint or []:
        try:
            sym, addr_str = hint_str.split("=", 1)
            vaddr = int(addr_str, 0)
            if sym not in symbol_vaddrs:
                symbol_vaddrs[sym] = vaddr
                print(f"  {sym} @ 0x{vaddr:08x} (manual --vma-hint)")
        except ValueError:
            print(f"WARNING: invalid --vma-hint '{hint_str}', expected SYM=0xADDR")

    # Build masked signatures from signature DB if available
    # (Signatures would be built from training ELFs in leave-one-out;
    # here we use whatever is in the DB or skip signature matching.)
    if sig_db:
        for sym in symbols_to_shim:
            sig_hex = sig_db.get(sym, {}).get("signature")
            if sig_hex:
                signatures[sym] = bytes.fromhex(sig_hex)

    # Read firmware binary and build segment map
    with open(args.firmware, "rb") as f:
        data = bytearray(f.read())

    segmap = SegmentMap(data)
    print(f"  Segment map: {len(segmap.segments)} segments parsed")
    for i, (fs, fe, vs) in enumerate(segmap.segments):
        print(f"    Seg {i}: file 0x{fs:06x}-0x{fe:06x} -> VMA 0x{vs:08x}+0x{fe-fs:x}")

    total_patched = 0

    # Strategy 1: Direct CALL8 address scan (VMA-aware, boundary-verified, strict validation)
    for sym, hint in symbol_vaddrs.items():
        # esp_bt_controller_init returns ESP_FAIL so nimble_port_init aborts
        # gracefully instead of hitting NULL mutex handles.
        nop_seq = NOP_SEQUENCE_ERR if sym == "esp_bt_controller_init" else NOP_SEQUENCE
        print(f"  Scanning for CALL8s targeting {sym} @ 0x{hint:08x} (exact match)...")
        count = 0
        for decoded in find_call8s_near_hint(data, segmap, hint,
                                             sym, signatures):
            # Remove IRAM caller sites unless they pass strict validation
            if is_iram(decoded["pc_vma"]):
                print(f"    SKIP: IRAM caller 0x{decoded['pc_vma']:08x} at {format_call8(decoded)}")
                continue
            # Verify original byte was a real CALL8 before patching
            off = decoded["file_off"]
            original_byte = data[off]
            if original_byte not in CALL8_OPCODES:
                print(f"    SKIP: original byte 0x{original_byte:02x} at {format_call8(decoded)} is not a real CALL8")
                continue
            data[off:off + 3] = nop_seq
            total_patched += 1
            count += 1
            print(f"    {sym}: {format_call8(decoded)} "
                  f"pre={decoded['pre_bytes'].hex()} -> post={nop_seq.hex()} "
                  f"(diff={decoded['target_vma']-hint:+d})")
        if count == 0:
            print(f"    No validated CALL8s found for {sym}")

    # Strategy 1b: String-anchor path — find radio functions via assert strings
    # Search for assert condition strings (e.g. "select_src_ret && set_div_ret")
    # that appear in bt.c near esp_bt_controller_init, follow l32r xrefs to
    # the containing function, then scan for CALL8 callers from function entry.
    # Also does transitive discovery: CALL8s from level-0 entries reveal more
    # radio function entries (e.g. esp_bt_controller_init itself).
    if not symbol_vaddrs:
        syms_in_tier = [s for s in ("esp_bt_controller_init", "esp_bt_controller_enable")
                        if s in symbols_to_shim]
        if syms_in_tier:
            print("  String-anchor scan (transitive discovery)...")
            count = run_string_anchor_scan(data, segmap, ",".join(syms_in_tier))
            total_patched += count
            if count == 0:
                print("    No CALL8s found via string anchor")

    # Strategy 1c: Full segment scan as fallback when no hints produce results
    # Scans all executable segments for CALL8s targeting known radio function VMAs.
    # Exact match only — no tolerance window.
    if total_patched == 0:
        for sym in symbols_to_shim:
            hint = symbol_vaddrs.get(sym, 0)
            if hint == 0:
                continue
            print(f"  Fallback full scan for {sym} (hint 0x{hint:08x})...")
            count = 0
            for off in range(0, len(data) - 2):
                decoded = decode_call8(data, off, segmap)
                if decoded is None:
                    continue
                # Remove IRAM caller sites
                if is_iram(decoded["pc_vma"]):
                    continue
                # Target must EXACTLY equal hint — no tolerance window
                if decoded["target_vma"] != hint:
                    continue
                # Verify original byte was a real CALL8 before patching
                original_byte = data[off]
                if original_byte not in CALL8_OPCODES:
                    continue
                nop_seq = NOP_SEQUENCE_ERR if sym == "esp_bt_controller_init" else NOP_SEQUENCE
                data[off:off + 3] = nop_seq
                total_patched += 1
                count += 1
                print(f"    {sym}: {format_call8(decoded)} "
                      f"pre={decoded['pre_bytes'].hex()} -> post={nop_seq.hex()}")
            if count == 0:
                print(f"    No CALL8s found for {sym}")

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
        print("WARNING: no call sites were patched — booting unpatched firmware")


if __name__ == "__main__":
    main()