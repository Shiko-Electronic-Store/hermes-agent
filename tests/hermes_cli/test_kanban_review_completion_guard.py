"""Invariant: a card parked in ``review`` is approved only by its review run or by an explicit
human override -- never by another agent session.

Observed on a real-model run: after a worker called ``kanban_request_review`` the "[kanban] Task …
handed off for review" wake made the session that CREATED the card take a turn, and it tried to
close the card itself (``kanban_complete``, then ``force``, then ``hermes kanban complete`` from its
terminal). Between the handoff and the dispatcher's review claim the card has no claim at all, so
the live-claim fence (``LiveClaimError``) does not protect it and ``complete_task`` used to accept
``review -> done`` as a manual approval from anyone.

Three surfaces are pinned here: the kernel (``complete_task``), the agent tool
(``kanban_complete``) and the CLI (``hermes kanban complete`` / ``/kanban complete``).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_SESSION_ID",
                "HERMES_DELEGATED_CHILD_CONTEXT"):
        monkeypatch.delenv(var, raising=False)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as c:
        yield c


def _status(conn, tid: str) -> str:
    return conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()["status"]


def _kinds(conn, tid: str) -> list[str]:
    return [r["kind"] for r in conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (tid,))]


def _parked_review_card(conn, *, reviewer: str = "orchestrator") -> str:
    """A card an implementer run handed off: ``review``, no claim, no current run."""
    tid = kb.create_task(conn, title="implement the thing", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    run_id = kb._current_run_id(conn, tid)
    assert kb.request_review(
        conn, tid, summary="implementation ready", reviewer=reviewer, expected_run_id=run_id) is True
    row = conn.execute(
        "SELECT status, claim_lock, current_run_id, assignee FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert (row["status"], row["claim_lock"], row["current_run_id"], row["assignee"]) == (
        "review", None, None, reviewer)
    return tid


def _complete_args(*ids: str, force: bool = False, summary: str | None = None) -> argparse.Namespace:
    return argparse.Namespace(
        kanban_action="complete", task_ids=list(ids), result=None, summary=summary, metadata=None,
        force=force)


# --- kernel ------------------------------------------------------------------------------------


def test_claimless_complete_of_a_review_card_is_refused_and_changes_nothing(conn):
    tid = _parked_review_card(conn)
    before = _kinds(conn, tid)
    runs_before = conn.execute("SELECT COUNT(*) AS n FROM task_runs WHERE task_id = ?", (tid,)).fetchone()["n"]

    with pytest.raises(kb.ReviewApprovalError):
        kb.complete_task(conn, tid, summary="the creator says it is fine", result="approved")
    with pytest.raises(kb.ReviewApprovalError):
        kb.complete_task(conn, tid)  # the evidence-free "manual approval" shape

    assert _status(conn, tid) == "review"
    assert _kinds(conn, tid) == before, "a refused approval must not leave an event behind"
    runs_after = conn.execute("SELECT COUNT(*) AS n FROM task_runs WHERE task_id = ?", (tid,)).fetchone()["n"]
    assert runs_after == runs_before, "a refused approval must not synthesize a run"
    assert conn.execute("SELECT completed_at FROM tasks WHERE id = ?", (tid,)).fetchone()["completed_at"] is None


def test_review_approval_error_is_a_recoverable_value_error(conn):
    tid = _parked_review_card(conn)
    with pytest.raises(ValueError) as exc:
        kb.complete_task(conn, tid, summary="x")
    assert isinstance(exc.value, kb.ReviewApprovalError) and exc.value.task_id == tid
    assert not isinstance(exc.value, kb.LiveClaimError)


def test_explicit_force_still_approves_a_review_card(conn):
    """The human override (CLI ``--force``, dashboard) keeps the documented manual approval."""
    tid = _parked_review_card(conn)
    assert kb.complete_task(conn, tid, force=True) is True
    assert _status(conn, tid) == "done"
    run = kb.latest_run(conn, tid)
    assert run.outcome == "completed" and run.summary == kb._REVIEW_APPROVED_NOTE
    assert run.metadata == {"source_status": "review", "approval": "manual"}


def test_the_review_run_approves_with_its_run_id(conn):
    """The legitimate path never meets the fence: the review claim moves the card back to
    ``running`` and the reviewer completes it with its own run id."""
    tid = _parked_review_card(conn)
    claimed = kb.claim_review_task(conn, tid, claimer=kb._claimer_id())
    assert claimed is not None and _status(conn, tid) == "running"
    review_run = kb._current_run_id(conn, tid)
    assert kb.complete_task(conn, tid, summary="review: approved", expected_run_id=review_run) is True
    assert _status(conn, tid) == "done"
    assert kb.latest_run(conn, tid).id == review_run


def test_a_stale_run_id_on_a_review_card_is_a_plain_refusal(conn):
    """A caller naming a run (a reviewer whose run was reclaimed back to ``review``) keeps the
    run-id CAS answer: ``False``, nothing changed -- not the claim-less error."""
    tid = _parked_review_card(conn)
    assert kb.complete_task(conn, tid, summary="late", expected_run_id=999_999) is False
    assert _status(conn, tid) == "review"


def test_claimed_review_run_without_a_live_worker_is_still_fenced(conn):
    """The dispatcher commits the review claim before the reviewer process exists (and a
    reviewer can die before it is reaped): the card is ``running`` with no live pid, so the
    live-claim fence is silent. The review is still pending."""
    tid = _parked_review_card(conn)
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    row = conn.execute("SELECT status, worker_pid FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert (row["status"], row["worker_pid"]) == ("running", None)
    review_run = kb._current_run_id(conn, tid)

    with pytest.raises(kb.ReviewApprovalError):
        kb.complete_task(conn, tid, summary="creator closes it under the reviewer")
    assert _status(conn, tid) == "running"
    assert conn.execute("SELECT ended_at FROM task_runs WHERE id = ?", (review_run,)).fetchone()["ended_at"] is None
    # ... and the reviewer, once it runs, still approves.
    assert kb.complete_task(conn, tid, summary="review: approved", expected_run_id=review_run) is True


def test_review_run_that_blocked_without_a_verdict_leaves_the_review_pending(conn):
    tid = _parked_review_card(conn)
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    review_run = kb._current_run_id(conn, tid)
    assert kb.block_task(conn, tid, reason="reviewer needs the staging URL", expected_run_id=review_run) is True
    assert _status(conn, tid) == "blocked"

    with pytest.raises(kb.ReviewApprovalError):
        kb.complete_task(conn, tid, summary="creator closes the blocked review")
    assert _status(conn, tid) == "blocked"
    assert kb.complete_task(conn, tid, summary="operator approves", force=True) is True


def test_card_sent_back_to_the_implementer_is_no_longer_pending_review(conn):
    """``reopen-review`` hands the card back as ordinary work: manual completion of a ``ready``
    card keeps working (the operator verb itself is what an agent shell is refused)."""
    tid = _parked_review_card(conn)
    assert kb.reopen_review_task(conn, tid, force=True) is True
    assert _status(conn, tid) == "ready"
    assert kb.complete_task(conn, tid, result="closed by the operator") is True


def test_a_refused_approval_runs_no_completion_gate(conn, monkeypatch):
    """The fence comes first: the created-cards gate (audit event), the PR acceptance gate
    (binds the contract, calls the forge) must not run for a caller that is then refused."""
    from hermes_cli import kanban_pr_acceptance_store as store

    def _boom(*a, **kw):
        raise AssertionError("a completion gate ran for a refused approval")

    monkeypatch.setattr(store, "prepare_acceptance", _boom)
    monkeypatch.setattr(kb, "_gate_created_cards", _boom)
    tid = _parked_review_card(conn)
    with pytest.raises(kb.ReviewApprovalError):
        kb.complete_task(conn, tid, summary="x", created_cards=["t_deadbeef"],
                         metadata={"published_pr": "https://example.invalid/o/r/pull/1"})
    assert _status(conn, tid) == "review"


def test_the_fence_is_scoped_to_review(conn):
    """``ready`` / ``blocked`` manual completion keeps working without proof."""
    ready = kb.create_task(conn, title="admin", assignee="dev")
    assert kb.complete_task(conn, ready, result="done by hand") is True
    blocked = kb.create_task(conn, title="stuck", assignee="dev")
    assert kb.claim_task(conn, blocked, claimer=kb._claimer_id()) is not None
    assert kb.block_task(conn, blocked, reason="needs a decision") is True
    assert kb.complete_task(conn, blocked, result="resolved out of band") is True
    assert (_status(conn, ready), _status(conn, blocked)) == ("done", "done")


# --- agent tool --------------------------------------------------------------------------------


def _tool_complete(tid: str, **extra) -> dict:
    from tools import kanban_tools as kt
    return json.loads(kt._handle_complete({"task_id": tid, "summary": "creator closes it", **extra}))


def test_tool_refuses_a_review_card_from_a_session_that_is_not_the_review_run(conn):
    """The creator session has no ``HERMES_KANBAN_TASK``: it is not the review run."""
    tid = _parked_review_card(conn)
    out = _tool_complete(tid)
    assert "error" in out and "in review" in out["error"], out
    assert "Nothing changed" in out["error"]
    assert _status(conn, tid) == "review"
    assert "completed" not in _kinds(conn, tid)
    # The refusal must not teach the model an override to try next.
    lowered = out["error"].lower()
    assert "force" not in lowered and "hermes kanban" not in lowered, out


def test_tool_refuses_before_the_goal_judge_is_consulted(conn, monkeypatch):
    """The goal-mode judge is a model call whose "provide evidence / keep working" answer reads
    as an invitation to retry; a session that cannot complete the card must not reach it."""
    from tools import kanban_tools as kt

    def _boom(*a, **kw):
        raise AssertionError("the goal judge ran for a refused caller")

    monkeypatch.setattr(kt, "_goal_gate", _boom)
    tid = _parked_review_card(conn)
    assert "in review" in _tool_complete(tid)["error"]
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    kbd._set_worker_pid(conn, tid, os.getpid())
    assert "live worker claim" in _tool_complete(tid)["error"]


def test_tool_has_no_force_parameter(conn):
    tid = _parked_review_card(conn)
    out = _tool_complete(tid, force=True)
    assert "unknown parameter" in out["error"], out
    assert _status(conn, tid) == "review"


def test_tool_live_claim_refusal_names_no_override(conn):
    """Second half of the same incident: once the reviewer HAD claimed the card, the old
    live-claim refusal advertised ``force=True`` / ``hermes kanban complete --force`` and the
    creator session followed it."""
    tid = _parked_review_card(conn)
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    kbd._set_worker_pid(conn, tid, os.getpid())  # this process stands in for the live reviewer
    out = _tool_complete(tid)
    assert "live worker claim" in out["error"], out
    lowered = out["error"].lower()
    assert "force" not in lowered and "hermes kanban" not in lowered, out
    assert _status(conn, tid) == "running"


def test_tool_approval_by_the_review_run_still_works(conn, monkeypatch):
    tid = _parked_review_card(conn)
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    kbd._set_worker_pid(conn, tid, os.getpid())
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(kb._current_run_id(conn, tid)))
    from tools import kanban_tools as kt
    out = json.loads(kt._handle_complete({"summary": "review: approved"}))
    assert out.get("ok") is True, out
    assert _status(conn, tid) == "done"


def test_complete_schema_tells_the_model_review_cards_are_not_its_to_close():
    from tools.kanban_tools_schemas import KANBAN_COMPLETE_SCHEMA
    assert "in review" in KANBAN_COMPLETE_SCHEMA["description"]
    assert "force" not in KANBAN_COMPLETE_SCHEMA["parameters"]["properties"]


# --- CLI ---------------------------------------------------------------------------------------


def test_cli_complete_needs_force_to_approve_a_review_card(conn, capsys):
    tid = _parked_review_card(conn)
    assert kc._cmd_complete(_complete_args(tid)) != 0
    err = capsys.readouterr().err
    assert "in review" in err and "--force" in err, err
    assert _status(conn, tid) == "review"

    assert kc._cmd_complete(_complete_args(tid, force=True)) == 0
    assert _status(conn, tid) == "done"


def test_cli_force_is_refused_from_an_agent_session_shell(conn, capsys, monkeypatch):
    """An agent's terminal subprocess carries the session id; ``--force`` is the human override,
    so the creator session cannot serve itself the approval the tool just refused."""
    tid = _parked_review_card(conn)
    monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")
    assert kc._cmd_complete(_complete_args(tid, force=True)) != 0
    err = capsys.readouterr().err
    assert "operator override" in err and "agent session" in err, err
    assert _status(conn, tid) == "review"

    # Same refusal for the live-claim override on a card the reviewer is running.
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    kbd._set_worker_pid(conn, tid, os.getpid())
    assert kc._cmd_complete(_complete_args(tid, force=True, summary="closing it myself")) != 0
    assert _status(conn, tid) == "running"

    # Without --force the agent shell gets the plain refusals -- with no operator hints to follow.
    capsys.readouterr()
    assert kc._cmd_complete(_complete_args(tid, summary="closing it myself")) != 0
    err = capsys.readouterr().err
    assert "live worker" in err and "--force" not in err and "reclaim" not in err, err
    assert _status(conn, tid) == "running"


def test_cli_refusals_give_an_agent_shell_no_operator_hints(conn, capsys, monkeypatch):
    tid = _parked_review_card(conn)
    monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")
    assert kc._cmd_complete(_complete_args(tid)) != 0
    err = capsys.readouterr().err
    assert "in review" in err, err
    assert "--force" not in err and "reopen-review" not in err and "HERMES_SESSION_ID" not in err, err

    # reopen-review is the other operator verb that takes a card out of review: from ``ready``
    # it completes with no review run, so an agent shell does not get it either.
    reopen = argparse.Namespace(kanban_action="reopen-review", task_ids=[tid], reason=None)
    assert kc._cmd_reopen_review(reopen) != 0
    assert "operator override" in capsys.readouterr().err
    assert _status(conn, tid) == "review"

    monkeypatch.delenv("HERMES_SESSION_ID")
    assert kc._cmd_reopen_review(reopen) == 0  # a person's shell
    assert _status(conn, tid) == "ready"


def test_cli_refuses_before_the_goal_gate(conn, capsys, monkeypatch):
    def _boom(*a, **kw):
        raise AssertionError("the goal gate ran for a refused caller")

    monkeypatch.setattr(kc, "_goal_gate_error", _boom)
    tid = _parked_review_card(conn)
    assert kc._cmd_complete(_complete_args(tid, summary="done, I think")) != 0
    assert "in review" in capsys.readouterr().err
    # The explicit operator override is still judged like any other completion.
    with pytest.raises(AssertionError, match="goal gate ran"):
        kc._cmd_complete(_complete_args(tid, force=True, summary="operator approves"))


def test_cli_hint_for_a_person_fits_the_lane_the_card_is_in(conn, capsys):
    """``reopen-review`` only works on a card parked in ``review``; a reviewer-blocked card
    and a card under a dead review run need a different next step."""
    parked = _parked_review_card(conn)
    assert kc._cmd_complete(_complete_args(parked)) != 0
    assert "reopen-review" in capsys.readouterr().err

    blocked = _parked_review_card(conn)
    assert kb.claim_review_task(conn, blocked, claimer=kb._claimer_id()) is not None
    assert kb.block_task(conn, blocked, reason="need the staging URL",
                         expected_run_id=kb._current_run_id(conn, blocked)) is True
    assert kc._cmd_complete(_complete_args(blocked)) != 0
    err = capsys.readouterr().err
    assert "kanban unblock" in err and "reopen-review" not in err, err

    dead = _parked_review_card(conn)
    assert kb.claim_review_task(conn, dead, claimer=kb._claimer_id()) is not None  # no worker pid
    assert kc._cmd_complete(_complete_args(dead)) != 0
    err = capsys.readouterr().err
    assert "kanban reclaim" in err and "reopen-review" not in err, err


def test_an_open_parent_keeps_its_own_refusal(conn, capsys):
    """--force cannot pass the dependency gate, so a review card with an open parent must be
    told about the parent, not offered --force (tool and CLI alike)."""
    tid = _parked_review_card(conn)
    parent = kb.create_task(conn, title="still open", assignee="dev")
    kb.link_tasks(conn, parent, tid)
    assert _status(conn, tid) == "review" and kb.unsatisfied_parents(conn, tid)

    assert kc._cmd_complete(_complete_args(tid)) != 0
    err = capsys.readouterr().err
    assert "unsatisfied parent dependencies" in err and "--force" not in err, err
    out = _tool_complete(tid)
    assert "unsatisfied parent dependencies" in out["error"], out
    assert _status(conn, tid) == "review"


def test_execute_code_sandbox_keeps_the_agent_session_marker():
    """A sandbox script that shells out to ``hermes kanban`` is as much the agent as its terminal
    is: the scrub must not strip the one variable the operator-override refusal keys on."""
    from tools.code_execution_env import _scrub_child_env

    env = _scrub_child_env(
        {"HERMES_SESSION_ID": "20261130_154236_abcdef", "HERMES_HOME": "/h", "HERMES_SESSION_KEY": "k",
         "PATH": "/usr/bin"},
        is_passthrough=lambda name: False, is_windows=False)
    assert env.get("HERMES_SESSION_ID") == "20261130_154236_abcdef"
    assert "HERMES_SESSION_KEY" not in env


def test_execute_code_sandbox_gets_this_turns_session_id_not_the_process_mirror(monkeypatch, tmp_path):
    """On a multi-session host the ``os.environ`` mirror belongs to whichever agent was built
    last; the sandbox gets the id bound to the running turn, like a terminal child does."""
    from gateway.session_context import scoped_current_session_id
    from tools.code_execution_env import _build_child_env

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_SESSION_ID", "sess-of-another-turn")

    def build():
        return _build_child_env(rpc_endpoint="x", rpc_token="t", tmpdir=str(tmp_path), child_python="python")

    with scoped_current_session_id("sess-of-this-turn"):
        assert build()["HERMES_SESSION_ID"] == "sess-of-this-turn"
    assert build()["HERMES_SESSION_ID"] == "sess-of-another-turn"  # unbound: the mirror is the fallback


def test_slash_force_is_a_person_even_inside_the_agent_process(conn, monkeypatch):
    """``/kanban complete --force`` is typed by a person in the process that hosts the agent,
    where the session id is always set: it must stay the human override."""
    tid = _parked_review_card(conn)
    monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")

    out = kc.run_slash(f"complete {tid}")
    assert "in review" in out and _status(conn, tid) == "review", out

    out = kc.run_slash(f"complete {tid} --force")
    assert _status(conn, tid) == "done", out
    assert kc._SLASH_INVOCATION.get() is False, "the slash marker must not leak past run_slash"


def test_force_help_names_both_overrides():
    import argparse as _argparse
    wrap = _argparse.ArgumentParser(prog="wrap", add_help=False)
    parser = kc.build_parser(wrap.add_subparsers(dest="_top"))
    sub = next(a for a in parser._actions if isinstance(a, _argparse._SubParsersAction))
    text = " ".join(sub.choices["complete"].format_help().split())
    assert "review" in text and "agent session" in text
