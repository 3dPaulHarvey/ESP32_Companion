"""Protocol and timing checks; fake sockets, no GPU, microphone, or network."""
import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import aiohttp

from benchmark_voice_route import (BenchmarkError, MODEL, ORIGIN, read_turn,
    failure_message, route_configuration, save_report, send_input, summary, validate_session)


def audio(samples=b"\x01\x00\x02\x00", **content):
    return {"serverContent": {"modelTurn": {"parts": [{"inlineData": {
        "mimeType": "audio/pcm;rate=24000", "data": base64.b64encode(samples).decode()}}]}, **content}}


class FakeSocket:
    def __init__(self, frames, clock):
        self.frames = iter(frames)
        self.clock = clock
        self.sent = []

    async def receive(self):
        timestamp, frame = next(self.frames)
        self.clock[0] = timestamp
        return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(frame))

    async def send_json(self, message):
        self.sent.append(message)


class RouteContractTests(unittest.TestCase):
    def test_session_never_accepts_an_arbitrary_socket_or_non_string_ticket(self):
        expected = ORIGIN.replace("https://", "wss://") + "/admin/voice/public/voice"
        valid = {"model": MODEL, "websocket_url": expected, "token": "a" * 64}
        self.assertEqual(validate_session(valid, expected), "a" * 64)
        for replacement in ({"websocket_url": expected + "?destination=elsewhere"},
                            {"websocket_url": "wss://outside.invalid/voice"},
                            {"token": 1 * 10**63}, {"model": "models/other"}):
            with self.subTest(replacement=replacement), self.assertRaises(BenchmarkError):
                validate_session({**valid, **replacement}, expected)

    def test_routes_use_distinct_credentials_and_fixed_paths(self):
        with patch("benchmark_voice_route.device_credential", return_value="device-test"):
            path, voice, auth = route_configuration("active", Path("unused"))
        self.assertEqual((path, voice), ("/device/session", "/device/voice"))
        self.assertEqual(auth, {"Authorization": "Bearer device-test"})
        with patch.object(Path, "read_text", return_value="b" * 64):
            path, voice, auth = route_configuration("candidate", Path("test-only"))
        self.assertEqual((path, voice), ("/admin/voice/public/session", "/admin/voice/public/voice"))
        self.assertEqual(auth, {"Authorization": "Bearer " + "b" * 64})


class ReportPersistenceTests(unittest.TestCase):
    def test_transient_replace_lock_preserves_old_report_then_saves_new_report(self):
        with tempfile.TemporaryDirectory() as name:
            output = Path(name)
            (output / "report.json").write_text('{"status":"old"}', encoding="utf-8")
            replace = Path.replace
            attempts = []
            clock = [0.0]
            def locked_then_success(source, target):
                attempts.append(source)
                self.assertEqual(json.loads(target.read_text())["status"], "old")
                if len(attempts) < 3:
                    raise PermissionError("simulated file lock")
                return replace(source, target)
            with patch.object(Path, "replace", locked_then_success):
                save_report(output, {"status": "complete"}, clock=lambda: clock[0],
                    sleep=lambda interval: clock.__setitem__(0, clock[0] + interval))
            self.assertEqual(len(attempts), 3)
            self.assertEqual(json.loads((output / "report.json").read_text()), {"status": "complete"})
            self.assertEqual(list(output.glob(".report-*.tmp")), [])

    def test_permanent_replace_lock_has_bounded_retries_and_retains_evidence(self):
        with tempfile.TemporaryDirectory() as name:
            output = Path(name)
            original = '{"status":"old"}'
            (output / "report.json").write_text(original, encoding="utf-8")
            clock = [0.0]
            with patch.object(Path, "replace", side_effect=PermissionError("simulated permanent lock")) as replace:
                with self.assertRaises(PermissionError):
                    save_report(output, {"status": "failed", "error": "response_timeout"},
                        clock=lambda: clock[0], sleep=lambda interval: clock.__setitem__(0, clock[0] + interval))
            self.assertLessEqual(clock[0], 2.0)
            self.assertLessEqual(replace.call_count, 22)
            self.assertEqual((output / "report.json").read_text(), original)
            staged = list(output.glob(".report-*.tmp"))
            self.assertEqual(len(staged), 1)
            self.assertEqual(json.loads(staged[0].read_text())["error"], "response_timeout")

    def test_error_report_failure_preserves_original_sanitized_error(self):
        report = {"status": "running"}
        with patch("benchmark_voice_route.save_report", side_effect=PermissionError("secret save path")):
            message = failure_message(Path("unused"), report, BenchmarkError("response_stalled"))
        self.assertEqual(report, {"status": "failed", "error": "response_stalled"})
        self.assertEqual(message, "Route benchmark failed: response_stalled; report save also failed: PermissionError\n")
        with patch("benchmark_voice_route.save_report") as save:
            message = failure_message(Path("unused"), report, RuntimeError("secret provider URL"))
        self.assertEqual(message, "Route benchmark failed: RuntimeError\n")
        self.assertEqual(save.call_args.args[1]["error"], "RuntimeError")


class RouteTimingTests(unittest.IsolatedAsyncioTestCase):
    async def test_pcm_received_before_eof_is_reported_without_zero_clamping(self):
        clock = [0.0]
        socket = FakeSocket([(9.5, audio()), (10.4, {"serverContent": {"turnComplete": True}})], clock)
        ended = asyncio.get_running_loop().create_future()
        ended.set_result(10.0)
        pcm, row = await read_turn(socket, ended, clock=lambda: clock[0])
        self.assertEqual(pcm, b"\x01\x00\x02\x00")
        self.assertEqual(row["first_pcm_seconds"], -0.5)
        self.assertTrue(row["first_pcm_before_input_end"])
        self.assertEqual(row["turn_complete_seconds"], 0.4)

    async def test_interruption_latency_and_late_audio_use_actual_receive_boundaries(self):
        clock = [0.0]
        frames = [(100.3, {"voiceBridge": {"status": "synthesizing"}}),
            (100.5, audio()), (100.6, audio(b"\x03\x00")),
            (100.7, {"serverContent": {"interrupted": True}}),
            (100.8, {"serverContent": {"turnComplete": True}})]
        socket = FakeSocket(frames, clock)
        ended = asyncio.get_running_loop().create_future()
        ended.set_result(100.0)
        _, row = await read_turn(socket, ended, interrupt=True, clock=lambda: clock[0])
        self.assertEqual(socket.sent, [{"voiceBridge": {"interrupt": True}}])
        self.assertEqual(row["interrupt_ack_seconds"], 0.2)
        self.assertEqual(row["audio_bytes_after_interrupt_sent"], 2)
        self.assertEqual(row["voice_stages"], [{"status": "synthesizing", "seconds_from_input_end": 0.3}])

    async def test_complete_without_cancel_ack_does_not_pass_interruption_check(self):
        clock = [0.0]
        socket = FakeSocket([(1.0, audio()), (2.0, {"serverContent": {"turnComplete": True}})], clock)
        ended = asyncio.get_running_loop().create_future()
        ended.set_result(0.0)
        with self.assertRaisesRegex(BenchmarkError, "interruption_not_acknowledged"):
            await read_turn(socket, ended, interrupt=True, clock=lambda: clock[0])

    async def test_unknown_provider_error_is_sanitized_and_odd_pcm_rejected(self):
        for message, reason in [({"voiceBridge": {"error": "secret-provider-url"}}, "unknown_voice_error"),
                                (audio(b"\x01"), "invalid_pcm_length")]:
            clock = [0.0]
            socket = FakeSocket([(1.0, message)], clock)
            ended = asyncio.get_running_loop().create_future()
            ended.set_result(0.0)
            with self.subTest(reason=reason), self.assertRaisesRegex(BenchmarkError, "^" + reason + "$"):
                await read_turn(socket, ended, clock=lambda: clock[0])

    async def test_fixture_is_paced_and_eof_timestamp_precedes_eof_send(self):
        clock = [0.0]
        socket = FakeSocket([], clock)
        ended = asyncio.get_running_loop().create_future()
        async def sleep(duration):
            clock[0] += duration
        await send_input(socket, b"\x01\x00" * 800, ended, interrupt=False,
            clock=lambda: clock[0], sleep=sleep)
        self.assertEqual(len(socket.sent), 3)
        self.assertEqual(socket.sent[-1], {"realtimeInput": {"audioStreamEnd": True}})
        self.assertAlmostEqual(ended.result(), 0.05)
        self.assertEqual(len(base64.b64decode(socket.sent[0]["realtimeInput"]["audio"]["data"])), 1280)

    def test_summary_keeps_recovery_separate_from_first_reply(self):
        rows = [{"turns": [{"first_pcm_seconds": 1.0}, {"interrupt_ack_seconds": 0.1}, {"first_pcm_seconds": 0.5}]},
                {"turns": [{"first_pcm_seconds": 2.0}]}]
        result = summary(rows)
        self.assertEqual(result["first_reply"]["first_pcm_seconds"]["median"], 1.5)
        self.assertEqual(result["recovery_reply"]["completed"], 1)
        self.assertEqual(result["recovery_reply"]["first_pcm_seconds"]["median"], 0.5)


if __name__ == "__main__":
    unittest.main()
