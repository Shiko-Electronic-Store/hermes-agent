"""Model-metadata probes have a total wall-clock bound, not just per-op httpx timeouts.

Probes run inside requests (a new session resolves its context window through them), so a
``/models`` body that trickles in under the read timeout must not hold the caller.
"""
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import agent.model_metadata as mm
import agent.model_metadata_http as http


class _Trickle(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "1000000")
            self.end_headers()
            while not self.server.stop.is_set():
                self.wfile.write(b" ")
                self.wfile.flush()
                self.server.body_started.set()
                if self.server.stop.wait(0.1):
                    return
        except (BrokenPipeError, ConnectionResetError):
            pass


@pytest.fixture
def trickling_endpoint(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Trickle)
    server.stop = threading.Event()
    server.body_started = threading.Event()
    watchdog_expired = threading.Event()

    def release_stuck_probe():
        watchdog_expired.set()
        server.stop.set()

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    watchdog = threading.Timer(20, release_stuck_probe)
    monkeypatch.setattr(http, "TOTAL_DEADLINE_S", 0.5)
    server_thread.start()
    watchdog.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", server.body_started, watchdog_expired
    finally:
        watchdog.cancel()
        watchdog.join()
        server.stop.set()
        server.shutdown()
        server_thread.join()
        server.server_close()


def test_endpoint_models_probe_returns_while_response_is_incomplete(trickling_endpoint, monkeypatch):
    endpoint, body_started, watchdog_expired = trickling_endpoint
    monkeypatch.setattr(mm, "is_local_endpoint", lambda _url: False)  # remote shape: /models probes only
    started = time.monotonic()
    models = mm.fetch_endpoint_model_metadata(endpoint + "/v1", force_refresh=True)
    elapsed = time.monotonic() - started
    assert not watchdog_expired.is_set(), "probe held the caller until the watchdog released the response"
    assert body_started.is_set(), "the server never sent the first body byte"
    assert models == {}
    # The two half-second deadlines leave room for client setup on a busy runner.
    assert elapsed < 6.0, f"metadata probe held the caller for {elapsed:.2f}s"
