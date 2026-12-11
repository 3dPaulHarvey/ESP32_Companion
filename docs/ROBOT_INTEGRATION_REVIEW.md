# Companion and MiniQuad integration review

Reviewed December 1, 2026 (America/Los_Angeles). Recommendation: integrate the existing XIAO ESP32-S3 companion and MiniQuad over UART first. A single ESP32-S3 with PSRAM is a credible later consolidation target, but simultaneous motion/audio performance has not been demonstrated. The ESP-WROOM-32 board pictured by the user is not an upgrade for this workload.

This review inspected both projects, the current companion binary/map/configuration, previous hardware evidence, and five fresh status-only USB samples. It did not change or flash firmware. Current companion source is revision `8f22925`, standalone v0.3.0; the December 1 flashed application SHA256 is `9266c5a0ad96e09bcc1b486768ee8d60eb6da5189c1def0cc8621234094cf8f7`. MiniQuad source is at `C:/Dropbox/_PROJECTZ_/MiniQuad/_CODE/MiniQuad`; its November 29 build is the size baseline.

## Hardware choice

The photograph's module is marked **ESP-WROOM-32**. The corresponding Espressif module has two LX6 cores up to 240 MHz, 520 KB internal SRAM, and 4 MB flash; it does not provide the PSRAM used by our companion. The actual purchased board should still be probed before assuming its fitted memory. The listing's “ESP-32S” name is not “ESP32-S3.” [Espressif module datasheet](https://documentation.espressif.com/esp32-wroom-32_datasheet_en.pdf).

Our existing, physically verified XIAO has two ESP32-S3 cores configured at 240 MHz, 8 MB flash and 8 MB PSRAM at 80 MHz. It is already the stronger starting point for this audio implementation. For a more convenient single-board layout, an **ESP32-S3-DevKitC-1 N16R8** provides 16 MB flash, 8 MB PSRAM and more exposed pins. This improves storage and wiring flexibility; it does not add CPU cores or increase internal SRAM. Confirm the full module suffix: some S3 variants have no PSRAM. [Official DevKit variant table](https://documentation.espressif.com/esp-dev-kits/en/latest/esp32s3/esp32-s3-devkitc-1/user_guide_v1.1.html).

## Companion resource audit

| Resource | Verified value | Interpretation |
|---|---:|---|
| CPU configuration | 2 x 240 MHz; 100 Hz RTOS tick | Neither core is unused |
| Application image | 1,954,224 bytes / 1.864 MiB | 63.44% of current 2.938 MiB slot |
| Remaining application slot | 1,125,968 bytes / 1.074 MiB | Not the same as total unused flash |
| Wake assets | 291,288 bytes | Separate reserved 2 MiB partition |
| Static internal data + BSS | 54,264 bytes / 53.0 KiB | Comparable category to static-variable reports |
| Static internal code + data | 136,775 bytes / 133.6 KiB | Includes 82,511 bytes of instruction RAM/vectors |
| Known persistent application stacks | 52 KiB | Excludes vendor AFE and system/network tasks |
| Same stacks during session + playback | 72 KiB | Includes another 16 KiB session and 4 KiB playback task |
| Fresh connected-idle internal free | 149,187–149,287 bytes / about 145.7 KiB | Five status-only samples; not a stress result |
| Lifetime internal minimum in those samples | 109,095 bytes / 106.5 KiB | Includes earlier activity since boot, not just idle |
| Largest internal allocation at idle | 94,208 bytes / 92 KiB | Contiguous allocation limit differs from total free |
| Selected historical synthetic run watermark | 107,199 bytes / 104.7 KiB | Not a proven worst-case or real-voice minimum |
| Smallest sampled largest block in that run | 73,728 bytes / 72 KiB | Sampled, not a lifetime fragmentation minimum |
| Lowest sampled free PSRAM in that run | 7,007,156 bytes / 6.68 MiB | PSRAM capacity has considerable margin |

Static figures come from the current map using installed `idf_size.py`. The linker reports 204,985 bytes remaining in its DIRAM pool before runtime allocations; that is **not** usable runtime headroom. Task stacks and dynamic allocations are already reflected in measured free heap and must not be subtracted twice. The 96 KiB internal allocator reserve is an allocation policy, not another independent memory bank.

The implementation explicitly allocates the following in PSRAM: 330,240-byte live input/pre-roll buffer, 480,000-byte reply buffer, 65,537-byte incoming message, 24,679-byte connection path, 1,783-byte upload frame, 3,856-byte bounded parser and 16,386-byte retained session body. These known overlapping buffers total **922,481 bytes**, excluding AFE, TLS and other allocations. A plain no-PSRAM WROOM cannot run this implementation unchanged. Internal RAM remains necessary for task stacks, DMA and other restricted allocations even with ample PSRAM. [IDF 5.5.2 external-memory behavior](https://docs.espressif.com/projects/esp-idf/en/v5.5.2/esp32s3/api-guides/external-ram.html).

Relevant source: `main/companion/question_stream.{h,cc}`, `gemini_voice.cc`, `gemini_voice_policy.h`, `gemini_conversation.cc`, `session_probe.cc`, `main/audio/audio_service.cc`, `main/display/oled_display.cc`, and `partitions/v2/8m.csv` under `Source/esp32-companion/`.

### Core placement and scheduling

| Work | Current affinity | Priority / application stack |
|---|---|---|
| Companion control/main | Core 0 | IDF main priority; 8 KiB |
| Microphone input | Core 0 | 8; 6 KiB |
| Wi-Fi driver | Core 0 | System-managed |
| Vendor AFE processing | Prefers core 1 | Preferred priority 1; vendor-managed stack |
| LVGL face rendering | Core 1 | 1; 6 KiB |
| Wake-result fetch | Unpinned | 3; 4 KiB |
| Speaker output | Unpinned | 4; 4 KiB |
| Local cue decoder | Unpinned | 2; 24 KiB |
| TLS/cloud session | Unpinned | 1; 16 KiB during conversation |
| Live PCM feeder | Unpinned | 3; 4 KiB |
| lwIP TCP/IP | Unpinned | 18; 3 KiB, excluded from application totals |

Unpinned tasks can execute on either core; stack allocation is not CPU consumption. The main loop delays 20 ms **after** its work, so adding motion there would not create a precise 50 Hz controller.

Wake detection processes the observed 512-sample/32 ms chunks. Live capture uses 320-sample/20 ms frames. Speaker streaming uses 480-sample/20 ms chunks with a 120 ms prebuffer. Separate I2S1 RX and I2S0 TX buses have six DMA descriptors of 240 frames each. These buffers provide scheduling tolerance, but do not establish the amount of spare CPU.

FreeRTOS runtime statistics are compiled in, but the current application exposes no per-task runtime, per-core idle percentage or stack-watermark command. **No defensible CPU-utilization percentage is available.** Vendor AFE benchmarks use different pipelines/models, so their percentages were not substituted for measurements of this device.

### Timing and I2C

The companion updates its face every 60 ms, versus MiniQuad's 150 ms. Its 400 kHz SSD1306 driver sends a flushed area in a synchronous transaction. A full 128 x 64 monochrome frame takes at least **1024 x 9 / 400000 = 23.04 ms** of payload wire time, before overhead. Actual routine LVGL invalidated areas were not measured. A full flush can therefore block a shared bus longer than MiniQuad's 20 ms motion interval. A mutex avoids simultaneous transactions but does not solve that deadline problem.

MiniQuad's reported 39% bus occupancy is not CPU utilization and cannot be carried unchanged into a merge with this display implementation. Prefer separate I2C controllers for OLED and PCA9685/IMU, if the selected board exposes suitable pins; otherwise impose bounded display slices and motion-first bus scheduling. ESP32-S3 has two I2C controllers, distinct from its I2S audio peripherals. [IDF I2C documentation](https://docs.espressif.com/projects/esp-idf/en/v5.5.2/esp32s3/api-reference/peripherals/i2c.html).

Saved real-voice evidence contains two successful last-speech-frame to first queued PCM measurements: **5.545 seconds cold, 2.170 seconds warm**. These are two observations, not a benchmark distribution. A third accepted input failed during upload and recovered without replay. Selected synthetic tests had zero speaker underruns, but four seconds of fixture input took about 5.7 seconds to upload. Consolidating boards will not automatically remove network/provider delay. See [existing performance evidence](PERFORMANCE.md).

## Integration options

| Option | Assessment |
|---|---|
| Both on pictured classic ESP-WROOM-32 | Reject for the current feature set: no-PSRAM implementation mismatch and no compute upgrade |
| Existing XIAO S3 plus MiniQuad, UART | Recommended first product integration: separate heaps, schedulers and peripheral buses; cloud work cannot directly starve MiniQuad tasks |
| Both on existing XIAO S3 | Plausible experiment after reductions; exposed pins, internal heap, bus ownership and timing need validation |
| Both on S3 N16R8 development board | Preferred single-board experiment: additional flash and pins; still requires the same CPU/heap validation |

MiniQuad's November 29 build reports 1,218,755 program bytes in a 1,310,720-byte slot, leaving 91,965 bytes; its static variables occupy 68,944 bytes. Adding our binary to that program-size figure gives roughly 3.03 MiB, just beyond our existing 2.94 MiB app slot. This is an illustration, **not a merged size prediction**: shared libraries, removals, framework changes and different accounting affect the real result. Measure the merged image. The current 8 MB layout reserves a second OTA slot despite having no OTA client; repartitioning could help, but is a separate migration requiring backup and credential/layout preservation. Larger N16R8 flash makes generous application/asset layouts easier.

### UART design using the current hardware

```mermaid
flowchart LR
    Cloud[Gemini / session service] <-->|Wi-Fi audio| Voice[XIAO S3: wake, voice, face]
    Voice <-->|UART: actions, state, health| Robot[MiniQuad: motion authority]
    Robot --> PWM[PCA9685 / servos]
    Robot --> Control[Touch, remote, local safeguards]
```

Keep gait generation, keyframes, calibration and the 20 ms servo loop on MiniQuad. Send bounded actions such as an approved animation ID, stop/hold, or a limited movement request. Send listening/speaking state, acknowledgement and health back. Raw audio stays on the S3. No unrestricted AI text should feed the existing serial command parser.

Use a compact framed protocol with version, length, sequence, checksum, bounded payload and command expiry. Parse incrementally into a small queue or latest-command mailbox. Include a heartbeat and explicit ownership arbitration so AI requests cannot fight remote/manual/NPC controls. Preserve MiniQuad's existing 300 ms lease behavior: loss of control latches **Hold at the last pose with powered servos**, rather than torque-off, and does not automatically rearm. The AI action lane should enforce its own limits even if a calibration bypass is enabled elsewhere.

At 115200 baud, 8N1, a complete 32-byte frame takes about 2.8 ms. Even 50 such frames/second consumes only 14% of capacity **per direction**; high-level commands generally need less. This is inexpensive compared with streaming audio and avoids extra radio contention.

Tentative wiring, subject to actual header and wiring checks:

| Signal | Companion | MiniQuad |
|---|---|---|
| Companion TX to robot RX | D6 / GPIO43 | GPIO16 |
| Robot TX to companion RX | D9 / GPIO8 | GPIO17 |
| Reference | GND | GND |

Use a dedicated hardware UART with 3.3 V logic and keep USB/debug serial separate. **Do not use the XIAO's default RX GPIO44: it already clocks the microphone.** GPIO8 and MiniQuad 16/17 are unassigned in the reviewed active configurations; this does not prove that no accessory is physically wired there. [XIAO pinout](https://wiki.seeedstudio.com/xiao_esp32s3_getting_started/).

Choose one display owner. Companion can drive the robot's face while MiniQuad sends movement/health events; MiniQuad already supports an absent OLED. Both MCUs must not drive the same panel independently. Keep servo power off the logic regulator and use suitable supply wiring/common ground. Test servo noise and mechanical vibration against microphone performance; this is an integration concern, not a measured fault in either current project. Current audio has AEC disabled and no barge-in, so an initial listen-while-stationary behavior is a useful option.

### Path to one S3

1. Define a small `RobotAction` interface now. UART implements it first; a future in-process queue can use the same validated actions. No cloud-dependent 50 Hz control loop.
2. Port portable motion/NPC/calibration logic into the ESP-IDF application, with a short dedicated periodic motion task. Keep JSON, HTTP, TLS and display work out of that task. A candidate allocation retains Wi-Fi/audio input on core 0, with motion sharing core 1 with lower-priority AFE/UI work; measure before fixing priorities and affinities. There is no whole spare core to assign to one project.
3. Own Wi-Fi once. MiniQuad requires AP+STA and ESP-NOW, while the companion owns STA reconnect and diagnostic shutdown. Consolidate their lifecycle/channel policies. ESP-NOW peers and the Wi-Fi connection must use a compatible home channel. [ESP-NOW reference](https://docs.espressif.com/projects/esp-idf/en/v5.5.2/esp32/api-reference/network/esp_now.html).
4. Use one compatible driver/framework layer. MiniQuad is Arduino; the companion is IDF 5.5.2. Arduino can be embedded as an IDF component with compatible versions, but duplicating initialization and mixing legacy/new I2C drivers is not a merge strategy. [Arduino as a component](https://docs.espressif.com/projects/arduino-esp32/en/latest/esp-idf_component.html).
5. Remove redundant resource costs before reducing safety margins. The persistent **24 KiB cue-decoder stack** could disappear if the short local Opus cue becomes PCM/tone. One lightweight monochrome face renderer could replace roughly **199 KB of linked LVGL code/data**, its **6 KiB task**, and the current **16 KiB internal DMA draw buffer**; replacement costs and visual fidelity must be measured. These are proposed changes, not installed savings.
6. Move telemetry formatting off motion's loop and skip it without subscribers. MiniQuad currently allocates/formats a `String` every 20 ms regardless of viewers. Keep NPC keyframes in flash, large noncritical buffers in PSRAM and small timing-critical state in internal RAM. Do not blindly shrink stacks or assume all buffers can move to PSRAM.

## Measurements required before accepting a single-board merge

Instrument both standalone baselines and the integrated firmware with per-core idle time, per-task runtime deltas and minimum remaining task stack. Existing companion runtime counters use a 32-bit microsecond source, so use wrap-safe short-window differences. Record internal free/minimum/largest block and allocation failures separately from PSRAM. Measure motion computation/commit timestamps, deadline misses, I2C wait time, audio underruns and capture overruns; network telemetry arrival timestamps are not servo timing proof.

Exercise wake listening plus motion, cold TLS setup during capture, response playback plus motion/UI observers, warm follow-ups, reconnects, slow/stalled observers and display-heavy animations. Compare wake reliability with motors stationary and moving. A 30-minute mixed stress run is an initial gate, not an extended reliability claim.

Proposed starting acceptance targets: no missed 20 ms motion deadlines, less than 2 ms scheduled-start lateness, no audio underruns/capture loss, no allocation failures or falling heap trend, and roughly 20% per-core idle margin in one-second stress windows. Initially reserve at least 64 KiB minimum free internal RAM and a 32 KiB largest block, then tighten requirements around actual maximum allocation sizes and measured peaks. These are engineering targets, not manufacturer guarantees or present test results. Average CPU margin cannot substitute for deadline measurements.

Evidence: current build/map and December 1 reflash records under `%LOCALAPPDATA%/ESP32_Companion/qa/recheck-2026-12-01/`; new status samples under `qa/integration-review-2026-12-01/idle-status-validated.json`; synthetic heaps in `logs/live-upgrade-selected-fixture.json`; voice observations in `logs/live-upgrade-room-test.json` and `docs/PERFORMANCE.md`. The first status collector allowed a partial match on its final PSRAM field; that field is excluded from the validated report. COM26 disappeared before the follow-up capture and Windows enumerated COM24, which was not accessed. No new CPU or simultaneous robot/audio measurement is claimed.
