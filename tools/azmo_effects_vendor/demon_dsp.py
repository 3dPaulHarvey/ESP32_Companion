"""azmo-voice: the demonic voice DSP chain (brief section 8).

(voice_dsp.py until S7, 2026-10-10; renames.toml. ``DemonDspStep`` is the
chain as a Stage step over a streamed chunk; profiles/voice.py adds it only
when ``speech.dsp.enabled``, so a disabled DSP is absent, not flagged off
and run anyway - voice-07.)

Runs *after* text-to-speech, sculpting an existing voice (the cloned
character voice, a piper voice, even Windows SAPI) into AZMO's. It never
generates speech.

The voice is **dynamic** — "blend by moment". Each utterance gets a *heaviness*
in 0..1 from ``intensity_bias`` plus the model's own ``VoiceDirection`` (its
``preset`` and ``subharmonic_mix``). Calm tones stay near the light end (deep
but intelligible "Commander"); declamatory ones push toward the heavy end, where
layered detuned "Legion" voices and a sub-bass "growl" fade in - how far is each
tone's ``weight`` in the character's vocabulary (``schemas.ToneSpec``; this
module's preset table until overhaul S16). Every parameter interpolates between
its light and heavy ends by that heaviness.

The core move is independent **pitch + formant lowering** via the WORLD vocoder:
dropping the spectral envelope makes the vocal tract sound enormous ("impossible
mass") instead of merely sped-down. pyworld and pedalboard are optional: without
pyworld it degrades to pitch-only shifting; without pedalboard the chain is a
transparent pass-through so speech still plays.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .compat import VoiceDspConfig, VoiceDirection, GainAnchor

# The reply's one gain frame. Defined in the core since S6 (2026-10-10), where
# the delivery that makes one per reply lives (it may import only the core).

#: The weight of a tone the vocabulary does not know.
_UNKNOWN_WEIGHT = 0.1

# Fixed layer/EQ constants (the interpolated knobs live in VoiceDspConfig).
_OCTAVE_GAIN_LIGHT_DB = -16.0
_OCTAVE_GAIN_HEAVY_DB = -10.0
_LEGION_MAX_GAIN_DB = -15.0
_GROWL_MAX_GAIN_DB = -9.0
_HIGHPASS_HZ = 70.0
_LOW_SHELF_HZ = 150.0
_LOW_SHELF_GAIN_DB = 4.0
_REVERB_ROOM_LIGHT = 0.14
_REVERB_ROOM_HEAVY = 0.30
_LIMITER_THRESHOLD_DB = -1.0

#: The growl that follows pitch (2026-10-20; the low-syllable spec's F1): OFF
#: until Tim's verdict (``azmo dev ab --fix growl``). The growl is the voice
#: 19 semitones down: at his ~77 Hz it sits near 26 Hz, felt, not heard, but
#: a syllable the clone drifted up to 110-150 Hz lands it at 37-50 Hz - a
#: short, very low syllable. On, the growl fades out above
#: ``_GROWL_CEILING_HZ`` (gone ``_GROWL_FADE_HZ`` higher), and follows the
#: voice's level instead of its distortion's, so a soft syllable no longer
#: gets relatively more of it. A constant, not a config key (the key budget
#: is spent); read at each call, so the A/B's arms can set it.
GROWL_FOLLOWS_PITCH = False
_GROWL_CEILING_HZ = 95.0
_GROWL_FADE_HZ = 20.0
_GROWL_CLOSE_MS = 15.0      # the gate closes this fast on a drifted syllable
_GROWL_OPEN_MS = 40.0       # and opens again this fast
_GROWL_LEVEL_MS = 40.0      # the voice's level, read over this (Hann) window
_GROWL_LEVEL_FLOOR = 0.05   # a pause is not raised more than 26 dB to meet the growl


def dsp_available() -> bool:
    try:
        import numpy  # noqa: F401
        import pedalboard  # noqa: F401
        import soundfile  # noqa: F401
    except ImportError:
        return False
    return True


def world_available() -> bool:
    try:
        import pyworld  # noqa: F401
    except ImportError:
        return False
    return True


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * max(0.0, min(1.0, t))


def _fade(value: float, threshold: float) -> float:
    """0 below threshold, ramping to 1 at heaviness 1.0."""
    if value <= threshold or threshold >= 1.0:
        return 0.0
    return (value - threshold) / (1.0 - threshold)


def heaviness(direction: VoiceDirection, config: VoiceDspConfig) -> float:
    """Per-utterance 0..1 intensity: a constant ``intensity_bias`` register plus a
    scaled swing from the model's delivery. ``heaviness_variation`` controls how
    much presets/mixes are allowed to move it — low keeps a consistent voice.
    A schema-C tone's ``heaviness_push`` (``schemas.ToneDirection``, push plan
    P9) is added undamped; every other direction has none, and adds 0.0."""
    preset_weight = direction.tone_weight
    mix_push = (direction.subharmonic_mix / 0.25) * 0.30
    swing = (preset_weight + mix_push) * getattr(config, "heaviness_variation", 1.0)
    push = getattr(direction, "heaviness_push", 0.0)
    return max(0.0, min(1.0, config.intensity_bias + swing + push))


def _warp_formants(spectrogram, ratio: float):
    """Shift the spectral envelope; ratio<1 lowers formants (bigger tract)."""
    import numpy as np

    bins = spectrogram.shape[1]
    source = np.clip(np.arange(bins) / ratio, 0, bins - 1)
    index = np.arange(bins)
    warped = np.empty_like(spectrogram)
    for frame in range(spectrogram.shape[0]):
        warped[frame] = np.interp(source, index, spectrogram[frame])
    return warped


def _deepen(mono, sample_rate: int, pitch_ratio: float, formant_ratio: float, use_world: bool):
    """Lower pitch and formants. WORLD when available; else pitch-only shift."""
    import numpy as np

    if use_world and world_available():
        import pyworld as pw

        y = np.ascontiguousarray(mono, dtype=np.float64)
        f0, t = pw.harvest(y, sample_rate)
        sp = pw.cheaptrick(y, f0, t, sample_rate)
        ap = pw.d4c(y, f0, t, sample_rate)
        out = pw.synthesize(f0 * pitch_ratio, _warp_formants(sp, formant_ratio), ap, sample_rate)
        return out.astype(np.float32)

    from pedalboard import PitchShift

    semitones = 12.0 * math.log2(max(0.3, pitch_ratio))
    return PitchShift(semitones=semitones)(mono.astype(np.float32), sample_rate)


def apply_azmo_voice(
    audio,
    sample_rate: int,
    direction: VoiceDirection,
    config: VoiceDspConfig,
    anchor: GainAnchor | None = None,
):
    """Return ``audio`` (mono float32 ndarray) transformed into AZMO's voice.

    Falls back to the input unchanged if pedalboard/numpy are unavailable.

    ``anchor`` shares one normalisation frame across several calls, for a reply
    rendered chunk by chunk while it streams. Pass ``None`` (the default) for a
    whole reply in one pass, which is the behaviour that predates 0.2.10.
    """
    try:
        import numpy as np
        from pedalboard import (
            Compressor,
            Distortion,
            Gain,
            HighpassFilter,
            HighShelfFilter,
            Limiter,
            LowpassFilter,
            LowShelfFilter,
            PeakFilter,
            Pedalboard,
            PitchShift,
            Reverb,
        )
    except ImportError:
        return audio

    mono = np.asarray(audio, dtype=np.float32)
    if mono.ndim > 1:
        mono = mono.mean(axis=1)
    if mono.size == 0:
        return mono
    input_peak = float(np.max(np.abs(mono))) + 1e-9
    if anchor is not None:
        input_peak = anchor.scale("input_peak", input_peak)
    mono = mono / input_peak

    h = heaviness(direction, config)

    # 1) Deep, huge primary (pitch + formants down).
    pitch_ratio = _lerp(config.pitch_ratio_light, config.pitch_ratio_heavy, h)
    formant_ratio = _lerp(config.formant_ratio_light, config.formant_ratio_heavy, h)
    primary = _deepen(mono, sample_rate, pitch_ratio, formant_ratio, config.use_world)
    primary_peak = float(np.max(np.abs(primary))) + 1e-9
    if anchor is not None:
        primary_peak = anchor.scale("primary_peak", primary_peak)
    primary = primary / primary_peak

    # Every layer below is a function of ``primary`` alone, so they are built
    # as chains here and rendered together below. Each chain is deterministic
    # and the mix is a plain sum, so running them on several threads changes
    # nothing in the audio - verified sample-for-sample - and cuts the DSP's
    # share of a chunk's render from ~13% to ~7% of its playing time. The
    # pitch shifters (Rubber Band) are the cost; the filters are free.
    chains: list[Callable[[], Any]] = []

    # 2) Octave-down mass layer, tightly low-passed so it adds weight, not mud.
    octave_gain = _lerp(_OCTAVE_GAIN_LIGHT_DB, _OCTAVE_GAIN_HEAVY_DB, h)
    chains.append(Pedalboard([
        PitchShift(semitones=-12), LowpassFilter(150), Gain(gain_db=octave_gain),
    ]))

    # 3) Legion: a couple of quiet detuned voices, only on the biggest
    #    declarations (it is inherently washy, so kept rare and subtle).
    legion = _fade(h, config.legion_threshold)
    if legion > 0:
        gain = _LEGION_MAX_GAIN_DB - (1.0 - legion) * 8.0
        for semis in (0.2, -5.0):
            chains.append(Pedalboard([PitchShift(semitones=semis), Gain(gain_db=gain)]))

    # 5) Sub growl, fading in at the heaviest moments (now grittier).
    growl = _fade(h, config.growl_threshold)
    if growl > 0:
        gain = _GROWL_MAX_GAIN_DB - (1.0 - growl) * 12.0
        board = _growl_board(gain)
        chains.append(_following(board, anchor) if GROWL_FOLLOWS_PITCH and world_available() else board)

    # 6) Guttural grit: a saturated low-mid throat-rasp band. This is the
    #    "guttural" character — gravel in the 140-1100 Hz band, present even on
    #    calm speech and stronger as heaviness rises.
    grit = _fade(h, config.grit_threshold)
    if grit > 0 and config.grit_gain_db > -55:
        grit_gain = config.grit_gain_db - (1.0 - grit) * 6.0
        chains.append(Pedalboard([
            HighpassFilter(140),
            LowpassFilter(1100),
            Distortion(drive_db=config.grit_drive_db),
            Compressor(threshold_db=-22, ratio=4.0, attack_ms=5, release_ms=120),
            Gain(gain_db=grit_gain),
        ]))

    # 7) Air/exciter: high-passed, lightly saturated harmonics for crisp highs
    #    and consonant clarity — the "crispier highs".
    if config.air_gain_db > -55:
        chains.append(Pedalboard([
            HighpassFilter(config.air_hz),
            Distortion(drive_db=5),
            Gain(gain_db=config.air_gain_db),
        ]))

    layers = [primary, *_render_layers(chains, primary, sample_rate)]

    length = max(layer.reshape(-1).shape[-1] for layer in layers)

    def pad(layer):
        flat = np.asarray(layer, dtype=np.float32).reshape(-1)
        return np.pad(flat, (0, length - flat.shape[-1]))

    mixed = sum(pad(layer) for layer in layers)

    # 6) Tone shaping, saturation, chamber, limiter.
    drive = _lerp(config.drive_light_db, config.drive_heavy_db, h)
    # Reverb kept near-dry for intelligibility; the model's reverb_mix nudges it.
    wet = max(0.0, min(0.15, _lerp(config.reverb_wet_light, config.reverb_wet_heavy, h)
                       + direction.reverb_mix * 0.2))
    room = _lerp(_REVERB_ROOM_LIGHT, _REVERB_ROOM_HEAVY, h)
    out = Pedalboard([
        HighpassFilter(_HIGHPASS_HZ),
        LowShelfFilter(_LOW_SHELF_HZ, gain_db=_LOW_SHELF_GAIN_DB),
        PeakFilter(cutoff_frequency_hz=config.mud_cut_hz, gain_db=config.mud_cut_gain_db,
                   q=config.mud_cut_q),
        PeakFilter(cutoff_frequency_hz=config.clarity_hz, gain_db=config.clarity_gain_db,
                   q=config.clarity_q),
        HighShelfFilter(config.presence_hz, gain_db=config.presence_gain_db),
        Distortion(drive_db=drive),
        Compressor(threshold_db=-19, ratio=3.0, attack_ms=8, release_ms=140),
        Reverb(room_size=room, damping=0.5, wet_level=wet, dry_level=1.0 - wet, width=0.6),
        Limiter(threshold_db=_LIMITER_THRESHOLD_DB, release_ms=80),
    ])(mixed, sample_rate)

    peak = float(np.max(np.abs(out))) or 1.0
    if anchor is not None:
        peak = anchor.scale("output_peak", peak)
    return (out / peak * 0.97).astype(np.float32)


def _growl_board(gain_db: float):
    """The growl's chain: the voice 19 semitones down, low-passed, driven."""
    from pedalboard import Distortion, Gain, LowpassFilter, Pedalboard, PitchShift

    return Pedalboard([PitchShift(semitones=-19), LowpassFilter(130), Distortion(drive_db=16),
                       Gain(gain_db=gain_db)])


def _growl_shape(primary, sample_rate: int, anchor: GainAnchor | None = None):
    """The following growl's gain and the voice's level, per sample: the
    gain full while the voice's F0 is at most ``_GROWL_CEILING_HZ``, ramping
    to nothing ``_GROWL_FADE_HZ`` above it, held through unvoiced frames,
    closing in ``_GROWL_CLOSE_MS`` and opening in ``_GROWL_OPEN_MS``; the
    level the voice's short-term RMS over its loudest, floored. With an
    ``anchor`` the loudest is the first piece's (``growl_level``), so a reply
    streamed in pieces (``PieceChain``) reads every piece against one level:
    a piece that is soft throughout gets no more growl than a loud one."""
    import numpy as np

    from .pitch_guard import f0_track

    step_ms = 5.0
    f0 = f0_track(primary, sample_rate, 400.0, step_ms)
    target = np.clip((_GROWL_CEILING_HZ + _GROWL_FADE_HZ - f0) / _GROWL_FADE_HZ, 0.0, 1.0)
    close = 1.0 - math.exp(-step_ms / _GROWL_CLOSE_MS)
    opens = 1.0 - math.exp(-step_ms / _GROWL_OPEN_MS)
    gate = np.empty(len(f0))
    want = value = 1.0
    for i, hz in enumerate(f0):
        if hz > 0:
            want = target[i]
        value += (want - value) * (close if want < value else opens)
        gate[i] = value
    at = np.arange(len(primary)) / sample_rate * 1000.0 / step_ms
    gain = np.interp(at, np.arange(len(gate)), gate) if len(gate) else np.ones(len(primary))
    window = np.hanning(max(3, int(sample_rate * _GROWL_LEVEL_MS / 1000)))
    rms = np.sqrt(np.convolve(np.asarray(primary, dtype=np.float64) ** 2, window / window.sum(), mode="same"))
    loudest = float(rms.max()) + 1e-12
    if anchor is not None:
        loudest = anchor.scale("growl_level", loudest)
    level = np.maximum(rms / loudest, _GROWL_LEVEL_FLOOR)
    return gain.astype(np.float32), level.astype(np.float32)


def _following(board, anchor: GainAnchor | None = None) -> Callable[[Any, int], Any]:
    """The growl's chain, made to follow the voice (``GROWL_FOLLOWS_PITCH``):
    its input at one level (the voice over its own level), so the
    distortion no longer lifts a soft syllable's growl, and its output at the
    voice's level, gated by its pitch (``_growl_shape``)."""
    def run(primary, sample_rate: int):
        import numpy as np

        gain, level = _growl_shape(primary, sample_rate, anchor)
        layer = np.asarray(board(np.asarray(primary / level, dtype=np.float32), sample_rate),
                           dtype=np.float32).reshape(-1)
        n = min(len(layer), len(level))
        layer[:n] *= level[:n] * gain[:n]
        return layer
    return run


def _render_layers(chains: list, primary, sample_rate: int) -> list:
    """Run each chain over ``primary``, concurrently, in the order given."""
    if not chains:
        return []
    with ThreadPoolExecutor(max_workers=min(4, len(chains)), thread_name_prefix="azmo-dsp") as pool:
        return list(pool.map(lambda chain: chain(primary, sample_rate), chains))


# A WAV-in, WAV-out helper (read a file, voice it, write it back) lived here
# until S8 (2026-10-10). Its last live caller was the WAV round trip the light
# engines' blocking path made (voice-04), deleted with that path; every voice
# is voiced in memory now (``apply_azmo_voice``, ``DemonDspStep``).
