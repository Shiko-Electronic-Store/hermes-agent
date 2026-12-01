"""``hermes kanban`` in boundary mode: writes go to the board server, which decides ``force`` from the
kernel-reported uid; nothing the CLI's environment says (``HERMES_SESSION_ID``, run ids) changes that.

The server runs in-process on a real Unix socket. CI has one uid, so the agent case patches what the
server's ``SO_PEERCRED`` lookup returns; the client's own check of the server uid stays real.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import tempfile
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_board_route as route
from hermes_cli import kanban_board_server as bs
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

AGENT_UID = 42001
OTHER_OPERATOR_UID = 41001

pytestmark = pytest.mark.skipif(os.name != "posix", reason="boundary mode is POSIX only")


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
    """Start a board server and point the CLI at it. ``as_agent=True``: the server sees this process
    as the agent account (what ``SO_PEERCRED`` reports for it on a real host)."""
    folder = Path(tempfile.mkdtemp(prefix="kbr-", dir="/var/tmp"))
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


def _cli(capsys, *argv) -> tuple[int, str, str]:
    wrap = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(wrap.add_subparsers(dest="_top"))
    args = wrap.parse_args(["kanban", *argv])
    rc = kc.kanban_command(args)
    out, err = capsys.readouterr()
    return rc, out, err


def _status(conn, tid):
    return conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0]


def _parked_review_card(conn):
    tid = kb.create_task(conn, title="implement the thing", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    assert kb.request_review(conn, tid, summary="implementation ready", reviewer="orchestrator",
                             expected_run_id=kb._current_run_id(conn, tid)) is True
    return tid


def _review_run(conn):
    tid = _parked_review_card(conn)
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    return tid, kb._current_run_id(conn, tid)


def _actors(conn, tid):
    bs.ensure_tables(conn)
    return {r[0] for r in conn.execute(
        "SELECT a.actor FROM board_event_actors a JOIN task_events e ON e.id = a.event_id WHERE e.task_id = ?",
        (tid,))}


# --- configuration -----------------------------------------------------------------------------------

def test_no_board_server_means_no_boundary(conn):
    assert route.boundary() is None


def test_half_a_board_server_config_is_an_error(conn, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", "/run/hermes-board/board.sock")
    with pytest.raises(route.BoundaryConfigError):
        route.boundary()
    rc, _out, err = _cli(capsys, "list")
    assert rc == 2 and "board account" in err


def test_the_board_account_may_be_a_user_name(conn, monkeypatch):
    import pwd
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", "/run/hermes-board/board.sock")
    monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", pwd.getpwuid(os.getuid()).pw_name)
    assert route.boundary().server_uid == os.getuid()


def test_whoami_reports_the_kernel_reported_principal(board_server):
    board_server(as_agent=True)
    assert route.whoami() == {"principal": "agent", "uid": AGENT_UID}


# --- an agent account ----------------------------------------------------------------------------------

def test_an_agent_cannot_force_complete_even_with_the_session_env_unset(board_server, conn, capsys):
    """The old guard was the env var alone; here it is unset and the server still refuses."""
    tid, _run_id = _review_run(conn)
    board_server(as_agent=True)
    assert "HERMES_SESSION_ID" not in os.environ

    rc, _out, err = _cli(capsys, "complete", tid, "--result", "approved", "--force")

    assert rc != 0 and _status(conn, tid) == "running", err


def test_an_agent_cannot_borrow_a_run_id_from_its_environment(board_server, conn, monkeypatch, capsys):
    """``current_run_id`` is readable; exporting it used to satisfy the CLI's run fence."""
    tid, run_id = _review_run(conn)
    board_server(as_agent=True)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))

    rc, _out, err = _cli(capsys, "complete", tid, "--result", "approved")

    assert rc != 0 and _status(conn, tid) == "running", err
    assert "review" in err


@pytest.mark.parametrize("argv", [("archive",), ("reclaim",), ("unblock",), ("reopen-review", "--reason", "x")])
def test_an_agent_cannot_move_a_review_card_from_the_cli(board_server, conn, capsys, argv):
    tid = _parked_review_card(conn)
    board_server(as_agent=True)

    rc, _out, _err = _cli(capsys, argv[0], tid, *argv[1:])

    assert rc != 0 and _status(conn, tid) == "review"


def test_outside_review_an_agent_still_works_the_board(board_server, conn, capsys):
    board_server(as_agent=True)

    rc, _out, err = _cli(capsys, "create", "a new card", "--assignee", "dev")
    assert rc == 0, err
    tid = next(t.id for t in kb.list_tasks(conn) if t.title == "a new card")

    assert _cli(capsys, "comment", tid, "progress note")[0] == 0
    assert _cli(capsys, "block", tid, "waiting on a person")[0] == 0
    assert _status(conn, tid) == "blocked"
    assert _actors(conn, tid) == {f"agent:{AGENT_UID}"}


# --- the operator account ------------------------------------------------------------------------------

def test_the_operator_forces_a_review_completion(board_server, conn, capsys):
    tid, _run_id = _review_run(conn)
    board_server(as_agent=False)

    rc, _out, err = _cli(capsys, "complete", tid, "--result", "approved", "--force")

    assert rc == 0, err
    assert _status(conn, tid) == "done"
    assert f"operator:{os.getuid()}" in _actors(conn, tid)


def test_kernel_refusals_keep_their_cli_wording(board_server, conn, capsys):
    """The server relays ReviewApprovalError; the CLI's own handler still words it."""
    tid = _parked_review_card(conn)
    board_server(as_agent=False)

    rc, _out, err = _cli(capsys, "complete", tid, "--result", "approved")

    assert rc != 0 and "in review" in err and _status(conn, tid) == "review"


def test_the_operator_archives_and_unlinks_a_review_card(board_server, conn, capsys):
    tid = _parked_review_card(conn)
    child = kb.create_task(conn, title="after", assignee="dev", parents=[tid])
    board_server(as_agent=False)

    assert _cli(capsys, "unlink", tid, child)[0] == 0
    assert _cli(capsys, "archive", tid)[0] == 0
    assert _status(conn, tid) == "archived" and kb.parent_ids(conn, child) == []


# --- reads and unrouted actions --------------------------------------------------------------------------

def test_reads_work_on_a_read_only_connection(board_server, conn, capsys):
    tid = kb.create_task(conn, title="visible", assignee="dev")
    board_server(as_agent=True)

    rc, out, _err = _cli(capsys, "show", tid)
    assert rc == 0 and "visible" in out
    with route.connect_closing() as ro:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            ro.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))
    assert _status(conn, tid) == "ready"


@pytest.mark.parametrize("argv", [("claim", "t_x"), ("dispatch",), ("init",), ("gc",),
                                  ("boards", "create", "other"), ("boards", "switch", "other")])
@pytest.mark.parametrize("as_agent", [True, False])
def test_actions_that_are_not_routed_are_refused(board_server, conn, capsys, argv, as_agent):
    board_server(as_agent=as_agent)

    rc, _out, err = _cli(capsys, *argv)

    assert rc == 2 and "not available through the board server" in err


def test_an_unreachable_board_server_is_a_message_not_a_traceback(conn, monkeypatch, capsys, tmp_path):
    tid = kb.create_task(conn, title="t", assignee="dev")
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", str(tmp_path / "nobody-home.sock"))
    monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", str(os.getuid()))

    rc, _out, err = _cli(capsys, "comment", tid, "hello")

    assert rc != 0 and "not reachable" in err
    assert kb.list_comments(conn, tid) == []


def test_outside_boundary_mode_writes_stay_in_process(conn, capsys):
    tid = kb.create_task(conn, title="t", assignee="dev")
    assert _cli(capsys, "comment", tid, "local")[0] == 0
    assert [c.body for c in kb.list_comments(conn, tid)] == ["local"]


# --- review follow-ups ---------------------------------------------------------------------------------

@pytest.fixture
def readonly_db(conn):
    """The DB file at 0444 for a test: any write-capable open by the CLI fails, as it would for the agent
    account on a real host. The server's keeper connection keeps -wal/-shm alive."""
    path = kb.kanban_db_path(board="default")
    yield path
    path.chmod(0o644)


def _no_init_db(*_a, **_k):
    raise AssertionError("init_db must not run in boundary mode")


def test_attach_rm_reads_the_rebuilt_attachment(board_server, conn, capsys):
    tid = kb.create_task(conn, title="t", assignee="dev")
    kb.store_attachment_bytes(conn, tid, "a.txt", b"abc")
    att_id = kb.list_attachments(conn, tid)[0].id
    board_server(as_agent=False)

    rc, out, err = _cli(capsys, "attach-rm", str(att_id))

    assert rc == 0, err
    assert "a.txt" in out and kb.list_attachments(conn, tid) == []


def test_rebuild_result_restores_kernel_types():
    import dataclasses
    att = kb.Attachment(**{f.name: f"v_{f.name}" for f in dataclasses.fields(kb.Attachment) if f.init})
    back = route.rebuild_result(bs.from_wire(bs.to_wire([att, {"plain": 1}])))
    assert back == [att, {"plain": 1}]


def test_an_agent_promotes_outside_review(board_server, conn, capsys):
    tid = kb.create_task(conn, title="parked", assignee="dev", initial_status="blocked")
    board_server(as_agent=True)

    rc, _out, err = _cli(capsys, "promote", tid)

    assert rc == 0, err
    actors = {json.loads(r[0] or "{}").get("actor") for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'promoted_manual'", (tid,))}
    assert actors == {f"agent:{AGENT_UID}"}


def test_a_worker_is_told_its_own_handoff_goes_through_its_tools(board_server, conn, monkeypatch, capsys):
    tid = kb.create_task(conn, title="mine", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    run_id = kb._current_run_id(conn, tid)
    board_server(as_agent=True)
    monkeypatch.setattr(kb, "_claim_protects_run", lambda c, t: True)  # this worker is alive
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))

    rc, _out, err = _cli(capsys, "complete", tid, "--result", "built it")

    assert rc != 0 and "kanban tools" in err and _status(conn, tid) == "running"


def test_a_refused_unblock_leaves_no_reason_comment(board_server, conn, capsys):
    tid, run_id = _review_run(conn)
    assert kb.block_task(conn, tid, reason="needs the URL", expected_run_id=run_id) is True
    before = [c.body for c in kb.list_comments(conn, tid)]
    board_server(as_agent=True)

    rc, _out, _err = _cli(capsys, "unblock", tid, "--reason", "go")

    assert rc != 0 and _status(conn, tid) == "blocked"
    assert [c.body for c in kb.list_comments(conn, tid)] == before


def test_list_works_while_the_board_server_is_down(conn, monkeypatch, capsys, tmp_path):
    kb.create_task(conn, title="still listed", assignee="dev")
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", str(tmp_path / "down.sock"))
    monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", str(os.getuid()))

    rc, out, err = _cli(capsys, "list")

    assert rc == 0 and "still listed" in out and "may be stale" in err


@pytest.mark.parametrize("argv", [("list",), ("stats",), ("assignees",), ("boards", "list"),
                                  ("boards", "show"), ("runs", "TID"), ("context", "TID"), ("show", "TID")])
@pytest.mark.parametrize("as_agent", [True, False])
def test_reads_never_open_the_db_for_writing(board_server, conn, readonly_db, monkeypatch, capsys,
                                             argv, as_agent):
    tid = kb.create_task(conn, title="visible", assignee="dev")
    board_server(as_agent=as_agent)
    monkeypatch.setattr(kb, "init_db", _no_init_db)
    readonly_db.chmod(0o444)

    rc, _out, err = _cli(capsys, *[tid if a == "TID" else a for a in argv])

    assert rc == 0, err
    assert "Traceback" not in err


def test_tail_reads_on_the_read_only_connection(board_server, conn, readonly_db, monkeypatch, capsys):
    from hermes_cli import kanban_ops
    tid = kb.create_task(conn, title="t", assignee="dev")
    board_server(as_agent=True)
    readonly_db.chmod(0o444)
    monkeypatch.setattr(kanban_ops, "_poll_loop", lambda interval, tick: (tick(), 0)[1])

    rc, out, err = _cli(capsys, "tail", tid)

    assert rc == 0 and "created" in out, err


def test_routed_writes_do_not_initialize_the_db(board_server, conn, monkeypatch, capsys):
    tid = kb.create_task(conn, title="t", assignee="dev")
    board_server(as_agent=True)
    monkeypatch.setattr(kb, "init_db", _no_init_db)

    rc, _out, err = _cli(capsys, "comment", tid, "through the server")

    assert rc == 0, err
    assert [c.body for c in kb.list_comments(conn, tid)] == ["through the server"]


def test_a_board_without_a_db_is_a_message(board_server, conn, capsys):
    from hermes_cli import kanban_db_boards as kbb
    kbb.create_board("fresh")
    db = kb.kanban_db_path(board="fresh")
    if db.exists():
        db.unlink()
    board_server(as_agent=True)

    rc, _out, err = _cli(capsys, "--board", "fresh", "stats")

    assert rc != 0 and "does not exist yet" in err and "Traceback" not in err


def test_the_write_goes_to_the_board_the_cli_read(board_server, conn, capsys):
    from hermes_cli import kanban_db_boards as kbb
    kbb.create_board("side")
    with kbc.connect(board="side") as side:
        tid = kb.create_task(side, title="on side", assignee="dev")
    board_server(as_agent=False)

    rc, _out, err = _cli(capsys, "--board", "side", "comment", tid, "hello side")

    assert rc == 0, err
    with kbc.connect(board="side") as side:
        assert [c.body for c in kb.list_comments(side, tid)] == ["hello side"]


def test_a_pinned_worker_writes_to_its_pinned_board(conn, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path(board="default")))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    with kb.scoped_current_board("side"):
        assert route.current_board() == "default"
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    with kb.scoped_current_board("side"):
        # Whatever the kernel's fence decides for the read, the write names the same board.
        read_pinned = kb.kanban_db_path(board=None).resolve() == kb.kanban_db_path(board="default").resolve()
        assert route.current_board() == ("default" if read_pinned else "side")


def test_kernel_errors_from_the_server_keep_their_cli_wording(board_server, conn, monkeypatch, capsys):
    tid = kb.create_task(conn, title="t", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    board_server(as_agent=False)
    monkeypatch.setattr(kb, "_claim_protects_run", lambda c, t: True)

    rc, _out, err = _cli(capsys, "block", tid, "why")  # LiveClaimError raised by the server's kernel

    assert rc != 0 and "a live worker is running it" in err and "--force" in err
    assert _status(conn, tid) == "running"


def test_an_empty_forced_completion_is_worded_by_the_cli(board_server, conn, capsys):
    tid = kb.create_task(conn, title="t", assignee="dev")
    board_server(as_agent=False)

    rc, _out, err = _cli(capsys, "complete", tid, "--force")  # EmptyCompletionError from the server

    assert rc != 0 and "not evidence" in err and _status(conn, tid) == "ready"


def test_the_operator_uses_force_from_inside_a_session_shell(board_server, conn, monkeypatch, capsys):
    """HERMES_SESSION_ID no longer decides: the server says this account is the operator's."""
    tid = kb.create_task(conn, title="t", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    board_server(as_agent=False)
    monkeypatch.setenv("HERMES_SESSION_ID", "s_operator_chat")

    rc, _out, err = _cli(capsys, "block", tid, "operator says stop", "--force")

    assert rc == 0, err
    assert _status(conn, tid) == "blocked"


def test_the_agent_wording_comes_from_the_server_not_the_env(board_server, conn, monkeypatch, capsys):
    tid = kb.create_task(conn, title="t", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    board_server(as_agent=True)
    monkeypatch.setattr(kb, "_claim_protects_run", lambda c, t: True)

    rc, _out, err = _cli(capsys, "block", tid, "why")

    assert rc != 0 and "Nothing changed" in err and "--force" not in err


def test_the_operator_still_acts_as_a_run_it_names(board_server, conn, monkeypatch, capsys):
    tid, run_id = _review_run(conn)
    board_server(as_agent=False)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))

    rc, _out, err = _cli(capsys, "complete", tid, "--result", "approved")

    assert rc == 0, err
    assert _status(conn, tid) == "done"


def test_an_oversized_agent_attachment_is_a_message_not_a_broken_pipe(conn, monkeypatch, capsys, tmp_path):
    folder = Path(tempfile.mkdtemp(prefix="kbr-", dir="/var/tmp"))
    folder.chmod(0o755)
    path = folder / "board.sock"
    config = bs.BoardServerConfig(operator_uids=frozenset({OTHER_OPERATOR_UID}),
                                  agent_uids=frozenset({AGENT_UID}), max_attachment_bytes=1024)
    monkeypatch.setattr(bs, "peer_uid", lambda sock: AGENT_UID)
    ready, box = threading.Event(), []
    thread = threading.Thread(target=bs.serve, args=(config, path),
                              kwargs={"ready": ready, "server_box": box}, daemon=True)
    thread.start()
    assert ready.wait(10)
    try:
        monkeypatch.setenv("HERMES_KANBAN_SOCKET", str(path))
        monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", str(os.getuid()))
        tid = kb.create_task(conn, title="t", assignee="dev")
        big = tmp_path / "big.bin"
        big.write_bytes(b"x" * (4 * 1024 * 1024))

        rc, _out, err = _cli(capsys, "attach", tid, str(big))

        assert rc != 0 and "Traceback" not in err and ("limit" in err or "dropped" in err), err
        assert kb.list_attachments(conn, tid) == []
    finally:
        box[0].shutdown()
        thread.join(10)
        shutil.rmtree(folder, ignore_errors=True)
