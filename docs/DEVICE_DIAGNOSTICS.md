# Device diagnostics

The 128 x 64 OLED uses four fixed text rows instead of a face. It updates
changed labels at most five times per second, without scrolling or animation.
The main state stays prominent; lower rows show the Wi-Fi link/current turn,
what the device is doing, and time in that step or time until another attempt
is allowed. `WiFi OK` describes the robot's radio link, not proof that the
entire cloud path is healthy.

```text
   CONNECTING           WAIT              SPEAKING
WiFi OK  T1         WiFi OK            WiFi OK  T2
Gemini setup        Reply timeout      Speak to cut in
Step 2s             Retry in 4s        Step 3s
```

VOICE WARMING is the separate cloud startup stage, with question capture off
and elapsed warm-up time shown. VOICE OFFLINE shows its bounded retry delay.
WIFI SETUP displays the temporary hotspot name, its eight-digit password and
192.168.4.1. This password appears only on the LCD, never in diagnostic logs.
See [phone setup and field operation](ESP32_FIELD_MODE.md).

CONNECTING distinguishes clock sync, session ticket retrieval, transport
connection and Gemini setup. THINKING means waiting for a reply; QUEUED and
VOICE come from the bridge's actual synthesis progress. ASK NOW shows microphone
listening/speech detection. READY can show `Session open` when the current
connection is reusable. An idle recent failure stays visible for 15 seconds,
marked `Last error above`; a new exchange clears it. WAIT uses the longer of
the five-second failure cooldown and any server Retry-After deadline, rounded
up to seconds. It does not automatically replay the question.

| Beeps | Meaning | Examples |
|---|---|---|
| Two low | Connection trouble | Lost Wi-Fi, transport/setup failure |
| Two descending | No usable reply | First-audio timeout, stalled reply, empty output |
| Three short | Voice/service failure | Synthesis busy or timeout, rate limit, other service error |

Each pattern is at most 305 ms including an 80 ms silent drain. PCM peaks at
1400/32767, independent of the louder cloned-speech samples. Beeps are submitted
to the existing audio output owner only after capture/playback cleanup. They
never preempt conversation. Wake input and callbacks ignore the beep and a
150 ms decay tail; the microphone still drains. Notices expire after two
seconds, only one notice is retained, the same category is suppressed for ten
seconds after playing, and all patterns have a further two-second minimum gap.

Successful speech, normal quiet input, interruption, user cancellation and
ordinary session expiry do not produce error tones. The existing local cue
remains available. The old boot face demonstration and two speaker test tones
are removed. `d` now cycles text states for display checks; `t` still plays the
explicit local cue. `r` intentionally disconnects Wi-Fi to test recovery and
the connection-error pattern. These are explicit serial diagnostics, not
periodic sounds.

A cached cloned “One moment.” now accompanies the first connection wait of
each fresh conversation, after accepted microphone capture finishes. It never
plays during ASK NOW or on warm followups. Real reply audio can preempt it;
connection errors still use the normal failure tone and recovery deadline.
The phrase is stored on the ESP32, so it works before the cloud link is ready.
The manual `v` greeting also plays it. For a fresh autonomous wake that needs
cloud preparation, the phrase can play earlier during VOICE WARMING, with
capture off; it is not repeated at the later connection stage. Boot preparation
alone plays no phrase. [Cue behavior and effects](VOICE_LATENCY.md).

ASK NOW remains ten seconds to start speech and ten seconds maximum retained
utterance, with 600 ms end silence and 320 ms pre-roll. Volume is 85/100.
The diagnostic changes do not alter the voice clone, Gemini personality,
interruption policy or conversation recovery timeouts. There are no transcripts,
provider credentials, session URLs or raw provider errors on the screen.

## Code structure

```mermaid
flowchart LR
    S[Session task: phase and final outcome] --> U[Main diagnostic loop]
    W[Wi-Fi and microphone state] --> U
    U --> D[Four OLED text rows]
    U --> N[One expiring error notice]
    N --> A[Existing audio output owner]
    A --> B[Quiet PCM beep]
```

Session results are copied under a mutex with a sequence number, so the UI
handles each completion once and never borrows a network-task pointer. Screen
labels and tone classifications use local allowlisted text. The pure policy
tests cover classification, silent lifecycle outcomes, waveform bounds, notice
expiry/deduplication and display text sanitization. See [test history](TEST_LOG.md)
for the current firmware build and hardware checks.
