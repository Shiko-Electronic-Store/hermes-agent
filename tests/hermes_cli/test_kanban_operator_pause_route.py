"""Offline proof that only a verified browser pause uses the sticky transition."""
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from hermes_cli import browser_credential, kanban_db as kb, web_server
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd, kanban_operator_pause, webapp_sign_in
from hermes_cli.dashboard_auth import clear_providers, get_provider, register_provider, token_auth
from hermes_cli.dashboard_auth.cookies import SESSION_AT_COOKIE
from hermes_cli.dashboard_auth.routes import _reset_password_rate_limit
from plugins.dashboard_auth.basic import BasicAuthProvider, hash_password
from plugins.dashboard_auth.session_token import SessionTokenProvider
from tests.hermes_cli.native_gateway_client import native_desktop_client
from tests.hermes_cli.test_dashboard_token_auth import _NonInteractiveProvider

ORIGIN = "https://operator.example.test"
TASK_PATH = "/api/plugins/kanban/tasks/"
BROWSER_HEADERS = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}


@contextmanager
def operator_client(monkeypatch, home, *, surface="webapp", gated=True):
    """Use the actual mounted dashboard app and local provider; never inject proof."""
    for key, value in {
        "bound_host": "0.0.0.0", "bound_port": 9119, "auth_required": gated,
        "ui_surface": surface, "trusted_public_hosts": frozenset(),
        "listener_public_url": "", "webapp_home": home,
    }.items():
        monkeypatch.setattr(web_server.app.state, key, value, raising=False)
    monkeypatch.delenv("HERMES_DASHBOARD_PUBLIC_URL", raising=False)
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    clear_providers()
    register_provider(BasicAuthProvider(username="operator", password_hash=hash_password("unit-test-only"), secret=b"t" * 32))
    _reset_password_rate_limit()
    try:
        with TestClient(web_server.app, base_url=ORIGIN) as client:
            if gated:
                login = client.post("/auth/password-login", headers=BROWSER_HEADERS,
                                    json={"provider": "basic", "username": "operator", "password": "unit-test-only"})
                assert login.status_code == 200, login.text
            yield client
    finally:
        clear_providers()


@pytest.mark.parametrize("mode", [
    "verified", "refreshed", "mixed", "standalone", "no_origin", "foreign_origin", "off",
    "malformed", "warm_then_malformed", "bearer", "header", "deployment_cookie", "invalid_cookie", "bulk",
    "reassigned_session", "rotated_generation", "repeated",
    "native_bearer", "native_ticket", "service_principal", "ungated",
])
def test_dashboard_pause_uses_only_positive_browser_authority(tmp_path, monkeypatch, mode):
    config = "kanban:\n  operator_pause_immediate_stop: true\n"
    if mode == "off":
        config = "{}\n"
    if mode == "malformed":
        config = "kanban: [\n"
    (tmp_path / "config.yaml").write_text(config)
    surface = "dashboard" if mode == "standalone" else "webapp"
    with operator_client(monkeypatch, tmp_path, surface=surface, gated=mode != "ungated") as client:
        kb.init_db()
        conn = kbc.connect()
        try:
            tid = kb.create_task(conn, title="Offline pause regression", assignee="dev")
            payload: dict[str, Any] = {"status": "blocked", "block_reason": "test pause"}
            headers = BROWSER_HEADERS
            if mode == "refreshed":
                access_cookie, = (c for c in client.cookies.jar if SESSION_AT_COOKIE in c.name)
                client.cookies.delete(access_cookie.name, domain=access_cookie.domain, path=access_cookie.path)
            elif mode == "mixed":
                payload["assignee"] = "other"
            elif mode == "no_origin":
                headers = {}
                payload["operator_pause"] = True  # Unknown fields never grant authority.
            elif mode == "foreign_origin":
                headers = {"Origin": "https://other.example.test", "Sec-Fetch-Site": "cross-site"}
            elif mode in {"bearer", "header", "deployment_cookie", "invalid_cookie"}:
                token = "test-only-deployment-credential"
                register_provider(SessionTokenProvider(token=token))
                if mode in {"bearer", "header"}:
                    client.cookies.clear()
                    key = "Authorization" if mode == "bearer" else "X-Hermes-Session-Token"
                    headers = {**BROWSER_HEADERS, key: f"Bearer {token}" if mode == "bearer" else token}
                else:
                    for cookie in list(client.cookies.jar):
                        if SESSION_AT_COOKIE in cookie.name:
                            value = token if mode == "deployment_cookie" else "not-a-session"
                            client.cookies.set(cookie.name, value, domain=cookie.domain, path=cookie.path)
                        elif "session_rt" in cookie.name or "session_provider" in cookie.name:
                            client.cookies.delete(cookie.name, domain=cookie.domain, path=cookie.path)
            elif mode == "warm_then_malformed":
                first = client.patch(TASK_PATH + tid, json=payload, headers=headers)
                assert first.status_code == 200 and first.json()["task"]["block_kind"] == "needs_input"
                assert kb.unblock_task(conn, tid)
                # Use a distinct task: ordinary unblock intentionally retains historical kind.
                tid = kb.create_task(conn, title="After configuration corruption", assignee="dev")
                (tmp_path / "config.yaml").write_text("kanban: [\n")
            elif mode == "native_bearer":
                access_cookie, = (c for c in client.cookies.jar if SESSION_AT_COOKIE in c.name)
                provider = get_provider("basic")
                assert provider is not None and access_cookie.value is not None
                session = provider.verify_session(access_token=access_cookie.value)
                assert session is not None
                # Exercise the actual provider bearer gate with a grant from its native issuer.
                webapp_sign_in.gave_native_app(Request({"type": "http", "app": web_server.app}), session)
                client.cookies.clear()
                headers = {**BROWSER_HEADERS, "Authorization": f"Bearer {session.access_token}"}
            elif mode == "service_principal":
                monkeypatch.setattr(token_auth, "_token_routes", set())
                token_auth.register_token_route(TASK_PATH + tid)  # registration is fixture-only
                register_provider(_NonInteractiveProvider(secret="unit-test-service-only"))
                headers = {**BROWSER_HEADERS, "Authorization": "Bearer unit-test-service-only"}
            elif mode == "ungated":
                monkeypatch.setattr(web_server, "_SESSION_TOKEN", "unit-test-loopback-only")
                headers = {**BROWSER_HEADERS, "Authorization": "Bearer unit-test-loopback-only"}
            elif mode in {"reassigned_session", "rotated_generation"}:
                authorize = kb._operator_pause_authorized

                def after_gate(request):
                    # Simulate losing the verified object or rotating its native credential
                    # between middleware and the consuming route. Never install positive proof.
                    if mode == "reassigned_session":
                        request.state.session = replace(request.state.session)
                    else:
                        monkeypatch.setattr(browser_credential, "current", lambda: "new-test-generation")
                    return authorize(request)

                monkeypatch.setattr(kb, "_operator_pause_authorized", after_gate)
            elif mode == "repeated":
                for _ in range(kb.BLOCK_RECURRENCE_LIMIT):
                    interim = client.patch(TASK_PATH + tid, json=payload, headers=headers)
                    assert interim.status_code == 200 and interim.json()["task"]["status"] == "blocked"
                    assert kb.unblock_task(conn, tid)
            if mode == "bulk":
                response = client.post("/api/plugins/kanban/tasks/bulk", json={"ids": [tid], "status": "blocked"},
                                       headers=headers)
            elif mode == "native_ticket":
                with native_desktop_client(monkeypatch) as native:
                    response = native.patch(TASK_PATH + tid, json=payload)
            else:
                response = client.patch(TASK_PATH + tid, params={"operator_pause": "true"}, json=payload, headers=headers)
            task = kb.get_task(conn, tid)
            assert task is not None
            if mode == "refreshed":
                assert any(SESSION_AT_COOKIE in cookie.name for cookie in client.cookies.jar)
            refused = {"mixed": 400, "foreign_origin": 403, "invalid_cookie": 401}
            if mode in refused:
                assert response.status_code == refused[mode], response.text
                assert task.status == "ready" and task.assignee == "dev"
            else:
                assert response.status_code == 200, response.text
                assert task.status == "blocked"
                assert (task.block_kind == "needs_input") == (mode in {"verified", "refreshed", "repeated"})
        finally:
            conn.close()


@pytest.mark.parametrize("case", ["reused", "stale", "unverified", "remote", "unavailable", "matching"])
def test_pause_signal_fences_identity_without_real_os_calls(monkeypatch, case):
    events = []
    pid = 8675309  # never passed to a real OS function
    os_port = SimpleNamespace(getpid=lambda: 12, close=lambda fd: events.append(("close", fd)))

    def open_pidfd(target):
        assert target == pid
        events.append(("open", target))
        if case == "stale":
            raise ProcessLookupError
        return 9

    if case != "unavailable":
        os_port.pidfd_open = open_pidfd
    monkeypatch.setattr(kanban_operator_pause, "os", os_port)
    monkeypatch.setattr(kanban_operator_pause, "signal", SimpleNamespace(
        SIGKILL=9, pidfd_send_signal=lambda fd, sig: events.append(("signal", fd, sig))))
    monkeypatch.setattr(kbd, "_process_fingerprint", lambda target: "replacement" if case == "reused" else "original")
    kanban_operator_pause.signal_paused_worker(pid, "unverified" if case == "unverified" else "original",
                                               "remote:claim" if case == "remote" else "local:claim",
                                               host_prefix="local:")
    expected = {
        "unverified": [], "remote": [], "unavailable": [], "stale": [("open", pid)],
        "reused": [("open", pid), ("close", 9)],
        "matching": [("open", pid), ("signal", 9, 9), ("close", 9)],
    }
    assert events == expected[case]
