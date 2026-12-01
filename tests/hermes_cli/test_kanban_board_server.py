"""Board server policy: an agent uid never uses ``force``, never names a run, and acts as a run only with
the token the server minted for it; an operator uid keeps every override.

CI runs as one uid, so the policy is driven through :meth:`BoardServer.handle` with the peer uid the
kernel would report; the socket tests then show that the uid really comes from ``SO_PEERCRED`` (and is
mapped through the same policy). The kernel boundary itself (file modes, a second account) is proved on
the host by the acceptance script, not here.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_board_server as bs
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_board_client import BoardClient, BoardPolicyError

OPERATOR_UID = 41001
AGENT_UID = 42001
STRANGER_UID = 43001

pytestmark = pytest.mark.skipif(os.name != "posix", reason="boundary mode is POSIX only")


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_SESSION_ID",
                "HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as c:
        yield c


@pytest.fixture
def server(conn):
    srv = bs.BoardServer(bs.BoardServerConfig(operator_uids=frozenset({OPERATOR_UID}),
                                              agent_uids=frozenset({AGENT_UID})))
    yield srv
    srv.close()


def _call(srv, uid, verb, *args, run_token=None, board=None, **kwargs):
    reply = srv.handle(uid, {"v": 1, "verb": verb, "args": bs.to_wire(list(args)),
                             "kwargs": bs.to_wire(kwargs), "run_token": run_token, "board": board})
    return reply


def _ok(reply):
    assert reply["ok"], reply
    return bs.from_wire(reply["result"])


def _refused(reply, type_name):
    assert not reply["ok"], reply
    assert reply["error"]["type"] == type_name, reply
    return reply["error"]["message"]


def _row(conn, tid):
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()


def _status(conn, tid):
    return _row(conn, tid)["status"]


def _event_ids(conn, tid):
    return [r["id"] for r in conn.execute("SELECT id FROM task_events WHERE task_id = ? ORDER BY id", (tid,))]


def _actors(conn, tid):
    return {r[0] for r in conn.execute(
        "SELECT a.actor FROM board_event_actors a JOIN task_events e ON e.id = a.event_id "
        "WHERE e.task_id = ?", (tid,))}


def _parked_review_card(conn):
    tid = kb.create_task(conn, title="implement the thing", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    assert kb.request_review(conn, tid, summary="implementation ready", reviewer="orchestrator",
                             expected_run_id=kb._current_run_id(conn, tid)) is True
    assert _status(conn, tid) == "review"
    return tid


def _review_run(conn):
    """Claimed for review by the dispatcher, token minted; no reviewer process exists yet."""
    tid = _parked_review_card(conn)
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    run_id = int(_row(conn, tid)["current_run_id"])
    token = bs.issue_run_token(conn, tid, run_id)
    return tid, run_id, token


# --- principals --------------------------------------------------------------------------------------

@pytest.mark.parametrize("uid", [STRANGER_UID, None, 0])
def test_a_uid_that_is_neither_operator_nor_agent_is_refused(server, conn, uid):
    msg = _refused(_call(server, uid, "create_task", title="x"), "PolicyRefused")
    assert "not an operator or agent" in msg
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_root_is_an_operator_only_when_allowed(conn):
    srv = bs.BoardServer(bs.BoardServerConfig(operator_uids=frozenset({OPERATOR_UID}),
                                              agent_uids=frozenset({AGENT_UID}), allow_root=True))
    try:
        assert _ok(_call(srv, 0, "create_task", title="root may"))
    finally:
        srv.close()


@pytest.mark.parametrize("kwargs, needle", [
    (dict(operator_uids=frozenset({5}), agent_uids=frozenset({5})), "both operator and agent"),
    (dict(operator_uids=frozenset({5}), agent_uids=frozenset({0})), "uid 0"),
    (dict(operator_uids=frozenset(), agent_uids=frozenset({6})), "no operator"),
])
def test_inconsistent_configs_are_rejected(kwargs, needle):
    with pytest.raises(bs.ConfigError, match=needle):
        bs.BoardServerConfig(**kwargs)


# --- force and run identity ----------------------------------------------------------------------------

@pytest.mark.parametrize("verb, extra", [
    ("complete_task", {"summary": "lgtm", "result": "approved"}),
    ("request_changes", {"reason": "redo"}),
    ("block_task", {"reason": "wait"}),
    ("schedule_task", {"reason": "later"}),
])
def test_an_agent_cannot_force_a_review_run_closed(server, conn, verb, extra):
    tid, run_id, _token = _review_run(conn)
    before = _event_ids(conn, tid)

    msg = _refused(_call(server, AGENT_UID, verb, tid, force=True, **extra), "PolicyRefused")

    assert "force" in msg and "operator account" in msg
    assert _status(conn, tid) == "running" and int(_row(conn, tid)["current_run_id"]) == run_id
    assert _event_ids(conn, tid) == before, "a refused call must leave no event"


def test_an_agent_cannot_name_the_run_it_claims_to_be(server, conn):
    """``current_run_id`` is readable by any agent; naming it must not stand in for the token."""
    tid, run_id, _token = _review_run(conn)

    _refused(_call(server, AGENT_UID, "complete_task", tid, summary="lgtm", result="approved",
                   expected_run_id=run_id), "PolicyRefused")

    assert _status(conn, tid) == "running"


def test_without_a_token_the_kernel_fence_still_refuses_an_agent(server, conn):
    tid, _run_id, _token = _review_run(conn)

    reply = _call(server, AGENT_UID, "complete_task", tid, summary="lgtm", result="approved")

    assert not reply["ok"] and reply["error"]["type"] in {"ReviewApprovalError", "LiveClaimError"}
    assert _status(conn, tid) == "running"


def test_the_reviewer_with_its_token_completes_its_own_review(server, conn):
    tid, _run_id, token = _review_run(conn)

    assert _ok(_call(server, AGENT_UID, "complete_task", tid, summary="lgtm", result="approved",
                     run_token=token)) is True

    assert _status(conn, tid) == "done"
    assert f"agent:{AGENT_UID}" in _actors(conn, tid)


def test_a_token_from_another_card_or_an_ended_run_is_refused(server, conn):
    tid, run_id, token = _review_run(conn)
    other, _other_run, other_token = _review_run(conn)

    _refused(_call(server, AGENT_UID, "complete_task", tid, summary="x", result="approved",
                   run_token=other_token), "RunTokenError")
    _refused(_call(server, AGENT_UID, "complete_task", tid, summary="x", result="approved",
                   run_token="0" * 64), "RunTokenError")
    assert _status(conn, tid) == "running"

    assert kb.block_task(conn, tid, reason="reviewer gave up", expected_run_id=run_id) is True
    _refused(_call(server, AGENT_UID, "request_changes", tid, reason="late", run_token=token),
             "RunTokenError")
    assert _status(conn, other) == "running"


def test_the_operator_keeps_force(server, conn):
    tid, _run_id, _token = _review_run(conn)

    assert _ok(_call(server, OPERATOR_UID, "complete_task", tid, summary="ship it", result="approved",
                     force=True)) is True

    assert _status(conn, tid) == "done"
    assert _actors(conn, tid) >= {f"operator:{OPERATOR_UID}"}


def test_run_tokens_are_stored_hashed(conn):
    _tid, run_id, token = _review_run(conn)
    dump = "\n".join(conn.iterdump())
    assert token not in dump
    row = conn.execute("SELECT token_hash FROM board_run_tokens WHERE run_id = ?", (run_id,)).fetchone()
    assert row[0] == bs._hash_token(token)


# --- verbs with no kernel fence: refused to agents during review --------------------------------------

@pytest.mark.parametrize("verb, args", [
    ("archive_task", ()),
    ("reclaim_task", ()),
    ("reassign_task", ("someone-else",)),
    ("assign_task", ("someone-else",)),
    ("reopen_review_task", ()),
    ("promote_task", ()),
    ("edit_task", ()),
])
def test_an_agent_cannot_move_a_parked_review_card(server, conn, verb, args):
    tid = _parked_review_card(conn)
    before = _event_ids(conn, tid)

    msg = _refused(_call(server, AGENT_UID, verb, tid, *args), "PolicyRefused")

    assert "review phase" in msg
    assert _status(conn, tid) == "review" and _event_ids(conn, tid) == before


def test_an_agent_cannot_unlink_a_review_card_from_its_children(server, conn):
    tid = _parked_review_card(conn)
    child = kb.create_task(conn, title="after review", assignee="dev", parents=[tid])

    _refused(_call(server, AGENT_UID, "unlink_tasks", tid, child), "PolicyRefused")

    assert kb.parent_ids(conn, child) == [tid]


def test_an_agent_cannot_unblock_a_review_that_blocked(server, conn):
    tid, run_id, _token = _review_run(conn)
    assert kb.block_task(conn, tid, reason="needs the staging URL", expected_run_id=run_id) is True

    _refused(_call(server, AGENT_UID, "unblock_task", tid), "PolicyRefused")

    assert _status(conn, tid) == "blocked"


def test_outside_review_an_agent_archives_without_force(server, conn):
    tid = kb.create_task(conn, title="stale idea", assignee="dev", initial_status="blocked")

    assert _ok(_call(server, AGENT_UID, "archive_task", tid)) is True

    assert _status(conn, tid) == "archived"


def test_the_operator_moves_a_review_card(server, conn):
    tid = _parked_review_card(conn)

    assert _ok(_call(server, OPERATOR_UID, "archive_task", tid, force=True)) is True

    assert _status(conn, tid) == "archived"


# --- verbs nobody may call over the socket, or only the operator ------------------------------------

@pytest.mark.parametrize("verb", ["claim_task", "claim_review_task", "release_stale_claims",
                                  "dispatch_once", "_append_event", "write_txn"])
@pytest.mark.parametrize("uid", [OPERATOR_UID, AGENT_UID])
def test_claims_and_internals_are_not_verbs(server, conn, verb, uid):
    tid = _parked_review_card(conn)

    _refused(_call(server, uid, verb, tid), "BadRequest")

    assert _status(conn, tid) == "review"


def test_operator_only_verbs_are_refused_to_agents(server, conn):
    tid = kb.create_task(conn, title="t", assignee="dev")

    msg = _refused(_call(server, AGENT_UID, "set_model_override", tid, "some-model"), "PolicyRefused")

    assert "operator account" in msg
    assert _ok(_call(server, OPERATOR_UID, "set_model_override", tid, "some-model")) is not None


# --- claim-holder bookkeeping --------------------------------------------------------------------------

def test_heartbeat_claim_needs_the_token_and_uses_the_runs_own_lock(server, conn):
    tid, _run_id, token = _review_run(conn)

    _refused(_call(server, AGENT_UID, "heartbeat_claim", tid), "RunTokenError")
    _refused(_call(server, AGENT_UID, "heartbeat_claim", tid, claimer=_row(conn, tid)["claim_lock"]),
             "PolicyRefused")
    assert _ok(_call(server, AGENT_UID, "heartbeat_claim", tid, run_token=token)) is True


def test_adopt_worker_pid_only_for_the_tokens_run(server, conn):
    tid, run_id, token = _review_run(conn)

    _refused(_call(server, AGENT_UID, "adopt_worker_pid", tid, run_id + 1, os.getpid(), run_token=token),
             "RunTokenError")
    _refused(_call(server, AGENT_UID, "adopt_worker_pid", tid, run_id, os.getpid()), "RunTokenError")


def test_record_task_failure_takes_only_the_finalizer_params_from_an_agent(server, conn):
    tid, _run_id, token = _review_run(conn)

    _refused(_call(server, AGENT_UID, "record_task_failure", tid, "boom", outcome="crashed",
                   failure_limit=1, run_token=token), "PolicyRefused")
    _refused(_call(server, AGENT_UID, "record_task_failure", tid, "boom", outcome="crashed"),
             "RunTokenError")


# --- request hygiene -------------------------------------------------------------------------------------

def test_extra_positional_arguments_cannot_smuggle_an_override(server, conn):
    tid = _parked_review_card(conn)
    child = kb.create_task(conn, title="c", assignee="dev", parents=[tid])

    _refused(_call(server, OPERATOR_UID, "unlink_tasks", tid, child, True), "BadRequest")

    assert kb.parent_ids(conn, child) == [tid]


def test_promote_records_the_agent_as_actor_and_refuses_a_chosen_one(server, conn):
    tid = kb.create_task(conn, title="t", assignee="dev", initial_status="blocked")

    _refused(_call(server, AGENT_UID, "promote_task", tid, actor="operator"), "PolicyRefused")
    _call(server, AGENT_UID, "promote_task", tid)

    payloads = [json.loads(r[0] or "{}") for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ?", (tid,))]
    assert not any(p.get("actor") == "operator" for p in payloads)


def test_attachments_are_capped_by_the_server(conn):
    srv = bs.BoardServer(bs.BoardServerConfig(operator_uids=frozenset({OPERATOR_UID}),
                                              agent_uids=frozenset({AGENT_UID}), max_attachment_bytes=8))
    try:
        tid = kb.create_task(conn, title="t", assignee="dev")
        _refused(_call(srv, AGENT_UID, "store_attachment_bytes", tid, "a.txt", b"0123456789",
                       max_bytes=10_000), "AttachmentTooLarge")
        _ok(_call(srv, AGENT_UID, "store_attachment_bytes", tid, "b.txt", b"0123"))
        assert [a.filename for a in kb.list_attachments(conn, tid)] == ["b.txt"]
    finally:
        srv.close()


@pytest.mark.parametrize("request_obj", [[], {"verb": "complete_task", "v": 2},
                                         {"verb": "complete_task", "args": "x"},
                                         {"verb": "complete_task", "kwargs": {"conn": 1}}])
def test_malformed_requests_are_refused(server, request_obj):
    reply = server.handle(OPERATOR_UID, request_obj)
    assert not reply["ok"] and reply["error"]["type"] == "BadRequest"


# --- config file ---------------------------------------------------------------------------------------

def test_config_file_must_not_be_group_writable(tmp_path):
    path = tmp_path / "board-server.yaml"
    path.write_text(json.dumps({"operator_uids": [OPERATOR_UID], "agent_uids": [AGENT_UID]}))
    path.chmod(0o664)
    with pytest.raises(bs.ConfigError, match="writable"):
        bs.load_config(path)
    path.chmod(0o644)
    cfg = bs.load_config(path)
    assert cfg.principal_for(OPERATOR_UID) == bs.OPERATOR and cfg.principal_for(AGENT_UID) == bs.AGENT


# --- over a real Unix socket ------------------------------------------------------------------------------

@pytest.fixture
def socket_dir():
    # AF_UNIX paths are capped near 108 bytes; pytest's tmp_path can be longer.
    path = Path(tempfile.mkdtemp(prefix="kbs-", dir="/var/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _start(config, socket_path):
    ready, box = threading.Event(), []
    thread = threading.Thread(target=bs.serve, args=(config, socket_path),
                              kwargs={"ready": ready, "server_box": box}, daemon=True)
    thread.start()
    assert ready.wait(10)
    return box[0], thread


@pytest.fixture
def live_server(conn, socket_dir):
    started = []

    def start(config):
        srv, thread = _start(config, socket_dir / "board.sock")
        started.append((srv, thread))
        return socket_dir / "board.sock"

    yield start
    for srv, thread in started:
        srv.shutdown()
        thread.join(10)


def test_the_kernel_reported_uid_decides_the_principal(live_server, conn):
    me = os.getuid()
    path = live_server(bs.BoardServerConfig(operator_uids=frozenset({me}), agent_uids=frozenset({AGENT_UID})))
    assert oct(path.stat().st_mode & 0o777) == "0o660"
    client = BoardClient(path, expected_server_uid=me)

    tid = client.call("create_task", title="via socket", assignee="dev")
    assert isinstance(tid, str)
    att = client.call("store_attachment_bytes", tid, "blob.bin", b"\x00\x01\xff")
    assert att is not None
    assert kb.get_task(conn, tid) is not None


def test_a_listed_agent_uid_is_refused_force_over_the_socket(live_server, conn, monkeypatch):
    path = live_server(bs.BoardServerConfig(operator_uids=frozenset({OPERATOR_UID}),
                                            agent_uids=frozenset({AGENT_UID})))
    monkeypatch.setattr(bs, "peer_uid", lambda sock: AGENT_UID)  # what SO_PEERCRED says for that account
    tid, _run_id, _token = _review_run(conn)

    with pytest.raises(BoardPolicyError, match="operator account"):
        BoardClient(path).call("complete_task", tid, summary="x", result="approved", force=True)
    assert _status(conn, tid) == "running"


def test_an_unlisted_uid_is_refused_over_the_socket(live_server, conn):
    path = live_server(bs.BoardServerConfig(operator_uids=frozenset({OPERATOR_UID}),
                                            agent_uids=frozenset({AGENT_UID})))
    with pytest.raises(BoardPolicyError, match="not an operator or agent"):
        BoardClient(path).call("create_task", title="x")


def test_the_server_refuses_to_run_as_an_agent_uid(socket_dir):
    cfg = bs.BoardServerConfig(operator_uids=frozenset({OPERATOR_UID}), agent_uids=frozenset({os.getuid()}))
    with pytest.raises(bs.ConfigError, match="agent uid"):
        bs.serve(cfg, socket_dir / "board.sock")


def test_the_server_will_not_replace_a_file_at_its_socket_path(socket_dir):
    victim = socket_dir / "board.sock"
    victim.write_text("not a socket")
    cfg = bs.BoardServerConfig(operator_uids=frozenset({OPERATOR_UID}), agent_uids=frozenset({AGENT_UID}))
    with pytest.raises(bs.ConfigError, match="not this account's socket"):
        bs.serve(cfg, victim)
    assert victim.read_text() == "not a socket"
