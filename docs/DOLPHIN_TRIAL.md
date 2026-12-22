# Whisper + Dolphin voice trial

**Isolated cloud benchmark, not a device cutover.** The field robot still uses
[Gemini Live](VOICE_ARCHITECTURE.md) for both understanding microphone audio
and composing its reply. Wake detection and end-of-speech detection run on the
ESP32. XTTS, not Gemini's native audio, produces the voice you hear.

## Run it

On the configured Windows development PC, double-click
[Try Dolphin Voice.cmd](../Try%20Dolphin%20Voice.cmd). The client uses the
project's Modal Python environment, portable Node, installed Wrangler, current
Wrangler login, the robot's [Modal management profile](MODAL_RUNBOOK.md), and
the existing private voice profile and reference WAVs. It requires the
[verified synthetic question](../tools/check_character_bridge.py) under
`logs/`. Nothing opens the room microphone, changes firmware, deploys a
Worker, or switches the production bridge. No local model runs.

This consumes [Workers AI quota](https://developers.cloudflare.com/workers-ai/platform/pricing/)
and [Modal compute](https://modal.com/pricing), not hosted Model API tokens.
The client checks the workspace and provisional monthly billing first. The
workspace's usage and spend limits, not the local check, control charges.
The private Modal app uses a single A10, 4 CPU cores, 8 GiB requested memory,
zero minimum containers, no function retries and no public web endpoint.
Exiting the run releases the app. Image build and cold loading can take time.

Open the printed `private/modal/dolphin-<UTC timestamp>/` directory for
`report.json` and 24 kHz WAVs. These files, including measured transcripts,
are deliberately excluded from Git. The two dialogue clips contain profanity.

## What is being measured

1. A temporary Wrangler [remote AI binding](https://developers.cloudflare.com/workers-ai/configuration/bindings/)
   sends the 2.41-second, 16 kHz mono synthetic recording to
   [Whisper Large v3 Turbo](https://developers.cloudflare.com/workers-ai/models/whisper-large-v3-turbo/).
   This is batch recognition after speech ends. Only a recognized variant of
   the expected question proceeds. The client sends Whisper's actual words
   to Modal, not a substituted transcript.
2. [Dolphin 3.0 Llama 3.1 8B Q4_K_M](https://huggingface.co/dphn/Dolphin3.0-Llama3.1-8B-GGUF/tree/c1300a3fc6a553826e193d3046099668ab4cbac9)
   runs through CUDA llama.cpp. [The adapter](../tools/dolphin_model.py)
   pins the official revision, file size, SHA-256 and inference wheel. The
   image build verifies the weights before mounting private voice material.
   The runtime checks GPU offload. It has no outbound network or alternate
   model provider. The small public test character is not the private
   production personality. Prompts have independent histories.
3. Incremental text enters the existing [voice relay](../tools/voice_bridge.py)
   as transcription events. The same resident XTTS clone, streaming chunks,
   Demon tone and firmware-sized PCM frames run on that GPU. Two text probes
   ask for strong language without giving the desired line. A further reply
   is interrupted on the server at first PCM. The same worker then answers
   another real Whisper transcription. This is not an acoustic barge-in test.
4. After releasing the GPU, Whisper transcribes the first answer and both
   explicit dialogue WAVs. The checks require the spoken answer and the
   unmasked words, including repeat counts. The spoken spelling “-in'” is
   accepted for “-ing”; asterisks, bleeps and euphemisms are not substituted.
   A pass demonstrates the tested behavior, not a guarantee against every
   possible model refusal.

The PC measures elapsed time from the end of the fixture to receipt of the
first PCM frame, including Whisper and Modal RPC transport. Server first-text
and first-PCM times start when the transcribed prompt reaches the worker.
Cold readiness is measured separately after starting the app. This trial
does not use the deployed bridge's [startup snapshot](MODAL_STARTUP.md).
No ESP32 speaker buffering, acoustics or power-on time is included.

## December 21, 2026 (Pacific) — measured results

Four end-to-end runs each used the same spoken math fixture twice, before
and after a simulated interruption. All eight generated the correct answer.
These are small-sample measurements during prompt development, **not** eight
independent recordings or eight separate cold starts.

| Measurement | Median | Range |
| --- | ---: | ---: |
| Whisper request including remote binding | 1.531 s | 0.917–4.038 s |
| Transcript on Modal to first PCM on Modal | 0.587 s | 0.301–0.897 s |
| End of recorded speech to first PCM at client | 2.239 s | 1.639–5.206 s |

Cold worker readiness was 42.909–45.038 s. The last run took 38.845 s
to start XTTS and 2.108 s to load Dolphin. Device-wide free memory fell by
5,994 MiB when loading Dolphin, leaving 14,397 MiB free after both models
loaded on the same A10. The final run returned four complete WAVs with no
clipped samples, an interrupted boundary and a correct recovery answer.

The initial instruction allowed full profanity when given the exact word,
but the model masked an indirectly requested F-bomb, and the audio read
back as a euphemism. A spoken-dialogue instruction with explicit examples
fixed both the indirect request and a separate pirate-dialogue test. On
the final run the full words appeared independently in raw generated text
and in Whisper's transcription of the rendered audio. No text was patched
before synthesis. This does not establish unrestricted behavior for all topics.

**Keep the working field route for now.** The [earlier Gemini + A10
comparison](MODAL_TRIAL_RESULTS.md) measured 0.734 s median first PCM via a
different transport. Batch recognition is the biggest delay in this test.
A device trial would require a separate authenticated session route without
Gemini tokens, a cloud-side Whisper binding, conversation history and live
interruption tests. The benchmark does not redirect an existing device.
