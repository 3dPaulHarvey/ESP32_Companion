"""Optional XTTS processing; no application runtime or model load.

Create VoiceEffects once, then new_reply() once per reply (not per session or
GPU worker). Pass that reply object with every queued text chunk belonging to
the reply. Guard modes require complete passages. The explicitly limited
`demon_tone` mode is causal and also accepts native streaming blocks.
"""
from __future__ import annotations

from dataclasses import asdict
import importlib
import importlib.metadata
import math
import time

from azmo_effects_vendor.compat import GainAnchor, PitchGuardConfig, VoiceDirection, VoiceDspConfig

SOURCE_REVISION = "7f2881686b8c5d5baafe045ab174a32f215f4fb6"
EFFECT_VERSIONS = {"pedalboard": "0.9.24", "pyworld": "0.3.5"}
MODES = frozenset({"raw", "guard", "guard_dsp", "demon_tone"})
_DSP_RANGES = {
    "intensity_bias": (0, 1), "heaviness_variation": (0, 1),
    "pitch_ratio_light": (.3, 1), "pitch_ratio_heavy": (.3, 1),
    "formant_ratio_light": (.5, 1), "formant_ratio_heavy": (.5, 1),
    "drive_light_db": (0, 24), "drive_heavy_db": (0, 30),
    "reverb_wet_light": (0, .4), "reverb_wet_heavy": (0, .5),
    "legion_threshold": (0, 1), "growl_threshold": (0, 1),
    "grit_gain_db": (-60, 6), "grit_threshold": (0, 1), "grit_drive_db": (0, 36),
    "mud_cut_hz": (150, 800), "mud_cut_gain_db": (-12, 0), "mud_cut_q": (.3, 3),
    "clarity_hz": (1500, 6000), "clarity_gain_db": (-6, 12), "clarity_q": (.3, 3),
    "presence_hz": (2000, 11999), "presence_gain_db": (-12, 12),
    "air_hz": (2000, 11999), "air_gain_db": (-60, 6),
}
_GUARD_RANGES = {
    "register_hz": (40, 400), "glitch_semitones": (4, 36),
    "glitch_min_ms": (25, 2000), "glitch_max_shift": (1, 24),
    "tail_fade_ms": (0, 500), "hold_semitones": (.5, 12), "hold_max_shift": (.5, 12),
}


def _number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError("invalid_effect_settings")
    return value


def _dependencies():
    for name, required in EFFECT_VERSIONS.items():
        try:
            if importlib.metadata.version(name) != required:
                raise RuntimeError("effect_dependency_version")
            importlib.import_module(name)
        except (ImportError, importlib.metadata.PackageNotFoundError) as exc:
            raise RuntimeError("effect_dependency_missing") from exc


class VoiceEffects:
    """Validated immutable settings. Raw is the default; effects are explicit."""

    def __init__(self, profile: dict, mode: str = "raw"):
        if mode not in MODES:
            raise ValueError("invalid_effect_mode")
        self.mode = mode
        self.dsp = self.direction = self.guard_config = None
        self.tone_gain_db = -6.0
        if mode == "raw":
            return
        _dependencies()
        if mode in {"guard", "guard_dsp"}:
            guard = asdict(PitchGuardConfig())
            supplied = profile.get("pitch_guard", {})
            if not isinstance(supplied, dict) or set(supplied) - set(guard):
                raise ValueError("invalid_effect_settings")
            guard.update(supplied)
            if guard["enabled"] is not True:
                raise ValueError("invalid_effect_settings")
            for name, limits in _GUARD_RANGES.items():
                _number(guard[name], *limits)
            if not isinstance(guard["glitch_min_ms"], int) or not isinstance(guard["tail_fade_ms"], int):
                raise ValueError("invalid_effect_settings")
            self.guard_config = PitchGuardConfig(**guard)
        if mode in {"guard_dsp", "demon_tone"}:
            try:
                dsp = profile["dsp"]
                if dsp["enabled"] is not True or dsp["use_world"] is not False:
                    raise ValueError("invalid_effect_settings")
                values = {name: _number(dsp[name], *limits) for name, limits in _DSP_RANGES.items()}
                self.dsp = VoiceDspConfig(enabled=True, use_world=False, **values)
                preset = profile["synthesis"]["default_tone"]
                weight = _number(profile["tones"][preset]["weight"], 0, 1)
                sub = _number(profile["delivery"]["default_sub"], 0, .25)
                reverb = _number(profile["delivery"]["default_reverb"], 0, .25)
                self.direction = VoiceDirection(str(preset), weight, sub, reverb)
                if mode == 'demon_tone':
                    self.tone_gain_db = _number(profile.get('runtime_demon_tone_gain_db', -6.0), -18, 0)
                    # The causal subset does not silently ignore requested
                    # primary pitch/formant changes in a different profile.
                    if any(values[name] != 1 for name in ('pitch_ratio_light', 'pitch_ratio_heavy',
                                                         'formant_ratio_light', 'formant_ratio_heavy')):
                        raise ValueError('demon_tone_requires_unshifted_primary')
            except (KeyError, TypeError) as exc:
                raise ValueError("invalid_effect_settings") from exc

    def new_reply(self) -> ReplyEffects:
        return ReplyEffects(self)


class ReplyEffects:
    """Per-reply gain and guard state; do not share between replies/robots."""

    def __init__(self, settings: VoiceEffects):
        self.settings = settings
        self.anchor = GainAnchor()
        self.safety_gain = 1.0
        self.chunks = 0
        self.tone = None
        if settings.mode == 'demon_tone':
            from voice_stream_effects import DemonTone
            self.tone = DemonTone(settings.direction, settings.dsp, settings.tone_gain_db)
        if settings.mode in {"guard", "guard_dsp"}:
            from azmo_effects_vendor.pitch_guard import PitchGuard
            self.guard = PitchGuard(settings.guard_config)
        else:
            self.guard = None

    def begin_stream_passage(self):
        if self.tone is not None:
            self.tone.begin_passage()

    def process(self, samples, sample_rate: int = 24000):
        """Return (mono float32 audio, content-free processing metrics).

        In guard modes each call is a complete synthesis chunk, so its tail is
        final. demon_tone accepts continuous blocks with persistent processors.
        Upstream register-aware and pitch-following experiments stay disabled.
        Errors propagate; enabled processing must never silently become raw.
        """
        import numpy as np

        started = time.perf_counter()
        audio = np.asarray(samples, dtype=np.float32)
        if sample_rate != 24000 or audio.ndim != 1 or not 0 < audio.size <= sample_rate * 20 or not np.isfinite(audio).all():
            raise ValueError("invalid_effect_audio")
        input_peak = float(np.max(np.abs(audio)))
        report = None
        out = audio
        if self.tone is not None:
            out = self.tone.process(out)
        if self.guard is not None and input_peak > 1e-8:
            out, report = self.guard.apply(out, sample_rate, final=True)
            if self.settings.mode == "guard_dsp":
                from azmo_effects_vendor.demon_dsp import apply_azmo_voice
                out = apply_azmo_voice(out, sample_rate, self.settings.direction, self.settings.dsp, self.anchor)
        out = np.asarray(out, dtype=np.float32)
        if out.ndim != 1 or not 0 < out.size <= audio.size or not np.isfinite(out).all():
            raise RuntimeError("invalid_effect_output")
        peak_before_safety = float(np.max(np.abs(out)))
        if self.settings.mode in {"guard", "guard_dsp"}:
            if peak_before_safety > 0:
                self.safety_gain = min(self.safety_gain, .95 / peak_before_safety)
            out = out * self.safety_gain
        peak = float(np.max(np.abs(out)))
        self.chunks += 1
        metrics = {
            "mode": self.settings.mode, "chunk": self.chunks,
            "processing_ms": round((time.perf_counter() - started) * 1000, 3),
            "input_samples": int(audio.size), "output_samples": int(out.size),
            "input_peak": input_peak, "output_peak": peak,
            "peak_before_safety": peak_before_safety, "safety_gain": self.safety_gain,
            "guard_acted": bool(report and report.acted),
            "tail_cut_ms": report.cut_ms if report else 0,
            "hold_semitones": report.hold_semitones if report else 0,
            "shifted_regions": len(report.shifted) if report else 0,
            "median_hz": report.median_hz if report else None,
            "tone_gain_db": self.settings.tone_gain_db if self.tone is not None else None,
        }
        return out, metrics
