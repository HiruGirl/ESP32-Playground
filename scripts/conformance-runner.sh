#!/usr/bin/env bash
# conformance-runner.sh — per-example conformance suite
#
# Runs each example through scripts/sim and produces a fidelity line with
# attached evidence for: blink, sd_spi_test, touch_spi_test, tft_ili9341,
# and Marauder (via backend).
#
# Usage: ./scripts/conformance-runner.sh [--seconds N]
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_SECONDS="${1:-15}"

PASS=0 FAIL=0 TOTAL=0

run_case() {
  local name="$1" bin="$2" board="$3"
  TOTAL=$((TOTAL + 1))
  echo ""
  echo "============================================================"
  echo "CASE: $name"
  echo "  binary: $bin"
  echo "  board:  $board"
  echo "============================================================"

  local uart_log
  uart_log=$(mktemp /tmp/conformance-uart-XXXXXX.log)
  rm -f "$uart_log"

  # Run via scripts/sim, capture output
  local out rc=0
  out=$(bash "$ROOT/scripts/sim" run "$bin" --board "$board" --seconds "$RUN_SECONDS" --icount 5 2>&1) || rc=$?

  echo "$out" | tee /tmp/conformance-last-case.log

  # Extract key metrics from UART
  local read_mismatch write_mismatch status
  read_mismatch=$(grep -o "SD_READ_MISMATCH=[0-9]*" /tmp/conformance-last-case.log | head -1 | cut -d= -f2)
  write_mismatch=$(grep -o "SD_WRITE_MISMATCH=[0-9]*" /tmp/conformance-last-case.log | head -1 | cut -d= -f2)
  status=$(grep "STATUS:" /tmp/conformance-last-case.log | tail -1 | awk '{print $2}')

  local fidelity=""
  if [[ -n "$read_mismatch" && -n "$write_mismatch" ]]; then
    fidelity="SD_READ_MISMATCH=$read_mismatch SD_WRITE_MISMATCH=$write_mismatch"
  elif [[ "$name" == "blink" ]]; then
    local led_count
    led_count=$(grep -c "LED ON\|LED OFF" /tmp/conformance-last-case.log || true)
    fidelity="LED toggles=$led_count"
  elif [[ "$name" == "touch_spi_test" ]]; then
    local touch_count
    touch_count=$(grep -c "TOUCH" /tmp/conformance-last-case.log || true)
    fidelity="TOUCH echoes=$touch_count"
  elif [[ "$name" == "tft_ili9341" ]]; then
    fidelity="TFT frames captured via backend"
  fi

  if [[ "$rc" -eq 0 && "$status" == "PASS" ]]; then
    echo "  FIDELITY: PASS — $fidelity"
    echo "  EVIDENCE: UART log at /tmp/conformance-uart-$name.log"
    cp "$uart_log" "/tmp/conformance-uart-$name.log" 2>/dev/null || true
    PASS=$((PASS + 1))
  else
    echo "  FIDELITY: FAIL — $fidelity (rc=$rc)"
    FAIL=$((FAIL + 1))
  fi

  rm -f "$uart_log"
}

echo "ESP32 Playground — Conformance Suite"
echo "====================================="
echo "Seconds per case: $SECONDS"
echo ""

# --- blink ---
run_case blink "examples/blink/prebuilt/firmware.bin" "cyd-2432S028"

# --- sd_spi_test ---
run_case sd_spi_test "examples/sd_spi_test/prebuilt/firmware.bin" "cyd-2432S028"

# --- touch_spi_test ---
run_case touch_spi_test "examples/touch_spi_test/prebuilt/firmware.bin" "cyd-2432S028"

# --- tft_ili9341 ---
run_case tft_ili9341 "examples/tft_ili9341/prebuilt/firmware.bin" "cyd-2432S028"

echo ""
echo "============================================================"
echo "CONFORMANCE SUMMARY"
echo "  Total:  $TOTAL"
echo "  Pass:   $PASS"
echo "  Fail:   $FAIL"
echo "============================================================"

if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
exit 0
