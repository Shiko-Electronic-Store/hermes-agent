"""The board server's dispatcher (boundary mode): claims happen board-side, the run token is minted
right after the claim and reaches the worker client only on an inherited pipe, the worker client gets
plumbing env only and never starts a gateway as the board account, and no gateway dispatches beside it.
"""
from __future__ import annotations

import asyncio
import errno
import hashlib
import stat
import struct
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from hermes_cli import kanban_board_dispatch as kbdisp
from hermes_cli import kanban_board_server as bs
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

_REAL_POPEN = subprocess.Popen

posix_only = pytest.mark.skipif(os.name != "posix", reason="boundary mode is POSIX only")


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


@posix_only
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


@posix_only
def test_the_parent_keeps_no_copy_of_the_token_pipe(conn, capture):
    kb.create_task(conn, title="build", assignee="default")
    before = set(os.listdir("/proc/self/fd"))

    kbdisp.BoardDispatcher({}).tick_board("default")

    fd = capture["kwargs"]["pass_fds"][0]
    after = set(os.listdir("/proc/self/fd"))
    assert str(fd) not in after - before, "the read end of the token pipe must be closed in the server"
    leaked = {n: os.readlink(f"/proc/self/fd/{n}") for n in after - before if os.path.exists(f"/proc/self/fd/{n}")}
    assert not [t for t in leaked.values() if t.startswith("pipe:") or t.endswith(".log")], leaked


@posix_only
def test_a_token_that_cannot_be_minted_is_an_infrastructure_failure(conn, capture, monkeypatch):
    tid = kb.create_task(conn, title="build", assignee="default")

    def broken(*_a, **_k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(bs, "issue_run_token", broken)

    kbdisp.BoardDispatcher({}).tick_board("default")

    row = _row(conn, tid)
    assert row["status"] != "running" and row["consecutive_failures"] == 0
    assert "token" not in capture


@posix_only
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

@posix_only
def test_the_worker_client_reads_and_closes_its_token_fd(monkeypatch):
    from hermes_cli import kanban_worker_client as wc
    r, w = os.pipe()
    os.write(w, b"abc123")
    os.close(w)
    monkeypatch.setenv(kbdisp.TOKEN_FD_ENV, str(r))

    assert wc._read_run_token() == "abc123"
    with pytest.raises(OSError):
        os.fstat(r)


@posix_only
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


@posix_only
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

@posix_only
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


@posix_only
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


@posix_only
def test_the_board_must_not_live_where_an_agent_can_write(tmp_path):
    me = os.getuid()
    board_dir = tmp_path / "kanban-root"
    board_dir.mkdir()
    if me != 0:  # root cannot be an agent uid (the CI runner runs as root)
        as_agent = bs.BoardServerConfig(operator_uids=frozenset({41001}), agent_uids=frozenset({me}))
        with pytest.raises(bs.ConfigError, match="agent account"):
            bs.check_not_agent_writable(board_dir, as_agent)
    others = bs.BoardServerConfig(operator_uids=frozenset({41001}), agent_uids=frozenset({42001}))
    bs.check_not_agent_writable(board_dir, others)
    board_dir.chmod(0o777)
    with pytest.raises(bs.ConfigError, match="writable"):
        bs.check_not_agent_writable(board_dir, others)
    board_dir.chmod(0o755)


@posix_only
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

@posix_only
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


@posix_only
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


@posix_only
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


@posix_only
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


@posix_only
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
@posix_only
def test_bad_dispatch_settings_are_config_errors(tmp_path, body, needle):
    path = tmp_path / "board-server.yaml"
    path.write_text("operator_uids: [41001]\nagent_uids: [42001]\ndispatch:\n" + body)
    path.chmod(0o644)
    with pytest.raises(bs.ConfigError, match=needle):
        bs.load_config(path)


@posix_only
def test_a_board_dispatched_client_waits_for_an_absent_owner(monkeypatch):
    from hermes_cli import kanban_worker_client as wc
    from hermes_cli.gateway_client import GatewayUnavailableError
    absent = GatewayUnavailableError("Gateway absent", "absent", "no_owner")
    monkeypatch.setattr(wc, "_START_GATEWAY", False)
    assert wc._owner_may_still_come(absent) is True
    assert wc._owner_may_still_come(GatewayUnavailableError("x", "inaccessible", "unsafe")) is False
    monkeypatch.setattr(wc, "_START_GATEWAY", True)
    assert wc._owner_may_still_come(absent) is False


@posix_only
def test_location_checks_cover_symlinks_sticky_leaves_and_missing_leaves(tmp_path):
    others = bs.BoardServerConfig(operator_uids=frozenset({41001}), agent_uids=frozenset({42001}))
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


# Stream 9: configured owner homes and gateway discovery must survive the privilege boundary.

@pytest.mark.parametrize("assignee, named", [("Default", False), (" Reviewer ", True)])
def test_worker_env_resolves_agent_root_without_reading_agent_config(tmp_path, monkeypatch, assignee, named):
    from hermes_cli import profiles
    root = tmp_path / "agent"
    expected = root / "profiles" / "reviewer" if named else root
    if named:
        expected.mkdir(parents=True)  # deliberately no config.yaml
    monkeypatch.setattr(kbdisp, "client_home", lambda: tmp_path / "board-client")
    monkeypatch.setattr(profiles, "resolve_profile_env", lambda *_: pytest.fail("board home resolver used"))
    task = SimpleNamespace(assignee=assignee, id="task", current_run_id=1, claim_lock="claim")
    env = kbdisp.worker_client_env(task, "default", tmp_path / "board.db", 7,
                                  {"agent_hermes_home": str(root)})
    assert env[kbdisp.OWNER_HOME_ENV] == str(expected)
    assert env["HERMES_HOME"] == str(tmp_path / "board-client")


@pytest.mark.parametrize("assignee", ["Default", " Reviewer "])
@pytest.mark.parametrize("with_root", [True, False])
def test_explicit_assignee_home_wins_without_any_filesystem_probe(tmp_path, monkeypatch, assignee, with_root):
    from hermes_cli import profiles
    monkeypatch.setattr(kbdisp, "client_home", lambda: tmp_path / "client")
    monkeypatch.setattr(profiles, "resolve_profile_env", lambda *_: pytest.fail("fallback used"))
    expected = tmp_path / "not-readable-or-present"
    task = SimpleNamespace(assignee=assignee, id="task", current_run_id=1, claim_lock="claim")
    key = profiles.normalize_profile_name(assignee)
    settings = {"assignee_homes": {key: str(expected)}}
    if with_root:
        settings["agent_hermes_home"] = str(tmp_path / "other")
    env = kbdisp.worker_client_env(task, None, tmp_path / "db", 7, settings)
    assert env[kbdisp.OWNER_HOME_ENV] == str(expected)


@pytest.mark.parametrize("settings", ["missing_named", "mapping_only", "denied_stat", "not_directory"])
def test_missing_or_inaccessible_agent_profile_is_infrastructure_failure(tmp_path, monkeypatch, settings):
    from hermes_cli.kanban_worker_preflight import ProfileConfigUnavailable
    task = SimpleNamespace(assignee="reviewer")
    config = {"assignee_homes": {}} if settings == "mapping_only" else {"agent_hermes_home": str(tmp_path)}
    if settings == "not_directory":
        (tmp_path / "profiles").mkdir()
        (tmp_path / "profiles" / "reviewer").touch()
    if settings == "denied_stat":
        real_stat = Path.stat

        def denied(path, *args, **kwargs):
            if path == tmp_path / "profiles" / "reviewer":
                raise PermissionError("traverse denied")
            return real_stat(path, *args, **kwargs)
        monkeypatch.setattr(Path, "stat", denied)
    with pytest.raises(ProfileConfigUnavailable, match="home unavailable"):
        kbdisp.worker_client_env(task, None, tmp_path / "db", 7, config)


@pytest.mark.parametrize("assignee", ["Default", " Reviewer "])
def test_worker_env_preserves_legacy_resolver_without_home_settings(tmp_path, monkeypatch, assignee):
    from hermes_cli import profiles
    calls = []

    def resolve(profile):
        calls.append(profile)
        return str(tmp_path / profile)

    monkeypatch.setattr(profiles, "resolve_profile_env", resolve)
    monkeypatch.setattr(kbdisp, "client_home", lambda: tmp_path / "client")
    task = SimpleNamespace(assignee=assignee, id="task", current_run_id=1, claim_lock="claim")
    env = kbdisp.worker_client_env(task, None, tmp_path / "db", 7)
    profile = profiles.normalize_profile_name(assignee)
    assert calls == [profile]
    assert env[kbdisp.OWNER_HOME_ENV] == str(tmp_path / profile)


def test_agent_root_cannot_be_escaped_by_an_assignee(tmp_path):
    with pytest.raises(ValueError):
        kbdisp.worker_client_env(SimpleNamespace(assignee="../elsewhere"), None, tmp_path / "db", 7,
                                 {"agent_hermes_home": str(tmp_path)})


@posix_only
def test_dispatcher_passes_home_settings_through_to_spawn(conn, capture, tmp_path):
    owner = tmp_path / "agent-owner"
    kb.create_task(conn, title="build", assignee="default")
    dispatcher = kbdisp.BoardDispatcher({"assignee_homes": {"default": str(owner)}})
    dispatcher.tick_once_for_board("default")
    assert capture["env"][kbdisp.OWNER_HOME_ENV] == str(owner)


@pytest.mark.parametrize("owner, start, expected", [
    ("agent-owner", False, ("owner", "agent-owner", frozenset({42001}))),
    (None, True, {}),
    (None, False, {"start": False}),
    ("agent-owner", True, ("owner", "agent-owner", frozenset({42001}))),
])
def test_submit_retains_owner_home_after_env_scrub(monkeypatch, owner, start, expected):
    from hermes_cli import gateway_client, kanban_board_gateway, kanban_worker_client as wc
    seen = []
    for key, value in {"BOARD": "default", "TASK": "task", "RUN_ID": "1", "CLAIM_LOCK": "claim",
                       "DB": "board.db"}.items():
        monkeypatch.setenv("HERMES_KANBAN_" + key, value)
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    if owner is None:
        monkeypatch.delenv(kbdisp.OWNER_HOME_ENV, raising=False)
    else:
        monkeypatch.setenv(kbdisp.OWNER_HOME_ENV, owner)
    monkeypatch.setattr(wc, "_OWNER_HOME", None)
    monkeypatch.setattr(wc, "_OWNER_UIDS", frozenset())
    monkeypatch.setenv("HERMES_KANBAN_OWNER_UIDS", "42001")
    monkeypatch.setattr(wc, "_START_GATEWAY", True)
    monkeypatch.setattr(wc, "_may_start_gateway", lambda: start)
    monkeypatch.setattr(wc, "_read_run_token", lambda: None)

    @asynccontextmanager
    async def connect(**kwargs):
        assert kbdisp.OWNER_HOME_ENV not in os.environ
        seen.append(kwargs)
        yield SimpleNamespace(events=asyncio.Queue())

    @asynccontextmanager
    async def connect_owner(home, uids):
        assert kbdisp.OWNER_HOME_ENV not in os.environ
        seen.append(("owner", home, uids))
        yield SimpleNamespace(events=asyncio.Queue())

    async def receipt(*_a):
        return {"status": "terminal"}

    monkeypatch.setattr(gateway_client, "connect_gateway", connect)
    monkeypatch.setattr(kanban_board_gateway, "connect_owner", connect_owner)
    monkeypatch.setattr(wc, "_await_receipt", receipt)
    monkeypatch.setattr(wc, "_exit_code", lambda *_a: 0)
    assert wc._submit() == 0
    assert wc._OWNER_HOME == owner
    assert seen == [expected]


def test_gateway_discovery_uses_explicit_home(monkeypatch, tmp_path):
    from hermes_cli import gateway_client, gateway_runtime
    owner, isolated = tmp_path / "owner", tmp_path / "isolated"
    monkeypatch.setenv("HERMES_HOME", str(isolated))
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    seen = []
    monkeypatch.setattr(gateway_runtime, "run_elsewhere_verdict", lambda home: seen.append(("verdict", home)))
    monkeypatch.setattr(gateway_runtime, "gateway_profile_home", lambda home: Path(home))

    def discover(home):
        seen.append(("discover", home))
        return gateway_runtime.GatewayDiscovery("absent", reason_code="no_owner")

    monkeypatch.setattr(gateway_runtime, "discover_gateway_endpoint", discover)
    monkeypatch.setattr(gateway_runtime, "ensure_gateway_runtime", lambda *_a, **_k: pytest.fail("started"))

    async def attempt():
        async with gateway_client.connect_gateway(start=False, home=owner):
            pytest.fail("absent gateway attached")

    with pytest.raises(gateway_client.GatewayUnavailableError):
        asyncio.run(attempt())
    assert seen == [("verdict", owner), ("discover", owner)]


def test_gateway_ticket_is_minted_from_the_explicit_owner_home(monkeypatch, tmp_path):
    from hermes_cli import gateway_client, gateway_runtime
    import websockets.asyncio.client
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    owner = tmp_path / "owner"
    endpoint = SimpleNamespace(api_origin="http://127.0.0.1:12345")
    seen = []
    monkeypatch.setattr(gateway_runtime, "gateway_profile_home", lambda home: Path(home))
    monkeypatch.setattr(gateway_runtime, "run_elsewhere_verdict", lambda *_: None)
    monkeypatch.setattr(gateway_runtime, "discover_gateway_endpoint",
                        lambda home: gateway_runtime.GatewayDiscovery("ready", endpoint=endpoint))
    monkeypatch.setattr(gateway_runtime, "attachable", lambda result: result.state == "ready")

    def ticket(home, ep, **kwargs):
        seen.append((home, ep))
        return "test-ticket"

    @asynccontextmanager
    async def connect(*_a, **_k):
        yield SimpleNamespace(subprotocol=gateway_client.GATEWAY_WS_PROTOCOL)

    @asynccontextmanager
    async def client(ws):
        yield ws

    monkeypatch.setattr(gateway_client, "_session_ticket", ticket)
    monkeypatch.setattr(websockets.asyncio.client, "connect", connect)
    monkeypatch.setattr(gateway_client, "GatewayClient", client)

    async def attempt():
        async with gateway_client.connect_gateway(start=False, home=owner):
            pass

    asyncio.run(attempt())
    assert seen == [(owner, endpoint)]


# No module-wide POSIX skip: these regressions must also run on Windows.
@pytest.mark.parametrize("config_state", ["non_boundary", "boundary", "failed_read", "raised_read"])
def test_gateway_and_worker_gates_without_unix_stream_server(tmp_path, config_state):
    # A fresh interpreter proves the imports themselves work without UnixStreamServer,
    # instead of accidentally exercising a POSIX module cached before the monkeypatch.
    script = '''
import os, socketserver
if hasattr(socketserver, "UnixStreamServer"):
    del socketserver.UnixStreamServer
from hermes_cli import kanban_board_route, config, kanban_worker_client as wc
from hermes_cli import kanban_board_dispatch
from gateway import kanban_watchers as watchers
state = os.environ["TEST_CONFIG_STATE"]
calls = []
def readonly():
    if state == "failed_read":
        return config.FailedConfigRead(error=PermissionError("denied"))
    if state == "raised_read":
        raise OSError("unreadable")
    if state == "boundary":
        return {"kanban": {"board_server": {"socket": "/run/board.sock", "account": 42001}}}
    return {}
config.load_config_readonly = readonly
config.load_config = lambda: calls.append("load") or {}
watchers._acquire_singleton_lock = lambda *_: (None, "unavailable")
runner = watchers.GatewayKanbanWatchersMixin()
assert wc._may_start_gateway() is (state == "non_boundary")
boot = runner._kanban_dispatcher_boot()
assert (boot is not None) is (state == "non_boundary")
assert calls == (["load"] if state == "non_boundary" else [])
'''
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("HERMES_KANBAN_") and k != "HERMES_TUI_GATEWAY_URL"}
    env.update(HERMES_HOME=str(tmp_path), TEST_CONFIG_STATE=config_state)
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=30,
                            check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def _safe_config():
    return bs.BoardServerConfig(operator_uids=frozenset({41001}), agent_uids=frozenset({42001}))


@pytest.fixture
def control_home(tmp_path, monkeypatch):
    root = tmp_path / "board-root"
    root.mkdir()
    monkeypatch.setattr(kb, "kanban_home", lambda: root)
    monkeypatch.setenv("HERMES_HOME", str(root))
    return root


@posix_only
def test_symlink_dotdot_visits_agent_tree_before_ascending(tmp_path, monkeypatch):
    trusted, agent = tmp_path / "trusted", tmp_path / "agent"
    trusted.mkdir()
    (trusted / "board").mkdir()
    (agent / "tree").mkdir(parents=True)
    (trusted / "link").symlink_to(agent / "tree", target_is_directory=True)
    real_lstat = os.lstat
    visited = []

    def lstat(path, *args, **kwargs):
        visited.append(Path(path))
        st = real_lstat(path, *args, **kwargs)
        if Path(path) == agent:
            values = list(st)
            values[4] = 42001  # simulate a distinct agent uid without requiring root/chown
            return os.stat_result(values)
        return st

    monkeypatch.setattr(bs.os, "lstat", lstat)
    with pytest.raises(bs.ConfigError, match="owned by an agent"):
        bs.check_not_agent_writable(str(trusted / "link") + "/../board", _safe_config())
    assert agent in visited


@posix_only
@pytest.mark.parametrize("relative", [True, False])
def test_non_agent_symlink_to_safe_directory_is_allowed(tmp_path, relative, monkeypatch):
    (tmp_path / "safe").mkdir()
    (tmp_path / "link").symlink_to("safe" if relative else tmp_path / "safe", target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    bs.check_not_agent_writable("./link" if relative else tmp_path / "link", _safe_config())


@posix_only
def test_symlink_cycle_is_a_bounded_config_error(tmp_path):
    (tmp_path / "loop").symlink_to("loop")
    with pytest.raises(bs.ConfigError, match="too many symlink"):
        bs.check_not_agent_writable(tmp_path / "loop", _safe_config())


def _acl(*entries):
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)


_ACL_BASE_ENTRIES = [(0x01, 7, 0xFFFFFFFF), (0x04, 5, 0xFFFFFFFF), (0x20, 0, 0xFFFFFFFF)]


@pytest.fixture
def posix_tree(monkeypatch):
    """Portable lstat/readlink model, exercising the real walker even on Windows."""
    import posixpath
    nodes, links, visited = {}, {}, []

    def node(name, mode=0o755, uid=1000):
        nodes[name] = SimpleNamespace(st_mode=stat.S_IFDIR | mode, st_uid=uid, st_gid=1000)

    for name in ("/", "/trusted", "/trusted/board", "/safe", "/agent", "/agent/tree", "/tmp"):
        node(name)
    nodes["/agent"].st_uid = 42001
    nodes["/tmp"].st_mode = stat.S_IFDIR | 0o1777

    def lstat(path):
        name = str(path)
        visited.append(name)
        if name in links:
            return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=1000, st_gid=1000)
        if name not in nodes:
            raise FileNotFoundError(name)
        return nodes[name]

    monkeypatch.setattr(bs, "os", SimpleNamespace(fspath=os.fspath, path=posixpath, sep="/",
                                                 getcwd=lambda: "/trusted", lstat=lstat,
                                                 readlink=lambda path: links[str(path)]))
    monkeypatch.setattr(bs, "Path", PurePosixPath)
    monkeypatch.setattr(bs, "_agent_gids", lambda _: {42002})
    monkeypatch.setattr(bs, "_posix_acl_access", lambda _: None)
    return nodes, links, visited


def test_portable_walker_checks_link_target_before_dotdot(posix_tree):
    _nodes, links, visited = posix_tree
    links["/trusted/link"] = "/agent/tree"
    with pytest.raises(bs.ConfigError, match="owned by an agent"):
        bs.check_not_agent_writable("/trusted/link/../board", _safe_config())
    assert "/agent" in visited


@pytest.mark.parametrize("target", ["/safe", "../safe", "/safe/."])
def test_portable_walker_allows_trusted_links(posix_tree, target):
    _nodes, links, visited = posix_tree
    links["/trusted/link"] = target
    bs.check_not_agent_writable("./link", _safe_config())
    assert "/safe" in visited


@pytest.mark.parametrize("target", ["/tmp/link", "/tmp/missing/deeper", "/tmp", "/tmp/."])
def test_portable_walker_rejects_sticky_missing_descendants_and_links(posix_tree, target):
    _nodes, links, _visited = posix_tree
    links["/tmp/link"] = "/safe"
    with pytest.raises(bs.ConfigError):
        bs.check_not_agent_writable(target, _safe_config())


def test_portable_walker_bounds_symlink_cycles(posix_tree):
    _nodes, links, visited = posix_tree
    links["/trusted/link"] = "link"
    with pytest.raises(bs.ConfigError, match="too many symlink"):
        bs.check_not_agent_writable("/trusted/link", _safe_config())
    assert visited.count("/trusted/link") == 41


def test_portable_walker_refuses_dotdot_beyond_a_missing_component(posix_tree):
    with pytest.raises(bs.ConfigError, match="beyond missing"):
        bs.check_not_agent_writable("/trusted/missing/../../agent", _safe_config())


@pytest.mark.parametrize("entries, writable", [
    ([*_ACL_BASE_ENTRIES, (0x02, 6, 42001), (0x10, 7, 0xFFFFFFFF)], True),
    ([*_ACL_BASE_ENTRIES, (0x08, 6, 42002), (0x10, 7, 0xFFFFFFFF)], True),
    ([(0x01, 7, 0xFFFFFFFF), (0x04, 6, 0xFFFFFFFF), (0x20, 0, 0xFFFFFFFF),
      (0x10, 7, 0xFFFFFFFF)], True),
    ([*_ACL_BASE_ENTRIES, (0x02, 6, 42001), (0x08, 6, 42002), (0x10, 5, 0xFFFFFFFF)], False),
    ([(0x01, 7, 0xFFFFFFFF), (0x04, 5, 0xFFFFFFFF), (0x20, 2, 0xFFFFFFFF),
      (0x10, 0, 0xFFFFFFFF)], True),
    (_ACL_BASE_ENTRIES, False),
    ([*_ACL_BASE_ENTRIES, (0x02, 4, 42001), (0x08, 4, 42001), (0x10, 7, 0xFFFFFFFF)], False),
])
def test_posix_acl_write_grants_respect_mask(monkeypatch, entries, writable):
    st = SimpleNamespace(st_gid=42002)
    calls = []

    def xattr(path, name, **kwargs):
        calls.append((path, name, kwargs))
        return _acl(*entries)

    monkeypatch.setattr(bs.os, "getxattr", xattr, raising=False)
    assert bs._posix_acl_agent_writable("node", st, frozenset({42001}), {42002}) is writable
    assert calls == [("node", "system.posix_acl_access", {"follow_symlinks": False})]
    calls.clear()
    assert bs._posix_acl_agent_writable(9, st, frozenset({42001}), {42002}) is writable
    assert calls == [(9, "system.posix_acl_access", {})]


@pytest.mark.parametrize("acl", [b"", b"abc", struct.pack("<I", 2), struct.pack("<I", 3), struct.pack("<I", 2) + b"x",
                               _acl(*_ACL_BASE_ENTRIES, (0x80, 7, 0)),
                               _acl(*_ACL_BASE_ENTRIES, (0x10, 7, 0xFFFFFFFF), (0x10, 5, 0xFFFFFFFF)),
                               _acl(*_ACL_BASE_ENTRIES, (0x02, 8, 42001), (0x10, 7, 0xFFFFFFFF)),
                               _acl((0x02, 4, 42001))])
def test_malformed_posix_acl_fails_closed(monkeypatch, acl):
    monkeypatch.setattr(bs.os, "getxattr", lambda *_a, **_k: acl, raising=False)
    with pytest.raises(bs.ConfigError, match="unrecognized POSIX ACL format"):
        bs._posix_acl_agent_writable("node", SimpleNamespace(st_gid=0), frozenset({42001}), set())


@pytest.mark.parametrize("tag", [0x01, 0x04, 0x20])
@pytest.mark.parametrize("count", [0, 2])
def test_posix_acl_requires_exactly_one_of_each_mandatory_entry(monkeypatch, tag, count):
    entries = [entry for entry in _ACL_BASE_ENTRIES if entry[0] != tag]
    entries += [(tag, 7, 0xFFFFFFFF)] * count
    # A write grant must not bypass validation of a later structural violation.
    acl = _acl((0x02, 6, 42001), (0x10, 7, 0xFFFFFFFF), *entries)
    monkeypatch.setattr(bs.os, "getxattr", lambda *_a, **_k: acl, raising=False)
    with pytest.raises(bs.ConfigError, match="^unrecognized POSIX ACL format for node$"):
        bs._posix_acl_agent_writable("node", SimpleNamespace(st_gid=0), frozenset({42001}), set())


@pytest.mark.parametrize("tag", [0x02, 0x08])
@pytest.mark.parametrize("violation", ["missing_mask", "duplicate_identity", "undefined_identity"])
def test_posix_acl_rejects_invalid_named_entries(monkeypatch, tag, violation):
    entries = [*_ACL_BASE_ENTRIES, (tag, 4, 42001)]
    if violation != "missing_mask":
        entries.append((0x10, 7, 0xFFFFFFFF))
    if violation == "duplicate_identity":
        entries.append((tag, 6, 42001))
    elif violation == "undefined_identity":
        entries.append((tag, 4, 0xFFFFFFFF))
    monkeypatch.setattr(bs.os, "getxattr", lambda *_a, **_k: _acl(*entries), raising=False)
    with pytest.raises(bs.ConfigError, match="^unrecognized POSIX ACL format for node$"):
        bs._posix_acl_agent_writable("node", SimpleNamespace(st_gid=0), frozenset({42001}), {42001})


@pytest.mark.parametrize("tag", [0x01, 0x04, 0x10, 0x20])
def test_posix_acl_requires_undefined_id_for_unnamed_entries(monkeypatch, tag):
    entries = [*_ACL_BASE_ENTRIES, (0x10, 7, 0xFFFFFFFF)]
    acl = _acl(*[(t, perm, 0 if t == tag else identity) for t, perm, identity in entries])
    monkeypatch.setattr(bs.os, "getxattr", lambda *_a, **_k: acl, raising=False)
    with pytest.raises(bs.ConfigError, match="^unrecognized POSIX ACL format for node$"):
        bs._posix_acl_agent_writable("node", SimpleNamespace(st_gid=0), frozenset(), set())


@pytest.mark.parametrize("error, absent", [(errno.EACCES, False), (errno.EIO, False),
                                          (errno.ENOSYS, True), (errno.EOPNOTSUPP, True)])
def test_acl_read_errors_fail_closed_except_unsupported(monkeypatch, error, absent):
    def xattr(*_a, **_k):
        raise OSError(error, "acl read")
    monkeypatch.setattr(bs.os, "getxattr", xattr, raising=False)
    if absent:
        assert not bs._posix_acl_agent_writable("node", SimpleNamespace(st_gid=0), frozenset(), set())
    else:
        with pytest.raises(bs.ConfigError, match="cannot inspect POSIX ACL"):
            bs._posix_acl_agent_writable("node", SimpleNamespace(st_gid=0), frozenset(), set())


@posix_only
@pytest.mark.parametrize("tag, mask, rejected", [(0x02, 7, True), (0x08, 7, True), (0x02, 5, False),
                                               (0x04, 7, False)])
def test_location_uses_acl_instead_of_group_mask_mode_bits(tmp_path, monkeypatch, tag, mask, rejected):
    node = tmp_path / "board"
    node.mkdir()
    node.chmod(0o770)  # these group bits may represent ACL_MASK, not ACL_GROUP_OBJ
    monkeypatch.setattr(bs, "_agent_gids", lambda _: {node.stat().st_gid, 42002})
    identity = 42001 if tag == 0x02 else 42002
    data = _acl(*_ACL_BASE_ENTRIES, (0x10, mask, 0xFFFFFFFF))
    if tag != 0x04:
        data += struct.pack("<HHI", tag, 6, identity)
    monkeypatch.setattr(bs, "_posix_acl_access", lambda path: data if Path(path) == node else None)
    if rejected:
        with pytest.raises(bs.ConfigError, match="writable"):
            bs.check_not_agent_writable(node, _safe_config())
    else:
        bs.check_not_agent_writable(node, _safe_config())


@posix_only
@pytest.mark.parametrize("relative", ["kanban", "kanban/.worker-client-home",
                                     "kanban/.worker-client-home/tmp", "kanban/.dispatcher.lock"])
@pytest.mark.parametrize("unsafe", ["symlink", "writable", "wrong_type", "agent_owner", "acl_write"])
def test_control_descendants_are_checked(control_home, tmp_path, monkeypatch, relative, unsafe):
    node = kb.kanban_home() / relative
    node.parent.mkdir(parents=True, exist_ok=True)
    if unsafe == "symlink":
        target = tmp_path / "target"
        target.mkdir()
        node.symlink_to(target, target_is_directory=True)
    elif (unsafe == "wrong_type") == (node.name == ".dispatcher.lock"):
        node.mkdir()
    else:
        node.touch()
    # For writable directories create a directory, not just a wrong-type file.
    if unsafe == "writable":
        if node.name != ".dispatcher.lock" and node.is_file():
            node.unlink()
            node.mkdir()
        node.chmod(0o777)
    if unsafe == "agent_owner":
        real_lstat = os.lstat

        def agent_owned(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if Path(path) == node:
                fields = list(st)
                fields[4] = 42001
                return os.stat_result(fields)
            return st
        monkeypatch.setattr(bs.os, "lstat", agent_owned)
    if unsafe == "acl_write":
        monkeypatch.setattr(bs, "_posix_acl_access", lambda path:
                            _acl(*_ACL_BASE_ENTRIES, (0x02, 6, 42001), (0x10, 7, 0xFFFFFFFF))
                            if Path(path) == node else None)
    with pytest.raises(bs.ConfigError):
        bs.check_board_locations(_safe_config())


@posix_only
def test_control_lock_rejects_hardlinks(control_home, tmp_path):
    lock = kb.kanban_home() / "kanban" / ".dispatcher.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()
    os.link(lock, tmp_path / "alias")
    with pytest.raises(bs.ConfigError, match="single-link"):
        bs.check_board_locations(_safe_config())


@posix_only
@pytest.mark.parametrize("symlink_home", [False, True])
def test_dispatcher_preserves_group_read_mode_with_trusted_home_link(control_home, tmp_path, monkeypatch,
                                                                  symlink_home):
    if symlink_home:
        link = tmp_path / "trusted-home"
        link.symlink_to(control_home, target_is_directory=True)
        monkeypatch.setattr(kb, "kanban_home", lambda: link)
    kanban = kb.kanban_home() / "kanban"
    kanban.mkdir()
    kanban.chmod(0o750)
    home = kanban / ".worker-client-home"
    scratch = home / "tmp"
    scratch.mkdir(parents=True)
    home.chmod(0o755)
    scratch.chmod(0o755)
    lock = kanban / ".dispatcher.lock"
    lock.touch()
    lock.chmod(0o644)

    assert kbdisp.client_home() == home
    assert stat.S_IMODE(kanban.stat().st_mode) == 0o750
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert stat.S_IMODE(scratch.stat().st_mode) == 0o700

    dispatcher = kbdisp.BoardDispatcher({})
    try:
        assert dispatcher.acquire() is True
        assert stat.S_IMODE(kanban.stat().st_mode) == 0o750
        assert stat.S_IMODE(home.stat().st_mode) == 0o700
        assert stat.S_IMODE(scratch.stat().st_mode) == 0o700
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    finally:
        dispatcher.release()


@posix_only
@pytest.mark.parametrize("relative", ["kanban", "kanban/.worker-client-home", "kanban/.worker-client-home/tmp"])
def test_client_home_refuses_links_without_chmodding_target(control_home, tmp_path, relative):
    node = kb.kanban_home() / relative
    node.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "target"
    target.mkdir(mode=0o755)
    before = stat.S_IMODE(target.stat().st_mode)
    node.symlink_to(target, target_is_directory=True)
    with pytest.raises(OSError):
        kbdisp.client_home()
    assert stat.S_IMODE(target.stat().st_mode) == before


@posix_only
@pytest.mark.parametrize("relative", ["kanban", "kanban/.worker-client-home", "kanban/.worker-client-home/tmp"])
def test_client_home_refuses_foreign_owners_before_chmod(control_home, monkeypatch, relative):
    node = kb.kanban_home() / relative
    node.mkdir(parents=True, exist_ok=True)
    node.chmod(0o755)
    inode, original_mode = node.stat().st_ino, stat.S_IMODE(node.stat().st_mode)
    real_fstat = os.fstat

    def foreign(fd):
        st = real_fstat(fd)
        if st.st_ino == inode:
            fields = list(st)
            fields[4] = os.getuid() + 1
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(kbdisp.os, "fstat", foreign)
    with pytest.raises(PermissionError, match="unsafe dispatcher directory"):
        kbdisp.client_home()
    assert stat.S_IMODE(node.stat().st_mode) == original_mode


@posix_only
@pytest.mark.parametrize("unsafe", ["symlink", "hardlink", "directory", "denied", "foreign_owner", "fifo"])
def test_dispatcher_lock_safety_failures_never_count_as_held(control_home, tmp_path, monkeypatch, unsafe):
    lock = kb.kanban_home() / "kanban" / ".dispatcher.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "target"
    target.write_text("unchanged")
    target.chmod(0o644)
    before = stat.S_IMODE(target.stat().st_mode)
    if unsafe == "symlink":
        lock.symlink_to(target)
    elif unsafe == "hardlink":
        os.link(target, lock)
    elif unsafe == "directory":
        lock.mkdir()
    elif unsafe == "fifo":
        os.mkfifo(lock)
    elif unsafe == "foreign_owner":
        lock.touch()
        real_fstat = os.fstat
        identity = lock.stat().st_ino

        def foreign(fd):
            st = real_fstat(fd)
            if st.st_ino == identity:
                fields = list(st)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return st
        monkeypatch.setattr(kbdisp.os, "fstat", foreign)
    else:
        real_open = os.open

        def denied(path, *args, **kwargs):
            if path == ".dispatcher.lock":
                raise PermissionError("lock inaccessible")
            return real_open(path, *args, **kwargs)
        monkeypatch.setattr(kbdisp.os, "open", denied)
    dispatcher = kbdisp.BoardDispatcher({})
    assert dispatcher.acquire() is False
    assert dispatcher._lock_handle is None
    assert stat.S_IMODE(target.stat().st_mode) == before
    assert target.read_text() == "unchanged"


@posix_only
def test_shutdown_timeout_retains_real_flock_until_thread_finishes(control_home, monkeypatch):
    entered, unblock = threading.Event(), threading.Event()
    dispatcher, contender = kbdisp.BoardDispatcher({}), kbdisp.BoardDispatcher({})
    monkeypatch.setattr(kbdisp, "FIRST_TICK_DELAY_S", 0.001)

    def slow_tick():
        entered.set()
        assert unblock.wait(5)

    monkeypatch.setattr(dispatcher, "tick", slow_tick)
    from hermes_cli import kanban_db_dispatch as kbd
    monkeypatch.setattr(kbd, "reap_worker_zombies", kbd.reap_worker_zombies)
    dispatcher.start()
    try:
        assert entered.wait(3)
        dispatcher.shutdown(timeout=0.05)
        assert dispatcher.thread.is_alive()
        assert dispatcher._lock_handle is not None
        assert contender.acquire() is False
        unblock.set()
        dispatcher.shutdown(timeout=3)
        assert not dispatcher.thread.is_alive()
        assert dispatcher._lock_handle is None
        assert contender.acquire() is True
    finally:
        unblock.set()
        dispatcher.shutdown(timeout=3)
        contender.release()


@posix_only
def test_dispatch_events_are_attributed_on_dispatch_connection(conn, capture):
    tid = kb.create_task(conn, title="build", assignee="default")
    before = conn.execute("SELECT COALESCE(MAX(id), 0) FROM task_events").fetchone()[0]
    kbdisp.BoardDispatcher({}).tick_once_for_board("default")
    assert _row(conn, tid)["worker_pid"]
    assert capture["token"]
    events = conn.execute("SELECT e.id, a.actor FROM task_events e LEFT JOIN board_event_actors a "
                          "ON a.event_id=e.id WHERE e.task_id=? AND e.id > ?", (tid, before)).fetchall()
    assert events
    assert all(row["actor"] == "board-server" for row in events)


def test_serve_checks_locations_before_binding(monkeypatch, tmp_path):
    monkeypatch.setattr(bs, "_check_environment", lambda: None)

    def unsafe(config):
        raise bs.ConfigError("unsafe control descendant")

    monkeypatch.setattr(bs, "check_board_locations", unsafe)
    monkeypatch.setattr(bs, "_trusted_directory", lambda *_a, **_k: pytest.fail("binding started"))
    with pytest.raises(bs.ConfigError, match="unsafe control descendant"):
        bs.serve(_safe_config(), tmp_path / "board.sock")
    assert not (tmp_path / "board.sock").exists()


@pytest.mark.parametrize("settings", [
    {"dispatch_interval_seconds": value}
    for value in [86401, 172800, 1e100, float("inf"), float("nan"), 0, -1, True]
] + [{"agent_hermes_home": value} for value in ["", "relative", "/a/../b", 42, None]] + [
    {"assignee_homes": {"": "/home/agent"}}, {"assignee_homes": {"../bad": "/home/agent"}},
    {"assignee_homes": {"Mixed": "/home/agent"}}, {"assignee_homes": {1: "/home/agent"}},
    {"assignee_homes": {"default": "relative"}}, {"assignee_homes": {"default": ""}},
    {"assignee_homes": {"default": "/a/../b"}}, {"assignee_homes": {"default": None}},
    {"assignee_homes": []}, {"assignee_homes": None},
])
def test_direct_config_rejects_invalid_dispatch_settings(settings):
    assert kbdisp.validate_dispatch_settings(settings)
    with pytest.raises(bs.ConfigError, match="dispatch"):
        bs.BoardServerConfig(operator_uids=frozenset({41001}), agent_uids=frozenset({42001}), dispatch=settings)


def test_direct_config_accepts_home_settings_and_interval_bounds(tmp_path):
    settings = {"agent_hermes_home": str(tmp_path), "assignee_homes": {"default": str(tmp_path / "agent")},
                "dispatch_interval_seconds": 86400}
    assert not kbdisp.validate_dispatch_settings(settings)
    config = bs.BoardServerConfig(operator_uids=frozenset({41001}), agent_uids=frozenset({42001}), dispatch=settings)
    assert config.dispatch == settings


def test_one_day_dispatch_interval_reaches_event_wait_unchanged(monkeypatch):
    config = bs.BoardServerConfig(operator_uids=frozenset({41001}), agent_uids=frozenset({42001}),
                                  dispatch={"dispatch_interval_seconds": 86400})
    dispatcher = object.__new__(kbdisp.BoardDispatcher)
    dispatcher.settings = SimpleNamespace(interval=config.dispatch["dispatch_interval_seconds"])
    waits = []

    class Stop:
        def wait(self, delay):
            waits.append(delay)
            return len(waits) == 2

    dispatcher.stop = Stop()
    monkeypatch.setattr(dispatcher, "tick", lambda: None)
    dispatcher.run()
    assert waits == [kbdisp.FIRST_TICK_DELAY_S, 86400]


@pytest.mark.parametrize("interval", [1e100, float("inf"), float("nan"), -1, "invalid", 10**1000])
def test_run_never_passes_an_unsafe_delay_to_event_wait(monkeypatch, interval):
    from gateway.kanban_watchers_dispatcher import _DispatcherSettings
    # Avoid resolving kernel settings: test the actual run loop's wait/error path directly.
    dispatcher = object.__new__(kbdisp.BoardDispatcher)
    dispatcher.settings = _DispatcherSettings(interval, None, None, 3, 0, False, None, None)
    waits = []

    class Stop:
        def wait(self, delay):
            assert 1 <= delay <= kbdisp.MAX_DISPATCH_INTERVAL_S
            waits.append(delay)
            return len(waits) == 3

    dispatcher.stop = Stop()
    calls = []

    def tick():
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("tick failed")

    monkeypatch.setattr(dispatcher, "tick", tick)
    dispatcher.run()
    assert len(waits) == 3 and len(calls) == 2
