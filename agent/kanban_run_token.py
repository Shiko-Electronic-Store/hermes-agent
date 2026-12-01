"""In-memory home of a card attempt's run token (boundary mode).

The board server mints one token per run and hands it down the attempt's chain: dispatcher, worker
client, the gateway's ``kanban.run`` (field ``run_token``), then the managed worker's bootstrap frame
(``kanban_run_token``). It never goes into ``kanban_json`` (persisted), argv or env: the agent's
terminal children inherit the env, and the token is what lets a process act as the run.

Two holders live here:

* the gateway's ``remember`` / ``recall``, keyed by (board, task, run): what ``kanban.run`` received,
  for this run's bootstrap frame and for the owner-side events. Gone on restart, so after a gateway
  restart the owner-side ``worker_lost`` for that attempt is refused (logged) and the run is settled by
  the board server's own crash accounting, as for any dead owner;
* the managed worker's ``bind`` / ``for_task``: this process's own run, read by its kanban tools, the
  turn finalizer and the goal loop, only for the card this worker owns.
"""
from __future__ import annotations

import threading
from typing import Optional

_LOCK = threading.Lock()
_BY_ATTEMPT: dict[tuple[str, str, int], str] = {}
_OWN: Optional[tuple[str, int, str]] = None  # (task_id, run_id, token) of this worker process


def remember(board: str, task_id: str, run_id: int, token: Optional[str]) -> None:
    if not token:
        return
    with _LOCK:
        _BY_ATTEMPT[(str(board), str(task_id), int(run_id))] = str(token)


def recall(board: str, task_id: str, run_id: int) -> Optional[str]:
    with _LOCK:
        return _BY_ATTEMPT.get((str(board), str(task_id), int(run_id)))


def forget(board: str, task_id: str, run_id: int) -> None:
    with _LOCK:
        _BY_ATTEMPT.pop((str(board), str(task_id), int(run_id)), None)


def bind(task_id: str, run_id: int, token: Optional[str]) -> None:
    """This worker process runs ``task_id``'s run ``run_id``; keep its token (if any) in memory."""
    global _OWN
    with _LOCK:
        _OWN = (str(task_id), int(run_id), str(token)) if token else None
    if token:
        _not_dumpable()


def for_task(task_id: Optional[str]) -> Optional[str]:
    """The token of this worker's own run when ``task_id`` is its card; None otherwise."""
    with _LOCK:
        own = _OWN
    if own is None or not task_id or own[0] != str(task_id):
        return None
    return own[2]


def clear() -> None:
    global _OWN
    with _LOCK:
        _OWN = None
        _BY_ATTEMPT.clear()


def _not_dumpable() -> None:
    """Linux: keep same-uid processes (the agent's own shells) from reading this process's memory or
    ``/proc/<pid>/environ``; ``/proc/<pid>/stat`` (start time, used for liveness) stays readable."""
    import sys
    if not sys.platform.startswith("linux"):
        return
    try:
        import ctypes
        PR_SET_DUMPABLE = 4
        ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
    except Exception:  # best effort: the token is still never exported
        pass
