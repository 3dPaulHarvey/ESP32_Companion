"""Exercise the deployed cloned-voice route with synthetic input, never a microphone.

Private transcripts and WAVs are saved only to the requested ignored private folder.
Credentials and native network exceptions are never printed.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
from pathlib import Path
import re
import time
import wave

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://esp32-companion-control.stiener.workers.dev"
MODEL = "models/gemini-3.8-live"
BRIDGE = "wss://esp32-companion-control.stiener.workers.dev/device/voice"


def device_credential() -> str:
    text = (ROOT / "cloudflare-worker/.dev.vars").read_text(encoding="utf-8-sig")
    match = re.search(r"^DEVICE_AUTH_TOKEN\s*=\s*(.*?)\s*$", text, re.M)
    if not match:
        raise ValueError("Device credential is missing from the local configuration")
    return match[1].strip().strip('\"\'')


def fixture() -> bytes:
    pcm = (ROOT / "logs/gemini-input-question.pcm").read_bytes()
    info = json.loads((ROOT / "logs/gemini-input-question.json").read_text())
    if (info.get("source") != "Windows System.Speech synthetic fixture"
            or info.get("microphone_opened") is not False
            or info.get("question") != "What is two plus two?"
            or info.get("sha256") != hashlib.sha256(pcm).hexdigest()
            or not 0 < len(pcm) <= 192000 or len(pcm) % 2):
        raise ValueError("Synthetic fixture identity check failed")
    return pcm


async def send_fixture(socket, pcm):
    for offset in range(0, len(pcm), 1280):
        chunk = pcm[offset:offset + 1280]
        await socket.send_json({"realtimeInput": {"audio": {
            "data": base64.b64encode(chunk).decode(), "mimeType": "audio/pcm;rate=16000"}}})
        await asyncio.sleep(len(chunk) / 32000)
    await socket.send_json({"realtimeInput": {"audioStreamEnd": True}})


async def receive(socket):
    msg = await asyncio.wait_for(socket.receive(), timeout=45)
    if msg.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
        raise ValueError("Voice connection closed before the expected boundary")
    data = json.loads(msg.data)
    if "error" in data or "toolCall" in data:
        raise ValueError("Voice service returned an error or unexpected tool call")
    if "voiceBridge" in data:
        status = data["voiceBridge"]
        if not isinstance(status, dict) or len(data) != 1 or len(status) != 1:
            raise ValueError("Invalid voice bridge progress message")
        if "error" in status:
            allowed = {"synthesis_queue_timeout", "synthesis_timeout", "empty_output_transcription",
                       "response_timeout", "response_stalled", "synthesis_busy", "synthesis_failed"}
            if status["error"] not in allowed:
                raise ValueError("Invalid voice bridge error")
            raise ValueError("Voice bridge reported " + status["error"])
        if status.get("status") not in {"queued", "synthesizing"}:
            raise ValueError("Invalid voice bridge progress state")
    return data


async def read_turn(socket, interrupt=False):
    started = time.monotonic()
    pcm = bytearray()
    transcript = []
    first_audio = None
    cancel_sent = False
    interrupted = False
    stages = []
    while True:
        data = await receive(socket)
        if "voiceBridge" in data:
            stages.append(data["voiceBridge"]["status"])
        content = data.get("serverContent", {})
        if content.get("outputTranscription", {}).get("text"):
            transcript.append(content["outputTranscription"]["text"])
        for part in content.get("modelTurn", {}).get("parts", []):
            inline = part.get("inlineData")
            if not inline:
                continue
            if inline.get("mimeType") != "audio/pcm;rate=24000":
                raise ValueError("Voice service returned an unexpected PCM format")
            chunk = base64.b64decode(inline["data"], validate=True)
            if len(chunk) % 2 or len(pcm) + len(chunk) > 960000:
                raise ValueError("Voice reply exceeded the firmware audio budget")
            if first_audio is None:
                first_audio = time.monotonic() - started
            pcm.extend(chunk)
            if interrupt and not cancel_sent:
                await socket.send_json({"voiceBridge": {"interrupt": True}})
                cancel_sent = True
        interrupted |= bool(content.get("interrupted"))
        if content.get("turnComplete"):
            if not pcm:
                raise ValueError("Voice turn contained no cloned audio")
            if interrupt and not cancel_sent:
                raise ValueError("Interrupt was not exercised")
            if interrupt and not interrupted:
                raise ValueError("Reply completed before cancellation was acknowledged; active interruption was not verified")
            return bytes(pcm), {"first_pcm_seconds": round(first_audio, 3),
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "audio_seconds": round(len(pcm) / 48000, 3),
                "interrupt_sent": cancel_sent, "interrupted_boundary": interrupted, "voice_stages": stages,
                "transcript": "".join(transcript)}


async def run(output, barge, status=False):
    sample = fixture()
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(ORIGIN + "/device/session", headers={
                "Authorization": "Bearer " + device_credential()}, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError(f"Session admission failed with HTTP {response.status}")
            metadata = await response.json()
        if metadata.get("model") != MODEL or metadata.get("websocket_url") != BRIDGE or not re.fullmatch(r"[0-9a-f]{64}", metadata.get("token", "")):
            raise ValueError("Deployed session did not select the expected voice bridge")
        async with session.ws_connect(BRIDGE, params={"access_token": metadata["token"]}, max_msg_size=65536) as socket:
            await socket.send_json({"setup": {"model": MODEL}})
            if "setupComplete" not in await receive(socket):
                raise ValueError("Missing setup acknowledgment")
            if status:
                await socket.send_json({"voiceBridge": {"status": True}})
            reports = []
            for index in range(3 if barge else 1):
                if index == 1:
                    await socket.send_json({"clientContent": {"turns": [{"role": "user", "parts": [{
                        "text": "Describe your magnificent personality in two short sentences."}]}], "turnComplete": True}})
                else:
                    await send_fixture(socket, sample)
                pcm, report = await read_turn(socket, interrupt=index == 1)
                path = output / f"turn-{index + 1}.wav"
                with wave.open(str(path), "wb") as audio:
                    audio.setnchannels(1)
                    audio.setsampwidth(2)
                    audio.setframerate(24000)
                    audio.writeframes(pcm)
                reports.append(report)
                public = {key: value for key, value in report.items() if key != "transcript"}
                print(json.dumps({"turn": index + 1, "passed": True, **public}), flush=True)
            # A consumed ticket must never open a second session.
            async with session.get(ORIGIN + "/device/voice", params={"access_token": metadata["token"]},
                    headers={"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Version": "13",
                        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}, allow_redirects=False) as replay:
                if replay.status != 401:
                    raise ValueError(f"Consumed ticket did not receive the expected HTTP 401 (received {replay.status})")
                print(f"PASS consumed ticket rejected (HTTP {replay.status})", flush=True)
            (output / "report.json").write_text(json.dumps({"microphone_opened": False,
                "route": "Worker -> local XTTS -> Gemini Live", "turns": reports}, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument("--barge", action="store_true")
    parser.add_argument("--status", action="store_true", help="Subscribe to bounded voice queue/synthesis diagnostics")
    args = parser.parse_args()
    output = Path(args.output).resolve()
    if not output.is_relative_to((ROOT / "private").resolve()):
        parser.error("Output must be inside the ignored private/ directory")
    output.mkdir(parents=True, exist_ok=False)
    try:
        asyncio.run(run(output, args.barge, args.status))
    except ValueError as exc:
        parser.exit(1, f"Voice check failed: {exc}\n")
    except Exception:
        parser.exit(1, "Voice check failed: network/runtime failure; inspect the local service diagnostics.\n")


if __name__ == "__main__":
    main()
