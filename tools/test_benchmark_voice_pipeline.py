"""Production benchmark adapter checks with fake PCM; no model or GPU."""
import asyncio
from types import SimpleNamespace
import unittest

import numpy as np

from benchmark_voice_pipeline import render, select_effects


class FakeVoice:
    def __init__(self):
        self.ready, self.stalled, self.active_job = True, False, None
        self.queue = asyncio.Queue()
        self.effects_mode = 'raw'
        self.effects = object()
        self.np = np
        self.torch = SimpleNamespace(cuda=SimpleNamespace(synchronize=lambda: None,
            reset_peak_memory_stats=lambda: None, max_memory_allocated=lambda: 1048576,
            max_memory_reserved=lambda: 2097152))
        self.last_metrics = {}
        self.gap_bytes = 8
        self.calls, self.closed = [], []
        self.hold = False

    def new_reply_effects(self):
        return object()

    async def stream(self, text, effect):
        self.calls.append(text)
        try:
            yield b'\x01\x00' * 10
            if self.hold:
                await asyncio.sleep(5)
            yield b'\x02\x00' * 10
        finally:
            self.closed.append(text)
            self.last_metrics = {'characters': len(text)}


class PipelineBenchmarkTests(unittest.IsolatedAsyncioTestCase):
    async def test_effect_swap_rejects_active_queued_and_unhealthy_voice(self):
        factory = SimpleNamespace(mode='demon_tone')
        voice = FakeVoice()
        old_effects = voice.effects
        voice.active_job = object()
        with self.assertRaisesRegex(RuntimeError, 'benchmark_voice_not_idle'):
            select_effects(voice, factory)
        self.assertIs(voice.effects, old_effects)
        voice.active_job = None
        voice.queue.put_nowait(object())
        with self.assertRaises(RuntimeError):
            select_effects(voice, factory)
        voice.queue.get_nowait()
        voice.stalled = True
        with self.assertRaises(RuntimeError):
            select_effects(voice, factory)
        voice.stalled = False
        select_effects(voice, factory)
        self.assertEqual(voice.effects_mode, 'demon_tone')
        self.assertIs(voice.effects, factory)

    async def test_real_chunker_and_gap_accounting_preserve_all_frames(self):
        voice = FakeVoice()
        report, pcm = await render(voice, 'I am listening. Ask your question.', deadline=float('inf'))
        self.assertEqual(voice.calls, ['I am listening.', 'Ask your question.'])
        self.assertEqual(voice.closed, voice.calls)
        expected = b'\x01\x00' * 10 + b'\x02\x00' * 10
        self.assertEqual(pcm, expected + bytes(8) + expected)
        self.assertEqual(report['pcm_frames'], 4)
        self.assertEqual(report['clipped_pcm_samples'], 0)
        self.assertAlmostEqual(report['speech_audio_seconds'], 80 / 48000)
        self.assertEqual(report['peak_gpu_allocated_mib'], 1)
        self.assertEqual(report['peak_gpu_reserved_mib'], 2)
        self.assertEqual(len(report['jobs']), 2)
        self.assertLessEqual(report['first_pcm_seconds'], report['generation_seconds'])

    async def test_measurement_deadline_closes_partial_stream(self):
        import time
        voice = FakeVoice()
        voice.hold = True
        with self.assertRaises(TimeoutError):
            await render(voice, 'A public test.', deadline=time.perf_counter() + .02)
        self.assertEqual(voice.closed, ['A public test.'])


if __name__ == '__main__':
    unittest.main()
