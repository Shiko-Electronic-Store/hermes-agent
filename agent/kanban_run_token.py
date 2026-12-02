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


_MAX_REMEMBERED = 1024


def remember(board: str, task_id: str, run_id: int, token: Optional[str]) -> None:
    """Keep ``token`` for this attempt. A card's earlier runs are dropped (a token only proves its own
    run), and the oldest entries go past ``_MAX_REMEMBERED`` so a long-lived owner holds few secrets."""
    if not isinstance(token, str) or not token:
        return
    _not_dumpable()
    key = (str(board), str(task_id), int(run_id))
    with _LOCK:
        for old in [k for k in _BY_ATTEMPT if k[:2] == key[:2] and k != key]:
            del _BY_ATTEMPT[old]
        _BY_ATTEMPT.pop(key, None)
        _BY_ATTEMPT[key] = str(token)
        while len(_BY_ATTEMPT) > _MAX_REMEMBERED:
            del _BY_ATTEMPT[next(iter(_BY_ATTEMPT))]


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
        _OWN = None
        if token:
            _not_dumpable()
        _OWN = (str(task_id), int(run_id), str(token)) if token else None


def for_task(task_id: Optional[str]) -> Optional[str]:
    """The token of this worker's own run when ``task_id`` is its card; None otherwise."""
    with _LOCK:
        own = _OWN
    if own is None or not task_id or own[0] != str(task_id):
        return None
    return own[2]


def protect_process_if_boundary() -> None:
    """Called first thing in a managed worker: with a board server configured, make this process
    undumpable before any frame (and so any token) arrives, not only once the token is bound.

    The owner also marks token-bearing launches, since the bootstrap may name a different home.
    Otherwise inspect config.yaml as well as environment pins before decoding the bootstrap.
    Keep this check independent of runtime config imports: worker policy has not bound yet.
    An unreadable or malformed config requires memory protection, not a failed bootstrap."""
    import os
    from pathlib import Path

    pinned = any(os.environ.get(name, "").strip() for name in (
        "HERMES_KANBAN_SOCKET", "HERMES_KANBAN_BOARD_ACCOUNT", "HERMES_KANBAN_BOUNDARY"))
    if pinned:
        _not_dumpable()
        return
    try:
        cfg_path = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")) / "config.yaml"
        try:
            text = cfg_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        import hermes_yaml

        cfg = hermes_yaml.safe_load(text)
        if not isinstance(cfg, dict):
            raise ValueError("config must be a mapping")
        for key in ("kanban", "board_server"):
            cfg = cfg.get(key, {})
            if not isinstance(cfg, dict):
                raise ValueError("kanban board server config must be a mapping")
        socket = str(cfg.get("socket") or "").strip()
        account = cfg.get("account")
        configured = bool(socket or (account is not None and str(account).strip()))
    except Exception:
        # Even ignore_user_config troubleshooting workers must protect any possible token.
        configured = True
    if configured:
        _not_dumpable()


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
        PR_GET_DUMPABLE = 3
        libc = ctypes.CDLL(None, use_errno=True)
        if (libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0
                or libc.prctl(PR_GET_DUMPABLE, 0, 0, 0, 0) != 0):
            raise RuntimeError
    except Exception:
        raise RuntimeError("Cannot protect kanban run token memory") from None
