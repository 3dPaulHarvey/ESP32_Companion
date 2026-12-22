"""Explicit Modal voice image packaging, without defining or starting an app.

Importing this module does not build an image, load the voice model, or request
compute. Call ``build_image`` from the app that owns the deployment.
"""
from __future__ import annotations

from pathlib import Path
import sys

import modal

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / 'tools'
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

SECRET_NAME = 'esp32-companion-voice-bridge'
PUBLIC_MODULES = (
    'voice_bridge.py', 'voice_synthesis.py', 'voice_effects.py',
    'voice_stream_effects.py', 'voice_phrase_cache.py',
    'benchmark_voice_pipeline.py', 'benchmark_voice_latency.py',
    'modal_voice_runtime.py', 'modal_voice_app.py', 'modal_voice_image.py',
)
VENDOR_FILES = ('__init__.py', 'compat.py', 'demon_dsp.py', 'pitch_guard.py', 'LICENSE')


def build_image(*, extend=None):
    # Explicit files only: never mount the repository, private directory,
    # credential files, output recordings or an unrelated Dropbox tree.
    image = (modal.Image.debian_slim(python_version='3.12')
             .apt_install('build-essential', 'libsndfile1', 'ffmpeg')
             .pip_install('torch==2.7.1', 'torchaudio==2.7.1',
                          index_url='https://download.pytorch.org/whl/cu128')
             .pip_install('coqui-tts==0.24.2', 'transformers==4.42.4',
                          'numpy==1.26.4', 'soundfile==0.13.1', 'typer==0.12.5',
                          'typer-slim==0.12.5', 'click==8.1.8', 'aiohttp==3.14.5',
                          'pedalboard==0.9.24', 'pyworld==0.3.5')
             .env({'PYTHONPATH': '/root/tools', 'PYTHONUNBUFFERED': '1',
                   'HF_HUB_DISABLE_TELEMETRY': '1', 'HF_HUB_DISABLE_PROGRESS_BARS': '1',
                   'TOKENIZERS_PARALLELISM': 'false'}))
    if not modal.is_local():
        return image
    from preview_character_voice import load_profile
    profile_path = ROOT / 'private/characters/azmo/voice/voice_profile.json'
    _, references = load_profile(profile_path)
    image = image.add_local_file(TOOLS / 'preview_character_voice.py',
                                  '/root/tools/preview_character_voice.py', copy=True)
    # Public checkpoint files are fetched and verified in the CPU build, once;
    # cold GPU containers do not need a 2 GB download or private model uploads.
    image = image.run_commands(
        "python -c \"from pathlib import Path; from preview_character_voice import download_model; download_model(Path('/opt/xtts-v2'))\"")
    # Optional isolated experiments can add public weights and dependencies
    # here. No private voice material is present in any image build step.
    if extend is not None:
        image = extend(image)
    for name in PUBLIC_MODULES:
        image = image.add_local_file(TOOLS / name, '/root/tools/' + name)
    for name in VENDOR_FILES:
        path = TOOLS / 'azmo_effects_vendor' / name
        if not path.is_file():
            raise ValueError('missing_voice_vendor_file')
        image = image.add_local_file(path, '/root/tools/azmo_effects_vendor/' + name)
    image = image.add_local_file(profile_path, '/root/private/characters/azmo/voice/voice_profile.json')
    for reference in references:
        image = image.add_local_file(reference, '/root/' + reference.relative_to(ROOT).as_posix())
    return image
