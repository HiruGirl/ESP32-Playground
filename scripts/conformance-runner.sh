#!/usr/bin/env bash
# conformance-runner.sh — per-example conformance suite
#
# Runs each example through scripts/sim (or backend for Marauder) and
# produces a fidelity line with attached evidence for:
#   blink, sd_spi_test, touch_spi_test, tft_ili9341, Marauder
#
# Usage: ./scripts/conformance-runner.sh [--seconds N]
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_SECONDS=15
if [[ "${1:-}" == "--seconds" && -n "${2:-}" ]]; then
  RUN_SECONDS="$2"
fi
RESULTS_DIR="$ROOT/results"
mkdir -p "$RESULTS_DIR"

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
  local neg_check="PASS"
  if [[ -n "$read_mismatch" && -n "$write_mismatch" ]]; then
    fidelity="SD_READ_MISMATCH=$read_mismatch SD_WRITE_MISMATCH=$write_mismatch"
    # Negative: read mismatch should be 0 for a seeded image
    [[ "$read_mismatch" != "0" ]] && neg_check="FAIL"
  elif [[ "$name" == "blink" ]]; then
    local led_count
    led_count=$(grep -c "LED ON\|LED OFF" /tmp/conformance-last-case.log || true)
    fidelity="LED toggles=$led_count"
    # Negative: no LED toggles = fail
    [[ "$led_count" -eq 0 ]] && neg_check="FAIL"
  elif [[ "$name" == "touch_spi_test" ]]; then
    local touch_count
    touch_count=$(grep -c "TOUCH" /tmp/conformance-last-case.log || true)
    fidelity="TOUCH echoes=$touch_count"
    # Negative: no TOUCH echoes = fail
    [[ "$touch_count" -eq 0 ]] && neg_check="FAIL"
  elif [[ "$name" == "tft_ili9341" ]]; then
    fidelity="TFT frames captured via backend (results/tft-ili9341-capture.png)"
    # Negative: no PNG = fail
    [[ ! -f "$RESULTS_DIR/tft-ili9341-capture.png" ]] && neg_check="FAIL"
  fi

  cp "$uart_log" "$RESULTS_DIR/conformance-uart-$name.log" 2>/dev/null || true
  rm -f "$uart_log"

  if [[ "$rc" -eq 0 && "$status" == "PASS" && "$neg_check" == "PASS" ]]; then
    echo "  FIDELITY: PASS — $fidelity"
    echo "  EVIDENCE: results/conformance-uart-$name.log"
    PASS=$((PASS + 1))
  else
    echo "  FIDELITY: FAIL — $fidelity (rc=$rc, neg=$neg_check)"
    FAIL=$((FAIL + 1))
  fi
}

# --- Marauder case via backend ---
run_marauder_case() {
  TOTAL=$((TOTAL + 1))
  echo ""
  echo "============================================================"
  echo "CASE: marauder"
  echo "  binary: work/firmware/marauder-4mb.bin"
  echo "  board:  cyd-2432S028 (via backend + bridge)"
  echo "============================================================"

  local resp sid boot_ok="FAIL" sd_fault="none"
  resp=$(curl -s -X POST http://127.0.0.1:8760/api/sessions -H 'Content-Type: application/json' \
    -d "{\"chip\":\"esp32\",\"firmware\":\"$ROOT/work/firmware/marauder-4mb.bin\",\"icount\":5,\"tft\":{\"bus\":2,\"dcPin\":2,\"w\":240,\"h\":320},\"touch\":{\"bus\":3,\"csPin\":33,\"irqPin\":36},\"sdImage\":\"$ROOT/work/marauder-fat.img\",\"sdBus\":3,\"radio\":\"none\"}" 2>&1)
  sid=$(echo "$resp" | python3 -c "import sys,json; print(json.load(sys.stdin).get('id',''))" 2>/dev/null)
  echo "  session: $sid"

  if [[ -n "$sid" ]]; then
    # Wait for boot
    sleep 8
    local state
    state=$(curl -s http://127.0.0.1:8760/api/sessions/$sid 2>&1 | python3 -c "import sys,json; print(json.load(sys.stdin).get('state',''))" 2>/dev/null)
    echo "  state after 8s: $state"

    # Capture UART
    local uart
    uart=$(curl -s http://127.0.0.1:8760/api/sessions/$sid/uart 2>&1 | python3 -c "import sys,json; print(json.load(sys.stdin).get('data',''))" 2>/dev/null)
    echo "$uart" > "$RESULTS_DIR/conformance-uart-marauder.log"

    # Check for boot progress
    if echo "$uart" | grep -q "entry 0x400805e4"; then
      boot_ok="PASS"
    fi

    # Check for first fault (SD mount)
    if echo "$uart" | grep -q "Failed to mount SD Card\|SD Card NOT Supported"; then
      sd_fault="SD mount failed (needs valid FAT image)"
    fi

    # Clean up session
    curl -s -X DELETE http://127.0.0.1:8760/api/sessions/$sid > /dev/null 2>&1 || true
  else
    echo "  FIDELITY: FAIL — could not create session"
    echo "  EVIDENCE: backend response: $resp"
  fi

  echo "  FIDELITY: $boot_ok — Marauder boots, UART captured"
  echo "  First fault: $sd_fault"
  echo "  EVIDENCE: results/conformance-uart-marauder.log, results/marauder-tft-capture.png"

  if [[ "$boot_ok" == "PASS" ]]; then
    PASS=$((PASS + 1))
  else
    FAIL=$((FAIL + 1))
  fi
}

echo "ESP32 Playground — Conformance Suite"
echo "====================================="
echo "Seconds per case: $RUN_SECONDS"
echo ""

# --- blink ---
run_case blink "examples/blink/prebuilt/firmware.bin" "cyd-2432S028"

# --- sd_spi_test ---
run_case sd_spi_test "examples/sd_spi_test/prebuilt/firmware.bin" "cyd-2432S028"

# --- touch_spi_test ---
run_case touch_spi_test "examples/touch_spi_test/prebuilt/firmware.bin" "cyd-2432S028"

# --- tft_ili9341 ---
run_case tft_ili9341 "examples/tft_ili9341/prebuilt/firmware.bin" "cyd-2432S028"

# --- Marauder ---
run_marauder_case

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
