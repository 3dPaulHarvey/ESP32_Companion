"""Offline cache integrity checks: no model, provider, or GPU is opened."""
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave

import voice_phrase_cache as cache


def wav_bytes(pcm=b"\x01\x02" * 80, *, channels=1, width=2, rate=24000):
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return output.getvalue()


class PhraseCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.profile_path = self.root / "profile.json"
        self.reference = self.root / "reference.wav"
        self.reference.write_bytes(wav_bytes())
        self.profile = {"synthesis": {"engine": "xtts_v2", "temperature": .65, "seed": 17}, "runtime_effects": "raw"}
        self.profile_loader = patch.object(cache, "load_profile", return_value=(self.profile, [self.reference]))
        self.profile_loader.start()
        self.addCleanup(self.profile_loader.stop)
        self.sequence = 0

    def make_cache(self, clips=None):
        self.sequence += 1
        directory = self.root / f"cache-{self.sequence}"
        cache.write_cache(directory, self.profile_path, {"Hmm.": b"\x01\x02" * 80} if clips is None else clips)
        return directory

    def manifest(self, directory):
        return json.loads((directory / "manifest.json").read_text(encoding="utf-8"))

    def write_manifest(self, directory, manifest):
        (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def replace_wav(self, directory, data):
        (directory / "phrase_0.wav").write_bytes(data)
        manifest = self.manifest(directory)
        manifest["phrases"][0]["sha256"] = hashlib.sha256(data).hexdigest()
        self.write_manifest(directory, manifest)

    def test_roundtrip_only_approved_phrases_and_choose_shortest(self):
        clips = {"Hmm.": b"\x01\x02" * 90, "Very well.": b"\x03\x04" * 70,
                 "One moment.": b"\x05\x06" * (cache.MAX_CLIP_BYTES // 2)}
        loaded = cache.load_cache(self.make_cache(clips), self.profile_path)
        for text, pcm in clips.items():
            self.assertEqual(loaded.lookup(text), pcm)
        self.assertEqual(loaded.acknowledgement(), clips["Very well."])
        self.assertEqual(cache.PHRASES, ("Hmm.", "Very well.", "One moment."))
        self.assertEqual(cache.MAX_CLIP_BYTES / (cache.SAMPLE_RATE * 2), 1.5)

    def test_lookup_requires_entire_phrase_and_punctuation(self):
        pcm = b"\x01\x02" * 10
        loaded = cache.PhraseCache({"Very well.": pcm})
        for text in ("Very well.", "  VERY\twell.\n", "very well."):
            self.assertEqual(loaded.lookup(text), pcm)
        for text in ("Very well", "Very well!", "Very well. Now listen.", "I said Very well.", "well.", "", None, 7):
            self.assertIsNone(loaded.lookup(text))
        self.assertIsNone(cache.PhraseCache().acknowledgement())

    def test_invalid_phrase_or_pcm_is_rejected_before_output_creation(self):
        for invalid in ([], "bad", {"Conversation text.": b"\0\0"}, {"Hmm.": b""}, {"Hmm.": b"x"},
                        {"Hmm.": "xx"}, {"Hmm.": None}, {"Hmm.": bytearray(b"xx")},
                        {"Hmm.": b"\0\0" * (cache.MAX_CLIP_BYTES // 2 + 1)}):
            with self.subTest(kind=type(invalid).__name__), self.assertRaisesRegex(ValueError, "invalid_phrase_cache"):
                cache.write_cache(self.root / "invalid", self.profile_path, invalid)
            self.assertFalse((self.root / "invalid").exists())

    def test_fingerprint_changes_with_synthesis_checkpoint_and_reference(self):
        original = cache.fingerprint(self.profile_path)
        self.assertEqual(original, cache.fingerprint(self.profile_path))
        self.profile["runtime_effects"] = "guard_dsp"
        self.assertEqual(original, cache.fingerprint(self.profile_path))
        self.profile["synthesis"]["seed"] += 1
        self.assertNotEqual(original, cache.fingerprint(self.profile_path))
        self.profile["synthesis"]["seed"] -= 1
        with patch.object(cache, "MODEL_SHA256", {**cache.MODEL_SHA256, "model.pth": "0" * 64}):
            self.assertNotEqual(original, cache.fingerprint(self.profile_path))
        self.reference.write_bytes(wav_bytes(b"\x03\x04" * 80))
        self.assertNotEqual(original, cache.fingerprint(self.profile_path))

    def test_fingerprint_reference_order_is_part_of_voice_identity(self):
        second = self.root / "second.wav"
        second.write_bytes(wav_bytes(b"\x03\x04" * 80))
        with patch.object(cache, "load_profile", return_value=(self.profile, [self.reference, second])):
            first_order = cache.fingerprint(self.profile_path)
        with patch.object(cache, "load_profile", return_value=(self.profile, [second, self.reference])):
            self.assertNotEqual(first_order, cache.fingerprint(self.profile_path))

    def test_changed_checkpoint_reference_or_synthesis_rejects_old_cache(self):
        directory = self.make_cache()
        with patch.object(cache, "MODEL_SHA256", {"model.pth": "0" * 64}):
            with self.assertRaisesRegex(ValueError, "phrase_cache_voice_mismatch"):
                cache.load_cache(directory, self.profile_path)
        self.profile["synthesis"]["seed"] += 1
        with self.assertRaisesRegex(ValueError, "phrase_cache_voice_mismatch"):
            cache.load_cache(directory, self.profile_path)
        self.profile["synthesis"]["seed"] -= 1
        self.reference.write_bytes(wav_bytes(b"\x03\x04" * 80))
        with self.assertRaisesRegex(ValueError, "phrase_cache_voice_mismatch"):
            cache.load_cache(directory, self.profile_path)

    def test_malformed_schema_types_and_json_are_rejected(self):
        directory = self.make_cache()
        valid = self.manifest(directory)
        bad_manifests = [[], {}, {**valid, "extra": 1}, {**valid, "schema_version": True},
                         {**valid, "schema_version": "1"}, {**valid, "phrases": {}},
                         {**valid, "phrases": valid["phrases"] * 4}]
        for manifest in bad_manifests:
            self.write_manifest(directory, manifest)
            with self.subTest(manifest=manifest), self.assertRaisesRegex(ValueError, "invalid_phrase_cache"):
                cache.load_cache(directory, self.profile_path)
        for raw in (b"{broken", b"\xff", b"x" * (cache.MAX_MANIFEST_BYTES + 1),
                    json.dumps(valid).replace('"schema_version": 1', '"schema_version": 1, "schema_version": 1').encode()):
            (directory / "manifest.json").write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "invalid_phrase_cache"):
                cache.load_cache(directory, self.profile_path)

    def test_bad_manifest_entries_and_duplicates_are_rejected(self):
        directory = self.make_cache()
        valid = self.manifest(directory)
        item = valid["phrases"][0]
        for entries in ([None], [{}], [{**item, "extra": 1}], [item, item],
                        [{**item, "text": []}], [{**item, "text": "Private conversation"}],
                        [{**item, "sha256": 7}], [{**item, "sha256": "invalid"}]):
            self.write_manifest(directory, {**valid, "phrases": entries})
            with self.subTest(entries=entries), self.assertRaisesRegex(ValueError, "invalid_phrase_cache"):
                cache.load_cache(directory, self.profile_path)

    def test_path_traversal_and_mislabeled_phrase_file_are_rejected(self):
        directory = self.make_cache()
        valid = self.manifest(directory)
        for name in ("../outside.wav", "..\\outside.wav", "/outside.wav", "C:\\outside.wav",
                     "sub/phrase_0.wav", "phrase_0.wav:alternate", "phrase_1.wav", 0):
            manifest = deepcopy(valid)
            manifest["phrases"][0]["file"] = name
            self.write_manifest(directory, manifest)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "invalid_phrase_cache"):
                cache.load_cache(directory, self.profile_path)

    def test_file_hash_detects_corruption(self):
        directory = self.make_cache()
        wav = directory / "phrase_0.wav"
        data = bytearray(wav.read_bytes())
        data[-1] ^= 1
        wav.write_bytes(data)
        with self.assertRaisesRegex(ValueError, "phrase_cache_hash_mismatch"):
            cache.load_cache(directory, self.profile_path)

    def test_wrong_audio_format_or_corrupt_wav_is_rejected(self):
        for data in (wav_bytes(channels=2), wav_bytes(width=1), wav_bytes(rate=22050),
                     wav_bytes(b""), wav_bytes(b"\x01\x02\x03"), b"not a wav", b"RIFF\x04\x00\x00\x00WAVE"):
            directory = self.make_cache()
            self.replace_wav(directory, data)
            with self.subTest(size=len(data)), self.assertRaisesRegex(ValueError, "invalid_phrase_cache"):
                cache.load_cache(directory, self.profile_path)

    def test_truncated_payload_rejected_even_with_matching_file_hash(self):
        directory = self.make_cache()
        self.replace_wav(directory, wav_bytes()[:-4])
        with self.assertRaisesRegex(ValueError, "invalid_phrase_cache"):
            cache.load_cache(directory, self.profile_path)

    def test_oversize_file_and_oversize_declared_duration_are_rejected(self):
        for data in (wav_bytes(b"\0\0" * (cache.MAX_CLIP_BYTES // 2 + 1)),
                     wav_bytes() + b"\0" * cache.MAX_WAV_BYTES):
            directory = self.make_cache()
            self.replace_wav(directory, data)
            with self.assertRaisesRegex(ValueError, "invalid_phrase_cache"):
                cache.load_cache(directory, self.profile_path)
        directory = self.make_cache()
        data = bytearray(wav_bytes())
        data[40:44] = (cache.MAX_CLIP_BYTES + 2).to_bytes(4, "little")
        self.replace_wav(directory, bytes(data))
        with self.assertRaisesRegex(ValueError, "invalid_phrase_cache"):
            cache.load_cache(directory, self.profile_path)

    def test_existing_cache_is_never_overwritten(self):
        directory = self.make_cache()
        original = (directory / "manifest.json").read_bytes()
        with self.assertRaises(FileExistsError):
            cache.write_cache(directory, self.profile_path, {"Hmm.": b"\x03\x04" * 10})
        self.assertEqual((directory / "manifest.json").read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
