"""The kanban board account's door into the agent account's gateway (boundary mode): the board peer can
mint only a kanban-dispatch ticket for itself, never reach the private verbs, and a connection redeemed
with that ticket can call kanban.run and prompt.receipt and nothing else. The board's client trusts only
the owner uids the board server handed it and authenticates the listener before sending anything.
"""
from __future__ import annotations

import asyncio
import errno
import json
import multiprocessing
import os
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_board_gateway as door

pytestmark = pytest.mark.skipif(os.name != "posix", reason="boundary mode is POSIX only")

BOARD_UID = 43001


def _control_server(tmp_path):
    from gateway.control_socket import GatewayControlServer
    from gateway.runtime_bootstrap import TicketStore
    home = tmp_path / "agent-home"
    home.mkdir(mode=0o700)
    server = GatewayControlServer(home)
    server.ticket_store = TicketStore("instance-1", frozenset({str(home)}))
    server.private_handlers["webapp-status"] = lambda params, subject: {"secret": "owner only"}
    return server, home


def _request(server, verb, peer, **params):
    raw = json.dumps({"protocol": 1, "id": 1, "verb": verb, "params": params}).encode()
    return json.loads(server.handle_request_line(raw, peer))


# --- gateway: control socket -------------------------------------------------------------------------

def test_a_board_peer_never_reaches_the_gateways_private_verbs(tmp_path):
    server, _home = _control_server(tmp_path)
    board = f"kanban-board:{BOARD_UID}"

    answer = _request(server, "webapp-status", board)

    assert answer["ok"] is False and "secret" not in json.dumps(answer)
    assert _request(server, "webapp-status", f"uid:{os.getuid()}")["ok"] is True


@pytest.mark.parametrize("params, needle", [
    ({"purpose": "kanban-dispatch"}, "kanban-dispatch"),  # without refusing the restart wait
    ({"purpose": "interactive"}, "kanban-dispatch"),
    ({"purpose": "worker-adoption"}, "kanban-dispatch"),
    ({"purpose": "kanban-dispatch", "subject": "auth:v1:[\"local\",\"x\",\"owner\"]"}, "kanban-dispatch"),
    ({"purpose": "kanban-dispatch", "scope": "host"}, "kanban-dispatch"),
])
def test_a_board_peer_may_only_mint_a_dispatch_ticket_for_itself(tmp_path, params, needle):
    server, home = _control_server(tmp_path)
    answer = _request(server, "session-ticket", f"kanban-board:{BOARD_UID}",
                      profile_id=str(home), instance_id="instance-1", **params)
    assert answer["ok"] is False and needle in answer["error"]


def test_the_dispatch_ticket_carries_the_board_peer_as_its_subject(tmp_path):
    server, home = _control_server(tmp_path)
    board = f"kanban-board:{BOARD_UID}"

    answer = _request(server, "session-ticket", board, profile_id=str(home), instance_id="instance-1",
                      purpose="kanban-dispatch", restart_wait="refuse")

    assert answer["ok"] is True
    grant = server.ticket_store.redeem(answer["result"]["ticket"], profile_id=None, purpose="kanban-dispatch")
    assert grant["subject"] == board and grant["refuse_restart_wait"] is True
    assert grant["capabilities"] == frozenset({"session:create", "session:read", "session:submit"})


def test_the_board_peer_list_fails_closed_on_a_half_config(monkeypatch):
    from gateway import control_socket as cs
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", "/run/hermes-board/board.sock")
    monkeypatch.delenv("HERMES_KANBAN_BOARD_ACCOUNT", raising=False)
    assert cs._board_peer_uids() == frozenset()
    monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", str(BOARD_UID))
    assert cs._board_peer_uids() == frozenset({BOARD_UID})


# --- gateway: what a dispatch connection may call ---------------------------------------------------------

def _connection(purpose):
    from gateway.session_controls import AuthorityConnection
    authority = SimpleNamespace(instance_id="instance-1", profile_id="/agent-home", events={})
    identity = {"user_id": f"kanban-board:{BOARD_UID}", "provider": "local", "profile_id": "/agent-home",
                "instance_id": "instance-1", "capabilities": frozenset({"session:create", "session:read",
                                                                        "session:submit"}),
                "native_bootstrap": True, "profile_scope": "profile", "purpose": purpose}
    return AuthorityConnection(authority, SimpleNamespace(), identity)


def test_a_dispatch_connection_may_call_only_kanban_run_and_prompt_receipt():
    connection = _connection("kanban-dispatch")
    refused = []
    for method in connection.handlers():
        if method in {"kanban.run", "prompt.receipt"}:
            continue
        answer = asyncio.run(connection.dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}))
        if answer and answer.get("error", {}).get("message") == "permission_denied":
            refused.append(method)
        else:
            pytest.fail(f"{method} was not refused on a kanban-dispatch connection: {answer}")
    assert refused
    # a sibling profile route is refused before routing
    answer = asyncio.run(connection.dispatch({"jsonrpc": "2.0", "id": 2, "method": "session.list",
                                              "params": {"profile": "other"}}))
    assert answer["error"]["message"] == "permission_denied"
    # a frame that is not one of the two methods (an answer, a notification) gets nothing through
    answer = asyncio.run(connection.dispatch({"jsonrpc": "2.0", "id": 3, "result": {}}))
    assert answer is None or answer["error"]["message"] == "permission_denied"


def test_a_dispatch_connection_is_not_the_owners_native_client():
    connection = _connection("kanban-dispatch")
    assert connection.actor.subject == f"kanban-board:{BOARD_UID}"
    assert not getattr(connection.authority, "_native_legacy_transports", {})


def test_the_dispatch_purpose_grants_exactly_create_read_submit():
    from gateway.runtime_bootstrap import _PURPOSE_CAPABILITIES
    assert _PURPOSE_CAPABILITIES["kanban-dispatch"] == frozenset({"session:create", "session:read",
                                                                  "session:submit"})


# --- the board's client --------------------------------------------------------------------------------

@pytest.fixture
def owner_home():
    folder = Path(tempfile.mkdtemp(prefix="kbg-", dir="/var/tmp"))
    home = folder / "profiles" / "orchestrator"
    home.mkdir(parents=True)
    home.chmod(0o710)
    yield home
    shutil.rmtree(folder, ignore_errors=True)


def _listen(path, answers, seen):
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(4)

    def loop():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                data = conn.recv(65536)
                if data:
                    seen.append(json.loads(data))
                    conn.sendall(json.dumps(answers.pop(0) if answers else {}).encode() + b"\n")
    threading.Thread(target=loop, daemon=True).start()
    return listener


def test_the_client_finds_only_the_owners_private_socket(owner_home):
    me = os.getuid()
    with pytest.raises(FileNotFoundError):
        door.owner_socket(owner_home, frozenset({me}))
    sock_path = owner_home / door.BOARD_SOCKET_NAME
    listener = _listen(sock_path, [], [])
    try:
        sock_path.chmod(0o660)
        assert door.owner_socket(owner_home, frozenset({me})) == sock_path
        from hermes_cli.gateway_runtime_discovery import DiscoveryError
        with pytest.raises(DiscoveryError):
            door.owner_socket(owner_home, frozenset({me + 1}))  # owned by someone else
        sock_path.chmod(0o666)
        with pytest.raises(DiscoveryError):
            door.owner_socket(owner_home, frozenset({me}))  # others may connect
    finally:
        listener.close()


def test_the_client_uses_the_multiplexer_roots_socket_for_a_served_profile(owner_home):
    root_sock = owner_home.parent.parent / door.BOARD_SOCKET_NAME
    listener = _listen(root_sock, [], [])
    try:
        root_sock.chmod(0o600)
        assert door.owner_socket(owner_home, frozenset({os.getuid()})) == root_sock
    finally:
        listener.close()


def test_the_client_sends_nothing_to_a_listener_of_another_account(owner_home):
    sock_path = owner_home / door.BOARD_SOCKET_NAME
    seen: list = []
    listener = _listen(sock_path, [{"ok": True}], seen)
    try:
        sock_path.chmod(0o600)
        from hermes_cli.gateway_runtime_discovery import DiscoveryError
        with pytest.raises(DiscoveryError, match="unsafe_control_peer"):
            door._query(sock_path, frozenset({os.getuid() + 1}), {"verb": "identify"}, 5)
        assert seen == []
    finally:
        listener.close()


def test_the_client_asks_for_a_dispatch_ticket_with_the_restart_wait_refused(owner_home):
    sock_path = owner_home / door.BOARD_SOCKET_NAME
    seen: list = []
    endpoint = SimpleNamespace(profile_id=str(owner_home), instance_id="instance-1")
    answer = {"ok": True, "protocol": 1, "id": 1,
              "result": {"ticket": "t", "profile_id": str(owner_home), "instance_id": "instance-1",
                         "runtime_protocol": 1}}
    listener = _listen(sock_path, [answer], seen)
    try:
        sock_path.chmod(0o600)
        assert door.mint_ticket(sock_path, frozenset({os.getuid()}), endpoint) == "t"
        params = seen[0]["params"]
        assert params["purpose"] == "kanban-dispatch" and params["restart_wait"] == "refuse"
        assert "subject" not in params
    finally:
        listener.close()


def test_no_owner_socket_reads_as_absent(owner_home):
    result, path = door.discover_owner(owner_home, frozenset({os.getuid()}))
    assert path is None and result.state == "absent"


def test_a_board_dispatched_worker_client_uses_the_board_path(monkeypatch):
    from hermes_cli import kanban_worker_client as wc
    monkeypatch.setattr(wc, "_OWNER_HOME", "/home/agent/.hermes/profiles/orchestrator")
    monkeypatch.setattr(wc, "_OWNER_UIDS", frozenset({42001}))
    used = {}
    monkeypatch.setattr(door, "connect_owner", lambda home, uids: used.setdefault("args", (home, uids)))
    wc._owner_connection()
    assert used["args"] == ("/home/agent/.hermes/profiles/orchestrator", frozenset({42001}))


def test_the_board_server_hands_the_owner_uids_down(monkeypatch, tmp_path):
    from hermes_cli import kanban_board_dispatch as kbdisp
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(kbdisp, "_OWNER_UIDS", frozenset({42001, 42002}))
    task = SimpleNamespace(id="t1", assignee="default", current_run_id=1, claim_lock="L")
    env = kbdisp.worker_client_env(task, "default", tmp_path / "k.db", 9)
    assert env["HERMES_KANBAN_OWNER_UIDS"] == "42001,42002"



@pytest.mark.parametrize("verb", ["status", "pause-for-update", "relay-link", "serve-profile",
                                  "purge-profile-identity", "reload-plugins", "resolve-profile",
                                  "webapp-status"])
def test_a_board_peer_gets_nothing_but_identify_and_its_ticket(tmp_path, verb):
    server, _home = _control_server(tmp_path)
    for name in ("pause-for-update", "relay-link", "serve-profile", "purge-profile-identity", "reload-plugins"):
        server._handlers[name] = lambda params=None, name=name: {"ran": name}
    answer = _request(server, verb, f"kanban-board:{BOARD_UID}")
    assert answer["ok"] is False and "ran" not in json.dumps(answer)
    assert _request(server, "identify", f"kanban-board:{BOARD_UID}")["ok"] is True


def test_the_board_listener_is_separate_and_the_main_socket_stays_private(monkeypatch):
    """Boundary mode: the gateway keeps gateway.sock at 0600 and opens gateway.board.sock (0660, the
    configured group) on which only the board account is answered."""
    import grp
    from gateway import control_socket as cs
    folder = Path(tempfile.mkdtemp(prefix="kbl-", dir="/var/tmp"))
    home = folder / "home"
    home.mkdir(mode=0o700)
    me, group = os.getuid(), grp.getgrgid(os.getgid()).gr_name
    monkeypatch.setattr(cs, "_board_peer_uids", lambda: frozenset({me}))
    monkeypatch.setenv("HERMES_KANBAN_GATEWAY_SOCKET_GROUP", group)
    server = cs.GatewayControlServer(home)
    server._handlers["pause-for-update"] = lambda params=None: {"ran": True}

    async def scenario():
        assert await server.start()
        try:
            main, board = home / "gateway.sock", home / door.BOARD_SOCKET_NAME
            assert oct(main.stat().st_mode & 0o777) == "0o600"
            assert oct(board.stat().st_mode & 0o777) == "0o660" and board.stat().st_gid == os.getgid()

            def ask(path, verb):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                    peer.settimeout(10)
                    peer.connect(str(path))
                    peer.sendall(json.dumps({"protocol": 1, "id": 1, "verb": verb, "params": {}}).encode() + b"\n")
                    return json.loads(peer.makefile("rb").readline())
            assert (await asyncio.to_thread(ask, board, "identify"))["ok"] is True
            assert (await asyncio.to_thread(ask, board, "pause-for-update"))["ok"] is False
            assert (await asyncio.to_thread(ask, main, "pause-for-update"))["ok"] is True  # the owner's own socket
        finally:
            await server.stop()
        assert not (home / door.BOARD_SOCKET_NAME).exists()

    try:
        asyncio.run(scenario())
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_without_a_board_server_there_is_no_board_listener(monkeypatch):
    from gateway import control_socket as cs
    folder = Path(tempfile.mkdtemp(prefix="kbl-", dir="/var/tmp"))
    home = folder / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(cs, "_board_peer_uids", lambda: frozenset())
    server = cs.GatewayControlServer(home)

    async def scenario():
        assert await server.start()
        try:
            assert not (home / door.BOARD_SOCKET_NAME).exists()
        finally:
            await server.stop()

    try:
        asyncio.run(scenario())
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_a_dispatch_socket_is_never_admitted_into_a_restart_wait():
    source = (Path(__file__).resolve().parents[2] / "gateway" / "run_api.py").read_text(encoding="utf-8")
    assert "and purpose != 'kanban-dispatch')" in source


def test_an_unsearchable_owner_home_is_a_final_inaccessible_verdict(owner_home):
    owner_home.chmod(0o000)
    try:
        if os.access(owner_home, os.X_OK):
            pytest.skip("running as root: permissions do not bind")
        result, path = door.discover_owner(owner_home / "nested", frozenset({os.getuid()}))
        assert path is None and result.state in {"inaccessible", "absent"}
    finally:
        owner_home.chmod(0o710)


def test_a_root_multiplexer_that_does_not_serve_the_profile_reads_as_absent(owner_home, monkeypatch):
    root_sock = owner_home.parent.parent / door.BOARD_SOCKET_NAME
    identify = {"ok": True, "protocol": 1, "id": 1,
                "result": {"runtime_protocol": 1, "state": "ready", "served_profiles": []}}
    listener = _listen(root_sock, [identify], [])
    try:
        root_sock.chmod(0o600)
        result, path = door.discover_owner(owner_home, frozenset({os.getuid()}))
        assert result.state == "absent" and path is None
    finally:
        listener.close()


# --- re-review follow-ups -----------------------------------------------------------------------------

def test_the_board_account_cannot_exhaust_the_gateways_tickets():
    from gateway.runtime_bootstrap import TicketStore
    store = TicketStore("instance-1", frozenset({"/home"}))
    for _ in range(TicketStore.MAX_DISPATCH_OUTSTANDING):
        store.mint(profile_id="/home", subject=f"kanban-board:{BOARD_UID}", purpose="kanban-dispatch")
    with pytest.raises(PermissionError, match="kanban dispatch"):
        store.mint(profile_id="/home", subject=f"kanban-board:{BOARD_UID}", purpose="kanban-dispatch")
    assert store.mint(profile_id="/home", subject=f"uid:{os.getuid()}", purpose="interactive")
    assert store.mint(profile_id="/home", subject=f"uid:{os.getuid()}", purpose="worker-adoption")


def test_a_dispatch_socket_never_joins_the_global_broadcasts():
    source = (Path(__file__).resolve().parents[2] / "tui_gateway" / "ws.py").read_text(encoding="utf-8")
    assert "machine_poller = (auth_identity or {}).get('purpose') == 'kanban-dispatch'" in source
    assert "if ready_ok and not machine_poller:" in source


def test_a_symlinked_owner_root_is_followed_to_its_socket(owner_home):
    real_root = owner_home.parent.parent
    alias = real_root.parent / (real_root.name + "-alias")
    alias.symlink_to(real_root)
    sock_path = owner_home / door.BOARD_SOCKET_NAME
    listener = _listen(sock_path, [], [])
    try:
        sock_path.chmod(0o660)
        aliased_home = alias / "profiles" / owner_home.name
        assert door.owner_socket(aliased_home, frozenset({os.getuid()})) == sock_path.resolve()
    finally:
        listener.close()
        alias.unlink()


def test_a_stale_profile_socket_falls_through_to_the_live_root(owner_home):
    stale = owner_home / door.BOARD_SOCKET_NAME
    dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    dead.bind(str(stale))
    dead.close()  # the file stays; connecting is refused
    stale.chmod(0o660)
    root_sock = owner_home.parent.parent / door.BOARD_SOCKET_NAME
    identify = {"ok": True, "protocol": 1, "id": 1,
                "result": {"runtime_protocol": 1, "state": "ready",
                           "served_profiles": [{"home": str(owner_home.resolve()), "profile_id": "pid-1"}]}}
    seen: list = []
    listener = _listen(root_sock, [identify], seen)
    try:
        root_sock.chmod(0o660)
        result, path = door.discover_owner(owner_home, frozenset({os.getuid()}))
        assert path == root_sock.resolve() and seen, (result, path)
    finally:
        listener.close()


def test_an_unreadable_owner_ledger_falls_back_to_the_owner_process(monkeypatch):
    import psutil
    import persistence_assembly
    from hermes_cli import kanban_owner_recovery as rec
    from hermes_cli.process_identity import worker_birth

    def unreadable(_path):
        raise PermissionError("another account's state.db")
    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", unreadable)
    me = worker_birth(psutil.Process(os.getpid()))
    alive = {"session_id": "s", "request_id": "r", "db": "/x", "pid": os.getpid(), "birth": me}
    monkeypatch.setattr(rec, "_owner_receipt", lambda conn, tid: alive)
    assert rec._admission_row(alive) == rec.LEDGER_UNREADABLE
    assert rec.owner_reclaim_paused(None, "t1") is False, "a live owner: the generic reclaim may proceed"
    gone = dict(alive, birth=me + 12345)
    monkeypatch.setattr(rec, "_owner_receipt", lambda conn, tid: gone)
    assert rec.owner_reclaim_paused(None, "t1") is True


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="chmod access denial requires an unprivileged POSIX user")
@pytest.mark.parametrize("deny_parent", [False, True], ids=["database", "parent"])
def test_real_unreadable_sqlite_ledger(tmp_path, deny_parent):
    from hermes_cli import kanban_owner_recovery as rec

    home = tmp_path / "ledger"
    home.mkdir()
    db = home / "state.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE probe (id INTEGER)")
    receipt = {"db": str(db), "session_id": "s", "request_id": "r"}
    denied = home if deny_parent else db
    mode = denied.stat().st_mode & 0o777
    denied.chmod(0)
    try:
        # No reader mock: exercise SQLite's translated StoreUnavailable failure.
        assert rec._admission_row(receipt) == rec.LEDGER_UNREADABLE
    finally:
        denied.chmod(mode)


@pytest.mark.parametrize("denied_suffix", ["", "-wal", "-shm"])
@pytest.mark.parametrize("denied_errno", [errno.EACCES, errno.EPERM])
def test_wrapped_sqlite_permission_failure_probes_all_ledger_files(
        monkeypatch, tmp_path, denied_suffix, denied_errno):
    import persistence_assembly
    from hermes_cli import kanban_owner_recovery as rec
    from persistence.core.errors import StoreUnavailable

    db = tmp_path / "state.db"
    receipt = {"db": str(db), "session_id": "s", "request_id": "r"}

    def unavailable(_path):
        try:
            raise sqlite3.OperationalError("unable to open database file")
        except sqlite3.OperationalError as exc:
            raise StoreUnavailable("unable to open database file") from exc

    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", unavailable)
    seen = []

    def probe(path, flags):
        assert flags == os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        seen.append(path)
        if path == Path(f"{db}{denied_suffix}"):
            raise PermissionError(denied_errno, "permission denied")
        raise FileNotFoundError(errno.ENOENT, "missing")

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", probe)
        assert rec._admission_row(receipt) == rec.LEDGER_UNREADABLE
    suffixes = ("", "-wal", "-shm")
    assert seen == [Path(f"{db}{suffix}") for suffix in suffixes[:suffixes.index(denied_suffix) + 1]]
    # Same SQLite wrapper, but genuinely absent files in a searchable directory.
    assert rec._admission_row(receipt) is None


@pytest.mark.parametrize("link", ["__cause__", "__context__"])
@pytest.mark.parametrize("during_match", [False, True])
def test_chained_permission_denials_at_reader_and_admission_boundaries(
        monkeypatch, tmp_path, link, during_match):
    from contextlib import contextmanager
    import persistence_assembly
    from hermes_cli import kanban_owner_recovery as rec
    from persistence.core.errors import StoreUnavailable

    failure = StoreUnavailable("wrapped access denial")
    denied = PermissionError(errno.EACCES, "denied")
    setattr(failure, link, denied)
    # Also exercise a cycle, without losing the other branch of the exception graph.
    failure.__context__ = failure if link == "__cause__" else denied
    denied.__cause__ = failure

    def fail(**_kwargs):
        raise failure

    @contextmanager
    def reader(_path):
        if not during_match:
            raise failure
        yield SimpleNamespace(admissions=SimpleNamespace(match=fail))

    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", reader)
    assert rec._admission_row({"db": str(tmp_path / "state.db"), "session_id": "s",
                               "request_id": "r"}) == rec.LEDGER_UNREADABLE


@pytest.mark.parametrize("failure_kind", ["missing", "not_directory", "corrupt", "busy", "unavailable"])
def test_non_permission_ledger_failures_stay_ambiguous(monkeypatch, tmp_path, failure_kind):
    import persistence_assembly
    from hermes_cli import kanban_owner_recovery as rec
    from persistence.core.errors import CorruptStoreError, StoreContention, StoreUnavailable

    db = tmp_path / "state.db"
    db.write_bytes(b"not a database")
    failures = {"missing": FileNotFoundError(), "not_directory": NotADirectoryError(),
                "corrupt": CorruptStoreError("corrupt"), "busy": StoreContention("locked"),
                "unavailable": StoreUnavailable("unable to open database file")}
    failures["busy"].__cause__ = sqlite3.OperationalError("database is locked")

    def fail(_path):
        raise failures[failure_kind]

    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", fail)
    assert rec._admission_row({"db": str(db), "session_id": "s", "request_id": "r"}) is None
    for receipt in ({}, {"db": str(db)}, {"db": str(db), "session_id": None, "request_id": "r"}):
        assert rec._admission_row(receipt) is None


@pytest.mark.parametrize("probe_errno", [errno.ENOENT, errno.ENOTDIR, errno.EIO])
def test_non_permission_probe_failures_stay_ambiguous(monkeypatch, tmp_path, probe_errno):
    import persistence_assembly
    from hermes_cli import kanban_owner_recovery as rec
    from persistence.core.errors import StoreUnavailable

    def unavailable(_path):
        raise StoreUnavailable("unable to open database file")

    seen = []

    def probe(path, flags):
        assert flags == os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        seen.append(path)
        raise OSError(probe_errno, "probe failed")

    db = tmp_path / "state.db"
    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", unavailable)
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", probe)
        assert rec._admission_row({"db": str(db), "session_id": "s", "request_id": "r"}) is None
    assert seen == [db, Path(f"{db}-wal"), Path(f"{db}-shm")]


@pytest.mark.skipif(os.name != "posix", reason="named pipes require POSIX")
@pytest.mark.parametrize("fifo_suffix", ["", "-wal", "-shm"])
def test_fifo_ledger_paths_stay_ambiguous_without_blocking(tmp_path, monkeypatch, fifo_suffix):
    import persistence_assembly
    from hermes_cli import kanban_owner_recovery as rec
    from persistence.core.errors import StoreUnavailable

    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE probe (id INTEGER)")
    if not fifo_suffix:
        db.unlink()
    os.mkfifo(Path(f"{db}{fifo_suffix}"))  # Deliberately no writer.
    receipt = {"db": str(db), "session_id": "s", "request_id": "r"}

    def unavailable(_path):
        try:
            raise sqlite3.OperationalError("unable to open database file")
        except sqlite3.OperationalError as exc:
            raise StoreUnavailable("unable to open database file") from exc

    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", unavailable)
    context = multiprocessing.get_context("fork")
    result_reader, result_writer = context.Pipe(duplex=False)

    def probe():
        started = time.monotonic()
        row = rec._admission_row(receipt)
        result_writer.send((row, time.monotonic() - started))

    worker = context.Process(target=probe)
    worker.start()
    result_writer.close()
    try:
        worker.join(timeout=2)
        assert not worker.is_alive(), "ledger probe blocked on a FIFO with no writer"
        assert worker.exitcode == 0
        assert result_reader.poll(), "ledger probe returned no result"
        row, elapsed = result_reader.recv()
        assert row is None, "special files must not be classified as LEDGER_UNREADABLE"
        assert elapsed < 2
    finally:
        if worker.is_alive():
            worker.terminate()
        worker.join()
        result_reader.close()


def test_ledger_probes_close_every_successfully_opened_file(tmp_path, monkeypatch):
    from hermes_cli import kanban_owner_recovery as rec
    from persistence.core.errors import StoreUnavailable

    db = tmp_path / "state.db"
    for suffix in ("", "-wal", "-shm"):
        Path(f"{db}{suffix}").touch()
    opened = []
    real_open = os.open

    def probe(path, flags):
        fd = real_open(path, flags)
        opened.append(fd)
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", probe)
        assert not rec._is_ledger_permission_error(db, StoreUnavailable("unavailable"))
    assert len(opened) == 3
    for fd in opened:
        with pytest.raises(OSError) as caught:
            os.fstat(fd)
        assert caught.value.errno == errno.EBADF


def test_ledger_exception_cycles_without_permission_denial_terminate(tmp_path):
    from hermes_cli import kanban_owner_recovery as rec
    from persistence.core.errors import StoreUnavailable

    failure = StoreUnavailable("missing database")
    failure.__cause__ = sqlite3.OperationalError("unable to open database file")
    failure.__cause__.__context__ = failure
    failure.__context__ = failure
    assert not rec._is_ledger_permission_error(tmp_path / "missing.db", failure)


@pytest.mark.parametrize("redirect_scheme", ["http", "ws"])
@pytest.mark.parametrize("status", [300, 301, 302, 303, 307, 308])
@pytest.mark.parametrize("same_origin", [False, True], ids=["cross-origin", "same-origin"])
def test_owner_connection_never_follows_http_redirects(monkeypatch, tmp_path, status, same_origin, redirect_scheme):
    from websockets.exceptions import InvalidStatus
    from hermes_cli.gateway_runtime import GatewayDiscovery, GatewayEndpoint

    async def scenario():
        requests, redirected = [], []

        async def target(_reader, writer):
            redirected.append(True)
            writer.close()
            await writer.wait_closed()

        async def redirect(reader, writer):
            try:
                requests.append(await reader.readuntil(b"\r\n\r\n"))
                port = source.sockets[0].getsockname()[1] if same_origin else destination.sockets[0].getsockname()[1]
                writer.write((f"HTTP/1.1 {status} Redirect\r\nLocation: {redirect_scheme}://127.0.0.1:{port}/ws\r\n"
                              "Content-Length: 0\r\n\r\n").encode())
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(target, "127.0.0.1", 0) as destination:
            async with await asyncio.start_server(redirect, "127.0.0.1", 0) as source:
                endpoint = GatewayEndpoint(str(tmp_path), "instance-1", 1, 1,
                                           f"http://127.0.0.1:{source.sockets[0].getsockname()[1]}",
                                           "none", frozenset({"session-authority-v1"}))
                monkeypatch.setattr(door, "discover_owner", lambda *_a: (
                    GatewayDiscovery("ready", endpoint), tmp_path / door.BOARD_SOCKET_NAME))
                monkeypatch.setattr(door, "mint_ticket", lambda *_a: "test-ticket")
                with pytest.raises(InvalidStatus):
                    async with door.connect_owner(tmp_path, {os.getuid()}):
                        pytest.fail("redirected owner connection was accepted")
                assert len(requests) == 1
                assert redirected == []

    asyncio.run(scenario())


@pytest.mark.parametrize("origin", ["http://localhost:1234", "http://evil.invalid:1234", "http://192.0.2.1:1234",
                                   "http://user@127.0.0.1:1234", "http://user:pw@127.0.0.1:1234",
                                   "http://127.0.0.1:1234/path", "http://127.0.0.1:1234?query",
                                   "http://127.0.0.1:1234#fragment"])
def test_owner_discovery_rejects_unsafe_endpoints(monkeypatch, tmp_path, origin):
    monkeypatch.setattr(door, "owner_sockets", lambda *_a: [tmp_path / door.BOARD_SOCKET_NAME])
    monkeypatch.setattr(door, "_query", lambda *_a: {
        "runtime_protocol": 1, "served_profiles": [{"home": str(tmp_path), "profile_id": "profile"}],
        "state": "ready", "capabilities": ["session-authority-v1"], "authority_epoch": 1,
        "instance_id": "instance-1", "api_origin": origin, "supervisor": "none"})
    result, _path = door.discover_owner(tmp_path, frozenset({os.getuid()}))
    assert result.state == "inaccessible" and result.reason_code == "invalid_api_origin"


def test_no_redirect_wrapper_preserves_function_fake_signature():
    seen = []

    def connect(url, *, proxy, max_size):
        seen.append((url, proxy, max_size))
        return "connection"

    assert door._no_redirect_connect(connect, "ws://127.0.0.1:1234/ws", proxy=None, max_size=1024) == "connection"
    assert seen == [("ws://127.0.0.1:1234/ws", None, 1024)]


@pytest.fixture
def board_listener_home(monkeypatch):
    import grp
    from gateway import control_socket as cs

    with tempfile.TemporaryDirectory(prefix="kbf-", dir="/var/tmp") as folder:
        home = Path(folder) / "home"
        home.mkdir(mode=0o700)
        monkeypatch.setattr(cs, "_board_peer_uids", lambda: frozenset({os.getuid()}))
        monkeypatch.setenv("HERMES_KANBAN_GATEWAY_SOCKET_GROUP", grp.getgrgid(os.getgid()).gr_name)
        monkeypatch.setattr(cs, "build_identify_payload", lambda: {"test": "main-listener"})
        yield home


async def _assert_main_listener_identifies(server):
    from gateway import control_socket as cs

    path = cs.resolve_client_socket_path(server._home)
    assert path is not None
    reader, writer = await asyncio.open_unix_connection(str(path))
    try:
        writer.write(b'{"protocol":1,"id":1,"verb":"identify"}\n')
        await writer.drain()
        answer = json.loads(await asyncio.wait_for(reader.readline(), timeout=5))
        assert answer["ok"] is True and answer["result"]["test"] == "main-listener"
    finally:
        writer.close()
        await writer.wait_closed()


def test_multibyte_board_socket_path_does_not_stop_main_listener(board_listener_home, caplog):
    from gateway import control_socket as cs

    home = board_listener_home.parent / ("é" * 40)
    home.mkdir(mode=0o700)
    board = home / door.BOARD_SOCKET_NAME
    assert len(str(board)) <= cs._MAX_UNIX_PATH < len(str(board).encode("utf-8"))
    server = cs.GatewayControlServer(home)

    async def scenario():
        try:
            assert await server.start() is True
            await _assert_main_listener_identifies(server)
            assert server._board_server is None and server._board_path is None
            assert not board.exists()
            assert board not in server._file_identities
            assert "too long; no board listener" in caplog.text
        finally:
            await server.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["start", "chown", "chmod"])
def test_optional_board_listener_failures_leave_main_functional(monkeypatch, board_listener_home, caplog, phase):
    from gateway import control_socket as cs

    board = board_listener_home / door.BOARD_SOCKET_NAME
    server = cs.GatewayControlServer(board_listener_home)
    created_servers = []
    real_start = asyncio.start_unix_server

    async def start(*args, **kwargs):
        if "sock" in kwargs:
            assert board.exists()
            if phase == "start":
                raise OSError(errno.EIO, "board listener startup failed")
            listener = await real_start(*args, **kwargs)
            created_servers.append(listener)
            return listener
        return await real_start(*args, **kwargs)

    monkeypatch.setattr(asyncio, "start_unix_server", start)
    if phase in {"chown", "chmod"}:
        original = getattr(os, phase)

        def deny(path, *args, **kwargs):
            if Path(path) == board:
                raise PermissionError(errno.EPERM, "board permissions denied")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(os, phase, deny)

    async def scenario():
        try:
            assert await server.start() is True
            await _assert_main_listener_identifies(server)
            assert server._board_server is None and server._board_path is None
            assert not board.exists()
            assert board not in server._file_identities
            assert all(not listener.is_serving() for listener in created_servers)
            assert "main control socket remains available" in caplog.text
        finally:
            await server.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("node_kind", ["file", "symlink", "replacement"])
def test_board_failure_cleanup_preserves_unowned_nodes(monkeypatch, board_listener_home, node_kind):
    from gateway import control_socket as cs

    board = board_listener_home / door.BOARD_SOCKET_NAME
    target = board_listener_home / "keep"
    target.write_text("preserve this file", encoding="utf-8")
    if node_kind == "file":
        board.write_text("pre-existing file", encoding="utf-8")
    elif node_kind == "symlink":
        board.symlink_to(target)
    else:
        def replace(path, *_args):
            assert Path(path) == board
            board.unlink()
            board.symlink_to(target)
            raise PermissionError(errno.EPERM, "replaced during setup")

        monkeypatch.setattr(os, "chown", replace)
    server = cs.GatewayControlServer(board_listener_home)

    async def scenario():
        try:
            assert await server.start() is True
            await _assert_main_listener_identifies(server)
            assert server._board_server is None and server._board_path is None
            assert board not in server._file_identities
        finally:
            await server.stop()
        assert board.read_text(encoding="utf-8") == (
            "pre-existing file" if node_kind == "file" else "preserve this file")
        assert target.read_text(encoding="utf-8") == "preserve this file"
        if node_kind != "file":
            assert board.is_symlink()

    asyncio.run(scenario())
