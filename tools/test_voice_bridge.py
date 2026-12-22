"""Offline protocol/security tests; fake PCM never loads XTTS or contacts Google."""
import asyncio
import base64
from datetime import datetime, timezone
from pathlib import Path
import threading
import unittest

from aiohttp.test_utils import TestClient, TestServer

from voice_bridge import Bridge, GEMINI_MODEL, GEMINI_URL, MAX_AUDIO_BYTES, ResidentVoice, ResponseWatchdog, TextChunker, TicketStore, VoiceRelay, safe_reason


def session(now=1000):
    stamp = lambda seconds: datetime.fromtimestamp(seconds, timezone.utc).isoformat()
    return {"token": "auth_tokens/test-only-ephemeral", "model": GEMINI_MODEL,
            "expires_at": stamp(now + 300), "new_session_expires_at": stamp(now + 60), "websocket_url": GEMINI_URL}


class TicketTests(unittest.TestCase):
    def test_only_allowlisted_error_reasons_can_be_logged(self):
        self.assertEqual(safe_reason(RuntimeError("audio_limit")), "audio_limit")
        self.assertEqual(safe_reason(RuntimeError("wss://provider?access_token=SECRET")), "RuntimeError")
        self.assertEqual(safe_reason(ValueError("private_transcript_words")), "ValueError")

    def test_single_use_and_expiration(self):
        clock = [1000]
        store = TicketStore(clock=lambda: clock[0])
        ticket = store.issue(session())
        self.assertRegex(ticket, r"^[0-9a-f]{64}$")
        self.assertEqual(store.consume(ticket), session())
        self.assertIsNone(store.consume(ticket))
        expired = store.issue(session())
        clock[0] += 60
        self.assertIsNone(store.consume(expired))

    def test_bound_to_exact_google_endpoint_and_model(self):
        store = TicketStore(clock=lambda: 1000)
        for field, value in [("websocket_url", "wss://attacker.invalid/"), ("websocket_url", GEMINI_URL + "?key=bad"),
                             ("model", "models/other"), ("token", "permanent-api-key"), ("expires_at", "2020-01-01"),
                             ("token", "auth_tokens/contains\nnewline")]:
            invalid = session()
            invalid[field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                store.issue(invalid)

    def test_near_expiration_and_capacity(self):
        store = TicketStore(capacity=1, clock=lambda: 1000)
        self.assertIsNone(store.consume("bad"))
        store.issue(session())
        with self.assertRaises(OverflowError):
            store.issue(session())
        with self.assertRaises(ValueError):
            TicketStore(clock=lambda: 1059).issue(session())


class ChunkerTests(unittest.TestCase):
    def test_fragments_keep_word_boundaries(self):
        chunker = TextChunker()
        chunks = []
        for fragment in ["You put the Lord of S", "in in a tiny robot. ", "Bold choice. Now ask me something worthy", " of this magnificent downgrade."]:
            chunks.extend(chunker.feed(fragment))
        chunks.extend(chunker.feed(final=True))
        self.assertEqual(" ".join(chunks), "You put the Lord of Sin in a tiny robot. Bold choice. Now ask me something worthy of this magnificent downgrade.")
        self.assertTrue(all(len(chunk) <= 90 for chunk in chunks))

    def test_long_transcript_splits_bounded_passes(self):
        text = " ".join(["Behold my magnificent tiny kingdom"] * 12)
        chunker = TextChunker()
        chunks = chunker.feed(text, final=True)
        self.assertEqual(" ".join(chunks), text)
        self.assertTrue(all(len(chunk) <= 90 for chunk in chunks))

    def test_text_and_word_bounds(self):
        with self.assertRaises(ValueError):
            TextChunker().feed("a" * 91)
        with self.assertRaises(ValueError):
            TextChunker().feed("a " * 1100)


class FakeVoice:
    ready = True
    limit = 90
    gap_bytes = 0

    def __init__(self):
        self.calls = []
        self.effect_calls = []

    def new_reply_effects(self):
        return object()

    async def synthesize(self, text, reply_effects, stage=None):
        self.calls.append(text)
        self.effect_calls.append(reply_effects)
        if stage:
            await stage("queued")
            await stage("synthesizing")
        return b"\x01\x02" * 4096


class HeldVoice(FakeVoice):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def synthesize(self, text, reply_effects, stage=None):
        self.calls.append(text)
        self.effect_calls.append(reply_effects)
        if len(self.calls) == 1:
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                # Model a CUDA inference that cannot stop halfway through.
                await self.release.wait()
        return b"\x01\x02" * 4096


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sent = []
        self.voice = FakeVoice()
        self.relay = VoiceRelay(self.voice, self.send)

    async def asyncTearDown(self):
        if isinstance(self.voice, HeldVoice):
            self.voice.release.set()
        await self.relay.close()

    async def send(self, message):
        self.sent.append(message)

    async def settle(self):
        for _ in range(100):
            if self.relay.current and self.relay.current.audio_done:
                return
            await asyncio.sleep(.001)
        self.fail("relay did not finish")

    def content(self):
        return [frame["serverContent"] for frame in self.sent if "serverContent" in frame and "outputTranscription" not in frame["serverContent"]]

    async def transcript(self, text="My magnificent kingdom awaits.", **flags):
        await self.relay.upstream({"serverContent": {"outputTranscription": {"text": text}, **flags}})

    async def test_native_audio_is_replaced_and_completion_is_delayed(self):
        await self.relay.upstream({"setupComplete": {}})
        await self.relay.upstream({"serverContent": {"modelTurn": {"parts": [{"inlineData": {
            "mimeType": "audio/pcm;rate=24000", "data": "NATIVE_MUST_NOT_ESCAPE"}}]}}})
        await self.transcript(generationComplete=True)
        await self.settle()
        self.assertFalse(any(frame.get("turnComplete") for frame in self.content()))
        await self.relay.upstream({"serverContent": {"turnComplete": True}})
        self.assertEqual(self.content()[-1], {"generationComplete": True, "turnComplete": True})
        audio = [frame["modelTurn"]["parts"][0]["inlineData"] for frame in self.content() if "modelTurn" in frame]
        self.assertEqual(b"".join(base64.b64decode(frame["data"]) for frame in audio), b"\x01\x02" * 4096)
        self.assertNotIn("NATIVE_MUST_NOT_ESCAPE", str(self.sent))
        self.assertEqual(self.sent[0], {"setupComplete": {}})
        self.assertIn({"serverContent": {"outputTranscription": {"text": "My magnificent kingdom awaits."}}}, self.sent)

    async def test_completed_google_turn_can_be_interrupted_during_tts(self):
        self.voice = HeldVoice()
        self.relay = VoiceRelay(self.voice, self.send)
        await self.transcript(generationComplete=True, turnComplete=True)
        await self.voice.started.wait()
        await self.relay.interrupt()
        self.assertEqual(self.content(), [{"interrupted": True, "turnComplete": True}])
        self.voice.release.set()
        await asyncio.sleep(.01)
        self.assertEqual(len(self.content()), 1)
        await self.transcript("A new and unbroken conversation.", generationComplete=True, turnComplete=True)
        await self.settle()
        self.assertEqual(self.voice.calls, ["My magnificent kingdom awaits.", "A new and unbroken conversation."])
        self.assertEqual(self.content()[-1], {"generationComplete": True, "turnComplete": True})

    async def test_interrupt_drops_old_transcription_until_upstream_boundary(self):
        self.voice = HeldVoice()
        self.relay = VoiceRelay(self.voice, self.send)
        await self.transcript()
        await self.voice.started.wait()
        await self.relay.interrupt()
        await self.transcript("This stale line must never be synthesized.")
        await self.relay.upstream({"serverContent": {"interrupted": True}})
        await self.relay.upstream({"serverContent": {"turnComplete": True}})
        self.voice.release.set()
        await self.transcript("This is the next reply.", generationComplete=True, turnComplete=True)
        await self.settle()
        self.assertNotIn("This stale line must never be synthesized.", self.voice.calls)
        self.assertEqual(sum(bool(frame.get("interrupted")) for frame in self.content()), 1)

    async def test_interrupt_after_wire_completion_does_not_duplicate_boundary(self):
        await self.transcript(generationComplete=True, turnComplete=True)
        await self.settle()
        before = list(self.sent)
        await self.relay.interrupt()
        await self.relay.interrupt()
        self.assertEqual(self.sent, before)
        await self.transcript("The following turn works.", generationComplete=True, turnComplete=True)
        await self.settle()
        self.assertEqual(sum(bool(frame.get("turnComplete")) for frame in self.content()), 2)

    async def test_provider_interrupt_ends_turn_once(self):
        await self.transcript("First unfinished phrase")
        await self.relay.upstream({"serverContent": {"interrupted": True, "turnComplete": True}})
        await asyncio.sleep(0)
        self.assertEqual(self.content(), [{"interrupted": True, "turnComplete": True}])

    async def test_interrupt_racing_provider_boundary_keeps_next_turn(self):
        await self.transcript("An incomplete old phrase")
        await self.relay.lock.acquire()
        cancellation = asyncio.create_task(self.relay.interrupt())
        await asyncio.sleep(0)
        boundary = asyncio.create_task(self.relay.upstream({"serverContent": {"turnComplete": True}}))
        await asyncio.sleep(0)
        self.relay.lock.release()
        await asyncio.gather(cancellation, boundary)
        self.assertFalse(self.relay.discard_upstream)
        self.assertTrue(self.relay.current.upstream_done)
        await self.transcript("The next reply survives the race.", generationComplete=True, turnComplete=True)
        await self.settle()
        self.assertEqual(self.relay.number, 2)
        self.assertEqual(self.content()[-1], {"generationComplete": True, "turnComplete": True})

    async def test_missing_transcription_fails_without_generic_voice(self):
        await self.relay.upstream({"serverContent": {"generationComplete": True, "turnComplete": True}})
        await asyncio.wait_for(self.relay.failure, 1)
        self.assertEqual(self.voice.calls, [])
        self.assertEqual(self.content(), [])

    async def test_effect_state_is_shared_within_reply_but_not_between_sessions_or_turns(self):
        await self.transcript("The first sentence has enough words. The second sentence has enough words.",
                              generationComplete=True, turnComplete=True)
        await self.settle()
        first_effects = self.relay.current.effects
        self.assertGreaterEqual(len(self.voice.effect_calls), 2)
        self.assertTrue(all(item is first_effects for item in self.voice.effect_calls))
        await self.transcript("A new reply gets a fresh gain anchor.", generationComplete=True, turnComplete=True)
        await self.settle()
        self.assertIsNot(self.relay.current.effects, first_effects)
        other = VoiceRelay(self.voice, self.send)
        try:
            turn = other._new_turn()
            self.assertIsNot(turn.effects, first_effects)
            self.assertIsNot(turn.effects, self.relay.current.effects)
        finally:
            await other.close()

    async def test_audio_limit_fails_instead_of_truncating(self):
        async def excessive(text, reply_effects, stage=None):
            return bytes(MAX_AUDIO_BYTES + 2)
        self.voice.synthesize = excessive
        await self.transcript(generationComplete=True, turnComplete=True)
        await asyncio.wait_for(self.relay.failure, 1)
        self.assertEqual(self.content(), [])


    async def test_status_frames_require_explicit_subscription(self):
        await self.transcript(generationComplete=True, turnComplete=True)
        await self.settle()
        await self.relay.send_error("response_timeout")
        self.assertFalse(any("voiceBridge" in frame for frame in self.sent))
        self.assertTrue(await self.relay.device_control({"voiceBridge": {"status": True}}, True))
        await self.transcript(generationComplete=True, turnComplete=True)
        await self.settle()
        self.assertEqual([frame["voiceBridge"] for frame in self.sent if "voiceBridge" in frame],
                         [{"status": "queued"}, {"status": "synthesizing"}])
        await self.relay.send_error("private-untrusted-error")
        self.assertEqual(self.sent[-1], {"voiceBridge": {"error": "synthesis_failed"}})

    async def test_subscription_rejects_unknown_fields_false_and_numeric_true(self):
        invalid = [{"voiceBridge": {"status": 1}}, {"voiceBridge": {"status": False}},
                   {"voiceBridge": {"status": True, "interrupt": True}},
                   {"voiceBridge": {"status": "queued"}}, {"voiceBridge": {"status": True}, "extra": {}}]
        for message in invalid:
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, "invalid_device_message"):
                await self.relay.device_control(message, True)
        with self.assertRaisesRegex(RuntimeError, "invalid_setup_order"):
            await self.relay.device_control({"voiceBridge": {"status": True}}, False)

    async def test_watchdog_does_not_start_until_eof_or_text_turn(self):
        clock = [100]
        self.relay.clock = lambda: clock[0]
        await self.relay.input_audio()
        clock[0] = 1000
        self.assertIsNone(self.relay.watchdog.reason(clock[0]))
        await self.relay.input_ended()
        clock[0] += 12
        await asyncio.wait_for(self.relay.failure, .2)
        self.assertEqual(self.relay.failure.result(), "response_timeout")

    async def test_early_complete_reply_does_not_arm_false_timeout_at_eof(self):
        await self.relay.input_audio()
        await self.transcript(generationComplete=True, turnComplete=True)
        await self.settle()
        await self.relay.input_ended()
        self.assertIsNone(self.relay.watchdog.started)

    async def test_early_interrupted_candidate_still_arms_eof_timeout(self):
        await self.relay.input_audio()
        await self.relay.upstream({"serverContent": {"interrupted": True, "turnComplete": True}})
        await self.relay.input_ended()
        self.assertIsNotNone(self.relay.watchdog.started)

    async def test_server_interruption_does_not_disable_eof_timeout(self):
        await self.relay.input_audio()
        await self.relay.input_ended()
        started = self.relay.watchdog.started
        await self.relay.upstream({"serverContent": {"interrupted": True, "turnComplete": True}})
        self.assertEqual(self.relay.watchdog.started, started)

    async def test_old_completion_cannot_clear_next_input_watchdog(self):
        await self.relay.input_audio()
        await self.relay.input_ended()
        await self.transcript("The previous response has begun.")
        await self.relay.interrupt()
        self.assertIsNone(self.relay.watchdog.started)
        await self.relay.input_audio()
        await self.relay.input_ended()
        target = self.relay.watch_turn
        started = self.relay.watchdog.started
        await self.relay.upstream({"serverContent": {"turnComplete": True}})
        self.assertEqual(self.relay.watch_turn, target)
        self.assertEqual(self.relay.watchdog.started, started)
        await self.transcript("The next reply completes successfully.", generationComplete=True, turnComplete=True)
        await self.settle()
        self.assertIsNone(self.relay.watchdog.started)


class WatchdogTests(unittest.TestCase):
    def test_unarmed_listening_has_no_timeout_and_first_audio_is_bounded(self):
        watch = ResponseWatchdog()
        self.assertIsNone(watch.reason(10000))
        watch.arm(100)
        watch.arm(110)  # duplicate EOF cannot extend the budget
        self.assertIsNone(watch.reason(111.99))
        self.assertEqual(watch.reason(112), "response_timeout")

    def test_pcm_progress_has_stall_and_absolute_limits(self):
        watch = ResponseWatchdog()
        watch.arm(100)
        watch.audio(104)
        self.assertIsNone(watch.reason(111.99))
        self.assertEqual(watch.reason(112), "response_stalled")
        watch.audio(119)
        self.assertEqual(watch.reason(125), "response_timeout")
        watch.clear()
        self.assertIsNone(watch.reason(1000))



class SynthesisQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.voice = ResidentVoice(Path("unused"), Path("unused"))
        self.voice.ready = True
        self.voice.queue_seconds = .04
        self.voice.render_seconds = .5
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = []
        def render(text, effects):
            self.calls.append(text)
            self.started.set()
            if text == "held":
                self.release.wait(2)
            return b"\x01\x02" * 20
        self.voice._render = render
        self.voice.worker = asyncio.create_task(self.voice._work())

    async def asyncTearDown(self):
        self.release.set()
        await self.voice.close()

    async def started_render(self):
        for _ in range(100):
            if self.started.is_set():
                return
            await asyncio.sleep(.001)
        self.fail("fake render never started")

    async def test_queue_timeout_does_not_poison_running_gpu(self):
        active = asyncio.create_task(self.voice.synthesize("held", object()))
        await self.started_render()
        with self.assertRaisesRegex(RuntimeError, "synthesis_queue_timeout"):
            await self.voice.synthesize("expired", object())
        self.assertTrue(self.voice.ready)
        self.release.set()
        await active
        self.assertEqual(await self.voice.synthesize("fresh", object()), b"\x01\x02" * 20)
        self.assertEqual(self.calls, ["held", "fresh"])

    async def test_gpu_timeout_marks_unready_and_rejects_queued_and_new_work(self):
        self.voice.render_seconds = .04
        self.voice.queue_seconds = .5
        active = asyncio.create_task(self.voice.synthesize("held", object()))
        await self.started_render()
        queued = asyncio.create_task(self.voice.synthesize("queued", object()))
        with self.assertRaisesRegex(RuntimeError, "synthesis_timeout"):
            await active
        with self.assertRaisesRegex(RuntimeError, "synthesis_busy"):
            await queued
        self.assertFalse(self.voice.ready)
        self.assertFalse(self.release.is_set())  # native render has not stopped
        with self.assertRaisesRegex(RuntimeError, "synthesis_busy"):
            await self.voice.synthesize("new", object())
        self.assertEqual(self.calls, ["held"])

    async def test_cancel_during_stage_callback_never_launches_stale_render(self):
        stage_started, stage_release = asyncio.Event(), asyncio.Event()
        async def stage(name):
            if name == "synthesizing":
                stage_started.set()
                await stage_release.wait()
        call = asyncio.create_task(self.voice.synthesize("stale", object(), stage=stage))
        await asyncio.wait_for(stage_started.wait(), .2)
        call.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await call
        stage_release.set()
        await asyncio.sleep(.01)
        self.assertEqual(self.calls, [])
        self.assertTrue(self.voice.ready)

    async def test_stage_order_and_success(self):
        stages = []
        async def stage(name):
            stages.append(name)
        self.assertEqual(await self.voice.synthesize("short", object(), stage=stage), b"\x01\x02" * 20)
        self.assertEqual(stages, ["queued", "synthesizing"])


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.secret = "a" * 64
        self.bridge = Bridge(FakeVoice(), self.secret, tickets=TicketStore(clock=lambda: 1000))
        self.client = TestClient(TestServer(self.bridge.application()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_registration_auth_and_no_store(self):
        response = await self.client.post("/sessions", json=session())
        self.assertEqual(response.status, 401)
        response = await self.client.post("/sessions", json=session(), headers={"Authorization": "Bearer " + self.secret})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        payload = await response.json()
        self.assertEqual(set(payload), {"ticket"})
        self.assertNotIn("auth_tokens", str(payload))

    async def test_websocket_rejects_missing_server_credential(self):
        response = await self.client.get("/voice?access_token=" + "b" * 64)
        self.assertEqual(response.status, 401)

    async def test_unready_synthesis_returns_health503_and_stops_admission(self):
        self.bridge.voice.ready = False
        health = await self.client.get("/health")
        self.assertEqual(health.status, 503)
        self.assertFalse((await health.json())["ready"])
        response = await self.client.post("/sessions", json=session(), headers={"Authorization": "Bearer " + self.secret})
        self.assertEqual(response.status, 503)

    async def test_registration_rejects_ssrf_and_busy(self):
        headers = {"Authorization": "Bearer " + self.secret}
        payload = session()
        payload["websocket_url"] = "ws://127.0.0.1:1234"
        response = await self.client.post("/sessions", json=payload, headers=headers)
        self.assertEqual(response.status, 400)
        self.bridge.active = 10
        response = await self.client.post("/sessions", json=session(), headers=headers)
        self.assertEqual(response.status, 503)


if __name__ == "__main__":
    unittest.main()
