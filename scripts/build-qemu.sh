#!/usr/bin/env bash
# scripts/build-qemu.sh — Build QEMU for ESP32 Playground
#
# Builds qemu-system-xtensa (and optionally qemu-system-riscv32)
# out-of-tree with all workarounds needed for this sandbox environment.
#
# Usage:
#   ./scripts/build-qemu.sh [xtensa|riscv32|all]
#
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
QEMU_SRC="$ROOT/work/espressif-qemu"
BUILD_ROOT="$ROOT/work/qemu-build"

ARCH="${1:-all}"

# Configure flags common to all targets
COMMON_FLAGS=(
  --enable-debug
  --disable-gtk
  --disable-sdl
  --disable-vnc
  --disable-curses
  --disable-spice
  --disable-libdw
  --disable-blkio
  --disable-werror
  --disable-u2f
  --disable-canokey
  --disable-libkeyutils
  --disable-slirp
  --disable-alsa
  --disable-rutabaga-gfx
  --disable-oss
  --disable-pa
  --disable-pipewire
  --disable-jack
  --disable-dsound
  --disable-coreaudio
  --disable-sndio
  --disable-libpmem
)

build_target() {
  local target="$1"
  local build_dir="$BUILD_ROOT/$target"

  echo "=== Building qemu-system-$target ==="
  echo "  Source: $QEMU_SRC"
  echo "  Build dir: $build_dir (out-of-tree)"

  mkdir -p "$build_dir"
  cd "$build_dir"

  if [[ "$target" == "xtensa" ]]; then
    "$QEMU_SRC/configure" --target-list=xtensa-softmmu "${COMMON_FLAGS[@]}"
  elif [[ "$target" == "riscv32" ]]; then
    "$QEMU_SRC/configure" --target-list=riscv32-softmmu "${COMMON_FLAGS[@]}"
  fi

  ninja -j4 "qemu-system-$target"
  echo "=== qemu-system-$target built at $build_dir/qemu-system-$target ==="
}

if [[ "$ARCH" == "xtensa" || "$ARCH" == "all" ]]; then
  build_target xtensa
fi

if [[ "$ARCH" == "riscv32" || "$ARCH" == "all" ]]; then
  build_target riscv32
fi
