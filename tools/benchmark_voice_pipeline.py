"""Isolated production-backend comparison: native raw versus Demon tone.

Loads one ResidentVoice and its conditioning once, then alternates effects only
between completed jobs. It does not contact Cloudflare/Gemini or an audio device.
Use a new private output directory. The parent process must release enough GPU
memory first and retain an external deadline for a non-returning CUDA driver.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing
from datetime import datetime, timezone
import importlib.metadata
import json
import os
from pathlib import Path
import time
import wave

from benchmark_voice_latency import FIXTURES, private_output, save_report
from preview_character_voice import MODEL_REVISION, WORKSPACE, load_profile
from voice_bridge import TextChunker
from voice_effects import VoiceEffects
from voice_synthesis import MAX_AUDIO_BYTES, ResidentVoice

RATE = 24000


def select_effects(voice, factory):
    """Changing effects cannot race a queued or executing model call."""
    if not voice.ready or voice.stalled or voice.active_job is not None or not voice.queue.empty():
        raise RuntimeError('benchmark_voice_not_idle')
    voice.effects_mode = factory.mode
    voice.effects = factory


async def render(voice, text, *, deadline, clock=time.perf_counter):
    """Exercise the real bounded queue/native generator/PCM adapter."""
    if clock() >= deadline:
        raise TimeoutError('benchmark_deadline')
    voice.torch.cuda.synchronize()
    voice.torch.cuda.reset_peak_memory_stats()
    started = clock()
    reply = voice.new_reply_effects()
    chunks = TextChunker(limit=90, first_limit=50).feed(text, final=True)
    output, jobs = [], []
    first_pcm = previous_pcm = None
    max_gap = 0.0
    audio_bytes = gap_bytes = pcm_frames = 0
    async with asyncio.timeout(max(.001, deadline - clock())):
        for index, chunk in enumerate(chunks):
            chunk_first = True
            async with aclosing(voice.stream(chunk, reply)) as stream:
                async for pcm in stream:
                    now = clock()
                    if not isinstance(pcm, bytes) or not pcm or len(pcm) % 2:
                        raise ValueError('invalid_pipeline_pcm')
                    if first_pcm is None:
                        first_pcm = now - started
                    if previous_pcm is not None:
                        max_gap = max(max_gap, now - previous_pcm)
                    previous_pcm = now
                    if index and chunk_first:
                        gap = bytes(voice.gap_bytes)
                        output.append(gap)
                        audio_bytes += len(gap)
                        gap_bytes += len(gap)
                    chunk_first = False
                    output.append(pcm)
                    audio_bytes += len(pcm)
                    pcm_frames += 1
                    if audio_bytes > MAX_AUDIO_BYTES:
                        raise ValueError('audio_limit')
            if chunk_first:
                raise ValueError('empty_pipeline_output')
            jobs.append(dict(voice.last_metrics))
    voice.torch.cuda.synchronize()
    elapsed = clock() - started
    pcm = b''.join(output)
    encoded = voice.np.frombuffer(pcm, dtype='<i2')
    audio_seconds = audio_bytes / (RATE * 2)
    return {
        'first_pcm_seconds': first_pcm, 'generation_seconds': elapsed,
        'audio_seconds': audio_seconds, 'speech_audio_seconds': (audio_bytes - gap_bytes) / (RATE * 2),
        'real_time_factor': elapsed / audio_seconds,
        'max_pcm_gap_seconds': max_gap, 'pcm_frames': pcm_frames,
        'pcm_peak': int(voice.np.max(voice.np.abs(encoded.astype(voice.np.int32)))),
        'clipped_pcm_samples': int(voice.np.count_nonzero(voice.np.abs(encoded.astype(voice.np.int32)) >= 32767)),
        'peak_gpu_allocated_mib': voice.torch.cuda.max_memory_allocated() / 1048576,
        'peak_gpu_reserved_mib': voice.torch.cuda.max_memory_reserved() / 1048576,
        'jobs': jobs,
    }, pcm


def write_wav(path, pcm):
    with path.open('xb') as target:
        with wave.open(target, 'wb') as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(RATE)
            wav.writeframes(pcm)


async def benchmark(args, output, report):
    profile, _ = load_profile(args.profile)
    profile['runtime_demon_tone_gain_db'] = args.tone_gain_db
    factories = {mode: VoiceEffects(profile, mode) for mode in ('raw', 'demon_tone')}
    voice = ResidentVoice(args.profile, args.model_dir, 'raw', streaming=True, stream_chunk_size=10)
    cold_started = time.perf_counter()
    try:
        print('Pipeline benchmark: loading one resident model.', flush=True)
        await voice.start()
        voice.torch.cuda.synchronize()
        report.update(status='running', cold_seconds=time.perf_counter() - cold_started,
                      gpu=voice.torch.cuda.get_device_name(0),
                      resident_allocated_mib=voice.torch.cuda.memory_allocated() / 1048576,
                      resident_reserved_mib=voice.torch.cuda.memory_reserved() / 1048576,
                      versions={name: importlib.metadata.version(name) for name in
                                ('torch', 'torchaudio', 'coqui-tts', 'transformers', 'pedalboard')})
        save_report(output, report)
        deadline = time.perf_counter() + args.max_run_seconds
        for mode, factory in factories.items():
            select_effects(voice, factory)
            metrics, _ = await render(voice, FIXTURES['character'], deadline=deadline)
            report['warmups'].append({'mode': mode, **metrics})
            print(f'Pipeline benchmark: warmup {mode} complete.', flush=True)
            save_report(output, report)
        for repeat in range(args.repeats):
            modes = list(factories) if repeat % 2 == 0 else list(reversed(factories))
            for fixture, text in FIXTURES.items():
                for mode in modes:
                    select_effects(voice, factories[mode])
                    metrics, pcm = await render(voice, text, deadline=deadline)
                    row = {'mode': mode, 'fixture': fixture, 'repeat': repeat + 1, **metrics}
                    if repeat == 0:
                        name = f'{mode}-{fixture}.wav'
                        write_wav(output / name, pcm)
                        row['example'] = name
                    report['runs'].append(row)
                    save_report(output, report)
                    print(f"Pipeline benchmark: {mode} {fixture} repeat={repeat+1} first_pcm={row['first_pcm_seconds']:.3f}s total={row['generation_seconds']:.3f}s", flush=True)
        report['status'] = 'complete'
        save_report(output, report)
    finally:
        await voice.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', type=Path, default=WORKSPACE / 'private/characters/azmo/voice/voice_profile.json')
    parser.add_argument('--model-dir', type=Path, default=Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'ESP32_Companion/voice-preview/models/XTTS-v2')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--tone-gain-db', type=float, default=-8.)
    parser.add_argument('--repeats', type=int, choices=range(1, 6), default=3)
    parser.add_argument('--max-run-seconds', type=int, choices=range(15, 121), default=120)
    args = parser.parse_args()
    output = private_output(args.output)
    report = {'schema_version': 1, 'created_utc': datetime.now(timezone.utc).isoformat(),
              'status': 'loading', 'model_revision': MODEL_REVISION, 'stream_chunk_size': 10,
              'first_chunk_chars': 50, 'later_chunk_chars': 90, 'tone_gain_db': args.tone_gain_db,
              'microphone_opened': False, 'network_used': False, 'repeats': args.repeats,
              'fixtures': FIXTURES, 'warmups': [], 'runs': [],
              'limitations': ['Isolated local production backend; excludes Gemini, Cloudflare and the robot speaker.',
                              'One resident model with cached conditioning, effects switched only between completed jobs.',
                              'First PCM is not a human audible onset measurement.',
                              'PyTorch allocation/reservation excludes driver/context memory and other processes.',
                              'Coroutine measurement deadline excludes model loading; a stuck native driver needs external process termination.']}
    save_report(output, report)
    try:
        asyncio.run(benchmark(args, output, report))
    except Exception as exc:
        report.update(status='failed', error_type=type(exc).__name__)
        try:
            save_report(output, report)
        except OSError:
            pass
        print(f'Pipeline benchmark failed: {type(exc).__name__}. Completed numerical rows remain private.', flush=True)
        return 1
    print(json.dumps({'status': 'complete', 'output': str(output), 'runs': len(report['runs']),
                      'summary': report['summary']}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
