#!/usr/bin/env python3
"""Verify the Kanban account boundary on a host, or its socket policy in isolation.

Run live acceptance as the non-root agent first, then as the operator. Simulation
proves protocol/policy behavior, not separation between real OS accounts. Refusal
probes are expected to have no side effects; use disposable cards on a suspect
host. An explicit task ID is never intentionally changed or cleaned up.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import math
import os
import secrets
import shutil
import socket
import socketserver
import sqlite3
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterator

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str
    detail: str


@dataclass
class AcceptanceReport:
    mode: str
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def failures(self) -> int:
        return sum(check.status == "fail" for check in self.checks)

    def record(self, name: str, ok: bool, detail: str) -> bool:
        self.checks.append(CheckResult(name, "pass" if ok else "fail", detail))
        return ok

    def skip(self, name: str, detail: str) -> None:
        self.checks.append(CheckResult(name, "skip", detail))

    def check(self, name: str, action: Callable[[], object]) -> bool:
        try:
            detail = action()
        except Exception as exc:  # Unexpected failures are visible and fail closed.
            return self.record(name, False, f"{type(exc).__name__}: {exc}")
        return self.record(name, True, str(detail or "verified"))


@dataclass(frozen=True)
class ProbeTarget:
    client: object
    board: str
    db_path: Path
    timeout: float


@dataclass(frozen=True)
class AuditTarget:
    task_id: str
    actor: str
    prefix: str
    after_event_id: int | None = None


@dataclass
class Probe:
    marker: str = ""
    task_id: str | None = None


@dataclass(frozen=True)
class SimulationSetup:
    root: Path
    conn: sqlite3.Connection
    agent_uid: int
    stranger_uid: int


def posix_supported() -> bool:
    return (
        os.name == "posix"
        and hasattr(os, "getuid")
        and hasattr(socketserver, "UnixStreamServer")
        and hasattr(socket, "AF_UNIX")
        and (hasattr(socket, "SO_PEERCRED") or hasattr(socket.socket, "getpeereid"))
    )


def _timeout(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or not 0 < value <= 86400 * 365:
        raise argparse.ArgumentTypeError(
            "timeout must be finite, positive and at most one year"
        )
    return value


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("agent", "operator", "simulate"))
    parser.add_argument("--simulate", action="store_true")
    parser.add_argument("--socket", type=Path)
    parser.add_argument("--board-account")
    parser.add_argument("--board")
    parser.add_argument("--task-id")
    parser.add_argument("--review-task-id")
    parser.add_argument("--db-path", type=Path)
    parser.add_argument("--timeout", type=_timeout, default=15.0)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.simulate and args.mode not in (None, "simulate"):
        parser.error("--simulate conflicts with --mode agent/operator")
    args.mode = "simulate" if args.simulate else args.mode
    if args.mode is None:
        parser.error("pass --mode or --simulate")
    if (args.socket is None) != (args.board_account is None):
        parser.error("--socket and --board-account must be supplied together")
    if args.mode == "simulate" and (
        args.socket
        or args.task_id
        or args.review_task_id
        or args.db_path
        or args.board is not None
    ):
        parser.error(
            "simulate uses only its isolated default board; omit live target flags"
        )
    if args.mode == "operator" and (
        args.task_id is not None or args.review_task_id is not None
    ):
        parser.error(
            "operator creates its own probe; omit --task-id and --review-task-id"
        )
    return args


def _readonly(path: Path, timeout: float) -> sqlite3.Connection:
    return sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout
    )


def _read_ok(path: Path, timeout: float) -> str:
    with contextlib.closing(_readonly(path, timeout)) as conn:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            raise AssertionError("board DB is not in WAL mode")
    if not all(Path(str(path) + suffix).is_file() for suffix in ("-wal", "-shm")):
        raise AssertionError("persisted WAL/SHM missing; check the board server keeper")
    return "read-only schema access and persisted WAL/SHM verified"


def _write_probe_refused(path: Path, timeout: float, mode: str) -> str:
    # WAL can defer read-only enforcement until a write; always roll it back.
    if not path.is_file():
        raise AssertionError("DB must exist before testing write permissions")
    conn = None
    try:
        conn = sqlite3.connect(
            path.resolve().as_uri() + f"?mode={mode}",
            uri=True,
            timeout=timeout,
            isolation_level=None,
        )
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE __kanban_acceptance_write_probe__ (x INTEGER)")
    except (sqlite3.OperationalError, PermissionError) as exc:
        if isinstance(exc, sqlite3.OperationalError):
            code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if code not in (
                sqlite3.SQLITE_READONLY,
                sqlite3.SQLITE_CANTOPEN,
                sqlite3.SQLITE_PERM,
            ):
                raise AssertionError(f"not proof of permission denial: {exc}") from exc
        return f"write refused ({type(exc).__name__})"
    finally:
        if conn is not None:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            finally:
                conn.close()
    raise AssertionError(
        "direct SQLite write succeeded; rolled back without persisting schema/data changes"
    )


def _write_refused(path: Path, timeout: float) -> str:
    return _write_probe_refused(path, timeout, "rw")


def _readonly_write_refused(path: Path, timeout: float) -> str:
    return _write_probe_refused(path, timeout, "ro")


def _identity(client, principal: str, uid: int) -> str:
    actual = client.call("whoami")
    if (
        not isinstance(actual, dict)
        or actual.get("principal") != principal
        or actual.get("uid") != uid
    ):
        raise AssertionError(f"expected {principal}:{uid}, got {actual!r}")
    return f"{principal}:{uid}"


def _refusal(action: Callable[[], object], allowed: tuple[str, ...]) -> str:
    from hermes_cli.kanban_board_client import BoardCallError, BoardPolicyError

    try:
        action()
    except BoardCallError as exc:
        policy = isinstance(exc, BoardPolicyError)
        if exc.remote_type in allowed and (policy or exc.remote_type == "BadRequest"):
            return f"refused ({exc.remote_type})"
        raise AssertionError(
            f"unexpected refusal class/type: {type(exc).__name__}/{exc.remote_type}"
        ) from exc
    raise AssertionError("request was accepted; boundary is not enforced")


def _task_snapshot(target, task_id):
    with contextlib.closing(_readonly(target.db_path, target.timeout)) as conn:
        conn.execute("BEGIN")  # All three reads must describe the same DB state.
        return (
            conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchall(),
            conn.execute(
                "SELECT * FROM task_runs WHERE task_id = ? ORDER BY id", (task_id,)
            ).fetchall(),
            conn.execute(
                "SELECT * FROM task_events WHERE task_id = ? ORDER BY id", (task_id,)
            ).fetchall(),
        )


def _unchanged_refusal(target, task_id, action, allowed):
    before = _task_snapshot(target, task_id)
    detail = _refusal(action, allowed)
    if _task_snapshot(target, task_id) != before:
        raise AssertionError(f"refused request committed mutations to task {task_id}")
    return f"{detail}; task, runs and events unchanged"


def _agent_refusals(report, target, task_id, review_task_id=None):
    probes = (
        ("force_refused", "complete_task", ("PolicyRefused",), {"force": True}),
        (
            "forged_run_id_refused",
            "complete_task",
            ("PolicyRefused",),
            {"expected_run_id": 1},
        ),
        (
            "forged_run_token_refused",
            "complete_task",
            ("RunTokenError",),
            {"run_token": "0" * 64},
        ),
        (
            "claim_review_task_refused",
            "claim_review_task",
            ("BadRequest", "PolicyRefused"),
            {},
        ),
        ("claim_task_refused", "claim_task", ("BadRequest", "PolicyRefused"), {}),
        (
            "operator_only_verb_refused",
            "set_model_override",
            ("PolicyRefused",),
            {"model": "probe"},
        ),
    )
    for name, verb, allowed, kwargs in probes:

        def action(v=verb, k=kwargs):
            return target.client.call(v, task_id, board=target.board, **k)

        report.check(
            name,
            lambda a=action, types=allowed: _unchanged_refusal(
                target, task_id, a, types
            ),
        )
    if review_task_id:

        def complete():
            return target.client.call(
                "complete_task", review_task_id, board=target.board
            )

        def archive():
            return target.client.call(
                "archive_task", review_task_id, board=target.board
            )

        report.check(
            "review_runless_complete_refused",
            lambda: _unchanged_refusal(
                target, review_task_id, complete, ("RunTokenError",)
            ),
        )
        report.check(
            "review_archive_refused",
            lambda: _unchanged_refusal(
                target, review_task_id, archive, ("PolicyRefused",)
            ),
        )


def _create_probe(target: ProbeTarget, mode: str, probe: Probe | None = None) -> Probe:
    probe = probe if probe is not None else Probe()
    marker = f"kanban-acceptance-{mode}-{secrets.token_hex(12)}"
    probe.marker = marker  # Retained even if the reply is lost after commit.
    task_id = target.client.call(
        "create_task",
        title=f"[acceptance-probe:{marker}] kanban boundary {mode} check",
        idempotency_key=marker,
        initial_status="blocked",
        workspace_kind="scratch",
        project_id="",
        board=target.board,
    )
    if not isinstance(task_id, str) or not task_id:
        raise AssertionError("create_task did not return a task ID")
    probe.task_id = task_id
    return probe


def _db_matches_socket_board(
    target, task_id, marker=None, review_task_id=None, explicit_task_id=None
):
    with contextlib.closing(_readonly(target.db_path, target.timeout)) as conn:
        if marker is not None:
            row = conn.execute(
                "SELECT id, idempotency_key FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row != (task_id, marker):
                raise AssertionError(
                    f"DB does not contain socket probe {task_id}/{marker}"
                )
        for explicit_id in (task_id, explicit_task_id, review_task_id):
            if explicit_id is not None and conn.execute(
                "SELECT id FROM tasks WHERE id = ?", (explicit_id,)
            ).fetchone() != (explicit_id,):
                raise AssertionError(f"DB does not contain task {explicit_id}")
    return "socket probe/task IDs verified in the target DB"


def _cleanup(report, target, task_id: str, overrides: dict, marker: str):
    for verb in ("archive_task", "delete_archived_task"):

        def clean(v=verb):
            try:
                if not target.client.call(v, task_id, board=target.board, **overrides):
                    raise AssertionError(f"{v} returned false")
            except Exception as exc:
                raise RuntimeError(
                    f"{v}: probe {task_id}, marker {marker} needs cleanup: {exc}"
                ) from exc
            return f"{v}: probe {task_id}, marker {marker}"

        report.check(f"probe_{verb}", clean)


def _recover_probe(target, probe):
    try:
        with contextlib.closing(_readonly(target.db_path, target.timeout)) as conn:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE idempotency_key = ?", (probe.marker,)
            ).fetchall()
        if len(rows) != 1:
            raise AssertionError(f"expected one committed probe, found {len(rows)}")
        probe.task_id = rows[0][0]
    except Exception as exc:
        raise RuntimeError(
            f"probe recovery failed; marker {probe.marker} needs manual inspection: {exc}"
        ) from exc
    return f"recovered probe {probe.task_id}, marker {probe.marker}"


@contextlib.contextmanager
def _live_probe(report, target, mode, overrides):
    probe = Probe()
    try:
        _create_probe(target, mode, probe)
        yield probe
    finally:
        if probe.marker:
            if probe.task_id is None:
                report.check("probe_recovered", lambda: _recover_probe(target, probe))
            if probe.task_id is not None:
                _cleanup(report, target, probe.task_id, overrides, probe.marker)


def _live_agent(args, report, target: ProbeTarget):
    uid = os.getuid()
    non_root = uid != 0 and os.geteuid() != 0
    if not report.record(
        "agent_non_root",
        non_root,
        f"non-root uid {uid}" if non_root else "root must never be the agent uid",
    ):
        return
    if not report.check("whoami_agent", lambda: _identity(target.client, "agent", uid)):
        return  # A misclassified operator must not send potentially destructive probes.
    with _live_probe(report, target, "agent", {}) as probe:
        target_task_id = args.task_id if args.task_id is not None else probe.task_id
        if not report.check(
            "db_matches_socket_board",
            lambda: _db_matches_socket_board(
                target,
                probe.task_id,
                probe.marker,
                review_task_id=args.review_task_id,
                explicit_task_id=args.task_id,
            ),
        ):
            report.skip(
                "direct_sqlite_write_refused",
                "target DB is not bound to the socket board",
            )
            return
        report.check(
            "readonly_sqlite_read_ok", lambda: _read_ok(target.db_path, target.timeout)
        )
        report.check(
            "direct_sqlite_write_refused",
            lambda: _write_refused(target.db_path, target.timeout),
        )
        _agent_refusals(report, target, target_task_id, args.review_task_id)


def _complete(target, task_id, *, label="acceptance probe", **kwargs):
    if not target.client.call(
        "complete_task",
        task_id,
        result=label,
        board=target.board,
        **kwargs,
    ):
        raise AssertionError("complete_task returned false")
    return "complete_task returned true"


def _done(conn, task_id: str):
    row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None or row[0] != "done":
        raise AssertionError("probe did not reach done")
    return "card is done"


def _actor(conn, task_id: str, actor: str, after_event_id: int):
    if after_event_id is None:
        raise AssertionError("pre-completion event checkpoint is unavailable")
    row = conn.execute(
        "SELECT e.id, a.actor FROM task_events e "
        "LEFT JOIN board_event_actors a ON a.event_id = e.id "
        "WHERE e.task_id = ? AND e.id > ? AND e.kind = 'completed' "
        "ORDER BY e.id DESC LIMIT 1",
        (task_id, after_event_id),
    ).fetchone()
    if row is None or row[1] != actor:
        raise AssertionError(
            f"no new completed event audited as {actor} after {after_event_id}"
        )
    return f"new completed event {row[0]} audited as {actor}"


def _event_checkpoint(target, task_id):
    with contextlib.closing(_readonly(target.db_path, target.timeout)) as conn:
        return conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM task_events WHERE task_id = ?", (task_id,)
        ).fetchone()[0]


def _permission_failure(exc, db_path):
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError) and exc.errno in (errno.EACCES, errno.EPERM):
        return True
    if isinstance(exc, sqlite3.OperationalError):
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if code not in (
            sqlite3.SQLITE_READONLY,
            sqlite3.SQLITE_CANTOPEN,
            sqlite3.SQLITE_PERM,
        ):
            return False
        try:
            db_path.stat()
        except PermissionError:
            return True
        except FileNotFoundError:
            return False
        paths = [
            db_path,
            Path(str(db_path) + "-wal"),
            Path(str(db_path) + "-shm"),
        ]
        return not os.access(db_path.parent, os.R_OK | os.X_OK) or any(
            not os.access(p, os.R_OK) for p in paths if p.exists()
        )
    return False


def _readback(report, target: ProbeTarget, audit: AuditTarget):
    with contextlib.closing(_readonly(target.db_path, target.timeout)) as conn:
        # Read before report.check so optional read-back can classify permissions.
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        report.check(f"{audit.prefix}_status_done", lambda: _done(conn, audit.task_id))
        if audit.after_event_id is None:
            report.skip(
                f"{audit.prefix}_actor_audited",
                "pre-completion checkpoint unavailable due to DB permissions",
            )
        else:
            report.check(
                f"{audit.prefix}_actor_audited",
                lambda: _actor(conn, audit.task_id, audit.actor, audit.after_event_id),
            )


def _optional_readback(report, target: ProbeTarget, audit: AuditTarget):
    try:
        _readback(report, target, audit)
    except (OSError, sqlite3.Error) as exc:
        if not _permission_failure(exc, target.db_path):
            raise
        for suffix in ("status_done", "actor_audited"):
            report.skip(
                f"{audit.prefix}_{suffix}",
                "operator cannot read DB/WAL due to file permissions",
            )


def _live_operator(args, report, target):
    if not report.check(
        "whoami_operator", lambda: _identity(target.client, "operator", os.getuid())
    ):
        return
    with _live_probe(report, target, "operator", {"force": True}) as probe:
        try:
            before_event_id = _event_checkpoint(target, probe.task_id)
        except (OSError, sqlite3.Error) as exc:
            if not _permission_failure(exc, target.db_path):
                raise
            before_event_id = None
        if report.check(
            "operator_force_succeeds",
            lambda: _complete(
                target, probe.task_id, label="operator acceptance probe", force=True
            ),
        ):
            audit = AuditTarget(
                probe.task_id, f"operator:{os.getuid()}", "operator", before_event_id
            )
            _optional_readback(report, target, audit)


def _live(args, report):
    from hermes_cli import kanban_board_route as route
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_board_client import BoardClient

    if args.socket is not None:
        boundary = route.Boundary(
            str(args.socket), route._account_uid(args.board_account)
        )
    else:
        boundary = route.boundary()
        if boundary is None:
            raise ValueError(
                "no board boundary configured; pass --socket and --board-account"
            )
    client = BoardClient(
        boundary.socket_path,
        expected_server_uid=boundary.server_uid,
        timeout=args.timeout,
    )
    board = args.board or kb.get_current_board()
    path = args.db_path or kb.kanban_db_path(board=board)
    target = ProbeTarget(client, board, path, args.timeout)
    action = _live_agent if args.mode == "agent" else _live_operator
    action(args, report, target)


class _ServerStillRunning(RuntimeError):
    """Signals that an isolated home must survive a bounded shutdown failure."""


# Simulation already owns process-global environment/cache state. Track its
# threads too, so catching a shutdown error inside the home cannot erase it.
_HOME_SERVER_THREADS: dict[Path, list[threading.Thread]] = {}


class _ServerBox(list):
    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.cancelled = False
        self.shutdown_threads = []

    def _shutdown(self, srv):
        # serve() publishes before serve_forever(). shutdown() must run on a
        # different thread, or a late append would deadlock its own server loop.
        worker = threading.Thread(target=srv.shutdown, daemon=True)
        self.shutdown_threads.append(worker)
        worker.start()

    def append(self, srv):
        with self.lock:
            super().append(srv)
            if self.cancelled:
                self._shutdown(srv)

    def cancel(self):
        with self.lock:
            self.cancelled = True
            for srv in self:
                self._shutdown(srv)


@contextlib.contextmanager
def _isolated_home() -> Iterator[Path]:
    keys = (
        "HERMES_HOME",
        "HERMES_KANBAN_HOME",
        "HERMES_KANBAN_SOCKET",
        "HERMES_KANBAN_BOARD_ACCOUNT",
        "HERMES_KANBAN_TASK",
        "HERMES_KANBAN_RUN_ID",
        "HERMES_SESSION_ID",
        "HERMES_DELEGATED_CHILD_CONTEXT",
        "HERMES_KANBAN_DB",
        "HERMES_KANBAN_BOARD",
        "HERMES_KANBAN_WORKSPACES_ROOT",
        "HERMES_KANBAN_ATTACHMENTS_ROOT",
    )
    saved = {key: os.environ.get(key) for key in keys}
    route = None
    cache = None
    root = Path(tempfile.mkdtemp(prefix="kb-acc-"))
    _HOME_SERVER_THREADS[root] = []
    preserve = False
    try:
        root.chmod(0o700)
        for key in keys:
            os.environ.pop(key, None)
        for key, leaf in (("HERMES_HOME", "h"), ("HERMES_KANBAN_HOME", "k")):
            home = root / leaf
            home.mkdir(mode=0o700)
            home.chmod(0o700)
            os.environ[key] = str(home)
        from hermes_cli import kanban_board_route as route

        cache = route._PRINCIPAL_CACHE.copy()
        route._PRINCIPAL_CACHE.clear()
        yield root
    except _ServerStillRunning:
        preserve = True
        raise
    finally:
        threads = _HOME_SERVER_THREADS.pop(root)
        if any(thread.is_alive() for thread in threads):
            raise _ServerStillRunning(
                f"board server did not stop; preserved isolated env and home {root}"
            )
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if route is not None and cache is not None:
            route._PRINCIPAL_CACHE.clear()
            route._PRINCIPAL_CACHE.update(cache)
        if not preserve:
            shutil.rmtree(root)


@contextlib.contextmanager
def _running_server(root, config, timeout):
    from hermes_cli import kanban_board_server as bs

    socket_dir = root / "s"
    socket_dir.mkdir(mode=0o700)
    socket_dir.chmod(0o700)
    path = socket_dir / "b.sock"
    ready = threading.Event()
    servers, errors = _ServerBox(), []

    def run():
        try:
            bs.serve(config, path, ready=ready, server_box=servers)
        except Exception as exc:
            errors.append(exc)
            ready.set()

    thread = threading.Thread(target=run, name="kanban-acceptance", daemon=True)
    if root in _HOME_SERVER_THREADS:
        _HOME_SERVER_THREADS[root].append(thread)
    thread.start()
    try:
        if not ready.wait(timeout):
            raise TimeoutError("board server did not become ready")
        if errors:
            raise RuntimeError(f"board server startup failed: {errors[0]}") from errors[
                0
            ]
        yield path
    finally:
        # The same lock covers cancellation and a late server publication.
        servers.cancel()
        thread.join(timeout)
        if thread.is_alive():
            raise _ServerStillRunning(
                f"board server did not stop; preserved home {root}"
            )
        for worker in servers.shutdown_threads:
            worker.join(timeout)
        if errors and ready.is_set() and servers:
            raise RuntimeError(f"board server failed: {errors[0]}") from errors[0]


@contextlib.contextmanager
def _simulated_peer(uid: int):
    """Simulation only: override server credentials during synchronous socket calls.

    The client still checks the listener's real uid. Never used in live modes.
    Do not run this process-global seam concurrently with unrelated board calls.
    """
    from hermes_cli import kanban_board_server as bs

    original = bs.peer_uid
    try:
        bs.peer_uid = lambda _sock: uid
        yield
    finally:
        bs.peer_uid = original


def _review_card(conn):
    from hermes_cli import kanban_board_server as bs
    from hermes_cli import kanban_db as kb

    task_id = kb.create_task(conn, title="[acceptance-probe] review", assignee="dev")
    if kb.claim_task(conn, task_id, claimer=kb._claimer_id()) is None:
        raise AssertionError("implementation claim failed")
    run_id = conn.execute(
        "SELECT current_run_id FROM tasks WHERE id=?", (task_id,)
    ).fetchone()[0]
    if not kb.request_review(
        conn, task_id, reviewer="reviewer", expected_run_id=run_id
    ):
        raise AssertionError("request_review failed")
    if kb.claim_review_task(conn, task_id, claimer=kb._claimer_id()) is None:
        raise AssertionError("review claim failed")
    run_id = conn.execute(
        "SELECT current_run_id FROM tasks WHERE id=?", (task_id,)
    ).fetchone()[0]
    return task_id, bs.issue_run_token(conn, task_id, run_id)


def _dac_checks(report, root, target):
    if os.geteuid() == 0:
        report.skip(
            "sim_dac_readonly_read_ok",
            "uid 0 bypasses POSIX DAC; verify on host as non-root agent",
        )
        report.skip(
            "sim_dac_write_refused",
            "uid 0 bypasses POSIX DAC; verify on host as non-root agent",
        )
        return
    directory = root / "dac"
    directory.mkdir(mode=0o700)
    path = directory / "b.db"
    with contextlib.closing(_readonly(target.db_path, target.timeout)) as src:
        with contextlib.closing(sqlite3.connect(path)) as dest:
            src.backup(dest)
    with contextlib.closing(sqlite3.connect(path)) as keeper:
        keeper.execute("PRAGMA journal_mode=WAL")
        keeper.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        files = [Path(str(path) + suffix) for suffix in ("", "-wal", "-shm")]
        try:
            for item in files:
                item.chmod(0o444)
            directory.chmod(0o555)
            report.check(
                "sim_dac_readonly_read_ok", lambda: _read_ok(path, target.timeout)
            )
            report.check(
                "sim_dac_write_refused", lambda: _write_refused(path, target.timeout)
            )
        finally:
            directory.chmod(0o700)
            for item in files:
                if item.exists():
                    item.chmod(0o600)


def _stranger_refused(client):
    from hermes_cli.kanban_board_client import BoardPolicyError

    try:
        client.call("whoami")
    except BoardPolicyError as exc:
        if exc.remote_type != "PolicyRefused":
            raise AssertionError(
                f"unexpected stranger refusal: {exc.remote_type}"
            ) from exc
        return "unlisted uid refused over socket (PolicyRefused)"
    raise AssertionError("stranger was accepted")


def _simulation_calls(report, target: ProbeTarget, setup: SimulationSetup):
    probe = _create_probe(target, "agent").task_id
    review_one, token = _review_card(setup.conn)
    review_two, _ = _review_card(setup.conn)
    with _simulated_peer(setup.stranger_uid):
        report.check("sim_stranger_refused", lambda: _stranger_refused(target.client))
    report.check(
        "sim_readonly_uri_write_refused",
        lambda: _readonly_write_refused(target.db_path, target.timeout),
    )
    _dac_checks(report, setup.root, target)
    with _simulated_peer(setup.agent_uid):
        if report.check(
            "whoami_agent", lambda: _identity(target.client, "agent", setup.agent_uid)
        ):
            _agent_refusals(report, target, probe, review_one)
            before_event_id = _event_checkpoint(target, review_one)
            if report.check(
                "agent_valid_token_succeeds",
                lambda: _complete(target, review_one, run_token=token),
            ):
                _readback(
                    report,
                    target,
                    AuditTarget(
                        review_one, f"agent:{setup.agent_uid}", "agent", before_event_id
                    ),
                )
    # The seam is gone: both operator requests use real kernel peer credentials.
    if report.check(
        "whoami_operator", lambda: _identity(target.client, "operator", os.getuid())
    ):
        before_event_id = _event_checkpoint(target, review_two)
        if report.check(
            "operator_force_succeeds",
            lambda: _complete(
                target, review_two, label="operator acceptance probe", force=True
            ),
        ):
            _readback(
                report,
                target,
                AuditTarget(
                    review_two, f"operator:{os.getuid()}", "operator", before_event_id
                ),
            )


def _simulate(args, report):
    with _isolated_home() as root:
        from hermes_cli import kanban_board_server as bs
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc
        from hermes_cli.kanban_board_client import BoardClient

        server_uid = os.getuid()
        agent_uid = 29999 if server_uid != 29999 else 29998
        stranger_uid = 29997 if server_uid != 29997 else 29996
        config = bs.BoardServerConfig(
            operator_uids=frozenset({server_uid}),
            agent_uids=frozenset({agent_uid}),
            allow_root=server_uid == 0,
        )
        kb.init_db()
        db_path = kb.kanban_db_path(board="default")
        with _running_server(root, config, args.timeout) as path:
            client = BoardClient(
                path, expected_server_uid=server_uid, timeout=args.timeout
            )
            with contextlib.closing(kbc.connect(board="default")) as conn:
                _simulation_calls(
                    report,
                    ProbeTarget(client, "default", db_path, args.timeout),
                    SimulationSetup(root, conn, agent_uid, stranger_uid),
                )


def _output(report: AcceptanceReport, structured: bool):
    if structured:
        print(
            json.dumps(
                {**asdict(report), "failures": report.failures}, ensure_ascii=True
            )
        )
    else:
        for check in report.checks:
            print(f"{check.status.upper()}: {check.name}: {check.detail}")
        print(f"{report.mode}: {report.failures} failure(s)")


def main(argv: list[str] | None = None) -> int:
    args = _arguments(
        argv
    )  # Validate flags before importing POSIX/Hermes dependencies.
    if not posix_supported():
        print(
            "kanban acceptance needs POSIX Unix sockets with peer credentials",
            file=sys.stderr,
        )
        return 2
    report = AcceptanceReport(args.mode)
    try:
        action = _simulate if args.mode == "simulate" else _live
        action(args, report)
    except (
        Exception
    ) as exc:  # Report setup, transport and cleanup failures, never a false pass.
        report.record("acceptance_runtime", False, f"{type(exc).__name__}: {exc}")
    _output(report, args.json)
    return 1 if report.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
