"""Narrow access control for the existing scoped Modal voice proxy token.

The supplied CLI callable owns its pinned Modal profile and subprocess capture.
This module never prints token metadata, credentials, commands or raw errors.
Importing it performs no account or network operations.
"""
from __future__ import annotations

import json
from pathlib import Path
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
FIXED_A10_ORIGIN = 'https://stiener--esp32-voice-bridge-a10-bridge.us-east.modal.run'
TOKEN_NAME = 'esp32-companion-voice'
ENVIRONMENT = 'main'
MAX_CREDENTIAL_FILE_BYTES = 16384
MAX_RESPONSE_BYTES = 4096


class ProxyAccessError(Exception):
    """An operator-facing error that contains no account-supplied text."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        raise urllib.error.HTTPError(request.full_url, code, 'redirect_forbidden', headers, fp)


def _credentials(path):
    try:
        with Path(path).open('rb') as handle:
            raw = handle.read(MAX_CREDENTIAL_FILE_BYTES + 1)
        if len(raw) > MAX_CREDENTIAL_FILE_BYTES:
            raise ValueError('oversized')
        data = json.loads(raw.decode('utf-8-sig'))
        if not isinstance(data, dict):
            raise ValueError('invalid_shape')
        values = []
        for field, prefix in (('Modal-Key', 'wk-'), ('Modal-Secret', 'ws-')):
            value = data.get(field)
            if (not isinstance(value, str) or not 8 <= len(value) <= 512 or
                    not value.startswith(prefix) or
                    any(ord(character) < 33 or ord(character) > 126 for character in value)):
                raise ValueError('invalid_credential')
            values.append(value)
        return tuple(values)
    except Exception:
        raise ProxyAccessError('The private Modal voice proxy credential is missing or invalid.') from None


class VoiceProxyAccess:
    def __init__(self, cli_callable, origin=FIXED_A10_ORIGIN,
                 credentials_path=ROOT / 'private/modal/proxy-token.json'):
        if not callable(cli_callable) or origin != FIXED_A10_ORIGIN:
            raise ProxyAccessError('The Modal voice access target is not allowed.')
        self._cli = cli_callable
        self._origin = origin
        self._key, self._secret = _credentials(credentials_path)

    def _call(self, arguments, *, structured=False):
        try:
            return self._cli(arguments, structured=structured)
        except Exception:
            raise ProxyAccessError('The Modal voice access operation could not be confirmed.') from None

    def _matching(self, rows, *, required):
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ProxyAccessError('Modal returned an invalid proxy token inventory.')
        matches = [row for row in rows if row.get('token_id') == self._key]
        if len(matches) > 1 or required and len(matches) != 1:
            raise ProxyAccessError('The configured Modal voice proxy token could not be uniquely verified.')
        if not matches:
            return None
        row = matches[0]
        if row.get('name') != TOKEN_NAME or row.get('scoped') is not True:
            raise ProxyAccessError('The configured Modal voice proxy token is not the expected scoped token.')
        return row

    def state(self):
        """Read and verify identity plus main access; no GPU request is made."""
        all_tokens = self._call(['workspace', 'proxy-tokens', 'list', '--json'], structured=True)
        self._matching(all_tokens, required=True)
        main_tokens = self._call(
            ['workspace', 'proxy-tokens', 'list', '--environment', ENVIRONMENT, '--json'], structured=True)
        allowed = self._matching(main_tokens, required=False) is not None
        return {'scoped': True, 'allowed': allowed}

    def _change(self, allowed):
        before = self.state()
        if before['allowed'] is allowed:
            return before
        action = 'allow' if allowed else 'revoke'
        # Argument order is verified against the installed Modal CLI. The
        # caller captures subprocess output; credentials are never printed.
        self._call(['workspace', 'proxy-tokens', action, self._key, ENVIRONMENT])
        after = self.state()
        if after['allowed'] is not allowed:
            raise ProxyAccessError('Modal did not confirm the requested voice proxy access state.')
        return after

    def allow(self):
        """Restore only this verified token's main association."""
        return self._change(True)

    def revoke(self):
        """Remove only this verified token's main association; do not delete it."""
        return self._change(False)

    def verify_blocked(self):
        """Confirm rejection at the fixed HTTPS endpoint after metadata revocation.

        A successful response, redirect, absent endpoint, timeout or other error
        does not prove access is blocked. Do not send a potentially GPU-waking
        probe while metadata still shows access allowed.
        """
        response = None
        try:
            if self.state()['allowed']:
                return False
            url = self._origin + '/health'
            request = urllib.request.Request(url, headers={
                'Modal-Key': self._key, 'Modal-Secret': self._secret,
                'Accept': 'application/json'}, method='GET')
            opener = urllib.request.build_opener(NoRedirect())
            try:
                response = opener.open(request, timeout=5)
            except urllib.error.HTTPError as error:
                response = error
            if response.geturl() != url or response.getcode() not in (401, 403):
                return False
            return len(response.read(MAX_RESPONSE_BYTES + 1)) <= MAX_RESPONSE_BYTES
        except Exception:
            return False
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
