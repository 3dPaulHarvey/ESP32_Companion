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
    -Output '.\private\characters\<character>\preview-raw.wav' -Effects raw -Play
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

The original `pitch_guard.py` and `demon_dsp.py` were found in the completed
[Azmo-Testbench upload](https://github.com/timothybarry/Azmo-Testbench/tree/7f2881686b8c5d5baafe045ab174a32f215f4fb6).
Only their audio-processing kernels and small data interfaces are included;
see [source provenance and license](../tools/azmo_effects_vendor/README.md).

The explicit private profile field `runtime_effects` selects `raw`, `guard`,
`guard_dsp` or `demon_tone`; absent means `raw`. The preview's `-Effects` option overrides it.
Historical `dsp.enabled` alone does not enable processing. The current robot
profile selects `demon_tone` with native streaming for lower first-audio latency;
`guard` remains available in full-passage mode. See the
[paired benchmarks and runtime controls](VOICE_LATENCY.md). Full demon DSP remains an optional comparison, since
it changes texture and substantially increases average level on the tested
sample. Install the optional dependencies before selecting either effect mode:

```powershell
uv pip install --python "$env:LOCALAPPDATA\ESP32_Companion\voice-preview\.venv\Scripts\python.exe" `
    -r .\tools\voice-effects-requirements.txt
```

The pitch guard removes detected trailing whines and bounds pitch-register
correction. Demon DSP adds EQ, grit, sub layers, compression and slight reverb.
Experimental upstream register-aware and pitch-following switches remain off.
In either guarded mode, whole XTTS chunks are processed before PCM packetization, with one gain anchor
per reply rather than shared across robots. A safety limiter preserves 0.95 peak.
Missing dependencies or invalid output fail explicitly. These effects run on the
PC, so switching reply effects needs no firmware flash. The separate cached
ESP32 connection phrase is preprocessed and embedded in firmware.
Native streaming uses a
fixed sample-wise soft limiter above 0.90, bounded below 0.95, without per-block
normalization changes. `demon_tone` keeps persistent EQ/grit/air/saturation,
compression, reverb and limiter state, with fixed -8 dB level compensation in
the current profile. It omits the buffering pitch layers and pitch guard.

On the same saved 8.056-second preview, the guard left clean audio sample-identical
and added 111 ms total processing. Guard plus DSP added 588 ms, preserved duration,
and produced no clipped samples, but raised RMS by 8.79 dB. An RMS-matched private
comparison is retained for listening. These are measured sample results, not
an acoustic quality guarantee or a ten-robot load test. Pitch estimation can
misclassify weak fundamentals; keep `raw` available for comparison or rollback.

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
