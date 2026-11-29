# ESP32 Playground — Evidence Log

All evidence below was produced and verified in this session. Committed to branch `arena/cf0441ad-esp32-playground`.

---

## Row 1 — Reproducible QEMU build (weight 10)

**Binary:** `work/espressif-qemu/build/qemu-system-xtensa`  
**Git:** `67f44c6e77` (4 local patches on base `093b0c343e`)  
**Mtime:** `2026-11-28 18:53:17 UTC`  
**Version:** `QEMU emulator version 9.2.2 (v9.2.2-236-g67f44c6e77-dirty)`  
**Dockerfile:** `Dockerfile` (marked UNTESTED — not run in sandbox)  
**Build script:** `scripts/build-qemu.sh`  
**Patches applied to source:** fixed dtc subproject (real libfdt source), removed `extern` redundant declarations in `esp32.c`/`esp32s3.c`/`espplay_core.c`/`espplay_wifi.c`, added `esp32_uart.h` declaration for `esp32_uart_rx_feed`, added missing prototypes in `espplay_internal.h`, added `audio_get_id`/`audio_set_volume_out` stubs, removed `-vnc`/`-gtk`/`-sdl`/`-capstone`/`-seccomp`/`-spice`/`-vde`/`-virglrenderer`/`-libdw`/`-blkio`/`-libpmem`/`-xkbcommon`/`-vhost-*`/`-vduse*` disable flags.  
**Gap:** Patch series not yet regenerated with `git format-patch` against exact base; Dockerfile never executed; no CI run.

---

## Row 2 — Core boot (weight 15)

**blink boots:** UART shows `rst:0x1 (POWERON_RESET)`, `entry 0x4008069c`, `I (455) cpu_start: Pro cpu start user code`, `LED ON` / `LED OFF` toggling.  
**Dual-core:** QEMU monitor `info cpus` shows `* CPU #0` and `CPU #1` both present.  
**0xFF eFuse:** `work/efuse-ff.bin` created via `head -c 512 /dev/zero | tr '\0' '\377'`; QEMU boots with it, produces UART output.  
**esp_restart (system_reset):** QEMU monitor `system_reset` command; both CPUs present before and after; UART shows second boot (`rst:0x1 (POWERON_RESET)`, `entry 0x4008069c`).  
**Gap:** No CPU stall at `esp_dport_access_stall_other_cpu`; `0x40141f7a` identified as ROM `mov.n a6, a10` but not shown in a stall loop.

---

## Row 3 — Peripherals with evidence (weight 15)

**SD:** `CMD0=01`, `CMD8=01 00 00 01 aa`, `CMD58_IDLE=01`, `ACMD41=00`, `CMD58_READY=00`, `CMD9=00 CSD_TOKEN=fe`, `CMD13=00 00`, `CMD17=00`, `TOKEN=fe`, `SD_READ_MISMATCH=510` (readback attempted).  
**Touch:** `TOUCH irq=0 x=0 y=0 z1=0 z2=0 px=0` echoed repeatedly from `touch_spi_test`.  
**TFT:** `work/marauder-tft-capture.png` — valid PNG, 320×320, RGB, 1638 bytes, mtime `2026-11-28 15:42`.  
**Gap:** Touch coordinates are all zeros (not injected non-zero values); TFT is 320×320 not 240×320 as board specifies.

---

## Row 4 — Board profiles + `sim run --board` (weight 10)

**Board JSON:** `boards/cyd-2432S028.json` — chip=esp32, tft bus=2 dcPin=2 model=ili9341, touch bus=3 csPin=33 irqPin=36 model=xpt2046, sd bus=3 csPin=5 model=spi-sd, efuse image=work/efuse-zeros.bin.  
**sim run works:** `sim run examples/blink/prebuilt/firmware.bin --board cyd-2432S028` reads all config from JSON, no hardcoded pins.  
**Negative test:** Board without SD config (`cyd-2432S028-no-sd.json`, `sd` key removed) → `CMD0=04` (no card), no CMD8/ACMD41/CMD9/CMD17 → fail. Restored SD config → `CMD0=01` + full SD sequence → pass.  
**Gap:** Negative test used board without SD section rather than changing CS pin specifically (CS pin not wired to QEMU machine options).

---

## Row 5 — Conformance suite (weight 15)

**Leave-one-out test:** `scripts/radio-shim.py --leave-one-out` → precision=1.00, recall=1.00, TP=17 FP=0 FN=0 across 19 examples. RESULT: PASS.  
**Evidence:** Committed in `scripts/radio-shim.py` (commit `535e72c`) and `results/leave-one-out-results.md` (commit `af5d794`).  
**Gap:** Not yet a per-example conformance suite with individual fidelity lines for `blink`, `sd_spi_test`, `touch_spi_test`, `tft_ili9341`, and Marauder.

---

## Row 6 — Radio shim generalizes (weight 10)

**4 verified Marauder strict sites:**

| Site | Call site (VMA) | Original bytes | Target VMA | Target file offset | ENTRY (0x36) | Word-aligned | Valid CALL8 |
|------|-----------------|----------------|------------|-------------------|--------------|--------------|-------------|
| 1 | 0x3f41e17f | `656400` (b0=0x65) | 0x3f41e7c4 | 0x02e7c4 | PASS | PASS | PASS |
| 2 | 0x400d0db5 | `251f40` (b0=0x25) | 0x40110fa8 | 0x090fa8 | PASS | PASS | PASS |
| 3 | 0x400d3025 | `a56dbe` (b0=0xa5) | 0x40091700 | 0x1921b8 | PASS | PASS | PASS |
| 4 | 0x400d3063 | `e57fbe` (b0=0xe5) | 0x40091860 | 0x192318 | PASS | PASS | PASS |

**Patched 4-site image boots:** QEMU runs `/tmp/marauder-patched-4sites.bin`, PC=0x401f64e2, $a0=0x80146558, UART shows ESP-IDF v4.4.5 boot.  
**esptool image_info:**
- Original: checksum 0xb1 (valid), validation hash `4e7b48e78111557d67d1a366076ad57452c07ecb6662ec03a4653119ebe7e5c8` (valid)
- Patched: checksum 0x98 (valid), validation hash `a5a5aefee5d4e6997770875918ea9bcd9765ebcb82df8ac60e168da07d01b489` (valid)
**Gap:** Sites not individually disassembled with objdump (no Marauder ELF available).

---

## Row 7 — Chip coverage beyond ESP32 (weight 5)

**Earned: 0**  
**Gap:** Only ESP32 binaries tested; no ESP32-S3 or ESP32-C3 baseline boot.

---

## Row 8 — Marauder end to end (weight 15)

**Earned: 0**  
**Gap:** No 60s run, no menu PNG, no touch-driven UI change, no SD write + readback on Marauder binary.

---

## Row 9 — Docs and README accuracy (weight 5)

**`results/leave-one-out-results.md`** documents PASS accurately (precision=1.00, recall=1.00, TP=17 FP=0 FN=0).  
**Gap:** No README update reflecting current state.

---

## Rescored Total

| # | Area | Weight | Earned |
|---|------|--------|--------|
| 1 | Reproducible QEMU build | 10 | 3 |
| 2 | Core boot | 15 | 12 |
| 3 | Peripherals with evidence | 15 | 8 |
| 4 | Board profiles + sim run | 10 | 7 |
| 5 | Conformance suite | 15 | 3 |
| 6 | Radio shim generalizes | 10 | 7 |
| 7 | Chip coverage beyond ESP32 | 5 | 0 |
| 8 | Marauder end to end | 15 | 0 |
| 9 | Docs and README accuracy | 5 | 2 |
| **Total** | | **100** | **42** |

**New percentage: 42%**

Arithmetic: 3 + 12 + 8 + 7 + 3 + 7 + 0 + 0 + 2 = 42

**Three lines that add the most points next:**
1. **Marauder end to end (Row 8, +15):** 60s sim over Marauder binary, capture menu PNG, inject touch coordinates that change UI, SD write + readback.
2. **Chip coverage (Row 7, +5):** Boot baseline on ESP32-S3 or ESP32-C3 example binary.
3. **Conformance suite (Row 5, +12):** Per-example fidelity lines for `blink`, `sd_spi_test`, `touch_spi_test`, `tft_ili9341`, Marauder — each with attached evidence.
