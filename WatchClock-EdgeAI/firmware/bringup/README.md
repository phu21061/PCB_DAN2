# watch_clock hardware bring-up

This is a Zephyr/NCS diagnostic image for the assembled `watch_clock_50mm_release_2026-11-18` PCB. It targets the user-confirmed **ME54BS12-nRF54L15** and **BMI260**, with the user-confirmed **Ai-Thinker GP-02**. It exposes bring-up data over BLE; it does not include TinyML or product functions. The released CAD calls U1 BMI270; that is a recorded as-built deviation, and this image checks BMI260 only (`CHIP_ID=0x27`).

## Current hardware blockers

- The assembled board has no cell installed. In the released schematic USB-C VBUS feeds the TP4056 charger; the ME6211 3.3 V regulator input is fed from B+ through the power switch. USB-C alone is therefore not a verified MCU supply. J2 pad 4 is the **3.3 V target rail/VTref**, not a confirmed DAPLink supply input. Do not connect USB-C and assume the MCU is powered, and do not use an unidentified probe to drive J2 pad 4. No safe power-up method has been verified yet.
- J2 has GND, SWCLK, SWDIO, and +3.3 V sense; there is no RESET pad. DAPLink model/firmware is unknown. No flash/debug command has been run. pyOCD documents CMSIS-DAP/DAPLink and an `nrf54l` target for NRF54L15, but compatibility with this probe and the module's access protection remains unverified.
- Released CAD leaves U4 RXD/TXD disconnected from U5 RXD1/TXD1. The image configures the MCU UART on the CAD's P0.00/P0.01 signals, but NMEA reception requires a verified electrical path or documented board rework. It will not infer GPS failure from an open UART.
- The actual antenna and physical assembly/continuity have not been inspected.

## Build environment

The intended SDK is nRF Connect SDK **v3.4.3** with its bundled toolchain. The local Nordic VS Code extensions were already present at inventory time; `west` and NCS were not. Nordic's CLI can open a terminal with `nrfutil sdk-manager toolchain launch --ncs-version v3.4.3 --terminal`; the nRF Connect extension can also create its SDK-configured terminal. From that terminal, run this project's staging build script (the execution-policy override is for this process only):

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File `
  .\firmware\bringup\build.ps1 -Mode collect
```

The script copies source (excluding old build outputs) to a temporary path without spaces, builds the custom board, then copies `zephyr.hex`, `zephyr.elf`, and `zephyr.bin` into `artifacts/`. This staging is needed because NCS 3.4.3 Kconfig splits application config paths containing spaces on Windows.

Nordic's current install guide recommends this SDK-manager workflow and names v3.4.3 as the latest release: [NCS install guide](https://nrfconnectdocs.nordicsemi.com/ncs/latest/nrf/installation/assistant.html).

If the installed NCS board naming reports a different custom-board qualifier, use `west boards | Select-String watch_clock` and the exact name it reports; never substitute an nRF54L15 DK. The image uses `boards/watch_clock/watch_clock_nrf54l15_cpuapp.dts`, which was derived from the released CAD pin map. The first real build result and selected board qualifier are recorded in `docs/BUILD_AND_TEST_RESULTS.md`.

The generated ELF/HEX/BIN artifacts are under `artifacts/`. A successful build proves compilation only; it does not prove MCU boot, sensor identity, BLE advertising, NMEA reception, GPS fix, or DAPLink compatibility.

## Board pin map used by this image

| Function | MCU module pad | MCU signal | CAD net / destination | Configuration |
|---|---:|---|---|---|
| BMI260 I2C SCL | 2 | P1.11 | SCL / U1 pad 13 | I2C standard mode, 100 kHz |
| BMI260 I2C SDA | 3 | P1.12 | SDA / U1 pad 14 | BMI260 address 0x68; U1 SDO pad 1 is GND in CAD |
| BMI260 INT1 | 4 | P1.13 | INT1 / U1 pad 4 | Active-high, push-pull data-ready pulse |
| GP-02 control N/F | 14 | P0.02 | ON/OFF_GPS / U5 pad 5 | Held high for normal operation per GP-02 spec |
| GPS MCU UART RX | 12 | P0.00 | RXD | Open to U5 RXD1/TXD1 in released netlist; rework/path unverified |
| GPS MCU UART TX | 13 | P0.01 | TXD | Open to U5 RXD1/TXD1 in released netlist; rework/path unverified |
| SWDIO | 16 | SWDIO | J2 pad 3 | Probe model and target voltage sensing must be checked |
| SWCLK | 17 | SWCLK | J2 pad 2 | Probe model and target voltage sensing must be checked |
| GND | — | GND | J2 pad 1 | Common reference |
| Target rail / VTref | 10 | VCC | +3.3 V / J2 pad 4 | Not a confirmed source input |
| RESET | 18 | RESET | SW1/C1 | Not present on J2 |

The GP-02 is specified for 2.7–3.6 V; its local Ai-Thinker spec V1.0 recommends a 3.3 V rail with more than 30 mA peak capability. The custom module datasheet and CAD indicate a 3.3 V rail. Verify that rail electrically before attaching the sensor/GNSS or probe. The GP-02 spec gives UART maximum baud but does not state the default; 9600 baud is configured based on the manufacturer's GP-02 kit material, and must be confirmed from live data or module setup.

## Diagnostic behavior

### BMI260

The driver accepts only chip ID `0x27` at address `0x68`; it does not fall back to BMI270. It checks I2C returns, issues soft reset, disables advanced power save, uploads the 8192-byte Bosch BMI260 initialization image in 32-byte chunks, and waits up to 25 ms for internal initialization status. It reads internal error status, then enables accelerometer and gyroscope, checks six-axis data-ready bits, and reports raw samples, converted values, timestamp, INT1 level and interrupt count. A transfer/address failure, wrong ID, configuration-load error, and not-ready data have separate log messages/status.

Configuration: accelerometer 100 Hz, ±2 g; gyroscope 200 Hz, ±500 °/s. Accelerometer conversion is `mg = raw × 1000 / 16384`; gyroscope conversion is `mdps = raw × 10000 / 656`. Logs include raw counts and scaled milli-units. Read calls are attempted every 100 ms; a data-ready miss is logged as a warning and is not counted as a sample pass.

### GP-02

N/F is driven high for normal module operation. UART is configured to 9600 baud. NMEA lines are accepted only with a valid XOR checksum; GGA, GNS, and RMC fix-state fields are interpreted. Logs report counts and `reported`, `no-fix`, or `unknown` only; they do not print coordinates. A valid NMEA sentence means UART data was received, not that the receiver has a satellite fix. If there is no fix indoors, repeat the test outdoors with the correct antenna connected before judging the receiver.

### BLE diagnostics

The image advertises as `watch_clock_bringup`. The primary service keeps the UUID `12345678-1234-5678-1234-56789abcdef0` from the supplied `main.c`. The existing BMI characteristic UUID ending in `...def3` keeps its 12-byte little-endian payload: accel X/Y/Z followed by gyro X/Y/Z, each signed 16-bit in 0.01 m/s² and 0.01 rad/s units. The NMEA characteristic ending in `...def4` sends only checksum-valid sentences. A new read/notify status characteristic ending in `...def5` reports BMI260 init/sample count and GPS byte/sentence/checksum/fix state. Existing `...def1` and `...def2` GATT UUIDs remain present; the board has no CAD-confirmed button or LED, so the legacy button count remains zero and LED writes only change a software value.

Use the nRF Connect mobile app to scan for `watch_clock_bringup`, connect, and discover the custom service. Read/subscribe to `...def5` for status, `...def3` for IMU samples, and `...def4` for NMEA. The NMEA characteristic exposes raw valid NMEA, which can contain coordinates; use this test device locally. This BLE path is in the built image but has not yet been observed over the air on the assembled board.

## Programming and log capture

Do not flash until (1) the board has a reviewed safe 3.3 V source, (2) the exact DAPLink model/firmware and its target-voltage requirements are identified, and (3) a non-destructive connect/read-ID check confirms nRF54L15 support. Connect GND, SWDIO, SWCLK and VTref as the probe manual specifies. J2 has no RESET; do not guess a reset connection. Keep USB-C off unless the power arrangement has been reviewed; with no cell installed, the released design does not establish USB-C-only operation.

pyOCD + CMSIS-DAP/DAPLink is a candidate route, not yet a verified recipe for this specific probe. Do not use a J-Link runner. Once probe/target compatibility is confirmed, choose a pyOCD command appropriate to the installed pyOCD version and probe. RTT is enabled for diagnostics; no UART console is enabled. BLE diagnostics do not require a screen or memory card. Hardware logs have not been captured. Do not claim hardware PASS based on the build.

## Run sequence and acceptance

1. Verify the exact PCB release and inspect for shorts/damage. Establish an approved 3.3 V source from the schematic and measure the rail before attaching the probe. The present board has no cell and no approved alternate source procedure.
2. Attach identified DAPLink to GND/SWDIO/SWCLK/VTref as specified by its documentation. Connect/read-only identify the target first; stop on unknown or unsupported target, protection prompt, or voltage mismatch.
3. Build and, after the above blockers are resolved, flash the generated image. Capture RTT logs.
4. BMI260: require chip ID `0x27`, config initialization completion, accel/gyro setup, and changing six-axis samples over time. An image build alone is not PASS.
5. GPS: first establish the physical UART path and N/F high. Require valid-checksum NMEA to claim receive. Require a receiver-reported fix sentence to claim fix; test outdoors with an appropriate antenna if indoor reception yields no fix.
6. MCU/DAPLink: require observed boot log and successful target identification/programming using the identified probe before claiming success.

## Test results

The configuration data is Bosch Sensortec BMI260 initialization data, 8192 bytes, verified against the local `.fw` and C header; its source SHA-256 is recorded in the generated header. Preserve [`LICENSE.bmi260`](LICENSE.bmi260) when redistributing.

See [`../../docs/BUILD_AND_TEST_RESULTS.md`](../../docs/BUILD_AND_TEST_RESULTS.md) for actual command output and PASS/FAIL/NOT TESTED state. No target hardware has been tested by this firmware deliverable.
