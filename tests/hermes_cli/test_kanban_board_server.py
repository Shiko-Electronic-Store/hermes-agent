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
import socket
import struct
import tempfile
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_board_server as bs
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_boards as kbb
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
                "HERMES_DELEGATED_CHILD_CONTEXT", *bs.REFUSED_ENV_PINS):
        monkeypatch.delenv(var, raising=False)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as c:
        yield c


def _config(**overrides):
    base = dict(operator_uids=frozenset({OPERATOR_UID}), agent_uids=frozenset({AGENT_UID}))
    base.update(overrides)
    return bs.BoardServerConfig(**base)


@pytest.fixture
def server(conn):
    srv = bs.BoardServer(_config())
    yield srv
    srv.close()


def _call(srv, uid, verb, *args, run_token=None, board=None, **kwargs):
    return srv.handle(uid, {"v": 1, "verb": verb, "args": bs.to_wire(list(args)),
                            "kwargs": bs.to_wire(kwargs), "run_token": run_token, "board": board})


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


def _actor_by_event(conn, tid):
    return {r[0]: r[1] for r in conn.execute(
        "SELECT e.id, a.actor FROM task_events e LEFT JOIN board_event_actors a ON a.event_id = e.id "
        "WHERE e.task_id = ? ORDER BY e.id", (tid,))}


def _run_open(conn, run_id):
    return conn.execute("SELECT ended_at FROM task_runs WHERE id = ?", (run_id,)).fetchone()[0] is None


def _parked_review_card(conn):
    tid = kb.create_task(conn, title="implement the thing", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    assert kb.request_review(conn, tid, summary="implementation ready", reviewer="orchestrator",
                             expected_run_id=kb._current_run_id(conn, tid)) is True
    assert _status(conn, tid) == "review"
    return tid


def _review_run(conn, *, claimer=None):
    """Claimed for review by the dispatcher, token minted; no reviewer process exists yet, so the
    kernel's live-claim fence is silent and only the server's policy stands in the way."""
    tid = _parked_review_card(conn)
    assert kb.claim_review_task(conn, tid, claimer=claimer or kb._claimer_id()) is not None
    run_id = int(_row(conn, tid)["current_run_id"])
    return tid, run_id, bs.issue_run_token(conn, tid, run_id)


def _implementer_run(conn):
    tid = kb.create_task(conn, title="build it", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    run_id = int(_row(conn, tid)["current_run_id"])
    return tid, run_id, bs.issue_run_token(conn, tid, run_id)


# --- principals --------------------------------------------------------------------------------------

@pytest.mark.parametrize("uid", [STRANGER_UID, None, 0])
def test_a_uid_that_is_neither_operator_nor_agent_is_refused(server, conn, uid):
    msg = _refused(_call(server, uid, "create_task", title="x"), "PolicyRefused")
    assert "not an operator or agent" in msg
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_root_is_an_operator_only_when_allowed(conn):
    srv = bs.BoardServer(_config(allow_root=True))
    try:
        assert _ok(_call(srv, 0, "create_task", title="root may"))
    finally:
        srv.close()


@pytest.mark.parametrize("kwargs, needle", [
    (dict(operator_uids=frozenset({5}), agent_uids=frozenset({5})), "both operator and agent"),
    (dict(operator_uids=frozenset({5}), agent_uids=frozenset({0})), "uid 0"),
    (dict(operator_uids=frozenset(), agent_uids=frozenset({6})), "no operator"),
    (dict(operator_uids=frozenset(), agent_uids=frozenset({6}), allow_root="no"), "allow_root"),
    (dict(operator_uids=frozenset({5}), agent_uids=frozenset({6}), max_attachment_bytes="big"),
     "max_attachment_bytes"),
    (dict(operator_uids=frozenset({5}), agent_uids=frozenset({6}), max_connections=0), "max_connections"),
])
def test_inconsistent_configs_are_rejected(kwargs, needle):
    with pytest.raises(bs.ConfigError, match=needle):
        bs.BoardServerConfig(**kwargs)


# --- force and run identity ----------------------------------------------------------------------------

_VERDICTS = [
    ("complete_task", {"summary": "lgtm", "result": "approved"}),
    ("request_changes", {"reason": "redo"}),
    ("block_task", {"reason": "wait", "kind": "needs_input"}),
    ("schedule_task", {"reason": "later"}),
    ("request_review", {"summary": "redo", "reviewer": "dev"}),
    ("heartbeat_worker", {"note": "still here"}),
]


@pytest.mark.parametrize("verb, extra", _VERDICTS)
def test_an_agent_cannot_override_a_review_run(server, conn, verb, extra):
    tid, run_id, _token = _review_run(conn)
    before = _event_ids(conn, tid)
    override = {"expected_run_id": run_id} if verb == "heartbeat_worker" else {"force": True}

    msg = _refused(_call(server, AGENT_UID, verb, tid, **override, **extra), "PolicyRefused")

    assert "operator account" in msg
    assert _status(conn, tid) == "running" and _run_open(conn, run_id)
    assert _event_ids(conn, tid) == before, "a refused call must leave no event"


@pytest.mark.parametrize("verb, extra", _VERDICTS)
def test_without_its_token_no_agent_acts_on_a_review_run(server, conn, verb, extra):
    """The reviewer process is not alive, so the kernel's live-claim fence is silent: the token is
    the only thing that says who owns the review run."""
    tid, run_id, _token = _review_run(conn)
    before = (_row(conn, tid)["assignee"], _event_ids(conn, tid))

    msg = _refused(_call(server, AGENT_UID, verb, tid, **extra), "RunTokenError")

    assert "review phase" in msg
    assert _status(conn, tid) == "running" and _run_open(conn, run_id)
    assert (_row(conn, tid)["assignee"], _event_ids(conn, tid)) == before


def test_without_a_token_no_agent_acts_on_a_parked_review(server, conn):
    tid = _parked_review_card(conn)

    for verb, extra in _VERDICTS:
        _refused(_call(server, AGENT_UID, verb, tid, **extra), "RunTokenError")

    assert _status(conn, tid) == "review"


def test_an_agent_cannot_name_the_run_it_claims_to_be(server, conn):
    """``current_run_id`` is readable by any agent; naming it must not stand in for the token."""
    tid, run_id, _token = _review_run(conn)

    _refused(_call(server, AGENT_UID, "complete_task", tid, summary="lgtm", result="approved",
                   expected_run_id=run_id), "PolicyRefused")

    assert _status(conn, tid) == "running"


@pytest.mark.parametrize("verb, extra, status", [
    ("complete_task", {"summary": "lgtm", "result": "approved"}, "done"),
    ("block_task", {"reason": "need the staging URL"}, "blocked"),
    ("schedule_task", {"reason": "after the deploy"}, "scheduled"),
])
def test_the_reviewer_with_its_token_acts_as_its_own_run(server, conn, verb, extra, status):
    tid, run_id, token = _review_run(conn)
    first_new = max(_event_ids(conn, tid)) + 1

    assert _ok(_call(server, AGENT_UID, verb, tid, run_token=token, **extra)) is True

    assert _status(conn, tid) == status and not _run_open(conn, run_id)
    new = {eid: actor for eid, actor in _actor_by_event(conn, tid).items() if eid >= first_new}
    assert new and set(new.values()) == {f"agent:{AGENT_UID}"}


def test_the_reviewer_with_its_token_sends_changes_back(server, conn):
    tid, run_id, token = _review_run(conn)

    result = _ok(_call(server, AGENT_UID, "request_changes", tid, reason="tests missing", run_token=token))

    assert result[0] is True and not _run_open(conn, run_id) and _status(conn, tid) != "running"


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
    first_new = max(_event_ids(conn, tid)) + 1

    assert _ok(_call(server, OPERATOR_UID, "complete_task", tid, summary="ship it", result="approved",
                     force=True)) is True

    assert _status(conn, tid) == "done"
    new = {eid: actor for eid, actor in _actor_by_event(conn, tid).items() if eid >= first_new}
    assert new and set(new.values()) == {f"operator:{OPERATOR_UID}"}


def test_events_from_other_writers_are_not_attributed_to_the_caller(server, conn):
    """Attribution happens inside the verb's own transaction, on its own connection."""
    tid = kb.create_task(conn, title="a", assignee="dev")
    _ok(_call(server, AGENT_UID, "block_task", tid, reason="through the server"))
    assert kb.unblock_task(conn, tid) is True  # a writer that is not the server

    actors = _actor_by_event(conn, tid)
    kinds = {r["id"]: r["kind"] for r in conn.execute(
        "SELECT id, kind FROM task_events WHERE task_id = ?", (tid,))}
    blocked = max(e for e, k in kinds.items() if k == "blocked")
    unblocked = max(e for e, k in kinds.items() if k == "unblocked")
    assert actors[blocked] == f"agent:{AGENT_UID}" and actors[unblocked] is None


def test_run_tokens_are_stored_hashed(conn):
    _tid, run_id, token = _review_run(conn)
    dump = "\n".join(conn.iterdump())
    assert token not in dump
    row = conn.execute("SELECT token_hash FROM board_run_tokens WHERE run_id = ?", (run_id,)).fetchone()
    assert row[0] == bs._hash_token(token)


# --- params an agent may never set ----------------------------------------------------------------------

@pytest.mark.parametrize("verb, shape, kwargs, param", [
    ("complete_task", "task", {"summary": "x", "fire_lifecycle_hook": False}, "fire_lifecycle_hook"),
    ("heartbeat_claim", "task", {"ttl_seconds": 99999}, "ttl_seconds"),
    ("heartbeat_claim", "task", {"claimer": "someone"}, "claimer"),
    ("link_tasks", "link", {"expected_child_run_id": 1}, "expected_child_run_id"),
    ("recompute_ready", "none", {"failure_limit": 1}, "failure_limit"),
])
def test_override_params_are_refused_to_agents_even_with_a_token(server, conn, verb, shape, kwargs, param):
    tid, _run_id, token = _implementer_run(conn)
    parent = kb.create_task(conn, title="p", assignee="dev")
    args = {"task": (tid,), "link": (parent, tid), "none": ()}[shape]

    msg = _refused(_call(server, AGENT_UID, verb, *args, run_token=token, **kwargs), "PolicyRefused")

    assert param in msg


def test_the_kernels_board_parameter_is_never_taken_from_a_caller(server, conn):
    tid = kb.create_task(conn, title="t", assignee="dev")
    for uid in (AGENT_UID, OPERATOR_UID):
        msg = _refused(_call(server, uid, "store_attachment_bytes", tid, "f.txt", b"x", board="other"),
                       "BadRequest")
        assert "board" in msg
    assert kb.list_attachments(conn, tid) == []


# --- verbs with no kernel fence: refused to agents during review --------------------------------------

@pytest.mark.parametrize("verb, args", [
    ("archive_task", ()),
    ("reclaim_task", ()),
    ("reassign_task", ("someone-else",)),
    ("assign_task", ("someone-else",)),
    ("reopen_review_task", ()),
    ("promote_task", ()),
    ("edit_task", ()),
    ("delete_archived_task", ()),
])
def test_an_agent_cannot_move_a_parked_review_card(server, conn, verb, args):
    tid = _parked_review_card(conn)
    before = _event_ids(conn, tid)

    msg = _refused(_call(server, AGENT_UID, verb, tid, *args), "PolicyRefused")

    assert "review phase" in msg
    assert _status(conn, tid) == "review" and _event_ids(conn, tid) == before


@pytest.mark.parametrize("review_side", ["parent", "child"])
def test_an_agent_cannot_unlink_a_review_card(server, conn, review_side):
    review = _parked_review_card(conn)
    other = kb.create_task(conn, title="other", assignee="dev")
    parent, child = (review, other) if review_side == "parent" else (other, review)
    kb.link_tasks(conn, parent, child)
    assert parent in kb.parent_ids(conn, child)

    _refused(_call(server, AGENT_UID, "unlink_tasks", parent, child), "PolicyRefused")

    assert parent in kb.parent_ids(conn, child)


def test_an_agent_cannot_unblock_a_review_that_blocked(server, conn):
    tid, run_id, _token = _review_run(conn)
    assert kb.block_task(conn, tid, reason="needs the staging URL", expected_run_id=run_id) is True

    _refused(_call(server, AGENT_UID, "unblock_task", tid), "PolicyRefused")

    assert _status(conn, tid) == "blocked"


def test_outside_review_an_agent_archives_without_force(server, conn):
    tid = kb.create_task(conn, title="stale idea", assignee="dev", initial_status="blocked")

    assert _ok(_call(server, AGENT_UID, "archive_task", tid)) is True

    assert _status(conn, tid) == "archived"


def test_outside_review_an_agent_blocks_a_card_without_a_token(server, conn):
    tid = kb.create_task(conn, title="waiting on a person", assignee="dev")

    assert _ok(_call(server, AGENT_UID, "block_task", tid, reason="need input")) is True

    assert _status(conn, tid) == "blocked"


def test_the_operator_moves_a_review_card(server, conn):
    tid = _parked_review_card(conn)

    assert _ok(_call(server, OPERATOR_UID, "archive_task", tid, force=True)) is True

    assert _status(conn, tid) == "archived"


# --- verbs nobody may call over the socket, or only the operator ------------------------------------

@pytest.mark.parametrize("verb", ["claim_task", "claim_review_task", "release_stale_claims",
                                  "dispatch_once", "_append_event", "write_txn", "issue_run_token"])
@pytest.mark.parametrize("uid", [OPERATOR_UID, AGENT_UID])
def test_claims_and_internals_are_not_verbs(server, conn, verb, uid):
    tid = _parked_review_card(conn)

    msg = _refused(_call(server, uid, verb, tid), "BadRequest")

    assert "unknown verb" in msg and _status(conn, tid) == "review"


def test_operator_only_verbs_are_refused_to_agents(server, conn):
    tid = kb.create_task(conn, title="t", assignee="dev")
    kb.store_attachment_bytes(conn, tid, "a.txt", b"abc")
    att_id = kb.list_attachments(conn, tid)[0].id

    for verb, args in (("set_model_override", (tid, "some-model")), ("delete_attachment", (att_id,))):
        assert "operator account" in _refused(_call(server, AGENT_UID, verb, *args), "PolicyRefused")
    assert len(kb.list_attachments(conn, tid)) == 1

    _ok(_call(server, OPERATOR_UID, "set_model_override", tid, "some-model"))
    _ok(_call(server, OPERATOR_UID, "delete_attachment", att_id))
    assert kb.list_attachments(conn, tid) == []


# --- claim-holder bookkeeping --------------------------------------------------------------------------

def test_heartbeat_claim_needs_the_token_and_uses_the_runs_own_lock(server, conn):
    """The dispatcher's claim lock is not the server process's claimer id: the server must use the lock
    stored on the run, not its own default."""
    tid, _run_id, token = _review_run(conn, claimer="dispatcher@elsewhere:4242")
    conn.execute("UPDATE tasks SET claim_expires = 1 WHERE id = ?", (tid,))

    _refused(_call(server, AGENT_UID, "heartbeat_claim", tid), "RunTokenError")
    assert _ok(_call(server, AGENT_UID, "heartbeat_claim", tid, run_token=token)) is True
    assert _row(conn, tid)["claim_expires"] > 1


def test_adopt_worker_pid_only_for_the_tokens_run(server, conn):
    tid, run_id, token = _review_run(conn)

    _refused(_call(server, AGENT_UID, "adopt_worker_pid", tid, run_id + 1, os.getpid(), run_token=token),
             "RunTokenError")
    _refused(_call(server, AGENT_UID, "adopt_worker_pid", tid, run_id, os.getpid()), "RunTokenError")


def test_record_task_failure_from_an_agent_needs_the_token(server, conn):
    tid, run_id, _token = _implementer_run(conn)

    _refused(_call(server, AGENT_UID, "record_task_failure", tid, "boom", outcome="crashed"), "RunTokenError")

    assert _run_open(conn, run_id)


def test_record_task_failure_refuses_breaker_knobs_even_with_the_token(server, conn):
    tid, run_id, token = _implementer_run(conn)

    msg = _refused(_call(server, AGENT_UID, "record_task_failure", tid, "boom", outcome="crashed",
                         failure_limit=1, run_token=token), "PolicyRefused")

    assert "failure_limit" in msg and _run_open(conn, run_id)


def test_record_task_failure_with_the_token_records_its_own_run(server, conn):
    tid, run_id, token = _implementer_run(conn)

    _ok(_call(server, AGENT_UID, "record_task_failure", tid, "worker died", outcome="crashed",
              release_claim=True, end_run=True, run_token=token))

    assert not _run_open(conn, run_id)


def test_link_tasks_checks_the_childs_token(server, conn):
    child, _run_id, token = _implementer_run(conn)
    _other, _other_run, other_token = _implementer_run(conn)
    parent = kb.create_task(conn, title="p", assignee="dev")

    _refused(_call(server, AGENT_UID, "link_tasks", parent, child, run_token=other_token), "RunTokenError")
    assert parent not in kb.parent_ids(conn, child)

    _ok(_call(server, AGENT_UID, "link_tasks", parent, child, run_token=token))
    assert parent in kb.parent_ids(conn, child)


# --- request hygiene -------------------------------------------------------------------------------------

def test_extra_positional_arguments_cannot_smuggle_an_override(server, conn):
    tid = _parked_review_card(conn)
    child = kb.create_task(conn, title="c", assignee="dev", parents=[tid])

    _refused(_call(server, OPERATOR_UID, "unlink_tasks", tid, child, True), "BadRequest")

    assert kb.parent_ids(conn, child) == [tid]


def test_promote_records_the_agent_as_actor_and_refuses_a_chosen_one(server, conn):
    tid = kb.create_task(conn, title="t", assignee="dev", initial_status="blocked")

    _refused(_call(server, AGENT_UID, "promote_task", tid, actor="operator"), "PolicyRefused")
    _ok(_call(server, AGENT_UID, "promote_task", tid))

    actors = {json.loads(r[0] or "{}").get("actor") for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'promoted_manual'", (tid,))}
    assert actors == {f"agent:{AGENT_UID}"}


@pytest.mark.parametrize("uid", [AGENT_UID, OPERATOR_UID])
def test_attachments_are_capped_by_the_server(conn, uid):
    srv = bs.BoardServer(_config(max_attachment_bytes=8))
    try:
        tid = kb.create_task(conn, title="t", assignee="dev")
        _refused(_call(srv, uid, "store_attachment_bytes", tid, "a.txt", b"0123456789",
                       max_bytes=10_000), "AttachmentTooLarge")
        _ok(_call(srv, uid, "store_attachment_bytes", tid, "b.txt", b"0123"))
        assert [a.filename for a in kb.list_attachments(conn, tid)] == ["b.txt"]
    finally:
        srv.close()


def test_writes_land_on_the_request_board_and_its_own_files(server, conn):
    kbb.create_board("side")
    tid = _ok(_call(server, AGENT_UID, "create_task", title="on side", assignee="dev", board="side"))
    _ok(_call(server, AGENT_UID, "store_attachment_bytes", tid, "f.txt", b"side data", board="side"))

    assert kb.get_task(conn, tid) is None, "nothing lands on the default board"
    assert (kb.task_attachments_dir(tid, board="side") / "f.txt").read_bytes() == b"side data"
    assert not kb.task_attachments_dir(tid, board="default").exists()


@pytest.mark.parametrize("request_obj, needle", [
    ([], "JSON object"),
    ({"verb": "create_task", "v": 2, "kwargs": {"title": "x"}}, "protocol version"),
    ({"verb": "create_task", "kwargs": {"title": "x"}}, "protocol version"),
    ({"v": 1, "verb": "create_task", "args": "x"}, "args must be a list"),
    ({"v": 1, "verb": "archive_task", "args": ["t"], "kwargs": {"signal_fn": "x"}}, "cannot be sent"),
    ({"v": 1, "verb": "create_task", "kwargs": {"title": {"__bytes__": "%%%"}}}, "__bytes__"),
    ({"v": 1, "verb": "create_task", "kwargs": {"title": "x"}, "board": 7}, "board must be"),
])
def test_malformed_requests_are_refused_for_the_right_reason(server, conn, request_obj, needle):
    msg = _refused(server.handle(OPERATOR_UID, request_obj), "BadRequest")
    assert needle in msg
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


# --- config file ---------------------------------------------------------------------------------------

def test_config_is_yaml_and_must_not_be_group_writable(tmp_path):
    path = tmp_path / "board-server.yaml"
    path.write_text(f"operator_uids: [{OPERATOR_UID}]\nagent_uids: [{AGENT_UID}]\nallow_root: false\n")
    path.chmod(0o664)
    with pytest.raises(bs.ConfigError, match="writable"):
        bs.load_config(path)
    path.chmod(0o644)
    cfg = bs.load_config(path)
    assert cfg.principal_for(OPERATOR_UID) == bs.OPERATOR and cfg.principal_for(AGENT_UID) == bs.AGENT
    assert cfg.principal_for(0) is None


@pytest.mark.parametrize("text, needle", [
    ("operator_uids: [1\n", "not valid YAML"),
    ("operator_uids: [1]\nallow_root: 'false'\n", "allow_root"),
    ("operator_uids: [1]\nmax_attachment_bytes: lots\n", "max_attachment_bytes"),
    ("operator_uids: [1]\nopertor_uids: [2]\n", "unknown keys"),
    ("- 1\n", "mapping"),
])
def test_bad_config_files_are_config_errors(tmp_path, text, needle):
    path = tmp_path / "board-server.yaml"
    path.write_text(text)
    path.chmod(0o644)
    with pytest.raises(bs.ConfigError, match=needle):
        bs.load_config(path)


# --- over a real Unix socket ------------------------------------------------------------------------------

@pytest.fixture
def socket_dir():
    # AF_UNIX paths are capped near 108 bytes; pytest's tmp_path can be longer.
    path = Path(tempfile.mkdtemp(prefix="kbs-", dir="/var/tmp"))
    path.chmod(0o755)
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def live_server(conn, socket_dir):
    started = []

    def start(config):
        ready, box, errors = threading.Event(), [], []

        def run():
            try:
                bs.serve(config, socket_dir / "board.sock", ready=ready, server_box=box)
            except Exception as exc:  # surfaced by the fixture
                errors.append(exc)
                ready.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        assert ready.wait(10) and not errors, errors
        started.append((box[0], thread, errors))
        return socket_dir / "board.sock"

    yield start
    for srv, thread, errors in started:
        srv.shutdown()
        thread.join(10)
        assert not errors, errors
    assert not (socket_dir / "board.sock").exists(), "a clean shutdown removes the socket"


def test_the_kernel_reported_uid_decides_the_principal(live_server, conn):
    me = os.getuid()
    path = live_server(_config(operator_uids=frozenset({me})))
    assert oct(path.stat().st_mode & 0o777) == "0o660"
    client = BoardClient(path, expected_server_uid=me)

    tid = client.call("create_task", title="via socket", assignee="dev")
    assert isinstance(tid, str)
    assert client.call("store_attachment_bytes", tid, "blob.bin", b"\x00\x01\xff") is not None
    assert kb.get_task(conn, tid) is not None


def test_a_listed_agent_uid_is_refused_force_over_the_socket(live_server, conn, monkeypatch):
    path = live_server(_config())
    monkeypatch.setattr(bs, "peer_uid", lambda sock: AGENT_UID)  # what SO_PEERCRED says for that account
    monkeypatch.setattr("hermes_cli.kanban_board_client.peer_uid", lambda sock: os.getuid())
    tid, _run_id, _token = _review_run(conn)

    with pytest.raises(BoardPolicyError, match="operator account"):
        BoardClient(path, expected_server_uid=os.getuid()).call(
            "complete_task", tid, summary="x", result="approved", force=True)
    assert _status(conn, tid) == "running"


def _raw(path, payload: bytes) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(str(path))
        try:
            sock.sendall(payload)
        except OSError:
            pass
        return bs.recv_frame(sock)


def test_an_unlisted_uid_is_refused_before_its_request_is_read(live_server, conn):
    path = live_server(_config())
    # Announces a 40 MiB frame and sends none of it: the refusal must not wait for (or buffer) the body.
    reply = _raw(path, struct.pack(">I", 40 * 1024 * 1024))
    assert reply["error"]["type"] == "PolicyRefused"


def test_an_agent_frame_larger_than_one_attachment_is_refused_unread(live_server, conn, monkeypatch):
    path = live_server(_config(max_attachment_bytes=1024))
    monkeypatch.setattr(bs, "peer_uid", lambda sock: AGENT_UID)
    reply = _raw(path, struct.pack(">I", 40 * 1024 * 1024))
    assert reply["error"]["type"] == "BadRequest" and "limit" in reply["error"]["message"]


def test_a_stalled_connection_is_dropped_after_the_io_timeout(live_server, conn):
    path = live_server(_config(operator_uids=frozenset({os.getuid()}), io_timeout_s=0.5))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(str(path))
        sock.sendall(struct.pack(">I", 100) + b"{")  # then nothing
        assert sock.recv(1) == b"", "the server must hang up on a stalled sender"


def test_connections_beyond_the_cap_are_turned_away(live_server, conn):
    path = live_server(_config(operator_uids=frozenset({os.getuid()}), max_connections=1, io_timeout_s=5))
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    holder.connect(str(path))
    holder.sendall(struct.pack(">I", 100))  # holds the only slot mid-frame
    try:
        reply = _raw(path, b"")
        assert "too many connections" in reply["error"]["message"]
    finally:
        holder.close()


def test_the_server_refuses_to_run_as_an_agent_uid(socket_dir, conn):
    with pytest.raises(bs.ConfigError, match="agent uid"):
        bs.serve(_config(agent_uids=frozenset({os.getuid()})), socket_dir / "board.sock")


def test_the_server_refuses_board_path_pins(socket_dir, conn, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(socket_dir / "elsewhere.db"))
    with pytest.raises(bs.ConfigError, match="HERMES_KANBAN_DB"):
        bs.serve(_config(), socket_dir / "board.sock")


@pytest.mark.parametrize("mode", [0o775, 0o777])
def test_the_server_refuses_a_socket_dir_others_can_write(socket_dir, conn, mode):
    socket_dir.chmod(mode)
    with pytest.raises(bs.ConfigError, match="writable"):
        bs.serve(_config(), socket_dir / "board.sock")


def test_the_server_will_not_replace_a_file_at_its_socket_path(socket_dir, conn):
    victim = socket_dir / "board.sock"
    victim.write_text("not a socket")
    with pytest.raises(bs.ConfigError, match="not this account's socket"):
        bs.serve(_config(), victim)
    assert victim.read_text() == "not a socket"


def test_an_unknown_socket_group_fails_before_binding(socket_dir, conn):
    with pytest.raises(bs.ConfigError, match="socket_group"):
        bs.serve(_config(socket_group="no-such-group-kbs"), socket_dir / "board.sock")
    assert not (socket_dir / "board.sock").exists()
