"""Expiry, destination and failure-boundary checks with a fake clock/network."""
import unittest
import urllib.error

from modal_voice_warm_policy import (NoRedirect, configured_origins,
                                     keep_warm, make_expiry, validate_origin)

ORIGIN = 'https://example--esp32-voice-bridge-a10-bridge.modal.run'


class Clock:
    def __init__(self):
        self.now = 1000.
    def read(self):
        return self.now
    def sleep(self, seconds):
        self.now += seconds


class WarmPolicyTests(unittest.TestCase):
    def test_only_explicit_https_modal_origins_are_allowed(self):
        self.assertEqual(validate_origin(ORIGIN), ORIGIN)
        self.assertEqual(validate_origin('https://stiener--esp32-voice-bridge-a10-bridge.us-east.modal.run'),
                         'https://stiener--esp32-voice-bridge-a10-bridge.us-east.modal.run')
        for origin in ('http://example.modal.run', 'https://example.modal.run/health',
                       'https://example.modal.run:444', 'https://example.modal.run?token=x',
                       'https://example.modal.run#x', 'https://user@example.modal.run',
                       'https://example.modal.run.attacker.test', 'https://127.0.0.1',
                       'https://EXAMPLE.modal.run', 'https://example.modal.run/'):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                validate_origin(origin)
        with self.assertRaises(ValueError):
            configured_origins({})
        self.assertEqual(configured_origins({'ESP32_MODAL_WARM_A10_ORIGIN': ORIGIN}), {'A10': ORIGIN})

    def test_client_duration_is_bounded_and_absolute(self):
        self.assertEqual(make_expiry(15, 1000.5), 1900)
        self.assertEqual(make_expiry(30, 1000.5), 2800)
        for value in (True, 0, 16, 31, 15.0, '15'):
            with self.assertRaises(ValueError):
                make_expiry(value)

    def test_expired_queued_job_never_contacts_gpu(self):
        timer = Clock()
        def forbidden(*_):
            self.fail('expired job tried to wake a GPU')
        result = keep_warm('A10', 999, {'A10': ORIGIN}, 'key', 'secret',
                           wall=timer.read, clock=timer.read, sleep=timer.sleep,
                           fetch=forbidden, emit=lambda _: None)
        self.assertEqual(result['status'], 'expired_before_start')

    def test_cold_start_counts_against_window_and_no_request_exceeds_expiry(self):
        timer = Clock()
        calls = []
        def fetch(origin, key, secret, timeout):
            calls.append((timer.now, timeout))
            timer.sleep(min(35, timeout))
        result = keep_warm('A10', 1065, {'A10': ORIGIN}, 'key', 'secret',
                           wall=timer.read, clock=timer.read, sleep=timer.sleep,
                           fetch=fetch, emit=lambda _: None)
        self.assertEqual(result['ready_after_seconds'], 35)
        self.assertEqual(calls, [(1000, 65), (1055, 10)])
        self.assertEqual(timer.now, 1065)
        self.assertEqual(result['status'], 'expired')

    def test_three_failures_stop_without_logging_exception_secrets(self):
        timer = Clock()
        output = []
        def fail(*_):
            raise RuntimeError('SECRET_PRIVATE_VALUE')
        result = keep_warm('A10', 1900, {'A10': ORIGIN}, 'key', 'secret',
                           wall=timer.read, clock=timer.read, sleep=timer.sleep,
                           fetch=fail, emit=output.append)
        self.assertEqual(result['status'], 'stopped_after_failures')
        self.assertEqual(result['failed_probes'], 3)
        self.assertLess(timer.now, 1900)
        self.assertNotIn('SECRET_PRIVATE_VALUE', ''.join(output))
        self.assertFalse(result['autoscaler_changed'])

    def test_bad_gpu_or_overlong_server_expiry_cannot_launch(self):
        timer = Clock()
        for gpu, expires_at in (('H100', 1900), ('L40S', 1900), ('A10', 2801), ('A10', True)):
            with self.subTest(gpu=gpu, expiry=expires_at), self.assertRaises(ValueError):
                keep_warm(gpu, expires_at, {'A10': ORIGIN}, 'key', 'secret',
                          wall=timer.read, clock=timer.read, sleep=timer.sleep)

    def test_redirects_are_rejected_before_credential_forwarding(self):
        from urllib.request import Request
        with self.assertRaises(urllib.error.HTTPError):
            NoRedirect().redirect_request(Request(ORIGIN + '/health'), None, 302,
                                           'redirect', {}, 'https://attacker.test')


if __name__ == '__main__':
    unittest.main()
