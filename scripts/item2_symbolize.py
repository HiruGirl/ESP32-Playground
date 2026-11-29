#!/usr/bin/env python3
"""
Symbolize Marauder PCs by finding which function entry they fall within.
Scans the firmware binary for ENTRY (0x36) markers and maps PCs to functions.
"""

import struct, sys
from pathlib import Path

FW_BIN = "/home/user/ESP32-Playground/work/firmware/marauder-4mb.bin"
IMAGE_OFFSET = 0x10000

def load_segments(path):
    data = Path(path).read_bytes()
    hdr = data[IMAGE_OFFSET:IMAGE_OFFSET + 24]
    if hdr[0] != 0xE9:
        print(f"ERROR: not a valid ESP32 image at offset 0x{IMAGE_OFFSET:x}")
        sys.exit(1)
    seg_count = hdr[1]
    segments = []
    pos = IMAGE_OFFSET + 24
    for i in range(seg_count):
        vma = struct.unpack("<I", data[pos:pos + 4])[0]
        size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        file_start = pos + 8
        file_end = file_start + size
        segments.append((file_start, file_end, vma, size))
        pos = file_end
    return data, segments

def vma_to_file_off(data, segments, vma):
    for fs, fe, vs, size in segments:
        if vs <= vma < vs + size:
            return fs + (vma - vs)
    return None

def file_off_to_vma(segments, fo):
    for fs, fe, vs, size in segments:
        if fs <= fo < fe:
            return vs + (fo - fs)
    return None

def find_entries(data, segments):
    """Find all ENTRY (0x36) markers in code segments."""
    entries = []
    for fs, fe, vs, size in segments:
        fo = fs
        while fo < fe - 1:
            if data[fo] == 0x36:
                vma = file_off_to_vma(segments, fo)
                entries.append(vma)
            fo += 1
    return sorted(entries)

def find_function(pc, entries):
    """Find the function entry that contains this PC."""
    func = None
    for entry in entries:
        if entry <= pc:
            if func is None or entry > func:
                func = entry
    return func

def disassemble_range(data, segments, start_vma, end_vma):
    """Simple disassembly: show l32r and call8 instructions."""
    results = []
    vma = start_vma
    while vma < end_vma:
        fo = vma_to_file_off(data, segments, vma)
        if fo is None or fo + 4 > len(data):
            break
        b0 = data[fo]
        if 0xE0 <= b0 <= 0xEF:
            instr = (data[fo+2] << 16) | (data[fo+1] << 8) | b0
            imm16_raw = (instr >> 6) & 0xFFFF
            if imm16_raw & 0x8000:
                imm16 = imm16_raw - 0x10000
            else:
                imm16 = imm16_raw
            pc_aligned = (vma + 3) & ~3
            lit_addr = (pc_aligned + (imm16 << 2)) & 0xFFFFFFFF
            results.append(f"  0x{vma:08x}: l32r a{b0 & 0xF}, imm={imm16} -> lit=0x{lit_addr:08x}")
            vma += 3
        elif b0 in (0x25, 0x65, 0xa5, 0xe5):
            instr = (data[fo+2] << 16) | (data[fo+1] << 8) | b0
            offset18_raw = instr >> 6
            if offset18_raw & 0x20000:
                offset18 = offset18_raw - 0x40000
            else:
                offset18 = offset18_raw
            target = ((vma & ~3) + 4 + (offset18 << 2)) & 0xFFFFFFFF
            results.append(f"  0x{vma:08x}: call8 0x{target:08x}")
            vma += 3
        elif b0 == 0x36:
            results.append(f"  0x{vma:08x}: entry")
            vma += 1
        else:
            vma += 4
    return results

def main():
    data, segments = load_segments(FW_BIN)
    entries = find_entries(data, segments)
    
    # PCs to symbolize
    pcs_to_check = [
        0x40082c7f, 0x40082bc5, 0x40082bfa, 0x4008464c, 0x40009a67,
        0x40008547, 0x4000c053, 0x4000c050, 0x4000c056, 0x4000854a,
        0x401f64e2, 0x4007970c, 0x40098690, 0x40080340, 0x400997b6,
        0x40083750, 0x40098502, 0x40080080, 0x4000c050,
        0x4009852c, 0x4000bff0, 0x40082c25,
    ]
    
    print("=== PC Symbolization ===\n")
    for pc in sorted(set(pcs_to_check)):
        func = find_function(pc, entries)
        offset = pc - func if func else 0
        print(f"PC 0x{pc:08x} -> function entry 0x{func:08x} (+0x{offset:x})")
    
    # Disassemble around the most important PCs
    print("\n=== Disassembly around key PCs ===\n")
    key_pcs = [0x40082c7f, 0x40008547, 0x401f64e2, 0x40083750]
    for pc in key_pcs:
        func = find_function(pc, entries)
        print(f"\n--- Function containing 0x{pc:08x} (entry 0x{func:08x}) ---")
        # Show from entry to entry+0x100 or next entry
        next_func = None
        for e in entries:
            if e > func:
                next_func = e
                break
        end = next_func if next_func else func + 0x100
        for line in disassemble_range(data, segments, func, min(end, func + 0x80)):
            print(line)

if __name__ == '__main__':
    main()
