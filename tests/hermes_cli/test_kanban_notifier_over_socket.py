"""Notifier writes use the board boundary; local gateways retain their kernel path.

Socket tests run a real server and SQLite kernel. Only the server's peer uid is
substituted, so root CI exercises AGENT policy too. The writable-open guard
allows server request threads, but fails every client-side writable open.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hermes_cli import kanban_board_route as route
from hermes_cli import kanban_board_server as bs


posix_only = pytest.mark.skipif(
    os.name != "posix" or not hasattr(socketserver, "UnixStreamServer"),
    reason="a POSIX Unix-stream board socket is required",
)
AGENT_UID = 42001
NEW_VERBS = (
    "claim_unseen_events_for_sub",
    "advance_notify_cursor",
    "rewind_notify_cursor",
    "record_notify_ping",
    "purge_stale_done_notify_subs",
    "retarget_notify_subs",
)


@pytest.mark.parametrize("verb", NEW_VERBS)
def test_notifier_registry_allows_agents_and_names_only_real_task_params(verb):
    spec = bs.VERBS[verb]
    assert spec.agent == bs.ALLOW
    assert spec.task_params == (() if verb in NEW_VERBS[-2:] else ("task_id",))


@pytest.fixture
def boards(tmp_path, monkeypatch):
    from hermes_cli import config
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_notify as kbn

    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for name in (
        *bs.REFUSED_ENV_PINS,
        "HERMES_KANBAN_SOCKET",
        "HERMES_KANBAN_BOARD_ACCOUNT",
        "HERMES_KANBAN_TASK",
        "HERMES_KANBAN_RUN_ID",
        "HERMES_SESSION_ID",
        "HERMES_DELEGATED_CHILD_CONTEXT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "load_config_readonly", dict)
    route._PRINCIPAL_CACHE.clear()
    kb.init_db()
    kb.create_board("ops")
    for slug in ("default", "ops"):
        with contextlib.closing(kbc.connect(board=slug)):
            pass
    state = SimpleNamespace(kb=kb, kbc=kbc, kbn=kbn, connect=kbc.connect, opened=[])
    real_readonly = route.connect_readonly

    def readonly(board=None):
        conn = real_readonly(board)
        # Prove the reader really refuses writes, including empty updates.
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("UPDATE tasks SET title = title WHERE 0")
        state.opened.append(conn)
        return conn

    monkeypatch.setattr(route, "connect_readonly", readonly)
    yield state
    for conn in state.opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")
    route._PRINCIPAL_CACHE.clear()


@pytest.fixture
def socket_board(boards, monkeypatch):
    from hermes_cli import kanban_board_client as client_module

    # Production clients and server have separate processes. A thread-local
    # marker gives this in-process integration test the same writable boundary.
    serving = threading.local()
    original_handle = bs.BoardServer.handle

    def handle(self, *args, **kwargs):
        serving.active = True
        try:
            return original_handle(self, *args, **kwargs)
        finally:
            serving.active = False

    def connect(*args, **kwargs):
        if not getattr(serving, "active", False):
            pytest.fail("writable connect in boundary mode")
        return boards.connect(*args, **kwargs)

    monkeypatch.setattr(bs.BoardServer, "handle", handle)
    monkeypatch.setattr(boards.kbc, "connect", connect)
    monkeypatch.setattr(bs, "peer_uid", lambda sock: AGENT_UID)
    monkeypatch.setattr(client_module, "peer_uid", lambda sock: os.getuid())
    config = bs.BoardServerConfig(
        operator_uids=frozenset({41001}),
        agent_uids=frozenset({AGENT_UID}),
        allow_root=(os.getuid() == 0),
    )
    # Short, trusted path: pytest paths may exceed AF_UNIX's 108-byte limit.
    with tempfile.TemporaryDirectory(prefix="kbn-", dir="/var/tmp") as directory:
        path = Path(directory) / "board.sock"
        ready, box, errors = threading.Event(), [], []

        def serve():
            try:
                bs.serve(config, path, ready=ready, server_box=box)
            except Exception as exc:
                errors.append(exc)
                ready.set()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            assert ready.wait(10), "board server did not become ready"
            assert not errors, errors
            assert box
            monkeypatch.setenv("HERMES_KANBAN_SOCKET", str(path))
            monkeypatch.setenv("HERMES_KANBAN_BOARD_ACCOUNT", str(os.getuid()))
            boards.client = client_module.BoardClient(
                path, expected_server_uid=os.getuid()
            )
            assert boards.client.call("whoami")["principal"] == bs.AGENT
            yield boards
        finally:
            if box:
                box[0].shutdown()
            thread.join(10)
            assert not thread.is_alive(), "board server did not shut down"
            assert not errors, errors
        assert not path.exists()


@pytest.fixture(params=["local", pytest.param("socket", marks=posix_only)])
def backend(request, boards):
    if request.param == "socket":
        return request.getfixturevalue("socket_board")
    assert route.boundary() is None
    boards.local_connect = Mock(wraps=boards.connect)
    request.getfixturevalue("monkeypatch").setattr(
        boards.kbc, "connect", boards.local_connect
    )
    return boards


def _seed(
    db, board, *, platform="telegram", chat_id="chat", thread_id="", complete=True
):
    ident = dict(platform=platform, chat_id=chat_id, thread_id=thread_id)
    with contextlib.closing(db.connect(board=board)) as conn:
        tid = db.kb.create_task(conn, title="socket notification", assignee="worker")
        ident["task_id"] = tid
        db.kbn.add_notify_sub(conn, **ident, notifier_profile="main")
        old = db.kbn.list_notify_subs(conn, task_id=tid)[0]["last_event_id"]
        if complete:
            assert db.kb.complete_task(
                conn, tid, summary="delivered through board socket"
            )
    return ident, old


def _rows(db, board, task_id):
    # Verification itself uses sqlite's read-only URI, never the guarded writer.
    path = db.kb.kanban_db_path(board=board).resolve()
    with contextlib.closing(
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    ) as conn:
        conn.row_factory = sqlite3.Row
        return db.kbn.list_notify_subs(conn, task_id=task_id)


def _make_stale(db, board):
    ident, _ = _seed(db, board, chat_id="stale")
    with contextlib.closing(db.connect(board=board)) as conn, db.kb.write_txn(conn):
        conn.execute(
            "UPDATE task_events SET created_at = 1 WHERE task_id = ?",
            (ident["task_id"],),
        )
        conn.execute(
            "UPDATE tasks SET completed_at = 1, created_at = 1 WHERE id = ?",
            (ident["task_id"],),
        )
    return ident


@posix_only
@pytest.mark.parametrize("board", ["default", "ops"])
def test_all_six_verbs_and_event_dataclasses_roundtrip_over_agent_socket(
    socket_board, board
):
    db = socket_board
    sub, old = _seed(db, board)

    def call(verb, **kw):
        return route.write(None, verb, route_board=route.board_for(board), **kw)

    claimed_old, cursor, events = call(
        "claim_unseen_events_for_sub", **sub, kinds=["completed"]
    )
    assert claimed_old == old < cursor
    assert len(events) == 1
    ev = events[0]
    assert isinstance(ev, db.kb.Event)
    assert ev.id == cursor and ev.kind == "completed" and ev.task_id == sub["task_id"]
    assert ev.payload["summary"] == "delivered through board socket"
    rebuilt = route.rebuild_result(
        json.loads(json.dumps(bs.to_wire((old, cursor, events))))
    )
    assert rebuilt == [old, cursor, events]
    assert isinstance(rebuilt[2][0], db.kb.Event)
    assert rebuilt[2][0].created_at == ev.created_at
    assert call("rewind_notify_cursor", **sub, claimed_cursor=cursor, old_cursor=old)
    assert _rows(db, board, sub["task_id"])[0]["last_event_id"] == old
    call("advance_notify_cursor", **sub, new_cursor=cursor)
    assert not call("rewind_notify_cursor", **sub, claimed_cursor=old, old_cursor=0)
    call("record_notify_ping", **sub, event_id=cursor)
    assert _rows(db, board, sub["task_id"])[0]["last_ping_event_id"] == cursor
    assert (
        call(
            "retarget_notify_subs",
            platform="telegram",
            from_chat_ids=["chat"],
            to_chat_id="parent",
        )
        == 1
    )
    assert _rows(db, board, sub["task_id"])[0]["chat_id"] == "parent"
    stale = _make_stale(db, board)
    assert call("purge_stale_done_notify_subs", max_age_days=30) == 1
    assert _rows(db, board, stale["task_id"]) == []
    assert len(_rows(db, board, sub["task_id"])) == 1


@posix_only
@pytest.mark.parametrize("verb", NEW_VERBS)
def test_each_new_verb_refuses_agent_force_without_mutating(socket_board, verb):
    from hermes_cli.kanban_board_client import BoardCallError

    db = socket_board
    sub, old = _seed(db, "default")
    kwargs = {
        "claim_unseen_events_for_sub": dict(**sub, kinds=["completed"]),
        "advance_notify_cursor": dict(**sub, new_cursor=old + 1),
        "rewind_notify_cursor": dict(**sub, claimed_cursor=old, old_cursor=0),
        "record_notify_ping": dict(**sub, event_id=old + 1),
        "purge_stale_done_notify_subs": dict(max_age_days=1),
        "retarget_notify_subs": dict(
            platform="telegram", from_chat_ids=["chat"], to_chat_id="other"
        ),
    }[verb]
    before = _rows(db, "default", sub["task_id"])
    # These kernel signatures don't accept force at all: BadRequest is also a
    # valid refusal, before agent policy has to inspect a bound argument.
    with pytest.raises(BoardCallError, match="force"):
        db.client.call(verb, board="default", force=True, **kwargs)
    assert _rows(db, "default", sub["task_id"]) == before


@pytest.mark.parametrize("board", ["default", "ops"])
def test_watcher_advance_rewind_ping_and_unsubscribe(backend, board):
    from gateway.kanban_watchers import GatewayKanbanWatchersMixin

    db = backend
    watcher = GatewayKanbanWatchersMixin()
    sub, old = _seed(db, board, thread_id="topic")
    watcher._kanban_advance(sub, old + 10, board)
    assert _rows(db, board, sub["task_id"])[0]["last_event_id"] == old + 10
    watcher._kanban_rewind(sub, old + 9, old, board)  # stale CAS must do nothing
    assert _rows(db, board, sub["task_id"])[0]["last_event_id"] == old + 10
    watcher._kanban_rewind(sub, old + 10, old, board)
    assert _rows(db, board, sub["task_id"])[0]["last_event_id"] == old
    watcher._kanban_sub_op(board, "record_notify_ping", sub, event_id=old + 10)
    watcher._kanban_sub_op(board, "record_notify_ping", sub, event_id=old)
    assert _rows(db, board, sub["task_id"])[0]["last_ping_event_id"] == old + 10
    watcher._kanban_unsub(sub, board)
    assert _rows(db, board, sub["task_id"]) == []
    if hasattr(db, "local_connect"):
        db.local_connect.assert_called_with(board=board)


def _collector(db):
    from gateway.config import Platform
    from gateway.kanban_watchers_notifier import _Collector

    adapter = object()
    runner = SimpleNamespace(
        adapters={Platform.TELEGRAM: adapter},
        _owns_kanban_dispatcher_lock=lambda: True,
        _authorization_adapter=lambda platform, profile: adapter,
    )
    return _Collector(
        runner, db.kb, notifier_profile="main", gc_due=True, gc_retention_days=30
    )


@pytest.mark.parametrize("board", ["default", "ops"])
def test_collector_reads_claims_and_garbage_collects(backend, board, monkeypatch):
    from gateway import kanban_watchers_notifier as notifier

    db = backend
    monkeypatch.setattr(notifier, "TERMINAL_KINDS", frozenset(notifier.TERMINAL_KINDS))
    write = Mock(wraps=route.write)
    monkeypatch.setattr(route, "write", write)
    sub, old = _seed(db, board)
    stale = _make_stale(db, board)
    collector = _collector(db)
    collector.collect_board(board)
    assert _rows(db, board, stale["task_id"]) == []
    assert len(collector.deliveries) == 1
    delivery = collector.deliveries[0]
    assert delivery["old_cursor"] == old < delivery["cursor"]
    assert delivery["board"] == board and delivery["task"].id == sub["task_id"]
    assert all(isinstance(ev, db.kb.Event) for ev in delivery["events"])
    assert delivery["events"][0].payload["summary"] == "delivered through board socket"
    collector.deliveries.clear()
    collector.collect_board(board)
    assert collector.deliveries == []
    assert collector._in_boundary is None
    if hasattr(db, "local_connect"):
        db.local_connect.assert_called_with(board=board)
        write.assert_not_called()
    else:
        claims = [
            call
            for call in write.call_args_list
            if call.args[1] == "claim_unseen_events_for_sub"
        ]
        assert claims and all(isinstance(call.kwargs["kinds"], list) for call in claims)


def test_collector_direct_helpers_detect_boundary_without_collect_board(backend):
    db = backend
    sub, old = _seed(db, "ops")
    stale = _make_stale(db, "ops")
    collector = _collector(db)
    opener = route.connect_readonly if route.boundary() is not None else db.connect
    with contextlib.closing(opener(board="ops")) as conn:
        collector._gc_stale_subs(conn, "ops")
        claimed = collector._claim_for_sub(
            conn, "ops", dict(sub, notifier_profile="main")
        )
    assert _rows(db, "ops", stale["task_id"]) == []
    assert claimed["old_cursor"] == old < claimed["cursor"]


def _auto_subscribe(db, board, *, profile="main"):
    from gateway.config import Platform
    from gateway.slash_commands import GatewaySlashCommandsMixin

    sub, _ = _seed(db, board or "default", complete=False)
    event = SimpleNamespace(
        source=SimpleNamespace(
            platform=Platform.TELEGRAM,
            chat_id="new-chat",
            chat_type="group",
            thread_id="thread",
            user_id="user",
            user_id_alt="stable-user",
            profile=profile,
        )
    )
    runner = SimpleNamespace(
        _reply_metadata=lambda event: {"parent_chat_id": "parent"},
        _active_profile_name=lambda: "fallback-profile",
    )
    result = asyncio.run(
        GatewaySlashCommandsMixin._kanban_auto_subscribe(
            runner, event, sub["task_id"], board
        )
    )
    return result, sub


@pytest.mark.parametrize("board", [None, "ops"])
@pytest.mark.parametrize("profile", ["main", None])
def test_auto_subscribe_preserves_wake_routing_metadata(backend, board, profile):
    result, sub = _auto_subscribe(backend, board, profile=profile)
    assert result is True
    row = next(
        row
        for row in _rows(backend, board or "default", sub["task_id"])
        if row["chat_id"] == "new-chat"
    )
    assert row["delivery_mode"] == "notify+wake"
    assert row["delivery_metadata"] == {
        "parent_chat_id": "parent",
        "chat_type": "group",
    }
    assert row["thread_id"] == "thread" and row["user_id_alt"] == "stable-user"
    assert row["notifier_profile"] == (profile or "fallback-profile")
    if hasattr(backend, "local_connect"):
        backend.local_connect.assert_called_with(board=board)


@pytest.mark.parametrize("board", ["default", "ops"])
@pytest.mark.parametrize("stray_type", [tuple, set, frozenset])
def test_tui_reclaim_poll_and_archive(backend, board, stray_type, monkeypatch):
    from tui_gateway import server as tui

    db = backend
    monkeypatch.setattr(
        tui, "_KANBAN_NOTIFY_KINDS", frozenset(tui._KANBAN_NOTIFY_KINDS)
    )
    write = Mock(wraps=route.write)
    monkeypatch.setattr(route, "write", write)
    sub, old = _seed(db, board, platform="tui", chat_id="child")
    foreign, foreign_old = _seed(db, board, platform="tui", chat_id="foreign")
    assert tui._kb_reclaim_stray_subs(db.kbn, board, "parent", stray_type(["child"]))
    row = _rows(db, board, sub["task_id"])[0]
    assert row["chat_id"] == "parent" and row["last_event_id"] == old
    texts = tui._kb_poll_board(db.kb, board, "parent")
    assert (
        len(texts) == 1
        and sub["task_id"] in texts[0]
        and "delivered through board socket" in texts[0]
    )
    assert _rows(db, board, sub["task_id"])[0]["last_event_id"] > old
    assert _rows(db, board, foreign["task_id"])[0]["last_event_id"] == foreign_old
    assert tui._kb_poll_board(db.kb, board, "parent") == []
    with contextlib.closing(db.connect(board=board)) as conn:
        assert db.kb.archive_task(conn, sub["task_id"])
    assert tui._kb_poll_board(db.kb, board, "parent") == []
    assert _rows(db, board, sub["task_id"]) == []
    if hasattr(db, "local_connect"):
        db.local_connect.assert_called_with(board=board)
        write.assert_not_called()
    else:
        retarget = next(
            call
            for call in write.call_args_list
            if call.args[1] == "retarget_notify_subs"
        )
        assert retarget.kwargs["from_chat_ids"] == ["child"]
        claims = [
            call
            for call in write.call_args_list
            if call.args[1] == "claim_unseen_events_for_sub"
        ]
        assert claims and all(isinstance(call.kwargs["kinds"], list) for call in claims)


@pytest.mark.parametrize("error_kind", ["unavailable", "call_error", "config"])
def test_tui_reclaim_boundary_failure_returns_false(boards, monkeypatch, error_kind):
    from hermes_cli.kanban_board_client import BoardCallError, BoardUnavailable
    from tui_gateway import server as tui

    _seed(boards, "default", platform="tui", chat_id="child")
    monkeypatch.setattr(
        boards.kbc,
        "connect",
        Mock(side_effect=AssertionError("writable connect in boundary mode")),
    )
    errors = {
        "unavailable": BoardUnavailable("offline"),
        "call_error": BoardCallError("Busy", "locked"),
        "config": route.BoundaryConfigError("incomplete config"),
    }
    monkeypatch.setattr(
        route,
        "boundary",
        Mock(side_effect=errors[error_kind])
        if error_kind == "config"
        else lambda: object(),
    )
    monkeypatch.setattr(route, "write", Mock(side_effect=errors[error_kind]))
    assert not tui._kb_reclaim_stray_subs(boards.kbn, "default", "parent", ("child",))
    boards.kbc.connect.assert_not_called()


@pytest.mark.parametrize("caller", ["watcher", "collector", "slash", "tui"])
@pytest.mark.parametrize("config_failure", ["failed_read", "half_configured"])
def test_all_callers_fail_closed_on_unavailable_boundary(
    boards, monkeypatch, caplog, caller, config_failure
):
    from hermes_cli import config

    sub, _ = _seed(boards, "default")
    if config_failure == "failed_read":
        # No mapping contents are consumed: the sentinel must always fail closed.
        failed = dict.__new__(config.FailedConfigRead)
        failed.read_error = OSError("cannot read boundary config")
        monkeypatch.setattr(config, "load_config_readonly", lambda: failed)
    else:
        monkeypatch.setenv("HERMES_KANBAN_SOCKET", "/missing/board.sock")
    monkeypatch.setattr(
        boards.kbc,
        "connect",
        Mock(side_effect=AssertionError("writable connect in boundary mode")),
    )
    if caller == "watcher":
        from gateway.kanban_watchers import GatewayKanbanWatchersMixin

        with pytest.raises(route.BoundaryConfigError):
            GatewayKanbanWatchersMixin()._kanban_advance(sub, 99)
    elif caller == "collector":
        collector = _collector(boards)
        collector.collect_board("default")
        assert collector.deliveries == [] and "boundary unavailable" in caplog.text
    elif caller == "slash":
        from gateway.slash_commands import GatewaySlashCommandsMixin

        runner = SimpleNamespace(
            _reply_metadata=lambda event: {}, _active_profile_name=lambda: "main"
        )
        event = SimpleNamespace(
            source=SimpleNamespace(platform="telegram", chat_id="chat")
        )
        with pytest.raises(route.BoundaryConfigError):
            asyncio.run(
                GatewaySlashCommandsMixin._kanban_auto_subscribe(
                    runner, event, sub["task_id"], None
                )
            )
    else:
        from tui_gateway import server as tui

        assert tui._kb_poll_board(boards.kb, "default", "chat") == []
        assert not tui._kb_reclaim_stray_subs(boards.kbn, "default", "chat", ("child",))
    boards.kbc.connect.assert_not_called()


@pytest.mark.parametrize("caller", ["collector", "tui"])
def test_boundary_read_failure_does_not_fall_back_to_writer(
    boards, monkeypatch, caller
):
    _seed(boards, "default", platform="tui" if caller == "tui" else "telegram")
    monkeypatch.setattr(route, "boundary", lambda: object())
    monkeypatch.setattr(
        route, "connect_readonly", Mock(side_effect=sqlite3.OperationalError("locked"))
    )
    monkeypatch.setattr(
        boards.kbc,
        "connect",
        Mock(side_effect=AssertionError("writable connect in boundary mode")),
    )
    if caller == "collector":
        collector = _collector(boards)
        collector.collect_board("default")
        assert collector.deliveries == []
    else:
        from tui_gateway import server as tui

        assert tui._kb_poll_board(boards.kb, "default", "chat") == []
    boards.kbc.connect.assert_not_called()


@posix_only
def test_collector_socket_claim_failure_does_not_block_other_subscriptions(
    socket_board, monkeypatch, caplog
):
    from hermes_cli.kanban_board_client import BoardUnavailable

    db = socket_board
    bad, old = _seed(db, "ops", chat_id="bad")
    good, _ = _seed(db, "ops", chat_id="good")
    real_write = route.write

    def write(conn, verb, **kwargs):
        if (
            verb == "claim_unseen_events_for_sub"
            and kwargs["task_id"] == bad["task_id"]
        ):
            raise BoardUnavailable("temporary outage")
        return real_write(conn, verb, **kwargs)

    monkeypatch.setattr(route, "write", write)
    collector = _collector(db)
    collector.collect_board("ops")
    assert [d["sub"]["task_id"] for d in collector.deliveries] == [good["task_id"]]
    assert _rows(db, "ops", bad["task_id"])[0]["last_event_id"] == old
    assert "temporary outage" in caplog.text


@pytest.mark.parametrize("error_kind", ["unavailable", "call_error", "sqlite", "config"])
def test_tui_claim_failure_preserves_prior_text_and_processes_later_subscriptions(
    backend, monkeypatch, error_kind
):
    from hermes_cli.kanban_board_client import BoardCallError, BoardUnavailable
    from tui_gateway import server as tui

    db = backend
    seeded = [
        _seed(db, "ops", platform="tui", chat_id="parent") for _ in range(3)
    ]
    first, bad, last = [sub for sub, _ in seeded]
    order = {sub["task_id"]: index for index, (sub, _) in enumerate(seeded)}
    real_list = db.kbn.list_notify_subs

    def ordered_subs(conn, *args, **kwargs):
        # SQL does not promise an order: force A-success, B-failure, C-success.
        return sorted(
            real_list(conn, *args, **kwargs),
            key=lambda sub: order[sub["task_id"]],
        )

    monkeypatch.setattr(db.kbn, "list_notify_subs", ordered_subs)
    error = {
        "unavailable": BoardUnavailable("temporary outage"),
        "call_error": BoardCallError("Busy", "locked"),
        "sqlite": sqlite3.OperationalError("locked"),
        "config": route.BoundaryConfigError("incomplete config"),
    }[error_kind]
    attempted = []

    def before_claim(task_id):
        attempted.append(task_id)
        if task_id == bad["task_id"]:
            # A's cursor has already advanced when B fails.
            assert _rows(db, "ops", first["task_id"])[0]["last_event_id"] > seeded[0][1]
            raise error

    if hasattr(db, "local_connect"):
        real_claim = db.kbn.claim_unseen_events_for_sub

        def claim(conn, **kwargs):
            before_claim(kwargs["task_id"])
            return real_claim(conn, **kwargs)

        monkeypatch.setattr(db.kbn, "claim_unseen_events_for_sub", claim)
    else:
        real_write = route.write

        def write(conn, verb, **kwargs):
            if verb == "claim_unseen_events_for_sub":
                before_claim(kwargs["task_id"])
            return real_write(conn, verb, **kwargs)

        monkeypatch.setattr(route, "write", write)
    log_failure = Mock()
    monkeypatch.setattr(tui, "_notif_log_failure", log_failure)

    texts = tui._kb_poll_board(db.kb, "ops", "parent")
    assert attempted == [first["task_id"], bad["task_id"], last["task_id"]]
    assert len(texts) == 2
    for text, sub in zip(texts, (first, last)):
        assert sub["task_id"] in text
        assert "delivered through board socket" in text
        assert bad["task_id"] not in text
    for sub, old in seeded:
        cursor = _rows(db, "ops", sub["task_id"])[0]["last_event_id"]
        if sub == bad:
            assert cursor == old
        else:
            assert cursor > old
    log_failure.assert_called_once_with(
        f"kanban notification claim failed on ops for {bad['task_id']}", error
    )

    # Successful notifications stay claimed and cannot replay on the next poll.
    assert tui._kb_poll_board(db.kb, "ops", "parent") == []


@posix_only
@pytest.mark.parametrize("board", ["default", "ops"])
def test_tui_collect_retries_stray_reclaim_after_failed_config_read(
    socket_board, monkeypatch, board
):
    from hermes_cli import config
    from tui_gateway import server as tui

    db = socket_board
    sub, old = _seed(db, board, platform="tui", chat_id="child")
    session = {"session_key": "parent", "_kanban_stray_keys": ("child",)}
    readable = {
        "kanban": {
            "board_server": {
                "socket": os.environ["HERMES_KANBAN_SOCKET"],
                "account": os.environ["HERMES_KANBAN_BOARD_ACCOUNT"],
            }
        }
    }
    # Use config, rather than env pins, so FailedConfigRead reaches boundary().
    monkeypatch.delenv("HERMES_KANBAN_SOCKET")
    monkeypatch.delenv("HERMES_KANBAN_BOARD_ACCOUNT")
    failed = dict.__new__(config.FailedConfigRead)
    failed.read_error = OSError("cannot read boundary config")
    monkeypatch.setattr(config, "load_config_readonly", lambda: failed)
    write = Mock(wraps=route.write)
    monkeypatch.setattr(route, "write", write)
    log_failure = Mock()
    monkeypatch.setattr(tui, "_notif_log_failure", log_failure)

    assert tui._collect_kanban_notifications(session) == []
    assert session["_kanban_stray_keys"] == ("child",)
    row = _rows(db, board, sub["task_id"])[0]
    assert row["chat_id"] == "child" and row["last_event_id"] == old
    write.assert_not_called()
    assert any(
        call.args[0] == f"kanban boundary config unreadable on {board}"
        and isinstance(call.args[1], route.BoundaryConfigError)
        and "cannot read boundary config" in str(call.args[1])
        for call in log_failure.call_args_list
    )

    monkeypatch.setattr(config, "load_config_readonly", lambda: readable)
    texts = tui._collect_kanban_notifications(session)
    assert len(texts) == 1
    assert sub["task_id"] in texts[0]
    assert "delivered through board socket" in texts[0]
    assert session["_kanban_stray_keys"] == ()
    row = _rows(db, board, sub["task_id"])[0]
    assert row["chat_id"] == "parent" and row["last_event_id"] > old
    retarget = [
        call for call in write.call_args_list if call.args[1] == "retarget_notify_subs"
    ]
    assert len(retarget) == 1
    assert retarget[0].kwargs == dict(
        route_board=board,
        platform="tui",
        from_chat_ids=["child"],
        to_chat_id="parent",
    )
    monkeypatch.setattr(
        tui, "_kb_reclaim_stray_subs", Mock(side_effect=AssertionError("already reclaimed"))
    )
    assert tui._collect_kanban_notifications(session) == []


def test_board_modules_import_without_unix_stream_server():
    """The protocol and registry themselves have no POSIX import requirement."""
    script = """
import socketserver
if hasattr(socketserver, 'UnixStreamServer'):
    del socketserver.UnixStreamServer
from hermes_cli import kanban_board_route as route, kanban_board_server as bs
assert route.AGENT == bs.AGENT
assert bs.VERBS['retarget_notify_subs'].task_params == ()
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_non_boundary_imports_and_execution_without_unix_stream_server(tmp_path):
    """Runs on Windows too; deleting the Unix server must not break local mode."""
    env = dict(os.environ, HERMES_HOME=str(tmp_path))
    for name in (
        *bs.REFUSED_ENV_PINS,
        "HERMES_KANBAN_SOCKET",
        "HERMES_KANBAN_BOARD_ACCOUNT",
    ):
        env.pop(name, None)
    modules = [
        "hermes_cli.kanban_board_server",
        "hermes_cli.kanban_board_route",
        "gateway.kanban_watchers",
        "gateway.kanban_watchers_notifier",
        "gateway.slash_commands",
        "tui_gateway.session_notifications",
    ]
    script = f"""
import importlib
import socketserver
if hasattr(socketserver, 'UnixStreamServer'):
    del socketserver.UnixStreamServer
from hermes_cli import config
config.load_config_readonly = lambda: {{}}
for name in {modules!r}:
    importlib.import_module(name)
from hermes_cli import kanban_board_route as route, kanban_db as kb, kanban_db_connect as kbc
from gateway.kanban_watchers import GatewayKanbanWatchersMixin
assert route.boundary() is None
with kbc.connect() as conn:
    tid = kb.create_task(conn, title='local Windows notifier')
    route.write(conn, 'add_notify_sub', task_id=tid, platform='tui', chat_id='chat')
GatewayKanbanWatchersMixin()._kanban_advance(dict(task_id=tid, platform='tui', chat_id='chat'), 42)
with kbc.connect() as conn:
    assert conn.execute('SELECT last_event_id FROM kanban_notify_subs WHERE task_id = ?', (tid,)).fetchone()[0] == 42
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
