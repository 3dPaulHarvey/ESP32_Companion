"""Offline private-cue packaging checks using generated public test PCM only."""
import importlib.util
from pathlib import Path
import struct
import tempfile
import unittest
import wave

script = Path(__file__).resolve().parent.parent / "Source/esp32-companion/scripts/build_connection_cue.py"
spec = importlib.util.spec_from_file_location("build_connection_cue", script)
cue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cue)


class AssetTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source, self.output = self.root / "private.wav", self.root / "build/private_voice/connection_cue_data.h"

    def make_wave(self, *, rate=24000, channels=1, width=2, pcm=None):
        with wave.open(str(self.source), "wb") as wav:
            wav.setnchannels(channels)
            wav.setsampwidth(width)
            wav.setframerate(rate)
            wav.writeframes(pcm if pcm is not None else struct.pack("<4h", 0, 123, -456, 32767))

    def test_missing_asset_builds_disabled(self):
        self.assertEqual(cue.generate(self.source, self.output), 0)
        self.assertIn("std::array<std::int16_t, 0>", self.output.read_text())

    def test_valid_pcm_preserves_samples_and_hashes_without_private_path(self):
        self.make_wave()
        self.assertEqual(cue.generate(self.source, self.output), 4)
        text = self.output.read_text()
        self.assertIn("0, 123, -456, 32767", text)
        self.assertNotIn(str(self.source), text)
        self.assertRegex(text, r"WAV SHA256: [a-f0-9]{64}")

    def test_unchanged_asset_does_not_touch_header(self):
        self.make_wave(); cue.generate(self.source, self.output)
        old = self.output.stat().st_mtime_ns
        cue.generate(self.source, self.output)
        self.assertEqual(self.output.stat().st_mtime_ns, old)

    def test_removing_asset_removes_embedded_audio(self):
        self.make_wave(); cue.generate(self.source, self.output)
        self.source.unlink()
        self.assertEqual(cue.generate(self.source, self.output), 0)
        self.assertNotIn("123, -456", self.output.read_text())

    def test_bad_formats_rejected(self):
        for settings in ({"rate":16000}, {"channels":2}, {"width":1}):
            with self.subTest(settings=settings):
                self.make_wave(**settings)
                with self.assertRaises(ValueError): cue.generate(self.source, self.output)

    def test_empty_or_long_clip_rejected(self):
        for size in (0, cue.MAX_SAMPLES + 1):
            with self.subTest(samples=size):
                self.make_wave(pcm=b"\0\0" * size)
                with self.assertRaises(ValueError): cue.generate(self.source, self.output)

    def test_truncated_clip_rejected(self):
        self.make_wave()
        self.source.write_bytes(self.source.read_bytes()[:-1])
        with self.assertRaises(ValueError): cue.generate(self.source, self.output)

    def test_maximum_clip_is_accepted(self):
        self.make_wave(pcm=b"\0\0" * cue.MAX_SAMPLES)
        self.assertEqual(cue.generate(self.source, self.output), cue.MAX_SAMPLES)


if __name__ == "__main__": unittest.main()
