"""Read-only debug routes for the local memory service."""

from pathlib import Path

from . import guard, store


def state(system):
    with system._lock:
        return guard.scrub_output(store.debug_snapshot())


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
