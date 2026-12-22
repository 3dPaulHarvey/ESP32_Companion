"""The pitch guard: keep the clone in his register.

(pitch_guard.py until S7, 2026-10-10; renames.toml. ``PitchGuardStep`` is
the guard as a Stage step, paired with XTTS only in profiles/voice.py.)

XTTS occasionally does two things with this voice that no direction asked for
(measured 2026-09-12 on 28 rendered lines, raw output before the DSP):

* **A whine after the words.** Roughly one render in ten carries a quiet,
  pure tone in the 230-270 Hz range after the last word - almost two octaves
  above his 70 Hz register, 10-35 dB below the speech, and the DSP's
  compressor then brings it right up. It is a generation artefact with no
  words in it (the text was fully spoken before the pause that precedes it).
  The guard cuts it.
* **A sentence a few semitones high.** Two of 28 renders sat 2.4-3.0 semitones
  above the register for their whole length: the same voice, pitched up. The
  guard shifts such a chunk down toward the register - gently, and never by
  more than ``hold_max_shift`` semitones.

Emphasis rises of a few semitones for half a second are not touched: that is
delivery, not a defect.

Everything here works on the raw synthesis, before ``voice_dsp``, so the
approved DSP chain sees a clip that is already in register. When nothing is
wrong - the common case - the audio is returned untouched, sample for sample.

Detection is deliberately cheap. A whine is found spectrally (50 ms frames: a
tonal peak well above the register with almost no energy in the register's
own band), because the pitch trackers that would catch a quiet tone reliably
cost seconds per chunk. The register itself is read with WORLD's DIO plus
StoneMask (~80 ms for a 5 s clip) over the frames that are speech.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

from .compat import PitchGuardConfig

_log = logging.getLogger(__name__)

_FRAME_MS = 50
_HOP_MS = 25
_BAND = (40.0, 800.0)      # where a voice, or a whine, has its fundamental
_REGISTER_BAND = 120.0     # his speech has energy below this; a whine has none
_AUDIBLE_BELOW_PEAK_DB = 40.0
_SPEECH_BELOW_PEAK_DB = 30.0
_TONALITY_DB = 15.0
_LOW_RATIO = 0.15
_CROSSFADE_MS = 40
_RELEASE_MS = 150          # a last word's natural decay is kept before any cut


@dataclass
class GuardReport:
    """What the guard saw and did to one clip."""

    register_hz: float
    median_hz: float | None = None
    cut_ms: float = 0.0                 # trailing whine removed
    shifted: list[tuple[float, float, float]] = field(default_factory=list)  # (start_s, end_s, semitones)
    hold_semitones: float = 0.0         # whole-clip shift applied (negative = down)

    @property
    def acted(self) -> bool:
        return self.cut_ms > 0 or bool(self.shifted) or self.hold_semitones != 0.0

    def describe(self) -> str:
        parts = []
        if self.cut_ms:
            parts.append(f"cut a {self.cut_ms:.0f} ms whine after the words")
        for start, end, semis in self.shifted:
            parts.append(f"shifted {start:.2f}-{end:.2f} s by {semis:+.1f} st")
        if self.hold_semitones:
            parts.append(f"held the register ({self.hold_semitones:+.1f} st)")
        return "; ".join(parts) or "in register"


def _semitones(hz: float, register_hz: float) -> float:
    return 12.0 * math.log2(max(hz, 1e-6) / register_hz)


def _runs(mask) -> list[tuple[int, int]]:
    """[start, end) index ranges of True runs."""
    runs: list[tuple[int, int]] = []
    start = None
    for i, flag in enumerate(mask):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, len(mask)))
    return runs


#: The register-aware between-words shift (``PitchGuard._in_register_cap``):
#: built 2026-10-20, OFF until Tim's ear says otherwise (``azmo dev ab --fix
#: guard``). A constant, not a config key: the key budget is spent. Read at
#: each call, so the A/B's arms can set it (profiles/voice.py ``stage_switch``,
#: driven by apps/dev/ab.py ``render_switch_ab``).
REGISTER_AWARE = False
#: A region's own median this close above his register is in it.
_IN_REGISTER_ST = 5.0


class PitchGuard:
    def __init__(self, config: PitchGuardConfig) -> None:
        self.config = config
        self.last: GuardReport | None = None

    # -- analysis ---------------------------------------------------------------
    def _frames(self, audio, sample_rate: int):
        import numpy as np

        win = int(sample_rate * _FRAME_MS / 1000)
        hop = int(sample_rate * _HOP_MS / 1000)
        count = max(0, (len(audio) - win) // hop + 1)
        if count == 0:
            return None
        index = np.arange(win)[None, :] + hop * np.arange(count)[:, None]
        frames = audio[index]
        rms_db = 20 * np.log10(np.sqrt(np.mean(frames ** 2, axis=1)) + 1e-9)
        spectrum = np.abs(np.fft.rfft(frames * np.hanning(win), axis=1))
        freqs = np.fft.rfftfreq(win, 1 / sample_rate)
        band = (freqs >= _BAND[0]) & (freqs <= _BAND[1])
        low = (freqs >= _BAND[0]) & (freqs <= _REGISTER_BAND)
        in_band = spectrum[:, band]
        dominant = freqs[band][np.argmax(in_band, axis=1)]
        tonality = 20 * np.log10((in_band.max(axis=1) + 1e-9) / (np.median(in_band, axis=1) + 1e-9))
        energy = (in_band ** 2).sum(axis=1) + 1e-12
        low_ratio = (spectrum[:, low] ** 2).sum(axis=1) / energy
        return rms_db, dominant, tonality, low_ratio, hop, win

    def _median_f0(self, audio, sample_rate: int) -> float | None:
        """Median F0 of the voiced frames, via WORLD (fast and honest on a
        deep voice). None when pyworld is missing or nothing is voiced."""
        try:
            import numpy as np

            ceiling = self.config.register_hz * 2 ** (self.config.glitch_semitones / 12)
            voiced = voiced_f0(audio, sample_rate, ceiling)
        except ImportError:
            return None
        if len(voiced) < 20:      # under 100 ms of voicing: nothing to judge
            return None
        return float(np.median(voiced))

    # -- surgery ----------------------------------------------------------------
    @staticmethod
    def _shift(audio, sample_rate: int, semitones: float):
        import numpy as np
        from pedalboard import PitchShift

        return np.asarray(PitchShift(semitones=semitones)(np.asarray(audio, dtype="float32"), sample_rate),
                          dtype="float32").reshape(-1)

    def _shift_region(self, audio, sample_rate: int, start: int, end: int, semitones: float):
        import numpy as np

        out = np.array(audio, dtype="float32", copy=True)
        segment = out[start:end]
        shifted = self._shift(segment, sample_rate, semitones)[: len(segment)]
        if len(shifted) < len(segment):
            shifted = np.pad(shifted, (0, len(segment) - len(shifted)))
        fade = min(sample_rate * _CROSSFADE_MS // 1000, len(segment) // 2)
        ramp = np.linspace(0.0, 1.0, fade, dtype="float32") if fade else np.zeros(0, dtype="float32")
        mixed = shifted.copy()
        if fade:
            mixed[:fade] = segment[:fade] * (1 - ramp) + shifted[:fade] * ramp
            mixed[-fade:] = shifted[-fade:] * (1 - ramp) + segment[-fade:] * ramp
        out[start:end] = mixed
        return out

    # -- the guard ----------------------------------------------------------------
    def apply(self, audio, sample_rate: int, *, hold: float | None = None, final: bool = True):
        """Return (audio, report). Untouched audio comes back as the same object.

        For a chunk arriving in pieces: ``hold`` is the register shift already
        decided on the chunk's first piece (0.0 for none), applied as is so the
        register cannot jump between pieces; ``final`` is False for every
        piece but the last, since only the last can have a whine after the
        words. The report's ``hold_semitones`` is what a later piece passes.

        Every piece is looked at (2026-10-20): a later piece skips only the
        register's analysis, never the whine cut (on its ``final``) or the
        between-words shift. Until then a later piece came back untouched,
        so about 93% of a story's pass was never checked. On a later piece the
        between-words shift is always the register-aware one (``aware``):
        its flat shift dropped an in-register syllable with a weak
        fundamental by up to 12 st (the low-syllable spec, row 3), and a
        later piece never had that shift before, so the safety net brings
        no new low syllable. ``REGISTER_AWARE`` still decides the first
        piece and the whole line - Tim's A/B.
        """
        import numpy as np

        config = self.config
        report = GuardReport(register_hz=config.register_hz)
        self.last = report
        if not config.enabled:
            return audio, report
        mono = np.asarray(audio, dtype="float32").reshape(-1)
        out, changed = self._whines(mono, sample_rate, report, final, aware=hold is not None)
        if hold is not None:
            # Decided already: the same shift, or none, no re-analysis.
            if hold:
                report.hold_semitones = hold
                return self._shift(out, sample_rate, hold), report
            return (out, report) if changed else (audio, report)

        # 3) The whole chunk sitting high: bring it back toward the register.
        median = self._median_f0(out, sample_rate)
        report.median_hz = median
        if median is not None:
            above = _semitones(median, config.register_hz)
            if above > config.hold_semitones:
                semis = -min(above - config.hold_semitones + 1.0, config.hold_max_shift)
                out = self._shift(out, sample_rate, semis)
                report.hold_semitones = semis
                changed = True

        if changed:
            _log.info("pitch guard: %s", report.describe())
            return out, report
        return audio, report

    def _whines(self, mono, sample_rate: int, report: GuardReport, final: bool, *, aware: bool = False):
        """Steps 1 and 2: the whine after the last word cut (``final`` only),
        a whine between words pitched down - on a piece that is not
        ``final`` that includes one after its last word, since the pass goes
        on. ``aware`` forces the register-aware shift. Returns (audio, changed).

        Each piece is its own buffer: a whine that crosses a piece seam is
        shifted on each side, but each side crossfades back to the original
        over its last (or first) 40 ms, so the tone returns to its own pitch
        for up to 80 ms at the seam (click-free, since the original is
        continuous there; tests/test_story_voice.py pins it)."""
        import numpy as np

        config = self.config
        if len(mono) < sample_rate // 4:
            return mono, False
        analysed = self._frames(mono, sample_rate)
        if analysed is None:
            return mono, False
        rms_db, dominant, tonality, low_ratio, hop, win = analysed
        peak = float(rms_db.max())
        glitch_hz = config.register_hz * 2 ** (config.glitch_semitones / 12)
        audible = rms_db > peak - _AUDIBLE_BELOW_PEAK_DB
        speech = (rms_db > peak - _SPEECH_BELOW_PEAK_DB) & (low_ratio >= _LOW_RATIO)
        whine = audible & (dominant >= glitch_hz) & (tonality > _TONALITY_DB) & (low_ratio < _LOW_RATIO)
        if not speech.any():
            return mono, False
        min_frames = max(1, round(config.glitch_min_ms / _HOP_MS))
        last_speech = int(np.max(np.where(speech)[0]))
        out = mono
        changed = False

        # 1) A whine after the last word: cut from where it starts.
        tail = whine.copy()
        tail[: last_speech + 1] = False
        if final and tail.sum() >= min_frames:
            first = int(np.min(np.where(tail)[0]))
            # Never cut into the words: the cut lands after the last speech
            # frame and its natural decay have played out.
            release = int(sample_rate * _RELEASE_MS / 1000)
            cut_at = max(first * hop, (last_speech + 1) * hop + win + release)
            cut_at = min(cut_at, len(mono))
            if cut_at < len(mono) - int(sample_rate * 0.05):
                fade = min(int(sample_rate * config.tail_fade_ms / 1000), cut_at)
                out = np.array(mono[:cut_at], dtype="float32", copy=True)
                if fade:
                    out[-fade:] *= np.linspace(1.0, 0.0, fade, dtype="float32")
                report.cut_ms = (len(mono) - cut_at) / sample_rate * 1000
                changed = True

        # 2) A whine between words (rare): pitch it down, capped, crossfaded.
        mid = whine.copy()
        if final:
            mid[last_speech + 1:] = False
        for start, end in _runs(mid):
            if end - start < min_frames:
                continue
            run_dominant = float(np.median(dominant[start:end]))
            excess = _semitones(run_dominant, config.register_hz) - config.hold_semitones
            semis = -min(max(excess, 0.0), config.glitch_max_shift)
            s0 = max(0, start * hop - win)
            s1 = min(len(out), end * hop + win)
            if (aware or REGISTER_AWARE) and semis < -0.5:      # read per call: the A/B flips it
                semis = self._in_register_cap(out[s0:s1], sample_rate, semis)
            if semis >= -0.5:
                continue
            out = self._shift_region(out, sample_rate, s0, s1, semis)
            report.shifted.append((s0 / sample_rate, s1 / sample_rate, semis))
            changed = True
        return out, changed

    def _in_register_cap(self, region, sample_rate: int, semis: float) -> float:
        """The register-aware shift (2026-10-20, the low-syllable spec's F2;
        off until Tim's verdict, ``REGISTER_AWARE``): a region whose own
        voiced median sits within ``_IN_REGISTER_ST`` above his register is
        a syllable with a weak fundamental, not a whine - no shift; else the
        shift is capped at how far that median sits above the register,
        never the flat ``glitch_max_shift`` that dropped such a syllable 12
        st. Unread (too little voicing, or no pyworld): the shift as before."""
        import numpy as np

        try:
            voiced = voiced_f0(region, sample_rate, _BAND[1])
        except ImportError:
            return semis
        if len(voiced) < 20:
            return semis
        above = _semitones(float(np.median(voiced)), self.config.register_hz)
        if above <= _IN_REGISTER_ST:
            return 0.0
        return max(semis, -above)


def f0_track(audio, sample_rate: int, ceiling_hz: float, frame_ms: float = 5.0):
    """The F0 of every ``frame_ms`` frame, in Hz, 0 where unvoiced: WORLD's
    DIO plus StoneMask from 40 Hz to ``ceiling_hz`` (the following growl's
    gate reads it, demon_dsp.py). Raises ImportError without pyworld."""
    import numpy as np
    import pyworld as pw

    x = np.ascontiguousarray(audio, dtype=np.float64)
    f0, t = pw.dio(x, sample_rate, f0_floor=40.0, f0_ceil=float(ceiling_hz), frame_period=frame_ms)
    return pw.stonemask(x, f0, t, sample_rate)


def voiced_f0(audio, sample_rate: int, ceiling_hz: float):
    """The F0 of each voiced 5 ms frame, in Hz (``f0_track``'s voiced
    frames). The guard reads his register with it under a ceiling of
    ``glitch_semitones`` up; the tone renders' meter (push plan P9,
    profiles/voice.py ``tone_meter``) with one high enough that a line
    pitched up shows as high, not unvoiced. Raises ImportError without
    pyworld."""
    f0 = f0_track(audio, sample_rate, ceiling_hz)
    return f0[f0 > 0]


def guard_for(config: PitchGuardConfig | None) -> PitchGuard | None:
    if config is None or not config.enabled:
        return None
    return PitchGuard(config)


__all__ = ["REGISTER_AWARE", "GuardReport", "PitchGuard", "f0_track", "guard_for", "voiced_f0"]
