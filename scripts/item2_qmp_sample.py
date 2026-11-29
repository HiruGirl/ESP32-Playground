#!/usr/bin/env python3
"""
Item 2: QMP-based PC sampling on Marauder (unpatched).
Method: QMP stop -> gdb read regs -> QMP cont -> sleep -> repeat.
NO gdb attached during timing runs.
Usage: python3 scripts/item2_qmp_sample.py <duration_s> <icount> <hspi>
  duration_s: how long to run QEMU (wall seconds)
  icount:     "5" or "none" for -icount value
  hspi:       "on" or "off" for sd-spi-hspi
"""

import socket, struct, sys, time, binascii, json, os, subprocess
from pathlib import Path
from collections import Counter

QEMU_BIN = "/home/user/ESP32-Playground/work/qemu-build/xtensa/qemu-system-xtensa"
FW_BIN = "/home/user/ESP32-Playground/work/firmware/marauder-4mb.bin"
SD_IMG = "/home/user/ESP32-Playground/work/marauder-fat.img"
QMP_SOCK = "/tmp/item2-qmp.sock"
GDB_PORT = 12504
SAMPLES = 50
INTERVAL_S = 0.2

REG_PC = 0
REG_A1 = 38
REG_PS = 1
REG_EXCCAUSE = 27
REG_EXCVADDR = 28
REG_WINDOWBASE = 69
REG_WINDOWSTART = 70
REG_EPC1 = 116


def cksum(payload):
    return format(sum(payload) & 0xff, '02x')


def send_recv(s, payload):
    pkt = b'$' + payload + b'#' + cksum(payload).encode()
    s.sendall(pkt)
    s.settimeout(5)
    ack = s.recv(1)
    if ack != b'+':
        return None, f'No ACK: {ack}'
    buf = b''
    while b'#' not in buf:
        nd = s.recv(4096)
        if not nd:
            return None, 'Connection closed'
        buf += nd
    s.sendall(b'+')
    parts = buf.split(b'#', 1)[0].split(b'$', 1)
    data = parts[-1] if len(parts) > 1 else parts[0]
    return data, None


def parse_regs(regs_hex):
    if regs_hex is None or regs_hex == b'E01':
        return None
    try:
        regs = binascii.unhexlify(regs_hex)
    except:
        return None
    num_regs = len(regs) // 4
    values = struct.unpack('<%dI' % num_regs, regs)
    return values


def qmp_cmd(sock_path, cmd, timeout=5):
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(sock_path)
        try:
            s.recv(4096)
        except socket.timeout:
            pass
        s.sendall(b'{"execute": "qmp_capabilities"}\n')
        try:
            s.recv(4096)
        except socket.timeout:
            pass
        s.sendall((json.dumps({"execute": cmd}) + "\n").encode())
        try:
            resp = s.recv(65536).decode()
        except socket.timeout:
            resp = ""
        s.close()
        return resp
    except Exception as e:
        return f"ERROR: {e}"


def main(duration_s, icount_val, hspi_val):
    try:
        os.unlink(QMP_SOCK)
    except FileNotFoundError:
        pass

    hspi_opt = "on" if hspi_val == "on" else "off"
    icount_args = []
    if icount_val != "none":
        icount_args = ["-icount", icount_val]

    qemu_cmd = [
        QEMU_BIN, "-machine", f"esp32,sd-spi=on,sd-spi-hspi={hspi_opt}",
        "-display", "none",
        "-serial", f"file:/tmp/item2-uart-{duration_s}s-icount{icount_val}-hspi{hspi_opt}.log",
        "-drive", f"file={FW_BIN},if=mtd,format=raw",
        "-drive", f"file={SD_IMG},if=sd,format=raw",
        "-drive", "file=/home/user/ESP32-Playground/work/efuse-zeros.bin,if=none,format=raw,id=efuse",
        "-global", "driver=nvram.esp32.efuse,property=drive,value=efuse",
    ] + icount_args + [
        "-gdb", f"tcp:127.0.0.1:{GDB_PORT},server,nowait",
        "-qmp", f"unix:{QMP_SOCK},server,nowait",
    ]

    print(f"=== Item 2: Marauder QMP Sampling ({duration_s}s) ===")
    print(f"QEMU: {QEMU_BIN}")
    print(f"Firmware: {FW_BIN}")
    print(f"SD image: {SD_IMG}")
    print(f"Duration: {duration_s}s, icount={icount_val}, hspi={hspi_opt}")
    print(f"Samples: {SAMPLES} at {INTERVAL_S}s intervals")
    print()

    qemu_proc = subprocess.Popen(qemu_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    time.sleep(5)

    print("--- QMP query-status (before sampling) ---")
    resp = qmp_cmd(QMP_SOCK, "query-status")
    print(f"  {resp.strip()[:200]}")

    print("\n--- QMP query-cpus-fast ---")
    resp = qmp_cmd(QMP_SOCK, "query-cpus-fast")
    print(f"  {resp.strip()[:500]}")

    try:
        s = socket.create_connection(('127.0.0.1', GDB_PORT), timeout=10)
    except Exception as e:
        print(f"  ERROR: cannot connect to gdbserver: {e}")
        qemu_proc.terminate()
        return 1

    send_recv(s, b'qSupported')

    cpu0_pcs = []
    cpu1_pcs = []
    sample_count = 0
    end_time = time.time() + duration_s

    while time.time() < end_time and sample_count < SAMPLES:
        qmp_cmd(QMP_SOCK, "stop")
        time.sleep(0.05)

        send_recv(s, b'Hg1')
        data, err = send_recv(s, b'g')
        regs = parse_regs(data) if data else None
        if regs and len(regs) > REG_WINDOWBASE:
            pc = regs[REG_PC]
            a1 = regs[REG_A1]
            windowbase = regs[REG_WINDOWBASE]
            ar_index = (windowbase * 4 + 1) % 64
            exccause = regs[REG_EXCCAUSE] if len(regs) > REG_EXCCAUSE else 0
            ps = regs[REG_PS] if len(regs) > REG_PS else 0
            cpu0_pcs.append(pc)
            exccause_name = {0: "None", 3: "LoadStoreError", 4: "Level1Interrupt"}.get(exccause, f"Unknown({exccause})")
            print(f"  Sample {sample_count+1:2d} CPU0: PC=0x{pc:08x} A1=0x{a1:08x} "
                  f"EXCCAUSE={exccause_name} PS=0x{ps:08x} WINDOWBASE={windowbase} AR_idx={ar_index}")

        send_recv(s, b'Hg2')
        data, err = send_recv(s, b'g')
        regs = parse_regs(data) if data else None
        if regs and len(regs) > REG_WINDOWBASE:
            pc = regs[REG_PC]
            a1 = regs[REG_A1]
            windowbase = regs[REG_WINDOWBASE]
            ar_index = (windowbase * 4 + 1) % 64
            exccause = regs[REG_EXCCAUSE] if len(regs) > REG_EXCCAUSE else 0
            ps = regs[REG_PS] if len(regs) > REG_PS else 0
            cpu1_pcs.append(pc)
            exccause_name = {0: "None", 3: "LoadStoreError", 4: "Level1Interrupt"}.get(exccause, f"Unknown({exccause})")
            print(f"  Sample {sample_count+1:2d} CPU1: PC=0x{pc:08x} A1=0x{a1:08x} "
                  f"EXCCAUSE={exccause_name} PS=0x{ps:08x} WINDOWBASE={windowbase} AR_idx={ar_index}")

        qmp_cmd(QMP_SOCK, "cont")
        sample_count += 1
        time.sleep(INTERVAL_S)

    s.close()

    print("\n--- QMP query-status (after sampling) ---")
    resp = qmp_cmd(QMP_SOCK, "query-status")
    print(f"  {resp.strip()[:200]}")

    qemu_proc.terminate()
    try:
        qemu_proc.wait(timeout=5)
    except:
        qemu_proc.kill()

    print("\n=== CPU0 PC Histogram ===")
    c0 = Counter(cpu0_pcs)
    for pc, count in c0.most_common(5):
        print(f"  0x{pc:08x}: {count}/{sample_count}")
    print(f"  Unique PCs: {len(c0)}")

    print("\n=== CPU1 PC Histogram ===")
    c1 = Counter(cpu1_pcs)
    for pc, count in c1.most_common(5):
        print(f"  0x{pc:08x}: {count}/{sample_count}")
    print(f"  Unique PCs: {len(c1)}")

    results = {
        "duration_s": duration_s,
        "icount": icount_val,
        "hspi": hspi_opt,
        "cpu0_pcs": [f"0x{p:08x}" for p in cpu0_pcs],
        "cpu1_pcs": [f"0x{p:08x}" for p in cpu1_pcs],
        "samples": sample_count,
        "interval_s": INTERVAL_S,
    }
    out_path = f"/tmp/item2-samples-{duration_s}s-icount{icount_val}-hspi{hspi_opt}.json"
    Path(out_path).write_text(json.dumps(results, indent=2))
    print(f"\nSaved results to {out_path}")


if __name__ == '__main__':
    duration_s = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    icount_val = sys.argv[2] if len(sys.argv) > 2 else "5"
    hspi_val = sys.argv[3] if len(sys.argv) > 3 else "off"
    sys.exit(main(duration_s, icount_val, hspi_val))
