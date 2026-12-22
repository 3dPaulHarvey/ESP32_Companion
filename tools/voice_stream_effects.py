"""Causal Demon tone subset adapted from the vendored Azmo DSP chain.

The original EQ, grit, air, saturation, compressor, reverb and limiter settings
are retained. Rubber Band pitch layers and whole-passage peak normalization are
deliberately absent: they need future audio or introduce block-dependent gain.
Each reply owns persistent processors; reset=False preserves filter/envelope
and reverb state between native XTTS pieces. No lookahead buffer is added here.
The original MIT source and license are in azmo_effects_vendor/.
"""
from __future__ import annotations

from azmo_effects_vendor.demon_dsp import _fade, _lerp, heaviness


class DemonTone:
    def __init__(self, direction, config, gain_db: float):
        import numpy as np
        from pedalboard import (Compressor, Distortion, Gain, HighpassFilter,
                                HighShelfFilter, Limiter, LowpassFilter,
                                LowShelfFilter, PeakFilter, Pedalboard, Reverb)

        self.np = np
        self.gain_db = gain_db
        h = heaviness(direction, config)
        self.layers = []
        grit = _fade(h, config.grit_threshold)
        if grit > 0 and config.grit_gain_db > -55:
            self.layers.append(Pedalboard([
                HighpassFilter(140), LowpassFilter(1100),
                Distortion(drive_db=config.grit_drive_db),
                Compressor(threshold_db=-22, ratio=4.0, attack_ms=5, release_ms=120),
                Gain(gain_db=config.grit_gain_db - (1.0 - grit) * 6.0),
            ]))
        if config.air_gain_db > -55:
            self.layers.append(Pedalboard([
                HighpassFilter(config.air_hz), Distortion(drive_db=5),
                Gain(gain_db=config.air_gain_db),
            ]))
        wet = max(0.0, min(.15, _lerp(config.reverb_wet_light, config.reverb_wet_heavy, h)
                           + direction.reverb_mix * .2))
        self.master = Pedalboard([
            HighpassFilter(70), LowShelfFilter(150, gain_db=4),
            PeakFilter(cutoff_frequency_hz=config.mud_cut_hz, gain_db=config.mud_cut_gain_db,
                       q=config.mud_cut_q),
            PeakFilter(cutoff_frequency_hz=config.clarity_hz, gain_db=config.clarity_gain_db,
                       q=config.clarity_q),
            HighShelfFilter(config.presence_hz, gain_db=config.presence_gain_db),
            Distortion(drive_db=_lerp(config.drive_light_db, config.drive_heavy_db, h)),
            Compressor(threshold_db=-19, ratio=3.0, attack_ms=8, release_ms=140),
            Reverb(room_size=_lerp(.14, .30, h), damping=.5, wet_level=wet,
                   dry_level=1.0 - wet, width=.6),
            Limiter(threshold_db=-1, release_ms=80), Gain(gain_db=gain_db),
        ])
        self.passage_started = False

    def begin_passage(self, gap_samples: int = 2880):
        """Advance across the relay's existing 120 ms silent text gap.

        The relay already sends that gap. Advancing and discarding its wet tail
        here avoids replaying an old reverb tail when the next text piece starts,
        without adding PCM, waiting time or changing the transport protocol.
        """
        if self.passage_started and gap_samples:
            self.process(self.np.zeros(gap_samples, dtype=self.np.float32))
        self.passage_started = True

    def process(self, audio):
        np = self.np
        audio = np.asarray(audio, dtype=np.float32)
        if audio.ndim != 1 or not 0 < audio.size <= 24000 * 20 or not np.isfinite(audio).all():
            raise ValueError('invalid_effect_audio')
        # A fixed input frame, not a first-block peak estimate. Quiet openings
        # cannot turn up later words, and changing transport pieces cannot pump
        # the level. Fixed output attenuation offsets the compressor's loudness.
        mixed = audio.copy()
        for layer in self.layers:
            rendered = np.asarray(layer(audio, 24000, reset=False), dtype=np.float32)
            if rendered.shape != audio.shape:
                raise RuntimeError('stream_effect_buffered_audio')
            mixed += rendered
        out = np.asarray(self.master(mixed, 24000, reset=False), dtype=np.float32)
        if out.shape != audio.shape or not np.isfinite(out).all():
            raise RuntimeError('invalid_effect_output')
        return out
