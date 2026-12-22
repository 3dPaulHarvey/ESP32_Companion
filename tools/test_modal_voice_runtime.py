"""Deadline and cancellation checks without a GPU, cloud account or uploads."""
import asyncio
import time
import unittest
from unittest.mock import patch

from modal_voice_runtime import cancel_and_recover, summarize_runs, validate_window


class ModalVoiceRuntimeTests(unittest.TestCase):
    def test_window_rejects_unbounded_or_boolean_compute_requests(self):
        for value in (True, 29, 881, float('inf'), 900.0, '880'):
            with self.assertRaises(ValueError):
                validate_window(value)
        self.assertEqual(validate_window(880), 880)

    def test_summary_keeps_short_and_character_metrics_separate(self):
        fields = ('first_pcm_seconds', 'generation_seconds', 'audio_seconds',
                  'real_time_factor', 'max_pcm_gap_seconds', 'compute_seconds')
        rows = [{'fixture': fixture, **dict.fromkeys(fields, value)}
                for fixture, value in [('short', 1), ('short', 3), ('character', 9)]]
        result = summarize_runs(rows)
        self.assertEqual(result['short']['first_pcm_seconds']['median'], 2)
        self.assertEqual(result['character']['runs'], 1)
        self.assertEqual(summarize_runs([]), {})


class CancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_closes_generator_before_following_turn(self):
        closed = False
        class Voice:
            active_job = None
            stalled = False
            def new_reply_effects(self):
                return object()
            async def stream(self, *_):
                nonlocal closed
                try:
                    yield b'\x01\x00'
                    self.fail_if_consumed = True
                finally:
                    closed = True
        async def render(*_, **__):
            self.assertTrue(closed)
            return {'first_pcm_seconds': .2}, b'\x01\x00'
        with patch('benchmark_voice_pipeline.render', render):
            result = await cancel_and_recover(Voice(), time.perf_counter() + 1)
        self.assertGreaterEqual(result['cancel_to_next_first_pcm_seconds'], .2)

    async def test_cancel_deadline_stops_waiting_for_stuck_native_owner(self):
        class Voice:
            active_job = object()
            stalled = False
            def new_reply_effects(self):
                return object()
            async def stream(self, *_):
                yield b'\x01\x00'
        with self.assertRaises(TimeoutError):
            await cancel_and_recover(Voice(), time.perf_counter() + .02)


if __name__ == '__main__':
    unittest.main()
