"""Bounded, isolated startup profiling; never changes the robot route."""
from __future__ import annotations

import os
from pathlib import Path
import sys

import modal

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
os.environ['ESP32_MODAL_MODE'] = 'benchmark'
os.environ['ESP32_MODAL_GPU'] = 'A10'
from modal_voice_image import build_image

image = build_image()
if modal.is_local():
    image = image.add_local_file(TOOLS / 'modal_startup_lab.py', '/root/tools/modal_startup_lab.py')
app = modal.App('esp32-voice-startup-lab', image=image, include_source=False)


@app.function(gpu='A10', cpu=4, memory=8192, timeout=180, startup_timeout=180,
              min_containers=0, max_containers=1, scaledown_window=2, retries=0)
async def profile_startup(cpu_threads: int = 0):
    import asyncio
    import hashlib
    import logging
    import time
    if type(cpu_threads) is not int or cpu_threads not in (0, 1, 2, 4, 8):
        raise ValueError('invalid_startup_thread_trial')
    if cpu_threads:
        # Must be set before importing PyTorch/NumPy in this fresh container.
        os.environ['OMP_NUM_THREADS'] = str(cpu_threads)
        os.environ['MKL_NUM_THREADS'] = str(cpu_threads)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    began = time.perf_counter()
    from modal_voice_runtime import make_voice, runtime_metadata, DEFAULT_PROFILE, DEFAULT_MODEL
    voice = make_voice(DEFAULT_PROFILE, DEFAULT_MODEL)
    report = {'schema_version': 1, 'microphone_opened': False, 'gemini_used': False,
              'requested_cpu_threads': cpu_threads}
    try:
        started = time.perf_counter()
        async with asyncio.timeout(150):
            await voice.start()
        report.update(runtime_metadata(voice, time.perf_counter() - started))
        report['startup_timings'] = dict(voice.startup_timings)
        report['torch_cpu_threads'] = voice.torch.get_num_threads()
        report['torch_interop_threads'] = voice.torch.get_num_interop_threads()
        report['visible_cpu_count'] = os.cpu_count()
        report['pre_load_seconds'] = started - began
        from benchmark_voice_pipeline import render
        from benchmark_voice_latency import FIXTURES
        metrics, pcm = await render(voice, FIXTURES['character'], deadline=began + 170)
        report['first_generation'] = metrics
        report['pcm_sha256'] = hashlib.sha256(pcm).hexdigest()
        report['status'] = 'complete'
    finally:
        await voice.close()
    report['function_seconds'] = time.perf_counter() - began
    return report


@app.local_entrypoint()
def main(output: str, threads: int = 0):
    import json
    import time
    from benchmark_voice_latency import private_output
    destination = private_output(Path(output))
    began = time.perf_counter()
    report = profile_startup.remote(threads)
    report['client_call_seconds'] = time.perf_counter() - began
    (destination / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: report[key] for key in (
        'status', 'model_load_seconds', 'startup_timings', 'torch_cpu_threads',
        'torch_interop_threads', 'pre_load_seconds', 'function_seconds', 'client_call_seconds')}), flush=True)
