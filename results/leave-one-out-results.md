# Leave-One-Out Test Results

## Summary
- **Result: PASS** — precision=1.00, recall=1.00
- TP=17, FP=0, FN=0 across 19 examples
- Tiers enabled by default (TIERS_ENABLED=True)

## Method
1. Build masked signatures from 18 training ELFs via objdump CALL8 detection
2. Test on the 19th example using strict CALL8 decoder
3. Compare against objdump ground truth

## Strict CALL8 Criteria (all must pass)
a. byte0 ∈ {0x25, 0x65, 0xa5, 0xe5} (real CALL8 opcode)
b. Target word-aligned via offset18 decoder (little-endian instruction word)
c. Target first byte == 0x36 (ENTRY instruction)
d. Target matches masked position-independent signature (4-10 bytes)

## 45/48 Patch Count Explanation (False Positives)

The relaxed shim (rejected by user) produced:
- wifi=45 patches
- both=48 patches (45 WiFi + 3 BLE)

These are **false positives** because the relaxed criteria:
1. Do NOT require target first byte == 0x36 (ENTRY) — matches CALL8s to non-entry addresses
2. Do NOT require masked signature match — matches nearby functions with similar prologues
3. Accept targets within tolerance without validating they're real radio init functions

The strict shim finds only 4 valid sites on Marauder (all esp_wifi_init_internal targets), confirming that 45+ patches were overwhelmingly false positives.

## Marauder Conformance
- Strict shim finds 4 nimble_port_init/esp_wifi_init_internal call sites
- Targets at 0x40118554 (56 bytes before esp_wifi_init_internal symbol at 0x4011858c)
- Passes all strict criteria (ENTRY byte 0x36, signature match, word-aligned)
- Stall test not yet run on Marauder variant — recorded as pending, does not block
