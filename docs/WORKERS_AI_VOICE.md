# Workers AI voice option

Reviewed **December 10, 2026**. This is a migration design, not a deployed
provider change. The working XTTS clone remains the current voice.

Using Workers AI for a **preset voice trial is a modest change** to our speech
adapter. Removing the Windows PC entirely is a larger backend migration because
the PC currently manages Gemini Live, conversation state and interruption as
well as synthesizing audio. The ESP32 can keep its existing protocol in either
case.

## Voice and free allowance

Cloudflare currently lists Aura-1, Aura-2 English/Spanish and MeloTTS for TTS.
Aura exposes named speakers, with no reference-recording or custom-clone input
in its published API. We did not find an XTTS deployment option in the hosted
catalog. **Workers AI would preserve our Gemini character instructions, but
would replace the sound of our Azmo clone with a preset voice.**
[Catalog](https://developers.cloudflare.com/workers-ai/models/),
[Aura-2 parameters](https://developers.cloudflare.com/workers-ai/models/aura-2-en/).

Workers AI includes **10,000 neurons/day**, shared across this account's model
usage. Free-plan requests fail after the allowance is exhausted; it resets at
00:00 UTC. These estimates allocate the entire allowance to TTS:

| Model | Neurons / 1,000 input characters | Approximate free characters/day | Paid usage rate |
|---|---:|---:|---:|
| Aura-1 | 1,363.64 | 7,333 | $0.015 / 1,000 characters |
| Aura-2 English or Spanish | 2,727.27 | 3,667 | $0.030 / 1,000 characters |

At an illustrative 200 characters per answer, that is about **36 Aura-1 or
18 Aura-2 answers/day total**, shared among all robots, before other AI usage.
The arithmetic is `10,000 / neurons_per_1000_chars * 1,000`; these are budget
estimates, not latency or capacity promises.
[Workers AI pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/).

Going beyond the free allowance requires Workers Paid, starting at **$5/month**,
plus applicable usage. Worker execution, Durable Objects and Gemini have their
own limits and charges. No paid plan has been enabled by this design.
[Workers pricing](https://developers.cloudflare.com/workers/platform/pricing/).

MeloTTS has a tempting old price, but its model page marks it **deprecated
November 20, 2026**. Its continued presence in the pricing table is not a reason
to build a new dependency on it.
[MeloTTS model status](https://developers.cloudflare.com/workers-ai/models/melotts/).

## Small first experiment: replace synthesis only

```mermaid
flowchart LR
    ESP[ESP32 microphone and speaker] <-->|Existing WebSocket| W[Current Worker]
    W <-->|Current tunnel| PC[PC conversation bridge]
    PC <-->|Audio input and reply text| G[Gemini Live and personality]
    PC -->|Text chunks| T[Authenticated TTS route in Worker]
    T -->|AI binding| A[Workers AI Aura]
    A -->|Audio stream| T
    T -->|24 kHz PCM| PC
```

The current bridge in [voice_bridge.py](../tools/voice_bridge.py) suppresses
Gemini's native audio and turns its output transcription into short TTS chunks.
Introduce a provider interface alongside XTTS: text in, mono signed 16-bit
24 kHz PCM out. Keep XTTS selectable for an immediate voice comparison and
rollback. The new provider sends chunks to a restricted Worker route, which
uses `env.AI.run()` through an AI binding; Cloudflare account credentials never
go on the robot. Even development calls use real remote inference and consume
the allowance.
[AI bindings](https://developers.cloudflare.com/workers-ai/configuration/bindings/).

Request Aura with `encoding: "linear16"`, `container: "none"` and
`sample_rate: 24000`. This targets our existing playback format without an ESP32
MP3 decoder. Deepgram documents headerless PCM and 24 kHz output. Cloudflare's
model page exposes those controls and a streamed response, but its generic
output description still says MPEG: verify the returned bytes, sample rate and
stream behavior with one short sample before connecting it to the speaker.
[Aura-2 output API](https://developers.cloudflare.com/workers-ai/models/aura-2-en/),
[Deepgram output containers](https://developers.deepgram.com/docs/tts-container),
[Deepgram PCM example](https://github.com/deepgram/recipes/blob/main/recipes/python/text-to-speech/v1/select-encoding/README.md).

Keep the bridge's generation IDs, bounded queue, deadlines and cancellation.
An interrupted reply must discard every late audio chunk, even if the remote
provider finishes generating it. Map rate limits and exhausted quota to the
same recoverable diagnostic path as other voice failures. Do not report an
unknown remote queue depth as if it were measured. Keep listening and the
existing ASK NOW timeout unchanged.

This trial removes local GPU synthesis for the selected preset, **but still
requires the PC and tunnel**. It adds a network trip. Measure first-audio time,
interruption and failure recovery before deciding it is an improvement. The
current pitch guard is tuned for Azmo; leave it off for a new preset initially.

## Later migration: remove the PC

```mermaid
flowchart LR
    ESP[ESP32] <-->|Same device protocol| W[Worker authentication and routing]
    W <--> S[Session relay in Worker / Durable Object]
    S <-->|Live conversation| G[Gemini Live and personality]
    S <-->|Text and PCM| A[Workers AI Aura]
```

Move the Python relay's responsibilities into the cloud: single-use session
tickets, Gemini WebSocket setup, input forwarding, transcript chunking, audio
framing, progress/error messages, interruption epochs and watchdogs. Use shared
session state for tickets rather than assuming successive requests reach the
same Worker instance. A Durable Object per device/session is a suitable design
option; the existing admission limiter alone is not this conversation relay.
Workers and Durable Objects support incoming and outgoing WebSockets.
[Durable Object WebSockets](https://developers.cloudflare.com/durable-objects/best-practices/websockets/).

Preserving our Gemini-shaped PCM messages means little or no provider-specific
firmware change. Removing the PC also removes Windows startup, sleep and tunnel
dependencies. It does not remove provider failures, free quotas or reconnection
work. Test one robot first, then concurrent conversations; ten registered robots
is not the same workload as ten speaking together.

For now, keep the working clone and treat Aura as an optional audition. If the
exact voice is essential, move the existing XTTS runtime to GPU hosting instead;
the credit-based options and their tradeoffs are in
[CLOUD_VOICE_OPTIONS.md](CLOUD_VOICE_OPTIONS.md). Replacing Gemini with a separate
speech-to-text / LLM / TTS chain is another project and is not required to try
Workers AI speech.
