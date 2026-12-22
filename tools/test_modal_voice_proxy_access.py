"""Scoped proxy control checks with fake CLI/HTTP; no Modal or GPU calls."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from modal_voice_proxy_access import (
    FIXED_A10_ORIGIN, MAX_RESPONSE_BYTES, NoRedirect, ProxyAccessError, VoiceProxyAccess,
)

KEY = 'wk-fixture-key-12345678'
SECRET = 'ws-fixture-secret-12345678'
TOKEN = {'token_id': KEY, 'name': 'esp32-companion-voice', 'scoped': True}


class FakeCli:
    def __init__(self, allowed=True, all_tokens=None, main_tokens=None):
        self.allowed = allowed
        self.all_tokens = [dict(TOKEN)] if all_tokens is None else all_tokens
        self.main_tokens = main_tokens
        self.calls = []
        self.apply_change = True

    def __call__(self, arguments, *, structured=False):
        self.calls.append((arguments, structured))
        if arguments == ['workspace', 'proxy-tokens', 'list', '--json']:
            return self.all_tokens
        if arguments == ['workspace', 'proxy-tokens', 'list', '--environment', 'main', '--json']:
            if self.main_tokens is not None:
                return self.main_tokens
            return [dict(TOKEN)] if self.allowed else []
        if arguments in (['workspace', 'proxy-tokens', 'allow', KEY, 'main'],
                         ['workspace', 'proxy-tokens', 'revoke', KEY, 'main']):
            if self.apply_change:
                self.allowed = arguments[2] == 'allow'
            return None
        raise AssertionError('Unexpected CLI arguments')


class Response:
    def __init__(self, status, body=b'', url=FIXED_A10_ORIGIN + '/health'):
        self.status, self.body, self.url = status, body, url
        self.read_sizes = []
        self.closed = False
    def getcode(self):
        return self.status
    def geturl(self):
        return self.url
    def read(self, size):
        self.read_sizes.append(size)
        return self.body[:size]
    def close(self):
        self.closed = True


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'proxy-token.json'
        self.write_credentials()

    def write_credentials(self, key=KEY, secret=SECRET):
        self.path.write_text(json.dumps({'Modal-Key': key, 'Modal-Secret': secret}), encoding='utf-8')

    def access(self, cli=None, **kwargs):
        return VoiceProxyAccess(cli if cli is not None else FakeCli(), credentials_path=self.path, **kwargs)

    def test_state_exposes_only_booleans_and_uses_pinned_main(self):
        for allowed in (False, True):
            cli = FakeCli(allowed)
            result = self.access(cli).state()
            self.assertEqual(result, {'scoped': True, 'allowed': allowed})
            self.assertNotIn(KEY, json.dumps(result))
            self.assertNotIn(SECRET, json.dumps(result))
            self.assertEqual(len(cli.calls), 2)
            self.assertTrue(all(structured for _, structured in cli.calls))

    def test_rejects_wrong_name_workspace_wide_duplicate_or_missing_token(self):
        cases = [[], [dict(TOKEN, name='another-token')], [dict(TOKEN, scoped=False)],
                 [dict(TOKEN, scoped='true')], [dict(TOKEN), dict(TOKEN)],
                 [dict(TOKEN, token_id='wk-unrelated-key')], 'invalid', [None]]
        for rows in cases:
            with self.subTest(rows=rows):
                cli = FakeCli(all_tokens=rows)
                with self.assertRaises(ProxyAccessError):
                    self.access(cli).revoke()
                self.assertTrue(all(args[2] == 'list' for args, _ in cli.calls))

    def test_main_inventory_must_also_have_unique_scoped_identity(self):
        for rows in ([dict(TOKEN), dict(TOKEN)], [dict(TOKEN, scoped=False)], [dict(TOKEN, name='wrong')]):
            with self.subTest(rows=rows), self.assertRaises(ProxyAccessError):
                self.access(FakeCli(main_tokens=rows)).state()

    def test_unrelated_tokens_are_not_selected_or_modified(self):
        unrelated = dict(TOKEN, token_id='wk-another-fixture', name='unrelated')
        cli = FakeCli(all_tokens=[unrelated, dict(TOKEN)], main_tokens=[unrelated])
        self.assertEqual(self.access(cli).state(), {'scoped': True, 'allowed': False})
        self.assertTrue(all(args[2] == 'list' for args, _ in cli.calls))

    def test_allow_and_revoke_are_verified_idempotent_and_pinned_to_main(self):
        cli = FakeCli(False)
        access = self.access(cli)
        self.assertEqual(access.allow(), {'scoped': True, 'allowed': True})
        self.assertEqual(access.allow(), {'scoped': True, 'allowed': True})
        self.assertEqual(access.revoke(), {'scoped': True, 'allowed': False})
        self.assertEqual(access.revoke(), {'scoped': True, 'allowed': False})
        mutations = [(args, structured) for args, structured in cli.calls if args[2] != 'list']
        self.assertEqual(mutations, [
            (['workspace', 'proxy-tokens', 'allow', KEY, 'main'], False),
            (['workspace', 'proxy-tokens', 'revoke', KEY, 'main'], False),
        ])

    def test_mutation_must_be_confirmed_and_cli_error_contents_are_suppressed(self):
        cli = FakeCli(False)
        cli.apply_change = False
        with self.assertRaises(ProxyAccessError):
            self.access(cli).allow()
        def failure(*_, **__):
            raise RuntimeError(KEY + ' ' + SECRET)
        with self.assertRaises(ProxyAccessError) as error:
            self.access(failure).state()
        self.assertNotIn(KEY, str(error.exception))
        self.assertNotIn(SECRET, str(error.exception))

    def test_credentials_must_be_bounded_visible_ascii_and_correct_kind(self):
        for key, secret in ((None, SECRET), ('ak-otherkind', SECRET), (KEY, 'as-otherkind'),
                            (KEY, 'ws-space bad'), (KEY, 'ws-line\nbreak'),
                            (KEY, 'ws-' + 'x' * 510), ('wk-\u2603invalid', SECRET)):
            with self.subTest(key=key, secret=secret):
                self.write_credentials(key, secret)
                with self.assertRaises(ProxyAccessError):
                    self.access()
        self.path.write_bytes(b'x' * 16385)
        with self.assertRaises(ProxyAccessError):
            self.access()

    def test_origin_cannot_be_overridden_or_contain_path_query_or_redirect_target(self):
        for origin in ('http://example.com', FIXED_A10_ORIGIN + '/', FIXED_A10_ORIGIN + '?x=1',
                       'https://stiener--esp32-voice-bridge-l40s-bridge.us-east.modal.run'):
            with self.subTest(origin=origin), self.assertRaises(ProxyAccessError):
                self.access(origin=origin)

    def test_blocked_probe_does_not_wake_when_metadata_still_allows_access(self):
        with patch('modal_voice_proxy_access.urllib.request.build_opener') as factory:
            self.assertFalse(self.access(FakeCli(True)).verify_blocked())
        factory.assert_not_called()

    def test_blocked_probe_accepts_only_401_403_with_fixed_https_and_bounded_body(self):
        for status in (200, 301, 302, 307, 308, 401, 403, 404, 429, 500):
            with self.subTest(status=status):
                response = Response(status, b'rejected')
                with patch('modal_voice_proxy_access.urllib.request.build_opener') as factory:
                    factory.return_value.open.return_value = response
                    result = self.access(FakeCli(False)).verify_blocked()
                self.assertEqual(result, status in (401, 403))
                handler = factory.call_args.args[0]
                self.assertIsInstance(handler, NoRedirect)
                args, kwargs = factory.return_value.open.call_args
                request = args[0]
                self.assertEqual(request.full_url, FIXED_A10_ORIGIN + '/health')
                self.assertEqual(request.get_method(), 'GET')
                self.assertEqual(request.get_header('Modal-key'), KEY)
                self.assertEqual(request.get_header('Modal-secret'), SECRET)
                self.assertEqual(kwargs, {'timeout': 5})
                self.assertTrue(response.closed)
                self.assertTrue(all(size == MAX_RESPONSE_BYTES + 1 for size in response.read_sizes))

    def test_http_error_authentication_codes_are_handled_but_other_errors_fail_closed(self):
        for status in (401, 403, 302, 404, 500):
            error = urllib.error.HTTPError(FIXED_A10_ORIGIN + '/health', status, 'private error', {}, io.BytesIO(b'rejected'))
            with self.subTest(status=status), patch('modal_voice_proxy_access.urllib.request.build_opener') as factory:
                factory.return_value.open.side_effect = error
                self.assertEqual(self.access(FakeCli(False)).verify_blocked(), status in (401, 403))
        for error in (TimeoutError(SECRET), urllib.error.URLError(SECRET)):
            with patch('modal_voice_proxy_access.urllib.request.build_opener') as factory:
                factory.return_value.open.side_effect = error
                self.assertFalse(self.access(FakeCli(False)).verify_blocked())

    def test_oversized_or_different_origin_response_is_not_proof(self):
        for response in (Response(401, b'x' * (MAX_RESPONSE_BYTES + 1)),
                         Response(403, url='https://untrusted.example/health')):
            with patch('modal_voice_proxy_access.urllib.request.build_opener') as factory:
                factory.return_value.open.return_value = response
                self.assertFalse(self.access(FakeCli(False)).verify_blocked())
            self.assertTrue(response.closed)

    def test_redirect_handler_never_constructs_an_authenticated_followup_request(self):
        request = urllib.request.Request(FIXED_A10_ORIGIN + '/health', headers={'Modal-Secret': SECRET})
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status), self.assertRaises(urllib.error.HTTPError) as error:
                NoRedirect().redirect_request(request, None, status, 'private error', {}, 'https://untrusted.example')
            self.assertEqual(error.exception.code, status)
            self.assertNotIn(SECRET, str(error.exception))


if __name__ == '__main__':
    unittest.main()
