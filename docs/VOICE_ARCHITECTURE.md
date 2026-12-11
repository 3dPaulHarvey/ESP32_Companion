# Current robot voice architecture

Source-checked December 10, 2026. These diagrams describe the implemented cloned
voice mode. Operational commands are in [VOICE_BRIDGE.md](VOICE_BRIDGE.md).

**Gemini is the conversation model. XTTS on the Windows PC is the voice model.
Cloudflare connects the remote robots to that PC.** The ESP32 handles the physical
microphone, speaker, wake word, display and immediate interruption of playback.

## 1. Where everything runs

```mermaid
flowchart TB
    subgraph REMOTE["Robots in different buildings"]
        R["ESP32 robots<br/>Microphone, wake word, speaker, display"]
    end

    subgraph CF["Cloudflare"]
        W["Worker<br/>Device authentication, session tickets, WebSocket proxy"]
        L["Durable Object<br/>Shared admission limiter"]
        E["Quick Tunnel public endpoint<br/>Temporary address"]
        W -.-> L
        W <--> E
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
    E <-->|Tunnel traffic| C
    B <-->|Separate Gemini WebSocket per session| G
    W -.->|Create constrained session credentials| G
```

The double arrows show traffic direction, not who opens the connection.
`cloudflared` opens its connection outward from the PC; no inbound router port
is opened. The bridge opens its own connection to Google. The robots can be on
unrelated internet connections and always use the same Worker address:
`https://esp32-companion-control.stiener.workers.dev`.

| Component | Where it runs | Responsibility |
|---|---|---|
| ESP32 firmware | Each robot | Wake word, 16 kHz microphone capture, echo cancellation, local barge-in, 24 kHz playback, OLED state |
| Worker | Cloudflare | Authenticate admission, configure Gemini sessions, issue the robot's connection details, proxy its WebSocket |
| Admission limiter | Cloudflare Durable Object | Shared rolling limit of 10 requests/minute across `/device/check` and `/device/session` |
| Quick Tunnel connector | Windows PC, `cloudflared` | Connect the Cloudflare endpoint to the loopback Python service |
| Voice bridge | Windows PC, Python/aiohttp | Keep each conversation separate, relay microphone input, replace output audio, cancel interrupted speech |
| XTTS v2 | Same Python process, PC GPU | Generate raw cloned speech using the six private reference clips |
| Gemini Live | Google | Interpret input and produce character responses; configured model is `models/gemini-3.8-live` |
| Startup supervisor | Windows scheduled task and PowerShell | Start after sign-in, monitor the local processes, repair failures, update a changed tunnel address |

Workers AI, Whisper and a local conversational LLM are not part of this setup.

## 2. One spoken exchange

The two robot-to-bridge arrows below travel through the Worker and tunnel.
XTTS is shown separately to explain its role, but it lives inside the bridge's
Python process.

```mermaid
sequenceDiagram
    participant R as ESP32 robot
    participant B as PC voice bridge
    participant G as Gemini Live
    participant X as Local XTTS on GPU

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
adding local speech-synthesis work.

## 3. Personality and voice are separate inputs

```mermaid
flowchart LR
    P["Private character instruction file"] --> A["Activation command"]
    A --> S["Worker secret<br/>CHARACTER_SYSTEM_INSTRUCTION"]
    S --> G["Gemini session<br/>Character behavior and word choice"]
    G --> T["Response text"]
    T --> X["Local XTTS v2"]
    V["Six private voice recordings<br/>and synthesis settings"] --> X
    X --> O["Spoken character response"]
```

The instruction provides the extracted character's attitude, speech style and
behavior rules. It is locked into each new Gemini session. The voice recordings
condition XTTS locally; they are not uploaded to Google for voice cloning.

The current character uses a static instruction and context from the active
conversation. The source project's Director, dynamic mood system and persistent
memory are not running here. Its custom `demon_dsp.py` and `pitch_guard.py`
effects are also omitted, as requested.

## 4. How a robot gets connected

```mermaid
sequenceDiagram
    participant R as ESP32
    participant W as Cloudflare Worker
    participant G as Google APIs
    participant B as PC bridge via Tunnel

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
| Permanent Google API key | Worker secret; stays out of ESP32 firmware and the PC bridge |
| Temporary Gemini credential | Created by Worker, passed to the PC bridge, used in memory |
| Bridge credential | Worker secret and private PC file; authenticates Worker-to-PC requests |
| One-use connection ticket | Issued by bridge, passed through Worker to ESP32, consumed on connection |
| Character instruction | Private PC source file, Worker secret, then Gemini session setup |
| Voice references and model weights | PC storage and GPU/runtime memory |

Normal bridge operation does not save microphone audio or transcripts. Explicit
desktop diagnostic tools can save private test WAVs and transcripts. Access logs
that would record credential-bearing WebSocket URLs are disabled.

## 5. Talking over the robot

```mermaid
sequenceDiagram
    participant U as Person
    participant R as ESP32
    participant B as PC bridge via Cloudflare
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

## 6. Windows startup and recovery

```mermaid
flowchart TD
    LOGIN["Sign in to Windows"] --> TASK["Scheduled task starts after 20 seconds"]
    TASK --> SUP["Voice bridge supervisor<br/>Normal permissions under the existing Windows login"]
    SUP --> CHECK{"Local processes and health ready?"}
    CHECK -->|Yes| ACTIVE{"Current origin and personality<br/>have an activation receipt?"}
    ACTIVE -->|Yes| KEEP["Keep running components<br/>Check again in 5 seconds"]
    KEEP --> CHECK
    ACTIVE -->|No| UPDATE["Activate Worker configuration<br/>using the current tunnel address"]
    CHECK -->|Voice service failed| GPU["Restart Python and load XTTS<br/>Keep the existing tunnel"]
    CHECK -->|Tunnel failed| TUN["Start a replacement tunnel<br/>Keep the loaded voice model"]
    CHECK -->|Both missing| BOTH["Start Python and load XTTS<br/>Then create the tunnel"]
    GPU --> UPDATE
    TUN --> RESULT{"Tunnel created?"}
    BOTH --> RESULT
    RESULT -->|Yes| UPDATE
    UPDATE --> CHECK
    RESULT -->|Provisioning HTTP 429| BACKOFF["Persist a 5-minute local retry cooldown"]
    BACKOFF --> CHECK
    STOP["Manual stop or deactivate"] --> PAUSE["Pause automatic recovery"]
    PAUSE -->|Successful manual start or activate| SUP
```

This is the role of the Windows account: the scheduled task runs in the existing
user session with limited permissions. It is a sign-in trigger, not an action
that reboots the computer. The current setup requires that user to remain signed
in and the PC to stay awake. Before sign-in, there is no running voice host.

The supervisor checks local health and process identity; it does not prove
end-to-end cloud connectivity on every poll. A temporary tunnel's address can
change on replacement. Five minutes is our retry policy for provisioning 429s,
not a promise that Cloudflare's limit will have cleared by then. Other failed
recovery attempts use backoff up to 60 seconds.

## 7. Multiple robots and current boundaries

Each robot session gets its own bridge relay state and Gemini WebSocket, while
sharing the resident voice model and its synthesis queue. One GPU worker handles
one synthesis job at a time. The bridge allows at most ten open sessions; ten
simultaneous speakers have not been performance-tested.

The current prototype also shares one development device credential, personality
and admission bucket. There are no per-robot identities, character selectors or
durable conversation memories yet. Normal live sessions have a four-minute
absolute lifetime and a 30-second idle window. A reply has a 30-second response
deadline after input EOF; bridge audio is bounded to 20 seconds per reply.

If the PC voice route is unavailable, the wake word can still work locally, but
new session admission fails. Firmware cancels that capture, shows its retry
cooldown as WAIT, and later permits another attempt. It does not silently switch
to a different voice. A separate no-answer timeout can occur when input reaches
the model but no playable reply returns.

The firmware still supports the earlier native-voice mode: removing both bridge
settings makes new sessions connect directly to Gemini. That mode does not use
the PC voice host. The documented `deactivate` command also removes the character
instruction, restoring the default personality.

## Source map

| Area | Implementation |
|---|---|
| Worker admission and proxy | [index.js](../cloudflare-worker/src/index.js) |
| ESP32 session validation | [session_policy.h](../Source/esp32-companion/main/companion/session_policy.h) |
| ESP32 live conversation and interruption | [gemini_conversation.cc](../Source/esp32-companion/main/companion/gemini_conversation.cc) |
| Local bridge, per-session state and XTTS | [voice_bridge.py](../tools/voice_bridge.py) |
| Starting and activating the voice route | [voice_bridge.ps1](../tools/voice_bridge.ps1) |
| Windows task and recovery loop | [voice_bridge_supervisor.ps1](../tools/voice_bridge_supervisor.ps1) |
| Component reuse and retry rules | [voice_bridge_policy.ps1](../tools/voice_bridge_policy.ps1) |
| Test evidence and known limits | [TEST_LOG.md](TEST_LOG.md) |
