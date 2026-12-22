"""Relay streaming/cache regressions: fake PCM only, no model/GPU/network."""
import asyncio
import base64
import unittest

from voice_bridge import PCM_FRAME_BYTES, TextChunker, VoiceRelay
from voice_phrase_cache import PhraseCache


class OpeningChunkTests(unittest.TestCase):
    def test_first_limit_rejects_boolean_and_float(self):
        for invalid in (True, False, 50.0, 50.5, "50"):
            with self.subTest(first_limit=invalid), self.assertRaisesRegex(ValueError, "invalid_chunk_limit"):
                TextChunker(limit=90, first_limit=invalid)

    def test_fragmented_words_survive_first50_then90(self):
        text = ("Your question has awakened a magnificent intelligence inside this tiny machine "
                "and the whole kingdom is awaiting your next fascinating question without interruption.")
        chunker = TextChunker(limit=90, first_limit=50)
        chunks = []
        for start in range(0, len(text), 7):
            chunks.extend(chunker.feed(text[start:start + 7]))
        chunks.extend(chunker.feed(final=True))
        self.assertEqual(" ".join(chunks), text)
        self.assertLessEqual(len(chunks[0]), 50)
        self.assertTrue(all(len(chunk) <= 90 for chunk in chunks[1:]))
        self.assertTrue(any(len(chunk) > 50 for chunk in chunks[1:]))

    def test_short_opening_sentence_can_emit_before_later_text(self):
        chunker = TextChunker(limit=90, first_limit=50)
        self.assertEqual(chunker.feed("I am listening."), ["I am listening."])
        self.assertEqual(chunker.feed("Ask me."), [])
        self.assertEqual(chunker.feed(final=True), ["Ask me."])
        self.assertEqual(TextChunker().feed("I am listening."), [])


class StreamVoice:
    limit = 90
    first_limit = 50
    gap_bytes = 8
    ack_delay = .01
    phrase_cache = None

    def __init__(self, *, hold=False, before_first=False):
        self.hold, self.before_first = hold, before_first
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.closed = []
        self.calls = []
        self.blocks = (b"\x11\x22" * 3000, b"\x33\x44" * 50)

    def new_reply_effects(self):
        return object()

    async def stream(self, text, effects, stage=None):
        self.calls.append(text)
        try:
            if stage:
                await stage("queued")
                await stage("synthesizing")
            self.started.set()
            if self.before_first:
                await self.release.wait()
            yield self.blocks[0]
            if self.hold:
                await self.release.wait()
            yield self.blocks[1]
        finally:
            self.closed.append(text)


class RelayStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sent = []
        self.now = [100.0]
        self.voice = StreamVoice()
        self.relay = VoiceRelay(self.voice, self.send, clock=lambda: self.now[0])

    async def asyncTearDown(self):
        self.voice.release.set()
        await self.relay.close()

    async def send(self, message):
        self.sent.append(message)

    async def wait_until(self, predicate):
        async def wait():
            while not predicate():
                await asyncio.sleep(.001)
        await asyncio.wait_for(wait(), .5)

    async def transcript(self, text="My magnificent kingdom awaits.", **flags):
        await self.relay.upstream({"serverContent": {"outputTranscription": {"text": text}, **flags}})

    def pcm_frames(self):
        return [base64.b64decode(message["serverContent"]["modelTurn"]["parts"][0]["inlineData"]["data"])
                for message in self.sent if "modelTurn" in message.get("serverContent", {})]

    def boundaries(self):
        return [message["serverContent"] for message in self.sent
                if message.get("serverContent", {}).get("turnComplete")]

    async def complete(self):
        await self.wait_until(lambda: self.relay.current is not None and self.relay.current.boundary_sent)

    async def cached_eof(self, pcm=b"\x21\x43" * 1200):
        self.voice.phrase_cache = PhraseCache({"Hmm.": pcm})
        await self.relay.input_audio()
        await self.relay.input_ended()
        await self.wait_until(lambda: self.relay.ack_task is None)

    async def test_pcm_arrives_before_model_stream_finishes(self):
        self.voice.hold = True
        await self.transcript(generationComplete=True, turnComplete=True)
        await self.wait_until(lambda: len(self.pcm_frames()) == 2)
        self.assertFalse(self.relay.current.audio_done)
        self.assertEqual(self.voice.closed, [])
        self.assertEqual(self.boundaries(), [])
        self.assertEqual(b"".join(self.pcm_frames()), self.voice.blocks[0])
        self.voice.release.set()
        await self.complete()
        self.assertEqual(b"".join(self.pcm_frames()), b"".join(self.voice.blocks))
        self.assertEqual(len(self.boundaries()), 1)

    async def test_interrupt_closes_stream_and_drops_stale_pcm(self):
        self.voice.hold = True
        await self.transcript(generationComplete=True, turnComplete=True)
        await self.wait_until(lambda: len(self.pcm_frames()) == 2)
        await self.relay.interrupt()
        await self.wait_until(lambda: bool(self.voice.closed))
        before = list(self.sent)
        self.voice.release.set()
        await asyncio.sleep(.01)
        self.assertEqual(self.sent, before)
        self.assertEqual(self.boundaries(), [{"interrupted": True, "turnComplete": True}])
        await self.transcript("A fresh reply works correctly.", generationComplete=True, turnComplete=True)
        await self.wait_until(lambda: len(self.boundaries()) == 2)
        self.assertEqual(self.voice.calls, ["My magnificent kingdom awaits.", "A fresh reply works correctly."])

    async def test_exactly_one_gap_between_text_chunks_and_none_between_blocks(self):
        text = "The first sentence has enough words. The second sentence also has enough words."
        await self.transcript(text, generationComplete=True, turnComplete=True)
        await self.complete()
        self.assertEqual(len(self.voice.calls), 2)
        chunk = b"".join(self.voice.blocks)
        self.assertEqual(b"".join(self.pcm_frames()), chunk + bytes(self.voice.gap_bytes) + chunk)
        self.assertTrue(all(len(frame) <= PCM_FRAME_BYTES for frame in self.pcm_frames()))

    async def test_exact_cache_hit_bypasses_gpu_stream(self):
        cached = b"\x66\x77" * 600
        self.voice.phrase_cache = PhraseCache({"Very well.": cached})
        await self.transcript("Very well.", generationComplete=True, turnComplete=True)
        await self.complete()
        self.assertEqual(self.voice.calls, [])
        self.assertEqual(b"".join(self.pcm_frames()), cached)
        self.assertEqual(self.relay.current.real_audio_bytes, len(cached))

    async def test_ack_waits_for_eof_and_duplicate_eof_does_not_repeat(self):
        cached = b"\x21\x43" * 1200
        self.voice.phrase_cache = PhraseCache({"Hmm.": cached})
        await self.relay.input_audio()
        await asyncio.sleep(.025)
        self.assertEqual(self.pcm_frames(), [])
        self.assertIsNone(self.relay.ack_task)
        await self.relay.input_ended()
        self.assertEqual(self.pcm_frames(), [])
        await self.wait_until(lambda: self.relay.ack_task is None)
        self.assertEqual(self.pcm_frames(), [cached])
        await self.relay.input_ended()
        await asyncio.sleep(.025)
        self.assertEqual(self.pcm_frames(), [cached])
        self.assertEqual(self.voice.calls, [])

    async def test_ack_longer_than_point8_seconds_is_skipped(self):
        await self.cached_eof(b"\x21\x43" * (int(24000 * .8) + 1))
        self.assertEqual(self.pcm_frames(), [])
        self.assertEqual(self.voice.calls, [])

    async def test_ack_at_point8_seconds_is_allowed(self):
        cached = b"\x21\x43" * int(24000 * .8)
        await self.cached_eof(cached)
        self.assertEqual(b"".join(self.pcm_frames()), cached)
        self.assertEqual(self.voice.calls, [])

    async def test_ack_has_twenty_second_cooldown(self):
        await self.cached_eof()
        await self.transcript(generationComplete=True, turnComplete=True)
        await self.complete()
        count = len(self.pcm_frames())
        self.now[0] = 119.99
        await self.relay.input_audio()
        await self.relay.input_ended()
        await self.wait_until(lambda: self.relay.ack_task is None)
        self.assertEqual(len(self.pcm_frames()), count)
        await self.transcript(generationComplete=True, turnComplete=True)
        await self.complete()
        count = len(self.pcm_frames())
        self.now[0] = 120.0
        await self.relay.input_audio()
        await self.relay.input_ended()
        await self.wait_until(lambda: self.relay.ack_task is None)
        self.assertEqual(len(self.pcm_frames()), count + 1)

    async def test_ack_does_not_extend_real_audio_watchdog(self):
        await self.cached_eof()
        self.assertEqual(self.relay.watchdog.started, 100)
        self.assertIsNone(self.relay.watchdog.last_audio)
        self.assertEqual(self.relay.current.real_audio_bytes, 0)
        self.assertGreater(self.relay.current.audio_bytes, 0)
        self.now[0] = 112
        await asyncio.wait_for(self.relay.failure, .2)
        self.assertEqual(self.relay.failure.result(), "response_timeout")

    async def test_filler_cannot_complete_an_empty_real_response(self):
        await self.cached_eof()
        await self.relay.upstream({"serverContent": {"generationComplete": True, "turnComplete": True}})
        await asyncio.wait_for(self.relay.failure, .2)
        self.assertEqual(self.relay.failure.result(), "empty_output_transcription")
        self.assertEqual(self.boundaries(), [])
        self.assertIsNotNone(self.relay.watchdog.started)

    async def test_pending_ack_cancelled_by_new_input(self):
        self.voice.phrase_cache = PhraseCache({"Hmm.": b"\x21\x43" * 1200})
        self.voice.ack_delay = .025
        await self.relay.input_audio()
        await self.relay.input_ended()
        await self.relay.input_audio()
        await asyncio.sleep(.04)
        self.assertEqual(self.pcm_frames(), [])
        self.assertIsNone(self.relay.ack_task)

    async def test_pending_ack_cancelled_by_interrupt(self):
        self.voice.phrase_cache = PhraseCache({"Hmm.": b"\x21\x43" * 1200})
        self.voice.ack_delay = .025
        await self.relay.input_audio()
        await self.relay.input_ended()
        await self.relay.interrupt()
        await asyncio.sleep(.04)
        self.assertEqual(self.pcm_frames(), [])
        self.assertIsNone(self.relay.ack_task)

    async def active_ack_cancellation(self, cancel):
        self.voice.phrase_cache = PhraseCache({"Hmm.": b"\x21\x43" * 6000})
        entered, release = asyncio.Event(), asyncio.Event()

        async def held_send(message):
            self.sent.append(message)
            if "modelTurn" in message.get("serverContent", {}) and not entered.is_set():
                entered.set()
                await release.wait()

        self.relay.send = held_send
        await self.relay.input_audio()
        await self.relay.input_ended()
        await asyncio.wait_for(entered.wait(), .2)
        cancellation = asyncio.create_task(cancel())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(cancellation, .2)
        await asyncio.sleep(.01)
        self.assertEqual(len(self.pcm_frames()), 1)

    async def test_active_ack_stops_after_current_frame_on_new_input(self):
        await self.active_ack_cancellation(self.relay.input_audio)
        self.assertTrue(self.relay.input_open)

    async def test_active_ack_stops_after_current_frame_on_interrupt(self):
        await self.active_ack_cancellation(self.relay.interrupt)
        self.assertEqual(self.boundaries(), [{"interrupted": True, "turnComplete": True}])

    async def test_ready_real_pcm_cancels_active_ack(self):
        cached = b"\x21\x43" * 6000
        self.voice.phrase_cache = PhraseCache({"Hmm.": cached})
        entered, release = asyncio.Event(), asyncio.Event()

        async def held_send(message):
            self.sent.append(message)
            if "modelTurn" in message.get("serverContent", {}) and not entered.is_set():
                entered.set()
                await release.wait()

        self.relay.send = held_send
        await self.relay.input_audio()
        await self.relay.input_ended()
        await asyncio.wait_for(entered.wait(), .2)
        answer = b"\x55\x66" * 100

        async def ready_answer():
            async with self.relay.lock:
                await self.relay._frame_locked(self.relay.current, answer)

        delivery = asyncio.create_task(ready_answer())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(delivery, .2)
        await asyncio.sleep(.01)
        self.assertEqual(self.pcm_frames(), [cached[:PCM_FRAME_BYTES], answer])
        self.assertEqual(self.relay.current.real_audio_bytes, len(answer))
        self.assertIsNone(self.relay.ack_task)

    async def test_stalled_frame_send_fails_with_bounded_device_error(self):
        blocked = asyncio.Event()

        async def stalled_send(message):
            if "modelTurn" in message.get("serverContent", {}):
                await blocked.wait()
            else:
                self.sent.append(message)

        self.relay.send = stalled_send
        started = asyncio.get_running_loop().time()
        await self.transcript(generationComplete=True, turnComplete=True)
        reason = await asyncio.wait_for(self.relay.failure, 2.5)
        elapsed = asyncio.get_running_loop().time() - started
        self.assertEqual(reason, "device_socket_error")
        self.assertLess(elapsed, 2.5)
        self.assertEqual(self.relay.current.real_audio_bytes, 0)
        self.assertEqual(self.voice.closed, ["My magnificent kingdom awaits."])

    async def test_synthesis_started_suppresses_delayed_ack_before_first_pcm(self):
        self.voice.before_first = True
        self.voice.phrase_cache = PhraseCache({"Hmm.": b"\x21\x43" * 1200})
        await self.relay.input_audio()
        await self.relay.input_ended()
        await self.transcript()
        await asyncio.wait_for(self.voice.started.wait(), .2)
        await self.wait_until(lambda: self.relay.ack_task is None)
        self.assertTrue(self.relay.current.synthesis_started)
        self.assertEqual(self.relay.current.real_audio_bytes, 0)
        self.assertEqual(self.pcm_frames(), [])


if __name__ == "__main__":
    unittest.main()
