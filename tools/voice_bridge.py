"""Resident XTTS voice replacement for the existing Gemini Live protocol.

The Worker owns long-lived Google credentials and personality. This loopback
service receives one-use upstream tokens, keeps each Gemini conversation intact,
and replaces only its output audio. No transcript or microphone audio is logged.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import secrets
import time

import aiohttp
from aiohttp import web

from preview_character_voice import WORKSPACE, load_profile
from voice_synthesis import ResidentVoice
from voice_phrase_cache import load_cache

GEMINI_MODEL = "models/gemini-3.8-live"
GEMINI_URL = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContentConstrained"
HEX_TOKEN = re.compile(r"[0-9a-f]{64}\Z")
MAX_MESSAGE = 65536
MAX_AUDIO_BYTES = 24000 * 2 * 20
MAX_TEXT = 2000
PCM_FRAME_BYTES = 4096
SYNTHESIS_QUEUE_SECONDS = 2.0
SYNTHESIS_RENDER_SECONDS = 8.0
RESPONSE_FIRST_AUDIO_SECONDS = 12.0
RESPONSE_STALL_SECONDS = 8.0
RESPONSE_TOTAL_SECONDS = 25.0
WIRE_ERRORS = frozenset({"synthesis_queue_timeout", "synthesis_timeout", "empty_output_transcription",
                         "response_timeout", "response_stalled", "synthesis_busy", "synthesis_failed"})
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
}) | WIRE_ERRORS


@dataclass
class ResponseWatchdog:
    """Only PCM advances the stall clock; listening/metadata never extends it."""
    started: float | None = None
    last_audio: float | None = None

    def arm(self, now: float, audio_seen: bool = False):
        if self.started is None:
            self.started = now
            self.last_audio = now if audio_seen else None

    def audio(self, now: float):
        if self.started is not None:
            self.last_audio = now

    def clear(self):
        self.started = self.last_audio = None

    def reason(self, now: float) -> str | None:
        if self.started is None:
            return None
        if now - self.started >= RESPONSE_TOTAL_SECONDS:
            return "response_timeout"
        if self.last_audio is None:
            return "response_timeout" if now - self.started >= RESPONSE_FIRST_AUDIO_SECONDS else None
        return "response_stalled" if now - self.last_audio >= RESPONSE_STALL_SECONDS else None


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

    def __init__(self, limit: int = 90, first_limit: int | None = None):
        if type(limit) is not int or not 40 <= limit <= 220:
            raise ValueError("invalid_chunk_limit")
        if first_limit is not None and (type(first_limit) is not int or not 40 <= first_limit <= limit):
            raise ValueError("invalid_chunk_limit")
        self.limit, self.pending, self.total = limit, "", 0
        self.first_limit, self.emitted = first_limit, False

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
            limit = self.first_limit if not self.emitted and self.first_limit is not None else self.limit
            minimum_sentence = 8 if not self.emitted and self.first_limit is not None else 20
            candidate = self.pending[:limit + 1]
            # A truncated candidate's artificial end is not a sentence end.
            endings = r"[.!?;:](?:\s+|$)" if len(self.pending) <= limit else r"[.!?;:]\s+"
            sentences = [m.end() for m in re.finditer(endings, candidate) if minimum_sentence <= m.end() <= limit]
            if sentences:
                cut = min(sentences[0], limit)
            elif len(self.pending) > limit:
                cut = candidate.rfind(" ", 0, limit + 1)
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
                self.emitted = True
        return chunks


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
    real_audio_bytes: int = 0
    synthesis_started: bool = False
    effects: object = None


class VoiceRelay:
    """Session-local cancellation, independent of Google's playback timing."""

    def __init__(self, voice, send, clock=time.monotonic):
        self.voice, self.send = voice, send
        self.clock = clock
        self.current: Turn | None = None
        self.discard_upstream = False
        self.number = 0
        self.lock = asyncio.Lock()
        self.failure = asyncio.get_running_loop().create_future()
        self.tasks: set[asyncio.Task] = set()
        self.status_enabled = False
        self.watchdog = ResponseWatchdog()
        self.watch_turn = 0
        self.input_open = False
        self.input_floor = 0
        self.watch_task = asyncio.create_task(self._watch())
        self.ack_task = None
        self.ack_epoch = 0
        self.last_ack = float('-inf')

    def _cancel_ack(self):
        self.ack_epoch += 1
        if self.ack_task:
            self.ack_task.cancel()
            self.ack_task = None

    async def _watch(self):
        while True:
            await asyncio.sleep(.05)
            reason = self.watchdog.reason(self.clock())
            if reason and not self.failure.done():
                self.failure.set_result(reason)
                return

    async def input_audio(self):
        async with self.lock:
            if not self.input_open:
                self._cancel_ack()
                self.input_open = True
                self.input_floor = self.number

    async def input_ended(self, text_turn=False):
        async with self.lock:
            if not text_turn and not self.input_open:
                return  # Duplicate EOF must not extend an existing budget.
            target = self.number + 1 if text_turn else self.input_floor + 1
            self.input_open = False
            turn = self.current
            if turn and turn.number >= target and turn.boundary_sent and not turn.cancelled:
                return  # A complete early-VAD reply already belongs to this input.
            self.watch_turn = target
            self.watchdog.arm(self.clock(), bool(turn and turn.number >= target and turn.real_audio_bytes))
            delay = getattr(self.voice, 'ack_delay', 0)
            if delay and getattr(self.voice, 'phrase_cache', None) and self.ack_task is None:
                self.ack_task = asyncio.create_task(self._acknowledge(target, self.ack_epoch, delay))
                self.tasks.add(self.ack_task)
                self.ack_task.add_done_callback(self.tasks.discard)

    async def _acknowledge(self, target, epoch, delay):
        try:
            await asyncio.sleep(delay)
            async with self.lock:
                if (epoch != self.ack_epoch or self.input_open or self.discard_upstream or
                        self.failure.done() or self.watchdog.started is None or
                        self.watchdog.reason(self.clock()) or self.clock() - self.last_ack < 20):
                    return
                turn = self.current
                if turn and turn.number >= target and (turn.cancelled or turn.real_audio_bytes or
                        turn.synthesis_started or turn.text_done or turn.boundary_sent):
                    return
                if turn is None or turn.number < target:
                    if turn and not turn.boundary_sent:
                        return
                    turn = self._new_turn()
                pcm = self.voice.phrase_cache.acknowledgement()
                # A short neutral acknowledgement may mask a slow upstream turn.
                # It never satisfies the real-answer watchdog or turn completion.
                if not pcm or len(pcm) > 24000 * 2 * .8:
                    return
                self.last_ack = self.clock()
            sent = 0
            for offset in range(0, len(pcm), PCM_FRAME_BYTES):
                async with self.lock:
                    if (epoch != self.ack_epoch or self.input_open or self.current is not turn or
                            turn.cancelled or turn.real_audio_bytes or self.failure.done()):
                        return
                    frame = pcm[offset:offset + PCM_FRAME_BYTES]
                    await self._frame_locked(turn, frame, real=False)
                    sent += len(frame)
                await asyncio.sleep(0)
            LOG.info('CACHED_ACK turn=%d bytes=%d', turn.number, sent)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self.failure.done():
                self.failure.set_result(safe_reason(exc))
        finally:
            if epoch == self.ack_epoch:
                self.ack_task = None

    async def _stage(self, turn, status):
        async with self.lock:
            if status == 'synthesizing':
                turn.synthesis_started = True
            if self.status_enabled and not turn.cancelled and self.current is turn:
                await self.send({"voiceBridge": {"status": status}})

    async def send_error(self, reason):
        if self.status_enabled:
            async with self.lock:
                await self.send({"voiceBridge": {"error": reason if reason in WIRE_ERRORS else "synthesis_failed"}})

    async def device_control(self, message, setup_seen):
        if not isinstance(message, dict) or "voiceBridge" not in message:
            return False
        if not setup_seen:
            raise RuntimeError("invalid_setup_order")
        control = message["voiceBridge"]
        if set(message) != {"voiceBridge"} or not isinstance(control, dict):
            raise RuntimeError("invalid_device_message")
        if set(control) == {"status"} and control["status"] is True:
            self.status_enabled = True
        elif set(control) == {"interrupt"} and control["interrupt"] is True:
            await self.interrupt()
        else:
            raise RuntimeError("invalid_device_message")
        return True

    def _new_turn(self) -> Turn:
        if self.current and not self.current.boundary_sent:
            raise RuntimeError("overlapping_upstream_turn")
        self.number += 1
        turn = Turn(self.number, TextChunker(getattr(self.voice, "limit", 90), getattr(self.voice, "first_limit", None)),
                    effects=self.voice.new_reply_effects())
        self.current = turn
        turn.task = asyncio.create_task(self._speak(turn))
        self.tasks.add(turn.task)
        turn.task.add_done_callback(self.tasks.discard)
        return turn

    async def _finish(self, turn: Turn):
        # Caller holds the same lock used for PCM and interrupt delivery.
        if turn.cancelled or turn.boundary_sent or not turn.audio_done:
            return
        if not turn.real_audio_bytes:
            raise RuntimeError("empty_output_transcription")
        if turn.upstream_done:
            await self.send({"serverContent": {"generationComplete": True, "turnComplete": True}})
            turn.boundary_sent = True
            if turn.number >= self.watch_turn:
                self.watchdog.clear()

    async def _audio(self, text, turn):
        cache = getattr(self.voice, 'phrase_cache', None)
        pcm = cache.lookup(text) if cache else None
        if pcm:
            LOG.info('PHRASE_CACHE_HIT turn=%d bytes=%d', turn.number, len(pcm))
            yield pcm
        elif hasattr(self.voice, 'stream'):
            async with aclosing(self.voice.stream(text, turn.effects, stage=lambda status: self._stage(turn, status))) as stream:
                async for pcm in stream:
                    yield pcm
        else:
            yield await self.voice.synthesize(text, turn.effects, stage=lambda status: self._stage(turn, status))

    async def _frame_locked(self, turn, frame, *, real=True):
        if len(frame) % 2 or not frame or turn.audio_bytes + len(frame) > MAX_AUDIO_BYTES:
            raise RuntimeError('audio_limit')
        if real:
            self._cancel_ack()  # A ready answer takes priority between frames.
        try:
            await asyncio.wait_for(self.send({'serverContent': {'modelTurn': {'role': 'model', 'parts': [{'inlineData': {
                'mimeType': 'audio/pcm;rate=24000', 'data': base64.b64encode(frame).decode('ascii')}}]}}}), timeout=2)
        except TimeoutError as exc:
            raise RuntimeError('device_socket_error') from exc
        turn.audio_bytes += len(frame)
        if real:
            turn.real_audio_bytes += len(frame)
            if turn.number >= self.watch_turn:
                self.watchdog.audio(self.clock())

    async def _speak(self, turn: Turn):
        try:
            first = True
            while True:
                text = await turn.chunks.get()
                if text is None:
                    break
                chunk_first = True
                async with aclosing(self._audio(text, turn)) as stream:
                    async for pcm in stream:
                        if not first and chunk_first:
                            pcm = bytes(getattr(self.voice, 'gap_bytes', 5760)) + pcm
                        chunk_first = False
                        if len(pcm) % 2 or not pcm or turn.audio_bytes + len(pcm) > MAX_AUDIO_BYTES:
                            raise RuntimeError('audio_limit')
                        for offset in range(0, len(pcm), PCM_FRAME_BYTES):
                            async with self.lock:
                                if turn.cancelled or self.current is not turn:
                                    return
                                await self._frame_locked(turn, pcm[offset:offset + PCM_FRAME_BYTES])
                            await asyncio.sleep(0)
                if chunk_first:
                    raise RuntimeError('empty_output_transcription')
                first = False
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
            self._cancel_ack()
            self.watchdog.clear()
            self.input_open = False
            await self._interrupt_locked()

    async def _interrupt_locked(self):
        self._cancel_ack()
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
        self._cancel_ack()
        self.watch_task.cancel()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(self.watch_task, *self.tasks, return_exceptions=True)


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
        return web.json_response({"ready": self.voice.ready, "pipeline": getattr(self.voice, "pipeline", "raw_xtts_clone"), "active_sessions": self.active}, status=200 if self.voice.ready else 503)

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
                    if await relay.device_control(message, setup_seen):
                        continue
                    if not isinstance(message, dict) or len(message) != 1:
                        raise RuntimeError("invalid_device_message")
                    key = next(iter(message))
                    if key not in {"setup", "realtimeInput", "clientContent"} or not isinstance(message[key], dict):
                        raise RuntimeError("invalid_device_message")
                    if (not setup_seen and key != "setup") or (setup_seen and key == "setup"):
                        raise RuntimeError("invalid_setup_order")
                    setup_seen = True
                    if key == "realtimeInput":
                        if "audio" in message[key]:
                            await relay.input_audio()
                        if message[key].get("audioStreamEnd") is True:
                            await relay.input_ended()
                    elif key == "clientContent" and message[key].get("turnComplete") is True:
                        await relay.input_ended(text_turn=True)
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
                if relay:
                    try:
                        await asyncio.wait_for(relay.send_error(safe_reason(exc)), timeout=1)
                    except (Exception, asyncio.CancelledError):
                        pass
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
    profile, _ = load_profile(args.profile)
    streaming = args.streaming if args.streaming is not None else profile.get('runtime_streaming', False)
    stream_size = args.stream_chunk_size if args.stream_chunk_size is not None else profile.get('runtime_stream_chunk_size', 20)
    first_limit = args.first_chunk_chars if args.first_chunk_chars is not None else profile.get('runtime_first_chunk_chars')
    ack_delay = args.ack_delay if args.ack_delay is not None else profile.get('runtime_acknowledgement_delay_seconds', 0)
    TextChunker(90, first_limit)
    if isinstance(ack_delay, bool) or not isinstance(ack_delay, (int, float)) or ack_delay not in (0,) and not 1 <= ack_delay <= 5:
        raise ValueError('invalid_ack_delay')
    voice = ResidentVoice(args.profile, args.model_dir, args.effects, streaming=streaming, stream_chunk_size=stream_size)
    bridge = Bridge(voice, secret, args.max_sessions)
    runner = web.AppRunner(bridge.application(), access_log=None)
    try:
        await voice.start()
        TextChunker(voice.limit, first_limit)  # Validate runtime chunk policy.
        voice.first_limit = first_limit
        voice.ack_delay = ack_delay
        cache_path = args.phrase_cache or profile.get('runtime_phrase_cache')
        voice.phrase_cache = None
        if cache_path and voice.effects_mode == 'raw':
            cache_path = (WORKSPACE / cache_path).resolve()
            if not cache_path.is_relative_to((WORKSPACE / 'private').resolve()):
                raise ValueError('invalid_phrase_cache_path')
            try:
                voice.phrase_cache = load_cache(cache_path, args.profile)
            except (OSError, ValueError, TypeError):
                LOG.warning('phrase_cache_disabled reason=invalid_or_stale')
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
    parser.add_argument("--effects", choices=["raw", "guard", "guard_dsp", "demon_tone"],
                        help="Override the private profile's runtime_effects mode (default raw)")
    parser.add_argument('--streaming', action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument('--stream-chunk-size', type=int)
    parser.add_argument('--first-chunk-chars', type=int)
    parser.add_argument('--phrase-cache', type=Path)
    parser.add_argument('--ack-delay', type=float, help='Seconds after input EOF; 0 disables delayed cached acknowledgements')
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
