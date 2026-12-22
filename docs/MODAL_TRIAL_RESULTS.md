# Modal voice trial results

December 11, 2026. **A10 is active for the PC-independent trial.** The Windows
voice service and tunnel are stopped and their supervisor is persistently
paused. The production route passed a reply/interruption/recovery check in
that state, and the user confirmed clear voice, conversation and interruption
on the physical robot.

Both bounded model-only GPU benchmarks completed. Cloud GPUs generated these
fixtures somewhat faster, but the full conversation route was not faster in
the three-session comparison. A10 is selected because its observed conversation
performance is comparable at about half the L40S GPU rate.

## Same voice and conversation behavior

All candidates use the same private reference recordings, pinned XTTS v2 model
revision `6c2b0d75eae4b7047358e3b6bd9325f857d43f77`, native streaming with chunk
size 10, 50-character opening chunks, later chunks capped at 90 characters,
and Demon tone effects at -8 dB. The pitch guard remains disabled. PyTorch and
torchaudio are 2.7.1/cu128 on all machines; the TTS, transformer, NumPy and effect
versions match. Windows uses Python 3.12.10 and Modal uses Linux/Python 3.12.16.
These are closely matched software configurations, not identical operating
systems or CPUs.

Gemini Live still handles the user's audio and conversation. Cloudflare still
owns device admission, Google credentials and the private character instruction.
Modal replaces both the Windows Gemini bridge and its XTTS GPU process. The
ESP32 still owns microphone capture, wake detection, local echo handling,
interruption detection, speaker playback and its cached connection phrase.
This trial requires no ESP32 firmware change.

```mermaid
flowchart LR
    R[Remote ESP32] <-->|TLS WebSocket| W[Existing Cloudflare Worker]
    W <-->|Proxy authenticated HTTPS / WebSocket| M[Modal bridge + XTTS GPU]
    M <-->|User audio / response text| G[Gemini Live]
    W -. Local rollback route .-> V[Private VPC + named tunnel]
    V -.-> P[Windows bridge + RTX 5070 Ti]
    P -.-> G
    C[Bounded Modal CPU warm controller] -->|Authenticated health checks| M
```

The selected Modal route needs neither the PC nor its Cloudflare Tunnel. The
existing local deployment remains available for rollback; the diagram does not
mean every request is sent to both backends.

## Model-only measurements

The local baseline used the exact same production `ResidentVoice` adapter and
fixed public text fixtures as the cloud GPU benchmark. Model-only first PCM is
the time from a synthesis request to its first audio bytes; it excludes Gemini,
Cloudflare, network transport and the physical speaker.

| Measurement | Local RTX 5070 Ti | Modal A10 allocation (A10G) | Modal L40S |
|---|---:|---:|---:|
| Measured short/character samples | 2 / 2 | 27 / 27 | 27 / 27 |
| Short first PCM, median | 0.217 s | 0.179 s | 0.167 s |
| Character first PCM, median | 0.210 s | 0.176 s | 0.166 s |
| Short generation, median | 1.519 s | 1.257 s | 1.168 s |
| Character generation, median | 3.238 s | 2.722 s | 2.461 s |
| Short real-time factor | 0.477 | 0.395 | 0.367 |
| Character real-time factor | 0.482 | 0.405 | 0.367 |

Local short output was 3.181 seconds of audio; character output was 6.712
seconds. A real-time factor below one means generation is faster than playback.
The local model-only window lasted 96.722 seconds including a 33.696-second
load. Its requested maximum was 120 seconds. Both native cancellation checks
recovered, with the next turn's first PCM about 0.210 seconds after cancellation.
The two-request test completed both requests through the existing serial GPU
queue. It does not establish ten-robot simultaneous synthesis capacity.

The requested A10 function reported an **NVIDIA A10G**, while its separate web
bridge cold probe reported NVIDIA A10. The requested L40S reported NVIDIA L40S.
All measured fixture audio durations matched the local baseline and all measured
PCM clipping counts were zero. The cloud model-only median first PCM was
16–18% lower on A10G and 21–23% lower on L40S than this local sample. That is
about 34–50 milliseconds saved before network transport. L40S improved on
A10G by only 10.5–11.9 milliseconds for first PCM and 0.089–0.261 seconds for
full generation. These observations compare the configured deployments, not
GPU silicon in isolation; the local sample was much smaller.

The A10G run lasted 856.447 seconds and L40S lasted 856.325 seconds: about 14.3
minutes each, within the requested 880-second window and 900-second hard call
timeout. Loading inside those runs took 48.728 and 43.444 seconds respectively.
Each produced 54 measured rows, passed two native cancellation/recovery checks,
and completed both requests in the concurrent queue check. Cancellation to the
following turn's first PCM was about 0.183 seconds on A10G and 0.172–0.175
seconds on L40S. Container scheduling and image startup before function entry
are additional to these run windows.

## Conversation route measurements

Each completed route check used three fresh sessions. Each session contained
a spoken-input reply, an explicitly interrupted reply, and a recovery reply.
The same 2.410-second input fixture was used without opening a microphone.
First PCM is measured from input EOF, with audio received concurrently during
input upload. No first reply in these completed checks arrived before EOF.

| Median, unless a range is shown | Local PC route | Modal A10 route | Modal L40S route |
|---|---:|---:|---:|
| Completed sessions | 3 / 3 | 3 / 3 | 3 / 3 |
| Fresh session ready | 1.172 s | 2.562 s | 3.703 s |
| First reply PCM after input EOF | 0.562 s | 0.734 s | 0.875 s |
| First reply PCM range | 0.516–0.719 s | 0.469–3.000 s | 0.609–0.922 s |
| Interrupt acknowledgment | 0.047 s | 0.203 s | 0.359 s |
| Recovery reply first PCM | 0.531 s | 0.562 s | 0.984 s |
| Reused-ticket rejection | HTTP 401 in all 3 | HTTP 401 in all 3 | HTTP 401 in all 3 |

The completed A10 route was 0.172 seconds slower at median first-reply PCM,
1.390 seconds slower at fresh session setup, and 0.156 seconds slower at remote
interrupt acknowledgment than the local path in this small sample. These are
observed differences, not stable latency guarantees. Gemini output text and
length varied, so full-generation/turn-complete durations across these route
trials are not controlled inference comparisons. The ESP32 cuts speaker output
locally on interruption; remote acknowledgment is not a measurement of how long
the physical speaker continues playing.

The route checks exclude the ESP32's audio prebuffer, microphone detection,
speaker, acoustic quality, and real room barge-in. The subsequent physical check
is recorded separately below.

After activating A10, the Windows voice and tunnel processes were stopped and
the local supervisor left paused. A separate production-path check completed
all three turns in one session: first reply PCM 0.500 seconds, interrupt
acknowledgment 0.218 seconds, and recovery first PCM 0.484 seconds. Reusing its
consumed ticket returned HTTP 401. The test client still ran on the PC, but
neither hosting nor inference used the stopped PC services. This establishes
software hosting independence; it is not a report that the computer was
physically powered off or that a human heard the robot's speaker.

The physical ESP32 greeting then passed with the PC hosting processes still
stopped: 308,352 bytes of 24 kHz PCM, 154,176 played samples, 6.424 seconds of
audio, zero clipped samples, acknowledged normal close, and return to READY.
The user separately confirmed clear voice, continued conversation and successful
interruption. No firmware change was needed. The PC itself remained powered on
for the diagnostic client; its GPU bridge and tunnel were not serving the robot.

## Cold starts and memory

Both deployed bridge endpoints were ready within approximately 47 seconds of
the cold-probe operation, separate from the warm synthesis comparisons. The
saved HTTP timings are nearly identical (46.515/46.516 seconds), but their
per-endpoint versus shared parallel-timer provenance could not be confirmed.
They should not be used to rank cold-start speed. The following model-loading
times are independently reported from inside each container:

| Measurement | A10 bridge | L40S bridge |
|---|---:|---:|
| Model loading inside container | 42.022 s | 40.723 s |
| Resident PyTorch allocated memory | 1,831 MiB | 1,831 MiB |
| Resident PyTorch reserved memory | 1,922 MiB | 1,922 MiB |

The local baseline reports the same tensor allocation/reservation. Those
counters exclude driver/context allocations; earlier Windows measurements of
the full voice process tree were roughly 2.4–2.7 GiB. Moving the bridge to Modal
and stopping the local voice service releases that PC allocation.

A roughly 47-second observed cold-readiness window is longer than the robot's current admission
and first-answer deadlines. Scale-to-zero therefore cannot be presented as
instant, always-ready service. The CPU warm controller provides a bounded
15/30-minute testing window and runs entirely in Modal. Its fixed expiry
includes startup time. After it ends, ordinary traffic may keep the GPU active,
but without traffic the GPU is eligible to scale to zero. It does not leave a
persistent minimum-container override behind. See [the runbook](MODAL_RUNBOOK.md).

## Cost and candidate choice

The account was configured to a $30 gross monthly usage limit with the default
$0 net spend allowance after its monthly credit. The trial creates no persistent
Modal Volume. Proxy authentication rejects unauthenticated requests before they
can wake the GPU. These controls do not make a continuously warm GPU free.

At the published base GPU rates, A10 is $0.99/hour and L40S is $1.9908/hour.
Fifteen minutes of each is about $0.745 GPU-only, before CPU, RAM, startup,
additional bridge/route checks and warm windows. Actual trial cost must be read
from Modal billing; this is not an invoice estimate for every action performed.
[Modal pricing](https://modal.com/pricing).

The latest billing snapshot, saved **December 11 at 12:23:01 a.m. Pacific
(08:23:01 UTC)**, showed about **$1.52 metered and $0 billed**, with $0 in Volume
charges. This includes the wider trial's builds, model tests, bridge checks and
warm allocation, not just the two GPU windows. It is a live, reconciling usage
snapshot, not a final invoice; further warm time or conversations add usage.

A10 is active for the trial: all three routes completed the same three-session
reply/interruption/recovery checks, and L40S did not improve the observed route
latencies. Its 10.5–11.9-millisecond model-only first-audio advantage over A10G
does not justify roughly twice the GPU rate for this trial, particularly when
network and Gemini time dominate the route. This is a practical selection for the
current trial, not proof that A10 is faster across arbitrary loads or locations.
The main cloud benefit is PC independence, not a demonstrated speedup.

Desktop **Modal Voice Warm** starts a bounded 15-minute A10 window, or reuses
the already-recorded active window. **Modal Voice Status** reads cloud job and
container status without waking the GPU. The verified trial window was set to
expire at **12:26:58 a.m. Pacific on December 11**; there is no automatic 24/7
warming. The cloud job continues if the shortcut window closes or the PC turns
off. After expiry, a later idle cold start still requires warmup.

## Private evidence

Reports remain ignored and private; no transcripts or reference recordings are
copied into this document:

- `private/modal/local-5070ti-20261211-01/report.json`
- `private/characters/azmo/modal-baseline-route-20261211-03/report.json`
- `private/characters/azmo/modal-a10-route-20261211-02/report.json`
- `private/modal/a10-cold-probe.json`
- `private/modal/l40s-cold-probe.json`
- `private/modal/a10-trial-20261211-02/report.json`
- `private/modal/l40s-trial-20261211-01/report.json`
- `private/characters/azmo/modal-l40s-route-20261211-01/report.json`
- `private/characters/azmo/modal-a10-pc-stopped-20261211-01/report.json`
- `logs/modal-a10-pc-off-playback-20261211-summary.log`
- `private/modal/billing-after-trials-20261211.json`
