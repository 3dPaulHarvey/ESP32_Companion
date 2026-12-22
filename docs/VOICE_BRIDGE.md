# Cloned voice on the ESP32

See [the current architecture diagrams](VOICE_ARCHITECTURE.md) for deployment,
audio flow, personality, session admission, interruption and Windows recovery.

**December 14, 2026.** The robot wakes the Modal A10 bridge and XTTS on demand.
Normal [field operation](ESP32_FIELD_MODE.md) needs no PC. The optional cloud
controls are in **ESP32 Voice Server** on the Windows desktop. See the
[Modal runbook](MODAL_RUNBOOK.md). The [December 11 trial](MODAL_TRIAL_RESULTS.md)
passed conversation, interruption and recovery checks with PC hosting stopped.
The user confirmed clear robot voice, conversation and interruption.

## Manual rollback to Windows and Workers VPC

The Windows sign-in task and old **Voice Clone Open** and **Voice Clone Close**
shortcuts have been removed. Windows starts no local voice host or tunnel
automatically. Use the steps below only for an intentional rollback.
**Local activation switches new robot sessions to the PC.**

The local deployment keeps Gemini Live as the conversation model and audio-input
service. The existing ESP32 microphone, wake word, echo cancellation, speaker and
local interruption detection remain in use. A resident XTTS v2 model on the PC
generates the character's voice from private reference recordings. The current
profile uses native streaming with the inexpensive Demon tone subset, a
50-character opening and larger later
passages. The recovered pitch guard and demon DSP remain optional full-passage
effects. See [latency results and cache behavior](VOICE_LATENCY.md) and
[voice modes and comparison results](CHARACTER_VOICE.md).

```mermaid
flowchart LR
  R[Remote ESP32] <-->|TLS WebSocket| W[Cloudflare Worker]
  W <--> V[Private VPC Service binding]
  V <-->|Named tunnel over QUIC| P[PC voice bridge]
  P <-->|Microphone audio and conversation| G[Gemini Live]
  G -->|Response transcript| X[Resident XTTS on PC GPU]
  X -->|24 kHz cloned PCM| P
```

The robot uses the same stable Worker address wherever it connects to the
internet. No inbound router port is required. For the local route, the PC must stay awake with both
the Python service and Cloudflare tunnel running. That route uses a named
tunnel and Workers VPC Service, both named `esp32-companion-voice`, targeting
`127.0.0.1:8789` over QUIC. The previous Quick Tunnel was retired after live
voice checks. No purchased domain or rented GPU is involved; VPC is currently
free during beta, with normal Workers quotas still applying. See
[local configuration and evidence](WORKERS_VPC_VOICE.md) and
[Cloudflare VPC pricing](https://developers.cloudflare.com/workers-vpc/platform/pricing/).

### Start and activate the local route

During the December 10 desktop tests, XTTS retained roughly 2.4–2.7 GiB of
dedicated GPU memory between conversations. The former desktop controls
released the managed processes, reloaded the model in 25.1 seconds and restored
the VPC route. Allow additional time for network readiness.

Install/download the isolated voice runtime following [CHARACTER_VOICE.md](CHARACTER_VOICE.md).
The bridge also pins `aiohttp` in `tools/voice-bridge-requirements.txt`; it is already
present in this development PC's voice environment. The wrapper downloads and
hash-verifies the pinned Windows cloudflared binary if missing. It launches both
processes hidden, bound to loopback, with runtime files under
`%LOCALAPPDATA%/ESP32_Companion/voice-bridge/`.
Cold startup has a five-minute deadline and reports loading stages. For the
recommended startup order and OLED state meanings, see [connection recovery](CONNECTION_RECOVERY.md).

```powershell
uv pip install --python "$env:LOCALAPPDATA\ESP32_Companion\voice-preview\.venv\Scripts\python.exe" `
  -r .\tools\voice-bridge-requirements.txt
.\tools\voice_bridge.ps1 -Action start `
  -Profile .\private\characters\<character>\voice\voice_profile.json
.\tools\voice_bridge.ps1 -Action status
.\tools\voice_bridge.ps1 -Action activate `
  -Personality .\private\characters\<character>\system_prompt.txt
```

Activation selects the transport and updates this project's Worker secrets:
a public tunnel origin when applicable, a separate bridge credential, and the
private character instruction. The Worker
code must already be deployed and the bridge-capable firmware flashed. Updating
these secrets affects new sessions. The model weights and reference WAVs remain
on the PC; only the compact instruction is sent to Gemini.

While hosting locally, stay signed in and keep the PC awake. Run `start`
manually after each reboot. The named tunnel identity and Worker binding
survive a restart. Repeat `activate` only when changing the route or personality.

### Stop local hosting or change routes

Use `tools/voice_bridge.ps1 -Action stop` to stop the PC processes. This leaves
the Worker's route unchanged. If VPC is selected, switch the Worker back to the
verified Modal configuration before stopping the PC to keep cloud voice available.
The [Modal controls](MODAL_RUNBOOK.md) manage access to that cloud deployment.

Only use the following commands to remove the character instruction and
return new sessions to Google's native voice and the default personality.

```powershell
.\tools\voice_bridge.ps1 -Action deactivate
.\tools\voice_bridge.ps1 -Action stop
```

Route changes require no reflashing. Never overwrite the private token file
while a bridge is active.

## Persistent tunnel and private VPC transport

The manual Windows route uses a remotely managed named tunnel with
[Workers VPC](WORKERS_VPC_VOICE.md). The Worker reaches the loopback voice
service through a narrow VPC Service binding. The connector uses QUIC,
which requires outbound UDP 7844.

The following configuration and staging procedure describe the local route
and future replacements. The December 10 changeover deployed the candidate
binding, verified it, selected `VOICE_BRIDGE_TRANSPORT=vpc`, and completed a
three-turn public-path test including interruption and ticket replay rejection.
It retained the same Python/GPU process with no model reload. The previous Quick
connector was then retired and the updated supervisor resumed.

After creating a named tunnel and VPC Service and deploying the candidate
`VOICE_BRIDGE_VPC` binding, save its token in the ignored private directory.
Keep the token out of shell arguments and history. The optional
`private/voice-tunnel.json` selects the transport:

```json
{
  "schema_version": 1,
  "mode": "vpc",
  "worker_origin": "https://esp32-companion-control.stiener.workers.dev",
  "token_file": "voice-tunnel-token.txt"
}
```

The token field is a filename inside `private/`, not an inline credential or
arbitrary path. The VPC Service must target `127.0.0.1:8789`. A standard named
public tunnel can instead use `mode: "named"` and an `origin` field containing
its exact HTTPS hostname, replacing `worker_origin`. That alternative requires
a configured domain/hostname. With no `voice-tunnel.json`, the retained Quick
Tunnel behavior is the default for an unconfigured installation; this PC has
the explicit VPC configuration. Invalid private configuration fails closed;
it does not silently choose another transport.

To replace a connector while hosting locally, leave Python and cloudflared
running and stage the replacement with this command.

```powershell
.\tools\voice_bridge.ps1 -Action restart-tunnel `
  -Profile .\private\characters\<character>\voice\voice_profile.json -Port 8789
```

This keeps the healthy GPU process and old connector running. The new connector
uses the other loopback metrics port, 8790 or 8791. Within a bounded readiness
window it must pass both cloudflared `/ready` and the Worker's authenticated
candidate probe, with the expected voice pipeline. The old state remains intact
until these checks pass. Failure removes only the candidate and restores the
previous state. Success records both connectors. The new route still requires
explicit activation. The local logs are named
`tunnel-<metrics-port>.stdout.log` and `tunnel-<metrics-port>.stderr.log`.

After checking the candidate, run `activate` with the existing personality path.
VPC activation sets `VOICE_BRIDGE_TRANSPORT=vpc` and preserves the previous
public URL. The old connector is retired
by a later `-Action cleanup-tunnel`, only after activation succeeds, the candidate
remains healthy, and the shared voice service reports zero active sessions.
Activation itself never retires it, leaving time for the full voice check and
an explicit rollback while the old route still works. A failed cleanup check
retains the old connector. Retry cleanup manually once idle. Do not begin
another changeover while a previous live fallback remains.

No voice processing, microphone capture, or Gemini request occurs during these
health probes. They prove reachability, not full WebSocket/audio behavior; run
the existing conversation/interrupt check after activation. Returning to Quick
Tunnel is an explicit configuration change and staged replacement, rather than
an automatic fallback on a VPC failure.

## Transport and interruption on the local route

`POST /device/session` still authenticates the device and applies its admission
limit. The Worker creates the constrained Gemini token, with the private
personality locked into setup. It registers that token through authenticated
`POST /sessions` on the PC. The ESP32 receives a random one-use ticket, valid no
longer than 60 seconds, and the exact Worker `wss://.../device/voice` endpoint.
The PC alone receives the temporary Google token. Google's permanent API key
stays in Cloudflare.

The Worker proxies the WebSocket through the selected VPC Service binding with
a separate server credential. Its optional public transport retains the same
credential contract. The PC atomically consumes the ticket and connects to Gemini.
It forwards input audio and conversation messages, suppresses Gemini's native
audio, splits the response transcription into bounded XTTS passages, and emits
mono PCM16 at 24 kHz using the existing Gemini-shaped response protocol.

On accepted local speech during playback, the ESP32 immediately stops and clears
its speaker, then sends `{"voiceBridge":{"interrupt":true}}` before the next
microphone prefix. The PC cancels queued speech, closes the native generator at
its next yield, and discards old output. It emits exactly one completion boundary for
the interrupted turn and drops stale upstream output. The same Gemini connection
and conversation context continue. No remote acknowledgement is needed to stop
the physical speaker.

Native replies retain their 10-second allocation. Bridge replies allow 20 seconds
(960 KB of PSRAM); exceeding that limit closes the turn with an error rather than
silently cutting a sentence. Network text messages are capped at 64 KB. Worker
invocation URL logs and Python HTTP access logs are disabled because one-use
tickets travel in WebSocket query parameters. Service diagnostics omit speech
and credentials.

Response recovery uses a 12-second first-audio deadline after microphone EOF,
an 8-second gap limit without new PCM and a 25-second generation limit. These
deadlines do not shorten ASK NOW or cut off healthy buffered playback. Queue
wait is limited to 2 seconds and GPU computation to 8 seconds per text chunk.
Output-buffer waits are measured separately; a socket send is bounded to two
seconds so a slow client cannot falsely trigger a GPU-wide restart.
A stuck render marks the local service unhealthy and requires manual recovery.
A short queue timeout only rejects that request. No uncertain question is replayed.

New firmware subscribes after setup acknowledgement using
`{"voiceBridge":{"status":true}}`. Only subscribed clients receive bounded
`queued`/`synthesizing` status messages or an allowlisted error before closure.
The firmware accepts these only on its bridge route. Progress notices do not
reset response deadlines, and old clients continue without the extension.

## Checks and limits

```powershell
.\tools\worker.ps1 -Action test
.\tools\worker.ps1 -Action check
.\tools\test_voice_tunnel_config.ps1
python .\tools\check_cpp_policies.py
& "$env:LOCALAPPDATA\ESP32_Companion\voice-preview\.venv\Scripts\python.exe" `
  -m unittest discover -s tools -p test_voice_bridge.py
& "$env:LOCALAPPDATA\ESP32_Companion\voice-preview\.venv\Scripts\python.exe" `
  .\tools\check_character_bridge.py --barge --output .\private\bridge-check-new
```

The deployed check uses the existing synthetic "What is two plus two?" fixture,
never the computer microphone. It saves private WAVs/transcripts in a new output
folder, exercises interruption followed by another question, and checks ticket
replay rejection. Generate that fixture with `tools/make_audio_fixture.py` if it
is missing. Physical speaker quality and acoustic barge-in still require hardware
tests; a desktop protocol check cannot establish them.

There are at most ten open bridge sessions and one serialized GPU synthesis
worker with a bounded queue. This is admission control, **not a claim that ten
simultaneously speaking robots meet latency targets**. Shared-PC load, model
generation and network conditions affect response time. This adds local GPU
inference and transport to the existing Gemini path. XTTS uses no paid voice API;
Gemini and Cloudflare still use the account's existing quotas and terms.

The personality is a compact system instruction, not the source project's
Director, dynamic mood, locomotion, planner or persistent memory runtime.
