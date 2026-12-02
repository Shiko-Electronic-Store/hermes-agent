"""Dispatch gates and the claim must agree on the assignee (#147534).

The dispatcher gates (``kanban.dispatch_profiles`` allowlist, profile existence,
per-profile cap) run against the assignee read at tick start. A reassignment
landing between those gates and the claim must not spawn a worker as the new,
never-vetted profile: the claim loses and the next tick gates the new assignee.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_default_assignee as kbda
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (home / "config.yaml").write_text(
        "kanban:\n  dispatch_profiles: [worker-a]\n", encoding="utf-8",
    )
    kb.init_db()
    return home


@pytest.mark.parametrize("lane", ["ready", "review"])
def test_reassign_inside_claim_window_does_not_spawn_unvetted_profile(
    kanban_home, all_assignees_spawnable, monkeypatch, lane,
):
    spawned_as: list[str] = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="card", assignee="worker-a")
        if lane == "review":
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (tid,))
        real_guard = kbd.check_respawn_guard

        def guard_then_reassign(c, task_id, **kw):
            # Last gate before the claim: an operator reassigns the card right now.
            reason = real_guard(c, task_id, **kw)
            with kbc.connect() as other:
                kb.assign_task(other, task_id, "worker-b")
            return reason

        monkeypatch.setattr(kbd, "check_respawn_guard", guard_then_reassign)
        res = kbd.dispatch_once(
            conn, spawn_fn=lambda task, _ws: spawned_as.append(task.assignee) or 4242,
        )
        task = kb.get_task(conn, tid)
        monkeypatch.setattr(kbd, "check_respawn_guard", real_guard)
        nxt = kbd.dispatch_once(conn, spawn_fn=lambda task, _ws: spawned_as.append(task.assignee) or 4242)

    assert task is not None
    assert spawned_as == []
    assert res.spawned == []
    assert (task.status, task.assignee, task.claim_lock) == (lane, "worker-b", None)
    # The next tick gates the card against its real assignee: not on the allowlist.
    assert nxt.spawned == []
    assert nxt.skipped_nonspawnable == [tid]


def test_reassign_before_default_fill_does_not_log_phantom_assignment(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    """A stale unassigned snapshot must not overwrite a real reassignment in the audit log."""
    spawned_as: list[str] = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="unassigned", assignee=None)
        real_apply = kbda.apply_default_assignee

        def assign_before_default(c, task_id, assignee, *, dry_run):
            # The operator assigns the card after the tick read it as unassigned.
            with kbc.connect() as other:
                kb.assign_task(other, task_id, "worker-b")
            return real_apply(c, task_id, assignee, dry_run=dry_run)

        monkeypatch.setattr(kbda, "apply_default_assignee", assign_before_default)
        res = kbd.dispatch_once(
            conn, default_assignee="worker-a",
            spawn_fn=lambda task, _ws: spawned_as.append(task.assignee) or 4242,
        )
        task = kb.get_task(conn, tid)
        assigned_payloads = [
            json.loads(r["payload"])
            for r in conn.execute(
                "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'assigned' ORDER BY id",
                (tid,),
            ).fetchall()
        ]

    assert task is not None
    assert (task.status, task.assignee, task.claim_lock) == ("ready", "worker-b", None)
    assert spawned_as == []
    assert res.spawned == []
    assert res.auto_assigned_default == []
    assert res.skipped_unassigned == []
    assert assigned_payloads == [{"assignee": "worker-b", "from": None}]


def test_failed_default_fill_write_still_buckets_unassigned(
    kanban_home, all_assignees_spawnable, monkeypatch,
):
    """A fill-in whose write failed (no concurrent assign) keeps the card visible as unassigned."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="unassigned", assignee=None)

        def boom(*_a, **_k):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(kb, "_append_event", boom)
        res = kbd.dispatch_once(conn, default_assignee="worker-a", spawn_fn=lambda task, _ws: 4242)
        task = kb.get_task(conn, tid)

    assert task is not None and not task.assignee  # the failed txn rolled the UPDATE back
    assert res.skipped_unassigned == [tid]
    assert (res.auto_assigned_default, res.spawned) == ([], [])


# --- the review fence inside the claim-to-spawn window --------------------------------------------


def _review_card(conn) -> str:
    tid = kb.create_task(conn, title="implement", assignee="worker-a")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    assert kb.request_review(conn, tid, summary="ready", reviewer="worker-a",
                             expected_run_id=kb._current_run_id(conn, tid)) is True
    return tid


@pytest.mark.parametrize("verb", ["block", "schedule", "complete", "request_changes"])
def test_dispatcher_review_claim_is_owned_until_the_reviewer_pid_is_published(
        kanban_home, all_assignees_spawnable, monkeypatch, verb):
    """Between the dispatcher's review claim and the reviewer pid (workspace resolution, spawn)
    no worker process exists yet, but the run is the dispatcher's: an env-less session must not
    close it. Then the spawn fails in the same tick: the card returns to review."""
    calls = {
        "block": lambda c, t: kb.block_task(c, t, reason="the creator blocks it"),
        "schedule": lambda c, t: kb.schedule_task(c, t, reason="the creator parks it"),
        "complete": lambda c, t: kb.complete_task(c, t, result="the creator approves it"),
        "request_changes": lambda c, t: kb.request_changes(c, t, reason="the creator sends it back"),
    }
    seen: list[str] = []
    with kbc.connect() as conn:
        tid = _review_card(conn)

        def spawn(task, _ws):
            with kbc.connect() as other:  # the env-less session, inside the window
                assert other.execute("SELECT worker_pid FROM tasks WHERE id = ?", (tid,)).fetchone()[0] is None
                with pytest.raises(kb.LiveClaimError):
                    calls[verb](other, tid)
                seen.append(other.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0])
            raise RuntimeError("spawn boom")

        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert seen == ["running"]
        assert kb.get_task(conn, tid).status == "review"
        with pytest.raises(kb.ReviewApprovalError):
            kb.complete_task(conn, tid, result="the creator approves it")


def test_the_spawn_window_protection_ends_with_the_claim(kanban_home, monkeypatch):
    """A dispatcher that died mid-spawn holds the card only until its claim expires (then
    ``release_stale_claims`` takes it back); a worker that was announced and died is not pending."""
    import time as _time
    with kbc.connect() as conn:
        tid = _review_card(conn)
        assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id(), spawning=True) is not None
        assert kb._claim_protects_run(conn, tid) is True
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET claim_expires = ? WHERE id = ?", (int(_time.time()) - 1, tid))
        assert kb._claim_protects_run(conn, tid) is False

        tid = _review_card(conn)
        assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id(), spawning=True) is not None
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "spawned", {"pid": 999999}, run_id=kb._current_run_id(conn, tid))
        assert kb._claim_protects_run(conn, tid) is False


def test_a_claim_without_a_spawn_is_not_protected(kanban_home, monkeypatch):
    """``hermes kanban claim`` / library claims never get a worker: nothing to protect."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="by hand", assignee="worker-a")
        assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
        assert kb._claim_protects_run(conn, tid) is False
        assert kb.complete_task(conn, tid, result="done by hand") is True


def test_a_worker_on_another_host_is_protected_while_its_claim_is_unexpired(kanban_home):
    """Its pid means nothing in this process table; the unexpired claim is the evidence."""
    import time as _time
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="remote", assignee="worker-a")
        assert kb.claim_task(conn, tid, claimer="other-host:4242") is not None
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET worker_pid = 999999, claim_expires = ? WHERE id = ?",
                         (int(_time.time()) + 600, tid))
        assert kb._claim_protects_run(conn, tid) is True
        with pytest.raises(kb.LiveClaimError):
            kb.block_task(conn, tid, reason="not mine")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET claim_expires = ? WHERE id = ?", (int(_time.time()) - 1, tid))
        assert kb._claim_protects_run(conn, tid) is False



def test_a_dead_dispatcher_stops_protecting_its_pending_spawn_after_the_launch_window(kanban_home, monkeypatch):
    """The claim lock is the dispatcher's ``host:pid``. A dispatcher that died mid-spawn does not
    hold the card until the claim expires."""
    import subprocess
    import sys
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    with kbc.connect() as conn:
        tid = _review_card(conn)
        host = kb._host_prefix()
        assert kb.claim_review_task(conn, tid, claimer=f"{host}{gone.pid}", spawning=True) is not None
        monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "300")
        assert kb._claim_protects_run(conn, tid) is True, "a worker it started may still adopt the run"
        monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
        assert kb._claim_protects_run(conn, tid) is False
        tid = _review_card(conn)
        assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id(), spawning=True) is not None
        assert kb._claim_protects_run(conn, tid) is True  # this test process is the live dispatcher


def test_foreign_dispatcher_pending_spawn_is_protected_until_expiry(kanban_home, monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(kb.time, "time", lambda: now)
    with kbc.connect() as conn:
        tid = _review_card(conn)
        claimed = kb.claim_review_task(conn, tid, claimer="foreign-host:4242", spawning=True)
        assert claimed is not None and claimed.worker_pid is None
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET claim_expires = ? WHERE id = ?", (now + 1, tid))
        assert kb._claim_protects_run(conn, tid) is True
        with pytest.raises(kb.LiveClaimError):
            kb.block_task(conn, tid, reason="not my pending spawn")
        now += 1
        assert kb._claim_protects_run(conn, tid) is False


@pytest.mark.parametrize("failure_path", ["workspace", "spawn"])
def test_dispatch_failure_cannot_close_a_successor_review_run(
        kanban_home, all_assignees_spawnable, monkeypatch, failure_path):
    original_runs = []
    successor_runs = []
    reports = []
    real_failure = kbd._record_task_failure

    def report(*a, **kw):
        reports.append(kw)
        return real_failure(*a, **kw)

    def replace_then_fail(task, *a, **kw):
        original_runs.append(task.current_run_id)
        with kbc.connect() as other:
            real_failure(other, task.id, "previous failure", outcome="spawn_failed",
                         release_claim=True, end_run=True, expected_run_id=task.current_run_id)
            assert kb.request_review(other, task.id, summary="ready", reviewer="worker-a") is True
            successor = kb.claim_review_task(other, task.id, claimer=task.claim_lock, spawning=True)
            successor_runs.append(successor.current_run_id)
        raise RuntimeError("delayed dispatcher failure")

    monkeypatch.setattr(kbd, "_record_task_failure", report)
    if failure_path == "workspace":
        monkeypatch.setattr(kbd._kbw, "resolve_workspace", replace_then_fail)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="implement", assignee="worker-a")
        result = kbd.dispatch_once(conn, spawn_fn=replace_then_fail, failure_limit=1)
        task = kb.get_task(conn, tid)
        assert result.spawned == [] and result.auto_blocked == []
        assert len(reports) == 1 and reports[0]["expected_run_id"] == original_runs[0]
        assert successor_runs[0] != original_runs[0]
        assert task.current_run_id == successor_runs[0] and task.status == "running"
        assert conn.execute("SELECT ended_at FROM task_runs WHERE id = ?", (successor_runs[0],)).fetchone()[0] is None
        assert task.consecutive_failures == 1
