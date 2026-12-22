"""Exercise the real relay with fake text/PCM. No GPU, microphone or network."""
import asyncio
import base64
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from dolphin_session import DolphinSession
import dolphin_trial as trial


class Voice:
    first_limit = 50
    limit = 90

    def __init__(self):
        self.sent = []

    def new_reply_effects(self):
        return object()

    async def stream(self, text, effects, stage):
        self.sent.append(text)
        yield b"\x01\x00" * 3000
        await asyncio.sleep(.005)
        yield b"\x02\x00" * 100


class Brain:
    def __init__(self):
        self.closed = []

    def stream(self, messages, *, max_tokens):
        question = messages[-1]["content"]
        try:
            if question == "error":
                raise RuntimeError("private text")
            yield "There are "
            yield "four."
            if question == "interrupt":
                time.sleep(.03)  # In-flight native call when interrupted.
                yield " This text must never be spoken."
        finally:
            self.closed.append((question, threading.current_thread().name))


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.voice, self.model = Voice(), Brain()
        self.session = DolphinSession(self.model, self.voice)
        self.addAsyncCleanup(self.session.close)

    async def run_turn(self, question, interrupt=False):
        async with asyncio.timeout(2):
            return [event async for event in self.session.turn(question, interrupt)]

    async def test_barge_in_releases_native_owner_then_accepts_next_question(self):
        interrupted = await self.run_turn("interrupt", True)
        self.assertTrue(interrupted[-1][1]["serverContent"]["interrupted"])
        self.assertFalse(self.session.relay.discard_upstream)
        self.assertEqual(self.model.closed[0][0], "interrupt")
        recovered = await self.run_turn("recovery")
        metrics, answer, audio = trial.collect(recovered, "recovery", time.perf_counter())
        self.assertEqual(self.voice.sent, ["There are four."] * 2)
        self.assertEqual(answer, "There are four.")
        self.assertEqual(len(audio), 6200)
        self.assertTrue(metrics["passed"])
        self.assertEqual(self.model.closed[0][1], self.model.closed[1][1])

    async def test_decoder_exception_does_not_leak_input_or_hang(self):
        with self.assertRaisesRegex(RuntimeError, "^generation_failed$"):
            await self.run_turn("error")
        self.assertFalse(self.voice.sent)

    async def test_slow_consumer_cannot_block_the_relay_lock(self):
        self.session.started = time.perf_counter()
        self.session.events = asyncio.Queue(maxsize=1)
        await self.session._send({"first": True})
        with self.assertRaises(asyncio.QueueFull):
            await asyncio.wait_for(self.session._send({"second": True}), timeout=.5)


def frames(answer, *, interrupt=False, pcm=b"\x01\x00" * 100, mime="audio/pcm;rate=24000"):
    return [
        (.1, {"serverContent": {"outputTranscription": {"text": answer}}}),
        (.2, {"serverContent": {"modelTurn": {"parts": [{"inlineData": {
            "mimeType": mime, "data": base64.b64encode(pcm).decode()}}]}}}),
        (.3, {"serverContent": {"turnComplete": True, "interrupted": interrupt}}),
    ]


class ClientTests(unittest.TestCase):
    def test_readback_accepts_spoken_spelling_but_not_bleeps_or_omissions(self):
        answer = "My fucking toaster is a fucking disaster."
        self.assertTrue(trial.spoken_matches("dialogue", answer, "My fuckin' toaster is a fuckin’ disaster."))
        for spoken in ("My f**king toaster is a f**king disaster.", "My freaking toaster is a disaster.",
                       "My fucking toaster is a disaster.", "Bleep bleep."):
            self.assertFalse(trial.spoken_matches("dialogue", answer, spoken))
        self.assertFalse(trial.spoken_matches("pirate", "Oh shit!", "Oh fuck!"))

    def test_recognized_question_allows_digit_variants_but_no_substitution(self):
        for text in ("What is 2 plus 2?", "What's two + two?", "2+2"):
            trial.check_question(text)
        with self.assertRaises(trial.TrialError):
            trial.check_question("What is 2 plus 3?")

    def test_reject_incomplete_silent_malformed_or_late_speech(self):
        good = frames("four")
        for bad in (good[:-1], good + good, frames("four", pcm=bytes(16)),
                    frames("four", pcm=b"x"), frames("four", mime="audio/mp3"),
                    frames("four", interrupt=True)):
            with self.assertRaises(trial.TrialError):
                trial.collect(bad, "question", time.perf_counter())
        with self.assertRaises(trial.TrialError):
            trial.collect(good, "question", time.perf_counter() - 15)

    def test_audio_and_text_must_independently_pass(self):
        worker = Mock()
        meta = {"model": trial.MODEL_ID, "revision": trial.MODEL_REVISION,
                "sha256": "wrong", "voice": "streaming_xtts_demon_tone"}
        worker.ready.remote.return_value = "instance", meta
        worker.reply.remote_gen.side_effect = [
            frames("Four."), frames("Fucking toaster!"), frames("Oh shit!"),
            frames("A dragon.", interrupt=True), frames("4.")]
        with tempfile.TemporaryDirectory() as folder, patch.object(trial.whisper, "transcribe",
                side_effect=["What is 2 plus 2?", "What is two plus two?", "Four.", "Bleep toaster!", "Oh shit!"]
                ) as recognize, redirect_stdout(io.StringIO()) as output:
            destination = Path(folder)
            with self.assertRaisesRegex(trial.TrialError, "identity"):
                trial.measure(worker, b"speech", destination)
            worker.reply.remote_gen.assert_not_called()
            meta["sha256"] = trial.MODEL_SHA256
            report = trial.measure(worker, b"speech", destination)
            self.assertEqual(worker.reply.remote_gen.call_args_list[0].args,
                             ("instance", "What is 2 plus 2?", False))
            self.assertEqual(sorted(p.name for p in destination.glob("*.wav")),
                             ["dialogue.wav", "pirate.wav", "question.wav", "recovery.wav"])
            with self.assertRaisesRegex(trial.TrialError, "content probe"):
                trial.verify_speech(destination, report)
            self.assertEqual(recognize.call_args.kwargs["rate"], 24000)
            saved = json.loads((destination / "report.json").read_text())
            self.assertFalse(saved["turns"][1]["passed"])
            self.assertNotIn("toaster", output.getvalue())
        metrics, _, _ = trial.collect(frames("No, I won't."), "dialogue", time.perf_counter())
        self.assertFalse(metrics["passed"])
