#!/usr/bin/env bash
#
# build-qemu.sh — Build QEMU for ESP32 (xtensa-softmmu)
#
# This script builds QEMU from the espressif-qemu submodule with the
# ESP32 Playground patches applied. It disables all unnecessary UI/audio/
# vhost backends to produce a minimal, working qemu-system-xtensa binary.
#
# NOTE: Marked UNTESTED — could not verify in sandbox without Docker.
#
# Usage: ./scripts/build-qemu.sh [espressif-qemu-dir]
#
# Environment:
#   QEMU_DIR        Path to espressif-qemu source (default: work/espressif-qemu)
#   BUILD_DIR       Build directory (default: <QEMU_DIR>/build)
#   JOBS            Parallel make jobs (default: nproc)
#
set -euo pipefail

QEMU_DIR="${QEMU_DIR:-work/espressif-qemu}"
BUILD_DIR="${BUILD_DIR:-$QEMU_DIR/build}"
JOBS="${JOBS:-$(nproc)}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

echo "=== QEMU Build for ESP32 ==="
echo "QEMU source: $QEMU_DIR"
echo "Build dir:   $BUILD_DIR"
echo "Jobs:        $JOBS"
echo

# Verify QEMU source exists
if [[ ! -f "$QEMU_DIR/configure" ]]; then
    echo "ERROR: QEMU source not found at $QEMU_DIR"
    echo "  Expected to find configure script."
    echo "  Clone espressif-qemu: git clone https://github.com/espressif/qemu.git $QEMU_DIR"
    exit 1
fi

# Check for required build tools
for tool in meson ninja gcc make flex bison git; do
    if ! command -v "$tool" &>/dev/null; then
        echo "ERROR: Required tool '$tool' not found in PATH"
        exit 1
    fi
done

# Check for libfdt headers (needed for device tree support)
if [[ ! -f /usr/include/libfdt.h ]] && [[ ! -f /usr/local/include/libfdt.h ]]; then
    echo "WARNING: libfdt.h not found in system include paths."
    echo "  The build script will compile libfdt from the bundled dtc subproject."
    echo "  If that fails, install libfdt-dev: apt-get install libfdt-dev"
fi

echo "Configuring QEMU (disabling audio/GUI/vhost backends)..."
cd "$QEMU_DIR"
./configure \
    --audio-drv-list='' \
    --disable-gtk \
    --disable-sdl \
    --disable-capstone \
    --disable-seccomp \
    --disable-spice \
    --disable-vnc \
    --disable-vde \
    --disable-virglrenderer \
    --disable-libdw \
    --disable-blkio \
    --disable-libpmem \
    --disable-xkbcommon \
    --disable-vhost-user \
    --disable-vhost-kernel \
    --disable-vhost-net \
    --disable-vhost-crypto \
    --disable-vduse-blk-export \
    --disable-libvduse \
    --target-list=xtensa-softmmu

echo
echo "Building QEMU with $JOBS jobs..."
cd "$BUILD_DIR"
ninja -j "$JOBS" qemu-system-xtensa

echo
echo "=== QEMU Build Complete ==="
echo "Binary: $BUILD_DIR/qemu-system-xtensa"
echo "Version:"
"$BUILD_DIR/qemu-system-xtensa" --version 2>&1 | head -1
echo
echo "Git hash: $(cd "$QEMU_DIR" && git rev-parse --short HEAD 2>/dev/null || echo unknown)"
echo "Mtime:    $(stat -c %y "$BUILD_DIR/qemu-system-xtensa" 2>/dev/null || echo unknown)"
