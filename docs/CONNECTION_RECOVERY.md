# Connection states and reliable startup

Updated December 14, 2026. The OLED shows the robot's current task. In
[field mode](ESP32_FIELD_MODE.md), the robot connects over Wi-Fi to Cloudflare,
which routes conversation to the Modal A10 voice bridge and Gemini Live.
Normal startup requires no PC.

The current face-free screen adds connection phase, turn, step elapsed time,
short failure reason and retry countdown. Quiet beep patterns identify network,
reply and voice/service failures after cleanup. See [device diagnostics](DEVICE_DIAGNOSTICS.md).

## What WAIT and CONNECTING mean

| Display or symptom | Meaning and common causes |
|---|---|
| VOICE WARMING | The robot is preparing the voice service. Question capture stays off until the service is ready. |
| VOICE OFFLINE | Preparation failed. Wait for the retry countdown and use a fresh wake. |
| ASK NOW changes to WAIT during speech | Recording and session admission run concurrently. A failed admission request cancels recording. The voice bridge may be unavailable, session setup may have failed or a quota may have been reached. |
| WAIT | The robot is suppressing another attempt: normally a 5-second failure cooldown, or a server Retry-After window of up to 60 seconds. It is not continuing to understand the discarded recording. |
| CONNECTING before speech | Establishing the admitted WebSocket and waiting for Gemini setup acknowledgement. |
| THINKING after speech | Waiting for the first reply audio, bounded to 12 seconds after input EOF. |
| QUEUED / VOICE | The bridge has explicitly reported queued synthesis or active synthesis. These notices do not extend the audio deadline. |
| Unclear utterance | Empty completed output fails promptly. With no playable answer, the first-audio deadline expires; absence of output does not prove unintelligible speech. |
| Reply stops progressing | Eight seconds without new PCM triggers recovery, with a separate 25-second generation cap. Completed audio may finish playing without being cut off by that cap. |

The network code has bounded stages: time synchronization 15 seconds, session
HTTP request 15 seconds, WebSocket upgrade 8 seconds, setup acknowledgement
10 seconds and close handshake 3 seconds. Response monitoring allows 12 seconds
for first PCM, 8 seconds between PCM progress and 25 seconds for generation.
These are distinct stages, not one shared end-to-end deadline. A warm live
conversation has a 30-second idle window and a four-minute maximum lifetime.
The connection is deliberately renewed between conversations.

ASK NOW remains unchanged: 10 seconds to start speaking, a separate 10-second
accepted utterance limit, and 600 ms trailing silence. Queue admission is bounded
to 2 seconds and each GPU synthesis job to 8 seconds. A failed session returns to
READY after the short local cooldown; the question is never automatically replayed.
Server Retry-After remains authoritative and may legitimately keep WAIT longer.

An indefinitely unchanged CONNECTING display is not expected. Some audio-worker
cleanup joins do not have their own deadlines, so a stuck audio worker remains
a theoretical path; existing evidence does not show that happening. Capture a
serial observation before rebooting if a genuinely indefinite case recurs.

## Normal startup

1. Power the robot on an internet-connected 2.4 GHz Wi-Fi network. It prepares
   the voice service once at boot. Allow time for **VOICE WARMING**.
2. At **READY**, say **Hi, E-S-P**. The robot can wake a sleeping cloud service.
3. Wait for **ASK NOW** before speaking. If **VOICE OFFLINE** persists, check
   internet access and the [Modal controls](MODAL_RUNBOOK.md) in the desktop
   folder **ESP32 Voice Server**. An explicit cloud Close blocks robot access
   until you restore it. Ordinary idle shutdown leaves access enabled.

## Manual Windows rollback

Windows no longer starts a voice service or tunnel at sign-in. The scheduled
task was removed. To host locally, follow the [manual rollback steps](VOICE_BRIDGE.md).
Stay signed in and keep the PC awake while hosting. After a reboot, run the
local start command again. XTTS can take up to five minutes to load.

Check `tools/voice_bridge.ps1 -Action status` for local model and connector
status. Confirm the full route with the synthetic voice check in
[VOICE_BRIDGE.md](VOICE_BRIDGE.md), using a new output folder for each run.

## December 10 Windows reboot recovery

During the December 10 evening reboot, the bridge repeatedly failed startup
under the old 90-second budget. An import diagnostic spent 35 seconds loading
the voice libraries and captured Numba/LLVM compiling Librosa code. After the
model finally loaded, Quick Tunnel provisioning returned HTTP 429. The old
supervisor remained in `recovering` even after its wrapper process exited.

The fix allowed 300 seconds with a monotonic deadline and immediate phase
logging. The former supervisor waited only for its wrapper process to exit.
This let the Python and tunnel processes continue in the background.
A regression test verifies return while a mock long-lived child remains
running, including correct failure status and discarded private output.

After the fix, the guarded voice model loaded in 45.6 seconds. The supervisor
created a tunnel, activated its origin and reported healthy.
The public route passed three synthetic turns, including interruption and a
following answer. First PCM arrived 4.375–6.188 seconds after the test began
waiting for each reply. These results cover that reboot only.

## Current reliability limits

- A cold cloud start may delay **ASK NOW**. See [startup measurements](MODAL_STARTUP.md).
- The manual Windows route uses a [named VPC tunnel](WORKERS_VPC_VOICE.md).
  A healthy local process alone cannot confirm public reachability or speech.
- A timed-out GPU inference cannot necessarily be interrupted inside CUDA.
  The bridge rejects further synthesis and becomes unhealthy. Local hosting
  requires manual recovery if that happens.
- The ten-session limit is not a ten-simultaneous-speakers performance guarantee.
  Short queue budgets favor a prompt retry over holding robots in a long backlog.
