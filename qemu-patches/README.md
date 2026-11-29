# QEMU Patches for ESP32 Playground

These patches are applied on top of the pinned upstream Espressif QEMU commit.

## Pinned upstream commit

`093b0c343e` — `ci: run ESP qtests and add win64 MinGW cross-build in GitLab CI`

## Patches

| Patch | Description |
|-------|-------------|
| `0001-QEMU-save-espplay-patches-CPU1-boot_addr-experiment-.patch` | Pre-existing espplay QEMU patches + CPU1 boot_addr experiment (to be reverted). Applied on top of `093b0c343e`. |
| `0002-Fix-CPU1-per-CPU-reset-to-start-from-ROM-reset-vector.patch` | CPU1 per-CPU reset: initialize PC to `XCHAL_RESET_VECTOR_PADDR` (0x40000400), handle APPCPU_RESET deassert (1→0) to release CPU1 from stall. Without this, CPU1 never starts and the guest deadlocks after "Using external SPI configuration...". |
| `0003-Add-CPU0-per-CPU-reset-to-match-CPU1-handling.patch` | CPU0 per-CPU reset: same treatment as CPU1. Previously used `qemu_system_reset_request` which reset the entire system. Now both CPUs are handled per-CPU via the GPIO path. |
| `0004-Reset-CPU1-per-CPU-during-full-system-reset-esp32_so.patch` | CPU1 per-CPU reset during full-system reset: `esp32_soc_reset` now resets CPU1 via the same per-CPU path (PC = ROM reset vector, DPORT stall state). Previously CPU1 was only delegated to a comment claiming GPIO-path handling which never fires during system reset. Both CPUs now restart cleanly after esp_restart / watchdog. |
| `0005-Guard-ESP32-S3-crypto-devices-against-missing-libgcrypt.patch` | Guard ESP32-S3 crypto devices (AES/RSA/HMAC/DS/XTS-AES) with `object_class_by_name()` checks so QEMU boots without libgcrypt. Does not change device behavior when libgcrypt is present. |
| `0006-Remove-redundant-extern-in-esp32c3-machine-init.patch` | Remove redundant `extern` declaration of `machine_class_allow_dynamic_sysbus_dev` in `hw/riscv/esp32c3.c` that caused `-Werror=redundant-decls` when building `riscv32-softmmu`. Pure build fix; no device behavior change. |

## Apply script

Use `apply-qemu-patches.sh` to apply all patches to a clean checkout of the pinned upstream commit:

```bash
cd work/espressif-qemu
git checkout 093b0c343e
../../qemu-patches/apply-qemu-patches.sh
```

## Build

```bash
cd work/espressif-qemu
meson setup build
ninja -C build
```

## RSA / libgcrypt workaround

The QEMU build uses `object_class_by_name(TYPE_ESP32_RSA)` to conditionally
include the RSA device, because the system's libgcrypt may not provide the
symbols QEMU expects at link time. This avoids undefined-reference errors
when building against newer libgcrypt versions that dropped the legacy ESP32
RSA API. See `work/espressif-qemu/hw/xtensa/esp32.c` for the conditional
guard around `device_cold_reset(DEVICE(&s->rsa))`.

## ESP32-S3 crypto device guards (gcrypt)

ESP32-S3 crypto devices (AES, RSA, HMAC, DS, XTS-AES) chain to parent types
that depend on libgcrypt (`esp_aes.c` includes `<gcrypt.h>`). When libgcrypt
is unavailable, those types are never registered and QEMU aborts with
`unknown type 'misc.esp32s3.aes'`. All crypto device initialization in
`work/espressif-qemu/hw/xtensa/esp32s3.c` is now guarded with
`object_class_by_name(TYPE_ESP32S3_*)` checks, matching the existing RSA
pattern in `esp32.c`.

## riscv32-softmmu target

QEMU is now built with `--target-list=xtensa-softmmu,riscv32-softmmu`,
producing both `qemu-system-xtensa` and `qemu-system-riscv32`. A redundant
`extern` declaration of `machine_class_allow_dynamic_sysbus_dev` in
`hw/riscv/esp32c3.c` was removed (it duplicates the declaration in
`include/hw/boards.h`).

## Build workarounds

| Workaround | Location | Changes device behavior? |
|------------|----------|--------------------------|
| RSA libgcrypt guard: `object_class_by_name(TYPE_ESP32_RSA)` before `device_cold_reset` and `qdev_realize` | `hw/xtensa/esp32.c` | No — only prevents link/abort failure when libgcrypt is missing |
| ESP32-S3 crypto guards: `object_class_by_name(TYPE_ESP32S3_*)` for AES/RSA/HMAC/DS/XTS-AES | `hw/xtensa/esp32s3.c` | No — same behavior when libgcrypt present; prevents hard abort when missing |
| riscv32 esp32c3 redundant `extern` removal | `hw/riscv/esp32c3.c` | No — pure build fix; duplicates `include/hw/boards.h` |

## Pre-existing esplay patch

`espressif-qemu-espplay.patch` and the `overlay/` directory contain the
pre-existing esplay QEMU patches that were already in the repo before this
work began. These are part of the pinned base commit `093b0c343e`.
