"""Deploy a CPU-only, self-expiring Modal warm window for a voice bridge.

Set observed origins in ESP32_MODAL_WARM_A10_ORIGIN and/or
ESP32_MODAL_WARM_L40S_ORIGIN before deployment. A client chooses only GPU and
15/30-minute duration; it cannot supply a destination or authentication data.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

import modal

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
from modal_voice_warm_policy import ORIGIN_ENV, configured_origins, make_expiry

APP_NAME = 'esp32-voice-warm-trial'
SECRET_NAME = 'esp32-companion-modal-proxy'
ORIGINS = configured_origins(os.environ)
image = modal.Image.debian_slim(python_version='3.12').env({'PYTHONPATH': '/root/tools'})
if modal.is_local():
    for name in ('modal_voice_warm.py', 'modal_voice_warm_policy.py'):
        image = image.add_local_file(TOOLS / name, '/root/tools/' + name)
app = modal.App(APP_NAME, image=image, include_source=False)


@app.function(cpu=.125, memory=128, timeout=2100, startup_timeout=60,
              min_containers=0, max_containers=1, scaledown_window=2, retries=0,
              env={ORIGIN_ENV[gpu]: origin for gpu, origin in ORIGINS.items()},
              secrets=[modal.Secret.from_name(SECRET_NAME)])
def keep_warm(gpu: str, expires_at: int):
    from modal_voice_warm_policy import keep_warm as run_window
    return run_window(gpu, expires_at, ORIGINS,
                      os.environ.get('MODAL_PROXY_KEY', ''),
                      os.environ.get('MODAL_PROXY_SECRET', ''))


@app.local_entrypoint()
def main(gpu: str, minutes: int = 15):
    import json
    gpu = gpu.upper()
    if gpu not in ORIGINS:
        raise ValueError('gpu_origin_not_configured')
    expires_at = make_expiry(minutes)
    # Lookup is intentionally the deployed function, rather than this CLI's
    # ephemeral App: a deployed spawned job survives the client/PC exiting.
    deployed = modal.Function.from_name(APP_NAME, 'keep_warm')
    call = deployed.spawn(gpu, expires_at)
    print(json.dumps({'app': APP_NAME, 'function_call_id': call.object_id,
                      'gpu': gpu, 'minutes': minutes,
                      'expires_at_unix': expires_at, 'pc_required': False}), flush=True)
