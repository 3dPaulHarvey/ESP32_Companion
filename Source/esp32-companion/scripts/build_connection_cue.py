"""Validate a private cached voice WAV and emit a build-only PCM header.

Missing input deliberately yields an empty cue so ordinary public builds still
work. Malformed existing audio is an explicit build error, never misplayed.
"""
from __future__ import annotations

import argparse
import hashlib
import io
from pathlib import Path
import struct
import wave

RATE = 24000
MAX_SAMPLES = RATE * 3 // 2


def generate(source: Path, output: Path) -> int:
    samples = ()
    digest = "missing"
    if source.exists():
        with source.open("rb") as wav_file:
            data = wav_file.read(MAX_SAMPLES * 2 + 129)
        if len(data) > MAX_SAMPLES * 2 + 128:
            raise ValueError("connection_cue_too_large")
        digest = hashlib.sha256(data).hexdigest()
        with wave.open(io.BytesIO(data), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (1, 2, RATE, "NONE"):
                raise ValueError("connection_cue_requires_mono_pcm16_24000")
            count = wav.getnframes()
            if not 0 < count <= MAX_SAMPLES:
                raise ValueError("connection_cue_duration_out_of_bounds")
            pcm = wav.readframes(count + 1)
            if len(pcm) != count * 2:
                raise ValueError("connection_cue_truncated")
        samples = struct.unpack(f"<{count}h", pcm)
    rows = [", ".join(map(str, samples[start:start + 16])) for start in range(0, len(samples), 16)]
    body = ",\n    ".join(rows)
    text = ("// Generated privately in the build directory; do not commit voice data.\n"
            f"// WAV SHA256: {digest}\n#pragma once\n#include <array>\n#include <cstdint>\n"
            "namespace companion_connection_cue {\n"
            f"inline constexpr std::array<std::int16_t, {len(samples)}> kPcm = {{\n    {body}\n}};\n"
            "}\n")
    output.parent.mkdir(parents=True, exist_ok=True)
    if not output.exists() or output.read_text(encoding="utf-8") != text:
        output.write_text(text, encoding="utf-8")
    return len(samples)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    count = generate(args.input, args.output)
    print(f"Connection cue: enabled={int(bool(count))} samples={count} rate={RATE}")


if __name__ == "__main__":
    main()
