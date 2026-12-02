"""Tests for kanban goal_mode — per-card Ralph-style goal loop.

Covers three layers:

1. DB: goal_mode / goal_max_turns persist through create_task + from_row,
   and a legacy DB (without the columns) migrates cleanly.
2. Spawn: _default_spawn sets the HERMES_KANBAN_GOAL_MODE env vars only
   when the card opts in.
3. Loop: goals.run_kanban_goal_loop continuation / completion / budget
   behaviour, driven entirely through injected callbacks (no live model).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import goals


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


# ---------------------------------------------------------------------------
# DB layer
# ---------------------------------------------------------------------------





def test_legacy_db_migrates_goal_columns(tmp_path, monkeypatch):
    """A tasks table created without goal columns must gain them on init."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    db_path = kb.kanban_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Minimal legacy schema: tasks table missing goal_mode / goal_max_turns.
    legacy = sqlite3.connect(db_path)
    legacy.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            body TEXT,
            assignee TEXT,
            status TEXT NOT NULL DEFAULT 'ready',
            priority INTEGER NOT NULL DEFAULT 0,
            created_by TEXT,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            completed_at INTEGER,
            workspace_kind TEXT NOT NULL DEFAULT 'scratch',
            workspace_path TEXT,
            claim_lock TEXT,
            claim_expires INTEGER
        )
        """
    )
    legacy.execute(
        "INSERT INTO tasks (id, title, status, priority, created_at, workspace_kind) "
        "VALUES ('legacy1', 'old', 'ready', 0, 1, 'scratch')"
    )
    legacy.commit()
    legacy.close()

    # init_db runs the additive migration.
    kb.init_db()
    with kbc.connect() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
        assert "goal_mode" in cols
        assert "goal_max_turns" in cols
        task = kb.get_task(conn, "legacy1")
    # Existing row keeps the safe default.
    assert task.goal_mode is False
    assert task.goal_max_turns is None


# ---------------------------------------------------------------------------
# Spawn env
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Goal loop logic (callback-injected, no live model)
# ---------------------------------------------------------------------------

def _patch_judge(monkeypatch, verdicts):
    """Make judge_goal return a scripted sequence of verdicts."""
    seq = list(verdicts)

    def _fake_judge(goal, response, subgoals=None, background_processes=None, **_kw):
        v = seq.pop(0) if seq else "done"
        # 5-tuple contract: verdict, reason, parse failure, wait, transport failure.
        return v, f"scripted:{v}", False, None, False

    monkeypatch.setattr(goals, "judge_goal", _fake_judge)


def test_loop_stops_when_worker_already_completed(monkeypatch):
    # Worker called kanban_complete on its first turn — no judging needed.
    _patch_judge(monkeypatch, ["continue"])  # should never be consulted
    turns = []

    res = goals.run_kanban_goal_loop(
        task_id="t1",
        goal_text="do the thing",
        run_turn=lambda p: turns.append(p) or "x",
        task_status_fn=lambda: "done",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="done already",
    )
    assert res["outcome"] == "completed_by_worker"
    assert turns == []  # no extra turns


def test_loop_stops_on_judge_transport_failure(monkeypatch):
    """Regression #91264: judge transport failure must stop the loop instead of
    being coerced to continue via WAIT."""
    def _failing_judge(*args, **kwargs):
        # 5-tuple: verdict, reason, parse_failed, wait, transport_failed
        return "wait", "judge transport unreachable", False, None, True

    monkeypatch.setattr(goals, "judge_goal", _failing_judge)
    turns = []

    res = goals.run_kanban_goal_loop(
        task_id="t1",
        goal_text="do the thing",
        run_turn=lambda p: turns.append(p) or "x",
        task_status_fn=lambda: "running",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="first attempt",
    )
    assert res["outcome"] == "stopped"
    assert "judge transport failure" in res["reason"]
    assert turns == []


def test_loop_stops_on_worker_failed_flag(monkeypatch):
    """Regression #91264: worker returning {'failed': True} stops the loop
    immediately with the failure reason."""
    _patch_judge(monkeypatch, ["continue", "continue"])

    res = goals.run_kanban_goal_loop(
        task_id="t1",
        goal_text="do the thing",
        run_turn=lambda p: {
            "response": "crashed mid-execution",
            "failed": True,
            "failure_reason": "context_window_exceeded",
        },
        task_status_fn=lambda: "running",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="first attempt",
    )
    assert res["outcome"] == "stopped"
    assert res["reason"] == "worker failed: context_window_exceeded"


def test_loop_stops_on_worker_failed_flag_default_reason(monkeypatch):
    """Regression #91264: worker returning {'failed': True} without failure_reason
    uses 'unknown' as fallback."""
    _patch_judge(monkeypatch, ["continue", "continue"])

    res = goals.run_kanban_goal_loop(
        task_id="t1",
        goal_text="do the thing",
        run_turn=lambda p: {
            "response": "crashed without reason",
            "failed": True,
        },
        task_status_fn=lambda: "running",
        block_fn=lambda r: pytest.fail("should not block"),
        first_response="first attempt",
    )
    assert res["outcome"] == "stopped"
    assert res["reason"] == "worker failed: unknown"







# ---------------------------------------------------------------------------
# CLI judge gate tests (hermes kanban complete bypass fix)
# ---------------------------------------------------------------------------

class TestCLIJudgeGate:
    """hermes kanban complete must apply the same goal_mode judge gate as the
    kanban_complete tool (Issue #38367 sibling gap).

    Uses mocks for kb.get_task and kb.complete_task to avoid depending on the
    full kanban_db schema; the gate logic is the unit under test.
    """

    def _run(self, monkeypatch, *, goal_mode=True, judge_available=True,
             verdict="done", reason="", complete_ok=True, summary="done"):
        import argparse
        import types
        from unittest.mock import MagicMock
        from hermes_cli.kanban import _cmd_complete

        fake_task = types.SimpleNamespace(
            id="t_goal",
            goal_mode=goal_mode,
            title="Finish report",
            body="acceptance: criteria",
        )
        fake_conn = MagicMock()
        complete_calls: list = []

        def fake_connect_closing():
            from contextlib import contextmanager
            @contextmanager
            def _cm():
                yield fake_conn
            return _cm()

        def fake_complete_task(conn, tid, **kw):
            complete_calls.append(tid)
            return complete_ok

        monkeypatch.setattr("hermes_cli.kanban.kb.get_task", lambda conn, tid: fake_task)
        monkeypatch.setattr("hermes_cli.kanban.kb.complete_task", fake_complete_task)
        monkeypatch.setattr("hermes_cli.kanban.kbc.connect_closing", fake_connect_closing)
        monkeypatch.setattr("hermes_cli.kanban._worker_run_id_for", lambda _: None)

        _aux_client = (object(), "judge-model") if judge_available else (None, None)
        monkeypatch.setattr(
            "agent.auxiliary_client.get_text_auxiliary_client",
            lambda name: _aux_client,
        )
        # Match the real judge_goal contract:
        # (verdict, reason, parse_failed, wait_directive, transport_failed)
        monkeypatch.setattr(
            "hermes_cli.goals.judge_goal",
            lambda **kw: (verdict, reason, False, None, False),
        )

        args = argparse.Namespace(task_ids=["t1"], summary=summary, result=None, metadata=None)
        return _cmd_complete(args), complete_calls

    def test_judge_rejects_premature_completion(self, monkeypatch):
        rc, complete_calls = self._run(
            monkeypatch, verdict="continue", reason="criteria not met"
        )
        assert rc != 0, "judge rejection must produce non-zero exit code"
        assert complete_calls == [], (
            "complete_task must NOT be invoked when the judge rejects"
        )


    def test_non_goal_mode_task_skips_gate(self, monkeypatch):
        """Plain (non-goal_mode) tasks are never sent to the judge."""
        rc, complete_calls = self._run(monkeypatch, goal_mode=False)
        assert rc == 0
        assert complete_calls == ["t1"]

    def test_judge_blocked_verdict_rejects_completion(self, monkeypatch):
        """#100954: an unachievable goal must not complete silently.

        The judge's ``blocked`` verdict is a refusal, not a completion —
        ``complete_task`` must never run.
        """
        rc, complete_calls = self._run(
            monkeypatch,
            verdict="blocked",
            reason="the target repository does not exist",
        )
        assert rc != 0, "blocked verdict must reject the completion"
        assert complete_calls == [], "an unachievable goal must never reach complete_task"



def test_goal_loop_resolves_its_run_from_the_claim_lock_when_the_run_id_is_missing(kanban_home, monkeypatch):
    """A goal-loop worker whose HERMES_KANBAN_RUN_ID is missing could no longer block its own
    live card. It proves ownership through the claim lock the dispatcher handed it."""
    from hermes_cli.cli_single_query import goal_loop_run_id

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="goal", assignee="dev")
        task = kb.claim_task(conn, tid, claimer=kb._claimer_id())
        run_id = kb._current_run_id(conn, tid)
        monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)

        monkeypatch.delenv("HERMES_KANBAN_CLAIM_LOCK", raising=False)
        assert goal_loop_run_id(conn, tid) is None
        monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", "someone-else:1")
        assert goal_loop_run_id(conn, tid) is None
        monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", task.claim_lock)
        assert goal_loop_run_id(conn, tid) is None, "the lock alone is shared by every claim of the dispatcher"
        import os as _os
        from hermes_cli import kanban_db_dispatch as kbd
        kbd._set_worker_pid(conn, tid, _os.getpid())  # this process is the run's worker
        assert goal_loop_run_id(conn, tid) == run_id
        assert kb.block_task(conn, tid, reason="judge: unachievable", expected_run_id=run_id) is True



def test_goal_loop_accepts_a_launcher_further_up_its_process_chain(kanban_home, monkeypatch):
    from hermes_cli import cli_single_query as csq
    from hermes_cli import kanban_db_dispatch as kbd

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="goal", assignee="dev")
        task = kb.claim_task(conn, tid, claimer=kb._claimer_id())
        run_id = kb._current_run_id(conn, tid)
        kbd._set_worker_pid(conn, tid, 424242)  # a wrapper some levels above this process
        monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", task.claim_lock)
        assert csq.goal_loop_run_id(conn, tid) is None
        with monkeypatch.context() as m:
            m.setattr(csq, "_own_process_chain", lambda depth=8: {1111, 424242})
            assert csq.goal_loop_run_id(conn, tid) == run_id
    import os as _os
    chain = csq._own_process_chain()
    assert _os.getpid() in chain and _os.getppid() in chain


@pytest.mark.parametrize("raw_run_id", [None, "bad-run-id"])
@pytest.mark.parametrize("ownership", ["unresolved", "lost"])
def test_goal_worker_loop_stops_without_ownership_and_never_adopts_a_successor(
        kanban_home, monkeypatch, raw_run_id, ownership):
    import os
    from types import SimpleNamespace
    from hermes_cli import cli_single_query as csq
    from hermes_cli import kanban_db_dispatch as kbd

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="goal", body="finish the implementation", assignee="dev",
                             goal_mode=True, goal_max_turns=4)
        original = kb.claim_task(conn, tid, claimer=kb._claimer_id())
        if ownership == "lost":
            kbd._set_worker_pid(conn, tid, os.getpid())
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", original.claim_lock)
    if raw_run_id is None:
        monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    else:
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", raw_run_id)
    turns = []
    judged = []
    successors = []

    def judge(*a, **kw):
        judged.append(True)
        return "continue", "needs more work", False, None, False

    def run_turn(prompt):
        turns.append(prompt)
        assert len(turns) == 1, "the old worker continued after ownership loss"
        with kbc.connect() as c:
            kbd._record_task_failure(c, tid, "old run failed", outcome="spawn_failed",
                                     release_claim=True, end_run=True, expected_run_id=original.current_run_id)
            successor = kb.claim_task(c, tid, claimer=original.claim_lock, spawning=True)
            # Even the same published launcher cannot cause the loop to rebind its run.
            kbd._set_worker_pid(c, tid, os.getpid())
            successors.append(successor.current_run_id)
        return "continuation finished"

    monkeypatch.setattr(goals, "judge_goal", judge)
    csq._run_kanban_goal_loop_q(SimpleNamespace(), "first attempt", run_turn=run_turn)

    assert len(turns) == (1 if ownership == "lost" else 0)
    if ownership == "unresolved":
        assert judged == []
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
        expected = successors[0] if successors else original.current_run_id
        assert task.status == "running" and task.current_run_id == expected
        assert conn.execute("SELECT ended_at FROM task_runs WHERE id = ?", (expected,)).fetchone()[0] is None
