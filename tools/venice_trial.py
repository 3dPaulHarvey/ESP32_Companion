"""Cloud-only Venice probe. Default: free key/access check, no inference.

--live adds one metered transcription and one short streamed chat only if the
key can spend. No microphone, local model, robot or production service access.
"""
import argparse
import asyncio
import getpass
import io
import json
import os
import sys
import time
import wave

import aiohttp

from check_character_bridge import fixture
from make_audio_fixture import QUESTION

API = "https://api.venice.ai/api/v1"
ASR = "nvidia/parakeet-tdt-0.6b-v3"
CHAT = "venice-uncensored-1-2"


class TrialError(Exception):
    """A message safe to print without provider payloads or credentials."""


def wav_bytes(pcm, rate):
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return data.getvalue()


def check_status(response, step):
    if response.status != 200:
        hint = {401: "check key and model access", 402: "check balance and key spending limit",
                429: "rate limited"}.get(response.status, "request failed")
        raise TrialError(f"Venice {step}: HTTP {response.status} ({hint}).")


async def transcribe(session, pcm):
    form = aiohttp.FormData()
    form.add_field("model", ASR)
    form.add_field("response_format", "json")
    form.add_field("file", wav_bytes(pcm, 16000), filename="question.wav", content_type="audio/wav")
    async with session.post(API + "/audio/transcriptions", data=form, allow_redirects=False) as response:
        check_status(response, "transcription")
        data = await response.json()
        text = data.get("text") if isinstance(data, dict) else None
        if not isinstance(text, str) or not 0 < len(text.strip()) <= 200:
            raise TrialError("Invalid transcription; no chat request sent.")
        return text.strip()


async def read_stream(lines, usage):
    """Parse Venice's OpenAI-style SSE, including the separate usage event."""
    finished = received = False
    async for line in lines:
        line = line.strip()
        if not line or line.startswith(b":"):
            continue
        if not line.startswith(b"data:"):
            raise TrialError("Unexpected chat stream format.")
        payload = line[5:].strip()
        if payload == b"[DONE]":
            if received and finished:
                return
            break
        try:
            event = json.loads(payload)
            if "error" in event:
                raise TrialError("Venice returned a streaming error.")
            counts = event.get("usage") or {}
            for field in ("prompt_tokens", "completion_tokens"):
                if type(counts.get(field)) is int and counts[field] >= 0:
                    usage[field] = counts[field]
            for choice in event["choices"]:
                reason = choice.get("finish_reason")
                if finished or reason not in (None, "stop"):
                    raise TrialError("Unexpected or truncated chat reply.")
                text = (choice.get("delta") or {}).get("content")
                if text is not None and not isinstance(text, str):
                    raise TrialError("Invalid chat text.")
                if text:
                    received |= bool(text.strip())
                    yield text
                finished = reason == "stop"
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise TrialError("Invalid chat event.") from exc
    raise TrialError("Empty or incomplete chat stream.")


async def check_access(session):
    async with session.get(API + "/api_keys/rate_limits", allow_redirects=False) as response:
        check_status(response, "key check")
        payload = await response.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or type(data.get("accessPermitted")) is not bool:
        raise TrialError("Venice did not confirm access. No inference requested.")
    balances = data.get("balances")
    if not isinstance(balances, dict):
        raise TrialError("Venice did not confirm a balance. No inference requested.")
    return data["accessPermitted"] and any(
        type(value) in (int, float) and value > 0 for value in balances.values()
    )


async def run_turn(session, pcm):
    timings, usage, parts = {}, {}, []
    start = time.perf_counter()
    question = await transcribe(session, pcm)
    timings["transcription"] = time.perf_counter() - start
    request = {
        "model": CHAT, "max_completion_tokens": 64, "stream": True,
        "stream_options": {"include_usage": True},
        "venice_parameters": {"enable_web_search": "off"},
        "messages": [
            {"role": "system", "content": "You are a sarcastic little robot. Answer accurately in one short, witty spoken sentence. No markdown."},
            {"role": "user", "content": question},
        ],
    }
    async with session.post(API + "/chat/completions", json=request, allow_redirects=False) as response:
        check_status(response, "chat")
        async for text in read_stream(response.content, usage):
            timings.setdefault("first text", time.perf_counter() - start)
            parts.append(text)
    return "".join(parts), timings, usage


async def trial(key, live=False):
    async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {key}"},
                                     timeout=aiohttp.ClientTimeout(total=15)) as session:
        permitted = await check_access(session)
        if not permitted:
            print("Key accepted, but no spendable balance or access. No inference requested.")
            if live:
                raise TrialError("Speech trial skipped. Check Venice credits and key limits.")
            return
        if not live:
            print("Key accepted; inference permitted. No inference requested.")
            return
        try:
            pcm = fixture()
        except (OSError, ValueError) as exc:
            raise TrialError("The verified synthetic question fixture is missing or invalid.") from exc
        print(f"Synthetic question ({len(pcm)/32000:.2f}s): {QUESTION}", flush=True)
        answer, timings, usage = await run_turn(session, pcm)
        print("Venice reply:", json.dumps(answer))
        for label, elapsed in timings.items():
            print(f"  End of input to {label}: {elapsed:.3f}s")
        if usage:
            print("Venice chat tokens:", usage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Also run metered cloud transcription and chat")
    args = parser.parse_args()
    print("Metered Venice speech and text test." if args.live else "Free Venice key check only. No model calls.")
    key = os.environ.get("VENICE_API_KEY", "").strip()
    if not key and sys.stdin.isatty():
        key = getpass.getpass("Venice inference key (hidden, Enter to cancel): ").strip()
    if not key:
        raise TrialError("No Venice key supplied. No requests sent.")
    asyncio.run(trial(key, args.live))


if __name__ == "__main__":
    try:
        main()
    except TrialError as error:
        sys.exit(str(error))
    except (KeyboardInterrupt, EOFError):
        sys.exit("Trial cancelled.")
    except Exception as error:
        sys.exit(f"Trial failed ({type(error).__name__}). No automatic retries.")
