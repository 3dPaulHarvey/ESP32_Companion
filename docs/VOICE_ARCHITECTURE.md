# Current robot voice architecture

Updated December 14, 2026. **Gemini Live handles conversation and XTTS generates
the cloned voice.** The robot wakes the Modal A10 bridge on demand over Wi-Fi.
The optional [Modal controls](MODAL_RUNBOOK.md) are in **ESP32 Voice Server**
on the Windows desktop. The [December 11 trial](MODAL_TRIAL_RESULTS.md)
passed reply, interruption and recovery checks with PC hosting stopped.
The user confirmed clear robot voice, conversation and interruption.
The ESP32 handles the physical
microphone, speaker, wake word, display and immediate interruption of playback.

```mermaid
flowchart LR
    R[Remote ESP32] <-->|Same device protocol| W[Cloudflare Worker]
    W <-->|Proxy authenticated HTTPS / WebSocket| M[Modal A10: bridge + XTTS]
    M <--> G[Gemini Live]
    C[Optional warm controller for tests] -.->|Health checks| M
    W -. Local rollback .-> P[Workers VPC / named tunnel / Windows bridge]
    P -.-> G
```

Modal can release the GPU after 60 seconds idle. In [field mode](ESP32_FIELD_MODE.md)
the ESP32 prepares the service at boot and on voice demand. A separate controller
can keep it warm for a 15- or 30-minute test. The Windows route below remains
available for manual rollback. Conversation, personality and device interruption
responsibilities remain the same with either bridge host.

## 1. Local deployment retained for rollback

```mermaid
flowchart TB
    subgraph REMOTE["Robots in different buildings"]
        R["ESP32 robots<br/>Microphone, wake word, speaker, display"]
    end

    subgraph CF["Cloudflare"]
        W["Worker<br/>Device authentication, session tickets, WebSocket proxy"]
        L["Durable Object<br/>Shared admission limiter"]
        VPC["Workers VPC Service binding<br/>Private 127.0.0.1:8789 target"]
        E["Named Cloudflare Tunnel<br/>Persistent identity"]
        W -.-> L
        W <--> VPC
        VPC <--> E
    end

    subgraph PC["Your Windows PC"]
        C["cloudflared process<br/>Creates an outbound tunnel connection"]
        subgraph PY["One Python voice-service process"]
            B["Voice bridge<br/>Listens on 127.0.0.1:8789"]
            X["Resident XTTS v2<br/>Cloned speech on the GPU"]
            B -->|Response text| X
            X -->|Cloned PCM audio| B
        end
        V["Private reference recordings<br/>and voice settings"]
        C <--> B
        V -.->|Loaded locally| X
    end

    G["Google Gemini Live<br/>Listening, conversation and answers"]
    R <-->|Encrypted internet connection| W
    E <-->|Encrypted QUIC tunnel| C
    B <-->|Separate Gemini WebSocket per session| G
    W -.->|Create constrained session credentials| G
```

The double arrows show traffic direction, not who opens the connection.
`cloudflared` opens its connection outward from the PC; no inbound router port
is opened. The bridge opens its own connection to Google. The robots can be on
unrelated internet connections and always use the same Worker address:
`https://esp32-companion-control.stiener.workers.dev`.

The local route uses Workers VPC; the previous temporary Quick Tunnel has been retired.
The named tunnel and narrow VPC Service are both named `esp32-companion-voice`.
That local route needs no purchased domain or rented GPU. VPC is free during its open beta,
subject to normal Workers usage limits; that is not a promise of permanent free
pricing. [Deployed VPC details and checks](WORKERS_VPC_VOICE.md).

| Component | Where it runs | Responsibility |
|---|---|---|
| ESP32 firmware | Each robot | Wake word, 16 kHz microphone capture, echo cancellation, local barge-in, 24 kHz playback, OLED state |
| Worker | Cloudflare | Authenticate admission, configure Gemini sessions, issue the robot's connection details, proxy its WebSocket |
| Admission limiter | Cloudflare Durable Object | Shared rolling limit of 10 requests/minute across `/device/check` and `/device/session` |
| Workers VPC Service | Cloudflare | Route the Worker's authenticated HTTP/WebSocket requests to one private host and port through the named tunnel |
| Named Tunnel connector | Windows PC, `cloudflared` | Maintain outbound QUIC connections and reach the loopback Python service |
| Voice bridge | Modal A10 or manual Windows rollback, Python/aiohttp | Keep each conversation separate, relay microphone input, replace output audio, cancel interrupted speech |
| XTTS v2 and voice effects | Same Python process, selected GPU/CPU | Stream cloned speech using the six private reference clips; pitch guard/demon DSP remain optional full-passage modes |
| Gemini Live | Google | Interpret input and produce character responses; configured model is `models/gemini-3.8-live` |
| Readiness coordinator | Cloudflare Durable Object | Combine concurrent requests to prepare the voice service before question capture |

Workers AI, Whisper and a local conversational LLM are not part of this setup.

## 2. One spoken exchange

The two robot-to-bridge arrows below travel through the Worker and selected transport.
XTTS is shown separately to explain its role, but it lives inside the bridge's
Python process.

```mermaid
sequenceDiagram
    participant R as ESP32 robot
    participant B as Voice bridge (Modal or PC)
    participant G as Gemini Live
    participant X as XTTS on selected GPU

    Note over R: Wake word detected locally
    R->>B: Microphone audio, 16 kHz PCM
    B->>G: Forward microphone audio
    R->>B: End of input audio stream
    B->>G: Forward end of input
    G-->>B: Native audio and response transcription
    Note over B: Discard Google's native audio
    par Clone the response
        loop Bounded passages of response text
            B->>X: Synthesize response text
            X-->>B: Cloned voice, 24 kHz PCM
            B-->>R: Stream cloned audio through Cloudflare
            Note over R: Play through the robot speaker
        end
    and Google finishes its turn
        G-->>B: Google turn complete
    end
    Note over B: Wait for both Google completion and all cloned audio to be sent
    B-->>R: Turn completion boundary
```

Google completion can arrive while XTTS is still working. The bridge holds the
robot's completion boundary until both are done. Gemini still generates its
native audio; our bridge replaces that audio using the response transcription.
This retains the existing live-audio input and conversation protocol while
adding cloned speech-synthesis work.

## 3. Personality and voice are separate inputs

```mermaid
flowchart LR
    P["Private character instruction file"] --> A["Activation command"]
    A --> S["Worker secret<br/>CHARACTER_SYSTEM_INSTRUCTION"]
    S --> G["Gemini session<br/>Character behavior and word choice"]
    G --> T["Response text"]
    T --> X["XTTS v2 on selected backend"]
    V["Six private voice recordings<br/>and synthesis settings"] --> X
    X --> E["Streaming Demon tone and limiter<br/>Full-passage guard/DSP optional"]
    E --> O["Spoken character response"]
```

The instruction provides the extracted character's attitude, speech style and
behavior rules. It is locked into each new Gemini session. The voice recordings
condition XTTS on the selected backend; they are not uploaded to Google for voice cloning.

The current character uses a static instruction and context from the active
conversation. The source project's Director, dynamic mood system and persistent
memory are not running here. The completed upstream upload supplied `demon_dsp.py`
and `pitch_guard.py`; their isolated audio kernels are now integrated. The current
private profile uses native streaming with the inexpensive Demon tone subset to
retain low first-audio latency. Pitch
guard remains a full-passage fallback; demon DSP remains optional because it
substantially changes timbre and average level. [Modes and evidence](CHARACTER_VOICE.md),
[streaming and cached phrases](VOICE_LATENCY.md).

## 4. How a robot gets connected

```mermaid
sequenceDiagram
    participant R as ESP32
    participant W as Cloudflare Worker
    participant G as Google APIs
    participant B as Selected bridge via Cloudflare

    opt Voice service needs preparation
        R->>W: POST /device/prepare with device credential
        W->>B: Check readiness
        W-->>R: Report warming until ready
    end
    R->>W: POST /device/session with device credential
    Note over W: Authenticate and check shared admission limit
    W->>G: Request one-use token with model and personality locked
    G-->>W: Temporary Gemini credential
    W->>B: POST /sessions with temporary credential and bridge authentication
    B-->>W: One-use bridge ticket
    W-->>R: Ticket and stable Worker WebSocket address
    R->>W: Open /device/voice using ticket
    W->>B: Forward upgrade with separate bridge authentication
    Note over B: Validate and consume ticket
    B->>G: Open Gemini Live connection using temporary credential
    B-->>R: Complete connection through Worker
    R->>B: Gemini-shaped setup and audio messages
```

The Google participant represents its token and live endpoints; the token API
and live WebSocket are different routes on Google's service. Bridge tickets are
valid for at most 60 seconds and can be consumed only once.

| Credential or private input | Storage and use |
|---|---|
| Device credential | ESP32 NVS and Worker secret; an ignored local development copy supports test tools |
| Permanent Google API key | Worker secret; stays out of ESP32 firmware and either bridge host |
| Temporary Gemini credential | Created by Worker, passed to the selected bridge, used in memory |
| Bridge credential | Worker secret plus Modal Secret or private PC file; authenticates Worker-to-bridge requests |
| Modal proxy credential | Worker/controller secrets and ignored development copy; authenticates requests before waking the GPU |
| One-use connection ticket | Issued by bridge, passed through Worker to ESP32, consumed on connection |
| Character instruction | Private PC source file, Worker secret, then Gemini session setup |
| Voice references and model weights | Private Modal file mounts/image and GPU runtime; local PC copies retained for rollback |

Normal bridge operation does not save microphone audio or transcripts. Explicit
desktop diagnostic tools can save private test WAVs and transcripts. Access logs
that would record credential-bearing WebSocket URLs are disabled.

## 5. Talking over the robot

```mermaid
sequenceDiagram
    participant U as Person
    participant R as ESP32
    participant B as Selected bridge via Cloudflare
    participant X as XTTS GPU worker
    participant G as Gemini Live

    U->>R: Speak while the robot is talking
    Note over R: Detect speech with echo cancellation
    Note over R: Stop and clear the speaker immediately
    R->>B: Explicit voiceBridge interrupt event
    B->>X: Cancel queued speech jobs
    Note over X: An already-running GPU call may finish
    Note over B: Discard results from the canceled reply
    opt Old turn has no completion boundary yet
        B-->>R: Interrupted and turn complete
    end
    R->>B: New microphone prefix, then end of input
    B->>G: Continue input on the same Gemini connection
    G-->>B: Next response
    Note over B,R: Synthesize and stream the next cloned reply
```

The physical speaker stops locally before any network acknowledgement. The
bridge ensures the interrupted turn has only one completion boundary and that
late audio from canceled synthesis cannot become the next reply.

## 6. Manual Windows rollback

The Windows sign-in task has been uninstalled. Neither the local bridge nor
the tunnel starts automatically. Follow the [local rollback procedure](VOICE_BRIDGE.md)
only when moving voice hosting back to the PC. Keep the PC awake and stay
signed in while hosting. Start the bridge manually after any restart.

The local tools check the model, connector and authenticated Worker-to-VPC
health path. A full voice test checks the conversation itself. Reconnecting
the named tunnel preserves its identity and binding. The [December 10
changeover](WORKERS_VPC_VOICE.md) kept the loaded GPU process running through
the connector replacement.

The retained Quick Tunnel mode is historical/optional. Only that mode uses a
five-minute local cooldown after provisioning HTTP 429, and its address can
change on replacement. Five minutes is our retry policy, not a promised
Cloudflare reset. It is no longer the active route.

## 7. Multiple robots and current boundaries

Each robot session gets its own bridge relay state and Gemini WebSocket, while
sharing the resident voice model and its synthesis queue. One GPU worker handles
one synthesis job at a time. The bridge allows at most ten open sessions; ten
simultaneous speakers have not been performance-tested.

The current prototype also shares one development device credential, personality
and admission bucket. There are no per-robot identities, character selectors or
durable conversation memories yet. Normal live sessions have a four-minute
absolute lifetime and a 30-second idle window. After input EOF, response monitoring
allows 12 seconds for first audio, 8 seconds without further PCM progress and
25 seconds for generation. Healthy completed playback is separate; bridge audio
is bounded to 20 seconds per reply. ASK NOW capture timings are unchanged.

The wake word still works locally when the voice service is unavailable. A
preparation failure displays VOICE OFFLINE before question capture starts.
If session admission fails later, firmware cancels capture and displays WAIT.
After the countdown, use a fresh wake. A separate no-answer timeout can occur
when input reaches the model but no playable reply returns.

The firmware still supports the earlier native-voice mode: the documented
`deactivate` command removes the bridge URL, token and selected transport so new
sessions connect directly to Gemini. An inactive VPC binding alone does not
select cloned voice. Deactivation also removes the character instruction,
restoring the default personality; that mode does not use the PC voice host.

## Source map

| Area | Implementation |
|---|---|
| Worker admission and proxy | [index.js](../cloudflare-worker/src/index.js) |
| ESP32 session validation | [session_policy.h](../Source/esp32-companion/main/companion/session_policy.h) |
| ESP32 live conversation and interruption | [gemini_conversation.cc](../Source/esp32-companion/main/companion/gemini_conversation.cc) |
| Local bridge, per-session state and XTTS | [voice_bridge.py](../tools/voice_bridge.py) |
| Modal packaging and runtime | [modal_voice_app.py](../tools/modal_voice_app.py), [modal_voice_runtime.py](../tools/modal_voice_runtime.py) |
| Bounded cloud warm controller | [modal_voice_warm.py](../tools/modal_voice_warm.py) |
| On-demand cloud controls | [modal_voice_control.ps1](../tools/modal_voice_control.ps1) |
| Manual Windows startup and activation | [voice_bridge.ps1](../tools/voice_bridge.ps1) |
| Component reuse and retry rules | [voice_bridge_policy.ps1](../tools/voice_bridge_policy.ps1) |
| Test evidence and known limits | [TEST_LOG.md](TEST_LOG.md) |
