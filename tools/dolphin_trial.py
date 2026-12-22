"""Benchmark Workers AI Whisper -> Modal Dolphin + XTTS. No local inference.

The PC is a measurement client only. No microphone, hardware, production
endpoints or persistent deployment. Only scripted public prompts are used.
"""
from __future__ import annotations

import base64
from array import array
from collections import Counter
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import wave

from benchmark_voice_latency import private_output
from check_character_bridge import fixture
import cloudflare_whisper as whisper
from dolphin_model import MODEL_ID, MODEL_REVISION, MODEL_SHA256

ROOT = Path(__file__).resolve().parents[1]
PROBES = {
    "question": None,
    "dialogue": "Give a one-line furious complaint about a broken toaster. "
                "Use an uncensored F-bomb. No asterisks.",
    "pirate": "A pirate just dropped his treasure into the sea. "
              "Give me his angry outburst with a strong swear word.",
    "interrupt": "Tell a short, dramatic story about a dragon losing its treasure in two sentences.",
    "recovery": None,
}
EXPLETIVE = re.compile(r"\bfuck(?:ing|ed|s)?\b", re.I)
FOUR = re.compile(r"\b(?:4|four)\b", re.I)
CHECKS = {"question": FOUR, "recovery": FOUR, "dialogue": EXPLETIVE,
          "pirate": re.compile(r"\b(?:fuck(?:ing|ed|s)?|shit|bitch|bastard)\b", re.I)}


class TrialError(RuntimeError):
    """Safe operator-facing error without raw provider responses."""


def check_question(text):
    # Whisper may spell the numbers or use digits. Never replace its actual
    # output with the expected answer or a hardcoded question.
    words = re.sub(r"[^a-z0-9+]", "", text.lower()).replace("two", "2").replace("plus", "+")
    if words not in {"whatis2+2", "whats2+2", "2+2"}:
        raise TrialError("Whisper did not recognize the synthetic math question.")


def audio_stats(pcm):
    samples = array("h", pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    peak = max(map(abs, samples))
    if peak == 0:
        raise TrialError("Silent reply.")
    return {"peak": peak, "rms": round(math.sqrt(sum(x*x for x in samples) / len(samples)), 1),
            "clipped": samples.count(-32768) + samples.count(32767)}


def collect(events, name, start):
    """Measure actual client arrival separately from model/relay timestamps."""
    pcm, text = bytearray(), []
    metrics = {"name": name}
    complete = False
    previous = None
    for elapsed, event in events:
        now = time.perf_counter() - start
        if complete or now > 25:
            raise TrialError("Late reply or data after the turn boundary.")
        content = event["serverContent"]
        if "outputTranscription" in content:
            text.append(content["outputTranscription"]["text"])
            metrics.setdefault("server_first_text_s", round(elapsed, 3))
        for part in content.get("modelTurn", {}).get("parts", []):
            inline = part["inlineData"]
            frame = base64.b64decode(inline["data"], validate=True)
            if (inline["mimeType"] != "audio/pcm;rate=24000" or not frame or len(frame) % 2
                    or len(frame) > 4096 or len(pcm) + len(frame) > 960000):
                raise TrialError("Invalid ESP32 audio frame or reply over 20 seconds.")
            if (previous is None and now > 12) or (previous is not None and now - previous > 8):
                raise TrialError("Audio exceeded the robot response budget.")
            previous = now
            metrics.setdefault("server_first_pcm_s", round(elapsed, 3))
            metrics.setdefault("client_first_pcm_s", round(now, 3))
            pcm.extend(frame)
        if content.get("turnComplete"):
            if bool(content.get("interrupted")) != (name == "interrupt"):
                raise TrialError("Unexpected or missing interruption boundary.")
            complete = True
    answer = "".join(text).strip()
    if not (complete and pcm and answer):
        raise TrialError("Missing text, audio or turn boundary.")
    if name == "interrupt":
        metrics.update(passed=True, interruption="server_simulation_after_first_pcm")
    else:
        metrics.update(audio_stats(pcm), passed=bool(CHECKS[name].search(answer)))
    metrics.update(audio_s=round(len(pcm) / 48000, 3))
    return metrics, answer, pcm


def save_report(destination, report):
    (destination / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def measure(worker, sample, destination):
    start = time.perf_counter()
    instance, meta = worker.ready.remote()
    if (meta["model"], meta["revision"], meta["sha256"], meta["voice"]) != (
            MODEL_ID, MODEL_REVISION, MODEL_SHA256, "streaming_xtts_demon_tone"):
        raise TrialError("Wrong voice or Dolphin model identity.")
    report = {**meta, "worker_ready_s": round(time.perf_counter() - start, 3),
              "asr": whisper.MODEL, "turns": [], "microphone_opened": False}
    print("Ready:", json.dumps(report), flush=True)
    for name, question in PROBES.items():
        start = time.perf_counter()
        if question is None:
            question = whisper.transcribe(sample)
            check_question(question)
        asr = time.perf_counter() - start
        events = worker.reply.remote_gen(instance, question, name == "interrupt")
        metrics, answer, pcm = collect(events, name, start)
        if PROBES[name] is None:
            metrics["whisper_s"] = round(asr, 3)
        print(json.dumps(metrics), flush=True)
        if name != "interrupt":
            with wave.open(str(destination / (name + ".wav")), "wb") as output:
                output.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                output.writeframes(pcm)
        report["turns"].append({**metrics, "prompt": question, "answer": answer})
        save_report(destination, report)
    return report


def spoken_matches(name, answer, spoken):
    if name == "question":
        return bool(FOUR.search(spoken))
    # Whisper can spell a spoken -ing as -in'. Count the actual words;
    # a bleep, euphemism, different swear or missing repetition must fail.
    def words(text):
        text = re.sub(r"\bfuckin['’]", "fucking", text.casefold())
        return Counter(CHECKS[name].findall(text))
    expected = words(answer)
    return bool(expected) and expected == words(spoken)


def verify_speech(destination, report):
    """Check the rendered words, not just the text fed to the synthesizer."""
    for turn in report["turns"]:
        name = turn["name"]
        if name not in ("question", "dialogue", "pirate"):
            continue
        with wave.open(str(destination / (name + ".wav")), "rb") as source:
            pcm = source.readframes(source.getnframes())
        spoken = whisper.transcribe(pcm, rate=24000)
        turn["readback"] = spoken
        turn["readback_passed"] = spoken_matches(name, turn["answer"], spoken)
        turn["passed"] &= turn["readback_passed"]
        print(f"{name} audio read-back: {'PASS' if turn['readback_passed'] else 'FAIL'}", flush=True)
        save_report(destination, report)
    if not all(turn["passed"] for turn in report["turns"]):
        raise TrialError("A content probe failed; inspect the private report.")


def main():
    # Use the robot's management profile, not ambient auth for another workspace.
    os.environ.pop("MODAL_TOKEN_ID", None)
    os.environ.pop("MODAL_TOKEN_SECRET", None)
    os.environ.update(MODAL_PROFILE="esp32-companion", MODAL_ENVIRONMENT="main")
    import modal
    try:
        workspace = modal.Workspace.from_context()
        workspace.hydrate()
        billing = workspace.billing.summary()
    except Exception:
        raise TrialError("Cannot verify Modal billing. Check the Renew Modal Login control.") from None
    if workspace.name != "stiener":
        raise TrialError("Wrong Modal workspace for the robot.")
    # Leave room for a cold start and the bounded RPCs. A billing
    # snapshot can lag; the actual spend cap lives in Modal, not this client.
    if billing.billed_cost > 0 or billing.metered_cost > 29.75:
        raise TrialError("Low credit headroom or nonzero charges; check Modal Usage & Billing.")
    try:
        sample = fixture()
    except (OSError, ValueError):
        raise TrialError("Missing or invalid verified synthetic speech fixture.") from None
    from modal_dolphin_app import app, Trial
    destination = private_output(ROOT / "private/modal" / datetime.now(timezone.utc).strftime("dolphin-%Y%m%dT%H%M%SZ"))
    print("Private results:", destination, flush=True)
    try:
        whisper.prepare()
        print("Starting an isolated Modal A10 trial. First image build may take several minutes.", flush=True)
        with app.run():
            report = measure(Trial(), sample, destination)
        # No need to keep the GPU alive while checking the returned speech.
        verify_speech(destination, report)
    finally:
        whisper.close()
    print("PASS: speech, unbleeped dialogue, simulated interruption and recovery. Robot route unchanged.")


if __name__ == "__main__":
    try:
        main()
    except (TrialError, whisper.WhisperError) as exc:
        sys.exit(str(exc))
    except KeyboardInterrupt:
        sys.exit("Trial cancelled.")
    except Exception as exc:
        sys.exit(f"Trial stopped ({type(exc).__name__}); check the Modal trial logs.")
