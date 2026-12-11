"""Offline protocol/security tests; fake PCM never loads XTTS or contacts Google."""
import asyncio
import base64
from datetime import datetime, timezone
import unittest

from aiohttp.test_utils import TestClient, TestServer

from voice_bridge import Bridge, GEMINI_MODEL, GEMINI_URL, MAX_AUDIO_BYTES, TextChunker, TicketStore, VoiceRelay, safe_reason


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

    async def synthesize(self, text):
        self.calls.append(text)
        return b"\x01\x02" * 4096


class HeldVoice(FakeVoice):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def synthesize(self, text):
        self.calls.append(text)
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

    async def test_audio_limit_fails_instead_of_truncating(self):
        async def excessive(text):
            return bytes(MAX_AUDIO_BYTES + 2)
        self.voice.synthesize = excessive
        await self.transcript(generationComplete=True, turnComplete=True)
        await asyncio.wait_for(self.relay.failure, 1)
        self.assertEqual(self.content(), [])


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
