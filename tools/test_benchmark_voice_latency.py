"""Offline benchmark measurement contracts; never loads XTTS or touches CUDA."""
from contextlib import nullcontext
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

try:
    import numpy as np
except ImportError:
    np = None

import benchmark_voice_latency as benchmark


class OutputTests(unittest.TestCase):
    def test_report_retries_transient_replace_lock(self):
        temporary = Mock()
        temporary.replace.side_effect = [PermissionError("transient"), None]
        output = Mock()
        output.__truediv__ = Mock(side_effect=lambda name: temporary if name == "report.tmp" else "report.json")
        with patch.object(benchmark.time, "sleep") as sleep:
            benchmark.save_report(output, {"runs": []})
        self.assertEqual(temporary.replace.call_count, 2)
        sleep.assert_called_once_with(.1)

    def test_report_lock_retry_is_bounded(self):
        temporary = Mock()
        temporary.replace.side_effect = PermissionError("persistent")
        output = Mock()
        output.__truediv__ = Mock(side_effect=lambda name: temporary if name == "report.tmp" else "report.json")
        with patch.object(benchmark.time, "monotonic", side_effect=[0, 2]), patch.object(benchmark.time, "sleep") as sleep:
            with self.assertRaises(PermissionError):
                benchmark.save_report(output, {"runs": []})
        self.assertEqual(temporary.replace.call_count, 1)
        sleep.assert_not_called()

    def test_only_new_private_directory_is_allowed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(benchmark, "WORKSPACE", root), patch.dict(benchmark.os.environ, {"LOCALAPPDATA": ""}):
                target = root / "private" / "new_run"
                self.assertEqual(benchmark.private_output(target), target.resolve())
                with self.assertRaisesRegex(ValueError, "already_exists"):
                    benchmark.private_output(target)
                for unsafe in (root / "public_run", root / "private", root / "private" / ".." / "public_run"):
                    with self.assertRaisesRegex(ValueError, "must_be_private"):
                        benchmark.private_output(unsafe)

    @unittest.skipUnless(np is not None, "requires voice-preview NumPy")
    def test_wav_is_exclusive_and_correct_format(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "test.wav"
            pcm = np.array([0, 1000, -1000], dtype="<i2")
            benchmark.write_wav(path, pcm)
            with benchmark.wave.open(str(path), "rb") as wav:
                self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()), (1, 2, 24000))
                self.assertEqual(wav.readframes(3), pcm.tobytes())
            with self.assertRaises(FileExistsError):
                benchmark.write_wav(path, pcm)


@unittest.skipUnless(np is not None, "requires voice-preview NumPy")
class AudioTests(unittest.TestCase):
    def test_invalid_audio_is_rejected(self):
        for values in ([], [np.nan], [np.inf], [[.1, .2]], np.zeros(benchmark.MAX_SAMPLES + 1)):
            with self.subTest(kind=str(type(values))):
                with self.assertRaisesRegex(RuntimeError, "invalid_model_audio"):
                    benchmark.check_audio(np, values)

    def test_pcm_preserves_small_audio_and_safely_handles_overrange(self):
        pcm, gain = benchmark.pcm16(np, np.array([-.2, 0., .2]))
        self.assertEqual(gain, 1)
        np.testing.assert_array_equal(pcm, [-6553, 0, 6553])
        full, gain = benchmark.pcm16(np, np.array([-2., 0., 2.]))
        self.assertAlmostEqual(gain, .475)
        self.assertLessEqual(int(np.max(np.abs(full.astype(np.int32)))), 31129)
        metrics = benchmark.audio_metrics(np, np.array([-2., 0., 2.]), full)
        self.assertEqual(metrics["overrange_float_samples"], 2)
        self.assertEqual(metrics["clipped_pcm_samples"], 0)

    def test_stream_limiter_is_production_implementation(self):
        from voice_synthesis import streaming_pcm
        signal = np.array([-.95, -.1, 0, .4, .92, 1.2], dtype=np.float32)
        actual, _ = benchmark.pcm16(np, signal, streaming=True)
        self.assertEqual(actual.tobytes(), streaming_pcm(signal))

    def test_phrase_trim_removes_silence_and_does_not_cut_long_words(self):
        active = np.full(benchmark.RATE // 2, .1, dtype=np.float32)
        silence = np.zeros(benchmark.RATE, dtype=np.float32)
        result = benchmark.trim_phrase(np, np.concatenate((silence, active, silence)))
        self.assertEqual(len(result), len(active) + 2 * round(benchmark.RATE * .03))
        self.assertEqual((int(result[0]), int(result[-1])), (0, 0))
        with self.assertRaisesRegex(ValueError, "too_long"):
            benchmark.trim_phrase(np, np.full(benchmark.RATE * 2, .1, dtype=np.float32))
        with self.assertRaisesRegex(ValueError, "silent"):
            benchmark.trim_phrase(np, silence)

    def test_guard_uses_original_pcm_without_regeneration(self):
        source = [np.array([.1, .2], dtype=np.float32), np.array([-.2, .2], dtype=np.float32)]
        seen = []

        class Reply:
            def process(self, samples, sample_rate):
                seen.append(samples)
                return samples * .5, {"guard_acted": len(seen) == 1, "median_hz": 80}

        effects = SimpleNamespace(new_reply=lambda: Reply())
        metrics, pcm = benchmark.compare_guard(np, effects, source)
        self.assertIs(seen[0], source[0])
        self.assertIs(seen[1], source[1])
        self.assertTrue(metrics["guard_acted"])
        self.assertEqual(len(pcm), 4 + benchmark.RATE * 120 // 1000)


class MeasurementTests(unittest.TestCase):
    def test_projection_requires_prebuffer_and_counts_starvation(self):
        result = benchmark.projection([(1, 1200), (1.05, 2400), (1.4, 2400)])
        self.assertEqual(result["projected_playback_ready_seconds"], 1.05)
        self.assertAlmostEqual(result["projected_underrun_seconds"], .2)
        complete = benchmark.projection([(1, 1200)])
        self.assertEqual(complete["projected_playback_ready_seconds"], 1)
        self.assertEqual(complete["projected_underrun_seconds"], 0)

    def test_summary_keeps_modes_and_fixtures_separate(self):
        rows = [{"mode": "full", "fixture": "short", "first_pcm_seconds": value} for value in (1, 10, 3)]
        rows += [{"mode": "stream", "fixture": "short", "first_pcm_seconds": .5},
                 {"mode": "full", "fixture": "long", "first_pcm_seconds": 20}]
        summary = benchmark.summarize(rows)
        self.assertEqual(summary["full"]["short"]["first_pcm_seconds"], {"median": 3, "min": 1, "max": 10})
        self.assertEqual(summary["full"]["short"]["runs"], 3)
        self.assertEqual(summary["stream"]["short"]["first_pcm_seconds"]["median"], .5)

    def test_actual_production_chunking_changes_only_opening_policy(self):
        short = benchmark.FIXTURES["short"]
        self.assertEqual(benchmark.text_chunks(short, None), [short])
        self.assertEqual(benchmark.text_chunks(short, 50), ["I am listening.", "Ask your question."])
        long = benchmark.FIXTURES["character"]
        first = benchmark.text_chunks(long, 50)
        self.assertLessEqual(len(first[0]), 50)
        self.assertEqual(" ".join(first), long)

    @unittest.skipUnless(np is not None, "requires voice-preview NumPy")
    def test_native_stream_skips_empty_tail_and_closes_generator(self):
        class Tensor:
            def __init__(self, values): self.values = values
            def detach(self): return self
            def cpu(self): return self
            def float(self): return self
            def numpy(self): return np.asarray(self.values, dtype=np.float32)

        closed = []

        def stream(*args, **kwargs):
            try:
                yield Tensor([.1] * 2400)
                yield Tensor([])
            finally:
                closed.append(True)

        cuda = SimpleNamespace(synchronize=lambda: None, reset_peak_memory_stats=lambda: None,
                               max_memory_allocated=lambda: 1048576, max_memory_reserved=lambda: 2097152)
        torch = SimpleNamespace(cuda=cuda, no_grad=nullcontext, manual_seed=lambda seed: None)
        model = SimpleNamespace(inference_stream=stream)
        settings = {"seed": 4, "temperature": .7, "speed": 1., "language": "en"}
        metrics, raw, pcm = benchmark.generate(model, torch, np, settings, None, None,
                                                ["Hello.", "Again."], 10, float("inf"))
        self.assertEqual(len(closed), 2)
        self.assertEqual(len(raw), 2)
        self.assertEqual(len(pcm), 4800 + benchmark.RATE * 120 // 1000)
        self.assertEqual(metrics["pcm_blocks"], 3)
        self.assertEqual(metrics["peak_gpu_allocated_mib"], 1)
        self.assertTrue(metrics["first_pcm_seconds"] <= metrics["generation_seconds"])


if __name__ == "__main__":
    unittest.main()
