"""Inspect or render private XTTS with optional pinned upstream voice effects.

Character text, references and output stay local. Reports identify the selected
processing mode; previews never change the running robot.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import random
import re
import sys
import time
import wave

WORKSPACE = Path(__file__).resolve().parents[1]
MODEL_REPOSITORY = "coqui/XTTS-v2"
MODEL_REVISION = "6c2b0d75eae4b7047358e3b6bd9325f857d43f77"
MODEL_FILES = ("config.json", "model.pth", "vocab.json", "speakers_xtts.pth")
# Known bytes from the pinned upstream revision, not a mutable local manifest.
MODEL_SHA256 = {
    "config.json": "ef262b1454dd2a77e1461b0b2cd53e19b8a7624cc131b837d36df67356bc75e8",
    "model.pth": "c7ea20001c6a0a841c77e252d8409f6a74fb423e79b3206a0771ba5989776187",
    "vocab.json": "928260878a59da8a72a2a5b7687fea29d5106137669d90945430fe17e415304a",
    "speakers_xtts.pth": "f0f6137c19a4eab0cbbe4c99b5babacf68b1746e50da90807708c10e645b943b",
}


def validate_model(directory: Path) -> dict[str, str]:
    """Verify the pinned checkpoint before any model deserialization."""
    missing = [name for name in MODEL_FILES if not (directory / name).is_file()]
    if missing:
        raise ValueError("Missing XTTS model files; run --download-model first: " + ", ".join(missing))
    hashes = {}
    for name in MODEL_FILES:
        digest = hashlib.sha256()
        with (directory / name).open("rb") as model_file:
            for chunk in iter(lambda: model_file.read(1024 * 1024), b""):
                digest.update(chunk)
        hashes[name] = digest.hexdigest()
        if hashes[name] != MODEL_SHA256[name]:
            raise ValueError(f"Pinned XTTS model hash mismatch: {name}")
    return hashes


def split_text(text: str, limit: int = 220) -> list[str]:
    """Bound every XTTS call, keeping words and punctuation in their order."""
    if not 40 <= limit <= 220:
        raise ValueError("XTTS chunk limit must be between 40 and 220 characters")
    text = " ".join(text.split())
    if not text or len(text) > 4000:
        raise ValueError("Preview text must contain 1 to 4000 characters")
    if any(len(word) > limit for word in text.split()):
        raise ValueError("A word exceeds the XTTS chunk limit")
    chunks = []
    while len(text) > limit:
        candidate = text[:limit + 1]
        ends = [m.end() for m in re.finditer(r"[.!?;:]\s+", candidate)]
        cut = ends[-1] if ends and ends[-1] >= limit // 3 else candidate.rfind(" ")
        chunks.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        chunks.append(text)
    return chunks


def load_profile(path: Path, workspace: Path = WORKSPACE) -> tuple[dict, list[Path]]:
    profile = json.loads(path.read_text(encoding="utf-8-sig"))
    if profile.get("schema_version") != 1 or profile.get("synthesis", {}).get("engine") != "xtts_v2":
        raise ValueError("Expected a schema-version 1 XTTS voice profile")
    refs = profile["reference_audio"]
    if refs.get("path_base") != "workspace_root":
        raise ValueError("Reference paths must be relative to the workspace")
    root = workspace.resolve()
    directory = (root / refs["directory"]).resolve()
    if not directory.is_relative_to(root):
        raise ValueError("Reference directory must stay inside the workspace")
    records = refs.get("files", [])
    if not 1 <= len(records) <= 12:
        raise ValueError("Supply 1 to 12 explicitly identified reference WAVs")
    paths = []
    for record in records:
        name = record["name"]
        if Path(name).name != name or not name.lower().endswith(".wav"):
            raise ValueError("Reference filenames must be plain WAV filenames")
        ref = (directory / name).resolve()
        if not ref.is_relative_to(directory):
            raise ValueError("Reference file must stay inside its directory")
        if hashlib.sha256(ref.read_bytes()).hexdigest() != record["sha256"]:
            raise ValueError(f"Reference hash mismatch: {name}")
        with wave.open(str(ref), "rb") as audio:
            measured = (audio.getframerate(), audio.getnchannels(), audio.getsampwidth(), audio.getnframes())
            expected = (record["sample_rate"], record["channels"], record["sample_width_bytes"], record["frames"])
            if measured != expected or measured[:3] != (24000, 1, 2) or not 0 < measured[3] <= 24000 * 30:
                raise ValueError(f"Reference must match its manifest and be short mono PCM16/24kHz: {name}")
        paths.append(ref)
    if len(set(paths)) != len(paths):
        raise ValueError("Reference filenames must not repeat")
    return profile, paths


def download_model(directory: Path) -> None:
    from huggingface_hub import snapshot_download

    snapshot_download(
        repo_id=MODEL_REPOSITORY, revision=MODEL_REVISION, local_dir=str(directory),
        allow_patterns=[*MODEL_FILES, "LICENSE.txt", "README.md"],
    )
    hashes = validate_model(directory)
    (directory / "source.json").write_text(json.dumps({
        "repository": MODEL_REPOSITORY, "revision": MODEL_REVISION,
        "files": hashes,
    }, indent=2) + "\n", encoding="utf-8")


def render(profile: dict, references: list[Path], text: str, model_dir: Path, output: Path,
           effects_mode: str | None = None) -> dict:
    model_hashes = validate_model(model_dir)
    from voice_effects import VoiceEffects
    effects_mode = effects_mode or profile.get("runtime_effects", "raw")
    effects = VoiceEffects(profile, mode=effects_mode).new_reply()
    import numpy as np
    import torch
    from TTS.config.shared_configs import BaseDatasetConfig
    from TTS.tts.configs.xtts_config import XttsConfig
    from TTS.tts.models.xtts import Xtts, XttsArgs, XttsAudioConfig

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is unavailable; refusing to silently switch this preview to CPU")
    settings = profile["synthesis"]
    # This preview uses whole-line inference. The source's later whole-line cap
    # is distinct from its custom live-stream chunk limit.
    limit = min(220, int(settings.get("whole_line_story_followup_max_chars", 90)))
    chunks = split_text(text, limit)
    temperature = float(settings["temperature"])
    speed = float(settings["effective_default_speed"])
    seed = int(settings["seed"])
    if not 0 < temperature <= 1 or not 0.5 <= speed <= 1.5 or not 0 < seed < 2**32:
        raise ValueError("Invalid voice sampling settings")
    config = XttsConfig()
    config.load_json(str(model_dir / "config.json"))
    if config.audio.output_sample_rate != 24000:
        raise ValueError("Expected the 24 kHz XTTS checkpoint")
    start = time.perf_counter()
    print(f"Loading XTTS on the GPU; effects mode={effects_mode}.", flush=True)
    model = Xtts.init_from_config(config)
    # These are the explicit configuration types in the official XTTS checkpoint.
    # Do not accept arbitrary classes or load private upstream pickle caches.
    with torch.serialization.safe_globals([XttsConfig, XttsAudioConfig, XttsArgs, BaseDatasetConfig]):
        model.load_checkpoint(config, checkpoint_dir=str(model_dir), eval=True, use_deepspeed=False)
    model.cuda()
    with torch.no_grad():
        conditioning, speaker = model.get_conditioning_latents(audio_path=[str(ref) for ref in references])
        loaded = time.perf_counter()
        pieces, timings = [], []
        for index, chunk in enumerate(chunks):
            random.seed(seed)
            np.random.seed(seed)
            torch.manual_seed(seed)
            chunk_start = time.perf_counter()
            result = model.inference(
                chunk, settings.get("language", "en"), conditioning, speaker,
                temperature=temperature, speed=speed, enable_text_splitting=False,
            )
            pcm = np.asarray(result["wav"], dtype=np.float32).reshape(-1)
            if not len(pcm) or not np.isfinite(pcm).all():
                raise RuntimeError("XTTS returned invalid audio")
            pcm, effect_metrics = effects.process(pcm, sample_rate=24000)
            if index:
                pieces.append(np.zeros(round(24000 * settings.get("inter_chunk_gap_ms", 120) / 1000), dtype=np.float32))
            pieces.append(pcm)
            timings.append({"characters": len(chunk), "seconds": round(time.perf_counter() - chunk_start, 3), "audio_seconds": round(len(pcm) / 24000, 3), "effects": effect_metrics})
            print(f"Generated chunk {index + 1}/{len(chunks)}.", flush=True)
    samples = np.concatenate(pieces)
    peak = float(np.max(np.abs(samples)))
    gain = min(1.0, 0.95 / peak) if peak else 1.0
    pcm16 = np.rint(np.clip(samples * gain, -1, 1) * 32767).astype("<i2")
    output.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(pcm16.tobytes())
    report = {
        "pipeline": {"raw": "raw_xtts_clone", "guard": "xtts_pitch_guard", "guard_dsp": "xtts_pitch_guard_demon_dsp",
                     "demon_tone": "xtts_demon_tone"}[effects_mode],
        "original_dsp_applied": effects_mode == "guard_dsp",
        "original_pitch_guard_applied": effects_mode in {"guard", "guard_dsp"},
        "streaming_demon_tone_applied": effects_mode == "demon_tone",
        "model_repository": MODEL_REPOSITORY, "model_revision": MODEL_REVISION,
        "model_file_sha256": model_hashes,
        "profile_id": profile.get("id"), "reference_sha256": [item["sha256"] for item in profile["reference_audio"]["files"]],
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "temperature": temperature, "speed": speed, "seed": seed, "chunk_limit": limit,
        "sample_rate": 24000, "channels": 1, "sample_bits": 16,
        "audio_seconds": round(len(pcm16) / 24000, 3), "peak_before_gain": peak, "output_gain": gain,
        "load_and_condition_seconds": round(loaded - start, 3), "chunks": timings,
        "total_seconds": round(time.perf_counter() - start, 3),
        "versions": {name: importlib.metadata.version(name) for name in ("coqui-tts", "transformers", "torch", "torchaudio")},
        "gpu": torch.cuda.get_device_name(0), "wav_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "limitation": "Reference-conditioned XTTS with the reported optional effects. Fixed seed does not promise identical output across software or GPUs; exact historical voice equivalence is not established.",
    }
    output.with_suffix(".json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--model-dir", type=Path, default=Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ESP32_Companion/voice-preview/models/XTTS-v2")
    parser.add_argument("--download-model", action="store_true", help="Download the pinned public XTTS weights and license to the local cache")
    parser.add_argument("--text-file", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--effects", choices=["raw", "guard", "guard_dsp", "demon_tone"], help="Override the profile's runtime_effects mode")
    parser.add_argument("--play", action="store_true", help="Play the resulting WAV on this Windows PC")
    parser.add_argument("--inspect", action="store_true", help="Validate references without loading or downloading any model")
    args = parser.parse_args()
    try:
        profile, references = load_profile(args.profile)
        if args.inspect:
            print(json.dumps({"profile": profile.get("id"), "references_verified": len(references), "original_effects_source_available": True}))
            return 0
        if args.download_model:
            download_model(args.model_dir)
        if args.text_file is None and args.output is None and args.download_model:
            return 0
        if args.text_file is None or args.output is None:
            raise ValueError("Rendering requires --text-file and --output")
        if args.output.exists() or args.output.with_suffix(".json").exists():
            raise ValueError("Choose a new output filename; existing previews are preserved")
        report = render(profile, references, args.text_file.read_text(encoding="utf-8-sig").strip(), args.model_dir, args.output, args.effects)
        print(json.dumps({"output": str(args.output.resolve()), "audio_seconds": report["audio_seconds"], "pipeline": report["pipeline"]}))
        if args.play:
            import winsound
            winsound.PlaySound(str(args.output.resolve()), winsound.SND_FILENAME)
        return 0
    except (ValueError, RuntimeError, OSError, ImportError, KeyError) as exc:
        print(f"Voice preview failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
