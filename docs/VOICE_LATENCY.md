# Local voice latency experiment — December 10, 2026

The robot still uses Gemini Live through the existing Cloudflare Worker and PC
bridge. This experiment changes how the PC starts and delivers cloned speech;
it does not change ASK NOW, microphone capture, personality, or the firmware's
response deadlines.

## Measured result and active configuration

On the RTX 5070 Ti, 48 measured generations (eight methods, two texts, three
repeats) produced these median warm first-PCM times:

| Method | Short text | Longer character text |
|---|---:|---:|
| Previous 90-character/full-passage generation plus guard | 1.275 s | 3.122 s |
| 50-character opening, full passage plus guard | 0.860 s | 1.196 s |
| **50-character opening, native stream size 10, raw** | **0.208 s** | **0.207 s** |
| 50-character opening, native stream size 20, raw | 0.401 s | 0.408 s |
| 50-character opening, native stream size 40, raw | 0.799 s | 0.817 s |

The table measures the original raw streaming rollout. The active private
profile now selects **demon_tone streaming, stream size 10, first text limit 50**,
with the inexpensive effects described below. Pitch guard and the full Demon
pitch layers remain off. The measured guarded
times add paired guard processing to the exact generated raw passage, rather
than regenerating a different utterance for the comparison.

All 48 runs had finite PCM, zero clipped output samples, and zero underruns in
the ideal local playback simulation. Selected streaming generation took median
1.465 s for 3.181 s of short audio and 3.137 s for 6.712 s of longer audio. It
therefore stayed comfortably faster than playback in these isolated tests.
Streaming can still increase total GPU work: the short raw baseline generated
in 1.232 s. Text boundaries also changed duration/prosody; no perceptual-quality
equivalence is claimed.

Pitch guard did not act on the selected first-50 fixtures. It did adjust a
region in the longer 90-character passages, so turning it off is a deliberate
latency/quality tradeoff, not proof that pitch correction is never useful.
The full-mode guard and paired private WAVs remain available for listening.

The private raw cache contains “Hmm.” (1.478 s) and “One moment.” (1.163 s).
“Very well.” exceeded the 1.5-second cache limit and was excluded. Exact phrase
reuse is available in raw mode; those raw clips are not mixed into effected
replies. **PC automatic delayed filler is disabled** because neither
stored clip meets the 0.8-second acknowledgement limit; adding a 1.2-second
utterance could slow perceived response. A future genuinely short clip can
enable that tested path without relaxing response deadlines.

The separate ESP32 initial-connection cue is now enabled at the user's request;
it covers the earlier connection wait rather than every response's synthesis.

## Effects retained after measurement

`demon_tone` restores the original EQ, grit/air layers, saturation, compression,
subtle reverb and limiter settings using persistent per-reply processors.
It omits octave/Legion/growl pitch shifters, whole-passage pitch guard and
whole-passage peak normalization. It is explicitly a subset of the original
Demon chain, not an exact replacement for `guard_dsp`.

Forty CPU replays of the two saved streaming fixtures compared raw, guard,
full guard/DSP and this tone subset. With fixed output attenuation of -8 dB:

| Effect processing only | Short audio | Longer audio |
|---|---:|---:|
| Raw first block | 0.130 ms | 0.155 ms |
| Tone first block including reply construction | 1.355 ms | 1.366 ms |
| Tone entire clip | 9.810 ms | 21.302 ms |
| Guard entire clip | 45.076 ms | 102.113 ms |
| Full guard/DSP entire clip | 240.786 ms | 471.494 ms |

Tone adds about 1.2 ms of first-block CPU work with no lookahead buffer. Its
average levels differed from raw by -0.134/+0.074 dB in these samples, with zero
clipped samples. Fixed attenuation preserves the requested 85/100 hardware
volume without a large effects-induced loudness increase. This is a sample
measurement, not a guarantee of matched loudness for all future utterances.

A second check used the actual production `ResidentVoice` GPU streaming path,
one loaded model, alternating raw/tone modes, two texts and three repeats:

| Production model plus effects | Short text | Longer text |
|---|---:|---:|
| Raw median first PCM | 0.2084 s | 0.2095 s |
| Tone median first PCM | 0.2117 s | 0.2126 s |
| Raw median complete generation | 1.496 s | 3.164 s |
| Tone median complete generation | 1.548 s | 3.191 s |

The observed median first-audio difference was about 3 ms. Generation remained
under half the audio duration, and GPU allocation was unchanged between modes.
This check ran while the regular service was resident but idle; public traffic
was unavailable due to Quick Tunnel provisioning HTTP429. It is a local pipeline
measurement, not a successful deployed-route measurement. Report and WAV pairs:
`%LOCALAPPDATA%/ESP32_Companion/voice-preview/benchmarks/production-tone-20261210-01/`.
`tools/benchmark_voice_pipeline.py` reproduces it; run without competing inference.

The pinned original pitch shifters emitted no audio for the first two 8960-sample
blocks. Their first output appeared after 26,880 input samples (1.12 seconds of
audio), with over a second still buffered. Guard/full-DSP also need a completed
passage before processing; their CPU figures cannot be used as streaming TTFA.
They remain available for deliberate full-mode listening comparisons.

State persists across native blocks. Before the next text passage the processors
advance through the relay's existing 120 ms gap; that wet tail is discarded,
without adding another transport gap. Interruption discards the reply's effects
state together with its old PCM. Evidence:
`private/characters/azmo/effects-streaming-20261210-02/` contains the report and
raw/guard/full-DSP/tone WAV comparisons. `tools/benchmark_voice_effects.py`
reproduces this CPU-only measurement without loading a model or using a network.

## ESP32 initial connection phrase

The device embeds a pre-rendered, tone-processed “One moment.” (1.163 seconds,
27,922 samples) from `private/characters/azmo/connection-cue.wav`. CMake generates
an ignored build-only header; private audio is not committed. The optional
`CONNECTION_CUE_WAV` CMake setting selects another validated mono PCM16/24k WAV,
up to 1.5 seconds. Builds without the private file explicitly disable this cue.

Each fresh live session gets one cue after its first accepted capture finishes,
while waiting for connection or first reply. It never plays during ASK NOW,
after quiet/rejected capture, or on warm followups. A ready real answer can
skip/preempt it, and failure/cancellation abandons it. The cue does not touch
response byte counters, completion state or deadlines.

AudioService remains the only I2S writer. Cue writes are 20 ms and bounded to
100 ms; real playback requests a bounded stop rather than waiting for the
entire phrase. The remaining 150 ms room-decay window is excluded from wake
detection and the new barge listener's VAD/pre-roll, within its existing 200 ms
warmup. There is no new microphone listener during the connection cue itself.
The manual `v` fixed greeting also uses this path for no-microphone hardware
checks; normal acoustic barge-in still needs a live conversation check.

Evidence is in
`%LOCALAPPDATA%/ESP32_Companion/voice-preview/benchmarks/20261210-02/report.json`
and its raw/guard WAV pairs. An earlier partial run hit a Dropbox file lock;
it is not included in the table. The successful run took 25.040 s to verify,
load and condition the model with warm filesystem caches; an earlier cold
attempt took 115.947 s. These are startup measurements, not per-reply costs.

After the earlier raw-streaming deployment, the public Cloudflare/Gemini test returned first PCM
in **0.610 s and 0.671 s** for the two completed fixture turns. The middle text
turn began at 1.531 s, accepted interruption, and the next question succeeded.
Consumed-ticket replay returned HTTP 401. These figures start when the test
finishes sending input; they are not physical microphone-to-speaker timings.
Evidence: `private/characters/azmo/streaming-bridge-check-20261210-01/`.

The ESP32's fixed greeting check also passed: 270,464 bytes received, 135,232
samples played, 5.634 s of audio, zero clipped output samples, normal close1000,
and wake detection rearmed. That manual greeting mode buffers the complete
reply, so it verifies playback/cleanup rather than normal conversation's first
sound. That earlier raw-streaming change needed no firmware flash. The later
connection-cue firmware was flashed. After a temporary Quick Tunnel creation
outage, its manual greeting and the public three-turn tone/interrupt test passed;
live acoustic interruption and capture-triggered cue preemption still need a
human conversation check. See [TEST_LOG.md](TEST_LOG.md) for those newer results.

## What changed

- The first text passage is bounded at 50 characters, or an earlier complete
  sentence of at least eight characters. Later passages retain the 90-character
  bound. Splits preserve words and the complete response text.
- XTTS's native generator emits PCM while inference continues. The bridge sends
  small frames immediately instead of waiting for a complete passage. The
  existing 120 ms gap applies between text passages, never between PCM blocks.
- Native streaming originally used the raw cloned voice and a fixed sample-wise limiter;
  the current deployment also applies the low-latency Demon tone described above.
  Pitch guard and demon DSP remain available in full-passage mode. Whole-passage
  pitch analysis cannot inspect future audio that has already been played.
- One GPU worker owns all inference. Its output queue is bounded to four 4096-byte
  frames. Interruption closes the generator, abandons old output, and checks
  cancellation before asking XTTS for another block.
- GPU compute retains its eight-second budget, excluding output-buffer waits.
  A socket send has a two-second limit. A slow robot therefore does not make a
  healthy GPU look stalled. Existing queue and response recovery remain active.
- Timing logs contain counts and durations, not conversation text or audio.

```mermaid
flowchart LR
    G[Gemini response text] --> C[First passage 50 characters<br/>Later passages 90]
    C --> Q{Exact cached phrase?}
    Q -->|Yes| M[PCM cached in PC RAM]
    Q -->|No| X[Resident XTTS GPU<br/>Native streaming]
    X --> B[Bounded cancellable PCM queue]
    M --> R[Existing PC relay]
    B --> R
    R --> W[Cloudflare]
    W --> E[ESP32 speaker and local barge-in]
```

## Cached character phrases

Only three fixed public phrases are eligible: “Hmm.”, “Very well.” and
“One moment.” Their WAVs and manifest stay under the ignored private directory,
then load into RAM. Conversation replies are never persisted in this cache.
The manifest binds each clip to the checkpoint hashes, synthesis settings and
reference recordings. Missing, stale or corrupt optional clips disable caching
without disabling the working voice service.

Exact whole-phrase matches bypass inference. An optional delayed acknowledgement
can also use the shortest cached clip, but only if it is at most 0.8 seconds:

- Schedule after input EOF, never during ASK NOW or capture.
- Skip if real audio arrived, synthesis already started, the turn finished,
  the connection failed, or another acknowledgement played within 20 seconds.
- Play at most one clip; ready real speech, new input and interruption take
  priority between frames.
- Count filler separately. It cannot complete an empty answer, reset the PC's
  real-answer watchdog, or extend a response deadline. The ESP32 sees ordinary
  audio frames, so its no-progress clock may start sooner when filler plays.

This masks part of a delay; it does not make inference itself faster.
ESP32 flash-resident initial-connection playback now covers that earlier stage
using the separate path above; the PC delayed-filler rules remain unchanged.

## Runtime controls and rollback

Runtime choices live in the private voice profile, so the existing Windows
startup wrapper and supervisor retain them. The Python CLI also accepts
`--streaming` / `--no-streaming`, `--stream-chunk-size`, `--first-chunk-chars`,
`--effects`, `--phrase-cache` and `--ack-delay` overrides.

Profile controls are `runtime_streaming`, `runtime_stream_chunk_size`,
`runtime_first_chunk_chars`, `runtime_effects`, `runtime_phrase_cache` and
`runtime_acknowledgement_delay_seconds`. Setting acknowledgement delay to zero
disables automatic filler while leaving exact phrase-cache hits available.
The cache path must resolve under the workspace's private directory.

For a guard comparison, set streaming false and effects to `guard`, then restart
only the managed Python service. For the previous text policy also remove
`runtime_first_chunk_chars` or set it to null. The pre-experiment bridge and
profile are retained privately in `private/voice-speed-rollback-20261210/`.

## Reproducing the measurement

`tools/benchmark_voice_latency.py` loads one pinned model, warms each method,
then measures two fixed public texts three times across eight configurations.
Guard comparisons reuse the same generated samples. It writes numerical reports
and private WAV pairs; it never opens a microphone or contacts a provider.

Run it in the isolated voice Python environment with the live GPU service
paused. Use a new directory under LocalAppData to avoid Dropbox file locking:

```powershell
$voicePython = "$env:LOCALAPPDATA\ESP32_Companion\voice-preview\.venv\Scripts\python.exe"
& $voicePython tools/benchmark_voice_latency.py `
  --profile private/characters/azmo/voice/voice_profile.json `
  --output "$env:LOCALAPPDATA\ESP32_Companion\voice-preview\benchmarks\new-run"
```

`--cache-output private/characters/azmo/new-phrase-cache` also creates the small
fixed-phrase library while the model is loaded. It trims silence and applies
short fades, rejecting clips over 1.5 seconds without cutting spoken words.
`--deepspeed` is available for a separate compatible environment; it does not
install or enable DeepSpeed in the production service.

Model first-PCM time excludes Gemini, transcription accumulation, Cloudflare,
speaker prebuffering and physical playback. The benchmark's playback simulation
uses a 120 ms prebuffer and has no network jitter; zero simulated underruns is
not proof of perfect speaker audio. Human listening and deployed transport tests
remain separate checks. Three repeats are a useful local comparison, not a
production p95 or ten-robot load test.

See [cloud and DeepSpeed options](CLOUD_VOICE_OPTIONS.md) for the matched remote
test plan. There is no measured cloud winner for this voice yet.
