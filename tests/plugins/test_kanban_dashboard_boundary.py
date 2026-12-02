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
import asyncio
import contextvars
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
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

posix_only = pytest.mark.skipif(os.name != "posix", reason="board server needs Unix sockets and peer uid")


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
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    from hermes_cli.plugins import get_plugin_manager
    get_plugin_manager()._discovered = True  # no on-disk plugins in the test home; skip discovery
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
            config = bs.BoardServerConfig(operator_uids=frozenset({me}), agent_uids=frozenset({AGENT_UID}), allow_root=(me == 0))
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
@posix_only
def test_agent_account_dashboard_overrides_are_refused(conn, board_server, api, move):
    tid = _running_card(conn)
    board_server(as_agent=True)
    resp = move(api, tid)
    assert resp.status_code == 403, resp.text
    assert "operator" in resp.json()["detail"]
    assert _status(conn, tid) == "running"


@posix_only
def test_agent_account_run_terminate_is_refused(conn, board_server, api):
    tid = _running_card(conn)
    run_id = kb._current_run_id(conn, tid)
    board_server(as_agent=True)
    resp = api.post(f"{API}/runs/{run_id}/terminate", json={"reason": "stop"})
    assert resp.status_code == 403, resp.text
    assert "operator" in resp.json()["detail"]
    assert _status(conn, tid) == "running"


@posix_only
def test_agent_account_bulk_override_reports_per_card(conn, board_server, api):
    a, b = _running_card(conn), _running_card(conn)
    board_server(as_agent=True)
    resp = api.post(f"{API}/tasks/bulk", json={"ids": [a, b], "archive": True})
    assert resp.status_code == 200
    results = resp.json()["results"]
    assert [r["ok"] for r in results] == [False, False]
    assert all("403" in r["error"] and "operator" in r["error"] for r in results)
    assert _status(conn, a) == _status(conn, b) == "running"


@posix_only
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


@pytest.mark.parametrize("status", ["done", "blocked", "scheduled", "review"])
@posix_only
def test_agent_account_ordinary_status_moves(conn, board_server, api, status):
    tid = kb.create_task(conn, title="ready", assignee="dev", triage=False)
    assert _status(conn, tid) == "ready"
    board_server(as_agent=True)
    resp = api.patch(f"{API}/tasks/{tid}", json={"status": status, "result": "finished"})
    assert resp.status_code == 200, resp.text
    assert _status(conn, tid) == status


@pytest.mark.parametrize("bulk", [False, True], ids=["patch", "bulk"])
@posix_only
def test_agent_account_can_archive_done_card(conn, board_server, api, bulk):
    tid = kb.create_task(conn, title="finished", assignee="dev", triage=False)
    assert kb.complete_task(conn, tid, result="finished")
    board_server(as_agent=True)
    resp = (api.post(f"{API}/tasks/bulk", json={"ids": [tid], "archive": True}) if bulk
            else api.patch(f"{API}/tasks/{tid}", json={"status": "archived"}))
    assert resp.status_code == 200, resp.text
    if bulk:
        assert resp.json()["results"][0]["ok"] is True
    assert _status(conn, tid) == "archived"


@posix_only
def test_agent_account_can_reassign_ready_card(conn, board_server, api):
    tid = kb.create_task(conn, title="ready", assignee="dev", triage=False)
    board_server(as_agent=True)
    resp = api.post(f"{API}/tasks/{tid}/reassign", json={"profile": "other", "reclaim_first": False})
    assert resp.status_code == 200, resp.text
    assert kb.get_task(conn, tid).assignee == "other"
    assert _status(conn, tid) == "ready"


@pytest.mark.parametrize("bulk", [False, True], ids=["reassign", "bulk-reassign"])
@posix_only
def test_agent_account_inherent_override_on_ready_card_is_refused(conn, board_server, api, bulk):
    tid = kb.create_task(conn, title="ready", assignee="dev", triage=False)
    board_server(as_agent=True)
    resp = (api.post(f"{API}/tasks/bulk", json={"ids": [tid], "assignee": "other", "reclaim_first": True})
            if bulk else api.post(f"{API}/tasks/{tid}/reassign", json={"profile": "other", "reclaim_first": True}))
    if bulk:
        assert resp.status_code == 200, resp.text
        result = resp.json()["results"][0]
        assert result["ok"] is False
        assert "403" in result["error"] and "operator" in result["error"]
    else:
        assert resp.status_code == 403, resp.text
        assert "operator" in resp.json()["detail"]
    assert kb.get_task(conn, tid).assignee == "dev"
    assert _status(conn, tid) == "ready"


@pytest.mark.parametrize("status", ["ready", "done", "blocked", "archived"])
@posix_only
def test_agent_account_review_overrides_are_refused(conn, board_server, api, status):
    tid = _review_card(conn)
    board_server(as_agent=True)
    resp = api.patch(f"{API}/tasks/{tid}", json={"status": status})
    assert resp.status_code == 403, resp.text
    assert "operator" in resp.json()["detail"]
    assert _status(conn, tid) == "review"


@pytest.mark.parametrize("protected", [None, "running", "review"])
@pytest.mark.parametrize("endpoint", ["parent", "child"])
@pytest.mark.parametrize("as_agent", [True, False], ids=["agent", "operator"])
@posix_only
def test_dashboard_unlink_respects_principal_and_both_tasks(
        conn, board_server, api, protected, endpoint, as_agent):
    parent = kb.create_task(conn, title="parent", triage=False)
    child = kb.create_task(conn, title="child", triage=False)
    kb.link_tasks(conn, parent, child)
    if protected:
        tid = parent if endpoint == "parent" else child
        # A linked task can change state after the link was created.
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (protected, tid))
        conn.commit()
    board_server(as_agent=as_agent)
    resp = api.delete(f"{API}/links", params={"parent_id": parent, "child_id": child})
    refused = as_agent and protected is not None
    assert resp.status_code == (403 if refused else 200), resp.text
    if refused:
        assert "operator" in resp.json()["detail"]
    else:
        assert resp.json()["ok"] is True
    # A refused unlink must preserve the dependency.
    assert bool(conn.execute("SELECT 1 FROM task_links WHERE parent_id = ? AND child_id = ?",
                             (parent, child)).fetchone()) is refused


@pytest.mark.parametrize("race", ["running", "review"])
@posix_only
def test_agent_status_race_is_refused_by_server(conn, board_server, api, plugin, monkeypatch, race):
    tid = kb.create_task(conn, title="ready", assignee="dev", triage=False)
    board_server(as_agent=True)
    write = route.write

    def racing_write(read_conn, verb, *args, **kwargs):
        assert verb == "complete_task" and kwargs["force"] is False
        with kbc.connect() as race_conn:
            assert kb.claim_task(race_conn, tid, claimer=kb._claimer_id(), spawning=True) is not None
            if race == "review":
                assert kb.request_review(race_conn, tid, summary="review", reviewer="orchestrator",
                                         expected_run_id=kb._current_run_id(race_conn, tid))
        return write(read_conn, verb, *args, **kwargs)

    monkeypatch.setattr(plugin._route, "write", racing_write)
    resp = api.patch(f"{API}/tasks/{tid}", json={"status": "done", "result": "x"})
    if race == "review":
        assert resp.status_code == 403 and "operator" in resp.json()["detail"]
    else:
        assert resp.status_code == 400 and "live worker claim" in resp.json()["detail"], resp.text
    assert _status(conn, tid) == race


@posix_only
def test_agent_account_operator_only_writes_are_refused(conn, board_server, api):
    tid = kb.create_task(conn, title="t", assignee="dev")
    att_id = kb.store_attachment_bytes(conn, tid, "a.txt", b"hello")
    board_server(as_agent=True)
    assert api.patch(f"{API}/tasks/{tid}", json={"reasoning_effort": "high"}).status_code == 403
    assert api.patch(f"{API}/tasks/{tid}", json={"model_override": "some-model"}).status_code == 403
    assert api.delete(f"{API}/attachments/{att_id}").status_code == 403
    assert kb.get_attachment(conn, att_id) is not None


@posix_only
def test_agent_account_attachment_upload_goes_through_the_server(conn, board_server, api):
    tid = kb.create_task(conn, title="t", assignee="dev")
    board_server(as_agent=True)
    resp = api.post(f"{API}/tasks/{tid}/attachments", files={"file": ("../notes.txt", b"bytes", "text/plain")})
    assert resp.status_code == 200, resp.text
    att = resp.json()["attachment"]
    assert att["filename"] == "notes.txt" and att["size"] == 5
    assert [a.filename for a in kb.list_attachments(conn, tid)] == ["notes.txt"]


@posix_only
def test_agent_account_review_card_is_refused(conn, board_server, api):
    tid = _review_card(conn)
    board_server(as_agent=True)
    resp = api.patch(f"{API}/tasks/{tid}", json={"assignee": "someone-else"})
    assert resp.status_code == 403, resp.text
    assert _status(conn, tid) == "review"


# --- the operator account: overrides work ---------------------------------------------------------------

@posix_only
def test_operator_account_dashboard_overrides_work(conn, board_server, api):
    done, reclaimed = _running_card(conn), _running_card(conn)
    board_server(as_agent=False)
    assert api.patch(f"{API}/tasks/{done}", json={"status": "done", "result": "shipped"}).status_code == 200
    assert api.post(f"{API}/tasks/{reclaimed}/reclaim", json={"reason": "stuck"}).status_code == 200
    assert _status(conn, done) == "done"
    assert _status(conn, reclaimed) != "running"


@pytest.mark.parametrize("action", ["blocked", "scheduled", "review", "archived", "terminate", "reassign", "reopen"])
@posix_only
def test_operator_account_other_overrides_work(conn, board_server, api, action):
    tid = _review_card(conn) if action == "reopen" else _running_card(conn)
    run_id = kb._current_run_id(conn, tid)
    board_server(as_agent=False)
    if action == "terminate":
        resp = api.post(f"{API}/runs/{run_id}/terminate", json={"reason": "stop"})
    elif action == "reassign":
        resp = api.post(f"{API}/tasks/{tid}/reassign", json={"profile": "other", "reclaim_first": True})
    else:
        resp = api.patch(f"{API}/tasks/{tid}", json={"status": "ready" if action == "reopen" else action})
    assert resp.status_code == 200, resp.text
    if action in ("terminate", "reassign"):
        assert _status(conn, tid) != "running"
    else:
        assert _status(conn, tid) == ("ready" if action == "reopen" else action)


@posix_only
def test_operator_account_reasoning_effort_and_model_override(conn, board_server, api):
    tid = kb.create_task(conn, title="t", assignee="dev")
    board_server(as_agent=False)
    assert api.patch(f"{API}/tasks/{tid}", json={"reasoning_effort": "high"}).status_code == 200
    assert kb.get_task(conn, tid).reasoning_effort == "high"


# --- writes the server has no verb for --------------------------------------------------------------------

@pytest.mark.parametrize("as_agent", [True, False], ids=["agent", "operator"])
@posix_only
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
@posix_only
def test_todo_to_ready_drag_promotes_through_the_server(conn, board_server, api, as_agent):
    tid = kb.create_task(conn, title="t", assignee="dev", triage=False)
    conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (tid,))
    conn.commit()
    board_server(as_agent=as_agent)
    resp = api.patch(f"{API}/tasks/{tid}", json={"status": "ready"})
    assert resp.status_code == 200, resp.text
    assert _status(conn, tid) == "ready"
    assert "promoted_manual" in {e.kind for e in kb.list_events(conn, tid)}


@posix_only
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

def _headless_page(tmp_path, monkeypatch):
    from hermes_cli import web_server
    monkeypatch.setattr(web_server, "WEB_DIST", tmp_path / "unbuilt")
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


@pytest.mark.parametrize("page", [_headless_page, _spa_page], ids=["headless", "spa"])
def test_session_token_is_never_served_without_sign_in(conn, tmp_path, monkeypatch, page):
    def render():
        return page(tmp_path, monkeypatch)
    web_server, resp = render()
    assert web_server._SESSION_TOKEN in resp.text  # no board server: unchanged
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", "/run/hermes-board/board.sock")
    monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", "41001")
    web_server, resp = render()
    assert web_server._SESSION_TOKEN not in resp.text
    monkeypatch.delenv("HERMES_KANBAN_BOARD_ACCOUNT")  # half-configured: still withheld
    web_server, resp = render()
    assert web_server._SESSION_TOKEN not in resp.text


@pytest.mark.parametrize("page", [_headless_page, _spa_page], ids=["headless", "spa"])
@pytest.mark.parametrize("config_state", ["yaml", "failed-read", "raised"])
def test_yaml_boundary_and_config_errors_withhold_token(conn, tmp_path, monkeypatch, page, config_state):
    from hermes_cli import config, web_server_dashboard

    # Check the ungated renderer first, so a page that never injects a token cannot pass.
    web_server, resp = page(tmp_path, monkeypatch)
    assert resp.status_code == 200
    assert web_server._SESSION_TOKEN in resp.text
    assert web_server_dashboard.kanban_board_server_configured() is False
    if config_state == "yaml":
        (Path(os.environ["HERMES_HOME"]) / "config.yaml").write_text(
            "kanban:\n  board_server:\n    socket: /run/hermes-board/board.sock\n    account: 41001\n",
            encoding="utf-8")
    elif config_state == "failed-read":
        monkeypatch.setattr(config, "load_config_readonly",
                            lambda: config.FailedConfigRead(error=OSError("unreadable config")))
    else:
        def fail_read():
            raise OSError("unreadable config")
        monkeypatch.setattr(config, "load_config_readonly", fail_read)
    assert not os.environ.get("HERMES_KANBAN_SOCKET")
    assert not os.environ.get("HERMES_KANBAN_BOARD_ACCOUNT")
    assert web_server_dashboard.kanban_board_server_configured() is True
    web_server, resp = page(tmp_path, monkeypatch)
    assert web_server._SESSION_TOKEN not in resp.text
    if page is _spa_page:
        assert resp.status_code == 200 and "spa" in resp.text
    else:
        assert resp.status_code == 404


def test_imports_and_boundary_detection_without_unix_stream_server(tmp_path):
    """Run before any boundary import, even on POSIX, to exercise the Windows import path."""
    root = Path(__file__).resolve().parents[2]
    script = textwrap.dedent("""\
        import importlib.util
        import os
        import socketserver
        import sys
        from pathlib import Path
        from unittest.mock import patch

        if hasattr(socketserver, "UnixStreamServer"):
            del socketserver.UnixStreamServer
        os.environ["HERMES_HOME"] = sys.argv[1]
        for key in ("HERMES_KANBAN_SOCKET", "HERMES_KANBAN_BOARD_ACCOUNT"):
            os.environ.pop(key, None)

        from hermes_cli import kanban_board_server, kanban_board_route, web_server_dashboard, config

        def load(name, path):
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            return module

        with patch.object(config, "load_config_readonly", return_value={}):
            plugin = load("kanban_windows_plugin_test", Path("plugins/kanban/dashboard/plugin_api.py"))
            load("kanban_windows_test_module", Path("tests/plugins/test_kanban_dashboard_boundary.py"))
            assert plugin.router is not None
            assert kanban_board_route.boundary() is None
            assert web_server_dashboard.kanban_board_server_configured() is False
        with patch.object(config, "load_config_readonly",
                          return_value=config.FailedConfigRead(error=OSError("unreadable"))):
            assert web_server_dashboard.kanban_board_server_configured() is True
        with patch.object(config, "load_config_readonly", side_effect=OSError("unreadable")):
            assert web_server_dashboard.kanban_board_server_configured() is True
        print("Windows boundary imports and detection passed")
    """)
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path)], cwd=root,
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Windows boundary imports and detection passed" in result.stdout


@pytest.mark.parametrize("first", ["latest", "poll"])
def test_event_tail_preserves_context_and_opens_boundary_db_readonly(conn, plugin, monkeypatch, tmp_path, first):
    from hermes_cli import config

    profile_home = Path(os.environ["HERMES_HOME"])
    (profile_home / "config.yaml").write_text(
        "kanban:\n  board_server:\n    socket: /run/hermes-board/board.sock\n    account: 41001\n", encoding="utf-8")
    default_home = tmp_path / "default-profile"
    default_home.mkdir()
    (default_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    home = contextvars.ContextVar("test_profile_home", default=default_home)
    scope = contextvars.ContextVar("test_event_scope", default="missing")
    monkeypatch.setattr(config, "load_config_readonly",
                        lambda: config.yaml.safe_load((home.get() / "config.yaml").read_text(encoding="utf-8")))
    monkeypatch.setattr(plugin, "kbc", types.SimpleNamespace(
        connect=lambda *a, **kw: pytest.fail("event tail opened a writable connection")))
    seen = []
    opened = []
    read_conn = plugin._read_conn

    def checked_read_conn(board=None):
        assert home.get() == profile_home
        assert plugin._boundary_on() is True
        db = read_conn(board=board)
        opened.append(scope.get())
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("UPDATE tasks SET title = title")
        return db

    monkeypatch.setattr(plugin, "_read_conn", checked_read_conn)
    for method in ("_latest", "_fetch", "_close"):
        original = getattr(plugin._EventTail, method)

        def observed(self, *args, original=original, method=method):
            seen.append((method, scope.get(), home.get()))
            return original(self, *args)

        monkeypatch.setattr(plugin._EventTail, method, observed)

    async def exercise():
        tail = plugin._EventTail(None)
        home_token = home.set(profile_home)
        scope_token = scope.set("latest" if first == "latest" else "poll")
        try:
            if first == "latest":
                cursor = await tail.latest()
                scope.set("poll")
                next_cursor, events = await tail.poll(cursor)
                assert next_cursor == cursor and events == []
            else:
                cursor, _events = await tail.poll(0)
                scope.set("latest")
                assert await tail.latest() == cursor
        finally:
            scope.set("shutdown")
            await tail.shutdown()
            scope.reset(scope_token)
            home.reset(home_token)
        assert tail._conn is None

    assert plugin._boundary_on() is False
    asyncio.run(exercise())
    assert opened == [first]
    expected = [("_latest", "latest"), ("_fetch", "poll")]
    if first == "poll":
        expected.reverse()
    assert seen == [(method, value, profile_home) for method, value in [*expected, ("_close", "shutdown")]]
    assert home.get() == default_home and scope.get() == "missing"


@pytest.mark.parametrize("boundary,principal,override,expected", [
    (False, None, False, True),
    (True, route.OPERATOR, False, True),
    (True, route.AGENT, True, True),
    (True, route.AGENT, False, False),
])
def test_dashboard_force_preserves_principal_semantics(conn, plugin, monkeypatch, boundary, principal, override, expected):
    monkeypatch.setattr(plugin, "_boundary_on", lambda: boundary)
    monkeypatch.setattr(route, "principal", lambda: principal)
    tid = kb.create_task(conn, title="ordinary", triage=False)
    assert plugin._dashboard_force(conn, "", tid, always_override=override) is expected


def test_dashboard_force_detects_pending_review_off_review_status(conn, plugin, monkeypatch):
    tid = kb.create_task(conn, title="review pending", triage=False)
    monkeypatch.setattr(plugin, "_boundary_on", lambda: True)
    monkeypatch.setattr(route, "principal", lambda: route.AGENT)
    monkeypatch.setattr(kb, "in_review_phase", lambda db, task_id: task_id == tid)
    assert plugin._dashboard_force(conn, "", tid) is True


# --- /kanban in a chat --------------------------------------------------------------------------------------

@posix_only
def test_slash_force_refusal_is_worded_for_the_person(conn, board_server):
    tid = _running_card(conn)
    board_server(as_agent=True)
    out = kc.run_slash(f"complete {tid} --force --result x")
    assert "operator's login" in out and "agent session" not in out
    assert _status(conn, tid) == "running"


@posix_only
def test_slash_review_phase_refusal_is_worded_for_the_person(conn, board_server):
    tid = _review_card(conn)
    board_server(as_agent=True)
    out = kc.run_slash(f"archive {tid}")
    assert "operator's login" in out and "agent session" not in out
    assert _status(conn, tid) == "review"


@posix_only
def test_slash_server_refusal_carries_the_hint(conn, board_server):
    tid = _review_card(conn)
    board_server(as_agent=True)
    out = kc.run_slash(f"assign {tid} other")
    assert "operator" in out and "operator's login" in out
    assert _status(conn, tid) == "review"
    assert kb.get_task(conn, tid).assignee == "orchestrator"


@posix_only
def test_slash_set_model_refusal_carries_the_hint(conn, board_server):
    tid = kb.create_task(conn, title="ready", triage=False)
    board_server(as_agent=True)
    out = kc.run_slash(f"set-model {tid} some-model")
    assert kc._SLASH_BOUNDARY_HINT in out
    assert kb.get_task(conn, tid).model_override is None


def test_slash_set_model_policy_refusal_is_not_swallowed(conn, monkeypatch):
    from hermes_cli.kanban_board_client import BoardPolicyError

    tid = kb.create_task(conn, title="ready", triage=False)

    def refused(*args, **kwargs):
        raise BoardPolicyError("PolicyRefused", "set_model_override needs the operator account")

    monkeypatch.setattr(route, "write", refused)
    assert kc._SLASH_BOUNDARY_HINT in kc.run_slash(f"set-model {tid} some-model")


@posix_only
def test_agent_shell_wording_is_unchanged(conn, board_server, capsys):
    tid = _running_card(conn)
    board_server(as_agent=True)
    import argparse
    wrap = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(wrap.add_subparsers(dest="_top"))
    rc = kc.kanban_command(wrap.parse_args(["kanban", "complete", tid, "--force", "--result", "x"]))
    err = capsys.readouterr().err
    assert rc != 0 and "agent session's shell" in err and "operator's login" not in err
