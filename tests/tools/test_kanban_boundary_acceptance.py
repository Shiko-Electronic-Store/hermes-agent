"""Socket integration tests plus focused fail-closed acceptance regressions."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import shutil
import socketserver
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from tools.verify import kanban_boundary_acceptance as acceptance

POSIX = acceptance.posix_supported()
requires_posix = pytest.mark.skipif(
    not POSIX, reason="POSIX sockets and peer credentials required"
)
requires_nonroot = pytest.mark.skipif(
    not POSIX or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="live agent DAC checks require a non-root runner",
)

REFUSALS = {
    "force_refused",
    "forged_run_id_refused",
    "forged_run_token_refused",
    "claim_review_task_refused",
    "claim_task_refused",
    "operator_only_verb_refused",
}
REVIEW_REFUSALS = {"review_runless_complete_refused", "review_archive_refused"}
SIM_CHECKS = (
    REFUSALS
    | REVIEW_REFUSALS
    | {
        "sim_stranger_refused",
        "whoami_agent",
        "sim_readonly_uri_write_refused",
        "sim_dac_readonly_read_ok",
        "sim_dac_write_refused",
        "agent_valid_token_succeeds",
        "agent_status_done",
        "agent_actor_audited",
        "whoami_operator",
        "operator_force_succeeds",
        "operator_status_done",
        "operator_actor_audited",
    }
)


def _checks(capsys, code=0):
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    checks = {item["name"]: item for item in data["checks"]}
    assert len(checks) == len(data["checks"]), "check names must be unique"
    if code == 0:
        assert data["failures"] == 0
        assert all(item["status"] != "fail" for item in checks.values()), data
    else:
        assert data["failures"] > 0, data
    return checks


def _passing(checks, names):
    assert names <= checks.keys()
    for name in names:
        assert checks[name]["status"] == "pass", checks[name]


def test_import_without_posix_apis(monkeypatch):
    monkeypatch.delattr(os, "getuid", raising=False)
    monkeypatch.delattr(socketserver, "UnixStreamServer", raising=False)
    name = "_acceptance_import_probe"
    spec = importlib.util.spec_from_file_location(name, acceptance.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    assert module.AcceptanceReport("simulate").failures == 0
    assert not module.posix_supported()


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--mode", "agent", "--simulate"],
        ["--mode", "agent", "--socket", "/tmp/no.sock"],
        ["--mode", "agent", "--board-account", "1234"],
        ["--simulate", "--board", "default"],
        ["--simulate", "--board", "other"],
        ["--mode", "operator", "--task-id", "card"],
        ["--mode", "operator", "--review-task-id", "review"],
        *[
            ["--simulate", "--timeout", value]
            for value in ("0", "-1", "nan", "inf", "abc", "31536001")
        ],
    ],
)
def test_cli_validation(argv, capsys):
    with pytest.raises(SystemExit) as caught:
        acceptance.main(argv)
    assert caught.value.code == 2
    assert "error:" in capsys.readouterr().err


def test_nonposix_runtime_is_clear(monkeypatch, capsys):
    monkeypatch.setattr(acceptance, "posix_supported", lambda: False)
    assert acceptance.main(["--simulate"]) == 2
    assert "POSIX" in capsys.readouterr().err


def test_script_and_module_entrypoints():
    root = Path(acceptance.__file__).resolve().parents[2]
    for target in (
        [str(Path(acceptance.__file__).resolve())],
        ["-m", "tools.verify.kanban_boundary_acceptance"],
    ):
        result = subprocess.run(
            [sys.executable, *target, "--help"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "--board-account" in result.stdout


@requires_posix
@pytest.mark.parametrize("flags", [["--simulate"], ["--mode", "simulate"]])
def test_simulate_end_to_end(flags, capsys, monkeypatch):
    from hermes_cli import kanban_board_route as route
    from hermes_cli import kanban_board_server as bs

    for key in bs.REFUSED_ENV_PINS:
        monkeypatch.setenv(key, "acceptance-must-scrub-this")
    monkeypatch.setenv("HERMES_HOME", "/not-the-test-home")
    monkeypatch.setenv("HERMES_KANBAN_HOME", "/not-the-test-board")
    original_env = dict(os.environ)
    sentinel = ("sentinel", 123, 456)
    monkeypatch.setitem(
        route._PRINCIPAL_CACHE, sentinel, {"principal": "agent", "uid": 456}
    )
    original_cache = route._PRINCIPAL_CACHE.copy()
    original_peer = bs.peer_uid
    assert acceptance.main([*flags, "--json"]) == 0
    checks = _checks(capsys)
    assert SIM_CHECKS <= checks.keys()
    dac = {"sim_dac_readonly_read_ok", "sim_dac_write_refused"}
    _passing(checks, SIM_CHECKS - dac)
    for name in dac:
        if os.geteuid() == 0:
            assert checks[name]["status"] == "skip"
            assert "uid 0" in checks[name]["detail"]
            assert "non-root" in checks[name]["detail"]
        else:
            assert checks[name]["status"] == "pass"
    assert dict(os.environ) == original_env
    assert route._PRINCIPAL_CACHE == original_cache
    assert bs.peer_uid is original_peer


@requires_posix
def test_simulation_restores_state_after_failure(monkeypatch, capsys):
    from hermes_cli import kanban_board_route as route
    from hermes_cli import kanban_board_server as bs

    original_env, original_cache = dict(os.environ), route._PRINCIPAL_CACHE.copy()
    original_peer = bs.peer_uid

    real_connect = sqlite3.connect
    failures = []

    def fail_read(database, *args, **kwargs):
        if threading.current_thread() is threading.main_thread() and "?mode=ro" in str(
            database
        ):
            failures.append(str(database))
            raise sqlite3.DatabaseError("injected SQLite read failure")
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", fail_read)
    assert acceptance.main(["--simulate", "--json"]) == 1
    checks = _checks(capsys, 1)
    assert failures, "SQLite failure injection was not reached"
    assert (
        "injected SQLite read failure"
        in checks["sim_readonly_uri_write_refused"]["detail"]
    )
    assert dict(os.environ) == original_env
    assert route._PRINCIPAL_CACHE == original_cache
    assert bs.peer_uid is original_peer


@pytest.fixture
def live_server():
    if not POSIX:
        pytest.skip("POSIX sockets and peer credentials required")
    from hermes_cli import kanban_board_server as bs
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    uid = os.getuid()
    agent_uid = 29999 if uid != 29999 else 29998
    config = bs.BoardServerConfig(
        operator_uids=frozenset({uid}),
        agent_uids=frozenset({agent_uid}),
        allow_root=uid == 0,
    )
    with acceptance._isolated_home() as root:
        kb.init_db()
        with acceptance._running_server(root, config, 5.0) as socket_path:
            # Start the keeper through a real client request, so WAL survives.
            from hermes_cli.kanban_board_client import BoardClient

            client = BoardClient(socket_path, expected_server_uid=uid, timeout=5.0)
            client.call("recompute_ready", board="default")
            with contextlib.closing(kbc.connect(board="default")) as conn:
                yield SimpleNamespace(
                    root=root,
                    socket=socket_path,
                    db=kb.kanban_db_path(board="default"),
                    conn=conn,
                    client=client,
                    agent_uid=agent_uid,
                    server_uid=uid,
                )


def _target(server):
    return acceptance.ProbeTarget(server.client, "default", server.db, 5.0)


def _live_args(server, mode="agent", *extra):
    return [
        "--mode",
        mode,
        "--socket",
        str(server.socket),
        "--board-account",
        str(server.server_uid),
        "--db-path",
        str(server.db),
        "--timeout",
        "5",
        "--json",
        *extra,
    ]


def _agent_identity(monkeypatch, server):
    from hermes_cli import kanban_board_server as bs

    # Only acceptance sees the synthetic process uid; do not change server uid or
    # the client's independent verification of the listener's kernel credentials.
    proxy = SimpleNamespace(
        **{
            **vars(os),
            "getuid": lambda: server.agent_uid,
            "geteuid": lambda: server.agent_uid,
        }
    )
    monkeypatch.setattr(acceptance, "os", proxy)
    monkeypatch.setattr(bs, "peer_uid", lambda _sock: server.agent_uid)


@contextlib.contextmanager
def _readonly_db(server):
    # Only dedicated DAC/stale-snapshot tests use a copy. Live policy probes
    # must read the actual server DB to detect mutations made before a refusal.
    directory = server.root / "agent-read-view"
    directory.mkdir(mode=0o700)
    path = directory / "b.db"
    with contextlib.closing(sqlite3.connect(path)) as keeper:
        server.conn.backup(keeper)
        keeper.execute("PRAGMA journal_mode=WAL")
        keeper.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        files = [Path(str(path) + suffix) for suffix in ("", "-wal", "-shm")]
        try:
            for item in files:
                item.chmod(0o444)
            directory.chmod(0o555)
            yield path
        finally:
            directory.chmod(0o700)
            for item in files:
                if item.exists():
                    item.chmod(0o600)


@requires_posix
def test_live_agent_refusals_and_probe_cleanup(live_server, monkeypatch, capsys):
    server = live_server
    _agent_identity(monkeypatch, server)
    monkeypatch.setattr(
        acceptance, "_write_refused", lambda *_: "simulated EACCES (single uid)"
    )
    assert acceptance.main(_live_args(server)) == 0
    checks = _checks(capsys)
    _passing(
        checks,
        REFUSALS
        | {
            "whoami_agent",
            "db_matches_socket_board",
            "direct_sqlite_write_refused",
            "readonly_sqlite_read_ok",
            "probe_archive_task",
            "probe_delete_archived_task",
        },
    )
    assert server.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


@requires_posix
def test_live_agent_preserves_explicit_task(live_server, monkeypatch, capsys):
    server = live_server
    task_id = acceptance._create_probe(_target(server), "agent").task_id
    before = tuple(
        server.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    )
    events_before = server.conn.execute(
        "SELECT * FROM task_events WHERE task_id = ? ORDER BY id", (task_id,)
    ).fetchall()
    _agent_identity(monkeypatch, server)
    monkeypatch.setattr(
        acceptance, "_write_refused", lambda *_: "simulated EACCES (single uid)"
    )
    assert acceptance.main(_live_args(server, "agent", "--task-id", task_id)) == 0
    checks = _checks(capsys)
    _passing(checks, REFUSALS | {"db_matches_socket_board"})
    _passing(checks, {"probe_archive_task", "probe_delete_archived_task"})
    assert (
        tuple(
            server.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        )
        == before
    )
    assert (
        server.conn.execute(
            "SELECT * FROM task_events WHERE task_id = ? ORDER BY id", (task_id,)
        ).fetchall()
        == events_before
    )
    assert server.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1


@requires_posix
def test_live_agent_review_refusals(live_server, monkeypatch, capsys):
    server = live_server
    task_id, _ = acceptance._review_card(server.conn)
    before = tuple(
        server.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    )
    _agent_identity(monkeypatch, server)
    monkeypatch.setattr(
        acceptance, "_write_refused", lambda *_: "simulated EACCES (single uid)"
    )
    assert (
        acceptance.main(_live_args(server, "agent", "--review-task-id", task_id)) == 0
    )
    _passing(_checks(capsys), REVIEW_REFUSALS | {"db_matches_socket_board"})
    assert (
        tuple(
            server.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        )
        == before
    )
    assert server.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1


@requires_posix
def test_live_agent_fails_before_mutation_if_misclassified(
    live_server, monkeypatch, capsys
):
    server = live_server
    # Leave real SO_PEERCRED intact: the server correctly sees its operator.
    proxy = SimpleNamespace(
        **{
            **vars(os),
            "getuid": lambda: server.agent_uid,
            "geteuid": lambda: server.agent_uid,
        }
    )
    monkeypatch.setattr(acceptance, "os", proxy)
    assert acceptance.main(_live_args(server)) == 1
    checks = _checks(capsys, 1)
    assert checks["whoami_agent"]["status"] == "fail"
    assert not (REFUSALS & checks.keys())
    assert server.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


@requires_posix
def test_live_operator_audit_and_cleanup(live_server, capsys):
    server = live_server
    assert acceptance.main(_live_args(server, "operator")) == 0
    checks = _checks(capsys)
    _passing(
        checks,
        {
            "whoami_operator",
            "operator_force_succeeds",
            "operator_status_done",
            "operator_actor_audited",
            "probe_archive_task",
            "probe_delete_archived_task",
        },
    )
    assert server.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


@requires_nonroot
def test_live_writable_agent_db_fails_without_schema_or_transaction_leak(
    live_server, monkeypatch, capsys
):
    server = live_server
    task_id = acceptance._create_probe(_target(server), "agent").task_id
    schema = server.conn.execute(
        "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
    ).fetchall()
    before = tuple(
        server.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    )
    _agent_identity(monkeypatch, server)
    assert acceptance.main(_live_args(server, "agent", "--task-id", task_id)) == 1
    checks = _checks(capsys, 1)
    assert checks["direct_sqlite_write_refused"]["status"] == "fail"
    _passing(checks, REFUSALS)
    assert (
        server.conn.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
        ).fetchall()
        == schema
    )
    assert (
        tuple(
            server.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        )
        == before
    )
    with contextlib.closing(sqlite3.connect(server.db, timeout=0.1)) as conn:
        conn.execute("BEGIN IMMEDIATE")  # A leaked transaction would keep this locked.
        conn.rollback()


@pytest.mark.parametrize("uid,euid", [(0, 1000), (1000, 0), (0, 0)])
def test_root_agent_refused_before_connecting(monkeypatch, uid, euid):
    proxy = SimpleNamespace(
        **{**vars(os), "getuid": lambda: uid, "geteuid": lambda: euid}
    )
    monkeypatch.setattr(acceptance, "os", proxy)
    args = acceptance._arguments(["--mode", "agent"])
    report = acceptance.AcceptanceReport("agent")
    acceptance._live_agent(args, report, None)
    assert report.failures == 1
    assert report.checks[0].name == "agent_non_root"
    assert "root" in report.checks[0].detail


def test_operator_permission_denied_readback_is_explicit_skip(monkeypatch):
    def denied(*_args, **_kwargs):
        raise PermissionError("DB is not readable by this operator")

    monkeypatch.setattr(sqlite3, "connect", denied)
    report = acceptance.AcceptanceReport("operator")
    target = acceptance.ProbeTarget(None, "default", Path("board.db"), 1)
    audit = acceptance.AuditTarget("probe", "operator:123", "operator")
    acceptance._optional_readback(report, target, audit)
    assert {check.name for check in report.checks} == {
        "operator_status_done",
        "operator_actor_audited",
    }
    assert all(
        check.status == "skip" and "permissions" in check.detail
        for check in report.checks
    )


def test_operator_corrupt_db_is_not_a_permission_skip(monkeypatch):
    def corrupt(*_args, **_kwargs):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(sqlite3, "connect", corrupt)
    report = acceptance.AcceptanceReport("operator")
    with pytest.raises(sqlite3.DatabaseError):
        acceptance._optional_readback(
            report,
            acceptance.ProbeTarget(None, "default", Path("board.db"), 1),
            acceptance.AuditTarget("probe", "operator:123", "operator"),
        )
    assert report.checks == []


def test_direct_write_success_rolls_back_and_does_not_change_schema(tmp_path):
    path = tmp_path / "probe.db"
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE probe (value TEXT)")
        conn.commit()
    with pytest.raises(AssertionError, match="direct SQLite write succeeded"):
        acceptance._write_refused(path, 0.1)
    with contextlib.closing(sqlite3.connect(path, timeout=0.1)) as conn:
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == [("probe",)]
        assert (
            conn.execute(
                "SELECT name FROM sqlite_master WHERE name = ?",
                ("__kanban_acceptance_write_probe__",),
            ).fetchone()
            is None
        )
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()


def test_readonly_uri_rejects_write_probe(tmp_path):
    path = tmp_path / "probe.db"
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE probe (value TEXT)")
        conn.commit()
    assert "write refused" in acceptance._readonly_write_refused(path, 0.1)
    with contextlib.closing(sqlite3.connect(path, timeout=0.1)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()


def test_cli_board_defaults_to_current_board():
    assert acceptance._arguments(["--mode", "agent"]).board is None
    assert acceptance._arguments(["--mode", "operator"]).board is None


@requires_posix
@pytest.mark.parametrize("explicit", [False, True])
def test_live_agent_rejects_unrelated_snapshot(
    live_server, monkeypatch, capsys, explicit
):
    server = live_server
    with _readonly_db(server) as snapshot:
        # The snapshot predates creation and cannot represent the socket board.
        task_id = (
            acceptance._create_probe(_target(server), "agent").task_id
            if explicit
            else None
        )
        _agent_identity(monkeypatch, server)
        flags = ["--task-id", task_id] if explicit else []
        assert (
            acceptance.main(
                _live_args(server, "agent", "--db-path", str(snapshot), *flags)
            )
            == 1
        )
    checks = _checks(capsys, 1)
    assert checks["db_matches_socket_board"]["status"] == "fail"
    assert checks["direct_sqlite_write_refused"]["status"] == "skip"
    assert not (REFUSALS & checks.keys())
    assert server.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == int(
        explicit
    )


@requires_posix
def test_live_agent_rejects_snapshot_containing_explicit_task(
    live_server, monkeypatch, capsys
):
    server = live_server
    task_id = acceptance._create_probe(_target(server), "agent").task_id
    before = acceptance._task_snapshot(_target(server), task_id)
    # This snapshot contains the explicit task, but cannot contain a fresh probe.
    with _readonly_db(server) as snapshot:
        _agent_identity(monkeypatch, server)
        assert (
            acceptance.main(
                _live_args(
                    server, "agent", "--task-id", task_id, "--db-path", str(snapshot)
                )
            )
            == 1
        )
    checks = _checks(capsys, 1)
    assert checks["db_matches_socket_board"]["status"] == "fail"
    assert checks["direct_sqlite_write_refused"]["status"] == "skip"
    assert not (REFUSALS & checks.keys())
    _passing(checks, {"probe_archive_task", "probe_delete_archived_task"})
    assert acceptance._task_snapshot(_target(server), task_id) == before
    assert server.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1


@requires_nonroot
def test_real_dac_refuses_writes_with_wal_keeper(live_server):
    with _readonly_db(live_server) as path:
        assert "verified" in acceptance._read_ok(path, 1)
        assert "write refused" in acceptance._write_refused(path, 1)


@requires_posix
@pytest.mark.parametrize("review", [False, True])
def test_refusal_after_committed_mutation_fails(live_server, monkeypatch, review):
    from hermes_cli import kanban_board_server as bs

    server = live_server
    if review:
        task_id, _ = acceptance._review_card(server.conn)
    else:
        task_id = acceptance._create_probe(_target(server), "agent").task_id
    original = bs.BoardServer.handle

    def faulty(self, uid, request, **kwargs):
        if request.get("verb") == ("archive_task" if review else "complete_task"):
            with contextlib.closing(sqlite3.connect(server.db)) as conn:
                conn.execute(
                    "UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,)
                )
                conn.commit()
            return bs._error("PolicyRefused", "injected refusal after commit")
        return original(self, uid, request, **kwargs)

    monkeypatch.setattr(bs.BoardServer, "handle", faulty)
    _agent_identity(monkeypatch, server)
    report = acceptance.AcceptanceReport("agent")
    acceptance._agent_refusals(
        report, _target(server), task_id, task_id if review else None
    )
    name = "review_archive_refused" if review else "force_refused"
    check = next(item for item in report.checks if item.name == name)
    assert check.status == "fail"
    assert "committed mutations" in check.detail


@requires_posix
@pytest.mark.parametrize("mode", ["agent", "operator"])
def test_lost_creation_reply_recovers_and_cleans_probe(
    live_server, monkeypatch, capsys, mode
):
    from hermes_cli.kanban_board_client import BoardClient, BoardUnavailable

    server = live_server
    original = BoardClient.call
    markers = []

    def lose_reply(self, verb, *args, **kwargs):
        result = original(self, verb, *args, **kwargs)
        if verb == "create_task":
            markers.append(kwargs["idempotency_key"])
            assert kwargs["title"].startswith(f"[acceptance-probe:{markers[-1]}]")
            raise BoardUnavailable("creation reply lost after commit")
        return result

    monkeypatch.setattr(BoardClient, "call", lose_reply)
    if mode == "agent":
        _agent_identity(monkeypatch, server)
    assert acceptance.main(_live_args(server, mode)) == 1
    checks = _checks(capsys, 1)
    _passing(
        checks, {"probe_recovered", "probe_archive_task", "probe_delete_archived_task"}
    )
    assert len(markers) == 1, "creation must never be retried"
    assert markers[0] in checks["probe_recovered"]["detail"]
    assert "creation reply lost after commit" in checks["acceptance_runtime"]["detail"]
    assert server.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


@requires_posix
@pytest.mark.parametrize("failure", ["internal", "unavailable", "wrong_policy"])
def test_stranger_transport_and_other_errors_fail(live_server, monkeypatch, failure):
    from hermes_cli.kanban_board_client import (
        BoardCallError,
        BoardPolicyError,
        BoardUnavailable,
    )

    errors = {
        "internal": BoardCallError("InternalError", "handler crashed"),
        "unavailable": BoardUnavailable("socket unavailable"),
        "wrong_policy": BoardPolicyError("RunTokenError", "wrong refusal"),
    }

    def fail(*_args, **_kwargs):
        raise errors[failure]

    monkeypatch.setattr(live_server.client, "call", fail)
    report = acceptance.AcceptanceReport("simulate")
    assert not report.check(
        "stranger", lambda: acceptance._stranger_refused(live_server.client)
    )
    assert report.failures == 1


@pytest.fixture
def audit_db(tmp_path):
    path = tmp_path / "audit.db"
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, idempotency_key TEXT);"
            "CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, result TEXT);"
            "CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT);"
            "CREATE TABLE board_event_actors (event_id INTEGER PRIMARY KEY, actor TEXT);"
            "INSERT INTO tasks VALUES ('probe', 'done', 'socket-marker');"
            "INSERT INTO task_events VALUES (1, 'probe', 'completed');"
            "INSERT INTO board_event_actors VALUES (1, 'operator:123');"
        )
        yield path, conn


@pytest.mark.parametrize("snapshot", [False, True])
def test_explicit_task_requires_fresh_probe_without_posix(
    audit_db, tmp_path, monkeypatch, capsys, snapshot
):
    path, conn = audit_db
    conn.commit()
    # The explicit task exists before the protected snapshot is taken.
    before = acceptance._task_snapshot(
        acceptance.ProbeTarget(None, "default", path, 1), "probe"
    )
    db_path = path
    if snapshot:
        db_path = tmp_path / "snapshot.db"
        with contextlib.closing(sqlite3.connect(db_path)) as dest:
            conn.backup(dest)
    calls = []

    def call(verb, *args, **kwargs):
        calls.append((verb, args))
        if verb == "whoami":
            return {"principal": "agent", "uid": 123}
        if verb == "create_task":
            conn.execute(
                "INSERT INTO tasks VALUES ('fresh', 'blocked', ?)",
                (kwargs["idempotency_key"],),
            )
            conn.commit()
            return "fresh"
        assert args == ("fresh",), "cleanup must never target the explicit task"
        if verb == "archive_task":
            conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", args)
        elif verb == "delete_archived_task":
            conn.execute("DELETE FROM tasks WHERE id = ? AND status = 'archived'", args)
        else:
            pytest.fail(f"unexpected verb: {verb}")
        conn.commit()
        return True

    target = acceptance.ProbeTarget(SimpleNamespace(call=call), "default", db_path, 1)
    refusals = []
    monkeypatch.setattr(acceptance, "posix_supported", lambda: True)
    monkeypatch.setattr(
        acceptance, "os", SimpleNamespace(getuid=lambda: 123, geteuid=lambda: 123)
    )
    monkeypatch.setattr(
        acceptance,
        "_live",
        lambda args, report: acceptance._live_agent(args, report, target),
    )
    monkeypatch.setattr(acceptance, "_read_ok", lambda *_: "verified separately")
    monkeypatch.setattr(acceptance, "_write_refused", lambda *_: "verified separately")
    monkeypatch.setattr(
        acceptance,
        "_agent_refusals",
        lambda _r, _t, task, review: refusals.append((task, review)),
    )
    code = int(snapshot)
    assert (
        acceptance.main(
            [
                "--mode",
                "agent",
                "--task-id",
                "probe",
                "--db-path",
                str(db_path),
                "--json",
            ]
        )
        == code
    )
    checks = _checks(capsys, code)
    assert checks["db_matches_socket_board"]["status"] == (
        "fail" if snapshot else "pass"
    )
    assert refusals == ([] if snapshot else [("probe", None)])
    _passing(checks, {"probe_archive_task", "probe_delete_archived_task"})
    assert [verb for verb, _args in calls].count("create_task") == 1
    assert (
        acceptance._task_snapshot(
            acceptance.ProbeTarget(None, "default", path, 1), "probe"
        )
        == before
    )
    assert conn.execute("SELECT id FROM tasks").fetchall() == [("probe",)]


@pytest.mark.parametrize("new_event", [None, "comment"])
def test_actor_rejects_old_completion_even_when_task_done(audit_db, new_event):
    _path, conn = audit_db
    if new_event:
        conn.execute("INSERT INTO task_events VALUES (2, 'probe', ?)", (new_event,))
        conn.execute("INSERT INTO board_event_actors VALUES (2, 'operator:123')")
    assert acceptance._done(conn, "probe") == "card is done"
    with pytest.raises(AssertionError, match="no new completed event"):
        acceptance._actor(conn, "probe", "operator:123", 1)


def test_actor_checks_new_completion_kind_and_actor(audit_db):
    _path, conn = audit_db
    conn.executescript(
        "INSERT INTO task_events VALUES (2, 'probe', 'completed');"
        "INSERT INTO board_event_actors VALUES (2, 'operator:123');"
        "INSERT INTO task_events VALUES (3, 'probe', 'comment');"
        "INSERT INTO board_event_actors VALUES (3, 'agent:456');"
    )
    assert "event 2" in acceptance._actor(conn, "probe", "operator:123", 1)
    with pytest.raises(AssertionError, match="no new completed event"):
        acceptance._actor(conn, "probe", "agent:456", 1)


def test_binding_requires_exact_marker_and_review_task(audit_db):
    path, _conn = audit_db
    target = acceptance.ProbeTarget(None, "default", path, 1)
    assert "verified" in acceptance._db_matches_socket_board(
        target, "probe", "socket-marker"
    )
    with pytest.raises(AssertionError, match="socket probe"):
        acceptance._db_matches_socket_board(target, "probe", "stale-marker")
    with pytest.raises(AssertionError, match="missing-review"):
        acceptance._db_matches_socket_board(
            target, "probe", review_task_id="missing-review"
        )


@pytest.mark.parametrize("table", ["tasks", "task_runs", "task_events"])
def test_snapshot_detects_changes_in_each_table(audit_db, table):
    path, conn = audit_db
    target = acceptance.ProbeTarget(None, "default", path, 1)
    before = acceptance._task_snapshot(target, "probe")
    statements = {
        "tasks": "UPDATE tasks SET status = 'blocked' WHERE id = 'probe'",
        "task_runs": "INSERT INTO task_runs VALUES (1, 'probe', 'changed')",
        "task_events": "INSERT INTO task_events VALUES (2, 'probe', 'comment')",
    }
    conn.execute(statements[table])
    conn.commit()
    assert acceptance._task_snapshot(target, "probe") != before


def test_unrecoverable_probe_reports_exact_marker(audit_db):
    path, _conn = audit_db
    report = acceptance.AcceptanceReport("operator")
    target = acceptance.ProbeTarget(None, "default", path, 1)
    probe = acceptance.Probe("lost-marker")
    assert not report.check(
        "probe_recovered", lambda: acceptance._recover_probe(target, probe)
    )
    assert "lost-marker" in report.checks[0].detail
    assert "manual inspection" in report.checks[0].detail


def test_cleanup_failure_reports_exact_marker():
    def fail(*_args, **_kwargs):
        raise ConnectionError("socket lost during cleanup")

    target = acceptance.ProbeTarget(
        SimpleNamespace(call=fail), "default", Path("unused"), 1
    )
    report = acceptance.AcceptanceReport("agent")
    acceptance._cleanup(report, target, "probe", {}, "cleanup-marker")
    assert report.failures == 2
    assert all("cleanup-marker" in item.detail for item in report.checks)


def test_server_box_shuts_down_late_publication():
    stopped = threading.Event()
    servers = acceptance._ServerBox()
    servers.cancel()
    servers.append(SimpleNamespace(shutdown=stopped.set))
    assert stopped.wait(1)
    for worker in servers.shutdown_threads:
        worker.join(1)
        assert not worker.is_alive()


@pytest.fixture
def lifecycle_backend(monkeypatch):
    """Isolate thread/home lifecycle tests from POSIX and the Hermes kernel."""
    package = ModuleType("hermes_cli")
    backend = ModuleType("hermes_cli.kanban_board_server")
    route = ModuleType("hermes_cli.kanban_board_route")
    route._PRINCIPAL_CACHE = {}
    package.kanban_board_server = backend
    package.kanban_board_route = route
    for module in (package, backend, route):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    return backend


def test_delayed_publication_stops_before_isolated_cleanup(
    lifecycle_backend, monkeypatch
):
    publish, stopped, shutdown_requested = (threading.Event() for _ in range(3))
    original_cancel = acceptance._ServerBox.cancel

    def serve(_config, path, *, ready, server_box):
        assert publish.wait(2)
        server_box.append(SimpleNamespace(shutdown=shutdown_requested.set))
        ready.set()
        assert shutdown_requested.wait(2)
        assert path.parent.is_dir(), "home must outlive the server"
        stopped.set()

    def cancel(box):
        original_cancel(box)
        publish.set()

    lifecycle_backend.serve = serve
    monkeypatch.setattr(acceptance._ServerBox, "cancel", cancel)
    with acceptance._isolated_home() as root:
        with pytest.raises(TimeoutError, match="did not become ready"):
            with acceptance._running_server(root, None, 0.2):
                pytest.fail("startup must time out")
        assert stopped.is_set()
        assert root.is_dir()
    assert not root.exists()


@pytest.mark.parametrize("caught_inside_home", [False, True])
def test_isolated_cleanup_preserves_running_thread(
    lifecycle_backend, monkeypatch, caught_inside_home
):
    route = sys.modules["hermes_cli.kanban_board_route"]
    monkeypatch.setenv("HERMES_HOME", "caller-home")
    monkeypatch.setenv("HERMES_KANBAN_HOME", "caller-kanban-home")
    # Register every environment change so pytest restores it after the join.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(route, "_PRINCIPAL_CACHE", {"caller": "principal"})
    release, exited = threading.Event(), threading.Event()
    threads = []

    def serve(*_args, **_kwargs):
        threads.append(threading.current_thread())
        try:
            release.wait(5)
        finally:
            exited.set()

    lifecycle_backend.serve = serve
    root = None
    try:
        with pytest.raises(
            acceptance._ServerStillRunning, match="preserved isolated env and home"
        ) as caught:
            with acceptance._isolated_home() as root:
                route._PRINCIPAL_CACHE["isolated"] = str(root)
                context = (
                    pytest.raises(RuntimeError, match="preserved home")
                    if caught_inside_home
                    else contextlib.nullcontext()
                )
                with context:
                    with acceptance._running_server(root, None, 0.05):
                        pytest.fail("hung startup must fail")
        assert str(root) in str(caught.value)
        assert root.is_dir()
        assert any(thread.is_alive() for thread in threads)
        assert os.environ["HERMES_HOME"] == str(root / "h")
        assert os.environ["HERMES_KANBAN_HOME"] == str(root / "k")
        assert route._PRINCIPAL_CACHE == {"isolated": str(root)}
    finally:
        release.set()
        assert exited.wait(2)
        for thread in threads:
            thread.join(2)
            assert not thread.is_alive()
        if root is not None:
            shutil.rmtree(root)


def test_lost_reply_recovers_sqlite_probe_and_reports_failure(
    audit_db, monkeypatch, capsys
):
    path, conn = audit_db
    conn.execute("DELETE FROM tasks")
    conn.commit()
    created = []

    def call(verb, *args, **kwargs):
        if verb == "create_task":
            marker = kwargs["idempotency_key"]
            assert kwargs["title"].startswith(f"[acceptance-probe:{marker}]")
            assert not created, "never retry creation after a lost reply"
            created.append(marker)
            conn.execute(
                "INSERT INTO tasks VALUES ('lost-probe', 'blocked', ?)", (marker,)
            )
            conn.commit()
            raise ConnectionError("creation reply lost after commit")
        assert args == ("lost-probe",)
        if verb == "archive_task":
            conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", args)
        elif verb == "delete_archived_task":
            conn.execute("DELETE FROM tasks WHERE id = ? AND status = 'archived'", args)
        else:
            pytest.fail(f"unexpected cleanup verb: {verb}")
        conn.commit()
        return True

    target = acceptance.ProbeTarget(SimpleNamespace(call=call), "default", path, 1)

    def live(_args, report):
        with acceptance._live_probe(report, target, "agent", {}):
            pytest.fail("lost creation reply must propagate")

    monkeypatch.setattr(acceptance, "posix_supported", lambda: True)
    monkeypatch.setattr(acceptance, "_live", live)
    assert acceptance.main(["--mode", "agent", "--json"]) == 1
    checks = _checks(capsys, 1)
    _passing(
        checks, {"probe_recovered", "probe_archive_task", "probe_delete_archived_task"}
    )
    assert created[0] in checks["probe_recovered"]["detail"]
    assert "creation reply lost after commit" in checks["acceptance_runtime"]["detail"]
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


@requires_posix
def test_delayed_startup_is_cancelled_before_home_cleanup(monkeypatch):
    from hermes_cli import kanban_board_server as bs

    publish = threading.Event()
    stopped = threading.Event()
    original_serve = bs.serve
    original_cancel = acceptance._ServerBox.cancel
    uid = os.getuid()
    config = bs.BoardServerConfig(
        operator_uids=frozenset({uid}), agent_uids=frozenset(), allow_root=uid == 0
    )

    def delayed(*args, **kwargs):
        assert publish.wait(5)
        try:
            original_serve(*args, **kwargs)
        finally:
            stopped.set()

    def cancel(box):
        original_cancel(box)
        publish.set()  # Publication is deterministically after startup cancellation.

    monkeypatch.setattr(bs, "serve", delayed)
    monkeypatch.setattr(acceptance._ServerBox, "cancel", cancel)
    with acceptance._isolated_home() as root:
        with pytest.raises(TimeoutError, match="did not become ready"):
            with acceptance._running_server(root, config, 1):
                pytest.fail("delayed startup must time out")
        assert stopped.is_set()
        assert root.is_dir()
    assert not root.exists()


@requires_posix
@pytest.mark.parametrize("caught_inside_home", [False, True])
def test_hung_server_preserves_home(monkeypatch, caught_inside_home):
    from hermes_cli import kanban_board_server as bs

    release, exited = threading.Event(), threading.Event()

    def hung(*_args, **_kwargs):
        try:
            release.wait(5)
        finally:
            exited.set()

    from hermes_cli import kanban_board_route as route

    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(route, "_PRINCIPAL_CACHE", route._PRINCIPAL_CACHE.copy())
    monkeypatch.setattr(bs, "serve", hung)
    root = None
    try:
        with pytest.raises(
            acceptance._ServerStillRunning, match="preserved isolated env and home"
        ) as caught:
            with acceptance._isolated_home() as root:
                context = (
                    pytest.raises(RuntimeError, match="preserved home")
                    if caught_inside_home
                    else contextlib.nullcontext()
                )
                with context:
                    with acceptance._running_server(root, None, 0.05):
                        pytest.fail("hung startup must fail")
        assert str(root) in str(caught.value)
        assert root.is_dir()
        assert (root / "h").is_dir()
    finally:
        release.set()
        assert exited.wait(2)
        if root is not None:
            shutil.rmtree(root)
