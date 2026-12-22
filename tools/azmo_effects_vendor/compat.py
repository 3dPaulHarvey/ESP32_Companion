"""Small data interfaces replacing the upstream application/runtime imports.

GainAnchor and PitchGuardConfig follow Azmo-Testbench's MIT-licensed source.
DSP values and tone weights are supplied by the caller's private profile.
"""
from dataclasses import dataclass
from types import SimpleNamespace


class VoiceDspConfig(SimpleNamespace):
    """Validated by voice_effects before reaching the DSP kernel."""


@dataclass(frozen=True)
class VoiceDirection:
    preset: str
    tone_weight: float
    subharmonic_mix: float
    reverb_mix: float
    heaviness_push: float = 0.0


@dataclass(frozen=True)
class PitchGuardConfig:
    enabled: bool = True
    register_hz: float = 70.0
    glitch_semitones: float = 10.0
    glitch_min_ms: int = 120
    glitch_max_shift: float = 12.0
    tail_fade_ms: int = 30
    hold_semitones: float = 3.0
    hold_max_shift: float = 3.0


@dataclass
class GainAnchor:
    input_peak: float | None = None
    primary_peak: float | None = None
    output_peak: float | None = None
    growl_level: float | None = None

    def scale(self, name: str, measured: float) -> float:
        existing = getattr(self, name)
        if existing is None:
            setattr(self, name, measured)
            return measured
        return existing
