#!/usr/bin/env python3
"""Minimal GDB remote serial protocol client for Xtensa/QEMU.

Usage:
    python3 gdb_client.py <host> <port> <command> [args]

Commands:
    regs          Read all general registers
    reg <n>       Read register number n
    mem <addr> <len>  Read memory at addr (hex), length bytes
    bp <addr> <len>   Set breakpoint (type 0=software)
    cont          Continue execution
    stop          Stop (send Ctrl-C equivalent)
    step          Single step
"""

import socket
import struct
import sys
import time


class GdbClient:
    def __init__(self, host, port):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.connect((host, port))
        self.sock.settimeout(10)
        self.buf = b""
        self.seq = 0

    def _send(self, data: bytes):
        """Send a GDB packet."""
        checksum = sum(data) & 0xFF
        packet = b"$" + data + b"#%02x" % checksum
        self.sock.sendall(packet)
        # Read ack
        ack = self.sock.recv(1)
        if ack != b"+":
            raise RuntimeError(f"NACK for packet: {data}")

    def _recv_packet(self) -> bytes:
        """Receive a GDB packet."""
        # Wait for $
        while True:
            ch = self.sock.recv(1)
            if ch == b"$":
                break
        # Read data until #
        data = b""
        while True:
            ch = self.sock.recv(1)
            if ch == b"#":
                break
            data += ch
        # Read checksum
        self.sock.recv(2)
        # Send ack
        self.sock.sendall(b"+")
        return data

    def command(self, data: bytes) -> bytes:
        """Send a command and receive response."""
        self._send(data)
        response = self._recv_packet()
        return response

    def regs(self) -> bytes:
        return self.command(b"g")

    def reg(self, n: int) -> bytes:
        return self.command(f"p{n:x}".encode())

    def mem(self, addr: int, length: int) -> bytes:
        return self.command(f"m{addr:x},{length:x}".encode())

    def bp(self, addr: int, length: int = 1) -> bytes:
        """Set software breakpoint."""
        return self.command(f"z0,{addr:x},{length:x}".encode())

    def cont(self) -> bytes:
        return self.command(b"c")

    def step(self) -> bytes:
        return self.command(b"s")

    def parse_regs(self, data: bytes) -> dict:
        """Parse 'g' response - hex register values."""
        try:
            raw = bytes.fromhex(data.decode())
        except ValueError:
            return {"raw": data.decode()}
        # Xtensa register order (from QEMU target_xtensa.c):
        # a0-a15, pc, ps, sar, beg, end, count, etc.
        regs = {}
        for i in range(16):
            regs[f"a{i}"] = struct.unpack_from("<I", raw, i * 4)[0]
        off = 16 * 4
        regs["pc"] = struct.unpack_from("<I", raw, off)[0]
        regs["ps"] = struct.unpack_from("<I", raw, off + 4)[0]
        return regs


def main():
    if len(sys.argv) < 4:
        print(__doc__)
        sys.exit(1)

    host = sys.argv[1]
    port = int(sys.argv[2])
    cmd = sys.argv[3]

    client = GdbClient(host, port)

    if cmd == "regs":
        data = client.regs()
        r = client.parse_regs(data)
        for k in sorted(r.keys()):
            print(f"  {k:4s} = 0x{r[k]:08x}")

    elif cmd == "reg":
        n = int(sys.argv[4], 0)
        data = client.reg(n)
        val = int(data.decode(), 16)
        print(f"  a{n} = 0x{val:08x}")

    elif cmd == "mem":
        addr = int(sys.argv[4], 0)
        length = int(sys.argv[5], 0)
        data = client.mem(addr, length)
        raw = bytes.fromhex(data.decode())
        for i in range(0, len(raw), 16):
            chunk = raw[i:i + 16]
            hex_str = " ".join(f"{b:02x}" for b in chunk)
            asc_str = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
            print(f"  0x{addr+i:08x}: {hex_str:<48s} {asc_str}")

    elif cmd == "bp":
        addr = int(sys.argv[4], 0)
        length = int(sys.argv[5], 0) if len(sys.argv) > 5 else 1
        resp = client.bp(addr, length)
        print(f"  Breakpoint at 0x{addr:x}: {resp.decode()}")

    elif cmd == "cont":
        resp = client.cont()
        print(f"  Continue: {resp.decode()}")

    elif cmd == "stop":
        # Send break (Ctrl-C)
        client.sock.sendall(b"\x03")
        time.sleep(0.5)
        data = client.regs()
        r = client.parse_regs(data)
        for k in sorted(r.keys()):
            print(f"  {k:4s} = 0x{r[k]:08x}")

    elif cmd == "step":
        resp = client.step()
        print(f"  Step: {resp.decode()}")


if __name__ == "__main__":
    main()