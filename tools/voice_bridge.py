"""Resident raw-XTTS voice replacement for the existing Gemini Live protocol.

The Worker owns long-lived Google credentials and personality. This loopback
service receives one-use upstream tokens, keeps each Gemini conversation intact,
and replaces only its output audio. No transcript or microphone audio is logged.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import random
import re
import secrets
import time

import aiohttp
from aiohttp import web

from preview_character_voice import WORKSPACE, load_profile, validate_model

GEMINI_MODEL = "models/gemini-3.8-live"
GEMINI_URL = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContentConstrained"
HEX_TOKEN = re.compile(r"[0-9a-f]{64}\Z")
MAX_MESSAGE = 65536
MAX_AUDIO_BYTES = 24000 * 2 * 20
MAX_TEXT = 2000
PCM_FRAME_BYTES = 4096
LOG = logging.getLogger("voice_bridge")
SAFE_REASONS = frozenset({
    "synthesis_failed", "synthesis_capacity", "audio_limit", "empty_output_transcription",
    "overlapping_upstream_turn", "upstream_protocol_error", "invalid_server_content",
    "invalid_transcription", "transcription_after_generation", "transcription_limit",
    "transcription_word_limit", "device_socket_error", "device_binary_frame",
    "interrupt_before_setup", "invalid_device_message", "invalid_setup_order",
    "upstream_socket_error", "voice_processing_failed", "invalid_synthesized_audio",
    "CUDA_required", "invalid_voice_settings", "invalid_sample_rate",
    "bridge_token_must_be_64_lowercase_hex", "invalid_session_limit",
})


def safe_reason(exc: BaseException) -> str:
    """Allowlisted local diagnostics; provider exception strings remain private."""
    reason = str(exc)
    return reason if reason in SAFE_REASONS else type(exc).__name__


def timestamp(value: object) -> float:
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("invalid_expiration")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("missing_timezone")
        return parsed.timestamp()
    except (ValueError, OverflowError) as exc:
        raise ValueError("invalid_expiration") from exc


class TicketStore:
    """All access is synchronous on one event loop: consumption is atomic."""

    def __init__(self, capacity: int = 20, clock=time.time):
        self.capacity, self.clock = capacity, clock
        self.pending: dict[str, tuple[float, dict]] = {}

    def issue(self, payload: object) -> str:
        now = self.clock()
        self.pending = {key: item for key, item in self.pending.items() if item[0] > now}
        fields = {"token", "model", "expires_at", "new_session_expires_at", "websocket_url"}
        if not isinstance(payload, dict) or set(payload) != fields:
            raise ValueError("invalid_session")
        token = payload["token"]
        if not isinstance(token, str) or not token.startswith("auth_tokens/") or not 12 < len(token) <= 8192 or any(ord(c) <= 32 for c in token):
            raise ValueError("invalid_upstream_token")
        if payload["model"] != GEMINI_MODEL or payload["websocket_url"] != GEMINI_URL:
            raise ValueError("invalid_upstream_endpoint")
        expiry = min(timestamp(payload["expires_at"]), timestamp(payload["new_session_expires_at"]), now + 60)
        if expiry <= now + 2:
            raise ValueError("expired_session")
        if len(self.pending) >= self.capacity:
            raise OverflowError("ticket_capacity")
        ticket = secrets.token_hex(32)
        self.pending[ticket] = (expiry, dict(payload))
        return ticket

    def consume(self, ticket: str) -> dict | None:
        if not HEX_TOKEN.fullmatch(ticket):
            return None
        item = self.pending.pop(ticket, None)
        return item[1] if item is not None and item[0] > self.clock() else None


class TextChunker:
    """Keep transcription fragments intact until a sentence or bounded pass."""

    def __init__(self, limit: int = 90):
        if not 40 <= limit <= 220:
            raise ValueError("invalid_chunk_limit")
        self.limit, self.pending, self.total = limit, "", 0

    def feed(self, text: str = "", final: bool = False) -> list[str]:
        if not isinstance(text, str):
            raise ValueError("invalid_transcription")
        self.total += len(text)
        if self.total > MAX_TEXT:
            raise ValueError("transcription_limit")
        self.pending += text
        chunks = []
        while self.pending.strip():
            self.pending = self.pending.lstrip()
            candidate = self.pending[:self.limit + 1]
            # A truncated candidate's artificial end is not a sentence end.
            endings = r"[.!?;:](?:\s+|$)" if len(self.pending) <= self.limit else r"[.!?;:]\s+"
            sentences = [m.end() for m in re.finditer(endings, candidate) if 20 <= m.end() <= self.limit]
            if sentences:
                cut = min(sentences[0], self.limit)
            elif len(self.pending) > self.limit:
                cut = candidate.rfind(" ", 0, self.limit + 1)
                if cut <= 0:
                    raise ValueError("transcription_word_limit")
            elif final:
                cut = len(self.pending)
            else:
                break
            chunk = " ".join(self.pending[:cut].split())
            self.pending = self.pending[cut:]
            if chunk:
                chunks.append(chunk)
        return chunks


class ResidentVoice:
    """One GPU worker; canceled queued jobs are skipped before inference."""

    def __init__(self, profile: Path, model_dir: Path):
        self.profile_path, self.model_dir = profile, model_dir
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="xtts")
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=10)
        self.worker = None
        self.ready = False
        self.gap_bytes = 24000 * 2 * 120 // 1000

    def _load(self):
        profile, references = load_profile(self.profile_path)
        validate_model(self.model_dir)
        import numpy as np
        import torch
        from TTS.config.shared_configs import BaseDatasetConfig
        from TTS.tts.configs.xtts_config import XttsConfig
        from TTS.tts.models.xtts import Xtts, XttsArgs, XttsAudioConfig

        if not torch.cuda.is_available():
            raise RuntimeError("CUDA_required")
        self.np, self.torch = np, torch
        self.settings = profile["synthesis"]
        self.limit = min(90, int(self.settings.get("whole_line_story_followup_max_chars", 90)))
        self.temperature = float(self.settings["temperature"])
        self.speed = float(self.settings["effective_default_speed"])
        self.seed = int(self.settings["seed"])
        if not 40 <= self.limit <= 90 or not 0 < self.temperature <= 1 or not .5 <= self.speed <= 1.5 or not 0 < self.seed < 2**32:
            raise ValueError("invalid_voice_settings")
        config = XttsConfig()
        config.load_json(str(self.model_dir / "config.json"))
        if config.audio.output_sample_rate != 24000:
            raise ValueError("invalid_sample_rate")
        self.model = Xtts.init_from_config(config)
        with torch.serialization.safe_globals([XttsConfig, XttsAudioConfig, XttsArgs, BaseDatasetConfig]):
            self.model.load_checkpoint(config, checkpoint_dir=str(self.model_dir), eval=True, use_deepspeed=False)
        self.model.cuda()
        with torch.no_grad():
            self.conditioning, self.speaker = self.model.get_conditioning_latents(audio_path=[str(ref) for ref in references])

    def _render(self, text: str) -> bytes:
        np, torch = self.np, self.torch
        random.seed(self.seed)
        np.random.seed(self.seed)
        torch.manual_seed(self.seed)
        with torch.no_grad():
            result = self.model.inference(text, self.settings.get("language", "en"), self.conditioning,
                                          self.speaker, temperature=self.temperature, speed=self.speed,
                                          enable_text_splitting=False)
        samples = np.asarray(result["wav"], dtype=np.float32).reshape(-1)
        if not len(samples) or not np.isfinite(samples).all():
            raise RuntimeError("invalid_synthesized_audio")
        peak = float(np.max(np.abs(samples)))
        gain = min(1.0, .95 / peak) if peak else 1.0
        return np.rint(np.clip(samples * gain, -1, 1) * 32767).astype("<i2").tobytes()

    async def start(self):
        await asyncio.get_running_loop().run_in_executor(self.executor, self._load)
        self.worker = asyncio.create_task(self._work())
        self.ready = True
        LOG.info("model_ready pipeline=raw_xtts_clone sample_rate=24000 original_dsp=0")

    async def _work(self):
        while True:
            job = await self.queue.get()
            if job is None:
                return
            text, result = job
            if result.cancelled():
                continue
            try:
                pcm = await asyncio.get_running_loop().run_in_executor(self.executor, self._render, text)
                if not result.done():
                    result.set_result(pcm)
            except Exception:
                if not result.done():
                    result.set_exception(RuntimeError("synthesis_failed"))

    async def synthesize(self, text: str) -> bytes:
        result = asyncio.get_running_loop().create_future()
        try:
            self.queue.put_nowait((text, result))
        except asyncio.QueueFull as exc:
            raise RuntimeError("synthesis_capacity") from exc
        try:
            return await asyncio.wait_for(result, timeout=45)
        except BaseException:
            result.cancel()
            raise

    async def close(self):
        self.ready = False
        if self.worker:
            await self.queue.put(None)
            await self.worker
        self.executor.shutdown(wait=True, cancel_futures=True)


@dataclass
class Turn:
    number: int
    chunker: TextChunker
    chunks: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=32))
    task: asyncio.Task | None = None
    upstream_done: bool = False
    text_done: bool = False
    audio_done: bool = False
    boundary_sent: bool = False
    cancelled: bool = False
    audio_bytes: int = 0


class VoiceRelay:
    """Session-local cancellation, independent of Google's playback timing."""

    def __init__(self, voice, send):
        self.voice, self.send = voice, send
        self.current: Turn | None = None
        self.discard_upstream = False
        self.number = 0
        self.lock = asyncio.Lock()
        self.failure = asyncio.get_running_loop().create_future()
        self.tasks: set[asyncio.Task] = set()

    def _new_turn(self) -> Turn:
        if self.current and not self.current.boundary_sent:
            raise RuntimeError("overlapping_upstream_turn")
        self.number += 1
        turn = Turn(self.number, TextChunker(getattr(self.voice, "limit", 90)))
        self.current = turn
        turn.task = asyncio.create_task(self._speak(turn))
        self.tasks.add(turn.task)
        turn.task.add_done_callback(self.tasks.discard)
        return turn

    async def _finish(self, turn: Turn):
        # Caller holds the same lock used for PCM and interrupt delivery.
        if turn.cancelled or turn.boundary_sent or not turn.audio_done:
            return
        if not turn.audio_bytes:
            raise RuntimeError("empty_output_transcription")
        if turn.upstream_done:
            await self.send({"serverContent": {"generationComplete": True, "turnComplete": True}})
            turn.boundary_sent = True

    async def _speak(self, turn: Turn):
        try:
            first = True
            while True:
                text = await turn.chunks.get()
                if text is None:
                    break
                pcm = await self.voice.synthesize(text)
                if not first:
                    pcm = bytes(getattr(self.voice, "gap_bytes", 5760)) + pcm
                first = False
                if len(pcm) % 2 or not pcm or turn.audio_bytes + len(pcm) > MAX_AUDIO_BYTES:
                    raise RuntimeError("audio_limit")
                for offset in range(0, len(pcm), PCM_FRAME_BYTES):
                    async with self.lock:
                        if turn.cancelled or self.current is not turn:
                            return
                        frame = pcm[offset:offset + PCM_FRAME_BYTES]
                        await self.send({"serverContent": {"modelTurn": {"role": "model", "parts": [{"inlineData": {
                            "mimeType": "audio/pcm;rate=24000", "data": base64.b64encode(frame).decode("ascii")}}]}}})
                        turn.audio_bytes += len(frame)
                    # Let cancellation and input sockets run between chunks.
                    await asyncio.sleep(0)
            async with self.lock:
                turn.audio_done = True
                await self._finish(turn)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not turn.cancelled and not self.failure.done():
                self.failure.set_result(safe_reason(exc))

    async def interrupt(self):
        async with self.lock:
            await self._interrupt_locked()

    async def _interrupt_locked(self):
        turn = self.current
        if turn is None or turn.cancelled:
            return
        turn.cancelled = True
        if turn.task:
            turn.task.cancel()
        self.discard_upstream = not turn.upstream_done
        # The device can still be playing buffered PCM after this boundary.
        # Its later local interrupt must not create a second protocol turn.
        if not turn.boundary_sent:
            await self.send({"serverContent": {"interrupted": True, "turnComplete": True}})
            turn.boundary_sent = True

    async def upstream(self, message: dict):
        # The discard decision and old-turn completion must be atomic with a
        # device interrupt; otherwise completion can race cancellation and
        # accidentally leave the following turn in discard mode.
        async with self.lock:
            await self._upstream_locked(message)

    async def _upstream_locked(self, message: dict):
        if not isinstance(message, dict) or "error" in message or "toolCall" in message:
            raise RuntimeError("upstream_protocol_error")
        metadata = {key: value for key, value in message.items() if key in
                    {"setupComplete", "usageMetadata", "sessionResumptionUpdate", "voiceActivity", "goAway"}}
        if metadata:
            await self.send(metadata)
        content = message.get("serverContent")
        if content is None:
            return
        if not isinstance(content, dict):
            raise RuntimeError("invalid_server_content")
        if self.discard_upstream:
            if content.get("turnComplete"):
                self.discard_upstream = False
                if self.current:
                    self.current.upstream_done = True
            return
        has_output = any(key in content for key in ("modelTurn", "outputTranscription", "generationComplete", "interrupted", "turnComplete"))
        if not has_output:
            return
        turn = self.current
        if turn is None or turn.upstream_done:
            turn = self._new_turn()
        if content.get("interrupted"):
            await self._interrupt_locked()
            if content.get("turnComplete"):
                self.discard_upstream = False
                turn.upstream_done = True
            return
        transcription = content.get("outputTranscription", {})
        if not isinstance(transcription, dict):
            raise RuntimeError("invalid_transcription")
        text = transcription.get("text", "")
        if text and turn.text_done:
            raise RuntimeError("transcription_after_generation")
        final = bool(content.get("generationComplete") or content.get("turnComplete"))
        chunks = turn.chunker.feed(text, final=final)
        if text:
            # Useful for the existing private desktop diagnostic. Neither the
            # server nor firmware logs or retains conversational transcripts.
            forwarded = {"text": text}
            if isinstance(transcription.get("finished"), bool):
                forwarded["finished"] = transcription["finished"]
            if not turn.cancelled:
                await self.send({"serverContent": {"outputTranscription": forwarded}})
        for chunk in chunks:
            turn.chunks.put_nowait(chunk)
        if final and not turn.text_done:
            turn.text_done = True
            turn.chunks.put_nowait(None)
        if content.get("turnComplete"):
            turn.upstream_done = True
            await self._finish(turn)

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


class Bridge:
    def __init__(self, voice, secret: str, max_sessions: int = 10, tickets: TicketStore | None = None):
        if not HEX_TOKEN.fullmatch(secret):
            raise ValueError("bridge_token_must_be_64_lowercase_hex")
        if not 1 <= max_sessions <= 10:
            raise ValueError("invalid_session_limit")
        self.voice, self.secret, self.max_sessions = voice, secret, max_sessions
        self.tickets = tickets or TicketStore()
        self.active = 0
        self.client: aiohttp.ClientSession | None = None

    def authorized(self, request) -> bool:
        supplied = request.headers.get("Authorization", "")
        return secrets.compare_digest(supplied.encode(), ("Bearer " + self.secret).encode())

    async def health(self, request):
        return web.json_response({"ready": self.voice.ready, "pipeline": "raw_xtts_clone", "active_sessions": self.active}, status=200 if self.voice.ready else 503)

    async def register(self, request):
        if not self.authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        if not self.voice.ready or self.active >= self.max_sessions:
            return web.json_response({"error": "voice_unavailable"}, status=503)
        try:
            ticket = self.tickets.issue(await request.json())
        except (ValueError, TypeError, json.JSONDecodeError):
            return web.json_response({"error": "invalid_session"}, status=400)
        except OverflowError:
            return web.json_response({"error": "voice_busy"}, status=503)
        return web.json_response({"ticket": ticket}, headers={"Cache-Control": "no-store"})

    async def websocket(self, request):
        if not self.authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        if not self.voice.ready or self.active >= self.max_sessions:
            return web.json_response({"error": "voice_busy"}, status=503)
        ws = web.WebSocketResponse(max_msg_size=MAX_MESSAGE, heartbeat=20, compress=False)
        if not ws.can_prepare(request).ok:
            return web.json_response({"error": "websocket_required"}, status=400)
        if set(request.query) != {"access_token"} or len(request.query.getall("access_token")) != 1:
            return web.json_response({"error": "invalid_ticket"}, status=401)
        session = self.tickets.consume(request.query["access_token"])
        if session is None:
            return web.json_response({"error": "invalid_ticket"}, status=401)
        self.active += 1
        upstream = None
        relay = None
        tasks = []
        try:
            assert self.client is not None
            upstream = await self.client.ws_connect(GEMINI_URL, params={"access_token": session["token"]},
                max_msg_size=MAX_MESSAGE, heartbeat=20, compress=0, timeout=aiohttp.ClientWSTimeout(ws_close=5))
            await ws.prepare(request)
            relay = VoiceRelay(self.voice, ws.send_json)

            async def receive_device():
                setup_seen = False
                async for frame in ws:
                    if frame.type != aiohttp.WSMsgType.TEXT:
                        if frame.type == aiohttp.WSMsgType.ERROR:
                            raise RuntimeError("device_socket_error")
                        if frame.type == aiohttp.WSMsgType.BINARY:
                            raise RuntimeError("device_binary_frame")
                        continue
                    message = json.loads(frame.data)
                    if message == {"voiceBridge": {"interrupt": True}}:
                        if not setup_seen:
                            raise RuntimeError("interrupt_before_setup")
                        await relay.interrupt()
                        continue
                    if not isinstance(message, dict) or len(message) != 1:
                        raise RuntimeError("invalid_device_message")
                    key = next(iter(message))
                    if key not in {"setup", "realtimeInput", "clientContent"} or not isinstance(message[key], dict):
                        raise RuntimeError("invalid_device_message")
                    if (not setup_seen and key != "setup") or (setup_seen and key == "setup"):
                        raise RuntimeError("invalid_setup_order")
                    setup_seen = True
                    await upstream.send_str(frame.data)

            async def receive_upstream():
                async for frame in upstream:
                    if frame.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                        await relay.upstream(json.loads(frame.data))
                    elif frame.type == aiohttp.WSMsgType.ERROR:
                        raise RuntimeError("upstream_socket_error")

            tasks = [asyncio.create_task(receive_device()), asyncio.create_task(receive_upstream())]
            completed, _ = await asyncio.wait([*tasks, relay.failure], return_when=asyncio.FIRST_COMPLETED)
            for task in completed:
                if task is relay.failure:
                    raise RuntimeError(relay.failure.result())
                task.result()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Exception strings may contain provider URLs/credentials or text.
            LOG.warning("session_failed reason=%s", safe_reason(exc))
            if ws.prepared:
                await ws.close(code=1011, message=b"voice_bridge_failed")
            else:
                return web.json_response({"error": "voice_unavailable"}, status=503)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if relay:
                await relay.close()
            if upstream:
                await upstream.close()
            if ws.prepared:
                await ws.close()
            self.active -= 1
            LOG.info("session_closed active=%d", self.active)
        return ws

    def application(self):
        app = web.Application(client_max_size=16384)
        app.router.add_get("/health", self.health)
        app.router.add_post("/sessions", self.register)
        app.router.add_get("/voice", self.websocket)

        async def startup(app):
            self.client = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=15))

        async def cleanup(app):
            if self.client:
                await self.client.close()

        app.on_startup.append(startup)
        app.on_cleanup.append(cleanup)
        return app


async def serve(args):
    secret = args.token_file.read_text(encoding="utf-8-sig").strip()
    voice = ResidentVoice(args.profile, args.model_dir)
    bridge = Bridge(voice, secret, args.max_sessions)
    runner = web.AppRunner(bridge.application(), access_log=None)
    try:
        await voice.start()
        await runner.setup()
        await web.TCPSite(runner, args.host, args.port).start()
        LOG.info("bridge_ready host=%s port=%d max_sessions=%d", args.host, args.port, args.max_sessions)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        await voice.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, default=WORKSPACE / "private/characters/azmo/voice/voice_profile.json")
    parser.add_argument("--model-dir", type=Path, default=Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ESP32_Companion/voice-preview/models/XTTS-v2")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1", "::1"])
    parser.add_argument("--port", type=int, default=8789)
    parser.add_argument("--max-sessions", type=int, default=10)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # Never enable HTTP access logging: WebSocket URLs contain one-use tickets.
    logging.getLogger("aiohttp.access").disabled = True
    try:
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        LOG.error("bridge_start_failed reason=%s", safe_reason(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
