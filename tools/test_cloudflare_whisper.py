"""Offline checks only: no Cloudflare account, microphone, or model calls."""
import base64
import io
import json
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch
import wave

import cloudflare_whisper as whisper


class WhisperTests(unittest.TestCase):
    pcm = b"\x10\x00\xff\xff" * 100

    def setUp(self):
        self.addCleanup(whisper.close)

    def test_invalid_audio_never_starts_an_inference_session(self):
        with patch.object(whisper, "_Session") as start:
            for pcm in (b"", b"x", bytes(320002), "not PCM"):
                with self.subTest(size=len(pcm)), self.assertRaises(whisper.WhisperError):
                    whisper.transcribe(pcm)
            start.assert_not_called()

    def test_xtts_readback_preserves_native_rate_and_speaker_budget(self):
        with patch.object(whisper, "_Session") as start:
            session = start.return_value
            session.receive.return_value = {"text": "four"}
            for rate, pcm in ((24000, bytes(960002)), (44100, self.pcm)):
                with self.assertRaises(whisper.WhisperError):
                    whisper.transcribe(pcm, rate=rate)
            start.assert_not_called()
            self.assertEqual(whisper.transcribe(self.pcm, rate=24000), "four")
            data = session.process.stdin.write.call_args.args[0].strip()
            with wave.open(io.BytesIO(base64.b64decode(data, validate=True))) as wav:
                self.assertEqual(wav.getframerate(), 24000)
                self.assertEqual(wav.readframes(wav.getnframes()), self.pcm)

    def test_remote_binding_reused_and_closed_without_application_config(self):
        process = MagicMock()
        process.stdout = io.BytesIO(
            b'wrangler notice\nWHISPER {"ready":true}\n'
            b'WHISPER {"text":" First. "}\nWHISPER {"text":"Second."}\n')
        process.stdin = io.BytesIO()
        with patch.object(whisper.subprocess, "Popen", return_value=process) as start:
            whisper.prepare()
            self.assertEqual(process.stdin.getvalue(), b"")
            folder = Path(start.call_args.kwargs["cwd"])
            config = json.loads((folder / "wrangler.json").read_text())
            self.assertEqual(config["ai"], {"binding": "AI", "remote": True})
            self.assertNotIn("main", config)
            self.assertNotIn("secrets", config)
            self.assertEqual(whisper.transcribe(self.pcm), "First.")
            self.assertEqual(whisper.transcribe(self.pcm), "Second.")
            start.assert_called_once()
            writes = process.stdin.getvalue().splitlines()
            self.assertEqual(len(writes), 2)
            with wave.open(io.BytesIO(base64.b64decode(writes[0], validate=True))) as wav:
                self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()), (1, 2, 16000))
                self.assertEqual(wav.readframes(wav.getnframes()), self.pcm)
            whisper.close()
            self.assertTrue(process.stdin.closed)
            self.assertFalse(folder.exists())

    def test_invalid_results_do_not_expose_remote_details_or_retry(self):
        for result in ({"failed": True, "error": "private detail"}, {"text": "  "},
                       {"text": 2}, {"text": "private detail" * 200}):
            with self.subTest(keys=list(result)), patch.object(whisper, "_Session") as start:
                session = start.return_value
                session.receive.return_value = result
                with self.assertRaises(whisper.WhisperError) as raised:
                    whisper.transcribe(self.pcm)
                self.assertNotIn("private detail", str(raised.exception))
                session.process.stdin.write.assert_called_once()
                whisper.close()

    def test_timeout_discards_session_and_does_not_replay_audio(self):
        with patch.object(whisper, "_Session") as start:
            session = start.return_value
            session.receive.side_effect = whisper.WhisperError("timed out")
            with self.assertRaisesRegex(whisper.WhisperError, "timed out"):
                whisper.transcribe(self.pcm)
            session.process.stdin.write.assert_called_once()
            session.close.assert_called_once()
            self.assertIsNone(whisper._session)

    def test_startup_failure_is_sanitized(self):
        with patch.object(whisper.subprocess, "Popen", side_effect=OSError("private path")):
            with self.assertRaises(whisper.WhisperError) as raised:
                whisper.prepare()
            self.assertNotIn("private path", str(raised.exception))
            self.assertIsNone(whisper._session)
