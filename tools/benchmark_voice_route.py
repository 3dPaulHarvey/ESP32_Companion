"""Compare active and staged voice routes using identical synthetic input.

No microphone is opened. The candidate is selected by fixed Worker admin paths,
never a caller-supplied origin. Credentials and native exception text stay out
of output. WAVs and transcripts are written only inside the ignored private tree.
This measures the whole route; model-only benchmarks are a separate comparison.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
import re
import statistics
import time
import uuid
import wave

import aiohttp

from check_character_bridge import MODEL, ORIGIN, ROOT, device_credential, fixture

ROUTES = {
    "active": ("/device/session", "/device/voice"),
    "candidate": ("/admin/voice/public/session", "/admin/voice/public/voice"),
}
MAX_PCM_BYTES = 24000 * 2 * 20
MAX_MESSAGE = 65536
WIRE_ERRORS = frozenset({"synthesis_queue_timeout", "synthesis_timeout", "empty_output_transcription",
    "response_timeout", "response_stalled", "synthesis_busy", "synthesis_failed"})
INTERRUPT_TEXT = "Describe your magnificent personality in two short sentences."


class BenchmarkError(Exception):
    """Only locally constructed, content-free error reasons are exposed."""


def route_configuration(route: str, bridge_token_file: Path) -> tuple[str, str, dict]:
    admission_path, voice_path = ROUTES[route]
    token = device_credential() if route == "active" else bridge_token_file.read_text(encoding="utf-8-sig").strip()
    if not token or (route == "candidate" and not re.fullmatch(r"[0-9a-f]{64}", token)):
        raise BenchmarkError("invalid_local_credential")
    return admission_path, voice_path, {"Authorization": "Bearer " + token}


def validate_session(metadata, expected_socket: str) -> str:
    if (not isinstance(metadata, dict) or metadata.get("model") != MODEL
            or metadata.get("websocket_url") != expected_socket
            or not isinstance(metadata.get("token"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", metadata["token"])):
        raise BenchmarkError("unexpected_session_route")
    return metadata["token"]


async def receive(socket):
    frame = await socket.receive()
    if frame.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
        raise BenchmarkError("socket_closed_before_turn_boundary")
    if len(frame.data) > MAX_MESSAGE:
        raise BenchmarkError("oversized_voice_message")
    try:
        data = json.loads(frame.data)
    except (ValueError, TypeError):
        raise BenchmarkError("invalid_voice_json") from None
    if not isinstance(data, dict) or "error" in data or "toolCall" in data:
        raise BenchmarkError("unexpected_voice_message")
    status = data.get("voiceBridge")
    if status is not None:
        if not isinstance(status, dict) or len(data) != 1 or len(status) != 1:
            raise BenchmarkError("invalid_voice_status")
        if "error" in status:
            reason = status["error"]
            raise BenchmarkError(reason if isinstance(reason, str) and reason in WIRE_ERRORS else "unknown_voice_error")
        if status.get("status") not in {"queued", "synthesizing"}:
            raise BenchmarkError("invalid_voice_status")
    return data


async def send_input(socket, sample: bytes, input_end: asyncio.Future, *, interrupt: bool,
                     clock=time.monotonic, sleep=asyncio.sleep):
    if interrupt:
        input_end.set_result(clock())
        await socket.send_json({"clientContent": {"turns": [{"role": "user", "parts": [
            {"text": INTERRUPT_TEXT}]}], "turnComplete": True}})
        return
    for offset in range(0, len(sample), 1280):
        chunk = sample[offset:offset + 1280]
        await socket.send_json({"realtimeInput": {"audio": {
            "data": base64.b64encode(chunk).decode("ascii"), "mimeType": "audio/pcm;rate=16000"}}})
        await sleep(len(chunk) / 32000)
    # Start response latency immediately before submitting the EOF, including
    # the send wait. The receiver runs concurrently, retaining pre-EOF arrivals.
    input_end.set_result(clock())
    await socket.send_json({"realtimeInput": {"audioStreamEnd": True}})


async def read_turn(socket, input_end: asyncio.Future, *, interrupt=False, clock=time.monotonic):
    pcm = bytearray()
    transcript = []
    transcript_chars = 0
    first_audio = last_audio = None
    max_gap = 0.0
    cancel_at = interrupted_at = None
    late_audio_bytes = 0
    stages = []
    while True:
        data = await receive(socket)
        observed = clock()
        if "voiceBridge" in data:
            stages.append({"status": data["voiceBridge"]["status"], "at": observed})
        content = data.get("serverContent", {})
        if not isinstance(content, dict):
            raise BenchmarkError("invalid_server_content")
        transcription = content.get("outputTranscription", {})
        if not isinstance(transcription, dict):
            raise BenchmarkError("invalid_transcription")
        text = transcription.get("text", "")
        if not isinstance(text, str) or transcript_chars + len(text) > 4000:
            raise BenchmarkError("invalid_transcription")
        transcript.append(text)
        transcript_chars += len(text)
        model_turn = content.get("modelTurn", {})
        if not isinstance(model_turn, dict) or not isinstance(model_turn.get("parts", []), list):
            raise BenchmarkError("invalid_model_turn")
        for part in model_turn.get("parts", []):
            if not isinstance(part, dict):
                raise BenchmarkError("invalid_model_part")
            inline = part.get("inlineData")
            if inline is None:
                continue
            if not isinstance(inline, dict) or inline.get("mimeType") != "audio/pcm;rate=24000":
                raise BenchmarkError("unexpected_pcm_format")
            try:
                chunk = base64.b64decode(inline.get("data", ""), validate=True)
            except (ValueError, TypeError):
                raise BenchmarkError("invalid_pcm_encoding") from None
            if not chunk or len(chunk) % 2 or len(pcm) + len(chunk) > MAX_PCM_BYTES:
                raise BenchmarkError("invalid_pcm_length")
            if first_audio is None:
                first_audio = observed
            if last_audio is not None:
                max_gap = max(max_gap, observed - last_audio)
            last_audio = observed
            pcm.extend(chunk)
            if cancel_at is not None:
                late_audio_bytes += len(chunk)
            if interrupt and cancel_at is None:
                cancel_at = clock()
                await socket.send_json({"voiceBridge": {"interrupt": True}})
        if content.get("interrupted") is True and interrupted_at is None:
            interrupted_at = observed
        if content.get("turnComplete") is True:
            if first_audio is None:
                raise BenchmarkError("empty_voice_turn")
            if interrupt and (cancel_at is None or interrupted_at is None):
                raise BenchmarkError("interruption_not_acknowledged")
            if not interrupt and interrupted_at is not None:
                raise BenchmarkError("unexpected_interruption")
            ended = await input_end
            return bytes(pcm), {
                "first_pcm_seconds": round(first_audio - ended, 6),
                "first_pcm_before_input_end": first_audio < ended,
                "turn_complete_seconds": round(observed - ended, 6),
                "audio_seconds": round(len(pcm) / 48000, 6),
                "max_pcm_gap_seconds": round(max_gap, 6),
                "interrupt_sent": cancel_at is not None,
                "interrupt_ack_seconds": round(interrupted_at - cancel_at, 6) if cancel_at is not None and interrupted_at is not None else None,
                "audio_bytes_after_interrupt_sent": late_audio_bytes,
                "voice_stages": [{"status": item["status"], "seconds_from_input_end": round(item["at"] - ended, 6)} for item in stages],
                "transcript": "".join(transcript),
            }


async def measured_turn(socket, sample, *, interrupt=False):
    input_end = asyncio.get_running_loop().create_future()
    receiver = asyncio.create_task(read_turn(socket, input_end, interrupt=interrupt))
    sender = asyncio.create_task(send_input(socket, sample, input_end, interrupt=interrupt))
    try:
        async with asyncio.timeout(40):
            result, _ = await asyncio.gather(receiver, sender)
            return result
    finally:
        for task in (receiver, sender):
            task.cancel()
        await asyncio.gather(receiver, sender, return_exceptions=True)


def save_report(output: Path, report: dict, *, clock=time.monotonic, sleep=time.sleep):
    # Dropbox/indexing can temporarily deny Windows atomic replacements. Each
    # save owns a unique staging file; preserve the prior complete report until
    # replacement succeeds. A failed staging file remains as private evidence.
    temporary = output / (".report-" + uuid.uuid4().hex + ".tmp")
    serialized = json.dumps(report, indent=2, allow_nan=False) + "\n"
    deadline = clock() + 2.0
    while True:
        try:
            temporary.write_text(serialized, encoding="utf-8")
            temporary.replace(output / "report.json")
            return
        except PermissionError:
            remaining = deadline - clock()
            if remaining <= 0:
                raise
            sleep(min(0.1, remaining))


def failure_message(output: Path, report: dict, error: Exception) -> str:
    report["status"] = "failed"
    report["error"] = str(error) if isinstance(error, BenchmarkError) else type(error).__name__
    message = "Route benchmark failed: " + report["error"]
    try:
        save_report(output, report)
    except Exception as save_error:
        # A reporting failure must not replace the original network/runtime
        # error or expose exception strings containing URLs or credentials.
        message += "; report save also failed: " + type(save_error).__name__
    return message + "\n"


def save_wav(path: Path, pcm: bytes):
    with path.open("xb") as target:
        with wave.open(target, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(24000)
            wav.writeframes(pcm)


def summary(sessions):
    result = {}
    for index, label in enumerate(("first_reply", "interrupted_reply", "recovery_reply")):
        turns = [s["turns"][index] for s in sessions if len(s.get("turns", [])) > index]
        result[label] = {"completed": len(turns)}
        for field in ("first_pcm_seconds", "turn_complete_seconds", "audio_seconds", "interrupt_ack_seconds"):
            values = [t[field] for t in turns if t.get(field) is not None]
            if values:
                result[label][field] = {"median": round(statistics.median(values), 6), "min": min(values), "max": max(values)}
    return result


async def benchmark(args, output: Path, report: dict):
    admission_path, voice_path, auth = route_configuration(args.route, args.bridge_token_file)
    websocket_url = ORIGIN.replace("https://", "wss://", 1) + voice_path
    sample = fixture()
    report.update(input_pcm_sha256=hashlib.sha256(sample).hexdigest(), input_audio_seconds=len(sample) / 32000)
    save_report(output, report)
    timeout = aiohttp.ClientTimeout(total=35)
    async with asyncio.timeout(args.max_run_seconds), aiohttp.ClientSession(timeout=timeout) as client:
        for index in range(args.repeats):
            row = {"session": index + 1, "turns": []}
            report["sessions"].append(row)
            began = time.monotonic()
            async with client.post(ORIGIN + admission_path, headers=auth, allow_redirects=False) as response:
                if response.status != 200:
                    raise BenchmarkError("admission_http_" + str(response.status))
                if response.content_length and response.content_length > 16384:
                    raise BenchmarkError("oversized_session_response")
                raw = bytearray()
                async for piece in response.content.iter_chunked(4096):
                    raw.extend(piece)
                    if len(raw) > 16384:
                        raise BenchmarkError("oversized_session_response")
                metadata = json.loads(raw)
            row["admission_seconds"] = round(time.monotonic() - began, 6)
            ticket = validate_session(metadata, websocket_url)
            upgrade = time.monotonic()
            # Candidate admin sockets require operator authentication. Active
            # device sockets intentionally receive only their one-use ticket.
            socket_headers = auth if args.route == "candidate" else None
            async with client.ws_connect(websocket_url, params={"access_token": ticket}, headers=socket_headers,
                    max_msg_size=MAX_MESSAGE, compress=0, heartbeat=20) as socket:
                row["upgrade_seconds"] = round(time.monotonic() - upgrade, 6)
                setup = time.monotonic()
                await socket.send_json({"setup": {"model": MODEL}})
                async with asyncio.timeout(15):
                    acknowledgment = await receive(socket)
                if "setupComplete" not in acknowledgment:
                    raise BenchmarkError("missing_setup_acknowledgment")
                row["setup_ack_seconds"] = round(time.monotonic() - setup, 6)
                row["session_ready_seconds"] = round(time.monotonic() - began, 6)
                await socket.send_json({"voiceBridge": {"status": True}})
                for turn_index in range(3):
                    pcm, metrics = await measured_turn(socket, sample, interrupt=turn_index == 1)
                    metrics["turn"] = turn_index + 1
                    save_wav(output / f"session-{index + 1}-turn-{turn_index + 1}.wav", pcm)
                    row["turns"].append(metrics)
                    report["summary"] = summary(report["sessions"])
                    save_report(output, report)
                    public = {key: value for key, value in metrics.items() if key != "transcript"}
                    print(json.dumps({"session": index + 1, "passed": True, **public}), flush=True)
            replay_headers = {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Version": "13",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", **(auth if args.route == "candidate" else {})}
            async with client.get(ORIGIN + voice_path, params={"access_token": ticket},
                    headers=replay_headers, allow_redirects=False) as response:
                row["consumed_ticket_replay_http"] = response.status
                if response.status != 401:
                    raise BenchmarkError("consumed_ticket_replay_not_rejected")
            row["complete"] = True
            save_report(output, report)
    report["status"] = "complete"
    save_report(output, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--route", choices=tuple(ROUTES), required=True)
    parser.add_argument("--label", required=True, help="Non-secret label, such as local-5070ti or modal-a10-warm")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--bridge-token-file", type=Path, default=ROOT / "private/voice-bridge-token.txt")
    parser.add_argument("--repeats", type=int, choices=range(1, 6), default=3)
    parser.add_argument("--max-run-seconds", type=int, choices=range(60, 901), default=300)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", args.label):
        parser.error("Label must contain only 1..64 letters, digits, underscores or hyphens")
    output = args.output.resolve()
    if not output.is_relative_to((ROOT / "private").resolve()):
        parser.error("Output must be inside the ignored private/ directory")
    output.mkdir(parents=True, exist_ok=False)
    report = {"schema_version": 1, "created_utc": datetime.now(timezone.utc).isoformat(),
        "label": args.label, "route": args.route, "status": "running", "microphone_opened": False,
        "model": MODEL, "sessions": [], "summary": {},
        "limitations": ["Whole-route first PCM includes Gemini and network time; it is not model-only inference latency.",
            "Responses may differ across trials; identical input does not fix Gemini output or cloud scheduling.",
            "Does not measure ESP32 prebuffer, physical speaker output, microphone detection, or audible quality.",
            "A first PCM before EOF is reported explicitly, not clamped to zero."]}
    try:
        save_report(output, report)
        asyncio.run(benchmark(args, output, report))
    except Exception as exc:
        parser.exit(1, failure_message(output, report, exc))


if __name__ == "__main__":
    main()
