# ESP32 Companion

A standalone voice companion for one XIAO ESP32-S3 with local **Hi, E-S-P** wake detection, a 16 kHz I2S microphone, a 24 kHz speaker and an SSD1306 OLED diagnostic screen. Saved Wi-Fi starts at boot. Cloudflare authenticates the robot and supplies the personality. Gemini Live handles conversation. Modal A10 hosts the bridge, XTTS v2 cloned voice and effects.

**Everyday use** requires only power and internet-connected Wi-Fi. The robot prepares the cloud at boot or on voice demand, shows **VOICE WARMING** and waits for readiness before capturing audio or requesting session credentials. Wait for **ASK NOW** before speaking. The GPU can sleep after 60 seconds of inactivity. Hold BOOT for three seconds while powered for protected phone Wi-Fi setup. [Field operation and setup](docs/ESP32_FIELD_MODE.md) · [Startup measurements](docs/MODAL_STARTUP.md)

**Windows controls** are in the **ESP32 Voice Server** Desktop folder and the project's [Voice Server](Voice%20Server/) folder. Use **Enable On Demand** to restore normal access after **Close Server**, **Open Now (15 min)** to warm the voice for a demo, and **Check Status** to inspect access without waking the GPU. No Windows startup task is required or installed. See the [operator guide](docs/MODAL_RUNBOOK.md) for sign-in and reinstallation.

The normal workflow connects while recording, streams accepted microphone audio and reply PCM, and ends a question after 600 ms of detected silence. It waits up to ten seconds for initial or follow-up speech, then retains up to ten seconds of the accepted utterance including pre-roll. Sessions have no turn-count cap, retain a 30-second idle window, and have a four-minute local lifetime. After speech ends, replies allow 12 seconds for first audio, 8 seconds without further PCM progress and 25 seconds for generation; normal failure WAIT is five seconds. Quiet is discarded locally. The robot works from a separate USB power supply without a PC arm or heartbeat; the local cloned-voice route requires the Windows voice host to remain awake and signed in. Capture shift remains 15; wake conversion remains 12. Speaker output defaults to 85/100, and speech PCM no longer has the legacy half-amplitude reduction.

**Platform specialization, 2026-11-19:** the upstream application, activation/OTA, MQTT, MCP and generic hardware paths have been removed. Standalone is now the default build. Local diagnostics, calibration, recovery checks and synthetic test profiles remain because they support this implementation. [Changes and validation](docs/PLATFORM_SPECIALIZATION.md).

```powershell
.\tools\idf.ps1 -Action build
```

Generated builds and their sdkconfig default to `%LOCALAPPDATA%/ESP32_Companion/build-standalone/`, outside Dropbox in persistent local storage. Firmware source is in `Source/esp32-companion/`; new builds produce `esp32_companion.bin`, `esp32_companion.elf`, and `esp32_companion.map`. [Build, flash and recovery](docs/BUILD_AND_FLASH.md).

- [Hardware and wiring](docs/HARDWARE.md)
- [Standalone behavior and physical test procedure](docs/ESP32_STANDALONE.md)
- [Wi-Fi-only field mode and phone network setup](docs/ESP32_FIELD_MODE.md)
- [Response performance audit and optimization plan](docs/PERFORMANCE.md)
- [Speech barge-in and acoustic verification](docs/BARGE_IN.md)
- [Current voice architecture and Mermaid diagrams](docs/VOICE_ARCHITECTURE.md)
- [Manual rollback to the Windows voice bridge](docs/VOICE_BRIDGE.md)
- [Modal PC-independent voice trial results](docs/MODAL_TRIAL_RESULTS.md), [startup measurements](docs/MODAL_STARTUP.md), and [runbook](docs/MODAL_RUNBOOK.md)
- [Private VPC route for local hosting](docs/WORKERS_VPC_VOICE.md)
- [Local streaming voice benchmarks and phrase cache](docs/VOICE_LATENCY.md)
- [WAIT/CONNECTING meanings and startup order](docs/CONNECTION_RECOVERY.md)
- [Diagnostic screen and failure beeps](docs/DEVICE_DIAGNOSTICS.md)
- [Workers AI voice: architecture and free allowance](docs/WORKERS_AI_VOICE.md)
- [Free credits and paid cloud voice options](docs/CLOUD_VOICE_OPTIONS.md)
- [Private character configuration](docs/CHARACTER_PROFILE.md) and [voice preparation](docs/CHARACTER_VOICE.md)
- [Microphone calibrator](docs/MICROPHONE_CALIBRATOR.md)
- [Upload recovery and its observed limits](docs/UPLOAD_RECOVERY.md)
- [Cloudflare Worker](docs/CLOUD_WORKER.md) and [device authentication](docs/DEVICE_AUTH.md)
- [Cloudflare and Gemini free-tier usage](docs/CLOUD_USAGE.md)
- [Test history](docs/TEST_LOG.md) and [source provenance](docs/BASELINE.md)

## Open the test programs

Double-click these CMD launchers in the project folder. The programs and their shared modules live together in `tools/`; none depends on files on the Desktop.

| Test | CMD launcher | Program |
| --- | --- | --- |
| Microphone calibrator | [Open Microphone Calibrator.cmd](Open%20Microphone%20Calibrator.cmd) | `tools/microphone_calibrator.py` |
| Follow-up conversation | [Open Robot Conversation Test.cmd](Open%20Robot%20Conversation%20Test.cmd) | `tools/robot_conversation_test.py` |
| Spoken question | [Open Robot Question Test.cmd](Open%20Robot%20Question%20Test.cmd) | `tools/robot_question_test.py` |
| Standalone | [Open Robot Standalone Test.cmd](Open%20Robot%20Standalone%20Test.cmd) | `tools/robot_standalone_test.py` |
| Wake question | [Open Robot Wake Test.cmd](Open%20Robot%20Wake%20Test.cmd) | `tools/robot_wake_test.py` |
| Live observer | [Open Robot Live Observer.cmd](Open%20Robot%20Live%20Observer.cmd) | `tools/robot_live_observer.py` |

Five older test shortcuts are saved in `tools/desktop-shortcuts/`. They retain this computer's original absolute paths. The CMD launchers above locate the programs relative to the project folder.

### Dolphin + Whisper cloud trial

[Try Dolphin Voice.cmd](Try%20Dolphin%20Voice.cmd) runs the [isolated voice benchmark](docs/DOLPHIN_TRIAL.md).
It sends a verified synthetic question to Cloudflare Whisper and runs Dolphin 3.0 8B
and the existing streaming XTTS Demon voice on one temporary Modal A10. It checks
spoken replies, explicit language, simulated interruption and recovery. This
consumes cloud allowances, not local GPU time. The robot still uses Gemini Live.

### Optional Venice cloud test

[Try Venice Voice.cmd](Try%20Venice%20Voice.cmd) runs a **free key and access check only**. It uses the project's Python environment as an HTTP client, not an inference host. Enter an inference-only key from the [Venice dashboard](https://venice.ai/settings/api) at the hidden prompt or set `VENICE_API_KEY` for the process. No key is saved. A spending cap does not fund the account.

With credits, running [venice_trial.py](tools/venice_trial.py) with `--live` in the same environment explicitly opts into [metered](https://docs.venice.ai/pricing) cloud transcription and chat. Venice Parakeet transcribes the verified synthetic “What is two plus two?” fixture and Venice Uncensored 1.2 streams a short text reply. Timings exclude voice synthesis and playback. Neither mode runs a local model, opens a microphone, uses private character files, or changes the robot, Gemini, Cloudflare or Modal.

## Offline checks

```powershell
python -m unittest discover -s tools -p 'test_*.py'
python tools/check_cpp_policies.py
```

The C++ runner requires native g++ or clang++. Worker runtime checks use `tools/worker.ps1 -Action test`.

Based on [TechTalkies/Xiaozhi-for-XiaoESP32S3](https://github.com/TechTalkies/Xiaozhi-for-XiaoESP32S3) and Xiaozhi ESP32. Supplied root and firmware licenses and attribution are preserved. The untouched supplied reference remains under `_Reference_Code/` and saved recovery images remain under `recovery/`, both excluded from Git.
