"""Acceptance probes use the real socket handler and DB, never a fake client."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import socketserver
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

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
    proxy = SimpleNamespace(**{**vars(os), "getuid": lambda: server.agent_uid})
    monkeypatch.setattr(acceptance, "os", proxy)
    monkeypatch.setattr(bs, "peer_uid", lambda _sock: server.agent_uid)


@contextlib.contextmanager
def _readonly_db(server):
    # The server and test share an OS uid. A peer-uid seam cannot simulate DAC
    # on the server's own writable DB, so point only the direct-file probes at
    # an isolated snapshot. The socket calls still write the real server DB.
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


@requires_nonroot
def test_live_agent_refusals_and_probe_cleanup(live_server, monkeypatch, capsys):
    server = live_server
    _agent_identity(monkeypatch, server)
    with _readonly_db(server) as path:
        assert acceptance.main(_live_args(server, "agent", "--db-path", str(path))) == 0
    checks = _checks(capsys)
    _passing(
        checks,
        REFUSALS
        | {
            "whoami_agent",
            "direct_sqlite_write_refused",
            "readonly_sqlite_read_ok",
            "probe_archive_task",
            "probe_delete_archived_task",
        },
    )
    assert server.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


@requires_nonroot
def test_live_agent_preserves_explicit_task(live_server, monkeypatch, capsys):
    server = live_server
    task_id = acceptance._create_probe(_target(server), "agent")
    before = tuple(
        server.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    )
    event_count = server.conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]
    _agent_identity(monkeypatch, server)
    with _readonly_db(server) as path:
        assert (
            acceptance.main(
                _live_args(
                    server, "agent", "--task-id", task_id, "--db-path", str(path)
                )
            )
            == 0
        )
    checks = _checks(capsys)
    _passing(checks, REFUSALS)
    assert not any(name.startswith("probe_") for name in checks)
    assert (
        tuple(
            server.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        )
        == before
    )
    assert (
        server.conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]
        == event_count
    )


@requires_nonroot
def test_live_agent_review_refusals(live_server, monkeypatch, capsys):
    server = live_server
    task_id, _ = acceptance._review_card(server.conn)
    before = tuple(
        server.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    )
    _agent_identity(monkeypatch, server)
    with _readonly_db(server) as path:
        assert (
            acceptance.main(
                _live_args(
                    server, "agent", "--review-task-id", task_id, "--db-path", str(path)
                )
            )
            == 0
        )
    _passing(_checks(capsys), REVIEW_REFUSALS)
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
    proxy = SimpleNamespace(**{**vars(os), "getuid": lambda: server.agent_uid})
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
    task_id = acceptance._create_probe(_target(server), "agent")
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


@requires_posix
def test_root_agent_refused_before_connecting(monkeypatch):
    monkeypatch.setattr(os, "getuid", lambda: 0)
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
