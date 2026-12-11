# Cloned voice on the ESP32

See [the current architecture diagrams](VOICE_ARCHITECTURE.md) for deployment,
audio flow, personality, session admission, interruption and Windows recovery.

This experiment keeps Gemini Live as the conversation model and audio-input
service. The existing ESP32 microphone, wake word, echo cancellation, speaker and
local interruption detection remain in use. A resident XTTS v2 model on the PC
generates the character's voice from private reference recordings. The original
pack's DSP and pitch-guard effects are deliberately omitted.

```mermaid
flowchart LR
  R[Remote ESP32] <-->|TLS WebSocket| W[Cloudflare Worker]
  W <-->|Authenticated tunnel| P[PC voice bridge]
  P <-->|Microphone audio and conversation| G[Gemini Live]
  G -->|Response transcript| X[Resident XTTS on PC GPU]
  X -->|24 kHz cloned PCM| P
```

The robot uses the same stable Worker address wherever it connects to the
internet. No inbound router port is required. The PC must stay awake with both
the Python service and Cloudflare tunnel running. The quick tunnel is a free
development connection; its hostname changes when restarted and has no uptime
guarantee. See [Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/).

## Start and activate

Install/download the isolated voice runtime following [CHARACTER_VOICE.md](CHARACTER_VOICE.md).
The bridge also pins `aiohttp` in `tools/voice-bridge-requirements.txt`; it is already
present in this development PC's voice environment. The wrapper downloads and
hash-verifies the pinned Windows cloudflared binary if missing. It launches both
processes hidden, bound to loopback, with runtime files under
`%LOCALAPPDATA%/ESP32_Companion/voice-bridge/`.

```powershell
uv pip install --python "$env:LOCALAPPDATA\ESP32_Companion\voice-preview\.venv\Scripts\python.exe" `
  -r .\tools\voice-bridge-requirements.txt
.\tools\voice_bridge.ps1 -Action start `
  -Profile .\private\characters\<character>\voice\voice_profile.json
.\tools\voice_bridge.ps1 -Action status
.\tools\voice_bridge.ps1 -Action activate `
  -Personality .\private\characters\<character>\system_prompt.txt
```

Activation updates three secrets on this project's Worker: the tunnel origin,
a separate bridge credential, and the private character instruction. The Worker
code must already be deployed and the bridge-capable firmware flashed. Updating
these secrets affects new sessions. The model weights and reference WAVs remain
on the PC; only the compact instruction is sent to Gemini.

For automatic recovery after this Windows user logs in, install the optional
supervisor. When the existing pair is healthy and its origin has already been
activated, `-AdoptRunningPair` adopts it without restarting services or updating
the Worker:

```powershell
.\tools\voice_bridge_supervisor.ps1 -Action install `
  -Profile .\private\characters\<character>\voice\voice_profile.json `
  -Personality .\private\characters\<character>\system_prompt.txt -AdoptRunningPair
Start-ScheduledTask -TaskName 'ESP32 Companion Voice Bridge'
.\tools\voice_bridge_supervisor.ps1 -Action status
```

The task runs hidden with this user's limited interactive permissions, starts
20 seconds after logon, and remains independent of the coding app. It monitors
the local health endpoint and the two managed processes; it sends no periodic
Gemini requests. If a process exits, it repairs that component while retaining
the other healthy process. A newly created tunnel updates the Worker's origin;
a Python restart reuses the existing tunnel. Failed recovery attempts back off
up to 60 seconds. A provisioning HTTP 429 pauses new tunnel attempts for five
minutes while retaining the loaded voice model. This is our retry policy, not
a promised provider reset time, and survives supervisor restarts.
Runtime configuration contains file paths and the port, not tokens;
the supervisor reads the existing private credential files when needed. This
still requires the PC to stay awake and this user to be logged in.

Without the supervisor, run `start` and `activate` again after a reboot because
the quick-tunnel origin changes. To return new sessions to the default friendly
personality and Google's native voice:

```powershell
.\tools\voice_bridge.ps1 -Action deactivate
.\tools\voice_bridge.ps1 -Action stop
```

Stopping the local service alone leaves bridge mode configured, so new sessions
fail rather than silently speaking in a different voice. Reflashing is unnecessary
to switch modes. Never overwrite the private token file while a bridge is active.
Manual `stop` or `deactivate` pauses the supervisor, preventing it from undoing
that choice. A successful manual `start` or `activate` resumes supervision.
Use `voice_bridge_supervisor.ps1 -Action uninstall` to remove the logon task;
this leaves the Worker's voice configuration unchanged. Supervisor state and
transition logs are stored alongside the service logs in the runtime directory.

## Transport and interruption

`POST /device/session` still authenticates the device and applies its admission
limit. The Worker creates the constrained Gemini token, with the private
personality locked into setup. It registers that token through authenticated
`POST /sessions` on the PC. The ESP32 receives a random one-use ticket, valid no
longer than 60 seconds, and the exact Worker `wss://.../device/voice` endpoint.
The PC alone receives the temporary Google token. Google's permanent API key
stays in Cloudflare.

The Worker proxies the WebSocket to the configured origin with a separate
server credential. The PC atomically consumes the ticket and connects to Gemini.
It forwards input audio and conversation messages, suppresses Gemini's native
audio, splits the response transcription into bounded XTTS passages, and emits
mono PCM16 at 24 kHz using the existing Gemini-shaped response protocol.

On accepted local speech during playback, the ESP32 immediately stops and clears
its speaker, then sends `{"voiceBridge":{"interrupt":true}}` before the next
microphone prefix. The PC cancels queued speech and discards results from an
already-running GPU inference. It emits exactly one completion boundary for
the interrupted turn and drops stale upstream output. The same Gemini connection
and conversation context continue. No remote acknowledgement is needed to stop
the physical speaker.

Native replies retain their 10-second allocation. Bridge replies allow 20 seconds
(960 KB of PSRAM); exceeding that limit closes the turn with an error rather than
silently cutting a sentence. Network text messages are capped at 64 KB. Worker
invocation URL logs and Python HTTP access logs are disabled because one-use
tickets travel in WebSocket query parameters. Service diagnostics omit speech
and credentials.

## Checks and limits

```powershell
.\tools\worker.ps1 -Action test
.\tools\worker.ps1 -Action check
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
