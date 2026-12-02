"""The run-scoped events a card attempt's owner and worker write: ``owner_admitted``,
``worker_bound``, ``worker_result``, ``worker_lost``.

Each function is one write transaction that checks the claim and appends one event, as
``gateway/session_kanban.py`` used to do inline. Without a board server the gateway and the managed
worker call these in-process; with one they are board-server verbs that need the run's token. The
server then supplies ``run_id`` and ``claim_lock`` from the token and ``pid`` from the peer's kernel
credentials, because these pids decide whether an attempt is still alive. They return a status
instead of raising, so callers keep their own refusal types.
"""
from __future__ import annotations

import json
from typing import Any, Optional

ADMITTED = "admitted"
ALREADY_ADMITTED = "already_admitted"
OTHER_SESSION = "other_session"
STALE = "stale"

_MAX_TEXT = 500
_MAX_REASON = 200


def _need(**values: Any) -> None:
    missing = [name for name, value in values.items() if value is None]
    if missing:
        raise ValueError(f"missing {', '.join(missing)}")


def _claim_current(conn, task_id: str, run_id: int, claim_lock: str) -> bool:
    row = conn.execute("SELECT status, current_run_id, claim_lock FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return bool(row) and row[0] == "running" and row[1] == run_id and row[2] == claim_lock


def _latest_payload(conn, task_id: str, run_id: int, kind: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind=? ORDER BY id DESC LIMIT 1",
        (task_id, run_id, kind)).fetchone()
    if row is None:
        return None
    return json.loads(row[0]) if row[0] else {}


def _short(value: Any, limit: int) -> str:
    return str(value if value is not None else "")[:limit]


def admit_owner(conn, task_id: str, *, session_id: str, request_id: str, owner_db: str,
                run_id: Optional[int] = None, claim_lock: Optional[str] = None, pid: Optional[int] = None,
                birth: Any = None) -> str:
    """The owner's admission marker for this attempt. Retrying the same session is a no-op
    (``already_admitted``); another session for the attempt, or a claim that moved, is refused."""
    _need(run_id=run_id, claim_lock=claim_lock, pid=pid)
    from hermes_cli import kanban_db as kb
    with kb.write_txn(conn):
        marker = _latest_payload(conn, task_id, run_id, "owner_admitted")
        if marker is not None:
            return ALREADY_ADMITTED if marker.get("session_id") == session_id else OTHER_SESSION
        if not _claim_current(conn, task_id, run_id, claim_lock):
            return STALE
        kb._append_event(conn, task_id, "owner_admitted",
                         {"db": _short(owner_db, 4096), "session_id": _short(session_id, 256),
                          "request_id": _short(request_id, 1024), "pid": int(pid), "birth": birth},
                         run_id=run_id)
        return ADMITTED


def bind_worker(conn, task_id: str, *, started_at: Any = None, run_id: Optional[int] = None,
                claim_lock: Optional[str] = None, pid: Optional[int] = None) -> dict:
    """``worker_bound`` for the interpreter running this attempt. Returns ``{"status", "claimed"}``
    where ``claimed`` is the run's ``claimed`` event ``[payload, created_at]`` (it carries the TTL)."""
    _need(run_id=run_id, claim_lock=claim_lock, pid=pid)
    from hermes_cli import kanban_db as kb
    with kb.write_txn(conn):
        if not _claim_current(conn, task_id, run_id, claim_lock):
            return {"status": STALE, "claimed": None}
        kb._append_event(conn, task_id, "worker_bound",
                         {"pid": int(pid), "claim_lock": claim_lock, "started_at": started_at}, run_id=run_id)
        claimed = conn.execute(
            "SELECT payload, created_at FROM task_events WHERE task_id=? AND run_id=? AND kind='claimed' "
            "ORDER BY id DESC LIMIT 1", (task_id, run_id)).fetchone()
    return {"status": "bound", "claimed": [claimed[0], claimed[1]] if claimed else None}


def bound_worker_matches(conn, task_id: str, run_id: int, claim_lock: str, pid: int) -> bool:
    bound = _latest_payload(conn, task_id, run_id, "worker_bound") or {}
    return (bound.get("pid"), bound.get("claim_lock")) == (pid, claim_lock)


def record_worker_result(conn, task_id: str, *, exit_code: int, last_output: str = "",
                         run_id: Optional[int] = None, claim_lock: Optional[str] = None,
                         pid: Optional[int] = None) -> bool:
    """``worker_result`` from the interpreter ``worker_bound`` recorded for this attempt (no other)."""
    _need(run_id=run_id, claim_lock=claim_lock, pid=pid)
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_board_server import retire_reporting_token
    with kb.write_txn(conn):
        payload = {"pid": int(pid), "claim_lock": claim_lock, "exit_code": int(exit_code),
                   "last_output": _short(last_output, _MAX_TEXT)}
        previous = _latest_payload(conn, task_id, run_id, "worker_result")
        if previous is not None:
            if any(previous.get(key) != value for key, value in payload.items()):
                return False
            retire_reporting_token(conn, run_id)
            return True
        if not bound_worker_matches(conn, task_id, run_id, claim_lock, pid):
            return False
        kb._append_event(conn, task_id, "worker_result",
                         payload, run_id=run_id)
        retire_reporting_token(conn, run_id)
        return True


def record_worker_lost(conn, task_id: str, *, reason: str, run_id: Optional[int] = None,
                       claim_lock: Optional[str] = None, pid: Optional[int] = None, bound: bool = False) -> bool:
    """``worker_lost`` for this attempt; dropped when the card has moved past the run."""
    _need(run_id=run_id, claim_lock=claim_lock)
    from hermes_cli import kanban_db as kb
    with kb.write_txn(conn):
        row = conn.execute("SELECT status, current_run_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None or row[0] != "running" or row[1] != run_id:
            return False
        kb._append_event(conn, task_id, "worker_lost",
                         {"reason": _short(reason, _MAX_REASON), "claim_lock": claim_lock, "run_id": run_id,
                          "pid": pid, "bound": bool(bound)},
                         run_id=run_id)
        return True
