"""Measure authenticated cold HTTP readiness on the two allowlisted voice apps.

Stops only idle containers belonging to the selected app between samples.
No robot route changes, microphone access, model text, or credential output.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.request

from benchmark_voice_latency import private_output
from modal_voice_warm_policy import NoRedirect

ROOT = Path(__file__).resolve().parents[1]
TARGETS = {
    'baseline': ('esp32-voice-bridge-a10', 'https://stiener--esp32-voice-bridge-a10-bridge.us-east.modal.run'),
    'production': ('esp32-voice-bridge-a10', 'https://stiener--esp32-voice-bridge-a10-bridge.us-east.modal.run'),
    'snapshot': ('esp32-voice-snapshot-a10', 'https://stiener--esp32-voice-snapshot-a10-bridge.us-east.modal.run'),
}


def cli(*arguments):
    result = subprocess.run([sys.executable, '-X', 'utf8', '-m', 'modal', *arguments],
        capture_output=True, text=True, encoding='utf-8', timeout=45)
    if result.returncode:
        raise RuntimeError('modal_control_failed')
    return json.loads(result.stdout) if '--json' in arguments else None


def request_json(origin, path, headers):
    request = urllib.request.Request(origin + path, headers=headers)
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=300) as response:
        if response.status != 200:
            raise RuntimeError('probe_http_failed')
        raw = response.read(32769)
    if len(raw) > 32768:
        raise RuntimeError('probe_response_too_large')
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise RuntimeError('probe_response_invalid')
    return result


def empty_containers(app_id, app_name, function):
    # Provider counters may briefly retain our just-completed health request.
    # Wait for it to settle; never interrupt an ongoing robot conversation.
    settle = time.monotonic() + 15
    while function.get_current_stats().num_running_inputs:
        if time.monotonic() >= settle:
            raise RuntimeError('active_voice_requests_prevent_cold_probe')
        time.sleep(1)
    containers = cli('container', 'list', '--app-id', app_id, '--env', 'main', '--json')
    for row in containers:
        if (row.get('app_id') != app_id or row.get('app_name') != app_name or
                not re.fullmatch(r'ta-[A-Za-z0-9]{12,80}', row.get('container_id', ''))):
            raise RuntimeError('unexpected_container_identity')
        cli('container', 'stop', row['container_id'], '--yes')
    deadline = time.monotonic() + 45
    while True:
        current = cli('container', 'list', '--app-id', app_id, '--env', 'main', '--json')
        if not current:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError('container_did_not_stop')
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', choices=tuple(TARGETS), required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repeats', type=int, choices=range(1, 5), default=3)
    args = parser.parse_args()
    destination = private_output(args.output)
    for name in ('MODAL_TOKEN_ID', 'MODAL_TOKEN_SECRET'):
        os.environ.pop(name, None)
    os.environ.update(MODAL_PROFILE='esp32-companion', MODAL_ENVIRONMENT='main',
                      PYTHONUTF8='1', PYTHONIOENCODING='utf-8', NO_COLOR='1')
    import modal
    app_name, origin = TARGETS[args.target]
    apps = [row for row in cli('app', 'list', '--env', 'main', '--json')
            if row.get('description') == app_name and row.get('state') == 'deployed']
    if len(apps) != 1 or not re.fullmatch(r'ap-[A-Za-z0-9]{12,80}', apps[0].get('app_id', '')):
        raise RuntimeError('unique_deployed_app_required')
    app_id = apps[0]['app_id']
    function = modal.Function.from_name(app_name, 'bridge', environment_name='main')
    if function.get_web_url() != origin:
        raise RuntimeError('unexpected_deployed_origin')
    credentials = json.loads((ROOT / 'private/modal/proxy-token.json').read_text(encoding='utf-8-sig'))
    proxy = {key: credentials[key] for key in ('Modal-Key', 'Modal-Secret')}
    authorization = (ROOT / 'private/voice-bridge-token.txt').read_text(encoding='utf-8-sig').strip()
    report = {'schema_version': 1, 'target': args.target, 'origin': origin,
              'app_id': app_id, 'status': 'running', 'runs': []}
    try:
        for index in range(args.repeats):
            empty_containers(app_id, app_name, function)
            began = time.perf_counter()
            health = request_json(origin, '/health', proxy)
            ready_seconds = time.perf_counter() - began
            if health.get('ready') is not True or health.get('pipeline') != 'streaming_xtts_demon_tone':
                raise RuntimeError('voice_not_ready')
            runtime = request_json(origin, '/runtime', {**proxy, 'Authorization': 'Bearer ' + authorization})
            row = {'sample': index + 1, 'http_ready_seconds': ready_seconds,
                   'started_unix': time.time() - ready_seconds, 'runtime': runtime}
            report['runs'].append(row)
            (destination / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
            print(json.dumps({'target': args.target, 'sample': index + 1,
                              'http_ready_seconds': round(ready_seconds, 3),
                              'model_load_seconds': runtime.get('model_load_seconds'),
                              'startup_timings': runtime.get('startup_timings')}), flush=True)
        report['status'] = 'complete'
    except Exception as exc:
        report.update(status='failed', error_type=type(exc).__name__)
        raise
    finally:
        (destination / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('Cold-start probe failed: ' + type(exc).__name__, file=sys.stderr)
        raise SystemExit(1) from None
