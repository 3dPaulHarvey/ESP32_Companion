"""Offline Venice stream and transcription checks; no API key or microphone."""
import io
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import wave

from venice_trial import API, CHAT, TrialError, read_stream, run_turn, transcribe, trial, wav_bytes


async def lines(*events):
    for event in events:
        data = event if isinstance(event, str) else json.dumps(event)
        yield f"data: {data}\n".encode()
        yield b"\n"


def choice(delta, finish=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_text_deltas_are_spoken_and_usage_is_retained(self):
        usage = {}
        stream = lines(
            choice({"role": "assistant", "content": ""}),
            choice({"content": "It is"}), choice({"content": " four."}),
            choice({}, "stop"),
            {"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 4}},
            "[DONE]",
        )
        self.assertEqual([text async for text in read_stream(stream, usage)], ["It is", " four."])
        self.assertEqual(usage["prompt_tokens"], 11)
        self.assertEqual(usage["completion_tokens"], 4)

    async def test_incomplete_empty_and_failed_streams_are_not_successful(self):
        text = choice({"content": "Partial reply"})
        stop = choice({}, "stop")
        cases = {
            "missing done": (text, stop),
            "no content": (choice({"role": "assistant"}), stop, "[DONE]"),
            "provider error": (text, {"error": {"message": "private detail"}}, stop, "[DONE]"),
            "malformed JSON": (text, "{private detail", stop, "[DONE]"),
            "truncated": (text, choice({}, "length"), "[DONE]"),
        }
        for name, events in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(TrialError) as caught:
                    async for _ in read_stream(lines(*events), {}):
                        pass
                self.assertNotIn("private detail", str(caught.exception))


class AudioTests(unittest.IsolatedAsyncioTestCase):
    pcm = b"\x01\x00\xfe\xff" * 100

    def test_wav_preserves_input_and_output_rates_and_samples(self):
        for rate in (16000, 24000):
            with self.subTest(rate=rate), wave.open(io.BytesIO(wav_bytes(self.pcm, rate))) as wav:
                self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()), (1, 2, rate))
                self.assertEqual(wav.readframes(wav.getnframes()), self.pcm)

    def session(self, status, payload):
        session = MagicMock()
        response = session.post.return_value.__aenter__.return_value
        response.status = status
        response.json = AsyncMock(return_value=payload)
        return session

    async def test_transcription_returns_text_and_disables_redirects(self):
        session = self.session(200, {"text": "What is two plus two?"})
        self.assertEqual(await transcribe(session, self.pcm), "What is two plus two?")
        self.assertIs(session.post.call_args.kwargs["allow_redirects"], False)

    async def test_transcription_rejects_empty_text_and_sanitizes_failures(self):
        for status, body in ((200, {"text": "  "}), (402, {"error": "private detail"}),
                             (307, {"text": "private detail"})):
            with self.subTest(status=status):
                session = self.session(status, body)
                with self.assertRaises(TrialError) as caught:
                    await transcribe(session, self.pcm)
                self.assertNotIn("private detail", str(caught.exception))
                self.assertIs(session.post.call_args.kwargs["allow_redirects"], False)

    async def test_free_check_and_unfunded_live_mode_never_post(self):
        for live, allowed, usd in [(False, True, 1), (False, False, 0), (True, False, 1), (True, True, 0)]:
            with self.subTest(live=live, allowed=allowed, usd=usd), patch(
                "venice_trial.aiohttp.ClientSession"
            ) as client, patch("builtins.print"):
                session = MagicMock()
                client.return_value.__aenter__.return_value = session
                response = session.get.return_value.__aenter__.return_value
                response.status = 200
                response.json = AsyncMock(return_value={"data": {
                    "accessPermitted": allowed, "balances": {"USD": usd, "DIEM": 0}
                }})
                if live:
                    with self.assertRaises(TrialError):
                        await trial("dummy-key", live=True)
                else:
                    await trial("dummy-key")
                session.get.assert_called_once_with(API + "/api_keys/rate_limits", allow_redirects=False)
                session.post.assert_not_called()

    async def test_one_cloud_turn(self):
        asr = self.session(200, {"text": "What is two plus two?"}).post.return_value
        chat = MagicMock()
        response = chat.__aenter__.return_value
        response.status = 200
        response.content = lines(choice({"content": "It is "}), choice({"content": "four."}),
                                 choice({}, "stop"), {"choices": [], "usage": {"prompt_tokens": 20}},
                                 "[DONE]")
        session = MagicMock()
        session.post.side_effect = [asr, chat]
        answer, timings, usage = await run_turn(session, self.pcm)
        self.assertEqual(answer, "It is four.")
        self.assertEqual(usage, {"prompt_tokens": 20})
        self.assertLessEqual(timings["transcription"], timings["first text"])
        upload, completion = session.post.call_args_list
        self.assertEqual(upload.args, (API + "/audio/transcriptions",))
        self.assertEqual(completion.args, (API + "/chat/completions",))
        self.assertIs(completion.kwargs["allow_redirects"], False)
        body = completion.kwargs["json"]
        self.assertEqual(body["model"], CHAT)
        self.assertEqual(body["messages"][-1]["content"], "What is two plus two?")
        self.assertTrue(body["stream"])
        self.assertEqual(body["max_completion_tokens"], 64)
