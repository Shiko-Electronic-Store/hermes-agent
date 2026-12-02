"""The board server's dispatcher (boundary mode): claims happen board-side, the run token is minted
right after the claim and reaches the worker client only on an inherited pipe, the worker client gets
plumbing env only and never starts a gateway as the board account, and no gateway dispatches beside it.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_board_dispatch as kbdisp
from hermes_cli import kanban_board_server as bs
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

_REAL_POPEN = subprocess.Popen

pytestmark = pytest.mark.skipif(os.name != "posix", reason="boundary mode is POSIX only")


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_SESSION_ID", "HERMES_KANBAN_SOCKET",
                "HERMES_KANBAN_BOARD_ACCOUNT", kbdisp.TOKEN_FD_ENV, *bs.REFUSED_ENV_PINS):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    kbdisp._CHILDREN.clear()
    with kbc.connect() as c:
        yield c
    kbdisp._CHILDREN.clear()


def _row(conn, tid):
    return conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()


class _Child:
    """A real short-lived process standing in for the worker client (its pid gets recorded)."""

    def __init__(self, capture, *args, **kwargs):
        capture.update(argv=list(args[0]), kwargs=kwargs, env=dict(kwargs["env"]))
        fd = kwargs["pass_fds"][0]
        capture["token"] = os.read(fd, 4096).decode()
        self._proc = _REAL_POPEN([sys.executable, "-c", "import time; time.sleep(5)"])
        self.pid = self._proc.pid

    def poll(self):
        return self._proc.poll()


@pytest.fixture
def capture(monkeypatch):
    seen: dict = {}
    children: list = []

    def fake_popen(*args, **kwargs):
        child = _Child(seen, *args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(kbdisp.subprocess, "Popen", fake_popen)
    yield seen
    for child in children:
        child._proc.kill()
        child._proc.wait(10)


def test_a_tick_claims_board_side_and_mints_the_token_before_the_spawn(conn, capture, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-board-should-not-leak")
    tid = kb.create_task(conn, title="build", assignee="default")

    result = kbdisp.BoardDispatcher({}).tick_once_for_board("default")

    assert tid in [t for t, _a, _w in result.spawned], result
    row = _row(conn, tid)
    assert row["status"] == "running" and row["worker_pid"]
    token = capture["token"]
    stored = conn.execute("SELECT task_id, token_hash FROM board_run_tokens WHERE run_id = ?",
                          (row["current_run_id"],)).fetchone()
    assert stored[0] == tid and stored[1] == hashlib.sha256(token.encode()).hexdigest()
    env = capture["env"]
    assert token not in " ".join(capture["argv"]) and token not in " ".join(env.values())
    assert env[kbdisp.TOKEN_FD_ENV] == str(capture["kwargs"]["pass_fds"][0])
    assert env["HERMES_KANBAN_TASK"] == tid and env["HERMES_KANBAN_RUN_ID"] == str(row["current_run_id"])
    assert "OPENAI_API_KEY" not in env, "the board server binds no agent or host secrets"
    assert capture["argv"][1:] == ["-P", "-m", "hermes_cli.kanban_worker_client"]


def test_the_parent_keeps_no_copy_of_the_token_pipe(conn, capture):
    kb.create_task(conn, title="build", assignee="default")
    before = set(os.listdir("/proc/self/fd"))

    kbdisp.BoardDispatcher({}).tick_board("default")

    fd = capture["kwargs"]["pass_fds"][0]
    after = set(os.listdir("/proc/self/fd"))
    assert str(fd) not in after - before, "the read end of the token pipe must be closed in the server"
    leaked = {n: os.readlink(f"/proc/self/fd/{n}") for n in after - before if os.path.exists(f"/proc/self/fd/{n}")}
    assert not [t for t in leaked.values() if t.startswith("pipe:") or t.endswith(".log")], leaked


def test_a_token_that_cannot_be_minted_is_an_infrastructure_failure(conn, capture, monkeypatch):
    tid = kb.create_task(conn, title="build", assignee="default")

    def broken(*_a, **_k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(bs, "issue_run_token", broken)

    kbdisp.BoardDispatcher({}).tick_board("default")

    row = _row(conn, tid)
    assert row["status"] != "running" and row["consecutive_failures"] == 0
    assert "token" not in capture


def test_a_real_worker_client_reads_its_token_and_never_shows_it(conn, monkeypatch):
    """A real child reads the token from its fd; /proc shows it in neither its environ nor its cmdline."""
    real_popen = _REAL_POPEN
    script = ("import os, sys, time; from hermes_cli.kanban_worker_client import _read_run_token; "
              "print('TOKEN', _read_run_token(), flush=True); time.sleep(3)")
    spawned = {}

    def popen(argv, **kwargs):
        proc = real_popen([sys.executable, "-c", script], **kwargs)
        spawned["proc"] = proc
        return proc

    monkeypatch.setattr(kbdisp.subprocess, "Popen", popen)
    tid = kb.create_task(conn, title="build", assignee="default")
    kbdisp.BoardDispatcher({}).tick_board("default")
    proc = spawned["proc"]
    try:
        log_path = kb.worker_log_path(tid, board="default")
        import time
        deadline = time.monotonic() + 20
        while "TOKEN " not in (log_path.read_text() if log_path.exists() else "") and time.monotonic() < deadline:
            time.sleep(0.1)
        token = log_path.read_text().split("TOKEN ", 1)[1].split()[0]
        stored = conn.execute("SELECT token_hash FROM board_run_tokens WHERE task_id = ?", (tid,)).fetchone()[0]
        assert hashlib.sha256(token.encode()).hexdigest() == stored
        assert token.encode() not in Path(f"/proc/{proc.pid}/environ").read_bytes()
        assert token.encode() not in Path(f"/proc/{proc.pid}/cmdline").read_bytes()
    finally:
        proc.kill()
        proc.wait(10)


# --- the worker client ---------------------------------------------------------------------------------

def test_the_worker_client_reads_and_closes_its_token_fd(monkeypatch):
    from hermes_cli import kanban_worker_client as wc
    r, w = os.pipe()
    os.write(w, b"abc123")
    os.close(w)
    monkeypatch.setenv(kbdisp.TOKEN_FD_ENV, str(r))

    assert wc._read_run_token() == "abc123"
    with pytest.raises(OSError):
        os.fstat(r)


def test_a_board_dispatched_worker_client_never_starts_a_gateway(monkeypatch, tmp_path):
    """The run-token fd comes only from the board server's dispatcher; the agent's own config.yaml
    (which the agent controls) never re-enables a start then."""
    from hermes_cli import kanban_worker_client as wc
    monkeypatch.setenv(kbdisp.TOKEN_FD_ENV, "9")
    assert wc._may_start_gateway() is False
    monkeypatch.delenv(kbdisp.TOKEN_FD_ENV)
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", "/run/hermes-board/board.sock")
    assert wc._may_start_gateway() is False  # half-configured: fail closed
    monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", str(os.getuid()))
    assert wc._may_start_gateway() is False
    monkeypatch.delenv("HERMES_KANBAN_SOCKET")
    monkeypatch.delenv("HERMES_KANBAN_BOARD_ACCOUNT")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert wc._may_start_gateway() is True


def test_connect_gateway_without_start_only_discovers(monkeypatch, tmp_path):
    import asyncio
    from hermes_cli import gateway_client, gateway_runtime
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)

    def must_not_start(*_a, **_k):
        raise AssertionError("a gateway was started")
    monkeypatch.setattr(gateway_runtime, "ensure_gateway_runtime", must_not_start)
    monkeypatch.setattr(gateway_runtime, "discover_gateway_endpoint",
                        lambda home, **_k: gateway_runtime.GatewayDiscovery("absent", reason_code="no_owner"))

    async def attempt():
        async with gateway_client.connect_gateway(start=False):
            pass

    with pytest.raises(gateway_client.GatewayUnavailableError):
        asyncio.run(attempt())


# --- the gateway and the server ---------------------------------------------------------------------

def test_the_gateway_never_dispatches_beside_a_board_server(monkeypatch, tmp_path):
    from gateway import kanban_watchers
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_SOCKET", "/run/hermes-board/board.sock")
    monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", str(os.getuid()))
    monkeypatch.delenv("HERMES_KANBAN_DISPATCH_IN_GATEWAY", raising=False)

    def no_lock(*_a, **_k):
        raise AssertionError("the dispatcher lock was taken")
    monkeypatch.setattr(kanban_watchers, "_acquire_singleton_lock", no_lock)

    class Runner(kanban_watchers.GatewayKanbanWatchersMixin):
        pass

    assert Runner()._kanban_dispatcher_boot() is None
    monkeypatch.delenv("HERMES_KANBAN_BOARD_ACCOUNT")  # half-configured: also off
    assert Runner()._kanban_dispatcher_boot() is None


def test_dispatch_settings_come_from_the_server_config(tmp_path):
    path = tmp_path / "board-server.yaml"
    path.write_text("operator_uids: [41001]\nagent_uids: [42001]\n"
                    "dispatch:\n  dispatch_interval_seconds: 5\n  max_spawn: 2\n")
    path.chmod(0o644)
    assert bs.load_config(path).dispatch == {"dispatch_interval_seconds": 5, "max_spawn": 2}
    path.write_text("operator_uids: [41001]\nagent_uids: [42001]\ndispatch:\n  enabled: false\n")
    assert bs.load_config(path).dispatch is None
    path.write_text("operator_uids: [41001]\nagent_uids: [42001]\n")
    assert bs.load_config(path).dispatch is None
    path.write_text("operator_uids: [41001]\nagent_uids: [42001]\ndispatch:\n  enabled: 'no'\n")
    with pytest.raises(bs.ConfigError, match="dispatch.enabled"):
        bs.load_config(path)


def test_the_board_must_not_live_where_an_agent_can_write(tmp_path):
    me = os.getuid()
    board_dir = tmp_path / "kanban-root"
    board_dir.mkdir()
    if me != 0:  # root cannot be an agent uid (the CI runner runs as root)
        as_agent = bs.BoardServerConfig(operator_uids=frozenset({41001}), agent_uids=frozenset({me}))
        with pytest.raises(bs.ConfigError, match="agent account"):
            bs.check_not_agent_writable(board_dir, as_agent)
    others = bs.BoardServerConfig(operator_uids=frozenset({me}), agent_uids=frozenset({42001}))
    bs.check_not_agent_writable(board_dir, others)
    board_dir.chmod(0o777)
    with pytest.raises(bs.ConfigError, match="writable"):
        bs.check_not_agent_writable(board_dir, others)
    board_dir.chmod(0o755)


def test_the_server_runs_its_dispatcher_and_stops_it(conn, monkeypatch, tmp_path):
    import shutil
    import tempfile
    import threading
    started = []
    monkeypatch.setattr(kbdisp.BoardDispatcher, "run", lambda self: started.append(True) or self.stop.wait(30))
    folder = Path(tempfile.mkdtemp(prefix="kbd-", dir="/var/tmp"))
    folder.chmod(0o755)
    config = bs.BoardServerConfig(operator_uids=frozenset({41001}), agent_uids=frozenset({42001}),
                                  dispatch={"dispatch_interval_seconds": 1})
    ready, box = threading.Event(), []
    thread = threading.Thread(target=bs.serve, args=(config, folder / "board.sock"),
                              kwargs={"ready": ready, "server_box": box}, daemon=True)
    thread.start()
    try:
        assert ready.wait(10)
        dispatcher = box[0].dispatcher
        assert dispatcher is not None and dispatcher.thread.is_alive()
        lock = kb.kanban_home() / "kanban" / ".dispatcher.lock"
        from gateway.kanban_watchers_common import _acquire_singleton_lock
        _handle, state = _acquire_singleton_lock(lock)
        assert state == "contended", "a gateway dispatcher must not start beside the board server"
    finally:
        box[0].shutdown()
        thread.join(10)
        shutil.rmtree(folder, ignore_errors=True)
    assert not dispatcher.thread.is_alive()


# --- review follow-ups ---------------------------------------------------------------------------------

def test_agent_planted_code_in_the_workspace_never_runs_as_the_board_account(conn, tmp_path, monkeypatch):
    """The worker client starts from a board-owned directory with -P: a hermes_bootstrap.py or a
    shadow hermes_cli/ package in the agent's workspace is not on its sys.path."""
    import time
    workspace = tmp_path / "agent-workspace"
    (workspace / "hermes_cli").mkdir(parents=True)
    marker = tmp_path / "planted-ran"
    payload = f"open({str(marker)!r}, 'w').write('ran')\n"
    (workspace / "hermes_bootstrap.py").write_text(payload)
    (workspace / "hermes_cli" / "__init__.py").write_text(payload)
    tid = kb.create_task(conn, title="build", assignee="default", workspace_kind="dir",
                         workspace_path=str(workspace))
    monkeypatch.setattr(kbdisp.subprocess, "Popen", _REAL_POPEN)

    kbdisp.BoardDispatcher({}).tick_once_for_board("default")

    pid = _row(conn, tid)["worker_pid"]
    assert pid
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and kbdisp.reap_own_worker_clients() == [] and pid in kbdisp._CHILDREN:
        time.sleep(0.2)
    assert not marker.exists(), "agent-planted code ran as the board account"


def test_the_worker_client_home_is_the_boards_not_the_agents(conn, capture):
    kb.create_task(conn, title="build", assignee="default")

    kbdisp.BoardDispatcher({}).tick_once_for_board("default")

    env, home = capture["env"], kbdisp.client_home()
    assert env["HERMES_HOME"] == str(home) and env["TMPDIR"].startswith(str(home))
    assert env["HERMES_SCRATCH_DIR"].startswith(str(home)) and env["PYTHONSAFEPATH"] == "1"
    assert env[kbdisp.OWNER_HOME_ENV] != str(home)
    assert capture["argv"][-3:] == ["-P", "-m", "hermes_cli.kanban_worker_client"][-3:]
    assert capture["kwargs"]["cwd"] == str(home)
    assert oct(home.stat().st_mode & 0o777) == "0o700"


def test_the_server_reaps_only_its_own_worker_clients(conn, capture):
    from hermes_cli import kanban_db_dispatch as kbd
    other = _REAL_POPEN([sys.executable, "-c", "pass"])
    other.wait(10) if False else None
    dispatcher = kbdisp.BoardDispatcher({})
    original = kbd.reap_worker_zombies
    try:
        dispatcher.start()
        assert kbd.reap_worker_zombies is kbdisp.reap_own_worker_clients
        import time
        time.sleep(0.5)
        kbd.reap_worker_zombies()
        assert other.wait(10) == 0, "a child the dispatcher did not spawn kept its own exit status"
    finally:
        dispatcher.shutdown()
        kbd.reap_worker_zombies = original


def test_the_dispatcher_lock_is_retried_and_unreadable_to_agents(conn, capture):
    from gateway.kanban_watchers_common import _acquire_singleton_lock, _release_singleton_lock
    lock = kb.kanban_home() / "kanban" / ".dispatcher.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    holder, state = _acquire_singleton_lock(lock)
    assert state == "held"
    dispatcher = kbdisp.BoardDispatcher({})
    try:
        assert dispatcher.tick() is None, "no dispatch while another process holds the lock"
        _release_singleton_lock(holder)
        assert dispatcher.tick() is not None, "the next tick takes the freed lock"
        assert oct(lock.stat().st_mode & 0o777) == "0o600"
    finally:
        dispatcher.release()


def test_an_estop_file_in_the_kanban_root_pauses_dispatch(conn, capture):
    kb.create_task(conn, title="build", assignee="default")
    (kb.kanban_home() / "ESTOP").write_text("operator")
    dispatcher = kbdisp.BoardDispatcher({})
    try:
        assert dispatcher.tick() is None and "token" not in capture
    finally:
        dispatcher.release()
        (kb.kanban_home() / "ESTOP").unlink()


@pytest.mark.parametrize("body, needle", [
    ("  default_assignee: 5\n", "default_assignee"),
    ("  dispatch_interval_seconds: .nan\n", "dispatch_interval_seconds"),
    ("  dispatch_interval_seconds: .inf\n", "dispatch_interval_seconds"),
    ("  max_spawn: 0\n", "max_spawn"),
    ("  dispach_interval: 5\n", "unknown dispatch setting"),
])
def test_bad_dispatch_settings_are_config_errors(tmp_path, body, needle):
    path = tmp_path / "board-server.yaml"
    path.write_text("operator_uids: [41001]\nagent_uids: [42001]\ndispatch:\n" + body)
    path.chmod(0o644)
    with pytest.raises(bs.ConfigError, match=needle):
        bs.load_config(path)


def test_a_board_dispatched_client_waits_for_an_absent_owner(monkeypatch):
    from hermes_cli import kanban_worker_client as wc
    from hermes_cli.gateway_client import GatewayUnavailableError
    absent = GatewayUnavailableError("Gateway absent", "absent", "no_owner")
    monkeypatch.setattr(wc, "_START_GATEWAY", False)
    assert wc._owner_may_still_come(absent) is True
    assert wc._owner_may_still_come(GatewayUnavailableError("x", "inaccessible", "unsafe")) is False
    monkeypatch.setattr(wc, "_START_GATEWAY", True)
    assert wc._owner_may_still_come(absent) is False


def test_location_checks_cover_symlinks_sticky_leaves_and_missing_leaves(tmp_path):
    me = os.getuid()
    others = bs.BoardServerConfig(operator_uids=frozenset({me}), agent_uids=frozenset({42001}))
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o1777)
    try:
        # a sticky, world-writable leaf: anyone can still create files in it
        with pytest.raises(bs.ConfigError, match="writable"):
            bs.check_not_agent_writable(shared, others)
        # a location that does not exist yet, inside a directory everyone can write
        with pytest.raises(bs.ConfigError, match="would hold"):
            bs.check_not_agent_writable(shared / "kanban-root", others)
        # a symlink inside a directory everyone can write: whoever wrote it could repoint it
        real = tmp_path / "real-root"
        real.mkdir()
        (shared / "link").symlink_to(real)
        with pytest.raises(bs.ConfigError, match="symlink"):
            bs.check_not_agent_writable(shared / "link", others)
    finally:
        shared.chmod(0o755)
