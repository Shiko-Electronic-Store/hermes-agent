"""Board server policy: an agent uid never uses ``force``, never names a run, and acts as a run only with
the token the server minted for it; an operator uid keeps every override.

CI runs as one uid, so the policy is driven through :meth:`BoardServer.handle` with the peer uid the
kernel would report; the socket tests then show that the uid really comes from ``SO_PEERCRED`` (and is
mapped through the same policy). The kernel boundary itself (file modes, a second account) is proved on
the host by the acceptance script, not here.
"""
from __future__ import annotations

import functools
import json
import os
import shutil
import socket
import struct
import tempfile
import time
import contextlib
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
    from hermes_cli.plugins import get_plugin_manager
    get_plugin_manager()._discovered = True  # no on-disk plugins in the test home; skip discovery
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


def _call(srv, uid, verb, *args, run_token=None, board=None, peer_pid=None, **kwargs):
    return srv.handle(uid, {"v": 1, "verb": verb, "args": bs.to_wire(list(args)),
                            "kwargs": bs.to_wire(kwargs), "run_token": run_token, "board": board},
                      peer_pid=peer_pid)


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
              run_token=token))

    assert not _run_open(conn, run_id)
    assert _row(conn, tid)["claim_lock"] is None
    assert _row(conn, tid)["consecutive_failures"] == 1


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

    start.instances = started
    yield start
    for srv, thread, errors in started:
        srv.shutdown()
        thread.join(10)
        assert not errors, errors
    assert not (socket_dir / "board.sock").exists(), "a clean shutdown removes the socket"


def test_the_kernel_reported_uid_decides_the_principal(live_server, conn):
    me = os.getuid()
    path = live_server(_config(operator_uids=frozenset({me}), allow_root=me == 0))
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
    path = live_server(_config(operator_uids=frozenset({os.getuid()}), allow_root=os.getuid() == 0, io_timeout_s=0.5))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(str(path))
        sock.sendall(struct.pack(">I", 100) + b"{")  # then nothing
        assert sock.recv(1) == b"", "the server must hang up on a stalled sender"


def test_connections_beyond_the_cap_are_turned_away(live_server, conn):
    path = live_server(_config(operator_uids=frozenset({os.getuid()}), allow_root=os.getuid() == 0, max_connections=1, io_timeout_s=5))
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    holder.connect(str(path))
    holder.sendall(struct.pack(">I", 100))  # holds the only slot mid-frame
    _wait_until(lambda: live_server.instances[-1][0].slots._value == 0)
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


# Regression coverage for the board boundary review (PR #19).

@pytest.mark.parametrize("verb", ["complete_task", "request_review"])
@pytest.mark.parametrize("metadata", [
    {"_staged_artifacts": ["victim"]}, {"_private": "value"},
    {"nested": {"_staged_artifacts": []}}, {"nested": [b"wire bytes"]},
])
def test_metadata_is_rejected_before_kernel_side_effects(server, conn, tmp_path, monkeypatch, verb, metadata):
    tid, run_id, token = _implementer_run(conn)
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep me")
    if "_staged_artifacts" in metadata:
        metadata = {"_staged_artifacts": [str(victim)], "artifacts": [str(victim)]}
    before = _event_ids(conn, tid)

    def unexpected(*args, **kwargs):
        pytest.fail("invalid metadata must never reach artifact staging")

    monkeypatch.setattr(kb, "_stage_completion_artifacts", unexpected)
    monkeypatch.setattr(kbc, "connect", unexpected)
    _refused(_call(server, AGENT_UID, verb, tid, summary="ready", metadata=metadata,
                   run_token=token), "BadRequest")
    assert victim.read_bytes() == b"keep me"
    assert kb.list_attachments(conn, tid) == []
    assert _run_open(conn, run_id) and _event_ids(conn, tid) == before
    assert not kb.task_attachments_dir(tid).exists()


@pytest.mark.parametrize("tid", [None, 1, "", ".", "..", "../escape", "a/b", "a\\b", "/tmp/escape",
                                  "C:\\escape", "has space", "a\t", "a\n", "nul\x00id", "x..y"])
def test_invalid_attachment_task_ids_are_bad_requests(server, tid):
    _refused(_call(server, AGENT_UID, "store_attachment_bytes", tid, "file", b"x"), "BadRequest")


@pytest.mark.parametrize("peer,named", [(None, 123), (False, 123), (0, 123), (-1, 123),
                                        (123, 124), (123, True), (123, "123")])
def test_agent_cannot_register_another_process(server, conn, peer, named):
    tid, run_id, token = _implementer_run(conn)
    before = _event_ids(conn, tid)
    _refused(_call(server, AGENT_UID, "adopt_worker_pid", tid, run_id, named,
                   peer_pid=peer, run_token=token), "PolicyRefused")
    assert _row(conn, tid)["worker_pid"] is None and _event_ids(conn, tid) == before


def test_agent_registers_only_its_peer_pid(server, conn):
    tid, run_id, token = _implementer_run(conn)
    pid = os.getpid()
    assert _ok(_call(server, AGENT_UID, "adopt_worker_pid", tid, run_id, pid,
                     peer_pid=pid, run_token=token)) is True
    assert _row(conn, tid)["worker_pid"] == pid


def test_peer_pid_matches_the_os_process():
    with contextlib.ExitStack() as stack:
        left, right = socket.socketpair()
        stack.enter_context(left)
        stack.enter_context(right)
        assert bs.peer_pid(left) == os.getpid()


@pytest.mark.parametrize("kwargs", [{"release_claim": False}, {"release_claim": True},
                                    {"end_run": False}, {"end_run": True},
                                    {"outcome": "completed"}, {"outcome": "review_requested"}])
def test_failure_report_refuses_agent_lifecycle_overrides(server, conn, kwargs):
    tid, run_id, token = _implementer_run(conn)
    before = _event_ids(conn, tid)
    _refused(_call(server, AGENT_UID, "record_task_failure", tid, "boom", run_token=token,
                   **({"outcome": "crashed"} | kwargs)), "PolicyRefused")
    assert _run_open(conn, run_id) and _event_ids(conn, tid) == before


@pytest.mark.parametrize("key", ["retry_status", "sticky", "infrastructure", "protocol_violations",
                                 "protocol_violation_limit", "terminal_provider", "effective_limit",
                                 "limit_source", "failures", "trigger_outcome", "_private"])
def test_failure_report_refuses_reserved_event_keys(server, conn, key):
    tid, run_id, token = _implementer_run(conn)
    _refused(_call(server, AGENT_UID, "record_task_failure", tid, "boom", outcome="crashed",
                   event_payload_extra={key: "forged"}, run_token=token), "PolicyRefused")
    assert _run_open(conn, run_id)


@pytest.mark.parametrize("extra", [["x"], {"nested": {}}, {"nested": []}, {"blob": b"bytes"}])
def test_failure_report_extras_must_be_flat(server, conn, extra):
    tid, run_id, token = _implementer_run(conn)
    _refused(_call(server, AGENT_UID, "record_task_failure", tid, "boom", outcome="crashed",
                   event_payload_extra=extra, run_token=token), "PolicyRefused")
    assert _run_open(conn, run_id)


def _interleave_before_begin(monkeypatch, action):
    original = kbc._execute_boundary_with_retry
    done = False

    def boundary(conn, sql):
        nonlocal done
        if sql == "BEGIN IMMEDIATE" and not done:
            done = True
            action()
        return original(conn, sql)

    monkeypatch.setattr(kbc, "_execute_boundary_with_retry", boundary)


@pytest.mark.parametrize("verb,kwargs,error", [
    ("edit_task", {"title": "forged"}, "PolicyRefused"),
    ("heartbeat_worker", {"note": "stale implementer"}, "RunTokenError"),
])
@pytest.mark.parametrize("claim_review", [False, True])
def test_review_transition_before_write_lock_is_refused_atomically(
        server, conn, monkeypatch, verb, kwargs, error, claim_review):
    tid, run_id, token = _implementer_run(conn)
    transitioned = []

    def review():
        assert kb.request_review(conn, tid, summary="ready", reviewer="reviewer", expected_run_id=run_id)
        if claim_review:
            assert kb.claim_review_task(conn, tid) is not None
        transitioned.extend(_event_ids(conn, tid))

    _interleave_before_begin(monkeypatch, review)
    _refused(_call(server, AGENT_UID, verb, tid, **kwargs), error)
    assert _event_ids(conn, tid) == transitioned
    assert _row(conn, tid)["title"] == "build it"
    assert kb.in_review_phase(conn, tid)


def test_stale_heartbeat_token_cannot_extend_successor_with_same_lock(server, conn, monkeypatch):
    tid, run_id, token = _implementer_run(conn)
    lock = _row(conn, tid)["claim_lock"]
    successor = []

    def replace_run():
        assert kb.request_review(conn, tid, summary="ready", reviewer="reviewer", expected_run_id=run_id)
        assert kb.claim_review_task(conn, tid, claimer=lock) is not None
        conn.execute("UPDATE tasks SET claim_expires = 1 WHERE id = ?", (tid,))
        successor.append(_row(conn, tid)["current_run_id"])

    _interleave_before_begin(monkeypatch, replace_run)
    _refused(_call(server, AGENT_UID, "heartbeat_claim", tid, run_token=token), "RunTokenError")
    assert successor[0] != run_id
    assert _row(conn, tid)["claim_expires"] == 1


@pytest.mark.parametrize("timeout", [float("nan"), float("inf"), -float("inf"), 1e300,
                                     10**1000, True, False, "30", None, 0, -1])
def test_config_rejects_invalid_timeouts(timeout):
    with pytest.raises(bs.ConfigError, match="io_timeout_s"):
        _config(io_timeout_s=timeout)


def test_root_operator_list_requires_explicit_allow_root():
    with pytest.raises(bs.ConfigError, match="allow_root"):
        _config(operator_uids=frozenset({0}), allow_root=False)
    # Runtime lookup also fails closed if an old/unvalidated config contains 0.
    cfg = _config()
    object.__setattr__(cfg, "operator_uids", frozenset({0}))
    assert cfg.principal_for(0) is None


def test_config_symlink_is_refused(tmp_path):
    real = tmp_path / "real.yaml"
    real.write_text(f"operator_uids: [{OPERATOR_UID}]\n")
    real.chmod(0o600)
    link = tmp_path / "link.yaml"
    link.symlink_to(real)
    with pytest.raises(bs.ConfigError):
        bs.load_config(link)


@pytest.mark.parametrize("kind", ["symlink", "writable_ancestor"])
def test_socket_parent_chain_must_be_trusted(socket_dir, conn, kind):
    parent = socket_dir / "parent"
    parent.mkdir()
    leaf = parent / "leaf"
    leaf.mkdir()
    if kind == "symlink":
        alias = socket_dir / "alias"
        alias.symlink_to(parent, target_is_directory=True)
        path = alias / "board.sock"
    else:
        parent.chmod(0o777)
        path = leaf / "board.sock"
    with pytest.raises(bs.ConfigError):
        bs.serve(_config(), path)
    assert not (leaf / "board.sock").exists()


def test_second_server_cannot_unlink_the_live_socket(live_server):
    cfg = _config(operator_uids=frozenset({os.getuid()}), allow_root=os.getuid() == 0)
    path = live_server(cfg)
    before = path.stat()
    with pytest.raises(bs.ConfigError, match="already running"):
        bs.serve(cfg, path)
    assert (path.stat().st_dev, path.stat().st_ino) == (before.st_dev, before.st_ino)
    assert BoardClient(path, expected_server_uid=os.getuid()).call("create_task", title="still serving")


def test_shutdown_never_unlinks_a_replacement_socket(live_server, socket_dir):
    path = live_server(_config())
    replacement = socket_dir / "replacement.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as other:
        other.bind(str(replacement))
        os.replace(replacement, path)
        srv, thread, errors = live_server.instances[-1]
        srv.shutdown()
        thread.join(10)
        assert not errors and not thread.is_alive()
        assert path.exists(), "shutdown must preserve another socket's inode"
        path.unlink()  # fixture owns and removes this test's replacement


def test_frame_timeout_is_a_single_deadline_for_header_and_body(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(bs.time, "monotonic", lambda: now[0])

    class Trickle:
        data = bytearray(struct.pack(">I", 10) + b" " * 10)
        timeouts = []

        def settimeout(self, value):
            self.timeouts.append(value)

        def recv(self, n):
            now[0] += 0.2
            return bytes([self.data.pop(0)])

    sock = Trickle()
    with pytest.raises(socket.timeout):
        bs.recv_frame(sock, timeout_s=1.0)
    assert sock.timeouts[0] == 1.0 and sock.timeouts[-1] < 0.3
    assert len(sock.data) >= 9, "trickle must expire before the whole body is read"


def _wait_until(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline, "condition did not become true"
        time.sleep(0.01)


def test_agents_cannot_consume_the_reserved_operator_slot(live_server, monkeypatch):
    path = live_server(_config(max_connections=2, io_timeout_s=5))
    identities = iter([AGENT_UID, AGENT_UID, OPERATOR_UID])
    monkeypatch.setattr(bs, "peer_uid", lambda sock: next(identities))
    srv, _, _ = live_server.instances[-1]
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as holder:
        holder.connect(str(path))
        holder.sendall(struct.pack(">I", 100))
        _wait_until(lambda: srv.agent_slots._value == 0)
        assert "too many connections" in _raw(path, b"")["error"]["message"]
        request = {"v": 1, "verb": "create_task", "kwargs": {"title": "operator still admitted"}}
        body = json.dumps(request).encode()
        assert _raw(path, struct.pack(">I", len(body)) + body)["ok"]


def test_closed_server_rejects_requests_without_reopening_keepers(server, conn, monkeypatch):
    _ok(_call(server, AGENT_UID, "create_task", title="before shutdown"))
    assert server._keepers
    server.begin_shutdown()
    server.close()

    def unexpected(*args, **kwargs):
        pytest.fail("closed server cannot open a database")

    monkeypatch.setattr(kbc, "connect", unexpected)
    _refused(_call(server, AGENT_UID, "create_task", title="late"), "BoardServerError")
    assert server._keepers == {}


def test_shutdown_unblocks_idle_handlers_before_closing_keepers(live_server, monkeypatch):
    path = live_server(_config(operator_uids=frozenset({os.getuid()}), allow_root=os.getuid() == 0,
                               io_timeout_s=10))
    srv, thread, errors = live_server.instances[-1]
    BoardClient(path, expected_server_uid=os.getuid()).call("create_task", title="keep DB open")
    observed = []
    original_close = srv.board_server.close

    def close_after_drain():
        observed.append(len(srv.active_threads))
        original_close()

    monkeypatch.setattr(srv.board_server, "close", close_after_drain)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as idle:
        idle.settimeout(3)
        idle.connect(str(path))
        idle.sendall(struct.pack(">I", 100))
        _wait_until(lambda: bool(srv.active_threads))
        srv.shutdown()
        thread.join(3)
        try:
            assert idle.recv(1) == b""
        except ConnectionResetError:
            pass
    assert not thread.is_alive() and not errors
    assert observed == [0] and srv.board_server._keepers == {}


def test_run_token_is_deleted_on_end_and_run_delete(conn):
    tid, run_id, token = _implementer_run(conn)
    assert bs.verify_run_token(conn, tid, token)[0] == run_id
    assert kb.request_review(conn, tid, summary="ready", expected_run_id=run_id)
    assert conn.execute("SELECT 1 FROM board_run_tokens WHERE run_id = ?", (run_id,)).fetchone() is None
    assert kb.claim_review_task(conn, tid) is not None
    new_run = _row(conn, tid)["current_run_id"]
    bs.issue_run_token(conn, tid, new_run)
    conn.execute("DELETE FROM task_runs WHERE id = ?", (new_run,))
    assert conn.execute("SELECT COUNT(*) FROM board_run_tokens").fetchone()[0] == 0


@pytest.mark.parametrize("age", [0, 300, 301])
def test_ended_run_reporting_token_has_bounded_one_shot_grace(server, conn, monkeypatch, age):
    tid, run_id, token = _implementer_run(conn)
    now = int(time.time())
    monkeypatch.setattr(bs.time, "time", lambda: now)
    pid = os.getpid()
    _ok(_call(server, AGENT_UID, "bind_worker", tid, run_token=token, peer_pid=pid))
    # Freeze an old verdict, including the exact inclusive expiry boundary.
    conn.execute("UPDATE tasks SET status='done', current_run_id=NULL, claim_lock=NULL WHERE id=?", (tid,))
    conn.execute("UPDATE task_runs SET ended_at=? WHERE id=?", (now - age, run_id))
    assert conn.execute("SELECT 1 FROM board_run_tokens WHERE run_id=?", (run_id,)).fetchone() is None
    row = conn.execute("SELECT expires_at FROM board_reporting_tokens WHERE run_id=?", (run_id,)).fetchone()
    assert row[0] == now - age + bs.REPORTING_TOKEN_GRACE_SECONDS
    # A reporting capability never authorizes another lifecycle write.
    _refused(_call(server, AGENT_UID, "block_task", tid, reason="late", run_token=token), "RunTokenError")
    lost = _call(server, AGENT_UID, "record_worker_lost", tid, reason="late", run_token=token)
    if age <= bs.REPORTING_TOKEN_GRACE_SECONDS:
        assert _ok(lost) is False  # authenticated ended-run note, without a current running claim
    else:
        _refused(lost, "RunTokenError")
    reply = _call(server, AGENT_UID, "record_worker_result", tid, run_token=token,
                  peer_pid=pid, exit_code=0, last_output="done")
    if age <= bs.REPORTING_TOKEN_GRACE_SECONDS:
        assert _ok(reply) is True
        _refused(_call(server, AGENT_UID, "record_worker_result", tid, run_token=token,
                       peer_pid=pid, exit_code=1, last_output="conflicting"), "RunTokenError")
        _refused(_call(server, AGENT_UID, "record_worker_result", tid, run_token=token,
                       peer_pid=pid, exit_code=0, last_output="done"), "RunTokenError")
        assert conn.execute("SELECT COUNT(*) FROM task_events WHERE run_id=? AND kind='worker_result'",
                            (run_id,)).fetchone()[0] == 1
    else:
        _refused(reply, "RunTokenError")
        assert conn.execute("SELECT COUNT(*) FROM task_events WHERE run_id=? AND kind='worker_result'",
                            (run_id,)).fetchone()[0] == 0
    assert conn.execute("SELECT 1 FROM board_reporting_tokens WHERE run_id=?", (run_id,)).fetchone() is None


@pytest.mark.parametrize("field,value", [("exit_code", 1), ("last_output", "conflicting"),
                                       ("pid", 999999), ("claim_lock", "different")])
def test_worker_results_are_idempotent_and_conflicts_never_append(conn, field, value):
    from hermes_cli import kanban_worker_events as events
    tid, run_id, token = _implementer_run(conn)
    args = dict(run_id=run_id, claim_lock=_row(conn, tid)["claim_lock"], pid=os.getpid(),
                exit_code=0, last_output="done")
    assert events.bind_worker(conn, tid, **{k: args[k] for k in ("run_id", "claim_lock", "pid")})["status"] == "bound"
    assert events.record_worker_result(conn, tid, **args) is True
    assert events.record_worker_result(conn, tid, **args) is True
    assert events.record_worker_result(conn, tid, **(args | {field: value})) is False
    assert conn.execute("SELECT COUNT(*) FROM task_events WHERE run_id=? AND kind='worker_result'",
                        (run_id,)).fetchone()[0] == 1
    assert bs.verify_run_token(conn, tid, token)[0] == run_id, "active-run tokens must remain usable"
    assert kb.complete_task(conn, tid, summary="done", result="done", expected_run_id=run_id)
    assert events.record_worker_result(conn, tid, **args) is True  # direct retry after the verdict
    assert conn.execute("SELECT 1 FROM board_reporting_tokens WHERE run_id=?", (run_id,)).fetchone() is None


def test_result_guard_rechecks_reporting_token_after_begin(server, conn, monkeypatch):
    tid, run_id, token = _implementer_run(conn)
    pid = os.getpid()
    _ok(_call(server, AGENT_UID, "bind_worker", tid, run_token=token, peer_pid=pid))
    assert kb.complete_task(conn, tid, summary="done", result="done", expected_run_id=run_id)

    def retire():
        conn.execute("DELETE FROM board_reporting_tokens WHERE run_id=?", (run_id,))

    _interleave_before_begin(monkeypatch, retire)
    _refused(_call(server, AGENT_UID, "record_worker_result", tid, run_token=token,
                   peer_pid=pid, exit_code=0), "RunTokenError")
    assert conn.execute("SELECT COUNT(*) FROM task_events WHERE run_id=? AND kind='worker_result'",
                        (run_id,)).fetchone()[0] == 0


def test_late_result_reports_only_its_ended_run_with_a_successor_present(server, conn):
    tid, run_id, token = _implementer_run(conn)
    pid = os.getpid()
    _ok(_call(server, AGENT_UID, "bind_worker", tid, run_token=token, peer_pid=pid))
    assert kb.reclaim_task(conn, tid, force=True)
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    successor = _row(conn, tid)["current_run_id"]
    successor_token = bs.issue_run_token(conn, tid, successor)
    assert _ok(_call(server, AGENT_UID, "record_worker_result", tid, run_token=token,
                     peer_pid=pid, exit_code=1)) is True
    assert _row(conn, tid)["current_run_id"] == successor and _run_open(conn, successor)
    assert bs.verify_run_token(conn, tid, successor_token)[0] == successor
    assert conn.execute("SELECT run_id FROM task_events WHERE task_id=? AND kind='worker_result'",
                        (tid,)).fetchone()[0] == run_id


@pytest.mark.parametrize("operation", ["verify", "issue", "gc"])
def test_expired_reporting_tokens_are_purged(conn, monkeypatch, operation):
    tid, run_id, _ = _implementer_run(conn)
    now = int(time.time())
    monkeypatch.setattr(bs.time, "time", lambda: now)
    conn.execute("UPDATE task_runs SET ended_at=? WHERE id=?",
                 (now - bs.REPORTING_TOKEN_GRACE_SECONDS - 1, run_id))
    if operation == "gc":
        kb.gc_events(conn)
    else:
        other = kb.create_task(conn, title="another", assignee="dev")
        kb.claim_task(conn, other)
        other_run = _row(conn, other)["current_run_id"]
        if operation == "issue":
            bs.issue_run_token(conn, other, other_run)
        else:
            with pytest.raises(bs.RunTokenError):
                bs.verify_token_run(conn, other, "unknown")
    assert conn.execute("SELECT COUNT(*) FROM board_reporting_tokens").fetchone()[0] == 0


@pytest.mark.parametrize("nested", [False, True])
def test_ensure_tables_steady_state_performs_no_writes(conn, nested):
    with kbc.write_txn(conn) if nested else contextlib.nullcontext():
        bs.ensure_tables(conn)
        statements = []
        version = conn.execute("PRAGMA schema_version").fetchone()[0]
        changes = conn.total_changes
        conn.set_trace_callback(statements.append)
        try:
            bs.ensure_tables(conn)
        finally:
            conn.set_trace_callback(None)
        assert statements and all(sql.lstrip().upper().startswith("SELECT ") for sql in statements)
        assert conn.execute("PRAGMA schema_version").fetchone()[0] == version
        assert conn.total_changes == changes
        assert conn.in_transaction is nested


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("trigger_current", [False, True])
@pytest.mark.parametrize("revision_table_exists", [False, True])
@pytest.mark.parametrize("fail_reconciliation, failure_stage", [
    (False, None), (True, "cleanup"), (True, "revision"),
])
def test_ensure_tables_upgrade_reconciles_orphans_atomically(
        conn, nested, trigger_current, revision_table_exists, fail_reconciliation, failure_stage):
    import sqlite3

    tid, run_id, token = _implementer_run(conn)
    if not trigger_current:
        conn.execute("DROP TRIGGER board_tokens_run_ended")
        conn.execute("CREATE TRIGGER board_tokens_run_ended AFTER UPDATE OF ended_at ON task_runs "
                     "WHEN NEW.ended_at IS NOT NULL BEGIN DELETE FROM board_run_tokens WHERE run_id=NEW.id; END")
    if revision_table_exists:
        conn.execute("DELETE FROM board_server_meta WHERE key='reporting_tokens_rev'")
    else:
        conn.execute("DROP TABLE board_server_meta")
    conn.execute("UPDATE task_runs SET ended_at=? WHERE id=?", (int(time.time()), run_id))
    # Reproduce an orphan left by a run ending during the former autocommit DDL gap.
    conn.execute("INSERT INTO board_run_tokens VALUES (?, ?, ?, ?)",
                 (run_id, tid, bs._hash_token(token), int(time.time())))
    old_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='board_tokens_run_ended'").fetchone()[0]
    version = conn.execute("PRAGMA schema_version").fetchone()[0]
    writes = []

    def authorize(action, table, *args):
        if action in (sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_INDEX,
                      sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_DROP_TRIGGER,
                      sqlite3.SQLITE_DELETE, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE):
            writes.append((action, table, conn.in_transaction))
        if ((failure_stage == "cleanup" and action == sqlite3.SQLITE_DELETE and table == "board_run_tokens")
                or (failure_stage == "revision" and action == sqlite3.SQLITE_INSERT
                    and table == "board_server_meta")):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with kbc.write_txn(conn) if nested else contextlib.nullcontext():
        conn.set_authorizer(authorize)
        try:
            if fail_reconciliation:
                with pytest.raises(sqlite3.DatabaseError):
                    bs.ensure_tables(conn)
            else:
                bs.ensure_tables(conn)
        finally:
            conn.set_authorizer(None)
        assert writes and all(in_txn for _, _, in_txn in writes), (
            "all DDL and reconciliation must hold the transaction")
        if trigger_current:
            assert not any(action in (sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_DROP_TRIGGER)
                           and table == "board_tokens_run_ended" for action, table, _ in writes)
        assert conn.in_transaction is nested
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='board_tokens_run_ended'").fetchone()[0]
        remaining = conn.execute("SELECT COUNT(*) FROM board_run_tokens WHERE run_id=?", (run_id,)).fetchone()[0]
        if fail_reconciliation:
            assert sql == old_sql and remaining == 1
            assert conn.execute("PRAGMA schema_version").fetchone()[0] == version
            assert bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                     "AND name='board_server_meta'").fetchone()) is revision_table_exists
            if revision_table_exists:
                assert conn.execute("SELECT value FROM board_server_meta "
                                    "WHERE key='reporting_tokens_rev'").fetchone() is None
            # A failed reconciliation must remain retryable, including inside a caller's transaction.
            bs.ensure_tables(conn)
        else:
            assert "board_reporting_tokens" in sql and remaining == 0
        assert conn.execute("SELECT COUNT(*) FROM board_run_tokens WHERE run_id=?", (run_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT value FROM board_server_meta "
                            "WHERE key='reporting_tokens_rev'").fetchone()[0] == '2'
        # Once reconciled and stamped, every subsequent call must be SELECT-only.
        statements = []
        version = conn.execute("PRAGMA schema_version").fetchone()[0]
        changes = conn.total_changes
        conn.set_trace_callback(statements.append)
        try:
            bs.ensure_tables(conn)
            bs.ensure_tables(conn)
        finally:
            conn.set_trace_callback(None)
        assert statements and all(sql.lstrip().upper().startswith("SELECT ") for sql in statements)
        assert conn.execute("PRAGMA schema_version").fetchone()[0] == version
        assert conn.total_changes == changes
        assert conn.in_transaction is nested


def test_reporting_trigger_upgrades_old_cleanup_and_does_not_extend_grace(conn):
    tid, run_id, token = _implementer_run(conn)
    conn.execute("DROP TRIGGER board_tokens_run_ended")
    conn.execute("CREATE TRIGGER board_tokens_run_ended AFTER UPDATE OF ended_at ON task_runs "
                 "WHEN NEW.ended_at IS NOT NULL BEGIN DELETE FROM board_run_tokens WHERE run_id=NEW.id; END")
    bs.ensure_tables(conn)
    now = int(time.time())
    conn.execute("UPDATE task_runs SET ended_at=? WHERE id=?", (now, run_id))
    row = conn.execute("SELECT task_id, token_hash, expires_at FROM board_reporting_tokens WHERE run_id=?",
                       (run_id,)).fetchone()
    assert tuple(row) == (tid, bs._hash_token(token), now + bs.REPORTING_TOKEN_GRACE_SECONDS)
    conn.execute("UPDATE task_runs SET ended_at=? WHERE id=?", (now + 200, run_id))
    assert conn.execute("SELECT expires_at FROM board_reporting_tokens WHERE run_id=?",
                        (run_id,)).fetchone()[0] == now + bs.REPORTING_TOKEN_GRACE_SECONDS
    conn.execute("DELETE FROM task_runs WHERE id=?", (run_id,))
    assert conn.execute("SELECT COUNT(*) FROM board_reporting_tokens").fetchone()[0] == 0


@pytest.mark.parametrize("operation", ["delete_archived_task", "gc_events"])
def test_event_actor_cleanup_tracks_deleted_events(server, conn, operation):
    tid = _ok(_call(server, AGENT_UID, "create_task", title="old task"))
    _ok(_call(server, AGENT_UID, "add_comment", tid, "worker", "old comment"))
    _ok(_call(server, OPERATOR_UID, "archive_task", tid, force=True))
    conn.execute("UPDATE task_events SET created_at = 1 WHERE task_id = ?", (tid,))
    before = conn.execute("SELECT COUNT(*) FROM board_event_actors").fetchone()[0]
    assert before > 0
    if operation == "delete_archived_task":
        assert kb.delete_archived_task(conn, tid)
        assert conn.execute("SELECT COUNT(*) FROM board_event_actors").fetchone()[0] == 0
    else:
        assert kb.gc_events(conn, older_than_seconds=0) > 0
        assert conn.execute("SELECT COUNT(*) FROM board_event_actors").fetchone()[0] < before
    assert conn.execute("SELECT COUNT(*) FROM board_event_actors a LEFT JOIN task_events e "
                        "ON a.event_id = e.id WHERE e.id IS NULL").fetchone()[0] == 0


@pytest.mark.parametrize("kind", ["symlink_parent", "writable_ancestor", "nonregular"])
def test_config_parent_chain_and_file_type_are_trusted(tmp_path, kind):
    parent = tmp_path / "parent"
    parent.mkdir()
    real = parent / "config.yaml"
    real.write_text(f"operator_uids: [{OPERATOR_UID}]\n")
    real.chmod(0o600)
    if kind == "symlink_parent":
        alias = tmp_path / "alias"
        alias.symlink_to(parent, target_is_directory=True)
        path = alias / "config.yaml"
    elif kind == "writable_ancestor":
        parent.chmod(0o777)
        leaf = parent / "leaf"
        leaf.mkdir()
        path = leaf / "config.yaml"
        path.write_text(real.read_text())
    else:
        path = parent / "fifo"
        os.mkfifo(path)
    with pytest.raises(bs.ConfigError):
        bs.load_config(path)


def test_config_is_read_from_the_validated_descriptor(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text(f"operator_uids: [{OPERATOR_UID}]\n")
    path.chmod(0o600)
    replacement = tmp_path / "replacement.yaml"
    replacement.write_text(f"operator_uids: [{STRANGER_UID}]\n")
    replacement.chmod(0o600)
    original = os.open

    def swap_after_open(name, flags, *args, **kwargs):
        fd = original(name, flags, *args, **kwargs)
        if name == path.name:
            os.replace(replacement, path)
        return fd

    monkeypatch.setattr(bs.os, "open", swap_after_open)
    assert bs.load_config(path).operator_uids == frozenset({OPERATOR_UID})


def test_active_unlocked_socket_is_not_removed(socket_dir, conn):
    path = socket_dir / "board.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen(1)
        identity = path.stat().st_ino
        with pytest.raises(bs.ConfigError, match="already running"):
            bs.serve(_config(), path)
        assert path.stat().st_ino == identity


def test_live_trickling_connection_expires_at_total_deadline(live_server):
    path = live_server(_config(operator_uids=frozenset({os.getuid()}), allow_root=os.getuid() == 0,
                               io_timeout_s=0.2))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(2)
        sock.connect(str(path))
        start = time.monotonic()
        # Every individual byte arrives well inside a per-recv timeout.
        for byte in struct.pack(">I", 100) + b" " * 10:
            try:
                sock.sendall(bytes([byte]))
            except OSError:
                break
            time.sleep(0.06)
        assert sock.recv(1) == b""
        assert time.monotonic() - start < 1.0


def test_shutdown_waits_for_inflight_mutation_and_rejects_new_work(live_server, monkeypatch):
    path = live_server(_config(operator_uids=frozenset({os.getuid()}), allow_root=os.getuid() == 0))
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = kb.create_task

    @functools.wraps(original)
    def slow_create(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        result = original(*args, **kwargs)
        finished.set()
        return result

    monkeypatch.setattr(kb, "create_task", slow_create)
    outcomes = []

    def call():
        try:
            outcomes.append(BoardClient(path, expected_server_uid=os.getuid()).call("create_task", title="in flight"))
        except (OSError, RuntimeError) as exc:
            outcomes.append(exc)

    caller = threading.Thread(target=call)
    caller.start()
    assert entered.wait(3)
    srv, thread, errors = live_server.instances[-1]
    closed = []
    original_close = srv.board_server.close

    def close():
        closed.append(finished.is_set())
        original_close()

    monkeypatch.setattr(srv.board_server, "close", close)
    stopper = threading.Thread(target=srv.shutdown)
    stopper.start()
    try:
        assert srv.board_server._shutdown_requested.wait(3)
        assert not closed
        release.set()
        stopper.join(5)
        caller.join(5)
        thread.join(5)
        assert not stopper.is_alive() and not caller.is_alive() and not thread.is_alive()
        assert finished.is_set() and closed == [True] and not errors
        assert outcomes and isinstance(outcomes[0], str)
        _refused(_call(srv.board_server, os.getuid(), "create_task", title="late"), "BoardServerError")
        assert srv.board_server._keepers == {}
    finally:
        release.set()
        caller.join(5)
        stopper.join(5)


def test_task_deletion_removes_token_rows(conn):
    tid, run_id, token = _implementer_run(conn)
    # Delete an archived task carrying an orphaned open historical run (legacy
    # state); deletion must clean tokens even when no end-run update occurs.
    conn.execute("UPDATE tasks SET status = 'archived', current_run_id = NULL WHERE id = ?", (tid,))
    assert conn.execute("SELECT 1 FROM board_run_tokens WHERE run_id = ?", (run_id,)).fetchone()
    assert kb.delete_archived_task(conn, tid)
    assert conn.execute("SELECT COUNT(*) FROM board_run_tokens").fetchone()[0] == 0


@pytest.mark.parametrize("outcome", ["iteration_limit", "crashed", "failed", "timed_out", "error"])
def test_safe_failure_outcomes_release_and_end_the_run(server, conn, outcome):
    tid, run_id, token = _implementer_run(conn)
    _ok(_call(server, AGENT_UID, "record_task_failure", tid, "worker failure", outcome=outcome,
              event_payload_extra={"diagnostic": "safe", "attempt": 1}, run_token=token))
    assert not _run_open(conn, run_id)
    assert _row(conn, tid)["claim_lock"] is None
    assert _row(conn, tid)["consecutive_failures"] == 1



def test_worker_pid_binding_uses_real_socket_peer_credentials(live_server, conn, monkeypatch):
    path = live_server(_config())
    monkeypatch.setattr(bs, "peer_uid", lambda sock: AGENT_UID)
    tid, run_id, token = _implementer_run(conn)
    client = BoardClient(path, expected_server_uid=os.getuid())
    with pytest.raises(BoardPolicyError, match="peer process"):
        client.call("adopt_worker_pid", tid, run_id, os.getpid() + 1, run_token=token)
    assert _row(conn, tid)["worker_pid"] is None
    assert client.call("adopt_worker_pid", tid, run_id, os.getpid(), run_token=token)
    assert _row(conn, tid)["worker_pid"] == os.getpid()


def test_root_username_in_config_also_requires_allow_root(tmp_path):
    path = tmp_path / "root.yaml"
    path.write_text("operator_uids: [root]\nallow_root: false\n")
    path.chmod(0o600)
    with pytest.raises(bs.ConfigError, match="allow_root"):
        bs.load_config(path)


def test_socket_permissions_never_follow_a_replacement_symlink(socket_dir):
    path = socket_dir / "board.sock"
    victim = socket_dir / "victim"
    victim.write_bytes(b"keep")
    victim.chmod(0o600)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        st = path.stat()
        path.unlink()
        path.symlink_to(victim)
        fd = bs._trusted_directory(socket_dir, strict_leaf=True)
        try:
            with pytest.raises(bs.ConfigError, match="replaced"):
                bs._set_socket_permissions(fd, path.name, (st.st_dev, st.st_ino), -1)
        finally:
            os.close(fd)
        assert victim.stat().st_mode & 0o777 == 0o600
        path.unlink()
