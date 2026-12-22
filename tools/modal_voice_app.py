"""Explicitly packaged Modal XTTS benchmarks and PC-independent voice bridge.

Set ESP32_MODAL_MODE=benchmark (default) or bridge and ESP32_MODAL_GPU=A10 or
L40S before importing/deploying. No GPU starts merely from importing this file.
Run/deploy only after credits-only account limits have been verified.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

import modal

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
from modal_voice_image import SECRET_NAME, build_image

GPU = os.environ.get('ESP32_MODAL_GPU', 'A10')
MODE = os.environ.get('ESP32_MODAL_MODE', 'benchmark')
if GPU not in {'A10', 'L40S'} or MODE not in {'benchmark', 'bridge'}:
    raise ValueError('unsupported_modal_voice_configuration')
APP_NAME = f'esp32-voice-{MODE}-{GPU.lower()}'
FAST_START = MODE == 'bridge' and os.environ.get('ESP32_MODAL_FAST_START', '1') == '1'


image = build_image()
CPU_MODEL = None
if FAST_START:
    # Only pinned public model state is prepared before the CPU snapshot.
    # CUDA, voice references, queues, event loops and sessions start afterward.
    with image.imports():
        import numpy as np
        import torch
        from TTS.config.shared_configs import BaseDatasetConfig
        from TTS.tts.configs.xtts_config import XttsConfig
        from TTS.tts.models.xtts import Xtts, XttsArgs, XttsAudioConfig
        from voice_synthesis import prepare_cpu_model
        CPU_MODEL = prepare_cpu_model(Path('/opt/xtts-v2'))
app = modal.App(APP_NAME, image=image, include_source=False)

if MODE == 'benchmark':
    @app.function(gpu=GPU, cpu=4, memory=8192, timeout=900, startup_timeout=300,
                  min_containers=0, max_containers=1, scaledown_window=2,
                  env={'ESP32_MODAL_GPU': GPU, 'ESP32_MODAL_MODE': MODE},
                  retries=0)
    def benchmark_gpu(seconds: int = 880):
        import asyncio
        import logging
        from modal_voice_runtime import benchmark
        logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
        return asyncio.run(benchmark(seconds=seconds))

    @app.local_entrypoint()
    def main(output: str, seconds: int = 880):
        import json
        from benchmark_voice_latency import private_output
        from modal_voice_runtime import validate_window
        validate_window(seconds)
        destination = private_output(Path(output))
        report = benchmark_gpu.remote(seconds)
        (destination / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        print(json.dumps({'app': APP_NAME, 'status': report['status'],
                          'elapsed_seconds': report['function_elapsed_seconds'],
                          'runs': len(report['runs']), 'summary': report['summary']}), flush=True)
        if report['status'] != 'complete':
            raise RuntimeError('modal_voice_benchmark_failed_see_private_report')
else:
    @app.function(gpu=GPU, cpu=4, memory=8192, timeout=600, startup_timeout=330,
                  min_containers=0, max_containers=1, scaledown_window=60,
                  enable_memory_snapshot=FAST_START,
                  env={'ESP32_MODAL_GPU': GPU, 'ESP32_MODAL_MODE': MODE,
                       'ESP32_MODAL_FAST_START': '1' if FAST_START else '0'},
                  secrets=[modal.Secret.from_name(SECRET_NAME)])
    @modal.concurrent(max_inputs=24, target_inputs=24)
    @modal.web_server(8789, startup_timeout=300, requires_proxy_auth=True)
    def bridge():
        import threading
        if FAST_START:
            import asyncio
            import logging
            logging.basicConfig(level=logging.INFO,
                                format='%(asctime)s %(levelname)s %(name)s %(message)s')
            def run():
                try:
                    from modal_voice_runtime import serve
                    logging.getLogger('voice_bridge').info('snapshot_bridge_boot cpu_model_preloaded=1 gpu_snapshot=0')
                    asyncio.run(serve(preloaded_cpu_model=CPU_MODEL))
                except BaseException as exc:
                    logging.getLogger('voice_bridge').error('snapshot_bridge_exit error_type=%s', type(exc).__name__)
                else:
                    logging.getLogger('voice_bridge').error('snapshot_bridge_exit reason=unexpected_return')
                finally:
                    os._exit(75)
            threading.Thread(target=run, daemon=True, name='snapshot-voice-owner').start()
            return
        # Explicit fallback retains the original subprocess-based startup.
        import subprocess
        process = subprocess.Popen([sys.executable, '/root/tools/modal_voice_runtime.py', 'serve'])
        # A crashed/stalled voice owner must retire its container, rather than
        # leaving a permanently allocated but unreachable GPU web endpoint.
        def watch():
            process.wait()
            os._exit(75)
        threading.Thread(target=watch, daemon=True, name='voice-process-watch').start()
