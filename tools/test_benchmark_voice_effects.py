"""Effects benchmark measurement contracts; synthetic PCM, no GPU/network."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import wave

import numpy as np

from benchmark_voice_effects import active_start, read_wav, run, summarize
from voice_effects import VoiceEffects


class EffectsBenchmarkTests(unittest.TestCase):
    def test_onset_uses_absolute_floor_and_relative_peak(self):
        self.assertIsNone(active_start(np.full(100, .0001, dtype=np.float32)))
        source = np.array([0, .0001, .001, .1, 0], dtype=np.float32)
        self.assertEqual(active_start(source), 2)

    def test_wav_input_rejects_wrong_rate_and_truncation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'synthetic.wav'
            with wave.open(str(path), 'wb') as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(b'\x00\x01' * 10)
            with self.assertRaisesRegex(ValueError, 'expected_mono_pcm16_24k'):
                read_wav(path)
            with wave.open(str(path), 'wb') as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(24000)
                wav.writeframes(b'\x00\x01' * 10)
            path.write_bytes(path.read_bytes()[:-2])
            with self.assertRaisesRegex(ValueError, 'truncated_audio'):
                read_wav(path)

    def test_raw_replay_preserves_duration_and_zero_clipping(self):
        source = (.2 * np.sin(np.arange(3000) * .05)).astype(np.float32)
        result, encoded = run(VoiceEffects({}), source, 1024)
        self.assertFalse(result['requires_complete_passage'])
        self.assertEqual(result['blocks'], 3)
        self.assertEqual(len(encoded), len(source))
        self.assertEqual(result['clipped_samples'], 0)
        self.assertLess(abs(result['rms_gain_db']), .001)
        self.assertGreaterEqual(result['first_output_cpu_ms'], result['constructor_ms'])

    def test_whole_passage_mode_is_not_reported_as_early_streaming(self):
        lengths = []
        def process(audio):
            lengths.append(len(audio))
            return audio, {}
        factory = SimpleNamespace(mode='guard', new_reply=lambda: SimpleNamespace(process=process))
        result, _ = run(factory, np.ones(3000, dtype=np.float32) * .1, 1024)
        self.assertTrue(result['requires_complete_passage'])
        self.assertEqual(lengths, [3000])

    def test_summary_keeps_causal_and_full_passage_arms_separate(self):
        source = np.ones(1024, dtype=np.float32) * .1
        row, _ = run(VoiceEffects({}), source, 1024)
        row.update(fixture='synthetic')
        summary = summarize([row, row])
        self.assertEqual(summary['synthetic']['raw']['runs'], 2)
        self.assertFalse(summary['synthetic']['raw']['requires_complete_passage'])


if __name__ == '__main__':
    unittest.main()
