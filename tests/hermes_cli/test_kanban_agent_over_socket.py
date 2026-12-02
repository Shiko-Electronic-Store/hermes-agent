"""Agent side in boundary mode: a worker's kanban tools, its turn finalizer, its heartbeats and the
owner/worker attempt events go to the board server, proven by the run's token, never as direct writes.

The server runs in-process on a real Unix socket. CI has one uid, so the server's ``SO_PEERCRED`` uid
lookup is patched to the agent account; the peer pid stays real (this process). ``only_server_writes``
fails any board write transaction that does not run inside the server's request handler, so a write
that was not routed cannot pass for a routed one.
"""
from __future__ import annotations

import ast
import contextlib
import json
import os
import shutil
import tempfile
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_board_route as route
from hermes_cli import kanban_board_server as bs
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_worker_events as events

AGENT_UID = 42001
OPERATOR_UID = 41001

pytestmark = pytest.mark.skipif(os.name != "posix", reason="boundary mode is POSIX only")


@pytest.fixture
def home(tmp_path, monkeypatch):
    hermes = tmp_path / ".hermes"
    hermes.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_SESSION_ID", "HERMES_KANBAN_SOCKET",
                "HERMES_KANBAN_BOARD_ACCOUNT", "HERMES_KANBAN_BOUNDARY", "HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_KANBAN_CLAIM_LOCK",
                *bs.REFUSED_ENV_PINS):
        monkeypatch.delenv(var, raising=False)
    route._PRINCIPAL_CACHE.clear()
    from agent import kanban_run_token
    kanban_run_token.clear()
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    yield hermes
    kanban_run_token.clear()
    route._PRINCIPAL_CACHE.clear()


@pytest.fixture
def conn(home):
    with kbc.connect() as c:
        yield c


_IN_SERVER = threading.local()


@pytest.fixture
def board_server(conn, monkeypatch):
    """A board server for this test; this process is the agent account (patched SO_PEERCRED uid)."""
    folder = Path(tempfile.mkdtemp(prefix="kba-", dir="/var/tmp"))
    folder.chmod(0o755)
    path = folder / "board.sock"
    config = bs.BoardServerConfig(operator_uids=frozenset({OPERATOR_UID}), agent_uids=frozenset({AGENT_UID}))
    monkeypatch.setattr(bs, "peer_uid", lambda sock: AGENT_UID)
    real_handle = bs.BoardServer._handle

    def handle(self, *args, **kwargs):
        _IN_SERVER.on = True
        try:
            return real_handle(self, *args, **kwargs)
        finally:
            _IN_SERVER.on = False

    monkeypatch.setattr(bs.BoardServer, "_handle", handle)
    ready, box = threading.Event(), []
    thread = threading.Thread(target=bs.serve, args=(config, path),
                              kwargs={"ready": ready, "server_box": box}, daemon=True)
    thread.start()
    assert ready.wait(10)
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", str(path))
    monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", str(os.getuid()))
    route._PRINCIPAL_CACHE.clear()
    yield path
    box[0].shutdown()
    thread.join(10)
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def only_server_writes(monkeypatch):
    """Inside the block, any board write transaction outside the server's handler fails."""
    real = kbc.write_txn

    @contextlib.contextmanager
    def guarded(conn, *args, **kwargs):
        assert getattr(_IN_SERVER, "on", False), "a board write ran outside the board server"
        with real(conn, *args, **kwargs):
            yield

    @contextlib.contextmanager
    def block():
        monkeypatch.setattr(kbc, "write_txn", guarded)
        monkeypatch.setattr(kb, "write_txn", guarded)
        try:
            yield
        finally:
            monkeypatch.setattr(kbc, "write_txn", real)
            monkeypatch.setattr(kb, "write_txn", real)
    return block


def _row(conn, tid):
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()


def _actors(conn, tid):
    bs.ensure_tables(conn)
    return {r[0] for r in conn.execute(
        "SELECT a.actor FROM board_event_actors a JOIN task_events e ON e.id = a.event_id WHERE e.task_id = ?",
        (tid,))}


def _worker(conn, monkeypatch, *, with_token=True, review=False):
    """This process as the dispatcher's worker for a fresh card (an implementer run, or a review run)."""
    tid = kb.create_task(conn, title="work", assignee="test-worker")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    if review:
        assert kb.request_review(conn, tid, summary="ready", reviewer="test-worker",
                                 expected_run_id=kb._current_run_id(conn, tid)) is True
        assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    run_id = int(_row(conn, tid)["current_run_id"])
    token = bs.issue_run_token(conn, tid, run_id) if with_token else None
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", _row(conn, tid)["claim_lock"])
    from agent import kanban_run_token
    kanban_run_token.bind(tid, run_id, token)
    return tid, run_id, token


# --- the worker's tools ----------------------------------------------------------------------------------

def test_a_reviewer_completes_its_own_review_through_the_server(board_server, conn, monkeypatch,
                                                                only_server_writes):
    from tools import kanban_tools as kt
    tid, _run_id, _token = _worker(conn, monkeypatch, review=True)

    with only_server_writes():
        out = json.loads(kt._handle_complete({"summary": "reviewed: fine", "result": "approved"}))

    assert out.get("ok"), out
    assert _row(conn, tid)["status"] == "done"
    assert f"agent:{AGENT_UID}" in _actors(conn, tid)


def test_without_its_token_the_worker_cannot_end_its_review(board_server, conn, monkeypatch, only_server_writes):
    from tools import kanban_tools as kt
    tid, _run_id, _token = _worker(conn, monkeypatch, with_token=False, review=True)

    with only_server_writes():
        out = json.loads(kt._handle_complete({"summary": "reviewed: fine", "result": "approved"}))

    assert not out.get("ok") and _row(conn, tid)["status"] == "running"


@pytest.mark.parametrize("tool, args, status", [
    ("_handle_block", {"reason": "need the staging URL"}, "blocked"),
    ("_handle_request_review", {"summary": "please look"}, "review"),
])
def test_worker_lifecycle_tools_go_through_the_server(board_server, conn, monkeypatch, only_server_writes,
                                                      tool, args, status):
    from tools import kanban_tools as kt
    tid, _run_id, _token = _worker(conn, monkeypatch)

    with only_server_writes():
        out = json.loads(getattr(kt, tool)(dict(args)))

    assert out.get("ok"), out
    assert _row(conn, tid)["status"] == status


def test_worker_comment_heartbeat_and_attach_go_through_the_server(board_server, conn, monkeypatch,
                                                                   only_server_writes):
    from tools import kanban_tools as kt
    tid, _run_id, _token = _worker(conn, monkeypatch)
    conn.execute("UPDATE tasks SET claim_expires = 1 WHERE id = ?", (tid,))

    with only_server_writes():
        assert json.loads(kt._handle_comment({"task_id": tid, "body": "progress"})).get("ok")
        assert json.loads(kt._handle_heartbeat({"note": "alive"})).get("ok")

    assert [c.body for c in kb.list_comments(conn, tid)] == ["progress"]
    assert _row(conn, tid)["claim_expires"] > 1, "the claim was extended under the run's own lock"


def test_the_auto_heartbeat_and_pid_registration_use_the_token(board_server, conn, monkeypatch,
                                                               only_server_writes):
    from tools import kanban_tools as kt
    _tid, run_id, _token = _worker(conn, monkeypatch)
    monkeypatch.setattr(kt, "_auto_heartbeat_last_attempt", 0.0)

    with only_server_writes():
        assert kt.register_current_worker_from_env() is True
        assert kt.heartbeat_current_worker_from_env() is True

    assert conn.execute("SELECT worker_pid FROM task_runs WHERE id = ?", (run_id,)).fetchone()[0] == os.getpid()


def test_a_delegate_child_never_sends_the_token(board_server, conn, monkeypatch):
    from agent.delegation_context import non_dispatcher_owned_context
    from tools import kanban_tools as kt
    tid, _run_id, _token = _worker(conn, monkeypatch)
    spec = bs.VERBS["complete_task"]
    with non_dispatcher_owned_context():
        assert kt._own_run_token(spec, kb.complete_task, (tid,), {}) is None
    assert kt._own_run_token(spec, kb.complete_task, (tid,), {}) is not None
    assert kt._own_run_token(spec, kb.complete_task, ("t_other",), {}) is None


def test_every_board_write_in_the_tools_is_a_server_verb():
    """Static: a kernel call on ``conn`` in tools/kanban_tools.py is a registered verb or a known read."""
    reads = {"get_task", "list_tasks", "list_runs", "list_events", "list_comments", "list_comments_after",
             "list_attachments", "parent_ids", "child_ids", "unsatisfied_parents", "build_worker_context",
             "latest_run", "refuse_unowned_completion", "list_notify_subs", "task_graph_context",
             "goal_run_status", "latest_summary", "known_assignees"}
    names = {v.name for v in bs.VERBS.values()} | {"_record_task_failure", "write"}
    source = Path(__file__).resolve().parents[2] / "tools" / "kanban_tools.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    unknown = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args
                and isinstance(node.args[0], ast.Name) and node.args[0].id == "conn"):
            attr = node.func.attr
            if attr not in names and attr not in reads:
                unknown.add(attr)
    assert not unknown, f"unrouted board calls in kanban_tools: {sorted(unknown)}"


# --- turn finalizer ---------------------------------------------------------------------------------------

def test_the_budget_exhaustion_record_goes_through_the_server(board_server, conn, monkeypatch, only_server_writes):
    import logging
    from agent.turn_finalizer import _record_kanban_budget_exhausted
    tid, run_id, _token = _worker(conn, monkeypatch)

    with only_server_writes():
        _record_kanban_budget_exhausted(tid, 50, 50, logging.getLogger("test"))

    run = conn.execute("SELECT outcome, ended_at FROM task_runs WHERE id = ?", (run_id,)).fetchone()
    assert run[0] == "timed_out" and run[1] is not None


# --- attempt events (owner and worker) ---------------------------------------------------------------------

def _context(conn, tid, run_id):
    row = _row(conn, tid)
    return {"task_id": tid, "run_id": run_id, "claim_lock": row["claim_lock"], "board": "default",
            "db": str(kb.kanban_db_path(board="default"))}


def test_attempt_events_go_through_the_server_with_the_peer_pid(board_server, conn, monkeypatch,
                                                               only_server_writes):
    from gateway.session_kanban import _attempt_event
    tid, run_id, token = _worker(conn, monkeypatch)
    context = _context(conn, tid, run_id)

    with only_server_writes():
        assert _attempt_event("admit_owner", context, token, session_id="s1", request_id="r1",
                              owner_db="/x", pid=os.getpid()) == events.ADMITTED
        assert _attempt_event("admit_owner", context, token, session_id="s1", request_id="r1",
                              owner_db="/x", pid=os.getpid()) == events.ALREADY_ADMITTED
        bound = _attempt_event("bind_worker", context, token, pid=os.getpid(), started_at="fp")
        assert bound["status"] == "bound"
        assert _attempt_event("record_worker_result", context, token, pid=os.getpid(), exit_code=0,
                              last_output="done") is True
        assert _attempt_event("record_worker_lost", context, token, reason="gone", pid=123, bound=True) is True

    kinds = [r[0] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=? AND run_id=? ORDER BY id",
                                        (tid, run_id))]
    assert kinds[-4:] == ["owner_admitted", "worker_bound", "worker_result", "worker_lost"]
    bound_payload = json.loads(conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='worker_bound'", (tid,)).fetchone()[0])
    assert bound_payload["pid"] == os.getpid() and bound_payload["claim_lock"] == context["claim_lock"]


def test_an_agent_cannot_bind_another_process_or_name_the_claim(board_server, conn, monkeypatch):
    from gateway.session_kanban import _attempt_event
    from hermes_cli.kanban_board_client import BoardPolicyError
    tid, run_id, token = _worker(conn, monkeypatch)
    context = _context(conn, tid, run_id)

    with pytest.raises(BoardPolicyError, match="not the calling process"):
        _attempt_event("bind_worker", context, token, pid=1, started_at="fp")
    from hermes_cli.kanban_board_client import BoardClient
    client = BoardClient(board_server, expected_server_uid=os.getuid())
    with pytest.raises(BoardPolicyError, match="come from the run token"):
        client.call("bind_worker", tid, board="default", run_token=token, claim_lock="forged", started_at="fp")
    with pytest.raises(BoardPolicyError):
        client.call("record_worker_lost", tid, board="default", reason="x")  # no token
    assert conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='worker_bound'",
                        (tid,)).fetchone()[0] == 0


def test_attempt_events_stay_in_process_without_a_board_server(conn, monkeypatch):
    from gateway.session_kanban import _attempt_event
    tid, run_id, _token = _worker(conn, monkeypatch, with_token=False)
    context = _context(conn, tid, run_id)

    assert _attempt_event("admit_owner", context, None, session_id="s", request_id="r", owner_db="/x",
                          pid=os.getpid()) == events.ADMITTED
    assert _attempt_event("bind_worker", context, None, pid=os.getpid(), started_at="fp")["status"] == "bound"
    other = {**context, "claim_lock": "someone-else"}
    assert _attempt_event("record_worker_result", other, None, pid=os.getpid(), exit_code=0) is False


# --- token transport ---------------------------------------------------------------------------------------

def test_the_bootstrap_frame_carries_the_token_beside_the_policy():
    from types import SimpleNamespace
    from agent import kanban_run_token
    from gateway.session_managed_worker import _kanban_run_token_field
    context = {"board": "default", "task_id": "t1", "run_id": 7}
    policy = SimpleNamespace(kanban_json=json.dumps(context))
    assert _kanban_run_token_field(policy) == {}
    kanban_run_token.remember("default", "t1", 7, "tok")
    try:
        assert _kanban_run_token_field(policy) == {"kanban_run_token": "tok"}
        assert "tok" not in policy.kanban_json
    finally:
        kanban_run_token.clear()


@pytest.mark.parametrize("kanban_json", [
    None, "", "{", "null", "[]", '["legacy"]', '"legacy"', "1", "true", {},
    '{"task_id": "t1", "run_id": 7}',
    '{"board": "default", "run_id": 7}',
    '{"board": "default", "task_id": "t1"}',
    '{"board": "", "task_id": "t1", "run_id": 7}',
    '{"board": "default", "task_id": "t1", "run_id": null}',
    '{"board": "default", "task_id": "t1", "run_id": []}',
    '{"board": "default", "task_id": "t1", "run_id": "bad"}',
])
def test_bootstrap_token_field_ignores_legacy_or_malformed_context(kanban_json):
    from types import SimpleNamespace
    from gateway.session_managed_worker import _kanban_run_token_field

    assert _kanban_run_token_field(SimpleNamespace(kanban_json=kanban_json)) == {}


def test_the_worker_accepts_and_keeps_the_token_in_memory(monkeypatch):
    from agent import kanban_run_token
    from agent.managed_worker import BOOTSTRAP_FIELDS
    import agent.managed_worker as mw
    assert "kanban_run_token" not in BOOTSTRAP_FIELDS
    source = Path(mw.__file__).read_text(encoding="utf-8")
    assert "'kanban_run_token'" in source
    kanban_run_token.bind("t1", 3, "tok-9f3a7c1e5d")
    try:
        assert kanban_run_token.for_task("t1") == "tok-9f3a7c1e5d"
        assert kanban_run_token.for_task("t2") is None
        assert "tok-9f3a7c1e5d" not in "".join(os.environ.values())
    finally:
        kanban_run_token.clear()


def test_the_kanban_run_contract_accepts_a_token():
    from tui_gateway.contracts.canonical import KanbanRunParams
    assert "run_token" in KanbanRunParams.model_fields if hasattr(KanbanRunParams, "model_fields") \
        else "run_token" in KanbanRunParams.__annotations__


def test_the_board_server_settings_survive_the_multiplex_env_scrub(monkeypatch, tmp_path):
    """A secondary profile's managed worker gets a scrubbed env; boundary mode must survive it (or be
    configured in the profile's config.yaml)."""
    from tools.environments.local import build_subprocess_env, strip_launch_profile_env
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", "/run/hermes-board/board.sock")
    monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", "hermes-board")
    env = build_subprocess_env(base=strip_launch_profile_env(os.environ.copy(), tmp_path), scrub_secrets=True)
    assert env.get("HERMES_KANBAN_SOCKET") == "/run/hermes-board/board.sock"
    assert env.get("HERMES_KANBAN_BOARD_ACCOUNT") == "hermes-board"


# --- Codex ---------------------------------------------------------------------------------------------

def test_a_codex_worker_gets_no_writable_kanban_root_with_a_board_server(monkeypatch):
    import subprocess
    from agent.transports import codex_app_server as cas
    captured = {}

    class FakePopen:
        def __init__(self, cmd, *args, **kwargs):
            captured["cmd"] = list(cmd)
            self.stdin = self.stdout = self.stderr = None
            self.pid, self.returncode = 1, None

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setenv("HOME", "/users/alice")
    monkeypatch.setenv("HERMES_HOME", "/users/alice/.hermes")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_smoke")
    monkeypatch.setenv("HERMES_KANBAN_DB", "/users/alice/.hermes/kanban/boards/smoke/kanban.db")
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", "/run/hermes-board/board.sock")
    monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", str(os.getuid()))

    client = cas.CodexAppServerClient(codex_bin="codex")
    client._closed = True

    cmd = captured["cmd"]
    assert 'sandbox_mode="workspace-write"' in cmd
    assert not any("writable_roots" in part for part in cmd)


# --- review follow-ups ---------------------------------------------------------------------------------

def test_the_worker_result_is_recorded_after_the_worker_ends_its_own_run(board_server, conn, monkeypatch):
    from gateway.session_kanban import _attempt_event
    from tools import kanban_tools as kt
    tid, run_id, token = _worker(conn, monkeypatch)
    context = _context(conn, tid, run_id)
    assert _attempt_event("bind_worker", context, token, pid=os.getpid(), started_at=None)["status"] == "bound"
    assert json.loads(kt._handle_complete({"summary": "built it", "result": "done"})).get("ok")
    assert _row(conn, tid)["current_run_id"] is None

    assert _attempt_event("record_worker_result", context, token, pid=os.getpid(), exit_code=0,
                          last_output="ok") is True

    payload = json.loads(conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='worker_result'",
                                      (tid,)).fetchone()[0])
    assert payload["exit_code"] == 0 and payload["pid"] == os.getpid()


def test_a_moved_claim_reads_as_stale_not_as_an_error(board_server, conn, monkeypatch):
    from gateway.session_kanban import _attempt_event
    tid, run_id, token = _worker(conn, monkeypatch)
    context = _context(conn, tid, run_id)
    assert kb.reclaim_task(conn, tid, force=True) is True  # the operator took the card back

    assert _attempt_event("admit_owner", context, token, session_id="s", request_id="r", owner_db="/x",
                          pid=os.getpid()) == events.STALE
    assert _attempt_event("bind_worker", context, token, pid=os.getpid(), started_at=None)["status"] == events.STALE


def test_liveness_identity_comes_from_the_server(board_server, conn, monkeypatch):
    from gateway.session_kanban import _attempt_event
    from hermes_cli.kanban_db_dispatch import _process_fingerprint
    tid, run_id, token = _worker(conn, monkeypatch)
    context = _context(conn, tid, run_id)

    _attempt_event("admit_owner", context, token, session_id="s", request_id="r", owner_db="/x",
                   pid=os.getpid(), birth=123.0)
    _attempt_event("bind_worker", context, token, pid=os.getpid(), started_at="forged")

    def payload(kind):
        return json.loads(conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind=?",
                                       (tid, kind)).fetchone()[0])
    assert payload("worker_bound")["started_at"] == _process_fingerprint(os.getpid())
    assert payload("owner_admitted")["birth"] != 123.0


def test_claim_heartbeats_keep_the_ttl_the_run_was_claimed_with(board_server, conn, monkeypatch):
    import time
    from tools import kanban_tools as kt
    tid = kb.create_task(conn, title="long", assignee="test-worker")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id(), ttl_seconds=5000) is not None
    run_id = int(_row(conn, tid)["current_run_id"])
    token = bs.issue_run_token(conn, tid, run_id)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    from agent import kanban_run_token
    kanban_run_token.bind(tid, run_id, token)

    assert json.loads(kt._handle_heartbeat({"note": "alive"})).get("ok")

    assert _row(conn, tid)["claim_expires"] >= int(time.time()) + 4000


def test_an_explicit_board_in_a_tool_stays_on_the_workers_pinned_board(board_server, conn, monkeypatch):
    from hermes_cli import kanban_db_boards as kbb
    from tools import kanban_tools as kt
    kbb.create_board("other")
    tid, _run_id, _token = _worker(conn, monkeypatch)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path(board="default")))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")

    out = json.loads(kt._handle_comment({"task_id": tid, "body": "pinned", "board": "other"}))

    assert out.get("ok"), out
    assert [c.body for c in kb.list_comments(conn, tid)] == ["pinned"]


def test_the_gateway_keeps_only_each_cards_latest_token():
    from agent import kanban_run_token
    try:
        kanban_run_token.remember("default", "t1", 1, "a")
        kanban_run_token.remember("default", "t1", 2, "b")
        kanban_run_token.remember("default", "t2", 1, "c")
        assert kanban_run_token.recall("default", "t1", 1) is None
        assert kanban_run_token.recall("default", "t1", 2) == "b"
        assert kanban_run_token.recall("default", "t2", 1) == "c"
    finally:
        kanban_run_token.clear()


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_the_workers_stdin_cannot_be_reopened_through_proc(monkeypatch):
    """A same-uid process can reopen a pipe through /proc/<pid>/fd/N and read the bootstrap frame
    first; a socketpair cannot be reopened that way."""
    import subprocess
    import sys
    from gateway import session_managed_worker as smw
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", "/run/hermes-board/board.sock")
    monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", str(os.getuid()))
    process = smw._popen_worker([sys.executable, "-c", "import sys; print(sys.stdin.buffer.readline().decode().strip())"],
                                stdout=subprocess.PIPE)
    try:
        with pytest.raises(OSError):
            os.open(f"/proc/{os.getpid()}/fd/{process.stdin.fileno()}", os.O_RDONLY)
        process.stdin.write(b'{"kanban_run_token":"x"}\n')
        process.stdin.close()
        assert process.stdout.read().decode().strip() == '{"kanban_run_token":"x"}'
    finally:
        process.wait(10)
    monkeypatch.delenv("HERMES_KANBAN_SOCKET")
    monkeypatch.delenv("HERMES_KANBAN_BOARD_ACCOUNT")
    assert smw._worker_stdin() == (subprocess.PIPE, None, None)


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc")
def test_a_boundary_worker_is_not_readable_by_its_own_uid(tmp_path):
    """Once protected, a same-uid process cannot read the worker's environ (or memory); the
    /proc/<pid>/stat fields the owner's liveness checks use stay readable."""
    import subprocess
    import sys
    script = ("import time, sys; from agent.kanban_run_token import protect_process_if_boundary; "
              "protect_process_if_boundary(); print('ready', flush=True); time.sleep(30)")
    env = {**os.environ, "HERMES_KANBAN_SOCKET": "/run/x.sock", "HERMES_KANBAN_BOARD_ACCOUNT": str(os.getuid())}
    child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, env=env,
                             cwd=str(Path(__file__).resolve().parents[2]))
    try:
        assert child.stdout.readline().strip() == b"ready"
        with pytest.raises(PermissionError):
            Path(f"/proc/{child.pid}/environ").read_bytes()
        assert Path(f"/proc/{child.pid}/stat").read_text()
    finally:
        child.kill()
        child.wait(10)


# --- fail-closed memory protection -------------------------------------------------------------------

@pytest.mark.parametrize("failure", ["set_denied", "set_nonzero", "get_dumpable", "get_denied", "load", "call"])
def test_bind_fails_closed_without_disclosing_the_token(monkeypatch, failure):
    import ctypes
    import sys
    from types import SimpleNamespace
    from agent import kanban_run_token as tokens
    secret = "private-run-capability"
    tokens.clear()
    monkeypatch.setattr(sys, "platform", "linux")
    calls = []

    def prctl(*args):
        calls.append(args)
        assert tokens._OWN is None  # bind holds the lock while hardening.
        if failure == "call":
            raise OSError(secret)
        return {4: -1 if failure == "set_denied" else 1 if failure == "set_nonzero" else 0,
                3: -1 if failure == "get_denied" else 1}[args[0]]

    def load(*args, **kwargs):
        if failure == "load":
            raise OSError(secret)
        return SimpleNamespace(prctl=prctl)

    monkeypatch.setattr(ctypes, "CDLL", load)
    try:
        with pytest.raises(RuntimeError) as caught:
            tokens.bind("t1", 7, secret)
        assert secret not in str(caught.value)
        assert caught.value.__suppress_context__
        assert tokens.for_task("t1") is None
        if failure in ("get_dumpable", "get_denied"):
            assert calls == [(4, 0, 0, 0, 0), (3, 0, 0, 0, 0)]
    finally:
        tokens.clear()


def test_bind_verifies_hardening_before_replacing_an_existing_token(monkeypatch):
    from agent import kanban_run_token as tokens
    tokens.clear()
    monkeypatch.setattr(tokens, "_not_dumpable", lambda: None)
    tokens.bind("t1", 1, "previous")

    def refused():
        assert tokens._OWN is None
        raise RuntimeError("protection refused")

    monkeypatch.setattr(tokens, "_not_dumpable", refused)
    try:
        with pytest.raises(RuntimeError):
            tokens.bind("t1", 2, "new")
        assert tokens.for_task("t1") is None
    finally:
        tokens.clear()


@pytest.mark.parametrize("refused", [False, True])
def test_remember_hardens_before_storing_a_token(monkeypatch, refused):
    from agent import kanban_run_token as tokens
    tokens.clear()
    calls = []

    def harden():
        assert tokens.recall("default", "t1", 1) is None
        calls.append("protected")
        if refused:
            raise RuntimeError("protection refused")

    monkeypatch.setattr(tokens, "_not_dumpable", harden)
    try:
        if refused:
            with pytest.raises(RuntimeError):
                tokens.remember("default", "t1", 1, "secret")
            assert tokens.recall("default", "t1", 1) is None
        else:
            tokens.remember("default", "t1", 1, "secret")
            assert tokens.recall("default", "t1", 1) == "secret"
        assert calls == ["protected"]
        tokens.remember("default", "t2", 2, None)
        tokens.remember("default", "t2", 2, "")
        assert calls == ["protected"]
    finally:
        tokens.clear()


def test_successful_linux_hardening_checks_both_prctl_operations(monkeypatch):
    import ctypes
    import sys
    from types import SimpleNamespace
    from agent import kanban_run_token as tokens
    calls = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **kw: SimpleNamespace(
        prctl=lambda *args: calls.append(args) or 0))
    tokens._not_dumpable()
    assert calls == [(4, 0, 0, 0, 0), (3, 0, 0, 0, 0)]


@pytest.mark.parametrize("pin", ["HERMES_KANBAN_SOCKET", "HERMES_KANBAN_BOARD_ACCOUNT", "HERMES_KANBAN_BOUNDARY"])
def test_any_boundary_pin_hardens_before_config_is_available(home, monkeypatch, pin):
    from agent import kanban_run_token as tokens
    protected = []
    monkeypatch.setenv(pin, "1")
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: pytest.fail("explicit pin must protect without config"))
    monkeypatch.setattr(tokens, "_not_dumpable", lambda: protected.append(True))
    tokens.protect_process_if_boundary()
    assert protected == [True]


@pytest.mark.parametrize("refused", [False, True])
def test_yaml_only_worker_is_protected_before_bootstrap_decoding(home, monkeypatch, refused):
    from types import SimpleNamespace
    from agent import managed_worker as mw, kanban_run_token as tokens
    (home / "config.yaml").write_text(
        f"kanban:\n  board_server:\n    socket: /run/board.sock\n    account: {os.getuid()}\n", encoding="utf-8")
    assert "HERMES_KANBAN_SOCKET" not in os.environ
    order = []

    def harden():
        order.append("protect")
        if refused:
            raise RuntimeError("protection refused")

    monkeypatch.setattr(tokens, "_not_dumpable", harden)
    stream = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(mw, "os", SimpleNamespace(dup=lambda fd: fd, dup2=lambda *a: None,
                                                 fdopen=lambda *a, **kw: stream))
    monkeypatch.setattr(mw, "sys", SimpleNamespace(
        stdout=SimpleNamespace(fileno=lambda: 1), stderr=SimpleNamespace(fileno=lambda: 2),
        stdin=SimpleNamespace(buffer=object())))
    monkeypatch.setattr(mw, "WorkerChannel", lambda s: SimpleNamespace(stream=s, send=lambda *a, **kw: None))
    monkeypatch.setattr(mw, "hello", lambda: {})

    def decode(_stream):
        assert order == ["protect"]
        order.append("decode")
        return {}

    monkeypatch.setattr(mw, "read_frame", decode)
    monkeypatch.setattr(mw, "validate_bootstrap", lambda frame: frame)
    monkeypatch.setattr(mw, "execute", lambda *a: None)
    if refused:
        with pytest.raises(RuntimeError):
            mw.main()
        assert order == ["protect"]
    else:
        assert mw.main() == 0
        assert order == ["protect", "decode"]


@pytest.mark.parametrize("error", [PermissionError, OSError, UnicodeDecodeError])
def test_boundary_config_read_errors_harden_without_failing_bootstrap(home, monkeypatch, error):
    from agent import kanban_run_token as tokens
    protected = []

    def unreadable(*args, **kwargs):
        if error is UnicodeDecodeError:
            raise error("utf-8", b"\xff", 0, 1, "invalid byte")
        raise error("unreadable config")

    monkeypatch.setattr(Path, "read_text", unreadable)
    monkeypatch.setattr(tokens, "_not_dumpable", lambda: protected.append(True))
    tokens.protect_process_if_boundary()
    assert protected == [True]


@pytest.mark.parametrize("text,configured", [
    (None, False),  # Missing config is the only read failure that means no boundary.
    ("{}\n", False),
    ("kanban: {}\n", False),
    ("kanban:\n  board_server: {}\n", False),
    ("kanban:\n  board_server:\n    socket: '  '\n    account: null\n", False),
    ("kanban:\n  board_server:\n    socket: /run/board.sock\n", True),
    ("kanban:\n  board_server:\n    account: hermes-board\n", True),
    ("kanban:\n  board_server:\n    account: 0\n", True),
    ("kanban: [\n", True),  # YAML parse failure.
    ("", True),
    ("[]\n", True),
    ("kanban: null\n", True),
    ("kanban:\n  board_server: []\n", True),
    ("kanban:\n  board_server: null\n", True),
])
def test_worker_protection_reads_yaml_directly(home, monkeypatch, text, configured):
    from agent import kanban_run_token as tokens
    if text is not None:
        (home / "config.yaml").write_text(text, encoding="utf-8")
    protected = []
    monkeypatch.setattr(tokens, "_not_dumpable", lambda: protected.append(True))
    tokens.protect_process_if_boundary()
    assert protected == ([True] if configured else [])


def test_worker_protection_uses_default_home(home, monkeypatch):
    from agent import kanban_run_token as tokens
    monkeypatch.delenv("HERMES_HOME")
    (home / "config.yaml").write_text("kanban:\n  board_server:\n    account: hermes-board\n", encoding="utf-8")
    protected = []
    monkeypatch.setattr(tokens, "_not_dumpable", lambda: protected.append(True))
    tokens.protect_process_if_boundary()
    assert protected == [True]


def test_malformed_config_does_not_mask_memory_protection_failure(home, monkeypatch):
    from agent import kanban_run_token as tokens
    (home / "config.yaml").write_text("kanban: [\n", encoding="utf-8")

    def refused():
        raise RuntimeError("protection refused")

    monkeypatch.setattr(tokens, "_not_dumpable", refused)
    with pytest.raises(RuntimeError, match="protection refused"):
        tokens.protect_process_if_boundary()


@pytest.mark.parametrize("config_text", [
    None,
    "{}\n",
    "kanban:\n  board_server:\n    socket: /run/board.sock\n    account: hermes-board\n",
    "kanban: [\n",
])
@pytest.mark.parametrize("ignore_user_config", [False, True])
def test_boundary_protection_preserves_worker_policy_import_order(home, config_text, ignore_user_config):
    """A fresh interpreter must harden before policy binding without importing the runtime."""
    import subprocess
    import sys
    import textwrap

    if config_text is not None:
        (home / "config.yaml").write_text(config_text, encoding="utf-8")
    script = textwrap.dedent("""\
        import sys
        from agent.safe_worker_policy import _RUNTIME_IMPORTS

        def assert_clean():
            assert not _RUNTIME_IMPORTS.intersection(sys.modules), sorted(
                _RUNTIME_IMPORTS.intersection(sys.modules))
            assert 'hermes_cli.kanban_board_route' not in sys.modules

        assert_clean()
        from agent.kanban_run_token import protect_process_if_boundary
        protect_process_if_boundary()
        assert_clean()
        from agent.managed_worker import bind_worker_policy
        assert_clean()
        bind_worker_policy({
            'policy': {'config_json': '{}'},
            'safe_mode': False,
            'ignore_user_config': sys.argv[1] == 'True',
        })
        print('bound')
        """)
    result = subprocess.run(
        [sys.executable, "-c", script, str(ignore_user_config)],
        cwd=str(Path(__file__).resolve().parents[2]), env=os.environ.copy(),
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "bound"


@pytest.mark.parametrize("raw_run_id", [None, "invalid", "0"])
def test_budget_finalizer_never_sends_an_unauthenticated_boundary_write(
        board_server, conn, monkeypatch, raw_run_id):
    import logging
    from agent.turn_finalizer import _record_kanban_budget_exhausted
    tid, run_id, _ = _worker(conn, monkeypatch, with_token=False)
    if raw_run_id is None:
        monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    else:
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", raw_run_id)
    monkeypatch.setattr(route, "open_writer", lambda: pytest.fail("no token: must not attempt a write"))
    _record_kanban_budget_exhausted(tid, 5, 5, logging.getLogger("test"))
    assert conn.execute("SELECT ended_at FROM task_runs WHERE id=?", (run_id,)).fetchone()[0] is None


@pytest.mark.parametrize("raw_run_id", [None, "invalid"])
def test_budget_finalizer_uses_its_token_without_a_parseable_run_id(board_server, conn, monkeypatch, raw_run_id):
    import logging
    from agent.turn_finalizer import _record_kanban_budget_exhausted
    tid, run_id, _ = _worker(conn, monkeypatch)
    if raw_run_id is None:
        monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    else:
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", raw_run_id)
    _record_kanban_budget_exhausted(tid, 5, 5, logging.getLogger("test"))
    assert conn.execute("SELECT outcome FROM task_runs WHERE id=?", (run_id,)).fetchone()[0] == "timed_out"


# --- remaining read-only agent entry points ----------------------------------------------------------

@pytest.mark.parametrize("raw_run_id", ["valid", None, "invalid"])
def test_single_query_goal_loop_reads_readonly_and_routes_its_block(
        board_server, conn, monkeypatch, only_server_writes, raw_run_id):
    import sqlite3
    from types import SimpleNamespace
    from hermes_cli import cli_single_query as csq, goals
    tid, run_id, token = _worker(conn, monkeypatch)
    if raw_run_id is None:
        monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    elif raw_run_id == "invalid":
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", raw_run_id)
    path = kb.kanban_db_path()
    path.chmod(0o444)
    real_connect, real_write = route.connect_closing, route.write
    reads, writes = [], []

    @contextlib.contextmanager
    def readonly(*args, **kwargs):
        with real_connect(*args, **kwargs) as reader:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                reader.execute("UPDATE tasks SET title='forged'")
            reads.append(True)
            yield reader

    def write(c, verb, *args, **kwargs):
        assert verb == "block_task" and kwargs["run_token"] == token
        writes.append(kwargs)
        # CI's server shares this uid: restore owner writability only for the
        # server request. Every agent connection is still SQLite mode=ro.
        path.chmod(0o640)
        try:
            return real_write(c, verb, *args, **kwargs)
        finally:
            path.chmod(0o444)

    def loop(**kwargs):
        assert kwargs["task_id"] == tid and kwargs["goal_text"] == "work"
        assert kwargs["task_status_fn"]() == ("running" if raw_run_id == "valid" else "superseded")
        kwargs["block_fn"]("judge cannot finish")

    monkeypatch.setattr(route, "connect_closing", readonly)
    monkeypatch.setattr(route, "write", write)
    monkeypatch.setattr(kbc, "connect_closing", lambda *a, **kw: pytest.fail("direct DB connection"))
    monkeypatch.setattr(goals, "run_kanban_goal_loop", loop)
    try:
        with only_server_writes():
            csq._run_kanban_goal_loop_q(SimpleNamespace(), "first")
        assert len(reads) == 3 and len(writes) == 1
        assert _row(conn, tid)["status"] == "blocked"
        assert conn.execute("SELECT ended_at FROM task_runs WHERE id=?", (run_id,)).fetchone()[0] is not None
    finally:
        path.chmod(0o640)


def test_title_and_image_refs_use_readonly_route_connections(board_server, conn, monkeypatch):
    from agent import title_generator, image_routing
    from hermes_cli import cli_single_query as csq
    tid, _, _ = _worker(conn, monkeypatch)
    conn.execute("UPDATE tasks SET title=?, body=? WHERE id=?", ("  My   card  ", "body with image", tid))
    monkeypatch.setattr(title_generator, "is_dispatcher_owned_worker_context", lambda: True)
    monkeypatch.setattr(image_routing, "extract_image_refs", lambda body: (["/tmp/picture.png"], ["https://x.test/a.png"]))
    monkeypatch.setattr(kbc, "connect_closing", lambda *a, **kw: pytest.fail("direct DB connection"))
    real_connect, reads = route.connect_closing, []

    @contextlib.contextmanager
    def readonly(*args, **kwargs):
        with real_connect(*args, **kwargs) as reader:
            reads.append(reader.execute("SELECT title FROM tasks WHERE id=?", (tid,)).fetchone()[0])
            yield reader

    monkeypatch.setattr(route, "connect_closing", readonly)
    path = kb.kanban_db_path()
    path.chmod(0o444)
    try:
        assert title_generator._kanban_task_title() == "My card"
        images = [Path("/tmp/picture.png")]
        assert csq._collect_kanban_task_images(images) == ["https://x.test/a.png"]
        assert images == [Path("/tmp/picture.png")]
        assert len(reads) == 2
    finally:
        path.chmod(0o640)


@pytest.mark.parametrize("in_boundary,raw_run_id", [(True, "valid"), (True, None), (False, None)])
def test_goal_loop_refuses_to_block_without_the_required_ownership_proof(
        conn, monkeypatch, caplog, in_boundary, raw_run_id):
    from types import SimpleNamespace
    from hermes_cli import cli_single_query as csq, goals
    tid, run_id, _ = _worker(conn, monkeypatch, with_token=False)
    if raw_run_id is None:
        monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    monkeypatch.setattr(route, "boundary", lambda: route.Boundary("/run/board.sock", os.getuid()) if in_boundary else None)
    monkeypatch.setattr(route, "write", lambda *a, **kw: pytest.fail("unproven block must not be sent"))
    monkeypatch.setattr(csq, "goal_loop_run_id", lambda *a: None)

    def loop(**kwargs):
        kwargs["block_fn"]("cannot finish")

    monkeypatch.setattr(goals, "run_kanban_goal_loop", loop)
    csq._run_kanban_goal_loop_q(SimpleNamespace(), "first")
    assert "cannot block" in caplog.text
    assert _row(conn, tid)["status"] == "running" and _row(conn, tid)["current_run_id"] == run_id


@pytest.mark.parametrize("error", ["BoardUnavailable", "BoardCallError"])
def test_list_tool_keeps_readonly_results_when_readiness_refresh_fails(board_server, conn, monkeypatch, error):
    from tools import kanban_tools as kt
    from hermes_cli import kanban_board_client as client
    tid = kb.create_task(conn, title="still readable")
    monkeypatch.setattr(kt, "_require_orchestrator_tool", lambda name: None)
    real_write = route.write

    def offline(c, verb, *args, **kwargs):
        if verb == "recompute_ready":
            if error == "BoardUnavailable":
                raise client.BoardUnavailable("socket offline")
            raise client.BoardCallError("BoardServerError", "temporarily unavailable")
        return real_write(c, verb, *args, **kwargs)

    monkeypatch.setattr(route, "write", offline)
    out = json.loads(kt._handle_list({}))
    assert out["count"] == 1 and out["tasks"][0]["id"] == tid
    assert out["promoted"] == []


# --- gateway admission, launch and teardown ----------------------------------------------------------

@pytest.mark.parametrize("outcome", ["admitted", "refused", "submit_failed"])
def test_gateway_run_hardens_and_forgets_refused_or_failed_admissions(home, monkeypatch, tmp_path, outcome):
    import asyncio
    from types import SimpleNamespace as NS
    from agent import kanban_run_token as tokens
    from gateway import session_kanban as sk, session_local, session_runtime_workers, session_persistence
    from gateway import run as gateway_run
    from persistence.authority import bindings
    import persistence_assembly
    context = {"board": "default", "task_id": "t1", "run_id": 7, "claim_lock": "lock"}
    policy = NS(kanban_json=json.dumps(context))
    ref = NS(session_id="s1")
    store = NS(scope=NS(profile_dir=tmp_path), sessions=NS(get=lambda sid: None))
    order = []

    def protect():
        order.append("boundary")

    def harden():
        assert tokens.recall("default", "t1", 7) is None
        order.append("harden")

    def event(verb, received, token, **fields):
        assert verb == "admit_owner" and received == context and token == "secret"
        assert order[:2] == ["boundary", "harden"]
        assert tokens.recall("default", "t1", 7) == "secret"
        return events.STALE if outcome == "refused" else events.ADMITTED

    async def tracked(authority, fn):
        return fn()

    async def resume(*args):
        return None

    async def submit(*args, **kwargs):
        if outcome == "submit_failed":
            raise OSError("launch failed")
        from dataclasses import dataclass

        @dataclass
        class Receipt:
            admission_id: str = "a1"
        return Receipt()

    actor = NS(capabilities={"session:create"}, subject="operator")
    authority = NS(profile_id=str(tmp_path), submit=submit)
    connection = NS(native_owner=True, actor=actor, authority=authority, resume=resume)
    monkeypatch.setattr(tokens, "protect_process_if_boundary", protect)
    monkeypatch.setattr(tokens, "_not_dumpable", harden)
    monkeypatch.setattr(sk, "build_kanban_policy", lambda *args: (policy, {}))
    monkeypatch.setattr(sk, "_attempt_event", event)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    monkeypatch.setattr(session_persistence, "authority_persistence", lambda authority: store)
    monkeypatch.setattr(persistence_assembly, "store_location", lambda scope: tmp_path)
    monkeypatch.setattr(bindings, "local_session_id", lambda *args: "s1")
    monkeypatch.setattr(session_local, "create_local_session", lambda *args, **kwargs: ref)
    monkeypatch.setattr(session_runtime_workers, "tracked_write", tracked)
    try:
        if outcome == "admitted":
            assert asyncio.run(sk.run_task(connection, {**context, "run_token": "secret"}))["session_id"] == "s1"
            assert tokens.recall("default", "t1", 7) == "secret", "retain until worker teardown"
        else:
            expected = sk.AuthorityRefusal if outcome == "refused" else OSError
            with pytest.raises(expected):
                asyncio.run(sk.run_task(connection, {**context, "run_token": "secret"}))
            assert tokens.recall("default", "t1", 7) is None
        assert order == ["boundary", "harden", "harden"]
    finally:
        tokens.clear()


@pytest.mark.parametrize("mode", ["yaml", "token", "broken_config", "no_boundary", "legacy"])
@pytest.mark.parametrize("explicit_env", [False, True])
def test_managed_launch_marks_yaml_boundary_or_token_bearing_workers(home, monkeypatch, mode, explicit_env):
    import asyncio
    from types import SimpleNamespace as NS
    from agent import kanban_run_token as tokens
    from gateway import session_managed_worker as smw, session_worker_spawn, session_managed_worker_log
    context = {"board": "default", "task_id": "t1", "run_id": 7}
    if mode == "legacy":
        context.pop("board")
    policy = NS(kanban_json=json.dumps(context)) if mode in ("token", "legacy") else None
    monkeypatch.setattr(tokens, "_not_dumpable", lambda: None)
    if mode == "token":
        tokens.remember("default", "t1", 7, "secret")

    def boundary():
        if mode == "broken_config":
            raise route.BoundaryConfigError("unreadable config")
        return route.Boundary("/run/yaml.sock", os.getuid()) if mode == "yaml" else None

    monkeypatch.setattr(route, "boundary", boundary)
    worker_env = {"HERMES_HOME": str(home)} if explicit_env else None
    monkeypatch.setattr(smw, "_worker_env", lambda authority: worker_env)
    monkeypatch.setattr(session_managed_worker_log, "worker_log_path", lambda profile: None)
    monkeypatch.setattr(smw, "ManagedWorker", lambda process: NS())
    captured = {}

    async def acquire(fn, *args, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(session_worker_spawn, "acquire_process", acquire)
    authority = NS(profile_id=str(home))
    try:
        assert asyncio.run(smw._spawn_registered_worker(authority, NS(session_id="s1"), {"generation": 1}, policy))
        if mode in ("no_boundary", "legacy"):
            assert captured["env"] is worker_env
            assert "HERMES_KANBAN_BOUNDARY" not in (captured["env"] or {})
        else:
            assert captured["env"]["HERMES_KANBAN_BOUNDARY"] == "1"
            assert "secret" not in captured["env"].values()
        assert "HERMES_KANBAN_BOUNDARY" not in (worker_env or {})
    finally:
        tokens.clear()


@pytest.mark.parametrize("failed", [False, True])
def test_gateway_loss_reporting_forgets_the_token_after_the_write(home, monkeypatch, failed):
    from types import SimpleNamespace as NS
    from agent import kanban_run_token as tokens
    from gateway import session_kanban as sk
    context = {"board": "default", "task_id": "t1", "run_id": 7, "claim_lock": "lock"}
    monkeypatch.setattr(tokens, "_not_dumpable", lambda: None)
    tokens.remember("default", "t1", 7, "secret")

    def report(verb, received, token, **fields):
        assert verb == "record_worker_lost" and token == "secret"
        assert tokens.recall("default", "t1", 7) == "secret"
        if failed:
            raise OSError("offline")
        return True

    monkeypatch.setattr(sk, "_attempt_event", report)
    sk.record_worker_loss(NS(kanban_json=json.dumps(context)), "lost")
    assert tokens.recall("default", "t1", 7) is None


@pytest.mark.parametrize("stage", ["prepare", "spawn", "finished"])
def test_managed_attempt_forgets_tokens_on_success_and_pre_worker_failures(home, monkeypatch, stage):
    import asyncio
    from types import SimpleNamespace as NS
    from agent import kanban_run_token as tokens
    from gateway import session_managed_worker as smw, session_context_refs, session_runtime_workers, run_turn_progress
    context = {"board": "default", "task_id": "t1", "run_id": 7}
    policy = NS(kanban_json=json.dumps(context))
    monkeypatch.setattr(tokens, "_not_dumpable", lambda: None)
    tokens.remember("default", "t1", 7, "secret")
    frames = iter([{}, {"type": "result", "result": {}}, {"type": "finished"}])
    closed = []

    async def prepare(*args):
        if stage == "prepare":
            raise OSError("prepare failed")
        return "work", None

    async def next_frame(*args, **kwargs):
        return next(frames)

    def close():
        assert tokens.recall("default", "t1", 7) == "secret"
        closed.append(True)

    worker = NS(next_frame=next_frame, stop=threading.Event(), secrets=[], writer=NS(start=lambda: None),
                send=lambda frame: None, close=close, stop_cause=None)
    authority = NS(pending_results={}, executing={"s1": 1}, _managed_workers={"s1": worker},
                   adopt_agent=lambda *args: None, sessions={"s1": NS(
                       event_stream=NS(lock=threading.RLock()), controls=NS(snapshot=lambda *args: None))})
    scope = {"pid": os.getpid(), "birth": 1, "session_id": "s1", "execution_id": "e1", "secret": "scope"}

    async def spawn(*args):
        if stage == "spawn":
            raise OSError("spawn failed")
        return worker, NS(wait=lambda timeout: None)

    async def tracked(authority, fn):
        return scope

    monkeypatch.setattr(session_context_refs, "managed_turn_text", prepare)
    monkeypatch.setattr(smw, "_stopped_before_spawn", lambda *args: False)
    monkeypatch.setattr(smw, "_spawn_registered_worker", spawn)
    monkeypatch.setattr(smw, "_bootstrap", lambda *args: {"api_key": "", "kanban_run_token": "secret"})
    monkeypatch.setattr(smw, "_prompt_frame", lambda *args: False)
    monkeypatch.setattr(run_turn_progress, "publish_worker_tool_event", lambda *args: False)
    monkeypatch.setattr(smw, "accept_result", lambda result: ({"final_response": "done"}, {}))
    monkeypatch.setattr(smw, "_settled_session_usage", lambda *args: {})
    monkeypatch.setattr(session_runtime_workers, "tracked_write", tracked)
    row = {"generation": 1, "admission_id": "a1", "principal_id": "owner", "payload": {"text": "work"}}
    if stage == "finished":
        assert asyncio.run(smw.execute_managed(authority, NS(session_id="s1"), row, policy)) == "done"
        assert closed == [True]
    else:
        with pytest.raises(OSError, match=f"{stage} failed"):
            asyncio.run(smw.execute_managed(authority, NS(session_id="s1"), row, policy))
    assert tokens.recall("default", "t1", 7) is None


def test_a_delayed_loss_write_keeps_the_token_until_reporting_finishes(home, monkeypatch):
    import asyncio
    from types import SimpleNamespace as NS
    from agent import kanban_run_token as tokens
    from gateway import session_managed_worker as smw, session_context_refs
    policy = NS(kanban_json=json.dumps({"board": "default", "task_id": "t1", "run_id": 7}))
    monkeypatch.setattr(tokens, "_not_dumpable", lambda: None)
    tokens.remember("default", "t1", 7, "secret")

    async def exercise():
        recording = asyncio.get_running_loop().create_future()
        frames = []

        async def prepare(*args):
            return "work", None

        async def next_frame(*args, **kwargs):
            raise OSError("worker lost")

        async def spawn(*args):
            worker = NS(next_frame=next_frame, close=lambda: frames.append("closed"))
            return worker, object()

        monkeypatch.setattr(session_context_refs, "managed_turn_text", prepare)
        monkeypatch.setattr(smw, "_stopped_before_spawn", lambda *args: False)
        monkeypatch.setattr(smw, "_spawn_registered_worker", spawn)
        monkeypatch.setattr(smw, "_record_lost_attempt", lambda *args: recording)
        authority = NS(_managed_workers={"s1": object()}, adopt_agent=lambda *args: None)
        with pytest.raises(OSError, match="worker lost"):
            await smw.execute_managed(authority, NS(session_id="s1"), {"generation": 1}, policy)
        assert frames == ["closed"] and tokens.recall("default", "t1", 7) == "secret"
        recording.set_result(None)
        await asyncio.sleep(0)  # deliver completion cleanup, without waiting on a wall-clock timer
        assert tokens.recall("default", "t1", 7) is None

    asyncio.run(exercise())
