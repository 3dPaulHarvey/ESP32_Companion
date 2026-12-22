"""Isolated CPU snapshot candidate for Modal voice cold-start tests.

Capture library imports, optionally with the public XTTS model on CPU when
ESP32_MODAL_SNAPSHOT_WEIGHTS=1. CUDA, voice conditioning, event loops, tickets
and conversations are created after restore. This app does not select a robot
route or promise a startup improvement; measure cold probes.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

import modal

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
os.environ['ESP32_MODAL_MODE'] = 'bridge'
os.environ['ESP32_MODAL_GPU'] = 'A10'
from modal_voice_image import SECRET_NAME, build_image

PRELOAD_CPU = os.environ.get('ESP32_MODAL_SNAPSHOT_WEIGHTS', '0') == '1'
image = build_image()
if modal.is_local():
    image = image.add_local_file(TOOLS / 'modal_voice_snapshot_app.py',
                                 '/root/tools/modal_voice_snapshot_app.py')

# Preload only libraries and optionally public model state on CPU. Do not add
# CUDA checks, live event loops, sockets, tickets or private runtime state.
CPU_MODEL = None
with image.imports():
    import numpy as np
    import torch
    from TTS.config.shared_configs import BaseDatasetConfig
    from TTS.tts.configs.xtts_config import XttsConfig
    from TTS.tts.models.xtts import Xtts, XttsArgs, XttsAudioConfig
    if PRELOAD_CPU:
        from voice_synthesis import prepare_cpu_model
        CPU_MODEL = prepare_cpu_model(Path('/opt/xtts-v2'))

app = modal.App('esp32-voice-snapshot-a10', image=image, include_source=False)


@app.function(gpu='A10', cpu=4, memory=8192, timeout=600, startup_timeout=330,
              min_containers=0, max_containers=1, scaledown_window=2,
              enable_memory_snapshot=True,
              env={'ESP32_MODAL_GPU': 'A10', 'ESP32_MODAL_MODE': 'bridge',
                   'ESP32_MODAL_SNAPSHOT_WEIGHTS': '1' if PRELOAD_CPU else '0'},
              secrets=[modal.Secret.from_name(SECRET_NAME)])
@modal.concurrent(max_inputs=24, target_inputs=24)
@modal.web_server(8789, startup_timeout=300, requires_proxy_auth=True)
def bridge():
    import asyncio
    import logging
    import threading

    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(name)s %(message)s')
    logging.getLogger('aiohttp.access').disabled = True
    logger = logging.getLogger('voice_bridge')

    def run():
        try:
            from modal_voice_runtime import serve
            logger.info('snapshot_bridge_boot imports_preloaded=1 cpu_model_preloaded=%d gpu_snapshot=0', PRELOAD_CPU)
            # A new loop and fresh Bridge/ResidentVoice belong to this restored
            # container. Running here reuses imports without a subprocess.
            asyncio.run(serve(preloaded_cpu_model=CPU_MODEL))
        except BaseException as exc:
            logger.error('snapshot_bridge_exit error_type=%s', type(exc).__name__)
        else:
            logger.error('snapshot_bridge_exit reason=unexpected_return')
        finally:
            # Do not leave Modal holding an allocated but unreachable GPU after
            # the audio owner dies. Never log exception content or tracebacks.
            os._exit(75)

    threading.Thread(target=run, daemon=True, name='snapshot-voice-owner').start()
