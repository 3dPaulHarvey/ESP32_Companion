"""Bounded cloud warm-window policy; stdlib only, no Modal account operations."""
from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request

GPU_TYPES = ('A10', 'L40S')
ORIGIN_ENV = {gpu: f'ESP32_MODAL_WARM_{gpu}_ORIGIN' for gpu in GPU_TYPES}
MAX_WINDOW_SECONDS = 1800
POLL_SECONDS = 20
MAX_FAILURES = 3
EXPECTED_PIPELINE = 'streaming_xtts_demon_tone'


def validate_origin(origin):
    if not isinstance(origin, str):
        raise ValueError('invalid_modal_bridge_origin')
    parsed = urllib.parse.urlsplit(origin)
    if (parsed.scheme != 'https' or parsed.username or parsed.password or
            parsed.port is not None or parsed.path or parsed.query or parsed.fragment or
            not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}(?:\.us-east)?\.modal\.run', parsed.hostname or '') or
            parsed.netloc != parsed.hostname):
        raise ValueError('invalid_modal_bridge_origin')
    return origin


def configured_origins(environment):
    origins = {gpu: validate_origin(environment[key]) for gpu, key in ORIGIN_ENV.items()
               if environment.get(key)}
    if not origins:
        raise ValueError('configure_observed_modal_bridge_origin_before_deploy')
    return origins


def make_expiry(minutes, now=None):
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes not in (15, 30):
        raise ValueError('warm_window_must_be_15_or_30_minutes')
    return int(time.time() if now is None else now) + minutes * 60


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        raise urllib.error.HTTPError(request.full_url, code, 'redirect_forbidden', headers, fp)


def fetch_health(origin, proxy_key, proxy_secret, timeout):
    """One allowlisted request; never forward private headers on redirects."""
    validate_origin(origin)
    if not proxy_key or not proxy_secret:
        raise ValueError('missing_modal_proxy_secret')
    request = urllib.request.Request(origin + '/health', headers={
        'Modal-Key': proxy_key, 'Modal-Secret': proxy_secret, 'Accept': 'application/json'})
    opener = urllib.request.build_opener(NoRedirect())
    with opener.open(request, timeout=timeout) as response:
        if response.status != 200:
            raise ValueError('health_not_ready')
        body = response.read(4097)
        if len(body) > 4096:
            raise ValueError('invalid_health_response')
        health = json.loads(body)
    if (not isinstance(health, dict) or health.get('ready') is not True or
            health.get('pipeline') != EXPECTED_PIPELINE):
        raise ValueError('health_not_ready')
    return True


def keep_warm(gpu, expires_at, origins, proxy_key, proxy_secret, *,
              wall=time.time, clock=time.monotonic, sleep=time.sleep,
              fetch=fetch_health, emit=print):
    """A failure cannot leave a persistent autoscaler override behind.

    This does not change min_containers, create schedules, or contact Gemini.
    Expiry is fixed before dispatch, so queueing/restarts cannot extend it.
    """
    if gpu not in GPU_TYPES or gpu not in origins:
        raise ValueError('unconfigured_modal_gpu')
    origin = validate_origin(origins[gpu])
    if isinstance(expires_at, bool) or not isinstance(expires_at, int):
        raise ValueError('invalid_warm_expiry')
    remaining = expires_at - wall()
    if not math.isfinite(remaining) or remaining > MAX_WINDOW_SECONDS:
        raise ValueError('warm_expiry_exceeds_30_minutes')
    result = {'gpu': gpu, 'expires_at_unix': expires_at, 'status': 'expired',
              'successful_probes': 0, 'failed_probes': 0,
              'ready_after_seconds': None, 'gemini_used': False,
              'autoscaler_changed': False}
    if remaining <= 0:
        result['status'] = 'expired_before_start'
        return result
    if not proxy_key or not proxy_secret:
        raise ValueError('missing_modal_proxy_secret')
    began = clock()
    deadline = began + remaining
    consecutive_failures = 0
    first_request = True
    while clock() < deadline:
        request_started = clock()
        # The initial probe may cold-load XTTS. Later failures are bounded more
        # tightly; no probe can run beyond the declared warm-window expiry.
        timeout = min(300 if first_request else 25, deadline - request_started)
        first_request = False
        try:
            fetch(origin, proxy_key, proxy_secret, timeout)
            consecutive_failures = 0
            result['successful_probes'] += 1
            if result['ready_after_seconds'] is None:
                result['ready_after_seconds'] = round(clock() - began, 3)
                emit(json.dumps({'event': 'warm_window_ready', 'gpu': gpu,
                                 'ready_after_seconds': result['ready_after_seconds'],
                                 'expires_at_unix': expires_at}))
        except Exception as exc:
            consecutive_failures += 1
            result['failed_probes'] += 1
            emit(json.dumps({'event': 'warm_probe_failed', 'gpu': gpu,
                             'error_type': type(exc).__name__,
                             'consecutive_failures': consecutive_failures}))
            if consecutive_failures >= MAX_FAILURES:
                result['status'] = 'stopped_after_failures'
                break
        wait = min(POLL_SECONDS, deadline - clock())
        if wait > 0:
            sleep(wait)
    result['elapsed_seconds'] = round(clock() - began, 3)
    emit(json.dumps({'event': 'warm_window_finished', **result}))
    return result
