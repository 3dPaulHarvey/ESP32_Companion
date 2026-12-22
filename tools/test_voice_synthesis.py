"""Offline output ownership/cancellation checks. No GPU or provider is opened."""
import asyncio
from contextlib import aclosing, nullcontext
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest

import numpy as np

from voice_synthesis import MAX_AUDIO_BYTES, PCM_FRAME_BYTES, PCM_QUEUE_FRAMES, ResidentVoice, streaming_pcm


class PcmTests(unittest.TestCase):
    def test_limiter_is_bounded_and_independent_of_block_boundaries(self):
        values = np.array([-20, -1.5, -.95, -.9, -.3, 0, .3, .9, .95, 1.5, 20], dtype=np.float32)
        whole = streaming_pcm(values)
        pieces = streaming_pcm(values[:4]) + streaming_pcm(values[4:])
        self.assertEqual(whole, pieces)
        output = np.frombuffer(whole, dtype="<i2")
        self.assertLessEqual(np.max(np.abs(output.astype(np.int32))), round(.95 * 32767))
        self.assertTrue(np.all(np.diff(output.astype(np.int32)) >= 0))
        np.testing.assert_array_equal(output[3:8], np.rint(values[3:8] * 32767).astype(np.int16))

    def test_limiter_rejects_nonfinite_empty_multichannel_and_oversized_audio(self):
        for samples in ([], [np.nan], [np.inf], [[0, 0]], np.zeros(MAX_AUDIO_BYTES // 2 + 1)):
            with self.subTest(shape=np.asarray(samples).shape), self.assertRaisesRegex(RuntimeError, "invalid_synthesized_audio"):
                streaming_pcm(samples)

    def test_stream_requires_explicit_causal_combination(self):
        for mode in ("guard", "guard_dsp"):
            with self.assertRaisesRegex(ValueError, "streaming_requires_causal_effects"):
                ResidentVoice(Path("unused"), Path("unused"), mode, streaming=True)
        for size in (0, 3, 81, True, 3.5):
            with self.assertRaisesRegex(ValueError, "invalid_stream_settings"):
                ResidentVoice(Path("unused"), Path("unused"), "raw", streaming=True, stream_chunk_size=size)

    def test_demon_tone_stream_mode_is_accepted(self):
        voice = ResidentVoice(Path('unused'), Path('unused'), 'demon_tone', streaming=True)
        voice.executor.shutdown(wait=False, cancel_futures=True)

    def test_native_adapter_closes_model_generator_before_another_chunk_after_cancel(self):
        voice = ResidentVoice(Path("unused"), Path("unused"), "raw", streaming=True, stream_chunk_size=10)
        voice.settings = {"language": "en"}
        voice.temperature, voice.speed = .65, 1.0
        voice.conditioning, voice.speaker = object(), object()
        voice.torch = SimpleNamespace(no_grad=nullcontext)
        voice._seed = lambda: None
        generated, closed, settings = [], [], []
        samples = np.array([.2, -.2], dtype=np.float32)
        tensor = SimpleNamespace(detach=lambda: SimpleNamespace(cpu=lambda: SimpleNamespace(numpy=lambda: samples)))
        def native(*args, **kwargs):
            settings.append(kwargs)
            try:
                for index in range(3):
                    generated.append(index)
                    yield tensor
            finally:
                closed.append(True)
        voice.model = SimpleNamespace(inference_stream=native)
        stop = threading.Event()
        stream = voice._render_stream("test phrase", object(), stop)
        try:
            self.assertEqual(next(stream), streaming_pcm(samples))
            stop.set()
            with self.assertRaises(StopIteration):
                next(stream)
            self.assertEqual(generated, [0])
            self.assertEqual(closed, [True])
            self.assertEqual(settings[0]["stream_chunk_size"], 10)
            self.assertFalse(settings[0]["enable_text_splitting"])
        finally:
            stream.close()
            voice.executor.shutdown(wait=False, cancel_futures=True)

    def test_native_adapter_applies_causal_effect_to_each_block_without_waiting_for_the_end(self):
        voice = ResidentVoice(Path('unused'), Path('unused'), 'demon_tone', streaming=True)
        voice.settings = {'language': 'en'}
        voice.temperature, voice.speed = .65, 1.
        voice.conditioning, voice.speaker = object(), object()
        voice.torch = SimpleNamespace(no_grad=nullcontext)
        voice._seed = lambda: None
        samples = np.array([.2, -.2], dtype=np.float32)
        tensor = SimpleNamespace(detach=lambda: SimpleNamespace(cpu=lambda: SimpleNamespace(numpy=lambda: samples)))
        generated, processed, begun = [], [], []
        def native(*args, **kwargs):
            for index in range(3):
                generated.append(index)
                yield tensor
        def process(audio, sample_rate):
            self.assertEqual(sample_rate, 24000)
            processed.append(audio.copy())
            return audio * .5, {}
        effect = SimpleNamespace(begin_stream_passage=lambda: begun.append(True), process=process)
        voice.model = SimpleNamespace(inference_stream=native)
        stream = voice._render_stream('test phrase', effect, threading.Event())
        try:
            self.assertEqual(next(stream), streaming_pcm(samples * .5))
            self.assertEqual(generated, [0])
            self.assertEqual(len(processed), 1)
            self.assertEqual(begun, [True])
        finally:
            stream.close()
            voice.executor.shutdown(wait=False, cancel_futures=True)


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.voice = ResidentVoice(Path("unused"), Path("unused"), "raw", streaming=True)
        self.voice.ready = True
        self.voice.queue_seconds = .2
        self.voice.render_seconds = .5
        self.started = threading.Event()
        self.release = threading.Event()
        self.closed = threading.Event()
        self.calls = []
        self.voice.worker = asyncio.create_task(self.voice._work())

    async def asyncTearDown(self):
        self.release.set()
        await self.voice.close()

    async def wait_event(self, event):
        for _ in range(300):
            if event.is_set():
                return
            await asyncio.sleep(.001)
        self.fail("fake producer did not reach expected state")

    async def wait_full_buffer(self):
        for _ in range(1000):
            if self.voice.active_job is not None and self.voice.active_job.frames.qsize() == PCM_QUEUE_FRAMES:
                return
            await asyncio.sleep(.001)
        self.fail("fake producer did not fill its output buffer")

    async def test_first_audio_arrives_before_generation_finishes(self):
        def render(text, effects, stop):
            self.started.set()
            try:
                yield b"\x01\x02" * 100
                self.release.wait(2)
                if not stop.is_set():
                    yield b"\x03\x04" * 100
            finally:
                self.closed.set()
        self.voice._render_stream = render
        stream = self.voice.stream("a phrase", object())
        self.assertEqual(await asyncio.wait_for(anext(stream), .2), b"\x01\x02" * 100)
        self.assertFalse(self.release.is_set())
        self.assertFalse(self.closed.is_set())
        self.release.set()
        remaining = [part async for part in stream]
        self.assertEqual(remaining, [b"\x03\x04" * 100])
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.voice.last_metrics["audio_bytes"], 400)
        self.assertLessEqual(self.voice.last_metrics["first_pcm_ms"], self.voice.last_metrics["render_ms"])

    async def test_bounded_backpressure_and_close_unblocks_producer(self):
        def render(text, effects, stop):
            self.calls.append(text)
            if text == "fresh":
                yield b"\x03\x04" * 10
                return
            try:
                yield b"\x01\x02" * (PCM_FRAME_BYTES * 15 // 2)
            finally:
                self.closed.set()
        self.voice._render_stream = render
        stream = self.voice.stream("old", object())
        self.assertEqual(len(await anext(stream)), PCM_FRAME_BYTES)
        await self.wait_full_buffer()
        job = self.voice.active_job
        self.assertIsNotNone(job)
        self.assertEqual(job.frames.qsize(), PCM_QUEUE_FRAMES)
        self.assertLessEqual(job.max_queued_frames, PCM_QUEUE_FRAMES)
        self.assertFalse(self.closed.is_set())
        await stream.aclose()
        await self.wait_event(self.closed)
        self.assertEqual(await self.voice.synthesize("fresh", object()), b"\x03\x04" * 10)
        self.assertEqual(self.calls, ["old", "fresh"])
        self.assertTrue(self.voice.ready)

    async def test_cancellation_after_first_frame_stops_old_forwarding(self):
        output = []
        def render(text, effects, stop):
            try:
                for _ in range(100):
                    if stop.is_set():
                        return
                    yield b"\x01\x02" * 100
            finally:
                self.closed.set()
        self.voice._render_stream = render
        async def consume():
            async with aclosing(self.voice.stream("phrase", object())) as stream:
                async for frame in stream:
                    output.append(frame)
                    self.started.set()
                    await asyncio.sleep(2)  # simulate a blocked socket writer
        consumer = asyncio.create_task(consume())
        await self.wait_event(self.started)
        consumer.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await consumer
        await self.wait_event(self.closed)
        self.assertEqual(len(output), 1)
        self.assertTrue(self.voice.ready)

    async def test_slow_consumer_backpressure_does_not_exhaust_gpu_budget(self):
        self.voice.render_seconds = .05
        expected = b"\x01\x02" * (PCM_FRAME_BYTES * 12 // 2)
        self.voice._render_stream = lambda text, effects, stop: iter([expected])
        stream = self.voice.stream("phrase", object())
        first = await anext(stream)
        await self.wait_full_buffer()
        await asyncio.sleep(.12)  # Much longer than the compute-only budget.
        self.assertTrue(self.voice.ready)
        self.assertFalse(self.voice.stalled)
        self.assertEqual(self.voice.active_job.frames.qsize(), PCM_QUEUE_FRAMES)
        remaining = [part async for part in stream]
        self.assertEqual(first + b"".join(remaining), expected)
        self.assertGreater(self.voice.last_metrics["render_ms"], self.voice.render_seconds * 1000)
        self.assertGreater(self.voice.last_metrics["output_wait_ms"], 100)
        self.assertLess(self.voice.last_metrics["compute_ms"], self.voice.render_seconds * 1000)

    async def test_native_stall_after_backpressure_still_exhausts_gpu_budget(self):
        self.voice.render_seconds = .05
        def render(text, effects, stop):
            yield b"\x01\x02" * (PCM_FRAME_BYTES * 12 // 2)
            self.started.set()
            self.release.wait(2)  # Simulate native work that ignores cancel.
        self.voice._render_stream = render
        stream = self.voice.stream("phrase", object())
        await anext(stream)
        await self.wait_full_buffer()
        await asyncio.sleep(.12)
        self.assertTrue(self.voice.ready)
        async def drain():
            return [part async for part in stream]
        consuming = asyncio.create_task(drain())
        await self.wait_event(self.started)
        with self.assertRaisesRegex(RuntimeError, "synthesis_timeout"):
            await asyncio.wait_for(consuming, .15)
        self.assertTrue(self.voice.stalled)
        self.assertFalse(self.voice.ready)
        self.assertIsNotNone(self.voice.active_job)

    async def test_timed_out_native_stream_keeps_gpu_owner_and_fails_queue(self):
        self.voice.render_seconds = .04
        def render(text, effects, stop):
            self.calls.append(text)
            yield b"\x01\x02" * 10
            self.started.set()
            self.release.wait(2)  # deliberately ignores stop, like stuck CUDA
            if not stop.is_set():
                yield b"\x03\x04" * 10
        self.voice._render_stream = render
        stream = self.voice.stream("held", object())
        self.assertEqual(await anext(stream), b"\x01\x02" * 10)
        await self.wait_event(self.started)
        queued = asyncio.create_task(self.voice.synthesize("queued", object()))
        with self.assertRaisesRegex(RuntimeError, "synthesis_timeout"):
            await anext(stream)
        with self.assertRaisesRegex(RuntimeError, "synthesis_busy"):
            await queued
        self.assertTrue(self.voice.stalled)
        self.assertFalse(self.voice.ready)
        self.assertIsNotNone(self.voice.active_job)
        self.assertEqual(self.calls, ["held"])
        with self.assertRaisesRegex(RuntimeError, "synthesis_busy"):
            await self.voice.synthesize("new", object())

    async def test_queue_expiry_does_not_break_active_stream(self):
        self.voice.queue_seconds = .025
        def render(text, effects, stop):
            self.calls.append(text)
            if text == "held":
                self.started.set()
                self.release.wait(2)
            yield b"\x01\x02" * 10
        self.voice._render_stream = render
        active = asyncio.create_task(self.voice.synthesize("held", object()))
        await self.wait_event(self.started)
        with self.assertRaisesRegex(RuntimeError, "synthesis_queue_timeout"):
            await self.voice.synthesize("expired", object())
        self.release.set()
        await active
        await self.voice.synthesize("fresh", object())
        self.assertEqual(self.calls, ["held", "fresh"])
        self.assertTrue(self.voice.ready)

    async def test_jobs_do_not_overlap_and_stage_order_is_preserved(self):
        active = 0
        peak = 0
        stages = []
        def render(text, effects, stop):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            self.calls.append(text)
            try:
                yield b"\x01\x02" * 100
            finally:
                active -= 1
        async def stage(name):
            stages.append(name)
        self.voice._render_stream = render
        replies = await asyncio.gather(self.voice.synthesize("one", object(), stage), self.voice.synthesize("two", object()))
        self.assertEqual(peak, 1)
        self.assertEqual(self.calls, ["one", "two"])
        self.assertEqual(stages, ["queued", "synthesizing"])
        self.assertEqual(replies, [b"\x01\x02" * 100] * 2)

    async def test_invalid_empty_and_over_budget_pcm_fail_boundedly(self):
        for data in ([], [b""], [b"x"], ["not PCM"], [b"\x01\x02" * (MAX_AUDIO_BYTES // 2 + 1)]):
            with self.subTest(data_type=type(data[0]).__name__ if data else "empty"):
                self.voice._render_stream = lambda text, effects, stop: iter(data)
                with self.assertRaisesRegex(RuntimeError, "synthesis_failed"):
                    await self.voice.synthesize("phrase", object())
                self.assertTrue(self.voice.ready)

    async def test_close_releases_backpressure_and_rejects_waiters(self):
        def render(text, effects, stop):
            try:
                yield b"\x01\x02" * (PCM_FRAME_BYTES * 15 // 2)
            finally:
                self.closed.set()
        self.voice._render_stream = render
        stream = self.voice.stream("active", object())
        await anext(stream)
        await asyncio.sleep(.02)
        queued = asyncio.create_task(self.voice.synthesize("queued", object()))
        await asyncio.sleep(.005)
        await self.voice.close()
        with self.assertRaisesRegex(RuntimeError, "synthesis_busy"):
            await anext(stream)
        with self.assertRaisesRegex(RuntimeError, "synthesis_busy"):
            await queued
        await self.wait_event(self.closed)


class FullCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_render_still_returns_identical_bytes_and_timings(self):
        voice = ResidentVoice(Path("unused"), Path("unused"))
        voice.ready = True
        expected = b"\x03\x04" * 7000
        voice._render = lambda text, effects: expected
        voice.worker = asyncio.create_task(voice._work())
        try:
            self.assertEqual(await voice.synthesize("whole chunk", object()), expected)
            self.assertFalse(voice.last_metrics["streaming"])
            self.assertEqual(voice.last_metrics["audio_bytes"], len(expected))
        finally:
            await voice.close()


if __name__ == "__main__":
    unittest.main()
