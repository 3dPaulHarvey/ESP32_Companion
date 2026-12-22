"""CPU-only paired effects benchmark on saved public-fixture WAVs.

No model, GPU, microphone or network is opened. Causal tone processing includes
per-reply construction, PCM conversion and first audible sample measurements.
Whole-passage guard/full Demon modes are retained as comparison arms, explicitly
not native streaming equivalents. WAV outputs and report must remain private.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import statistics
import time
import wave

from benchmark_voice_latency import private_output
from preview_character_voice import load_profile
from voice_effects import VoiceEffects
from voice_synthesis import streaming_pcm

RATE = 24000


def read_wav(path: Path):
    import numpy as np
    with wave.open(str(path), 'rb') as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (1, 2, RATE, 'NONE'):
            raise ValueError('expected_mono_pcm16_24k')
        if not 0 < wav.getnframes() <= RATE * 20:
            raise ValueError('audio_limit')
        frames = wav.getnframes()
        raw = wav.readframes(frames + 1)
        if len(raw) != frames * 2:
            raise ValueError('truncated_audio')
    return np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32767


def active_start(audio):
    import numpy as np
    # Relative one-percent peak with an absolute floor: diagnostic onset only,
    # not a claim about human audibility on the small robot speaker.
    level = max(.001, float(np.max(abs(audio))) * .01)
    indexes = np.flatnonzero(abs(audio) >= level)
    return int(indexes[0]) if len(indexes) else None


def run(factory, source, block_samples):
    import numpy as np
    started = time.perf_counter()
    reply = factory.new_reply()
    construction_ms = (time.perf_counter() - started) * 1000
    blocks, processing, first_output_ms = [], [], None
    causal = factory.mode in {'raw', 'demon_tone'}
    size = block_samples if causal else len(source)
    for offset in range(0, len(source), size):
        before = time.perf_counter()
        output, _ = reply.process(source[offset:offset+size])
        pcm = streaming_pcm(output)
        encoded = np.frombuffer(pcm, dtype='<i2')
        blocks.append(encoded)
        processing.append((time.perf_counter() - before) * 1000)
        if first_output_ms is None:
            first_output_ms = (time.perf_counter() - started) * 1000
    elapsed = (time.perf_counter() - started) * 1000
    encoded = np.concatenate(blocks)
    output = encoded.astype(np.float32) / 32767
    input_rms = float(np.sqrt(np.mean(source.astype(np.float64) ** 2)))
    output_rms = float(np.sqrt(np.mean(output.astype(np.float64) ** 2)))
    before, after = active_start(source), active_start(output)
    return {'mode': factory.mode, 'requires_complete_passage': not causal,
            'constructor_ms': construction_ms, 'first_block_processing_ms': processing[0],
            'first_output_cpu_ms': first_output_ms, 'total_cpu_ms': elapsed,
            'max_block_cpu_ms': max(processing), 'blocks': len(blocks),
            'input_samples': len(source), 'output_samples': len(output),
            'input_onset_sample': before, 'output_onset_sample': after,
            'onset_shift_ms': (after - before) * 1000 / RATE if before is not None and after is not None else None,
            'rms_gain_db': float(20 * np.log10((output_rms + 1e-12) / (input_rms + 1e-12))),
            'pcm_peak': int(np.max(abs(encoded.astype(np.int32)))),
            'clipped_samples': int(np.count_nonzero(abs(encoded.astype(np.int32)) >= 32767))}, encoded


def pitch_lookahead(block_samples=8960):
    """Measure buffering in the pinned original octave/growl layer processors."""
    import numpy as np
    from pedalboard import PitchShift
    rows = []
    for semitones in (-12, -19):
        plugin = PitchShift(semitones=semitones)
        consumed = produced = 0
        counts = []
        first = None
        for _ in range(12):
            indexes = np.arange(consumed, consumed + block_samples)
            source = (.2 * np.sin(indexes * 2 * np.pi * 70 / RATE)).astype(np.float32)
            rendered = plugin(source, RATE, reset=False)
            consumed += len(source)
            produced += len(rendered)
            counts.append(len(rendered))
            if len(rendered) and first is None:
                first = {'input_samples_at_first_output': consumed,
                         'unemitted_samples_at_first_output': consumed - produced}
            if first is not None and len(counts) >= 6:
                break
        rows.append({'semitones': semitones, 'block_output_samples': counts, **(first or {})})
    return rows


def summarize(rows):
    groups = {}
    for row in rows:
        groups.setdefault((row['fixture'], row['mode']), []).append(row)
    result = {}
    fields = ('constructor_ms', 'first_block_processing_ms', 'first_output_cpu_ms',
              'total_cpu_ms', 'max_block_cpu_ms', 'rms_gain_db', 'onset_shift_ms')
    for (fixture, mode), selected in groups.items():
        item = {'runs': len(selected), 'requires_complete_passage': selected[0]['requires_complete_passage'],
                'output_samples': selected[0]['output_samples'],
                'clipped_samples': sum(row['clipped_samples'] for row in selected)}
        for field in fields:
            values = [row[field] for row in selected if row[field] is not None]
            if values:
                item[field] = {'median': statistics.median(values), 'max': max(values)}
        result.setdefault(fixture, {})[mode] = item
    return result


def write_wav(path, encoded):
    with path.open('xb') as target:
        with wave.open(target, 'wb') as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(RATE)
            wav.writeframes(encoded.tobytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--input', type=Path, nargs='+', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repeats', type=int, default=5, choices=range(1, 11))
    parser.add_argument('--block-samples', type=int, default=8960, choices=(1024, 4096, 8960))
    parser.add_argument('--tone-gain-db', type=float)
    args = parser.parse_args()
    output = private_output(args.output)
    profile, _ = load_profile(args.profile)
    if args.tone_gain_db is not None:
        profile['runtime_demon_tone_gain_db'] = args.tone_gain_db
    factories = [VoiceEffects(profile, mode) for mode in ('raw', 'guard', 'guard_dsp', 'demon_tone')]
    sources = [(f'fixture-{index+1}', path, read_wav(path)) for index, path in enumerate(args.input)]
    for factory in factories:
        run(factory, sources[0][2], args.block_samples)
    rows = []
    for repeat in range(args.repeats):
        ordered = factories[repeat % len(factories):] + factories[:repeat % len(factories)]
        for name, path, source in sources:
            for factory in ordered:
                metrics, encoded = run(factory, source, args.block_samples)
                metrics.update(fixture=name, repeat=repeat+1)
                rows.append(metrics)
                if repeat == 0:
                    write_wav(output / f'{name}-{factory.mode}.wav', encoded)
    report = {'schema_version': 1, 'created_utc': datetime.now(timezone.utc).isoformat(),
              'status': 'complete', 'gpu_used': False, 'network_used': False,
              'sample_rate': RATE, 'block_samples': args.block_samples,
              'tone_gain_db': factories[-1].tone_gain_db,
              'sources': [{'fixture': name, 'file': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
                          for name, path, _ in sources],
              'limitations': ['CPU replay of saved PCM; excludes model inference, network and robot speaker.',
                              'guard/guard_dsp require whole passages and cannot use this CPU time as streaming TTFA.',
                              'demon_tone preserves causal tone layers, omits pitch layers and future-peak normalization.',
                              'Onset threshold is a signal diagnostic, not a human listening assessment.'],
              'pitch_layer_buffering': pitch_lookahead(args.block_samples), 'runs': rows,
              'summary': summarize(rows)}
    (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'status': 'complete', 'runs': len(rows), 'output': str(output),
                      'tone_gain_db': report['tone_gain_db'], 'summary': report['summary']}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
