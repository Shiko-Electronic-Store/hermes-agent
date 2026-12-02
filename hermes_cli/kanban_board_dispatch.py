"""The kanban dispatcher, run inside the board server (boundary mode).

A claim yields a run that can approve a review, so in boundary mode only the board server claims. This
module is its dispatcher: every ``interval`` seconds it runs the kernel's ``dispatch_once`` on each board
with :func:`spawn_worker_client` as the spawn function, which

* mints the run's token (``issue_run_token``) right after the kernel's claim, before anything starts;
* starts the worker client as this board account, handing it the token on an inherited pipe
  (``HERMES_KANBAN_RUN_TOKEN_FD`` names the fd; the token is never in argv or env).

The worker client runs as the board account, so nothing it loads or touches may be the agent's:

* ``python -P -m`` from a board-owned directory: neither the task workspace (agent-written) nor any cwd
  goes on ``sys.path``;
* its ``HERMES_HOME``, ``TMPDIR`` and scratch directory are a board-owned directory, so no home-derived
  housekeeping (scratch prune, logs, chmod) follows an agent's symlinks. The assignee's home is passed
  only as data (``HERMES_KANBAN_OWNER_HOME``) for finding its gateway;
* no agent profile scope, secrets or config are bound.

Settings come from the board server's own root-owned config (``dispatch:``, the ``kanban.*`` dispatcher
keys), never from an agent's home. The machine-wide ``.dispatcher.lock`` (mode 0600, so an agent cannot
open it) is held while the server dispatches, retried every tick until held. An operator pauses dispatch
with ``hermes pause`` in the server's home or by creating ``ESTOP`` in the kanban root.

The server reaps only the worker clients it spawned (never ``waitpid(-1)``, which would steal the exit
status of a request handler's own ``git`` subprocess).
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
OWNER_HOME_ENV = "HERMES_KANBAN_OWNER_HOME"
FIRST_TICK_DELAY_S = 5.0
# Host plumbing a worker client may inherit from the board server (nothing that names an identity).
_PLUMBING_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "PYTHONPATH", "PYTHONHOME",
                 "HERMES_KANBAN_HOME", "HERMES_KANBAN_BUSY_TIMEOUT_MS")

_CHILDREN: dict[int, subprocess.Popen] = {}
_CHILDREN_LOCK = threading.Lock()


def _infrastructure_error(message: str) -> Exception:
    """An exception the kernel's spawn path books as infrastructure (no retry budget spent)."""
    from hermes_cli.kanban_worker_preflight import ProfileConfigUnavailable
    return ProfileConfigUnavailable(message)


def client_home() -> Path:
    """The worker clients' own home: board-owned, 0700, inside the (board-only) kanban root."""
    from hermes_cli import kanban_db as kb
    home = kb.kanban_home() / "kanban" / ".worker-client-home"
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    for node in (home, home / "tmp"):
        os.chmod(node, 0o700)
    return home


def worker_client_env(task, board: Optional[str], db_path: Path, token_fd: int) -> dict[str, str]:
    """The worker client's whole environment: host plumbing, a board-owned home and the claim it submits.
    The assignee's home is only named, never used as this process's home."""
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    env = {k: os.environ[k] for k in _PLUMBING_ENV if os.environ.get(k)}
    env.setdefault("PATH", os.defpath)
    profile = normalize_profile_name(task.assignee)
    try:
        owner_home = str(resolve_profile_env(profile))
    except FileNotFoundError:
        raise _infrastructure_error(f"profile {profile!r} has no home on this host") from None
    home = client_home()
    env.update({
        "HERMES_HOME": str(home),
        "TMPDIR": str(home / "tmp"),
        "HERMES_SCRATCH_DIR": str(home / "tmp"),
        "PYTHONSAFEPATH": "1",
        OWNER_HOME_ENV: owner_home,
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
    """The board server's spawn function for ``dispatch_once`` (``conn`` is bound by the loop).
    ``workspace`` is the agent's and is deliberately not this process's cwd."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_board_server import issue_run_token
    from hermes_cli.kanban_db_dispatch import _restart_safe_worker_argv
    from hermes_cli.kanban_worker_log import open_task_worker_log
    from tools.process_registry import systemd_user_bus_env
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
        env = systemd_user_bus_env(worker_client_env(task, board, db_path, read_end))
        # Out of the server's cgroup where systemd allows it, so a server restart does not kill attempts.
        cmd = _restart_safe_worker_argv(task, [sys.executable, "-P", "-m", "hermes_cli.kanban_worker_client"])
        log_f = open_task_worker_log(task, board)
        proc = subprocess.Popen(
            cmd, cwd=str(client_home()), stdin=subprocess.DEVNULL, stdout=log_f, stderr=subprocess.STDOUT,
            env=env, pass_fds=(read_end,), close_fds=True,
            start_new_session=True,  # detached-spawn: ok — the worker client outlives one dispatch tick
        )
    finally:
        os.close(read_end)
        if log_f is not None:
            log_f.close()  # the child holds its own copy
    with _CHILDREN_LOCK:
        _CHILDREN[proc.pid] = proc
    return proc.pid


def reap_own_worker_clients() -> list[int]:
    """Reap the worker clients this server spawned and record their exits (the kernel's exit
    classification reads them); never ``waitpid(-1)``. Installed as the kernel's reaper in the server."""
    from hermes_cli import kanban_db_dispatch as kbd
    reaped = []
    with _CHILDREN_LOCK:
        children = list(_CHILDREN.items())
    for pid, proc in children:
        returncode = proc.poll()
        if returncode is None:
            continue
        kbd._record_worker_exit(pid, kbd._wait_status_from_returncode(returncode))
        with _CHILDREN_LOCK:
            _CHILDREN.pop(pid, None)
        reaped.append(pid)
    return reaped


def _paused() -> bool:
    from hermes_cli import kanban_db as kb
    from gateway.kanban_watchers_common import _kanban_dispatch_allowed
    if not _kanban_dispatch_allowed():
        return True
    return (kb.kanban_home() / "ESTOP").exists()


def _base_dispatcher():
    from gateway.kanban_watchers_dispatcher import _KanbanDispatcher
    return _KanbanDispatcher


class BoardDispatcher(_base_dispatcher()):  # type: ignore[misc]
    """The gateway dispatcher's per-board work (corrupt-board quarantine, readiness probe), with the
    board server's spawn function, run on a thread beside the server's socket loop."""

    def __init__(self, settings: dict[str, Any]):
        from hermes_cli import kanban_db as kb
        from gateway.kanban_watchers_dispatcher import _resolve_dispatcher_settings
        super().__init__(kb, _resolve_dispatcher_settings(dict(settings or {}), kb))
        self.stop = threading.Event()
        self._lock_handle = None
        self.thread: Optional[threading.Thread] = None

    # --- the machine-wide lock --------------------------------------------------------------------

    def acquire(self) -> bool:
        """Hold the machine-wide dispatcher lock (created 0600: an agent cannot even open it)."""
        if self._lock_handle is not None:
            return True
        from hermes_cli import kanban_db as kb
        from gateway.kanban_watchers_common import _acquire_singleton_lock
        lock = kb.kanban_home() / "kanban" / ".dispatcher.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(lock, os.O_CREAT | os.O_WRONLY, 0o600))
        if lock.stat().st_uid == os.getuid():  # windows-footgun: ok — boundary mode is POSIX only
            os.chmod(lock, 0o600)
        handle, state = _acquire_singleton_lock(lock)
        if state == "contended":
            return False
        self._lock_handle = handle
        return True

    def release(self) -> None:
        from gateway.kanban_watchers_common import _release_singleton_lock
        _release_singleton_lock(self._lock_handle)
        self._lock_handle = None

    # --- ticks ----------------------------------------------------------------------------------------

    def tick_once_for_board(self, slug: str):
        from dataclasses import asdict
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc
        from hermes_cli import kanban_db_dispatch as kbd
        fingerprint = self.board_db_fingerprint(slug)
        if not self._quarantine_lifted(slug, fingerprint):
            return None
        kwargs = {k: v for k, v in asdict(self.settings).items() if k != "interval"}
        conn = None
        try:
            with kb.scoped_current_board(slug):
                conn = kbc.connect(board=slug)
                return kbd.dispatch_once(conn, board=slug, spawn_fn=_bound_spawn(conn), **kwargs)
        except Exception as exc:
            if self.is_corrupt_board_db_error(exc):
                import time
                self.disabled_corrupt_boards[slug] = (fingerprint, time.monotonic())
                logger.error("kanban board server: board %s database %s is not a valid SQLite database; "
                             "dispatch paused for it until the file changes or the quarantine expires",
                             slug, fingerprint[0])
                return None
            logger.exception("kanban board server: dispatch tick failed on board %s", slug)
            return None
        finally:
            if conn is not None:
                conn.close()

    tick_board = tick_once_for_board

    def tick(self) -> Optional[list]:
        """One dispatcher tick: None when not dispatching (lock not held, or paused)."""
        reaped = reap_own_worker_clients()
        if reaped:
            logger.info("kanban board server: reaped %d worker client(s), pids=%s", len(reaped), reaped)
        if not self.acquire():
            logger.warning("kanban board server: another dispatcher holds .dispatcher.lock; retrying next tick")
            return None
        if _paused():
            return None
        return self.tick_once()

    def run(self) -> None:
        from gateway.kanban_watchers import _HEALTH_WINDOW
        from gateway.kanban_watchers_dispatcher import _log_spawn_results
        from hermes_cli import kanban_db_dispatch as kbd
        import time
        delay, bad_ticks, last_warn = FIRST_TICK_DELAY_S, 0, 0.0
        while True:
            try:
                if self.stop.wait(delay):
                    return
                delay = self.settings.interval
                results = self.tick()
                if results is None:
                    bad_ticks = 0
                    continue
                spawned = _log_spawn_results(results)
                bad_ticks = bad_ticks + 1 if self.ready_nonempty() and not spawned else 0
                if bad_ticks >= _HEALTH_WINDOW and time.time() - last_warn >= 300:
                    held = kbd.describe_suppression(res for _slug, res in results)
                    logger.warning("kanban board server: ready queue non-empty for %d ticks but 0 workers "
                                   "spawned.%s", bad_ticks, f" Last tick held back: {held}." if held else "")
                    last_warn = time.time()
            except Exception:
                logger.exception("kanban board server: dispatcher loop error")
                delay = max(1.0, float(self.settings.interval)) if _finite(self.settings.interval) else 60.0

    def start(self) -> None:
        from hermes_cli import kanban_db_dispatch as kbd
        # The kernel's tick reaps through this name; in the board server only its own children are reaped.
        kbd.reap_worker_zombies = reap_own_worker_clients
        if not self.acquire():  # held from the start when free; otherwise every tick retries
            logger.warning("kanban board server: another dispatcher holds .dispatcher.lock; retrying each tick")
        self.thread = threading.Thread(target=self.run, name="kanban-board-dispatcher", daemon=True)
        self.thread.start()

    def shutdown(self, timeout: float = 10.0) -> None:
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout)
        self.release()


def _finite(value: Any) -> bool:
    import math
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _bound_spawn(conn):
    """``spawn_worker_client`` with this tick's connection (``dispatch_once`` passes task, workspace and
    board; it looks for a ``board`` parameter by name)."""
    def spawn(task, workspace, board=None):
        return spawn_worker_client(conn, task, workspace, board=board)
    return spawn


# Settings the board server accepts under ``dispatch:`` (the kanban.* dispatcher keys) and their types.
DISPATCH_SETTING_TYPES: dict[str, tuple] = {
    "dispatch_interval_seconds": (int, float),
    "max_spawn": (int,),
    "max_in_progress": (int,),
    "failure_limit": (int,),
    "dispatch_stale_timeout_seconds": (int,),
    "default_assignee": (str,),
    "reconcile_orphans": (bool,),
    "max_in_progress_per_profile": (int,),
}


def validate_dispatch_settings(settings: dict) -> list[str]:
    """Problems with ``dispatch:`` settings (empty when they are usable)."""
    problems = []
    for key, value in settings.items():
        types = DISPATCH_SETTING_TYPES.get(key)
        if types is None:
            problems.append(f"unknown dispatch setting {key!r}")
            continue
        if value is None:
            continue
        if (isinstance(value, bool) and bool not in types) or not isinstance(value, types):
            problems.append(f"dispatch.{key} must be {' or '.join(t.__name__ for t in types)}")
        elif key == "dispatch_interval_seconds" and (not _finite(value) or value < 1):
            problems.append("dispatch.dispatch_interval_seconds must be a finite number of at least 1")
        elif isinstance(value, int) and not isinstance(value, bool) and key != "dispatch_stale_timeout_seconds" \
                and value < 1:
            problems.append(f"dispatch.{key} must be at least 1")
        elif key == "dispatch_stale_timeout_seconds" and value < 0:
            problems.append("dispatch.dispatch_stale_timeout_seconds must not be negative")
    return problems

