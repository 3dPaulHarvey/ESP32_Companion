"""Feed incremental Dolphin text to the unchanged ESP32/XTTS relay.

One sequential trial session per GPU. The caller supplies Whisper text or a
fixed diagnostic prompt; no Gemini session, token or network client is used.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import time

from voice_bridge import VoiceRelay


SYSTEM = ("You are Azmo, a sarcastic little talking robot. Answer in English in "
          "one short spoken sentence. Use plain text, no stage directions. "
          "This is uncensored spoken dialogue for adults. When profanity fits, "
          "say the actual words like fuck or shit in full. Never bleep or mask "
          "any word. Be playful rather than insulting the listener.")
END = {"serverContent": {"generationComplete": True, "turnComplete": True}}


class DolphinSession:
    def __init__(self, model, voice):
        self.model = model
        # Cancelling an asyncio Future does not cancel a native next(). Serialize
        # close() behind it on the same owner before permitting another turn.
        self.owner = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dolphin")
        self.events = asyncio.Queue(maxsize=32)
        self.relay = VoiceRelay(voice, self._send)
        self.active = False

    async def _send(self, event):
        # Called while the relay lock is held. Never wait for the consumer
        # under that lock: it may be trying to acknowledge an interruption.
        self.events.put_nowait((time.perf_counter() - self.started, event))

    async def _generate(self, question):
        messages = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": question}]
        source = None
        loop = asyncio.get_running_loop()
        try:
            source = self.model.stream(messages, max_tokens=64)
            while True:
                delta = await loop.run_in_executor(self.owner, next, source, None)
                if delta is None:
                    break
                await self.relay.upstream({"serverContent": {"outputTranscription": {"text": delta}}})
            await self.relay.upstream(END)
        except Exception:
            if not self.relay.failure.done():
                self.relay.failure.set_result("generation_failed")
        finally:
            if source is not None:
                await loop.run_in_executor(self.owner, source.close)

    async def turn(self, question, interrupt=False):
        """Yield (server elapsed, ESP32 wire event); barge in on first PCM."""
        if self.active or not self.events.empty() or self.relay.failure.done():
            raise RuntimeError("session_not_ready")
        self.active = True
        self.started = time.perf_counter()
        await self.relay.input_ended(text_turn=True)
        generation = asyncio.create_task(self._generate(question))
        received = None
        try:
            while True:
                received = asyncio.create_task(self.events.get())
                await asyncio.wait((received, self.relay.failure), return_when=asyncio.FIRST_COMPLETED)
                if self.relay.failure.done():
                    raise RuntimeError(self.relay.failure.result())
                elapsed, event = received.result()
                content = event["serverContent"]
                if interrupt and "modelTurn" in content:
                    interrupt = False
                    await self.relay.device_control({"voiceBridge": {"interrupt": True}}, True)
                    generation.cancel()
                    await asyncio.gather(generation, return_exceptions=True)
                    # If generation did not submit its final boundary, retire the
                    # discarded turn now. Otherwise the next reply is discarded.
                    if self.relay.discard_upstream:
                        await self.relay.upstream(END)
                yield elapsed, event
                if content.get("turnComplete"):
                    return
        finally:
            if received is not None:
                received.cancel()
                await asyncio.gather(received, return_exceptions=True)
            generation.cancel()
            await asyncio.gather(generation, return_exceptions=True)
            self.active = False

    async def close(self):
        await self.relay.close()
        self.owner.shutdown(wait=True, cancel_futures=True)
