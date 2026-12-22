"""Isolated, local XTTS first-audio benchmark; never contacts a robot/provider.

Use the voice-preview environment after releasing the live GPU worker. Fixed
public fixtures are generated with identical seeds. Model loading, warmup,
offline pitch analysis and optional phrase-cache generation are reported apart
from synthesis timing. Outputs must be new, private directories.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import random
import statistics
import sys
import time
import wave

from preview_character_voice import MODEL_REVISION, WORKSPACE, load_profile, validate_model

RATE = 24000
MAX_SAMPLES = RATE * 20
FIXTURES = {
    "short": "I am listening. Ask your question.",
    "character": "Your question has awakened a magnificent intelligence inside this tiny machine, and I am listening.",
}
MODES = {
    "full_90": (None, None),
    "full_first50": (50, None),
    **{f"stream{tokens}_{name}": (first, tokens)
       for tokens in (10, 20, 40) for name, first in (("90", None), ("first50", 50))},
}


def private_output(path: Path, *, create: bool = True) -> Path:
    resolved = path.resolve()
    roots = [(WORKSPACE / "private").resolve()]
    if os.environ.get("LOCALAPPDATA"):
        roots.append((Path(os.environ["LOCALAPPDATA"]) / "ESP32_Companion").resolve())
    if not any(resolved != root and resolved.is_relative_to(root) for root in roots):
        raise ValueError("output_must_be_private")
    if resolved.exists():
        raise ValueError("output_already_exists")
    if create:
        resolved.mkdir(parents=True, exist_ok=False)
    return resolved


def text_chunks(text: str, first_limit: int | None) -> list[str]:
    # Exercise the same sentence/word boundaries as production, including its
    # shorter complete first-sentence option. No duplicate experimental splitter.
    from voice_bridge import TextChunker
    chunker = TextChunker(limit=90, first_limit=first_limit)
    return chunker.feed(text, final=True)


def projection(events: list[tuple[float, int]], prebuffer: float = .12) -> dict:
    """Ideal local playback from model arrivals; excludes network and hardware."""
    buffered = 0.0
    started = end = None
    underrun = 0.0
    for index, (arrival, count) in enumerate(events):
        duration = count / RATE
        if started is None:
            buffered += duration
            if buffered >= prebuffer or index == len(events) - 1:
                started, end = arrival, arrival + buffered
        else:
            if arrival > end:
                underrun += arrival - end
                end = arrival
            end += duration
    return {"projected_playback_ready_seconds": started,
            "projected_underrun_seconds": underrun}


def summarize(rows: list[dict]) -> dict:
    result = {}
    fields = ("first_pcm_seconds", "generation_seconds", "audio_seconds", "real_time_factor",
              "max_pcm_gap_seconds", "projected_playback_ready_seconds", "projected_underrun_seconds",
              "peak_gpu_allocated_mib", "guard_added_first_pcm_seconds", "guard_added_total_seconds",
              "guard_estimated_first_pcm_seconds", "guard_estimated_generation_seconds")
    for mode in dict.fromkeys(row["mode"] for row in rows):
        result[mode] = {}
        for fixture in dict.fromkeys(row["fixture"] for row in rows if row["mode"] == mode):
            selected = [row for row in rows if row["mode"] == mode and row["fixture"] == fixture]
            values = {"runs": len(selected)}
            for field in fields:
                samples = [row[field] for row in selected if row.get(field) is not None]
                if samples:
                    values[field] = {"median": round(statistics.median(samples), 6),
                                     "min": round(min(samples), 6), "max": round(max(samples), 6)}
            result[mode][fixture] = values
    return result


def check_audio(np, samples):
    values = np.asarray(samples, dtype=np.float32)
    if values.ndim != 1 or not 0 < values.size <= MAX_SAMPLES or not np.isfinite(values).all():
        raise RuntimeError("invalid_model_audio")
    return values


def pcm16(np, samples, *, streaming: bool = False):
    values = check_audio(np, samples)
    # Use the exact production block-independent limiter. Raw float statistics
    # below retain visibility of any overrange generation.
    if streaming:
        from voice_synthesis import streaming_pcm
        return np.frombuffer(streaming_pcm(values), dtype="<i2"), 1.0
    else:
        peak = float(np.max(np.abs(values)))
        gain = min(1.0, .95 / peak) if peak else 1.0
        output = np.clip(values * gain, -1, 1)
    return np.rint(output * 32767).astype("<i2"), gain


def audio_metrics(np, samples, encoded):
    values = check_audio(np, samples)
    return {"float_peak": float(np.max(np.abs(values))),
            "float_rms": float(np.sqrt(np.mean(values.astype(np.float64) ** 2))),
            "overrange_float_samples": int(np.count_nonzero(np.abs(values) > 1)),
            "pcm_peak": int(np.max(np.abs(encoded.astype(np.int32)))),
            "clipped_pcm_samples": int(np.count_nonzero(np.abs(encoded.astype(np.int32)) >= 32767))}


def write_wav(path: Path, encoded):
    with path.open("xb") as target:
        with wave.open(target, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(RATE)
            wav.writeframes(encoded.tobytes())


def seed_all(torch, np, seed):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)


def generate(model, torch, np, settings, conditioning, speaker, chunks, tokens, deadline):
    """Measure host-visible PCM arrivals, synchronizing CUDA at each boundary."""
    torch.cuda.synchronize()
    torch.cuda.reset_peak_memory_stats()
    started = time.perf_counter()
    events, emitted, raw_chunks, chunk_metrics = [], [], [], []
    for index, text in enumerate(chunks):
        if time.perf_counter() >= deadline:
            raise TimeoutError("benchmark_deadline")
        seed_all(torch, np, settings["seed"])
        chunk_started = time.perf_counter()
        common = dict(temperature=settings["temperature"], speed=settings["speed"], enable_text_splitting=False)
        raw, blocks = [], 0
        with torch.no_grad():
            if tokens is None:
                generated = model.inference(text, settings["language"], conditioning, speaker, **common)["wav"]
                values = check_audio(np, generated)
                encoded, gain = pcm16(np, values)
                torch.cuda.synchronize()
                raw.append(values)
                if index:
                    gap = np.zeros(RATE * 120 // 1000, dtype="<i2")
                    emitted.append(gap)
                    events.append((time.perf_counter() - started, len(gap)))
                emitted.append(encoded)
                events.append((time.perf_counter() - started, len(encoded)))
                blocks = 1
            else:
                iterator = model.inference_stream(text, settings["language"], conditioning, speaker,
                                                   stream_chunk_size=tokens, **common)
                try:
                    for generated in iterator:
                        if time.perf_counter() >= deadline:
                            raise TimeoutError("benchmark_deadline")
                        values = generated.detach().cpu().float().numpy().reshape(-1)
                        torch.cuda.synchronize()
                        if not len(values):
                            continue
                        values = check_audio(np, values)
                        if sum(len(block) for block in raw) + len(values) > MAX_SAMPLES:
                            raise RuntimeError("model_audio_limit")
                        encoded, gain = pcm16(np, values, streaming=True)
                        raw.append(values.copy())
                        if index and not blocks:
                            gap = np.zeros(RATE * 120 // 1000, dtype="<i2")
                            emitted.append(gap)
                            events.append((time.perf_counter() - started, len(gap)))
                        emitted.append(encoded)
                        events.append((time.perf_counter() - started, len(encoded)))
                        blocks += 1
                finally:
                    iterator.close()
        if not raw:
            raise RuntimeError("empty_model_audio")
        values = np.concatenate(raw)
        raw_chunks.append(values)
        chunk_metrics.append({"characters": len(text), "seconds": time.perf_counter() - chunk_started,
                              "audio_seconds": len(values) / RATE, "blocks": blocks})
    torch.cuda.synchronize()
    elapsed = time.perf_counter() - started
    encoded = np.concatenate(emitted)
    if len(encoded) > MAX_SAMPLES:
        raise RuntimeError("reply_audio_limit")
    raw_all = np.concatenate(raw_chunks)
    duration = len(encoded) / RATE
    deltas = [events[index][0] - events[index - 1][0] for index in range(1, len(events))]
    metrics = {"first_pcm_seconds": events[0][0], "generation_seconds": elapsed,
               "audio_seconds": duration, "real_time_factor": elapsed / duration,
               "max_pcm_gap_seconds": max(deltas, default=0),
               "peak_gpu_allocated_mib": torch.cuda.max_memory_allocated() / 1048576,
               "peak_gpu_reserved_mib": torch.cuda.max_memory_reserved() / 1048576,
               "chunks": chunk_metrics, "pcm_blocks": len(events),
               **projection(events), **audio_metrics(np, raw_all, encoded)}
    return metrics, raw_chunks, encoded


def compare_guard(np, effects, chunks):
    # Offline paired analysis: never regenerate speech to compare raw/guard.
    reply = effects.new_reply()
    outputs, metrics, elapsed = [], [], []
    for index, samples in enumerate(chunks):
        started = time.perf_counter()
        guarded, detail = reply.process(samples, sample_rate=RATE)
        encoded, _ = pcm16(np, guarded)
        elapsed.append(time.perf_counter() - started)
        if index:
            outputs.append(np.zeros(RATE * 120 // 1000, dtype="<i2"))
        outputs.append(encoded)
        metrics.append(detail)
    result = {"guard_analysis": metrics, "guard_acted": any(row["guard_acted"] for row in metrics),
              "guard_added_first_pcm_seconds": elapsed[0], "guard_added_total_seconds": sum(elapsed)}
    return result, np.concatenate(outputs)


def trim_phrase(np, samples, max_seconds=1.5):
    values = check_audio(np, samples).copy()
    peak = float(np.max(np.abs(values)))
    if peak < .002:
        raise ValueError("phrase_silent")
    active = np.flatnonzero(np.abs(values) >= max(.002, peak * .01))
    padding = round(RATE * .03)
    values = values[max(0, int(active[0]) - padding):min(len(values), int(active[-1]) + padding + 1)]
    if len(values) > round(RATE * max_seconds):
        raise ValueError("phrase_too_long")
    fade = min(round(RATE * .01), len(values) // 2)
    values[:fade] *= np.linspace(0, 1, fade, dtype=np.float32)
    values[-fade:] *= np.linspace(1, 0, fade, dtype=np.float32)
    return pcm16(np, values)[0]


def save_report(output, report):
    report["summary"] = summarize(report["runs"])
    temporary = output / "report.tmp"
    serialized = json.dumps(report, indent=2, allow_nan=False) + "\n"
    # Windows sync/indexing tools can briefly hold either file. Keep the last
    # complete report intact while retrying the atomic replacement.
    deadline = time.monotonic() + 2
    while True:
        try:
            temporary.write_text(serialized, encoding="utf-8")
            temporary.replace(output / "report.json")
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--model-dir", type=Path, default=Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ESP32_Companion/voice-preview/models/XTTS-v2")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--cache-output", type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--modes", nargs="+", choices=list(MODES), default=list(MODES))
    parser.add_argument("--fixtures", nargs="+", choices=list(FIXTURES), default=list(FIXTURES))
    parser.add_argument("--max-run-seconds", type=int, default=600,
                        help="Measured-phase deadline, checked between calls/yields; external process timeout handles a hung native call")
    parser.add_argument("--deepspeed", action="store_true")
    args = parser.parse_args()
    output = report = None
    try:
        if not 3 <= args.repeats <= 10 or not 60 <= args.max_run_seconds <= 1800:
            raise ValueError("invalid_benchmark_bounds")
        output = private_output(args.output)
        if args.cache_output:
            private_output(args.cache_output, create=False)
        report = {"schema_version": 1, "created_utc": datetime.now(timezone.utc).isoformat(),
                  "status": "loading", "microphone_opened": False, "network_used": False,
                  "model_revision": MODEL_REVISION, "deepspeed_requested": args.deepspeed,
                  "sample_rate": RATE, "fixtures": {name: {"text": FIXTURES[name], "sha256": hashlib.sha256(FIXTURES[name].encode()).hexdigest()} for name in args.fixtures},
                  "repeats": args.repeats, "warmups": [], "runs": [],
                  "limitations": ["Public fixed text is already available; text-generation/network delay is excluded.",
                                  "Guard costs are paired offline measurements; guarded latency estimates add those costs to raw generation.",
                                  "Streaming guard analysis is offline quality diagnosis, not an implemented guarded stream.",
                                  "Playback projection excludes network and hardware scheduling; listening comparison remains necessary.",
                                  "Fixed seeds do not guarantee identical output across runtimes or GPU types."]}
        save_report(output, report)
        cold_started = time.perf_counter()
        profile, references = load_profile(args.profile)
        print("Benchmark: validating local checkpoint.", flush=True)
        verify_started = time.perf_counter()
        validate_model(args.model_dir)
        verify_seconds = time.perf_counter() - verify_started
        print("Benchmark: importing runtime.", flush=True)
        import numpy as np
        import torch
        from TTS.config.shared_configs import BaseDatasetConfig
        from TTS.tts.configs.xtts_config import XttsConfig
        from TTS.tts.models.xtts import Xtts, XttsArgs, XttsAudioConfig
        from voice_effects import VoiceEffects
        if not torch.cuda.is_available():
            raise RuntimeError("cuda_required")
        guard_effects = VoiceEffects(profile, mode="guard")
        supplied = profile["synthesis"]
        settings = {"temperature": float(supplied["temperature"]), "speed": float(supplied["effective_default_speed"]),
                    "seed": int(supplied["seed"]), "language": supplied.get("language", "en")}
        if not 0 < settings["temperature"] <= 1 or not .5 <= settings["speed"] <= 1.5 or not 0 < settings["seed"] < 2**32:
            raise ValueError("invalid_voice_settings")
        config = XttsConfig()
        config.load_json(str(args.model_dir / "config.json"))
        if config.audio.output_sample_rate != RATE:
            raise ValueError("invalid_sample_rate")
        print("Benchmark: loading one model.", flush=True)
        load_started = time.perf_counter()
        model = Xtts.init_from_config(config)
        with torch.serialization.safe_globals([XttsConfig, XttsAudioConfig, XttsArgs, BaseDatasetConfig]):
            model.load_checkpoint(config, checkpoint_dir=str(args.model_dir), eval=True, use_deepspeed=args.deepspeed)
        model.cuda()
        with torch.no_grad():
            conditioning, speaker = model.get_conditioning_latents(audio_path=[str(ref) for ref in references])
        torch.cuda.synchronize()
        report.update(status="running", gpu=torch.cuda.get_device_name(0), settings=settings,
                      versions={name: importlib.metadata.version(name) for name in ("torch", "torchaudio", "coqui-tts", "transformers")},
                      cold_seconds=time.perf_counter() - cold_started, checkpoint_verification_seconds=verify_seconds,
                      load_and_condition_seconds=time.perf_counter() - load_started)
        if args.deepspeed:
            report["versions"]["deepspeed"] = importlib.metadata.version("deepspeed")
        save_report(output, report)
        deadline = time.perf_counter() + args.max_run_seconds
        modes = list(dict.fromkeys(args.modes))
        for mode in modes:
            first, tokens = MODES[mode]
            metrics, raw, encoded = generate(model, torch, np, settings, conditioning, speaker,
                                            text_chunks(FIXTURES["character"], first), tokens, deadline)
            compare_guard(np, guard_effects, raw)
            report["warmups"].append({"mode": mode, "generation_seconds": metrics["generation_seconds"]})
            print(f"Benchmark: warmup {mode} complete.", flush=True)
            save_report(output, report)
        for repeat in range(args.repeats):
            # Rotate order so a single method does not always run first/last.
            ordered = modes[repeat % len(modes):] + modes[:repeat % len(modes)]
            for mode in ordered:
                first, tokens = MODES[mode]
                for fixture in dict.fromkeys(args.fixtures):
                    metrics, raw, encoded = generate(model, torch, np, settings, conditioning, speaker,
                                                    text_chunks(FIXTURES[fixture], first), tokens, deadline)
                    guard, guarded = compare_guard(np, guard_effects, raw)
                    row = {"mode": mode, "fixture": fixture, "repeat": repeat + 1, **metrics, **guard}
                    if tokens is None:
                        row["guard_estimated_first_pcm_seconds"] = metrics["first_pcm_seconds"] + guard["guard_added_first_pcm_seconds"]
                        row["guard_estimated_generation_seconds"] = metrics["generation_seconds"] + guard["guard_added_total_seconds"]
                    if repeat == 0:
                        raw_name, guard_name = f"{mode}-{fixture}-raw.wav", f"{mode}-{fixture}-guard.wav"
                        write_wav(output / raw_name, encoded)
                        write_wav(output / guard_name, guarded)
                        row["examples"] = {"raw": raw_name, "guard_offline": guard_name}
                    report["runs"].append(row)
                    save_report(output, report)
                    print(f"Benchmark: {mode} {fixture} repeat={repeat + 1} first_pcm={row['first_pcm_seconds']:.3f}s total={row['generation_seconds']:.3f}s audio={row['audio_seconds']:.3f}s", flush=True)
        if args.cache_output:
            from voice_phrase_cache import write_cache
            cached, excluded = {}, []
            for phrase in ("Hmm.", "Very well.", "One moment."):
                _, chunks, _ = generate(model, torch, np, settings, conditioning, speaker, [phrase], None, deadline)
                try:
                    encoded = trim_phrase(np, chunks[0])
                except ValueError as exc:
                    excluded.append({"text": phrase, "reason": str(exc)})
                    continue
                cached[phrase] = encoded.tobytes()
            if cached:
                write_cache(args.cache_output, args.profile, cached)
            report["cache"] = {"phrases": [{"text": text, "seconds": len(pcm) / (RATE * 2)} for text, pcm in cached.items()],
                               "excluded": excluded, "written": bool(cached)}
        report["status"] = "complete"
        save_report(output, report)
        print(json.dumps({"status": "complete", "runs": len(report["runs"]), "output": str(output), "gpu": report["gpu"]}))
        return 0
    except Exception as exc:
        if report is not None:
            report.update(status="failed", error_type=type(exc).__name__)
            try:
                save_report(output, report)
            except Exception as report_error:
                print(f"Failure report could not be saved: {type(report_error).__name__}.", file=sys.stderr)
        print(f"Benchmark failed: {type(exc).__name__}; completed numeric results remain in report.json.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
