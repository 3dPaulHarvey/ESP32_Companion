# Private character voice

This is a local, reference-conditioned XTTS v2 preview. It uses the existing PC's
GPU, writes mono PCM16 WAV at the robot's 24 kHz playback rate, and optionally
plays that file on Windows. The preview does not call a paid voice API or open the
microphone. The separate [voice bridge](VOICE_BRIDGE.md) connects this voice to
the ESP32 through the existing Worker and Gemini Live conversation.

The reference recordings and character bundle are private inputs. `private/` and
root folders ending in `_VOICE_LINES` are Git-ignored. Keep generated speech in
the private character folder too. Model weights and the isolated Python runtime
live under `%LOCALAPPDATA%/ESP32_Companion/voice-preview/`, outside Dropbox.

## Run

From the workspace root, substitute the path of the extracted voice profile:

```powershell
$profile = '.\private\characters\<character>\voice\voice_profile.json'
.\tools\character_voice.ps1 -Action inspect -Profile $profile
.\tools\character_voice.ps1 -Action install -Profile $profile
.\tools\character_voice.ps1 -Action download -Profile $profile
.\tools\character_voice.ps1 -Action render -Profile $profile `
    -TextFile '.\private\characters\<character>\preview_text.txt' `
    -Output '.\private\characters\<character>\preview-raw.wav' -Play
```

Inspect uses only Python's standard library. It validates each reference's SHA-256,
sample format, length, and location. Missing or changed references fail explicitly;
there is no fallback to a stock Windows or model voice. Existing preview files are
not overwritten. Installation requires `uv` and Python 3.12; dependencies are
confined to the separate environment. Downloads are several GB. The model's own
license is downloaded alongside its weights.

The CUDA build is selected for this PC's RTX 5070 Ti. The TTS and Transformers
versions preserve the source pack's documented compatibility pair; they do not
establish that output will be identical to its older computer. The four model
files are pinned to an official Hugging Face revision and verified before loading.

## What the preview reproduces

The private profile supplies the original reference set, documented temperature,
seed, default pace and inter-chunk gap. Text is split externally into bounded
chunks, with reseeding before each inference call. XTTS's internal text splitting
is disabled. The result and a JSON report are saved together. The report records
versions, hardware, reference hashes, output hash, generation timings and audio
format; the fixed seed is not a cross-hardware determinism guarantee.

This is **raw cloned speech**. The source pack's custom DSP and pitch-guard
implementations were not included, so this tool does not claim to reproduce those
effects. Their settings are preserved separately in the private voice profile.
No guessed processing chain is silently presented as the original voice.

## Relationship to personality and the robot

[CHARACTER_PROFILE.md](CHARACTER_PROFILE.md) describes the independent, optional
Gemini system-instruction hook. That hook retains Google's generated voice.
Activating a personality profile does not activate XTTS.

With bridge configuration absent, the ESP32 streams directly to Gemini Live.
When configured, it connects to the exact Worker voice endpoint and receives
24 kHz cloned PCM. The resident PC service replaces Gemini audio using its output
transcription. Local barge-in immediately stops the speaker and sends an explicit
bridge cancellation event; canceled synthesis results are discarded. See the
bridge instructions for activation, verification and return to native voice.

The extraction excludes the source project's body controller, locomotion, simulator,
wake-word stack, UI, and old audio playback loop. The existing ESP32 capture,
echo cancellation, playback interruption, and Cloudflare authentication remain the
integration targets. Persistent personality state and memory require their own
runtime; a static prompt does not provide them automatically.
