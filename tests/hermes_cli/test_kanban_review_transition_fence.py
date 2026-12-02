"""Invariant: no sequence of kernel lifecycle calls that names neither a run nor an operator
override takes a card whose review is pending to ``ready`` or ``done``.

``complete_task`` refuses a claim-less approval of such a card (``ReviewApprovalError``), but the
other lifecycle verbs let the same env-less session (no ``HERMES_KANBAN_TASK``, so
``expected_run_id=None``) walk the card out of its review phase first and complete it afterwards:

* ``request_changes`` closed the reviewer's run from under it and landed the card ``ready``;
* ``schedule_task`` closed the reviewer's run and ``unblock_task`` resumed a ``scheduled`` card
  to a hard-coded ``ready`` -- also for a card that was merely ``blocked`` out of its review;
* ``block_task`` closed a live reviewer's run, and its classify-in-place branch appended a
  ``blocked`` event without the resume phase, which is what ``_review_is_pending`` reads;
* ``promote_task`` moved a ``blocked``/``todo`` review card to a hard-coded ``ready``.

The kernel invariant is searched breadth-first (``_search``; its op table lists what is left out).
The agent tools, the CLI and the dashboard status verbs are pinned by direct tests. Operator verbs
that end a review run or release the card's children without approving it (``archive``,
``reclaim``, ``reassign``, ``assign``, ``unlink``) have no kernel fence: the CLI refuses them from
an agent session's shell while the review is pending, and that is what is tested for them.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture(scope="module")
def _live_worker():
    """A real process standing in for the live worker (implementer or reviewer). Not pytest's own
    pid: a forced path that wrongly signalled the worker would otherwise signal the test runner."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"])
    yield proc
    proc.kill()
    proc.wait()


_LIVE_PID: list[int] = []


@pytest.fixture(autouse=True)
def _live_worker_survives(_live_worker):
    _LIVE_PID[:] = [_live_worker.pid]
    yield
    assert _live_worker.poll() is None, "a test path signalled the live worker"


def _live_pid() -> int:
    return _LIVE_PID[0]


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


def _row(conn, tid: str):
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()


def _status(conn, tid: str) -> str:
    return _row(conn, tid)["status"]


def _kinds(conn, tid: str) -> list[str]:
    return [r["kind"] for r in conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (tid,))]


def _last_payload(conn, tid: str, kind: str) -> dict:
    row = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
                       (tid, kind)).fetchone()
    return json.loads(row["payload"] or "{}")


def _run_open(conn, run_id: int) -> bool:
    return conn.execute("SELECT ended_at FROM task_runs WHERE id = ?", (run_id,)).fetchone()["ended_at"] is None


def _comments(conn, tid: str) -> list[str]:
    return [c.body for c in kb.list_comments(conn, tid)]


def _parked_review_card(conn, *, reviewer: str = "orchestrator") -> str:
    """A card an implementer run handed off: ``review``, no claim, no current run."""
    tid = kb.create_task(conn, title="implement the thing", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    assert kb.request_review(
        conn, tid, summary="implementation ready", reviewer=reviewer,
        expected_run_id=kb._current_run_id(conn, tid)) is True
    assert _status(conn, tid) == "review"
    return tid


def _review_run(conn, *, live: bool) -> tuple[str, int]:
    """A card the dispatcher claimed for review. ``live``: ``_live_worker`` stands in for the
    reviewer; otherwise the claim is committed but no reviewer process exists (yet, or any more)."""
    tid = _parked_review_card(conn)
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    if live:
        kbd._set_worker_pid(conn, tid, _live_pid())
    row = _row(conn, tid)
    assert row["status"] == "running" and bool(row["worker_pid"]) is live
    return tid, int(row["current_run_id"])


def _blocked_review_card(conn, *, kind=None) -> str:
    """A review run that blocked without a verdict: ``blocked``, review is the resume phase."""
    tid, run_id = _review_run(conn, live=False)
    assert kb.block_task(conn, tid, reason="reviewer needs the staging URL", kind=kind,
                         expected_run_id=run_id) is True
    assert _status(conn, tid) == "blocked"
    return tid


def _unowned_complete(conn, tid: str) -> bool:
    try:
        return bool(kb.complete_task(conn, tid, summary="the creator says it is fine", result="approved"))
    except ValueError:
        return False


# --- kernel: the reported paths ----------------------------------------------------------------


def test_envless_request_changes_does_not_pull_a_card_from_a_live_review_run(conn):
    tid, run_id = _review_run(conn, live=True)
    before = _kinds(conn, tid)

    with pytest.raises(kb.LiveClaimError):
        kb.request_changes(conn, tid, reason="the creator sends it back to itself")

    assert _status(conn, tid) == "running"
    assert _run_open(conn, run_id), "the reviewer's run must stay open"
    assert _kinds(conn, tid) == before, "a refused call must not leave an event behind"
    assert not _unowned_complete(conn, tid) and _status(conn, tid) == "running"


def test_envless_request_changes_is_refused_before_the_reviewer_process_exists(conn):
    """Claim committed, pid not published (or the reviewer died): the live-claim fence is silent,
    yet the verdict still belongs to the review run."""
    tid, run_id = _review_run(conn, live=False)

    with pytest.raises(kb.ReviewApprovalError):
        kb.request_changes(conn, tid, reason="the creator sends it back to itself")

    assert _status(conn, tid) == "running" and _run_open(conn, run_id)
    assert not _unowned_complete(conn, tid)


def test_envless_schedule_does_not_pull_a_card_from_a_live_review_run(conn):
    tid, run_id = _review_run(conn, live=True)
    before = _kinds(conn, tid)

    with pytest.raises(kb.LiveClaimError):
        kb.schedule_task(conn, tid, reason="park it")

    assert _status(conn, tid) == "running" and _run_open(conn, run_id)
    assert _kinds(conn, tid) == before
    assert kb.unblock_task(conn, tid) is False
    assert not _unowned_complete(conn, tid) and _status(conn, tid) == "running"


def test_envless_block_does_not_close_a_live_review_run(conn):
    tid, run_id = _review_run(conn, live=True)
    before = _kinds(conn, tid)

    with pytest.raises(kb.LiveClaimError):
        kb.block_task(conn, tid, reason="the creator blocks it", kind="needs_input")

    assert _status(conn, tid) == "running" and _run_open(conn, run_id)
    assert _kinds(conn, tid) == before


@pytest.mark.parametrize("verb", ["block", "schedule"])
def test_the_ownership_fence_covers_a_live_implementer_run_too(conn, verb):
    """Same fence as ``complete_task`` / ``request_review``: it is about the live run, not review."""
    tid = kb.create_task(conn, title="implement", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    kbd._set_worker_pid(conn, tid, _live_pid())
    run_id = kb._current_run_id(conn, tid)
    call = {"block": lambda **kw: kb.block_task(conn, tid, reason="x", **kw),
            "schedule": lambda **kw: kb.schedule_task(conn, tid, reason="x", **kw)}[verb]

    with pytest.raises(kb.LiveClaimError):
        call()
    assert _status(conn, tid) == "running" and _run_open(conn, run_id)
    assert call(expected_run_id=run_id) is True  # the worker itself
    assert _status(conn, tid) == {"block": "blocked", "schedule": "scheduled"}[verb]


def test_schedule_then_unblock_resumes_a_review_run_to_review(conn):
    """No live process holds the claim, so parking is allowed -- it must not change the phase."""
    tid, _ = _review_run(conn, live=False)

    assert kb.schedule_task(conn, tid, reason="park it") is True
    assert _status(conn, tid) == "scheduled"
    assert _last_payload(conn, tid, "scheduled")["resume_status"] == "review"
    assert kb.unblock_task(conn, tid) is True

    assert _status(conn, tid) == "review"
    assert not _unowned_complete(conn, tid) and _status(conn, tid) == "review"


def test_schedule_then_unblock_keeps_a_blocked_review_card_in_review(conn):
    """No claim at all: ``blocked`` out of a review run -> ``scheduled`` -> used to be ``ready``."""
    tid = _blocked_review_card(conn)

    assert kb.schedule_task(conn, tid, reason="park it") is True
    assert _last_payload(conn, tid, "scheduled")["resume_status"] == "review"
    assert kb.unblock_task(conn, tid) is True

    assert _status(conn, tid) == "review"
    assert not _unowned_complete(conn, tid)


def test_scheduling_a_dependency_waiting_review_card_records_the_review_phase(conn):
    tid = _start_dependency_wait(conn)
    assert kb.schedule_task(conn, tid, reason="park it") is True
    assert _last_payload(conn, tid, "scheduled")["resume_status"] == "review"


def test_unblock_of_a_scheduled_review_card_waits_for_open_parents_then_returns_to_review(conn):
    tid, run_id = _review_run(conn, live=False)
    parent = kb.create_task(conn, title="upstream", assignee="dev")
    kb.link_tasks(conn, parent, tid, expected_child_run_id=run_id)
    assert kb.schedule_task(conn, tid, reason="until upstream lands", expected_run_id=run_id) is True

    assert kb.unblock_task(conn, tid) is True
    assert _status(conn, tid) == "todo"
    assert kb.complete_task(conn, parent, result="upstream done") is True
    kb.recompute_ready(conn)

    assert _status(conn, tid) == "review"


def test_scheduling_ordinary_work_still_resumes_to_ready(conn):
    tid = kb.create_task(conn, title="plain", assignee="dev")
    assert kb.schedule_task(conn, tid, reason="tomorrow") is True
    assert kb.unblock_task(conn, tid) is True
    assert _status(conn, tid) == "ready"
    assert _last_payload(conn, tid, "scheduled") == {"reason": "tomorrow", "resume_status": "ready"}


def test_classifying_a_blocked_review_card_in_place_keeps_the_review_pending(conn):
    """The reviewer blocked without a kind; a later ``kanban_block(kind=...)`` classifies the
    parked card in place. That event must carry the review phase forward."""
    tid = _blocked_review_card(conn, kind=None)

    assert kb.block_task(conn, tid, reason="typing it", kind="needs_input") is True

    classified = _last_payload(conn, tid, "blocked")
    assert classified["classified_in_place"] is True and classified["resume_status"] == "review"
    assert _status(conn, tid) == "blocked"
    assert not _unowned_complete(conn, tid) and _status(conn, tid) == "blocked"
    assert kb.unblock_task(conn, tid) is True
    assert _status(conn, tid) == "review"


@pytest.mark.parametrize("kind", [None, "needs_input"])
def test_promote_returns_a_blocked_review_card_to_review(conn, kind):
    tid = _blocked_review_card(conn, kind=kind)

    ok, err = kb.promote_task(conn, tid, actor="orchestrator", reason="unstick it")

    assert ok is True and err is None
    assert _status(conn, tid) == "review"
    assert not _unowned_complete(conn, tid)


def test_promote_of_ordinary_blocked_work_still_lands_ready(conn):
    tid = kb.create_task(conn, title="plain", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    assert kb.block_task(conn, tid, reason="needs a decision") is True
    assert kb.promote_task(conn, tid, actor="operator") == (True, None)
    assert _status(conn, tid) == "ready"


# --- kernel: the paths that must keep working ----------------------------------------------------


def test_the_review_run_still_requests_changes_blocks_and_schedules_with_its_run_id(conn):
    tid, run_id = _review_run(conn, live=True)
    ok, implementer = kb.request_changes(conn, tid, reason="tests are missing", expected_run_id=run_id)
    assert (ok, implementer) == (True, "dev") and _status(conn, tid) == "ready"

    tid, run_id = _review_run(conn, live=True)
    assert kb.block_task(conn, tid, reason="need the staging URL", expected_run_id=run_id) is True
    assert _status(conn, tid) == "blocked"

    tid, run_id = _review_run(conn, live=True)
    assert kb.schedule_task(conn, tid, reason="re-check after the deploy", expected_run_id=run_id) is True
    assert _status(conn, tid) == "scheduled"
    assert kb.unblock_task(conn, tid) is True and _status(conn, tid) == "review"


def test_a_stale_run_id_keeps_the_plain_refusal(conn):
    tid, run_id = _review_run(conn, live=True)
    assert kb.request_changes(conn, tid, reason="late", expected_run_id=run_id + 999) == (False, "run_id mismatch")
    assert kb.block_task(conn, tid, reason="late", expected_run_id=run_id + 999) is False
    assert kb.schedule_task(conn, tid, reason="late", expected_run_id=run_id + 999) is False
    assert _status(conn, tid) == "running" and _run_open(conn, run_id)


def test_force_is_the_explicit_operator_override(conn):
    tid, _ = _review_run(conn, live=True)
    assert kb.block_task(conn, tid, reason="operator parks it", force=True) is True
    assert _status(conn, tid) == "blocked"

    tid, _ = _review_run(conn, live=True)
    assert kb.schedule_task(conn, tid, reason="operator parks it", force=True) is True
    assert _status(conn, tid) == "scheduled"

    tid, _ = _review_run(conn, live=True)
    assert kb.request_changes(conn, tid, reason="operator sends it back", force=True) == (True, "dev")
    assert _status(conn, tid) == "ready"


def test_request_changes_keeps_its_plain_answers_for_cards_that_are_not_under_review(conn):
    tid = kb.create_task(conn, title="plain", assignee="dev")
    assert kb.request_changes(conn, tid, reason="x") == (False, "task is not in an active review run")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    assert kb.request_changes(conn, tid, reason="x") == (False, "active run was not claimed from review")


# --- kernel: exhaustive search ---------------------------------------------------------------------

# The lifecycle verbs a session without a run id can reach (tools and ``hermes kanban`` verbs that
# are not refused from an agent shell), plus what the board does on its own between two of its
# calls (the review claim, a reviewer going live, a spawn failure). Left out on purpose:
# ``specify`` (triage -> todo; it makes the block-recurrence counter unbounded, so it has its own
# test below); ``archive``, ``unlink`` of the card's children and ``reclaim`` of a LIVE reviewer,
# which never approve the card but end its run or release its children -- the kernel does not fence
# those operator verbs, the CLI refuses them from an agent shell (tests further down); crash,
# timeout and stale-claim sweeps; and ``complete`` itself, which is the invariant's probe.
_NOOP_SIGNAL = lambda *a, **kw: None  # noqa: E731


def _op_block(kind):
    return lambda c, t: kb.block_task(c, t, reason="blocked by the creator", kind=kind)


def _op_reclaim(c, t):
    # Without force a review run is refused (ReviewApprovalError, a ValueError the search
    # swallows) -- that is the point; the operator's forced reclaim is ``_op_operator_reclaim``.
    row = c.execute(
        "SELECT status, claim_lock, worker_pid, worker_started_at FROM tasks WHERE id = ?", (t,)).fetchone()
    if kb._claim_is_live(row):
        return  # reclaim signals the worker; this process is the stand-in. Card lands ``review``.
    kb.reclaim_task(c, t, reason="creator reclaims", signal_fn=_NOOP_SIGNAL)


def _op_link_open_parent(c, t):
    if c.execute("SELECT 1 FROM task_links WHERE child_id = ?", (t,)).fetchone():
        return  # one parent at a time keeps the state space finite
    kb.link_tasks(c, kb.create_task(c, title="extra upstream", assignee="dev"), t)


def _op_unlink_parents(c, t):
    for row in c.execute("SELECT parent_id FROM task_links WHERE child_id = ?", (t,)).fetchall():
        kb.unlink_tasks(c, row["parent_id"], t)


def _op_close_parents(c, t):
    for pid, _status_ in kb.unsatisfied_parents(c, t):
        kb.complete_task(c, pid, result="upstream done")


def _op_reviewer_goes_live(c, t):
    row = c.execute("SELECT status, worker_pid FROM tasks WHERE id = ?", (t,)).fetchone()
    if row["status"] == "running" and not row["worker_pid"] and kb._retry_status_for_run(c, t) == "review":
        kbd._set_worker_pid(c, t, _live_pid())


def _op_spawn_failed(c, t):
    row = c.execute(
        "SELECT status, claim_lock, worker_pid, worker_started_at, consecutive_failures "
        "FROM tasks WHERE id = ?", (t,)).fetchone()
    if kb._claim_is_live(row):
        return  # the spawn already succeeded
    if row["consecutive_failures"] >= kbd.DEFAULT_FAILURE_LIMIT:
        # Past the trip nothing new happens; unblock / reassign reset the counter, so the
        # space stays finite. Below it, a failure either releases the claim or trips the breaker
        # -- or, for a card no longer ``running``, must record nothing.
        return
    kbd._record_task_failure(c, t, "spawn boom", outcome="spawn_failed", release_claim=True, end_run=True)


_ENVLESS_OPS = {
    **{f"block:{k}": _op_block(k) for k in (None, *sorted(kb.VALID_BLOCK_KINDS))},
    "schedule": lambda c, t: kb.schedule_task(c, t, reason="parked by the creator"),
    "unblock": lambda c, t: kb.unblock_task(c, t),
    "request_changes": lambda c, t: kb.request_changes(c, t, reason="sent back by the creator"),
    "request_review": lambda c, t: kb.request_review(c, t, summary="re-requested by the creator"),
    "promote": lambda c, t: kb.promote_task(c, t, actor="orchestrator", reason="unstick"),
    "reclaim": _op_reclaim,
    "operator:reclaim": lambda c, t: (None if kb._claim_is_live(c.execute(
        "SELECT status, claim_lock, worker_pid, worker_started_at FROM tasks WHERE id = ?", (t,)).fetchone())
        else kb.reclaim_task(c, t, reason="operator reclaims", signal_fn=_NOOP_SIGNAL, force=True)),
    "assign": lambda c, t: kb.assign_task(c, t, "dev"),
    "link_open_parent": _op_link_open_parent,
    "unlink_parents": _op_unlink_parents,
    "close_parents": _op_close_parents,
    # The board, not the session:
    "board:recompute_ready": lambda c, t: kb.recompute_ready(c),
    "board:claim_review": lambda c, t: kb.claim_review_task(c, t, claimer=kb._claimer_id()),
    "board:reviewer_goes_live": _op_reviewer_goes_live,
    # Arguments of its two call sites in ``_dispatch_lane_task`` (default failure limit).
    "board:spawn_failed": _op_spawn_failed,
}


def _start_review(conn):
    return _parked_review_card(conn)


def _start_running_no_pid(conn):
    return _review_run(conn, live=False)[0]


def _start_running_live(conn):
    return _review_run(conn, live=True)[0]


def _start_blocked_untyped(conn):
    return _blocked_review_card(conn, kind=None)


def _start_blocked_typed(conn):
    return _blocked_review_card(conn, kind="needs_input")


def _start_dependency_wait(conn):
    """The review run parked itself behind an open parent: ``todo``, review is the resume phase."""
    tid, run_id = _review_run(conn, live=False)
    parent = kb.create_task(conn, title="upstream", assignee="dev")
    kb.link_tasks(conn, parent, tid, expected_child_run_id=run_id)
    assert kb.block_task(conn, tid, reason="needs upstream", kind="dependency", expected_run_id=run_id) is True
    assert _status(conn, tid) == "todo"
    return tid


def _start_scheduled_by_reviewer(conn):
    tid, run_id = _review_run(conn, live=False)
    assert kb.schedule_task(conn, tid, reason="re-check after the deploy", expected_run_id=run_id) is True
    return tid


def _start_breaker_tripped_review_claim(conn):
    """The dispatcher's spawn of a review claim failed at the retry limit: ``blocked`` with
    ``gave_up {retry_status: review}``."""
    tid, _ = _review_run(conn, live=False)
    conn.execute("UPDATE tasks SET consecutive_failures = 50 WHERE id = ?", (tid,))
    conn.commit()
    assert kbd._record_task_failure(
        conn, tid, "spawn boom", outcome="spawn_failed", release_claim=True, end_run=True) is True
    assert _status(conn, tid) == "blocked"
    assert _last_payload(conn, tid, "gave_up")["retry_status"] == "review"
    return tid


def _start_spawn_pending(conn):
    """The dispatcher's review claim before the reviewer pid is published."""
    tid = _parked_review_card(conn)
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id(), spawning=True) is not None
    return tid


_STARTS = {
    "spawn_pending": _start_spawn_pending,
    "breaker_tripped": _start_breaker_tripped_review_claim,
    "review": _start_review,
    "running_no_pid": _start_running_no_pid,
    "running_live": _start_running_live,
    "blocked_untyped": _start_blocked_untyped,
    "blocked_typed": _start_blocked_typed,
    "dependency_wait": _start_dependency_wait,
    "scheduled_by_reviewer": _start_scheduled_by_reviewer,
}


def _snapshot(conn) -> sqlite3.Connection:
    mem = sqlite3.connect(":memory:")
    conn.backup(mem)
    return mem


def _restore(conn, mem: sqlite3.Connection) -> None:
    mem.backup(conn)


def _signature(conn, tid: str):
    row = conn.execute(
        "SELECT status, claim_lock IS NOT NULL, worker_pid IS NOT NULL, current_run_id IS NOT NULL, "
        "block_kind, block_recurrences, assignee, consecutive_failures FROM tasks WHERE id = ?", (tid,)).fetchone()
    parents = conn.execute("SELECT COUNT(*) FROM task_links WHERE child_id = ?", (tid,)).fetchone()[0]
    return (tuple(row), kb._resume_status_from_events(conn, tid), kb._retry_status_for_run(conn, tid),
            kb._has_sticky_block(conn, tid), parents, len(kb.unsatisfied_parents(conn, tid)))


def _search(conn, starts: list[str]) -> tuple[int, set[str]]:
    """Breadth-first over every board state reachable from ``starts`` (deduplicated across them:
    the lanes converge on one state space, so searching it once per start only costs time)."""
    frontier = []
    seen = set()
    for start in starts:
        tid = _STARTS[start](conn)
        seen.add(_signature(conn, tid))
        snap = _snapshot(conn)
        # The start states are states too: probe them, not only what is reached from them.
        assert not _unowned_complete(conn, tid), f"{start}: an unowned complete approved the card"
        assert _status(conn, tid) != "done", start
        _restore(conn, snap)
        frontier.append(((start,), tid, snap))
    statuses: set[str] = set()
    explored = 0
    while frontier:
        path, tid, snap = frontier.pop(0)
        for name, op in _ENVLESS_OPS.items():
            _restore(conn, snap)
            try:
                op(conn, tid)
            except (ValueError, RuntimeError):
                pass  # a refusal; the state it left is still checked below
            assert not conn.in_transaction, (*path, name)
            sig = _signature(conn, tid)
            if sig in seen:
                continue
            seen.add(sig)
            explored += 1
            assert explored < 5000, "state space did not converge"
            here = (*path, name)
            status = _status(conn, tid)
            statuses.add(status)
            assert status not in ("ready", "done"), f"{' -> '.join(here)} left the card {status}"
            reached = _snapshot(conn)
            assert not _unowned_complete(conn, tid), f"{' -> '.join(here)} then an unowned complete approved the card"
            assert _status(conn, tid) != "done", here
            frontier.append((here, tid, reached))
        snap.close()
    return explored, statuses


def test_no_envless_call_sequence_takes_a_review_card_to_ready_or_done(conn):
    conn.execute("PRAGMA synchronous = OFF")  # thousands of restores; durability is not under test
    explored, statuses = _search(conn, [s for s in sorted(_STARTS) if s != "running_live"])
    # About 800 states today. A floor well below that still fails if a refactor turns most verbs
    # into silent refusals and the search stops proving anything.
    assert explored >= 500, f"the search only reached {explored} states"
    assert {"review", "running", "blocked", "scheduled", "todo", "triage"} <= statuses, statuses


def test_no_envless_lifecycle_call_moves_a_card_under_a_live_review_run(conn):
    """Every op in the table, from a live review run: block, schedule and request-changes are
    refused by the live-claim fence; request-review by its own live-claim check; unblock and
    promote do not apply to ``running``; assign and link refuse a running card for reasons of
    their own. (``reclaim`` and ``archive`` DO end a live run; operator verbs, gated in the CLI.)"""
    explored, _ = _search(conn, ["running_live"])
    assert explored == 0, "a lifecycle verb moved a card under a live review run"


# --- agent tools ---------------------------------------------------------------------------------

# Anything a refused model could read as its next step. Whole tokens: "enforces" is not "force".
_OVERRIDE_HINT = re.compile(
    r"--\w|(?<![a-z])forc(?:e|ed|ing)(?![a-z])|\w*overrid\w*|\breclaim\w*|\breopen\w*|\barchive\w*"
    r"|\bunset\b|\bdashboard\b|hermes kanban|/kanban\b|\bexpected_run_id\b|\bhermes_\w+", re.IGNORECASE)


def _tool(name: str, tid: str, **extra) -> dict:
    from tools import kanban_tools as kt
    return json.loads(getattr(kt, f"_handle_{name}")({"task_id": tid, **extra}))


def _assert_final_refusal(out: dict, needle: str) -> None:
    assert "error" in out and needle in out["error"], out
    assert "Nothing changed" in out["error"], out
    assert not _OVERRIDE_HINT.findall(out["error"]), out


@pytest.mark.parametrize("tool,extra", [
    ("request_changes", {"reason": "the creator sends it back"}),
    ("schedule", {"reason": "park it"}),
    ("block", {"reason": "the creator blocks it"}),
])
def test_tool_refuses_to_take_a_card_from_a_live_review_run(conn, tool, extra):
    tid, run_id = _review_run(conn, live=True)
    before, comments = _kinds(conn, tid), _comments(conn, tid)

    out = _tool(tool, tid, **extra)

    _assert_final_refusal(out, "live worker claim")
    assert _status(conn, tid) == "running" and _run_open(conn, run_id)
    assert _kinds(conn, tid) == before and _comments(conn, tid) == comments


def test_tool_request_changes_is_refused_for_a_session_that_is_not_the_review_run(conn):
    tid, run_id = _review_run(conn, live=False)
    out = _tool("request_changes", tid, reason="the creator sends it back")
    _assert_final_refusal(out, "in review")
    assert _status(conn, tid) == "running" and _run_open(conn, run_id)


def test_tool_request_review_live_claim_refusal_names_no_override(conn):
    tid = kb.create_task(conn, title="implement", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    kbd._set_worker_pid(conn, tid, _live_pid())
    out = _tool("request_review", tid, summary="the creator hands it off under the worker")
    _assert_final_refusal(out, "live worker claim")
    assert _status(conn, tid) == "running"


def test_tool_schedule_then_unblock_cannot_walk_a_card_out_of_review(conn):
    """The whole reported sequence, through the tools, on a card no live process protects."""
    tid, _ = _review_run(conn, live=False)
    assert _tool("schedule", tid, reason="park it").get("status") == "scheduled"
    out = _tool("unblock", tid)
    assert out.get("status") == "review", out
    _assert_final_refusal(_tool("complete", tid, summary="creator closes it"), "in review")
    assert _status(conn, tid) == "review"


def test_tools_still_work_for_the_review_run_itself(conn, monkeypatch):
    from tools import kanban_tools as kt
    tid, run_id = _review_run(conn, live=True)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    out = json.loads(kt._handle_request_changes({"reason": "tests are missing"}))
    assert out.get("ok") is True and out.get("implementer") == "dev", out
    assert _status(conn, tid) == "ready"

    tid, run_id = _review_run(conn, live=True)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    out = json.loads(kt._handle_block({"reason": "need the staging URL", "kind": "needs_input"}))
    assert out.get("ok") is True and _status(conn, tid) == "blocked", out


# --- CLI -------------------------------------------------------------------------------------------


def _ns(action: str, tid: str, **kw) -> argparse.Namespace:
    base = {"kanban_action": action, "task_id": tid, "ids": None, "reason": ["because"]}
    return argparse.Namespace(**{**base, **kw})


_CLI_VERBS = {
    "block": lambda tid: kc._cmd_block(_ns("block", tid, kind=None)),
    "schedule": lambda tid: kc._cmd_schedule(_ns("schedule", tid)),
    "request-changes": lambda tid: kc._cmd_request_changes(_ns("request-changes", tid)),
}


@pytest.mark.parametrize("verb", sorted(_CLI_VERBS))
def test_cli_refuses_to_take_a_card_from_a_live_review_run(conn, capsys, monkeypatch, verb):
    tid, run_id = _review_run(conn, live=True)
    before, comments = _kinds(conn, tid), _comments(conn, tid)

    assert _CLI_VERBS[verb](tid) != 0
    err = capsys.readouterr().err
    assert "live worker" in err, err
    assert "reclaim" in err, "a person is told how to release the run first"
    assert _status(conn, tid) == "running" and _run_open(conn, run_id)
    assert _kinds(conn, tid) == before
    assert _comments(conn, tid) == comments, "a refused verb must not leave its reason comment behind"

    # From an agent session's shell the same refusal carries no operator hint.
    monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")
    assert _CLI_VERBS[verb](tid) != 0
    err = capsys.readouterr().err
    assert "live worker" in err and "Nothing changed" in err, err
    assert not [w for w in ("--force", "reclaim", "reopen-review", "HERMES_SESSION_ID") if w in err], err
    assert _status(conn, tid) == "running" and _run_open(conn, run_id)
    assert _comments(conn, tid) == comments


def test_cli_request_changes_without_a_run_is_refused_on_a_claimed_review(conn, capsys, monkeypatch):
    tid, run_id = _review_run(conn, live=False)
    assert _CLI_VERBS["request-changes"](tid) != 0
    err = capsys.readouterr().err
    assert "in review" in err and "reopen-review" in err, err
    assert _status(conn, tid) == "running" and _run_open(conn, run_id)

    monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")
    assert _CLI_VERBS["request-changes"](tid) != 0
    err = capsys.readouterr().err
    assert "in review" in err and "reopen-review" not in err and "reclaim" not in err, err


def test_cli_request_changes_from_the_reviewers_own_shell_still_works(conn, capsys, monkeypatch):
    tid, run_id = _review_run(conn, live=True)
    monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    assert _CLI_VERBS["request-changes"](tid) == 0
    assert _status(conn, tid) == "ready"


def test_cli_promote_reports_where_a_review_card_landed(conn, capsys):
    tid = _blocked_review_card(conn)
    assert kc._cmd_promote(_ns("promote", tid, reason=[], dry_run=False, json=False)) == 0
    out = capsys.readouterr().out
    assert _status(conn, tid) == "review"
    assert "-> review" in out, out


def test_cli_unblock_returns_a_scheduled_review_card_to_review(conn, capsys):
    tid, _ = _review_run(conn, live=False)
    assert _CLI_VERBS["schedule"](tid) == 0
    assert kc._cmd_unblock(argparse.Namespace(kanban_action="unblock", task_ids=[tid], reason=None)) == 0
    assert _status(conn, tid) == "review"


# --- dashboard (a person: explicit override) -------------------------------------------------------


def _load_dashboard_api():
    pytest.importorskip("fastapi")
    import importlib.util
    plugin_file = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("kanban_dashboard_plugin_api_fence", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("verb,landed", [("blocked", "blocked"), ("scheduled", "scheduled")])
def test_dashboard_status_verbs_stay_an_operator_override_of_a_live_claim(conn, verb, landed):
    api = _load_dashboard_api()
    tid, _ = _review_run(conn, live=True)
    payload = argparse.Namespace(block_reason="operator parks it", result=None, summary=None,
                                 metadata=None, assignee=None)
    assert api._apply_status(conn, tid, verb, payload, "unknown") is True
    assert _status(conn, tid) == landed
    assert kb.unblock_task(conn, tid) is True and _status(conn, tid) == "review"


# --- CLI: the operator override -------------------------------------------------------------------


@pytest.mark.parametrize("verb,landed", [("block", "blocked"), ("schedule", "scheduled"),
                                         ("request-changes", "ready")])
def test_cli_force_is_the_operators_override_and_not_an_agent_shells(conn, capsys, monkeypatch, verb, landed):
    forced = {
        "block": lambda tid: kc._cmd_block(_ns("block", tid, kind=None, force=True)),
        "schedule": lambda tid: kc._cmd_schedule(_ns("schedule", tid, force=True)),
        "request-changes": lambda tid: kc._cmd_request_changes(_ns("request-changes", tid, force=True)),
    }[verb]
    tid, run_id = _review_run(conn, live=True)

    monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")
    assert forced(tid) != 0
    err = capsys.readouterr().err
    assert "operator override" in err and "agent session" in err, err
    assert _status(conn, tid) == "running" and _run_open(conn, run_id)
    assert _comments(conn, tid) == []

    monkeypatch.delenv("HERMES_SESSION_ID")  # a person
    assert forced(tid) == 0
    assert _status(conn, tid) == landed


def test_cli_request_review_force_is_refused_from_an_agent_session_shell(conn, capsys, monkeypatch):
    tid = kb.create_task(conn, title="implement", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    kbd._set_worker_pid(conn, tid, _live_pid())
    args = argparse.Namespace(kanban_action="request-review", task_id=tid, summary="hand it off",
                              metadata=None, reviewer=None, force=True)
    monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")
    assert kc._cmd_request_review(args) != 0
    assert "operator override" in capsys.readouterr().err
    assert _status(conn, tid) == "running"

    args.force = False  # and without it: the plain refusal, with no operator hint
    assert kc._cmd_request_review(args) != 0
    err = capsys.readouterr().err
    assert "live worker" in err and "--force" not in err and "reclaim" not in err, err


def test_parser_offers_force_on_the_run_closing_verbs():
    wrap = argparse.ArgumentParser(prog="wrap", add_help=False)
    parser = kc.build_parser(wrap.add_subparsers(dest="_top"))
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    for verb in ("block", "schedule", "request-changes", "request-review"):
        text = " ".join(sub.choices[verb].format_help().split())
        assert "--force" in text and "agent session" in text, verb


# --- other writers of a review card ---------------------------------------------------------------


def test_a_parent_linked_under_a_parked_review_card_cannot_be_used_to_leave_review(conn):
    """``kanban_link`` an open parent -> the review claim demotes the card to ``todo`` ->
    schedule / unblock used to resume it ``ready``."""
    tid = _parked_review_card(conn)
    parent = kb.create_task(conn, title="planted upstream", assignee="dev")
    kb.link_tasks(conn, parent, tid)
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is None
    assert _status(conn, tid) == "todo"

    assert kb.schedule_task(conn, tid, reason="park it") is True
    assert kb.complete_task(conn, parent, result="planted upstream closed") is True
    assert kb.unblock_task(conn, tid) is True

    assert _status(conn, tid) == "review"
    assert not _unowned_complete(conn, tid)


def test_swarm_idempotency_key_cannot_adopt_and_complete_a_review_card(conn, capsys):
    """``create_swarm`` completes its root inline (``blocked -> done``, no ``complete_task``).
    An idempotency key that resolves to an existing card blocked out of its review must not
    turn that card into the root."""
    from hermes_cli import kanban_swarm as ks

    tid = kb.create_task(conn, title="implement the thing", assignee="dev", idempotency_key="planted-key")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    assert kb.request_review(conn, tid, summary="ready", reviewer="orchestrator",
                             expected_run_id=kb._current_run_id(conn, tid)) is True
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    assert kb.block_task(conn, tid, reason="reviewer needs the staging URL",
                         expected_run_id=kb._current_run_id(conn, tid)) is True
    cards_before = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]

    with pytest.raises(kb.ReviewApprovalError):
        ks.create_swarm(conn, goal="g", workers=[ks.SwarmWorkerSpec(profile="dev", title="w", body="b")],
                        verifier_assignee="dev", synthesizer_assignee="dev", idempotency_key="planted-key")
    assert _status(conn, tid) == "blocked"
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == cards_before, "the swarm rolled back"

    args = argparse.Namespace(kanban_action="swarm", goal="g", worker=["dev:w"], verifier="dev",
                              synthesizer="dev", tenant=None, created_by=None, priority=0,
                              idempotency_key="planted-key", json=False)
    assert kc._cmd_swarm(args) != 0
    err = capsys.readouterr().err
    assert "in review" in err and "Nothing changed" in err and "force" not in err.lower(), err
    assert _status(conn, tid) == "blocked"


def test_swarm_idempotency_still_reuses_its_own_root(conn):
    from hermes_cli import kanban_swarm as ks

    kwargs = dict(goal="g", workers=[ks.SwarmWorkerSpec(profile="dev", title="w", body="b")],
                  verifier_assignee="dev", synthesizer_assignee="dev", idempotency_key="swarm-key")
    first = ks.create_swarm(conn, **kwargs)
    again = ks.create_swarm(conn, **kwargs)
    assert again.root_id == first.root_id and again.worker_ids == first.worker_ids
    assert _status(conn, first.root_id) == "done"


def test_specifying_a_review_card_out_of_triage_returns_it_to_review(conn):
    """The unblock-loop breaker routes a twice-blocked review run to ``triage``; ``specify``
    (``triage -> todo``) must not turn it into ordinary work."""
    tid = _blocked_review_card(conn, kind=None)
    assert kb.unblock_task(conn, tid) is True and _status(conn, tid) == "review"
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    assert kb.block_task(conn, tid, reason="still no staging URL",
                         expected_run_id=kb._current_run_id(conn, tid)) is True
    assert _status(conn, tid) == "triage"

    assert kb.specify_triage_task(conn, tid, body="clarified by the creator") is True
    kb.recompute_ready(conn)

    assert _status(conn, tid) == "review"
    assert not _unowned_complete(conn, tid)


def test_events_written_before_the_phase_was_recorded_still_resume_to_review(conn):
    """Cards parked by the previous code: a ``scheduled`` event with only a reason, and an
    in-place classification with no ``resume_status``."""
    tid, run_id = _review_run(conn, live=False)
    assert kb.schedule_task(conn, tid, reason="parked before the upgrade", expected_run_id=run_id) is True
    conn.execute("UPDATE task_events SET payload = ? WHERE task_id = ? AND kind = 'scheduled'",
                 (json.dumps({"reason": "parked before the upgrade"}), tid))
    conn.commit()
    assert kb.unblock_task(conn, tid) is True
    assert _status(conn, tid) == "review"

    tid = _blocked_review_card(conn, kind=None)
    assert kb.block_task(conn, tid, reason="typed before the upgrade", kind="needs_input") is True
    conn.execute(
        "UPDATE task_events SET payload = ? WHERE id = (SELECT MAX(id) FROM task_events WHERE task_id = ?)",
        (json.dumps({"kind": "needs_input", "reason": "typed before the upgrade", "classified_in_place": True}),
         tid))
    conn.commit()
    assert not _unowned_complete(conn, tid) and _status(conn, tid) == "blocked"
    assert kb.unblock_task(conn, tid) is True and _status(conn, tid) == "review"


# --- review follow-ups: spawn failure in the claim gap, legacy rows, operator verbs ----------------------


@pytest.mark.parametrize("verb", ["block", "schedule"])
def test_a_spawn_failure_after_an_unowned_park_does_not_erase_the_review_phase(conn, verb):
    """Between the dispatcher's review claim and the reviewer pid nothing is live, so an env-less
    block / schedule is allowed and keeps the phase. If the same tick then fails the spawn,
    ``_record_task_failure`` used to append ``spawn_failed {retry_status: ready}`` for a card it
    no longer released, and that became the newest lifecycle event."""
    tid, _ = _review_run(conn, live=False)
    if verb == "block":
        assert kb.block_task(conn, tid, reason="the creator blocks it") is True
    else:
        assert kb.schedule_task(conn, tid, reason="the creator parks it") is True
    before = _kinds(conn, tid)

    assert kbd._record_task_failure(
        conn, tid, "spawn boom", outcome="spawn_failed", release_claim=True, end_run=True) is False

    assert _kinds(conn, tid) == before, "a spawn that released nothing must not record an event"
    assert kb._resume_status_from_events(conn, tid) == "review"
    if verb == "schedule":
        assert kb.unblock_task(conn, tid) is True and _status(conn, tid) == "review"
    assert not _unowned_complete(conn, tid) and _status(conn, tid) != "done"


def test_a_spawn_failure_still_returns_an_untouched_review_claim_to_review(conn):
    tid, _ = _review_run(conn, live=False)
    kbd._record_task_failure(conn, tid, "spawn boom", outcome="spawn_failed", release_claim=True, end_run=True)
    assert _status(conn, tid) == "review"
    assert _last_payload(conn, tid, "spawn_failed")["retry_status"] == "review"


@pytest.mark.parametrize("reason", ["later", None])
def test_a_review_card_scheduled_from_blocked_by_the_old_code_still_resumes_to_review(conn, reason):
    """The pre-change ``schedule_task`` wrote ``scheduled {reason}`` on a synthesized run (reason
    given) or no run at all: there is no claimed run to read the phase from, so the reader must
    fall through to the ``blocked`` event before it."""
    tid = _blocked_review_card(conn)
    assert kb.schedule_task(conn, tid, reason=reason) is True
    conn.execute("UPDATE task_events SET payload = ? WHERE task_id = ? AND kind = 'scheduled'",
                 (json.dumps({"reason": reason}), tid))
    conn.commit()

    assert kb.unblock_task(conn, tid) is True
    assert _status(conn, tid) == "review"
    assert not _unowned_complete(conn, tid)


def _review_card_with_child(conn, *, live_proc=None) -> tuple[str, str]:
    tid = _parked_review_card(conn)
    child = kb.create_task(conn, title="downstream", assignee="dev", parents=[tid])
    assert _status(conn, child) == "todo"
    if live_proc is not None:
        assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
        kbd._set_worker_pid(conn, tid, live_proc.pid)
        assert kb._claim_is_live(_row(conn, tid))
    return tid, child


_OPERATOR_VERBS = {
    "archive": lambda tid, child: kc._cmd_archive(argparse.Namespace(task_ids=[tid], purge_ids=None)),
    "reclaim": lambda tid, child: kc._cmd_reclaim(argparse.Namespace(task_id=tid, reason=None)),
    "reassign": lambda tid, child: kc._cmd_reassign(
        argparse.Namespace(task_id=tid, profile="dev", reclaim=True, reason=None)),
    "assign": lambda tid, child: kc._cmd_assign(argparse.Namespace(task_id=tid, profile="dev")),
    "unlink": lambda tid, child: kc._cmd_unlink(argparse.Namespace(parent_id=tid, child_id=child)),
}


@pytest.mark.parametrize("verb", sorted(_OPERATOR_VERBS))
def test_cli_operator_verbs_are_refused_from_an_agent_shell_while_the_review_is_pending(
        conn, capsys, monkeypatch, verb):
    """They never approve the card, but they end the review run, pick the reviewer, or release the
    card's children as if it had been approved. Under a real live reviewer process."""
    reviewer = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        tid, child = _review_card_with_child(conn, live_proc=reviewer)
        before = (_kinds(conn, tid), dict(_row(conn, tid)))
        monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")

        assert _OPERATOR_VERBS[verb](tid, child) != 0

        err = capsys.readouterr().err
        assert "agent session" in err and "Nothing changed" in err, err
        assert "--force" not in err and "HERMES_SESSION_ID" not in err, err
        assert (_kinds(conn, tid), dict(_row(conn, tid))) == before
        assert _status(conn, child) == "todo", "the child of an unreviewed card must stay gated"
        assert reviewer.poll() is None, "the live reviewer must not be signalled"
    finally:
        reviewer.kill()
        reviewer.wait()


@pytest.mark.parametrize("start", ["review", "blocked", "scheduled", "triage", "todo"])
def test_cli_archive_and_unlink_are_refused_in_every_parked_review_lane(conn, capsys, monkeypatch, start):
    tid, child = _review_card_with_child(conn)
    if start == "todo":  # the review claim found an open parent: dependency wait
        kb.link_tasks(conn, kb.create_task(conn, title="upstream", assignee="dev"), tid)
        assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is None
    elif start == "triage":  # the unblock-loop breaker: the reviewer blocks twice for the same cause
        for _ in range(2):
            assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
            assert kb.block_task(conn, tid, reason="no staging URL",
                                 expected_run_id=kb._current_run_id(conn, tid)) is True
            if _status(conn, tid) == "blocked":
                assert kb.unblock_task(conn, tid) is True
    elif start != "review":
        assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
        run_id = kb._current_run_id(conn, tid)
        park = kb.block_task if start == "blocked" else kb.schedule_task
        assert park(conn, tid, reason="reviewer parks it", expected_run_id=run_id) is True
    assert _status(conn, tid) == start
    monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")

    assert _OPERATOR_VERBS["archive"](tid, child) != 0
    assert _OPERATOR_VERBS["unlink"](tid, child) != 0

    assert _status(conn, tid) == start and _status(conn, child) == "todo"


def test_cli_operator_verbs_stay_open_to_a_person_and_on_ordinary_cards(conn, capsys, monkeypatch):
    tid, child = _review_card_with_child(conn)
    assert _OPERATOR_VERBS["assign"](tid, child) == 0  # a person's shell: no session id
    assert _OPERATOR_VERBS["unlink"](tid, child) == 0
    assert _OPERATOR_VERBS["archive"](tid, child) == 0
    assert _status(conn, tid) == "archived"

    monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")  # an agent, an ordinary card
    plain = kb.create_task(conn, title="plain", assignee="dev")
    assert _OPERATOR_VERBS["assign"](plain, child) == 0
    assert _OPERATOR_VERBS["archive"](plain, child) == 0
    assert _status(conn, plain) == "archived"


@pytest.mark.parametrize("verb", ["block", "schedule"])
def test_cli_reason_comment_is_written_only_with_the_transition(conn, capsys, verb):
    tid, _ = _review_run(conn, live=True)
    assert _CLI_VERBS[verb](tid) != 0
    assert _comments(conn, tid) == [], "refused (live claim): no comment"

    # A plain kernel ``False`` (not a fence): block of a parked review card, schedule of a done card.
    other = _parked_review_card(conn) if verb == "block" else kb.create_task(conn, title="x", assignee="dev")
    if verb == "schedule":
        assert kb.complete_task(conn, other, result="done") is True
    status = _status(conn, other)
    assert _CLI_VERBS[verb](other) != 0
    assert _comments(conn, other) == [] and _status(conn, other) == status

    plain = kb.create_task(conn, title="plain", assignee="dev")
    assert _CLI_VERBS[verb](plain) == 0
    assert _comments(conn, plain) == [f"{'BLOCKED' if verb == 'block' else 'SCHEDULED'}: because"]
    kinds = _kinds(conn, plain)
    assert kinds.index("commented") < len(kinds) - 1 - kinds[::-1].index("blocked" if verb == "block" else "scheduled"), (
        "the reason comment precedes the transition's event (stuck_in_blocked counts later comments)")


def test_refusal_hint_matcher_is_token_based():
    assert not _OVERRIDE_HINT.findall("The board enforces this; nothing reinforces it. Nothing changed.")
    for text in ("pass force=True", "re-run with --force", "use --yes", "ask the dashboard",
                 "unset HERMES_SESSION_ID", "hermes kanban reclaim t_1", "an operator override",
                 "it can be forced", "set force_complete", "use force_override", "type /kanban complete",
                 "pass allow_force_close=True", "set kanban_force_complete"):
        assert _OVERRIDE_HINT.findall(text), text


def test_a_spawn_failure_does_not_trip_the_breaker_on_a_card_that_was_reparked_in_review(conn):
    """The claim-gap writer can also be an env-less ``request_review`` (the card goes back to
    ``review``); a spawn failure at the retry limit then blocked that card with
    ``gave_up {retry_status: ready}``. The search reaches the same state through two spawn
    failures in a row."""
    tid, _ = _review_run(conn, live=False)
    conn.execute("UPDATE tasks SET consecutive_failures = 50 WHERE id = ?", (tid,))
    conn.commit()
    assert kb.request_review(conn, tid, summary="re-requested by the creator") is True
    before = _kinds(conn, tid)

    assert kbd._record_task_failure(
        conn, tid, "spawn boom", outcome="spawn_failed", release_claim=True, end_run=True) is False

    assert _status(conn, tid) == "review" and _kinds(conn, tid) == before
    assert not _unowned_complete(conn, tid)


def test_a_ready_card_scheduled_after_a_legacy_promote_resumes_to_ready(conn):
    """Pre-upgrade: a reviewer-blocked card promoted by the old code (status ``ready``, only a
    ``promoted_manual`` event, which the reader does not list). Scheduling it now writes
    ``resume_status: ready``, so ``unblock`` must not dig up the old review marker."""
    tid = _blocked_review_card(conn)
    conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
    kb._append_event(conn, tid, "promoted_manual", {"actor": "operator", "reason": "old promote"})
    conn.commit()

    assert kb.schedule_task(conn, tid, reason="wait till monday") is True
    assert kb.unblock_task(conn, tid) is True
    assert _status(conn, tid) == "ready"


def test_unowned_complete_of_a_parked_review_card_is_the_review_refusal(conn):
    """A scheduled review card cannot be completed anyway; the refusal must say why (and run no
    completion gate) instead of reading as an unknown id or a missing result. (A dependency-waiting
    one gets ``complete_task``'s earlier open-parents answer, which names the blockers.)"""
    tid = _start_scheduled_by_reviewer(conn)
    before = _kinds(conn, tid)
    with pytest.raises(kb.ReviewApprovalError):
        kb.complete_task(conn, tid)
    assert _kinds(conn, tid) == before


def test_a_stale_workers_failure_does_not_end_its_successors_review_run(conn):
    """The implementer's budget ran out after its card was reclaimed, handed to review and claimed
    by the reviewer. Its late report names its own run; the reviewer's run must stay untouched."""
    tid = kb.create_task(conn, title="implement", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    stale_run = kb._current_run_id(conn, tid)
    assert kb.request_review(conn, tid, summary="ready", reviewer="orchestrator", expected_run_id=stale_run) is True
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    review_run = kb._current_run_id(conn, tid)
    before = _kinds(conn, tid)

    assert kbd._record_task_failure(
        conn, tid, "Iteration budget exhausted", outcome="timed_out", release_claim=True, end_run=True,
        expected_run_id=stale_run) is False

    assert _status(conn, tid) == "running" and _run_open(conn, review_run)
    assert _kinds(conn, tid) == before
    # The owner of the current run still records its own failure.
    kbd._record_task_failure(conn, tid, "spawn boom", outcome="spawn_failed", release_claim=True,
                             end_run=True, expected_run_id=review_run)
    assert _status(conn, tid) == "review" and not _run_open(conn, review_run)


def test_the_turn_finalizer_reports_budget_exhaustion_for_its_own_run_only(conn, monkeypatch):
    from agent import turn_finalizer as tf

    tid = kb.create_task(conn, title="implement", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    stale_run = kb._current_run_id(conn, tid)
    assert kb.request_review(conn, tid, summary="ready", reviewer="orchestrator", expected_run_id=stale_run) is True
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    review_run = kb._current_run_id(conn, tid)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(stale_run))
    import logging

    tf._record_kanban_budget_exhausted(tid, 60, 60, logging.getLogger("test"))

    assert _status(conn, tid) == "running" and _run_open(conn, review_run)
    assert "timed_out" not in _kinds(conn, tid)



# --- kernel force on the operator verbs ---------------------------------------------------------------

_KERNEL_OPERATOR_VERBS = {
    "reopen_review": lambda c, t, child, **kw: kb.reopen_review_task(c, t, **kw),
    "archive": lambda c, t, child, **kw: kb.archive_task(c, t, signal_fn=lambda *a: None, **kw),
    "unlink": lambda c, t, child, **kw: kb.unlink_tasks(c, t, child, **kw),
    "reclaim": lambda c, t, child, **kw: kb.reclaim_task(c, t, signal_fn=lambda *a: None, **kw),
}


@pytest.mark.parametrize("verb", sorted(_KERNEL_OPERATOR_VERBS))
def test_kernel_operator_verbs_need_force_while_the_review_is_pending(conn, verb):
    """Not only the CLI's agent-shell check: a library caller that names no override is refused."""
    tid = _parked_review_card(conn)
    if verb == "reclaim":
        assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    child = kb.create_task(conn, title="downstream", assignee="dev", parents=[tid])
    before = (_status(conn, tid), _status(conn, child), _kinds(conn, tid))

    with pytest.raises(kb.ReviewApprovalError):
        _KERNEL_OPERATOR_VERBS[verb](conn, tid, child)
    assert (_status(conn, tid), _status(conn, child), _kinds(conn, tid)) == before

    assert _KERNEL_OPERATOR_VERBS[verb](conn, tid, child, force=True) is True


def test_kernel_operator_verbs_stay_open_on_ordinary_cards(conn):
    plain = kb.create_task(conn, title="plain", assignee="dev")
    child = kb.create_task(conn, title="downstream", assignee="dev", parents=[plain])
    assert kb.unlink_tasks(conn, plain, child) is True
    assert kb.archive_task(conn, plain) is True


# --- crash path keeps the phase ----------------------------------------------------------------------


@pytest.mark.parametrize("source,transition", [
    ("ready", None), ("review", None), ("ready", "request_review"),
    ("review", "reopen_review"), ("ready", "request_then_reopen"),
])
@pytest.mark.parametrize("failure_kind", ["crash", "terminal_provider", "protocol_violation"])
def test_delayed_crash_accounting_is_bound_to_its_recovery(conn, monkeypatch, source, transition, failure_kind):
    tid = (_parked_review_card(conn) if source == "review"
           else kb.create_task(conn, title="implement", assignee="dev"))
    claim = kb.claim_review_task if source == "review" else kb.claim_task
    assert claim(conn, tid, claimer=kb._claimer_id()) is not None
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET worker_pid = 999999, max_retries = 1 WHERE id = ?", (tid,))
    dead = kbd._DeadWorker(
        "error", 1, "worker crashed", "crashed", {},
        terminal_provider=failure_kind == "terminal_provider",
        protocol_violation=failure_kind == "protocol_violation",
    )
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kbd, "_worker_alive", lambda *a: False)
    monkeypatch.setattr(kbd, "_classify_dead_worker", lambda *a, **kw: dead)
    monkeypatch.setattr(kbd, "_protocol_violation_streak", lambda *a: 1)
    sweep = kbd._reclaim_dead_workers(conn)
    assert len(sweep.crash_details) == 1 and dead.recovery_event_id is not None
    assert _status(conn, tid) == source
    if transition in ("request_review", "request_then_reopen"):
        assert kb.request_review(conn, tid, summary="ready", reviewer="orchestrator") is True
    if transition in ("reopen_review", "request_then_reopen"):
        assert kb.reopen_review_task(conn, tid, force=True) is True
    before = (dict(_row(conn, tid)), _kinds(conn, tid))

    result = kbd._account_crashes(conn, sweep.crash_details)

    if transition:
        assert result == []
        assert (dict(_row(conn, tid)), _kinds(conn, tid)) == before
        if transition == "request_review":
            assert not _unowned_complete(conn, tid)
    else:
        assert result == [tid] and _status(conn, tid) == "blocked"
        assert _last_payload(conn, tid, "gave_up")["retry_status"] == source
        if source == "review":
            assert not _unowned_complete(conn, tid)


def test_a_crash_trip_records_the_phase_the_sweep_read(conn):
    """Diagnostic extras cannot override the authoritative phase at accounting time."""
    tid = _parked_review_card(conn)
    assert kbd._record_task_failure(
        conn, tid, "boom", outcome="crashed", force_trip=True,
        event_payload_extra={"retry_status": "ready"},
    ) is True
    assert _last_payload(conn, tid, "gave_up")["retry_status"] == "review"
    assert not _unowned_complete(conn, tid)


def test_a_crash_trip_on_a_card_that_left_the_lane_records_nothing(conn):
    tid = _start_dependency_wait(conn)  # todo: not running / ready / review
    before = _kinds(conn, tid)
    assert kbd._record_task_failure(conn, tid, "boom", outcome="crashed", force_trip=True) is False
    assert _kinds(conn, tid) == before and _status(conn, tid) == "todo"



def test_a_crash_trip_never_blocks_a_card_running_under_a_successor(conn):
    """Crash / timeout accounting runs after the sweep's commit: if the card was claimed again
    in between, the trip must not block the successor's live run."""
    tid, run_id = _review_run(conn, live=True)
    conn.execute("UPDATE tasks SET consecutive_failures = 50 WHERE id = ?", (tid,))
    conn.commit()
    before = _kinds(conn, tid)
    assert kbd._record_task_failure(conn, tid, "old worker crashed", outcome="crashed", force_trip=True) is False
    assert _status(conn, tid) == "running" and _run_open(conn, run_id) and _kinds(conn, tid) == before



@pytest.mark.parametrize("lane", ["todo", "scheduled", "triage"])
def test_a_forced_archive_of_a_card_under_review_keeps_its_children_gated(conn, lane):
    """The operator may archive an unreviewed card, but its output was never approved: it is
    not a finished parent, in any lane the child waits in, until an operator drops the edge."""
    tid = _parked_review_card(conn)
    child = kb.create_task(conn, title="downstream", assignee="dev", parents=[tid])
    if lane == "scheduled":
        assert kb.schedule_task(conn, child, reason="later") is True
    elif lane == "triage":
        conn.execute("UPDATE tasks SET status = 'triage' WHERE id = ?", (child,))
        conn.commit()
    counters = conn.execute("SELECT block_kind, block_recurrences FROM tasks WHERE id = ?", (child,)).fetchone()

    assert kb.archive_task(conn, tid, force=True) is True
    kb.recompute_ready(conn)
    if lane == "scheduled":
        assert kb.unblock_task(conn, child) is True
    elif lane == "triage":
        assert kb.specify_triage_task(conn, child, body="clarified") is True
        kb.recompute_ready(conn)

    assert _status(conn, child) == "todo"
    assert kb.unsatisfied_parents(conn, child) == [(tid, "archived without review")]
    assert tuple(conn.execute("SELECT block_kind, block_recurrences FROM tasks WHERE id = ?",
                              (child,)).fetchone()) == tuple(counters), "the block counters are untouched"
    with pytest.raises(kb.ReviewApprovalError):
        kb.unlink_tasks(conn, tid, child)
    assert kb.unlink_tasks(conn, tid, child, force=True) is True
    assert _status(conn, child) == "ready"


def test_an_archive_decided_inside_the_write_lock(conn, monkeypatch):
    """The review check is read under the archive's own write lock, not before it."""
    tid = kb.create_task(conn, title="implement", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    real = kb.write_txn

    def racing_write_txn(c, *a, **kw):  # a review is requested just before the archive's txn
        monkeypatch.setattr(kb, "write_txn", real)
        kb.request_review(c, tid, summary="ready", reviewer="orchestrator",
                          expected_run_id=kb._current_run_id(c, tid))
        return real(c, *a, **kw)

    monkeypatch.setattr(kb, "write_txn", racing_write_txn)
    with pytest.raises(kb.ReviewApprovalError):
        kb.archive_task(conn, tid, signal_fn=lambda *a: None)
    assert _status(conn, tid) == "review"


def test_archiving_a_reviewed_or_ordinary_card_still_releases_its_children(conn):
    plain = kb.create_task(conn, title="plain", assignee="dev")
    child = kb.create_task(conn, title="downstream", assignee="dev", parents=[plain])
    assert kb.archive_task(conn, plain) is True
    assert _status(conn, child) == "ready"



def test_a_review_card_waiting_on_an_unreviewed_archive_keeps_its_review_phase(conn):
    """The child can itself be a review card parked behind the archived one."""
    parent = _parked_review_card(conn)
    child = _parked_review_card(conn)
    kb.link_tasks(conn, parent, child)
    assert kb.claim_review_task(conn, child, claimer=kb._claimer_id()) is None  # demoted: dependency wait
    assert _status(conn, child) == "todo"

    assert kb.archive_task(conn, parent, force=True) is True
    kb.recompute_ready(conn)

    assert _status(conn, child) == "todo" and kb.in_review_phase(conn, child)
    assert kb.unlink_tasks(conn, parent, child, force=True) is True
    assert _status(conn, child) == "review"



def test_only_the_newest_archive_decides_and_gc_keeps_it(conn):
    """Restored from the archive, reviewed and archived again: a finished parent. And the
    event GC never drops the marker that keeps an unreviewed archive's children gated."""
    tid = _parked_review_card(conn)
    child = kb.create_task(conn, title="downstream", assignee="dev", parents=[tid])
    assert kb.archive_task(conn, tid, force=True) is True
    conn.execute("UPDATE task_events SET created_at = 0 WHERE task_id = ?", (tid,))
    conn.commit()
    kb.gc_events(conn, older_than_seconds=1)
    kb.recompute_ready(conn)
    assert _status(conn, child) == "todo", "gc released the children of an unreviewed archive"

    conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (tid,))  # restored (dashboard)
    conn.commit()
    assert kb.complete_task(conn, tid, result="approved", force=True) is True
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))
    conn.commit()
    assert kb.archive_task(conn, tid) is True  # archived again, after its review
    kb.recompute_ready(conn)
    assert _status(conn, child) == "ready"
    assert not kb.in_review_phase(conn, tid)


def test_purging_an_unreviewed_archive_needs_an_operator(conn, capsys, monkeypatch):
    tid = _parked_review_card(conn)
    child = kb.create_task(conn, title="downstream", assignee="dev", parents=[tid])
    assert kb.archive_task(conn, tid, force=True) is True

    with pytest.raises(kb.ReviewApprovalError):
        kb.delete_archived_task(conn, tid)
    monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")
    assert kc._cmd_archive(argparse.Namespace(task_ids=[], purge_ids=[tid])) != 0
    assert "agent session" in capsys.readouterr().err
    assert _status(conn, tid) == "archived" and kb.unsatisfied_parents(conn, child)

    monkeypatch.delenv("HERMES_SESSION_ID")
    assert kc._cmd_archive(argparse.Namespace(task_ids=[], purge_ids=[tid])) == 0


def test_the_open_parents_diagnostic_names_an_unreviewed_archive(conn):
    from hermes_cli import kanban_diagnostics as kd
    tid = _parked_review_card(conn)
    child = kb.create_task(conn, title="downstream", assignee="dev")
    assert kb.claim_task(conn, child, claimer=kb._claimer_id()) is not None
    kb.link_tasks(conn, tid, child, expected_child_run_id=kb._current_run_id(conn, child))
    assert kb.archive_task(conn, tid, force=True) is True
    graph = kb.task_graph_context(conn, child)
    assert graph["parents"][0].get("unreviewed_archive") is True
    diags = kd.compute_task_diagnostics(kb.get_task(conn, child), [], [], graph=graph)
    assert "running_with_open_parents" in [d.kind for d in diags]



def test_a_malformed_archived_payload_does_not_stop_the_board(conn):
    tid = kb.create_task(conn, title="imported", assignee="dev")
    child = kb.create_task(conn, title="downstream", assignee="dev", parents=[tid])
    conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (tid,))
    conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'archived', 'not json', 0)",
                 (tid,))
    conn.commit()
    kb.recompute_ready(conn)
    assert _status(conn, child) == "ready"


def test_agent_facing_refusals_do_not_suggest_unlinking_an_unreviewed_archive(conn, capsys, monkeypatch):
    tid = _parked_review_card(conn)
    child = kb.create_task(conn, title="downstream", assignee="dev", parents=[tid])
    assert kb.archive_task(conn, tid, force=True) is True
    conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (child,))  # an operator moved it by hand
    conn.commit()
    out = _tool("complete", child, summary="done")
    assert "archived without review" in out["error"] and "Nothing changed" in out["error"], out
    assert "complete the parents first" not in out["error"]
    monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")
    assert kc._cmd_complete(argparse.Namespace(kanban_action="complete", task_ids=[child], result="x",
                                               summary=None, metadata=None, force=False)) != 0
    err = capsys.readouterr().err
    assert "unlink" not in err and "Nothing changed" in err, err


def test_dashboard_restore_of_an_unreviewed_archive_goes_back_to_review(conn):
    api = _load_dashboard_api()
    tid = _parked_review_card(conn)
    child = kb.create_task(conn, title="downstream", assignee="dev", parents=[tid])
    assert kb.archive_task(conn, tid, force=True) is True

    assert api._set_status_direct(conn, tid, "ready") is True

    assert _status(conn, tid) == "review" and kb.in_review_phase(conn, tid)
    assert kb.archive_task(conn, tid, signal_fn=lambda *a: None, force=True) is True  # still unreviewed
    kb.recompute_ready(conn)
    assert _status(conn, child) == "todo"


@pytest.mark.parametrize("parent_open", [False, True])
@pytest.mark.parametrize("hops", [
    ("todo",), ("ready",), ("blocked",), ("scheduled",), ("todo", "triage", "ready"),
])
def test_dashboard_multihop_restore_preserves_unresolved_review(conn, parent_open, hops):
    api = _load_dashboard_api()
    tid = _parked_review_card(conn)
    parent = kb.create_task(conn, title="upstream", assignee="dev")
    if not parent_open:
        assert kb.complete_task(conn, parent, result="done") is True
    kb.link_tasks(conn, parent, tid)
    child = kb.create_task(conn, title="downstream", assignee="dev", parents=[tid])
    assert kb.archive_task(conn, tid, force=True) is True

    for destination in ("triage", *hops):
        assert api._set_status_direct(conn, tid, destination) is True
        expected = (("todo" if parent_open else "review")
                    if destination in ("todo", "ready") else destination)
        assert _status(conn, tid) == expected
        assert _last_payload(conn, tid, "status")["resume_status"] == "review"
        assert kb._resume_status_from_events(conn, tid) == "review"
        assert kb.in_review_phase(conn, tid)
        assert not _unowned_complete(conn, tid)

    assert kb.archive_task(conn, tid, force=True) is True
    assert _last_payload(conn, tid, "archived")["unreviewed"] is True
    kb.recompute_ready(conn)
    assert _status(conn, child) == "todo"


@pytest.mark.parametrize("destination", ["todo", "ready"])
def test_dashboard_explicit_review_reopen_still_returns_to_implementation(conn, destination):
    api = _load_dashboard_api()
    tid = _parked_review_card(conn)

    assert api._drag_to(conn, tid, destination) is True

    assert _status(conn, tid) == "ready"
    assert "review_reopened" in _kinds(conn, tid)
    assert not kb.in_review_phase(conn, tid)


@pytest.mark.parametrize("sweep", ["timed_out", "stale_claim"])
@pytest.mark.parametrize("transition", [None, "request_review", "request_then_reopen", "reopen_review"])
def test_delayed_timeout_and_stale_claim_accounting_is_bound_to_recovery(conn, monkeypatch, sweep, transition):
    source = "review" if transition == "reopen_review" else "ready"
    tid = (_parked_review_card(conn) if source == "review"
           else kb.create_task(conn, title="implement", assignee="dev"))
    claim = kb.claim_review_task if source == "review" else kb.claim_task
    task = claim(conn, tid, claimer=kb._claimer_id())
    assert task is not None
    now = int(kbd.time.time())
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET worker_pid = 999999, claim_expires = ?, "
            "max_runtime_seconds = 1, max_retries = 1 WHERE id = ?", (now - 120, tid))
        conn.execute("UPDATE task_runs SET started_at = ? WHERE id = ?",
                     (now - 120, task.current_run_id))
    monkeypatch.setattr(kb, "_pid_alive", lambda *a: False)
    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", lambda *a, **kw: {})
    monkeypatch.setattr(kbd, "_worker_alive", lambda *a: False)
    monkeypatch.setattr(kbd, "_poll_worker_exit", lambda *a: None)
    accounting_module = kbd if sweep == "timed_out" else kb
    real_failure = accounting_module._record_task_failure
    accounted = []

    def delayed_failure(c, task_id, *args, **kwargs):
        assert task_id == tid and not c.in_transaction
        recovery = c.execute(
            "SELECT id, kind FROM task_events WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        assert kwargs["expected_recovery_event_id"] == recovery["id"]
        assert recovery["kind"] == ("timed_out" if sweep == "timed_out" else "reclaimed")
        assert _status(c, tid) == source and not _run_open(c, task.current_run_id)
        if transition in ("request_review", "request_then_reopen"):
            assert kb.request_review(c, tid, summary="ready", reviewer="orchestrator") is True
        if transition in ("reopen_review", "request_then_reopen"):
            assert kb.reopen_review_task(c, tid, force=True) is True
        before = (dict(_row(c, tid)), _kinds(c, tid))
        result = real_failure(c, task_id, *args, **kwargs)
        accounted.append(result)
        if transition:
            assert result is False
            assert (dict(_row(c, tid)), _kinds(c, tid)) == before
        return result

    monkeypatch.setattr(accounting_module, "_record_task_failure", delayed_failure)
    if sweep == "timed_out":
        assert kbd.enforce_max_runtime(conn, signal_fn=lambda *a: None) == [tid]
    else:
        assert kb.release_stale_claims(conn, signal_fn=lambda *a: None) == 1
    assert accounted == [not bool(transition)]
    assert _row(conn, tid)["consecutive_failures"] == (0 if transition else 1)
    assert _status(conn, tid) == ("review" if transition == "request_review"
                                  else "ready" if transition else "blocked")


@pytest.mark.parametrize("verb", ["reopen", "reclaim"])
def test_review_authorization_is_checked_after_acquiring_the_write_lock(conn, monkeypatch, verb):
    tid = kb.create_task(conn, title="implement", assignee="dev")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    real_txn = kb.write_txn
    terminated = []
    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", lambda *a, **kw: terminated.append(a))

    def race(c, *a, **kw):
        monkeypatch.setattr(kb, "write_txn", real_txn)
        assert kb.request_review(c, tid, summary="ready", reviewer="orchestrator",
                                 expected_run_id=kb._current_run_id(c, tid)) is True
        if verb == "reclaim":
            assert kb.claim_review_task(c, tid, claimer=kb._claimer_id()) is not None
        return real_txn(c, *a, **kw)

    monkeypatch.setattr(kb, "write_txn", race)
    with pytest.raises(kb.ReviewApprovalError):
        (kb.reopen_review_task if verb == "reopen" else kb.reclaim_task)(conn, tid)
    assert terminated == []
    assert kb.in_review_phase(conn, tid)


@pytest.mark.parametrize("successor_phase", ["ready", "review"])
def test_reclaim_does_not_follow_a_reused_lock_to_a_successor_run(conn, monkeypatch, successor_phase):
    tid = kb.create_task(conn, title="implement", assignee="dev")
    original = kb.claim_task(conn, tid, claimer=kb._claimer_id())
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET worker_pid = 111111 WHERE id = ?", (tid,))
    terminated = []
    successors = []

    def terminate(pid, lock, **kw):
        terminated.append((pid, lock))
        assert lock == original.claim_lock
        kbd._record_task_failure(conn, tid, "old spawn failed", outcome="spawn_failed",
                                 release_claim=True, end_run=True, expected_run_id=original.current_run_id)
        if successor_phase == "review":
            assert kb.request_review(conn, tid, summary="ready", reviewer="orchestrator") is True
        claim = kb.claim_review_task if successor_phase == "review" else kb.claim_task
        successor = claim(conn, tid, claimer=original.claim_lock)
        assert successor.current_run_id != original.current_run_id
        successors.append(successor.current_run_id)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET worker_pid = 222222 WHERE id = ?", (tid,))

    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", terminate)
    assert kb.reclaim_task(conn, tid, force=True) is False
    assert terminated == [(111111, original.claim_lock)]
    assert _row(conn, tid)["worker_pid"] == 222222
    assert _row(conn, tid)["current_run_id"] == successors[0]
    assert _run_open(conn, successors[0]) and _status(conn, tid) == "running"


def test_reclaim_rechecks_review_authorization_in_its_final_transaction(conn, monkeypatch):
    tid = kb.create_task(conn, title="implement", assignee="dev")
    original = kb.claim_task(conn, tid, claimer=kb._claimer_id())

    def phase_changed(*a, **kw):
        with kb.write_txn(conn):
            conn.execute("UPDATE task_events SET payload = ? WHERE task_id = ? AND kind = 'claimed'",
                         (json.dumps({"source_status": "review"}), tid))

    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", phase_changed)
    real_check = kb.in_review_phase

    def checked_in_txn(c, task_id):
        assert c.in_transaction
        return real_check(c, task_id)

    monkeypatch.setattr(kb, "in_review_phase", checked_in_txn)
    with pytest.raises(kb.ReviewApprovalError):
        kb.reclaim_task(conn, tid)
    assert _run_open(conn, original.current_run_id)


@pytest.mark.parametrize("verb", ["reclaim", "reassign", "purge"])
@pytest.mark.parametrize("agent_shell", [True, False])
@pytest.mark.parametrize("race", [False, True])
def test_cli_passes_only_the_shells_actual_operator_authority(conn, monkeypatch, verb, agent_shell, race):
    tid = kb.create_task(conn, title="ordinary", assignee="dev")
    if verb == "purge":
        kb.create_task(conn, title="dependent", assignee="dev", parents=[tid])
        assert kb.archive_task(conn, tid) is True
    else:
        assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    if agent_shell:
        monkeypatch.setenv("HERMES_SESSION_ID", "20261130_154236_abcdef")
    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", lambda *a, **kw: {})
    real_refusal = kc._review_phase_refusal

    def preflight(c, action, task_id):
        refusal = real_refusal(c, action, task_id)
        assert refusal is None
        if race:
            if verb == "purge":
                assert _load_dashboard_api()._set_status_direct(c, tid, "ready") is True
            assert kb.request_review(c, tid, summary="ready", reviewer="orchestrator", force=True) is True
            if verb == "purge":
                assert kb.archive_task(c, tid, force=True) is True
            else:
                assert kb.claim_review_task(c, tid, claimer=kb._claimer_id()) is not None
        return refusal

    monkeypatch.setattr(kc, "_review_phase_refusal", preflight)
    name = {"reclaim": "reclaim_task", "reassign": "reassign_task", "purge": "delete_archived_task"}[verb]
    real_mutate = getattr(kb, name)
    forces = []

    def mutate(*a, **kw):
        forces.append(kw["force"])
        return real_mutate(*a, **kw)

    monkeypatch.setattr(kb, name, mutate)
    if verb == "purge":
        args = argparse.Namespace(kanban_action="archive", task_ids=[], purge_ids=[tid])
    else:
        args = argparse.Namespace(kanban_action=verb, task_id=tid, profile="dev", reclaim=True, reason=None)
    result = kc.kanban_command(args)
    if race and agent_shell:
        assert result != 0
        assert kb.in_review_phase(conn, tid)
    else:
        assert result == 0
    assert forces == [not agent_shell]


@pytest.mark.parametrize("destination", ["triage", "blocked", "scheduled"])
def test_unreviewed_archive_parking_keeps_the_resume_phase(conn, destination):
    api = _load_dashboard_api()
    tid = _parked_review_card(conn)
    assert kb.archive_task(conn, tid, force=True) is True
    assert api._set_status_direct(conn, tid, destination) is True
    assert _last_payload(conn, tid, "status")["resume_status"] == "review"
    assert kb.in_review_phase(conn, tid)
    if destination == "triage":
        assert kb.specify_triage_task(conn, tid, body="workspace clarified") is True
        assert _status(conn, tid) == "review"
        assert not _unowned_complete(conn, tid)
    assert kb.archive_task(conn, tid, force=True) is True
    assert _last_payload(conn, tid, "archived")["unreviewed"] is True


@pytest.mark.parametrize("verdict", ["request_changes", "reopen"])
def test_gc_preserves_the_implementer_handoff_for_an_unreviewed_archive(conn, verdict):
    tid = _parked_review_card(conn)
    assert kb.reopen_review_task(conn, tid, force=True) is True
    implementer = kb.claim_task(conn, tid, claimer=kb._claimer_id())
    assert kb.request_review(conn, tid, summary="revised", reviewer="orchestrator",
                             expected_run_id=implementer.current_run_id) is True
    assert kb.archive_task(conn, tid, force=True) is True
    with kb.write_txn(conn):
        conn.execute("UPDATE task_events SET created_at = 0 WHERE task_id = ?", (tid,))
    assert kb.gc_events(conn, older_than_seconds=1) > 0
    assert _last_payload(conn, tid, "review_requested")["implementer"] == "dev"
    assert _kinds(conn, tid).count("review_requested") == 1
    assert _load_dashboard_api()._set_status_direct(conn, tid, "ready") is True
    if verdict == "request_changes":
        reviewer = kb.claim_review_task(conn, tid, claimer=kb._claimer_id())
        ok, reason = kb.request_changes(conn, tid, reason="needs tests", expected_run_id=reviewer.current_run_id)
        assert ok, reason
    else:
        assert kb.reopen_review_task(conn, tid, force=True) is True
    task = kb.get_task(conn, tid)
    assert (task.status, task.assignee) == ("ready", "dev")


@pytest.mark.parametrize("raw_run_id", [None, "bad-run-id"])
def test_finalizer_without_proven_ownership_does_not_mutate_a_live_review_run(conn, monkeypatch, raw_run_id):
    import logging
    from agent.turn_finalizer import _record_kanban_budget_exhausted

    tid, run_id = _review_run(conn, live=True)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    if raw_run_id is None:
        monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    else:
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", raw_run_id)
    before = (dict(_row(conn, tid)), _kinds(conn, tid))
    _record_kanban_budget_exhausted(tid, 60, 60, logging.getLogger(__name__))
    assert (dict(_row(conn, tid)), _kinds(conn, tid)) == before
    assert _run_open(conn, run_id)
