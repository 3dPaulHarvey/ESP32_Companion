"""Small, private PCM cache for approved character acknowledgements.

Never cache arbitrary conversations. A voice fingerprint prevents clips from a
different checkpoint/reference/profile from being reused after a voice change.
"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import re
import wave

from preview_character_voice import MODEL_SHA256, load_profile

PHRASES = ("Hmm.", "Very well.", "One moment.")
SAMPLE_RATE = 24000
MAX_CLIP_BYTES = SAMPLE_RATE * 2 * 3 // 2
MAX_CACHE_BYTES = MAX_CLIP_BYTES * len(PHRASES)
MAX_MANIFEST_BYTES = 4096
MAX_WAV_BYTES = MAX_CLIP_BYTES + 128


def fingerprint(profile_path: Path) -> str:
    profile, references = load_profile(profile_path)
    # Runtime transport/effect experiments do not change these RAW clips.
    # Startup validates the on-disk checkpoint against these pinned hashes.
    identity = {"model": MODEL_SHA256, "synthesis": profile["synthesis"],
                "references": [hashlib.sha256(path.read_bytes()).hexdigest() for path in references],
                "format": "raw-xtts-pcm16-mono-24000-v1"}
    return hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def key(text: str) -> str:
    return " ".join(text.split()).casefold()


class PhraseCache:
    def __init__(self, clips: dict[str, bytes] | None = None):
        clips = {} if clips is None else clips
        if not isinstance(clips, dict) or set(clips) - set(PHRASES):
            raise ValueError("invalid_phrase_cache")
        if any(not isinstance(pcm, bytes) or not pcm or len(pcm) % 2 or len(pcm) > MAX_CLIP_BYTES for pcm in clips.values()):
            raise ValueError("invalid_phrase_cache")
        if sum(map(len, clips.values())) > MAX_CACHE_BYTES:
            raise ValueError("invalid_phrase_cache")
        self.clips = {key(text): pcm for text, pcm in clips.items()}

    def lookup(self, text: str) -> bytes | None:
        if not isinstance(text, str):
            return None
        return self.clips.get(key(text))

    def acknowledgement(self) -> bytes | None:
        # Choose the shortest clip to minimize any overlap with a ready answer.
        return min(self.clips.values(), key=len, default=None)


def _read_bounded(directory: Path, name: str, limit: int) -> bytes:
    path = directory / name
    if path.resolve().parent != directory.resolve():
        raise ValueError("invalid_phrase_cache")
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError("invalid_phrase_cache")
    return data


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("invalid_phrase_cache")
        result[name] = value
    return result


def load_cache(directory: Path, profile_path: Path) -> PhraseCache:
    try:
        manifest = json.loads(_read_bounded(directory, "manifest.json", MAX_MANIFEST_BYTES), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid_phrase_cache") from exc
    if (not isinstance(manifest, dict) or set(manifest) != {"schema_version", "voice_fingerprint", "phrases"}
            or type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1):
        raise ValueError("invalid_phrase_cache")
    if manifest["voice_fingerprint"] != fingerprint(profile_path):
        raise ValueError("phrase_cache_voice_mismatch")
    items = manifest["phrases"]
    if not isinstance(items, list) or len(items) > len(PHRASES):
        raise ValueError("invalid_phrase_cache")
    clips = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != {"text", "file", "sha256"}:
            raise ValueError("invalid_phrase_cache")
        text, name = item["text"], item["file"]
        if (not isinstance(text, str) or text not in PHRASES or text in clips or not isinstance(name, str)
                or name != f"phrase_{PHRASES.index(text)}.wav" or not isinstance(item["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])):
            raise ValueError("invalid_phrase_cache")
        data = _read_bounded(directory, name, MAX_WAV_BYTES)
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ValueError("phrase_cache_hash_mismatch")
        try:
            with wave.open(io.BytesIO(data), "rb") as wav:
                frames = wav.getnframes()
                if ((wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (1, 2, SAMPLE_RATE, "NONE")
                        or not 0 < frames <= MAX_CLIP_BYTES // 2):
                    raise ValueError("invalid_phrase_cache")
                # One extra requested frame also catches a trailing partial
                # PCM16 sample, which wave otherwise rounds out of nframes.
                pcm = wav.readframes(frames + 1)
                if len(pcm) != frames * 2:
                    raise ValueError("invalid_phrase_cache")
        except (wave.Error, EOFError) as exc:
            raise ValueError("invalid_phrase_cache") from exc
        clips[text] = pcm
    return PhraseCache(clips)


def write_cache(directory: Path, profile_path: Path, clips: dict[str, bytes]):
    PhraseCache(clips)  # Validate before creating any output.
    identity = fingerprint(profile_path)
    directory.mkdir(parents=True, exist_ok=False)
    items = []
    for text, pcm in clips.items():
        path = directory / f"phrase_{PHRASES.index(text)}.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)
            wav.writeframes(pcm)
        items.append({"text": text, "file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    (directory / "manifest.json").write_text(json.dumps({"schema_version": 1, "voice_fingerprint": identity,
                                                       "phrases": items}, indent=2) + "\n", encoding="utf-8")
