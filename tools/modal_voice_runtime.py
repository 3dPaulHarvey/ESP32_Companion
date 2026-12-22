"""Linux Modal adapter and bounded benchmarks for the existing voice backend.

No account operations occur in this module. Private profile/reference paths are
mounted explicitly by modal_voice_app; the bridge credential arrives as a Secret.
The same adapter can benchmark locally, without changing the live service.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing
from datetime import datetime, timezone
import importlib.metadata
import json
import logging
import os
from pathlib import Path
import platform
import statistics
import time

LOG = logging.getLogger('voice_bridge')
WORKSPACE = Path(__file__).resolve().parents[1]
DEFAULT_PROFILE = WORKSPACE / 'private/characters/azmo/voice/voice_profile.json'
DEFAULT_MODEL = Path('/opt/xtts-v2')
MAX_BENCHMARK_SECONDS = 880  # leaves teardown room inside Modal's 900s timeout
PACKAGES = ('torch', 'torchaudio', 'coqui-tts', 'transformers', 'numpy',
            'soundfile', 'aiohttp', 'pedalboard', 'pyworld')


def validate_window(seconds):
    if isinstance(seconds, bool) or not isinstance(seconds, int) or not 30 <= seconds <= MAX_BENCHMARK_SECONDS:
        raise ValueError('benchmark_window_must_be_30_to_880_seconds')
    return seconds


def runtime_metadata(voice, loaded_seconds):
    from preview_character_voice import MODEL_REVISION
    return {
        'model_revision': MODEL_REVISION,
        'gpu': voice.torch.cuda.get_device_name(0),
        'model_load_seconds': round(loaded_seconds, 6),
        'startup_timings': dict(getattr(voice, 'startup_timings', {})),
        'torch_cpu_threads': voice.torch.get_num_threads(),
        'resident_allocated_mib': voice.torch.cuda.memory_allocated() / 1048576,
        'resident_reserved_mib': voice.torch.cuda.memory_reserved() / 1048576,
        'python': platform.python_version(),
        'versions': {name: importlib.metadata.version(name) for name in PACKAGES},
        'pipeline': voice.pipeline, 'stream_chunk_size': voice.stream_chunk_size,
        'first_chunk_chars': voice.first_limit, 'later_chunk_chars': voice.limit,
        'tone_gain_db': voice.effects.tone_gain_db,
    }


def make_voice(profile_path, model_dir, *, preloaded_cpu_model=None):
    from preview_character_voice import load_profile
    from voice_bridge import TextChunker
    from voice_synthesis import ResidentVoice
    profile, _ = load_profile(profile_path)
    if (profile.get('runtime_effects') != 'demon_tone' or
            profile.get('runtime_streaming') is not True or
            profile.get('runtime_stream_chunk_size') != 10 or
            profile.get('runtime_first_chunk_chars') != 50 or
            profile.get('runtime_acknowledgement_delay_seconds', 0) != 0):
        raise ValueError('profile_differs_from_production_stream_policy')
    TextChunker(90, 50)
    voice = ResidentVoice(profile_path, model_dir, 'demon_tone', streaming=True,
                          stream_chunk_size=10, preloaded_cpu_model=preloaded_cpu_model)
    voice.first_limit = 50
    voice.ack_delay = 0
    # The live firmware owns the cached first-connection phrase. Existing PC
    # serve() also ignores its optional raw-only cache in demon_tone mode.
    voice.phrase_cache = None
    return voice


async def cancel_and_recover(voice, deadline):
    """Close native streaming on first PCM, then measure next-turn recovery."""
    from benchmark_voice_latency import FIXTURES
    from benchmark_voice_pipeline import render
    began = time.perf_counter()
    stream = voice.stream('Your question has awakened a magnificent intelligence.',
                         voice.new_reply_effects())
    async with asyncio.timeout(max(.001, deadline - began)):
        async with aclosing(stream):
            first = await anext(stream)
            if not first:
                raise RuntimeError('cancel_test_empty_pcm')
            interrupted_at = time.perf_counter()
        # Ownership is retained until the native generator actually releases.
        while voice.active_job is not None:
            if voice.stalled:
                raise RuntimeError('cancel_test_voice_stalled')
            await asyncio.sleep(.005)
        released_at = time.perf_counter()
        following, _ = await render(voice, FIXTURES['short'], deadline=deadline)
    return {'first_pcm_seconds': interrupted_at - began,
            'cancel_to_gpu_idle_seconds': released_at - interrupted_at,
            'cancel_to_next_first_pcm_seconds': released_at - interrupted_at + following['first_pcm_seconds'],
            'following_turn': following}


async def concurrent_pair(voice, deadline):
    """Two bounded requests expose the existing serial queue, not GPU batching."""
    async def one(index):
        began = time.perf_counter()
        first = None
        size = 0
        stages = []
        async def stage(value):
            stages.append({'stage': value, 'seconds': time.perf_counter() - began})
        try:
            async with asyncio.timeout(max(.001, deadline - began)):
                async with aclosing(voice.stream('I am listening. Ask your question.',
                                                voice.new_reply_effects(), stage)) as stream:
                    async for pcm in stream:
                        if first is None:
                            first = time.perf_counter() - began
                        size += len(pcm)
            return {'request': index, 'ok': True, 'first_pcm_seconds': first,
                    'generation_seconds': time.perf_counter() - began,
                    'audio_seconds': size / 48000, 'stages': stages}
        except (RuntimeError, TimeoutError) as exc:
            allowed = {'synthesis_queue_timeout', 'synthesis_timeout', 'synthesis_busy', 'synthesis_failed'}
            reason = str(exc) if str(exc) in allowed else type(exc).__name__
            return {'request': index, 'ok': False, 'reason': reason,
                    'elapsed_seconds': time.perf_counter() - began, 'stages': stages}
    return await asyncio.gather(one(1), one(2))


def summarize_runs(rows):
    result = {}
    for fixture in sorted({row['fixture'] for row in rows}):
        selected = [row for row in rows if row['fixture'] == fixture]
        fields = ('first_pcm_seconds', 'generation_seconds', 'audio_seconds',
                  'real_time_factor', 'max_pcm_gap_seconds', 'compute_seconds')
        result[fixture] = {'runs': len(selected)}
        for field in fields:
            values = [row[field] for row in selected]
            result[fixture][field] = {'median': statistics.median(values),
                                     'min': min(values), 'max': max(values)}
    return result


async def benchmark(profile_path=DEFAULT_PROFILE, model_dir=DEFAULT_MODEL, seconds=880):
    from benchmark_voice_latency import FIXTURES
    from benchmark_voice_pipeline import render
    validate_window(seconds)
    began = time.perf_counter()
    deadline = began + seconds
    voice = make_voice(profile_path, model_dir)
    report = {'schema_version': 1, 'created_utc': datetime.now(timezone.utc).isoformat(),
              'status': 'loading', 'requested_window_seconds': seconds,
              'microphone_opened': False, 'gemini_used': False,
              'warmups': [], 'runs': [], 'cancellation': [], 'concurrency': [],
              'limitations': ['First PCM is model output, not acoustic onset.',
                             'GPU windows include loading, inference and deliberate warm idle.',
                             'Modal scheduling/image startup before function entry is excluded.',
                             'Two concurrent requests test the serial production queue, not ten-robot capacity.',
                             'PyTorch memory counters exclude CUDA driver/context allocations.']}
    try:
        async with asyncio.timeout(seconds):
            await voice.start()
        voice.torch.cuda.synchronize()
        report.update(runtime_metadata(voice, time.perf_counter() - began), status='running')
        print(json.dumps({'stage': 'loaded', 'gpu': report['gpu'],
                          'model_load_seconds': report['model_load_seconds']}), flush=True)
        for fixture, text in FIXTURES.items():
            metrics, _ = await render(voice, text, deadline=deadline)
            report['warmups'].append({'fixture': fixture, **metrics})
        if deadline - time.perf_counter() >= 25:
            report['cancellation'].append(await cancel_and_recover(voice, deadline))
            report['concurrency'].append(await concurrent_pair(voice, deadline))
        cycle = 0
        # Sample across the requested warm window instead of burning through
        # repeated identical generations as fast as the GPU can produce them.
        while deadline - time.perf_counter() >= 25:
            cycle += 1
            cycle_began = time.perf_counter()
            for fixture, text in FIXTURES.items():
                metrics, _ = await render(voice, text, deadline=deadline)
                metrics['compute_seconds'] = sum(job['compute_ms'] for job in metrics['jobs']) / 1000
                report['runs'].append({'fixture': fixture, 'repeat': cycle,
                                       'offset_seconds': cycle_began - began, **metrics})
            print(json.dumps({'stage': 'sample', 'gpu': report['gpu'], 'cycle': cycle,
                              'elapsed_seconds': round(time.perf_counter() - began, 1),
                              'first_pcm_seconds': round(report['runs'][-1]['first_pcm_seconds'], 4)}), flush=True)
            await asyncio.sleep(max(0, min(30 - (time.perf_counter() - cycle_began),
                                          deadline - time.perf_counter() - 25)))
        if deadline - time.perf_counter() >= 12:
            report['cancellation'].append(await cancel_and_recover(voice, deadline))
        report['status'] = 'complete'
    except Exception as exc:
        # Do not ship traceback/context that could contain text or secret data.
        report.update(status='failed', error_type=type(exc).__name__)
    finally:
        await voice.close()
        report['function_elapsed_seconds'] = time.perf_counter() - began
        report['summary'] = summarize_runs(report['runs'])
    return report


async def serve(profile_path=DEFAULT_PROFILE, model_dir=DEFAULT_MODEL, *, preloaded_cpu_model=None):
    from aiohttp import web
    from voice_bridge import Bridge, HEX_TOKEN
    token = os.environ.get('VOICE_BRIDGE_TOKEN', '')
    if not HEX_TOKEN.fullmatch(token):
        raise ValueError('missing_modal_bridge_secret')
    voice = make_voice(profile_path, model_dir, preloaded_cpu_model=preloaded_cpu_model)
    bridge = Bridge(voice, token, max_sessions=10)
    app = bridge.application()
    metadata = {}

    async def runtime(request):
        if not bridge.authorized(request):
            raise web.HTTPUnauthorized()
        return web.json_response({**metadata, 'ready': voice.ready,
                                  'active_sessions': bridge.active})
    app.router.add_get('/runtime', runtime)
    runner = web.AppRunner(app, access_log=None)
    try:
        began = time.perf_counter()
        await voice.start()
        metadata.update(runtime_metadata(voice, time.perf_counter() - began))
        await runner.setup()
        await web.TCPSite(runner, '0.0.0.0', 8789).start()
        LOG.info('modal_bridge_ready model_load_seconds=%.3f max_sessions=10', metadata['model_load_seconds'])
        while not voice.stalled:
            await asyncio.sleep(1)
        # Native CUDA calls cannot safely be replaced by another model owner in
        # this process. Its launcher watches this exit and lets Modal replace
        # the container; pending tickets correctly expire instead of replaying.
        LOG.error('modal_bridge_stalled recovery=replace_container')
        os._exit(75)
    finally:
        await runner.cleanup()
        await voice.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['serve', 'benchmark'])
    parser.add_argument('--profile', type=Path, default=DEFAULT_PROFILE)
    parser.add_argument('--model-dir', type=Path, default=DEFAULT_MODEL)
    parser.add_argument('--seconds', type=int, default=880)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    logging.getLogger('aiohttp.access').disabled = True
    if args.action == 'serve':
        asyncio.run(serve(args.profile, args.model_dir))
        return 0
    from benchmark_voice_latency import private_output
    if args.output is None:
        parser.error('--output is required for a local benchmark')
    destination = private_output(args.output)
    report = asyncio.run(benchmark(args.profile, args.model_dir, args.seconds))
    (destination / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'status': report['status'], 'runs': len(report['runs']),
                      'summary': report['summary']}), flush=True)
    return 0 if report['status'] == 'complete' else 1


if __name__ == '__main__':
    raise SystemExit(main())
