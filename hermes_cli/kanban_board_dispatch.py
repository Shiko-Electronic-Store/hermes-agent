"""The kanban dispatcher, run inside the board server (boundary mode).

A claim yields a run that can approve a review, so in boundary mode only the board server claims. This
module is its dispatcher: every ``interval`` seconds it runs the kernel's ``dispatch_once`` on each board
with :func:`spawn_worker_client` as the spawn function, which

* mints the run's token (``issue_run_token``) right after the kernel's claim, before anything starts;
* starts the worker client (``-m hermes_cli.kanban_worker_client``) as this board account, handing it the
  token on an inherited pipe (``HERMES_KANBAN_RUN_TOKEN_FD`` names the fd; the token is never in argv or
  env), with plumbing env only: no agent profile scope, secrets or config are bound here.

Settings come from the board server's own root-owned config (``dispatch:``, the same keys as
``kanban.*``: ``dispatch_interval_seconds``, ``max_spawn``, ``max_in_progress``, ``failure_limit``,
``dispatch_stale_timeout_seconds``, ``default_assignee``, ``reconcile_orphans``,
``max_in_progress_per_profile``), never from an agent's home. The machine-wide ``.dispatcher.lock`` is held
for the server's life so no gateway dispatcher runs beside it.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

TOKEN_FD_ENV = "HERMES_KANBAN_RUN_TOKEN_FD"
# Host plumbing a worker client may inherit from the board server (nothing that names an identity).
_PLUMBING_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "PYTHONPATH", "PYTHONHOME",
                 "HERMES_KANBAN_HOME", "HERMES_KANBAN_BUSY_TIMEOUT_MS")


def _infrastructure_error(message: str) -> Exception:
    """An exception the kernel's spawn path books as infrastructure (no retry budget spent)."""
    from hermes_cli.kanban_worker_preflight import ProfileConfigUnavailable
    return ProfileConfigUnavailable(message)


def worker_client_env(task, board: Optional[str], db_path: Path, token_fd: int) -> dict[str, str]:
    """The worker client's whole environment: host plumbing plus the claim it submits. The assignee's
    home is only named (the client finds its owner there); nothing of the agent profile is bound."""
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    env = {k: os.environ[k] for k in _PLUMBING_ENV if os.environ.get(k)}
    env.setdefault("PATH", os.defpath)
    profile = normalize_profile_name(task.assignee)
    try:
        env["HERMES_HOME"] = str(resolve_profile_env(profile))
    except FileNotFoundError:
        raise _infrastructure_error(f"profile {profile!r} has no home on this host") from None
    env.update({
        "HERMES_PROFILE": profile,
        "HERMES_KANBAN_TASK": task.id,
        "HERMES_KANBAN_RUN_ID": str(task.current_run_id),
        "HERMES_KANBAN_CLAIM_LOCK": str(task.claim_lock or ""),
        "HERMES_KANBAN_BOARD": board or "default",
        "HERMES_KANBAN_DB": str(db_path),
        "HERMES_SESSION_SOURCE": "kanban",
        TOKEN_FD_ENV: str(token_fd),
    })
    from cron.scheduler_worker_env import pin_hermes_tree_on_pythonpath
    from hermes_cli._startup_fast import project_root_str
    return pin_hermes_tree_on_pythonpath(env, Path(project_root_str()))


def spawn_worker_client(conn, task, workspace: str, *, board: Optional[str] = None) -> int:
    """The board server's spawn function for ``dispatch_once`` (``conn`` is bound by the loop)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_board_server import issue_run_token
    from hermes_cli.kanban_worker_log import open_task_worker_log
    if not task.assignee:
        raise ValueError(f"task {task.id} has no assignee")
    if task.current_run_id is None:
        raise _infrastructure_error(f"task {task.id} was claimed without a run")
    try:
        token = issue_run_token(conn, task.id, int(task.current_run_id))
    except Exception as exc:
        raise _infrastructure_error(f"could not mint the run token for {task.id}: {exc}") from exc
    db_path = kb.kanban_db_path(board=board).resolve()
    read_end, write_end = os.pipe()
    try:
        os.write(write_end, token.encode("ascii"))  # 64 bytes: never blocks on a fresh pipe
    finally:
        os.close(write_end)
    log_f = None
    try:
        env = worker_client_env(task, board, db_path, read_end)
        log_f = open_task_worker_log(task, board)
        proc = subprocess.Popen(
            [sys.executable, "-m", "hermes_cli.kanban_worker_client"],
            cwd=workspace if os.path.isdir(workspace) else None,
            stdin=subprocess.DEVNULL, stdout=log_f, stderr=subprocess.STDOUT, env=env,
            pass_fds=(read_end,), close_fds=True,
            start_new_session=True,  # detached-spawn: ok — the worker client outlives one dispatch tick
        )
    finally:
        os.close(read_end)
        if log_f is not None:
            log_f.close()  # the child holds its own copy
    return proc.pid


class BoardDispatcher:
    """The dispatch loop: one thread beside the board server's socket loop."""

    def __init__(self, settings: dict[str, Any]):
        from hermes_cli import kanban_db as kb
        from gateway.kanban_watchers_dispatcher import _resolve_dispatcher_settings
        self.settings = _resolve_dispatcher_settings(dict(settings or {}), kb)
        self.stop = threading.Event()
        self._lock_handle = None
        self.thread: Optional[threading.Thread] = None

    def acquire(self) -> bool:
        """Hold the machine-wide dispatcher lock; False when another dispatcher holds it."""
        from hermes_cli import kanban_db as kb
        from gateway.kanban_watchers_common import _acquire_singleton_lock
        handle, state = _acquire_singleton_lock(kb.kanban_home() / "kanban" / ".dispatcher.lock")
        if state == "contended":
            logger.error("kanban board server: another dispatcher holds .dispatcher.lock; not dispatching")
            return False
        self._lock_handle = handle
        return True

    def release(self) -> None:
        from gateway.kanban_watchers_common import _release_singleton_lock
        _release_singleton_lock(self._lock_handle)
        self._lock_handle = None

    def tick_board(self, slug: str):
        from dataclasses import asdict
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc
        from hermes_cli import kanban_db_dispatch as kbd
        kwargs = {k: v for k, v in asdict(self.settings).items() if k != "interval"}
        with kb.scoped_current_board(slug):
            conn = kbc.connect(board=slug)
            try:
                return kbd.dispatch_once(conn, board=slug, spawn_fn=_bound_spawn(conn), **kwargs)
            finally:
                conn.close()

    def tick(self) -> list:
        from hermes_cli import kanban_db as kb
        from gateway.kanban_watchers_common import _board_slugs, _kanban_dispatch_allowed
        from hermes_cli import kanban_db_dispatch as kbd
        kbd.reap_worker_zombies()
        if not _kanban_dispatch_allowed():
            return []
        results = []
        for slug in _board_slugs(kb):
            try:
                results.append((slug, self.tick_board(slug)))
            except Exception:
                logger.exception("kanban board server: dispatch tick failed on board %s", slug)
                results.append((slug, None))
        return results

    def run(self) -> None:
        while not self.stop.wait(self.settings.interval):
            try:
                self.tick()
            except Exception:
                logger.exception("kanban board server: dispatch tick failed")

    def start(self) -> bool:
        if not self.acquire():
            return False
        self.thread = threading.Thread(target=self.run, name="kanban-board-dispatcher", daemon=True)
        self.thread.start()
        return True

    def shutdown(self, timeout: float = 10.0) -> None:
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout)
        self.release()


def _bound_spawn(conn):
    """``spawn_worker_client`` with this tick's connection (``dispatch_once`` passes task, workspace and
    board; it looks for a ``board`` parameter by name)."""
    def spawn(task, workspace, board=None):
        return spawn_worker_client(conn, task, workspace, board=board)
    return spawn
