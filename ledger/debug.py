"""Read-only debug routes for the local memory service."""

import os
from pathlib import Path
import re

from . import guard, store


_KEY = re.compile(r'\bsk-[A-Za-z0-9_-]{12,}\b')
_BEARER = re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/-]{8,}={0,2}')
_ASSIGNMENT = re.compile(r'(?i)\b(?:api[_ -]?key|access[_ -]?token|secret|password)\s*[:=]\s*[^\s,;]+')


def _hide_credentials(value, secrets):
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, '[redacted]')
        value = _KEY.sub('[redacted]', value)
        value = _BEARER.sub('[redacted]', value)
        return _ASSIGNMENT.sub('[redacted]', value)
    if isinstance(value, list):
        return [_hide_credentials(item, secrets) for item in value]
    if isinstance(value, dict):
        return {_hide_credentials(key, secrets): _hide_credentials(item, secrets)
                for key, item in value.items()}
    return value


def state(system):
    with system._lock:
        secrets = [value for name, value in os.environ.items()
                   if value and re.search(r'(?:KEY|TOKEN|SECRET|PASSWORD)', name, re.I)]
        return _hide_credentials(guard.scrub_output(store.debug_snapshot()), secrets)


def handle_get(handler, system):
    if handler.path == '/debug/state':
        handler._send(200, state(system))
        return True
    if handler.path == '/debug':
        body = Path(__file__).with_name('debug.html').read_bytes()
        handler.send_response(200)
        handler.send_header('Content-Type', 'text/html; charset=utf-8')
        handler.send_header('Content-Length', str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return True
    return False
