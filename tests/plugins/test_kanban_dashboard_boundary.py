"""The kanban dashboard and ``/kanban`` with a board server (boundary mode).

The dashboard reads the board DB read-only and sends every write to the board server, which decides
``force`` from the kernel-reported uid: as the agent account its overrides are refused (403), as the
operator account they work. Writes the server has no verb for are refused up front (403), and
``GET /`` never hands out the session token without sign-in.

The server runs in-process on a real Unix socket. CI has one uid, so the agent case patches what the
server's ``SO_PEERCRED`` lookup returns; the client's own check of the server uid stays real.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import threading
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban as kc
from hermes_cli import kanban_board_route as route
from hermes_cli import kanban_board_server as bs
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

AGENT_UID = 42001
OTHER_OPERATOR_UID = 41001
API = "/api/plugins/kanban"

pytestmark = pytest.mark.skipif(os.name != "posix", reason="boundary mode is POSIX only")


def _load_plugin():
    plugin_file = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_kanban_boundary_test", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_SESSION_ID", "HERMES_KANBAN_SOCKET",
                "HERMES_KANBAN_BOARD_ACCOUNT", "HERMES_DELEGATED_CHILD_CONTEXT", *bs.REFUSED_ENV_PINS):
        monkeypatch.delenv(var, raising=False)
    route._PRINCIPAL_CACHE.clear()
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as c:
        yield c
    route._PRINCIPAL_CACHE.clear()


@pytest.fixture
def board_server(conn, monkeypatch):
    """Start a board server and point this process at it. ``as_agent=True``: the server sees this
    process as the agent account (what ``SO_PEERCRED`` reports for it on a real host)."""
    folder = Path(tempfile.mkdtemp(prefix="kbd-", dir="/var/tmp"))
    folder.chmod(0o755)
    path = folder / "board.sock"
    started = []

    def start(*, as_agent: bool):
        me = os.getuid()
        if as_agent:
            config = bs.BoardServerConfig(operator_uids=frozenset({OTHER_OPERATOR_UID}),
                                          agent_uids=frozenset({AGENT_UID}))
            monkeypatch.setattr(bs, "peer_uid", lambda sock: AGENT_UID)
        else:
            config = bs.BoardServerConfig(operator_uids=frozenset({me}), agent_uids=frozenset({AGENT_UID}))
        ready, box = threading.Event(), []
        thread = threading.Thread(target=bs.serve, args=(config, path),
                                  kwargs={"ready": ready, "server_box": box}, daemon=True)
        thread.start()
        assert ready.wait(10)
        started.append((box[0], thread))
        monkeypatch.setenv("HERMES_KANBAN_SOCKET", str(path))
        monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", str(me))
        route._PRINCIPAL_CACHE.clear()
        return path

    yield start
    for srv, thread in started:
        srv.shutdown()
        thread.join(10)
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def plugin(conn):
    return _load_plugin()


@pytest.fixture
def api(plugin):
    app = FastAPI()
    app.include_router(plugin.router, prefix=API)
    return TestClient(app)


class _NoInit:
    """``kanban_db`` as the plugin sees it, minus ``init_db`` (the board server initializes the DB)."""

    def __getattr__(self, name):
        if name == "init_db":
            pytest.fail("init_db from the dashboard")
        return getattr(kb, name)


def _status(conn, tid):
    return conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0]


def _running_card(conn):
    tid = kb.create_task(conn, title="in flight", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    return tid


def _review_card(conn):
    tid = _running_card(conn)
    assert kb.request_review(conn, tid, summary="ready", reviewer="orchestrator",
                             expected_run_id=kb._current_run_id(conn, tid)) is True
    return tid


# --- the agent account: overrides refused, plain writes go through ------------------------------------

@pytest.mark.parametrize("move", [
    lambda api, tid: api.patch(f"{API}/tasks/{tid}", json={"status": "done", "result": "x"}),
    lambda api, tid: api.patch(f"{API}/tasks/{tid}", json={"status": "blocked"}),
    lambda api, tid: api.patch(f"{API}/tasks/{tid}", json={"status": "archived"}),
    lambda api, tid: api.post(f"{API}/tasks/{tid}/reclaim", json={"reason": "stuck"}),
    lambda api, tid: api.post(f"{API}/tasks/{tid}/reassign", json={"profile": "other", "reclaim_first": True}),
], ids=["done", "blocked", "archived", "reclaim", "reassign"])
def test_agent_account_dashboard_overrides_are_refused(conn, board_server, api, move):
    tid = _running_card(conn)
    board_server(as_agent=True)
    resp = move(api, tid)
    assert resp.status_code == 403, resp.text
    assert "operator" in resp.json()["detail"]
    assert _status(conn, tid) == "running"


def test_agent_account_run_terminate_is_refused(conn, board_server, api):
    tid = _running_card(conn)
    run_id = kb._current_run_id(conn, tid)
    board_server(as_agent=True)
    resp = api.post(f"{API}/runs/{run_id}/terminate", json={"reason": "stop"})
    assert resp.status_code == 403, resp.text
    assert _status(conn, tid) == "running"


def test_agent_account_bulk_override_reports_per_card(conn, board_server, api):
    a, b = _running_card(conn), _running_card(conn)
    board_server(as_agent=True)
    resp = api.post(f"{API}/tasks/bulk", json={"ids": [a, b], "archive": True})
    assert resp.status_code == 200
    results = resp.json()["results"]
    assert [r["ok"] for r in results] == [False, False]
    assert all("403" in r["error"] and "operator" in r["error"] for r in results)
    assert _status(conn, a) == _status(conn, b) == "running"


def test_agent_account_plain_writes_go_through_the_server(conn, board_server, api, plugin, monkeypatch):
    board_server(as_agent=True)
    # The dashboard opens nothing writable: every read connection is read-only, every write a request.
    # (The plugin's own module references only: the in-process server shares the real modules.)
    monkeypatch.setattr(plugin, "kbc", types.SimpleNamespace(
        connect=lambda *a, **k: pytest.fail("writable connection opened")))
    monkeypatch.setattr(plugin, "kanban_db", _NoInit())
    created = api.post(f"{API}/tasks", json={"title": "from the dashboard", "assignee": "dev"})
    assert created.status_code == 200, created.text
    tid = created.json()["task"]["id"]
    assert api.post(f"{API}/tasks/{tid}/comments", json={"body": "a note"}).status_code == 200
    assert api.patch(f"{API}/tasks/{tid}", json={"title": "  renamed  ", "body": "new body",
                                                  "priority": 3}).status_code == 200
    assert api.get(f"{API}/board").status_code == 200
    row = conn.execute("SELECT title, body, priority FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert tuple(row) == ("renamed", "new body", 3)
    assert [c.body for c in kb.list_comments(conn, tid)] == ["a note"]
    assert "edited" in {e.kind for e in kb.list_events(conn, tid)}


def test_agent_account_operator_only_writes_are_refused(conn, board_server, api):
    tid = kb.create_task(conn, title="t", assignee="dev")
    att_id = kb.store_attachment_bytes(conn, tid, "a.txt", b"hello")
    board_server(as_agent=True)
    assert api.patch(f"{API}/tasks/{tid}", json={"reasoning_effort": "high"}).status_code == 403
    assert api.patch(f"{API}/tasks/{tid}", json={"model_override": "some-model"}).status_code == 403
    assert api.delete(f"{API}/attachments/{att_id}").status_code == 403
    assert kb.get_attachment(conn, att_id) is not None


def test_agent_account_attachment_upload_goes_through_the_server(conn, board_server, api):
    tid = kb.create_task(conn, title="t", assignee="dev")
    board_server(as_agent=True)
    resp = api.post(f"{API}/tasks/{tid}/attachments", files={"file": ("../notes.txt", b"bytes", "text/plain")})
    assert resp.status_code == 200, resp.text
    att = resp.json()["attachment"]
    assert att["filename"] == "notes.txt" and att["size"] == 5
    assert [a.filename for a in kb.list_attachments(conn, tid)] == ["notes.txt"]


def test_agent_account_review_card_is_refused(conn, board_server, api):
    tid = _review_card(conn)
    board_server(as_agent=True)
    resp = api.patch(f"{API}/tasks/{tid}", json={"assignee": "someone-else"})
    assert resp.status_code == 403, resp.text
    assert _status(conn, tid) == "review"


# --- the operator account: overrides work ---------------------------------------------------------------

def test_operator_account_dashboard_overrides_work(conn, board_server, api):
    done, reclaimed = _running_card(conn), _running_card(conn)
    board_server(as_agent=False)
    assert api.patch(f"{API}/tasks/{done}", json={"status": "done", "result": "shipped"}).status_code == 200
    assert api.post(f"{API}/tasks/{reclaimed}/reclaim", json={"reason": "stuck"}).status_code == 200
    assert _status(conn, done) == "done"
    assert _status(conn, reclaimed) != "running"


def test_operator_account_reasoning_effort_and_model_override(conn, board_server, api):
    tid = kb.create_task(conn, title="t", assignee="dev")
    board_server(as_agent=False)
    assert api.patch(f"{API}/tasks/{tid}", json={"reasoning_effort": "high"}).status_code == 200
    assert kb.get_task(conn, tid).reasoning_effort == "high"


# --- writes the server has no verb for --------------------------------------------------------------------

@pytest.mark.parametrize("as_agent", [True, False], ids=["agent", "operator"])
def test_writes_without_a_server_verb_are_refused(conn, board_server, api, as_agent):
    tid = kb.create_task(conn, title="t")
    board_server(as_agent=as_agent)
    refused = [
        api.patch(f"{API}/tasks/{tid}", json={"status": "todo"}),  # direct status move
        api.delete(f"{API}/tasks/{tid}"),
        api.post(f"{API}/boards", json={"slug": "beta"}),
        api.post(f"{API}/boards/default/switch"),
        api.delete(f"{API}/boards/default"),
        api.post(f"{API}/tasks/{tid}/specify", json={}),
        api.post(f"{API}/tasks/{tid}/decompose", json={}),
    ]
    assert [r.status_code for r in refused] == [403] * len(refused), [r.text for r in refused]
    assert all("not available through the board server" in r.json()["detail"] for r in refused)
    assert kb.get_task(conn, tid) is not None
    assert not kb.board_exists("beta")
    # The dispatch nudge is a no-op: the board server dispatches on its own tick.
    nudge = api.post(f"{API}/dispatch")
    assert nudge.status_code == 200 and nudge.json()["skipped"] is True


@pytest.mark.parametrize("as_agent", [True, False], ids=["agent", "operator"])
def test_todo_to_ready_drag_promotes_through_the_server(conn, board_server, api, as_agent):
    tid = kb.create_task(conn, title="t", assignee="dev", triage=False)
    conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (tid,))
    conn.commit()
    board_server(as_agent=as_agent)
    resp = api.patch(f"{API}/tasks/{tid}", json={"status": "ready"})
    assert resp.status_code == 200, resp.text
    assert _status(conn, tid) == "ready"
    assert "promoted_manual" in {e.kind for e in kb.list_events(conn, tid)}


def test_server_rejected_upload_is_a_413_not_a_500(conn, board_server, api, monkeypatch):
    tid = kb.create_task(conn, title="t", assignee="dev")
    real = bs.BoardServerConfig
    monkeypatch.setattr(bs, "BoardServerConfig", lambda **kw: real(**kw, max_attachment_bytes=1024 * 1024))
    board_server(as_agent=True)
    resp = api.post(f"{API}/tasks/{tid}/attachments",
                    files={"file": ("big.bin", b"x" * (3 * 1024 * 1024), "application/octet-stream")})
    assert resp.status_code == 413, resp.text
    assert kb.list_attachments(conn, tid) == []


def test_without_a_board_server_nothing_changes(conn, api):
    tid = _running_card(conn)
    assert api.patch(f"{API}/tasks/{tid}", json={"status": "done", "result": "x"}).status_code == 200
    assert _status(conn, tid) == "done"
    other = kb.create_task(conn, title="t2")
    assert api.patch(f"{API}/tasks/{other}", json={"status": "todo"}).status_code == 200
    assert api.delete(f"{API}/tasks/{other}").status_code == 200


# --- the session token ---------------------------------------------------------------------------------------

def _headless_page(monkeypatch):
    from hermes_cli import web_server
    monkeypatch.setenv("HERMES_SERVE_HEADLESS", "1")
    spa = FastAPI()
    web_server.mount_spa(spa)
    return web_server, TestClient(spa).get("/")


def _spa_page(tmp_path, monkeypatch):
    from hermes_cli import web_server
    dist = tmp_path / "web_dist"
    (dist / "assets").mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<html><head></head><body>spa</body></html>", encoding="utf-8")
    monkeypatch.setattr(web_server, "WEB_DIST", dist)
    monkeypatch.delenv("HERMES_SERVE_HEADLESS", raising=False)
    spa = FastAPI()
    web_server.mount_spa(spa)
    return web_server, TestClient(spa).get("/")


@pytest.mark.parametrize("page", [_headless_page, lambda tmp, mp: _spa_page(tmp, mp)], ids=["headless", "spa"])
def test_session_token_is_never_served_without_sign_in(conn, tmp_path, monkeypatch, page):
    render = (lambda: page(monkeypatch)) if page is _headless_page else (lambda: page(tmp_path, monkeypatch))
    web_server, resp = render()
    assert web_server._SESSION_TOKEN in resp.text  # no board server: unchanged
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", "/run/hermes-board/board.sock")
    monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", str(os.getuid()))
    web_server, resp = render()
    assert web_server._SESSION_TOKEN not in resp.text
    monkeypatch.delenv("HERMES_KANBAN_BOARD_ACCOUNT")  # half-configured: still withheld
    web_server, resp = render()
    assert web_server._SESSION_TOKEN not in resp.text


# --- /kanban in a chat --------------------------------------------------------------------------------------

def test_slash_force_refusal_is_worded_for_the_person(conn, board_server):
    tid = _running_card(conn)
    board_server(as_agent=True)
    out = kc.run_slash(f"complete {tid} --force --result x")
    assert "operator's login" in out and "agent session" not in out
    assert _status(conn, tid) == "running"


def test_slash_review_phase_refusal_is_worded_for_the_person(conn, board_server):
    tid = _review_card(conn)
    board_server(as_agent=True)
    out = kc.run_slash(f"archive {tid}")
    assert "operator's login" in out and "agent session" not in out
    assert _status(conn, tid) == "review"


def test_slash_server_refusal_carries_the_hint(conn, board_server):
    tid = _running_card(conn)
    board_server(as_agent=True)
    out = kc.run_slash(f"reclaim {tid}")
    assert "operator" in out and "operator's login" in out
    assert _status(conn, tid) == "running"


def test_agent_shell_wording_is_unchanged(conn, board_server, capsys):
    tid = _running_card(conn)
    board_server(as_agent=True)
    import argparse
    wrap = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(wrap.add_subparsers(dest="_top"))
    rc = kc.kanban_command(wrap.parse_args(["kanban", "complete", tid, "--force", "--result", "x"]))
    err = capsys.readouterr().err
    assert rc != 0 and "agent session's shell" in err and "operator's login" not in err
