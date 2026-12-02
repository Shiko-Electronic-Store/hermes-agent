"""The kanban board account's door into the agent account's gateway (boundary mode): the board peer can
mint only a kanban-dispatch ticket for itself, never reach the private verbs, and a connection redeemed
with that ticket can call kanban.run and prompt.receipt and nothing else. The board's client trusts only
the owner uids the board server handed it and authenticates the listener before sending anything.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import tempfile
import threading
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
