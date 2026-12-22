"""Offline effects contracts: synthetic tones, no model/GPU/network/audio device."""
import copy
import importlib.metadata
import unittest
from unittest.mock import patch

import voice_effects as effects

try:
    import numpy as np
except ImportError:
    np = None


def test_profile():
    # Synthetic configuration, not the private character profile.
    return {
        "synthesis": {"default_tone": "test"},
        "tones": {"test": {"weight": .2}},
        "delivery": {"default_sub": .05, "default_reverb": .02},
        "dsp": {
            "enabled": True, "use_world": False,
            "intensity_bias": .4, "heaviness_variation": .1,
            "pitch_ratio_light": 1., "pitch_ratio_heavy": 1.,
            "formant_ratio_light": 1., "formant_ratio_heavy": 1.,
            "drive_light_db": 2., "drive_heavy_db": 6.,
            "reverb_wet_light": .01, "reverb_wet_heavy": .03,
            "legion_threshold": .9, "growl_threshold": .8,
            "grit_gain_db": -20., "grit_threshold": .1, "grit_drive_db": 8.,
            "mud_cut_hz": 300., "mud_cut_gain_db": -2., "mud_cut_q": 1.,
            "clarity_hz": 2500., "clarity_gain_db": 2., "clarity_q": 1.,
            "presence_hz": 6000., "presence_gain_db": 2.,
            "air_hz": 4000., "air_gain_db": -20.,
        },
    }


def voice(hz=70, seconds=1.5, level=.4):
    t = np.arange(int(24000 * seconds)) / 24000
    signal = sum(np.sin(2 * np.pi * hz * harmonic * t) / harmonic for harmonic in range(1, 7))
    return np.asarray(signal / max(abs(signal)) * level, dtype=np.float32)


def installed():
    try:
        return np is not None and all(importlib.metadata.version(k) == v for k, v in effects.EFFECT_VERSIONS.items())
    except importlib.metadata.PackageNotFoundError:
        return False


class ConfigurationTests(unittest.TestCase):
    def test_unknown_mode_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid_effect_mode"):
            effects.VoiceEffects({}, "anything")

    def test_raw_needs_no_effect_dependencies_or_profile(self):
        with patch.object(effects, "_dependencies", side_effect=AssertionError("should not load")):
            self.assertEqual(effects.VoiceEffects({}).mode, "raw")

    def test_enabled_missing_dependencies_fail_closed(self):
        with patch.object(effects.importlib.metadata, "version", side_effect=importlib.metadata.PackageNotFoundError):
            with self.assertRaisesRegex(RuntimeError, "effect_dependency_missing"):
                effects.VoiceEffects(test_profile(), "guard")

    def test_enabled_wrong_version_fails_closed(self):
        with patch.object(effects.importlib.metadata, "version", return_value="0.0.0"):
            with self.assertRaisesRegex(RuntimeError, "effect_dependency_version"):
                effects.VoiceEffects(test_profile(), "guard")

    def test_invalid_profile_rejected_before_processing(self):
        for key, value in (("use_world", True), ("enabled", False), ("clarity_gain_db", float("nan")), ("presence_hz", 24000)):
            profile = test_profile()
            profile["dsp"][key] = value
            with self.subTest(key=key), patch.object(effects, "_dependencies"), self.assertRaisesRegex(ValueError, "invalid_effect_settings"):
                effects.VoiceEffects(profile, "guard_dsp")

    def test_missing_profile_rejected(self):
        with patch.object(effects, "_dependencies"), self.assertRaisesRegex(ValueError, "invalid_effect_settings"):
            effects.VoiceEffects({}, "guard_dsp")

    def test_experimental_switches_stay_off(self):
        from azmo_effects_vendor import demon_dsp, pitch_guard
        self.assertFalse(demon_dsp.GROWL_FOLLOWS_PITCH)
        self.assertFalse(pitch_guard.REGISTER_AWARE)

    def test_demon_tone_rejects_noncausal_primary_shift_and_invalid_fixed_gain(self):
        for key, value in [('pitch_ratio_light', .9), ('formant_ratio_heavy', .8)]:
            profile = test_profile()
            profile['dsp'][key] = value
            with self.subTest(key=key), patch.object(effects, '_dependencies'), self.assertRaisesRegex(ValueError, 'demon_tone_requires_unshifted_primary'):
                effects.VoiceEffects(profile, 'demon_tone')
        for value in (True, -19, 1, float('nan')):
            profile = test_profile()
            profile['runtime_demon_tone_gain_db'] = value
            with self.subTest(gain=value), patch.object(effects, '_dependencies'), self.assertRaisesRegex(ValueError, 'invalid_effect_settings'):
                effects.VoiceEffects(profile, 'demon_tone')


@unittest.skipUnless(np is not None, "NumPy not installed")
class AudioValidationTests(unittest.TestCase):
    def test_raw_is_sample_identical(self):
        audio = voice()
        out, metrics = effects.VoiceEffects({}).new_reply().process(audio)
        self.assertIs(out, audio)
        self.assertTrue(np.array_equal(out, audio))
        self.assertFalse(metrics["guard_acted"])

    def test_invalid_audio_is_rejected(self):
        for audio, rate in ((np.array([]), 24000), (np.array([float("nan")]), 24000), (np.zeros((10, 2)), 24000), (voice(), 16000), (np.zeros(480001), 24000)):
            with self.subTest(rate=rate, shape=audio.shape), self.assertRaisesRegex(ValueError, "invalid_effect_audio"):
                effects.VoiceEffects({}).new_reply().process(audio, rate)

    def test_raw_preserves_finite_overrange_input_for_existing_pcm_limiter(self):
        audio = np.array([-2.0, 0.0, 2.0], dtype=np.float32)
        out, _ = effects.VoiceEffects({}).new_reply().process(audio)
        self.assertTrue(np.array_equal(out, audio))


@unittest.skipUnless(installed(), "Pinned effects dependencies not installed")
class KernelTests(unittest.TestCase):
    def test_demon_tone_has_no_guard_or_pitch_shifter(self):
        reply = effects.VoiceEffects(test_profile(), 'demon_tone').new_reply()
        self.assertIsNone(reply.guard)
        self.assertFalse(any(type(plugin).__name__ == 'PitchShift' for board in [*reply.tone.layers, reply.tone.master] for plugin in board))

    def test_demon_tone_outputs_first_block_without_buffering_or_changing_length(self):
        reply = effects.VoiceEffects(test_profile(), 'demon_tone').new_reply()
        source = voice(seconds=.05)
        out, metrics = reply.process(source)
        self.assertEqual(out.shape, source.shape)
        self.assertGreater(np.max(abs(out)), .001)
        self.assertTrue(np.isfinite(out).all())
        self.assertEqual(metrics['tone_gain_db'], -6)
        self.assertFalse(metrics['guard_acted'])

    def test_demon_tone_preserves_state_across_arbitrary_block_boundaries(self):
        source = np.concatenate([voice(seconds=.7), voice(90, seconds=.8), np.zeros(2400)]).astype(np.float32)
        factory = effects.VoiceEffects(test_profile(), 'demon_tone')
        whole, _ = factory.new_reply().process(source)
        reply = factory.new_reply()
        pieces = [reply.process(source[i:i+997])[0] for i in range(0, len(source), 997)]
        np.testing.assert_allclose(np.concatenate(pieces), whole, rtol=1e-5, atol=1e-6)

    def test_demon_tone_reply_state_is_isolated_and_inputs_unchanged(self):
        factory = effects.VoiceEffects(test_profile(), 'demon_tone')
        first, fresh = factory.new_reply(), factory.new_reply()
        source = voice(seconds=.2)
        expected = source.copy()
        first.process(source)
        np.testing.assert_array_equal(source, expected)
        silent, _ = fresh.process(np.zeros(4800, dtype=np.float32))
        np.testing.assert_array_equal(silent, np.zeros(4800, dtype=np.float32))

    def test_demon_tone_advances_state_over_existing_gap_without_emitting_audio(self):
        factory = effects.VoiceEffects(test_profile(), 'demon_tone')
        actual, expected = factory.new_reply(), factory.new_reply()
        actual.begin_stream_passage()
        expected.begin_stream_passage()
        for reply in (actual, expected):
            reply.process(voice(seconds=.2))
        self.assertIsNone(actual.begin_stream_passage())
        expected.process(np.zeros(2880, dtype=np.float32))
        a, _ = actual.process(voice(seconds=.2))
        b, _ = expected.process(voice(seconds=.2))
        np.testing.assert_array_equal(a, b)

    def test_demon_tone_does_not_normalize_quiet_opening_per_block(self):
        source = np.concatenate([voice(seconds=.2, level=.005), voice(seconds=.8, level=.4)])
        factory = effects.VoiceEffects(test_profile(), 'demon_tone')
        whole, _ = factory.new_reply().process(source)
        reply = factory.new_reply()
        pieces = [reply.process(source[:4800])[0], reply.process(source[4800:])[0]]
        combined = np.concatenate(pieces)
        # JUCE's block-edge state handling can differ at an abrupt amplitude
        # step. It must not create a new loudness frame for the louder piece.
        np.testing.assert_array_equal(combined[:4800], whole[:4800])
        for offset in range(4800, len(source) - 1200, 1200):
            a = np.sqrt(np.mean(whole[offset:offset+1200] ** 2))
            b = np.sqrt(np.mean(combined[offset:offset+1200] ** 2))
            self.assertLess(abs(20 * np.log10((b + 1e-12) / (a + 1e-12))), .1)

    def test_clean_register_is_unchanged(self):
        audio = voice()
        out, metrics = effects.VoiceEffects({}, "guard").new_reply().process(audio)
        self.assertTrue(np.array_equal(out, audio))
        self.assertFalse(metrics["guard_acted"])
        self.assertAlmostEqual(metrics["median_hz"], 70, delta=2)

    def test_high_register_is_bounded_to_three_semitones(self):
        audio = voice(100)
        out, metrics = effects.VoiceEffects({}, "guard").new_reply().process(audio)
        self.assertEqual(len(out), len(audio))
        self.assertEqual(metrics["hold_semitones"], -3)
        self.assertLessEqual(metrics["output_peak"], .950001)

    def test_trailing_whine_is_trimmed_after_speech(self):
        t = np.arange(24000) / 24000
        audio = np.concatenate([voice(), np.zeros(7200), .02 * np.sin(2 * np.pi * 250 * t)]).astype(np.float32)
        out, metrics = effects.VoiceEffects({}, "guard").new_reply().process(audio)
        self.assertGreater(metrics["tail_cut_ms"], 100)
        self.assertGreater(len(out), len(voice()))
        self.assertLess(len(out), len(audio))

    def test_dsp_output_is_finite_bounded_and_different(self):
        audio = voice()
        out, metrics = effects.VoiceEffects(test_profile(), "guard_dsp").new_reply().process(audio)
        self.assertEqual(len(out), len(audio))
        self.assertTrue(np.isfinite(out).all())
        self.assertLessEqual(metrics["output_peak"], .950001)
        self.assertFalse(np.array_equal(audio, out))

    def test_replies_have_separate_anchors_and_quiet_chunks_keep_anchor(self):
        factory = effects.VoiceEffects(test_profile(), "guard_dsp")
        first, second = factory.new_reply(), factory.new_reply()
        first.process(voice())
        anchored_peak = first.anchor.input_peak
        old_safety = first.safety_gain
        first.process(voice(level=.04))
        self.assertEqual(first.anchor.input_peak, anchored_peak)
        self.assertLessEqual(first.safety_gain, old_safety)
        self.assertIsNone(second.anchor.input_peak)
        second.process(voice(level=.04))
        self.assertLess(second.anchor.input_peak, first.anchor.input_peak)

    def test_silence_stays_silent_without_poisoning_anchor(self):
        reply = effects.VoiceEffects(test_profile(), "guard_dsp").new_reply()
        silence = np.zeros(24000, dtype=np.float32)
        out, _ = reply.process(silence)
        self.assertTrue(np.array_equal(out, silence))
        self.assertIsNone(reply.anchor.input_peak)
        reply.process(voice())
        self.assertGreater(reply.anchor.input_peak, .3)

    def test_broken_effect_output_fails_instead_of_becoming_raw(self):
        reply = effects.VoiceEffects(test_profile(), "guard_dsp").new_reply()
        with patch("azmo_effects_vendor.demon_dsp.apply_azmo_voice", return_value=np.array([float("nan")])):
            with self.assertRaisesRegex(RuntimeError, "invalid_effect_output"):
                reply.process(voice())

    def test_processing_does_not_modify_input(self):
        audio = voice()
        expected = copy.deepcopy(audio)
        effects.VoiceEffects(test_profile(), "guard_dsp").new_reply().process(audio)
        self.assertTrue(np.array_equal(audio, expected))


if __name__ == "__main__":
    unittest.main()
