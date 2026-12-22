"""Offline contracts for private reference validation and voice preview commands."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave

import preview_character_voice as preview


class TextChunkChecks(unittest.TestCase):
    def test_chunking_preserves_words_and_punctuation_within_each_limit(self):
        texts = [
            "A short reply.",
            "First sentence.\nA second, longer sentence with a question?\tYes; certainly: go on! " * 20,
            " ".join(f"word{number}" for number in range(350)),
            "x" * 40 + " next " + "y" * 40,
        ]
        for limit in (40, 80, 220):
            for text in texts:
                with self.subTest(limit=limit, length=len(text)):
                    chunks = preview.split_text(text, limit)
                    self.assertEqual(" ".join(chunks), " ".join(text.split()))
                    self.assertTrue(all(0 < len(chunk) <= limit for chunk in chunks))

    def test_exact_word_boundary_is_kept_and_overlong_word_is_rejected(self):
        self.assertEqual(preview.split_text("x" * 220), ["x" * 220])
        with self.assertRaisesRegex(ValueError, "word exceeds"):
            preview.split_text("x" * 221)

    def test_empty_oversized_text_and_invalid_chunk_limits_are_rejected(self):
        for text in ("", " \t\r\n", "word " * 801):
            with self.subTest(text_length=len(text)), self.assertRaises(ValueError):
                preview.split_text(text)
        for limit in (0, 39, 221):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                preview.split_text("A reply.", limit)


class ReferenceChecks(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.workspace = Path(self.temporary.name)
        self.references = self.workspace / "references"
        self.references.mkdir()
        self.reference = self.references / "line.wav"
        with wave.open(str(self.reference), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(24000)
            audio.writeframes(b"\x00\x00" * 240)
        self.profile = {
            "schema_version": 1,
            "id": "offline-fixture",
            "synthesis": {"engine": "xtts_v2"},
            "reference_audio": {
                "path_base": "workspace_root", "directory": "references",
                "files": [{
                    "name": "line.wav", "sha256": hashlib.sha256(self.reference.read_bytes()).hexdigest(),
                    "sample_rate": 24000, "channels": 1, "sample_width_bytes": 2, "frames": 240,
                }],
            },
        }
        self.profile_path = self.workspace / "profile.json"
        self.write_profile()

    def write_profile(self):
        self.profile_path.write_text(json.dumps(self.profile), encoding="utf-8")

    def load(self):
        return preview.load_profile(self.profile_path, self.workspace)

    def test_unchanged_reference_is_accepted(self):
        profile, paths = self.load()
        self.assertEqual(profile["id"], "offline-fixture")
        self.assertEqual(paths, [self.reference.resolve()])

    def test_changed_audio_is_rejected_before_use(self):
        self.reference.write_bytes(self.reference.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            self.load()

    def test_missing_audio_has_no_fallback(self):
        self.reference.unlink()
        with self.assertRaises(FileNotFoundError):
            self.load()

    def test_manifest_metadata_must_match_the_actual_wav(self):
        for key, value in (("sample_rate", 16000), ("channels", 2), ("sample_width_bytes", 1), ("frames", 241)):
            original = self.profile["reference_audio"]["files"][0][key]
            with self.subTest(key=key):
                self.profile["reference_audio"]["files"][0][key] = value
                self.write_profile()
                with self.assertRaisesRegex(ValueError, "manifest"):
                    self.load()
                self.profile["reference_audio"]["files"][0][key] = original

    def test_reference_directory_cannot_escape_the_workspace(self):
        self.profile["reference_audio"]["directory"] = "../outside"
        self.write_profile()
        with self.assertRaisesRegex(ValueError, "inside the workspace"):
            self.load()

    def test_reference_filename_cannot_traverse_directories(self):
        for name in ("../line.wav", "nested/line.wav", str(self.reference.resolve())):
            with self.subTest(name=name):
                self.profile["reference_audio"]["files"][0]["name"] = name
                self.write_profile()
                with self.assertRaisesRegex(ValueError, "plain WAV filenames"):
                    self.load()

    def test_missing_and_duplicate_references_are_rejected(self):
        record = self.profile["reference_audio"]["files"][0]
        for records in ([], [record, record], [record] * 13):
            with self.subTest(count=len(records)):
                self.profile["reference_audio"]["files"] = records
                self.write_profile()
                with self.assertRaises(ValueError):
                    self.load()

    def run_command(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        real_load = preview.load_profile
        with (
            patch.object(preview, "load_profile", side_effect=lambda path: real_load(path, self.workspace)),
            patch.object(preview, "download_model") as download,
            patch.object(preview, "render") as render,
            patch("sys.argv", ["preview_character_voice.py", "--profile", str(self.profile_path), *arguments]),
            redirect_stdout(output), redirect_stderr(errors),
        ):
            result = preview.main()
        return result, output.getvalue(), errors.getvalue(), download, render

    def test_inspect_never_downloads_or_renders_even_with_other_flags(self):
        result, output, errors, download, render = self.run_command("--inspect", "--download-model", "--play")
        self.assertEqual(result, 0, errors)
        self.assertEqual(json.loads(output), {
            "profile": "offline-fixture", "references_verified": 1, "original_effects_source_available": True,
        })
        download.assert_not_called()
        render.assert_not_called()

    def test_invalid_reference_stops_download_and_render(self):
        self.reference.unlink()
        result, output, errors, download, render = self.run_command("--download-model")
        self.assertEqual(result, 1)
        self.assertEqual(output, "")
        self.assertIn("Voice preview failed:", errors)
        download.assert_not_called()
        render.assert_not_called()

    def test_existing_preview_is_never_overwritten(self):
        existing = self.workspace / "existing.wav"
        existing.write_bytes(b"preserve-me")
        text = self.workspace / "text.txt"
        text.write_text("A preview.", encoding="utf-8")
        result, _, errors, download, render = self.run_command("--text-file", str(text), "--output", str(existing))
        self.assertEqual(result, 1)
        self.assertIn("existing previews are preserved", errors)
        self.assertEqual(existing.read_bytes(), b"preserve-me")
        download.assert_not_called()
        render.assert_not_called()


class ModelIntegrityChecks(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.data = {name: ("fixture " + name).encode("utf-8") for name in preview.MODEL_FILES}
        self.hashes = {name: hashlib.sha256(data).hexdigest() for name, data in self.data.items()}
        for name, data in self.data.items():
            (self.directory / name).write_bytes(data)
        self.pin_patch = patch.object(preview, "MODEL_SHA256", self.hashes)
        self.pin_patch.start()
        self.addCleanup(self.pin_patch.stop)

    def test_known_model_bytes_are_accepted_without_a_local_manifest(self):
        self.assertFalse((self.directory / "source.json").exists())
        self.assertEqual(preview.validate_model(self.directory), self.hashes)

    def test_each_model_file_is_pinned(self):
        for name, original in self.data.items():
            with self.subTest(name=name):
                (self.directory / name).write_bytes(b"altered")
                with self.assertRaisesRegex(ValueError, "model hash mismatch"):
                    preview.validate_model(self.directory)
                (self.directory / name).write_bytes(original)

    def test_local_manifest_cannot_authorize_replaced_weights(self):
        replacement = b"untrusted checkpoint"
        (self.directory / "model.pth").write_bytes(replacement)
        forged = dict(self.hashes, **{"model.pth": hashlib.sha256(replacement).hexdigest()})
        (self.directory / "source.json").write_text(json.dumps({
            "repository": preview.MODEL_REPOSITORY, "revision": preview.MODEL_REVISION, "files": forged,
        }), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "model hash mismatch"):
            preview.validate_model(self.directory)

    def test_missing_weights_stop_render_before_loading_model_libraries(self):
        (self.directory / "model.pth").unlink()
        with self.assertRaisesRegex(ValueError, "Missing XTTS model files"):
            preview.render({}, [], "Hello.", self.directory, self.directory / "output.wav")


if __name__ == "__main__":
    unittest.main()
