"""Kanban board server: the one writer of the board DB when agents run as their own OS user.

Boundary mode (opt-in, POSIX only). The board's files belong to the server's account; agents keep a
read-only view of the DB file (a ``?mode=ro`` WAL reader needs no write access while some connection keeps
``-wal``/``-shm`` alive, which this server's keeper connections do) and send every write here over a Unix
socket. Who is asking is never taken from the request: the kernel reports the peer uid of the connection
(``SO_PEERCRED`` / ``getpeereid``), and the config maps it to a principal.

* ``operator`` -- a person's uid listed in ``operator_uids``. Any registered verb, ``force`` included.
* ``agent`` -- a uid listed in ``agent_uids`` (the gateway, its managed workers and their shells). Never
  ``force``; never a caller-supplied run id. A run-bound verb (one that can end a run) acts as the owning
  run only when the request carries that run's token, which this server minted at claim time and stores
  only as a hash (``board_run_tokens``); the run id is then derived here. Without a token a run-bound verb
  is refused while its card is in the review phase (only the review run or the operator ends a review), and
  elsewhere runs run-less under the kernel's own fences. Verbs with no kernel fence that can move a card out
  of its review phase or release its children are refused while ``in_review_phase`` holds.
* anything else -- refused before its request is read.

Claims (``claim_task``, ``claim_review_task``) are not registered verbs: a claim yields a run that can
approve a review, so only the server's own dispatcher issues them (:func:`issue_run_token`).

Every event a verb writes is attributed to the authenticated caller in ``board_event_actors``, inside the
verb's own transaction (a TEMP trigger on the request's connection), so other writers are never stamped.

Every call runs against one resolved board: the request's ``board`` (or the server's current board), pinned
with ``scoped_current_board`` and injected into the kernel's own ``board`` parameters, which callers may not
set. The server refuses to start with ``HERMES_KANBAN_*`` path pins in its environment.

Wire format: a 4-byte big-endian length, then a UTF-8 JSON object, both ways. Request
``{"v", "verb", "args", "kwargs", "board", "run_token"}``; reply ``{"ok": true, "result"}`` or
``{"ok": false, "error": {"type", "message"}}``. ``bytes`` travel as ``{"__bytes__": <base64>}``.

Run with ``python -m hermes_cli.kanban_board_server --config /etc/hermes/board-server.yaml``.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import dataclasses
import errno
import hashlib
import hmac
import inspect
import json
import logging
import math
import os
import secrets
import socket
import socketserver
import sqlite3
import stat
import struct
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 48 * 1024 * 1024
# An agent's request carries at most one attachment (base64, so 4/3 of it) plus ordinary arguments.
AGENT_FRAME_OVERHEAD_BYTES = 256 * 1024
DEFAULT_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
DEFAULT_IO_TIMEOUT_S = 30.0
DEFAULT_MAX_CONNECTIONS = 64
REPORTING_TOKEN_GRACE_SECONDS = 300
OPERATOR = "operator"
AGENT = "agent"
# Path pins a worker gets; the server resolves boards itself and must not inherit any of them.
REFUSED_ENV_PINS = ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT",
                    "HERMES_KANBAN_ATTACHMENTS_ROOT")

_TABLES_SQL = (
    "CREATE TABLE IF NOT EXISTS board_run_tokens ("
    " run_id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, token_hash TEXT NOT NULL,"
    " created_at INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_board_run_tokens_hash ON board_run_tokens(token_hash)",
    "CREATE TABLE IF NOT EXISTS board_reporting_tokens ("
    " run_id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, token_hash TEXT NOT NULL,"
    " expires_at INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_board_reporting_tokens_hash ON board_reporting_tokens(token_hash)",
    "CREATE TABLE IF NOT EXISTS board_event_actors ("
    " event_id INTEGER PRIMARY KEY, actor TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS board_server_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)
_ACTOR_SQL = (
    "CREATE TEMP TABLE IF NOT EXISTS board_actor_ctx (actor TEXT NOT NULL)",
    "CREATE TEMP TRIGGER IF NOT EXISTS board_actor_attr AFTER INSERT ON main.task_events BEGIN"
    " INSERT OR IGNORE INTO board_event_actors (event_id, actor) SELECT NEW.id, actor FROM board_actor_ctx;"
    " END",
)

# Parameters an agent may never pass, whatever the verb: the override itself, a run identity the server
# derives from the token, process control, and knobs that would change the kernel's own bookkeeping.
AGENT_DENIED_PARAMS = frozenset({
    "force", "expected_run_id", "expected_child_run_id", "signal_fn", "claimer", "ttl_seconds",
    "spawning", "force_trip", "failure_limit", "infrastructure", "fire_lifecycle_hook",
})
# Never accepted from anyone: not representable on the wire, or derived by the server (``board`` is the
# request's resolved board).
ALWAYS_DENIED_PARAMS = frozenset({"signal_fn", "conn", "board"})


class BoardServerError(Exception):
    """Base for refusals this server raises itself (as opposed to kernel errors it relays)."""


class PolicyRefused(BoardServerError, PermissionError):
    """The caller's principal may not do this."""


class RunTokenError(PolicyRefused):
    """A run token was required, or did not belong to the card's current run."""


class BadRequest(BoardServerError, ValueError):
    """Malformed request: unknown verb, wrong arguments, bad framing."""


class ConfigError(BoardServerError):
    """The server config or its environment is unsafe or inconsistent."""


# --- verb registry -----------------------------------------------------------------------------------

ALLOW = "allow"            # agent may call it (denied params still apply)
RUN_BOUND = "run_bound"    # agent: token optional outside review; with a token the run id is derived
TOKEN_REQUIRED = "token"   # agent: a valid token for the card's current run is mandatory
NOT_IN_REVIEW = "not_in_review"  # agent: refused while any named card is in its review phase
OPERATOR_ONLY = "operator_only"


@dataclasses.dataclass(frozen=True)
class Verb:
    name: str
    resolve: Callable[[], Callable[..., Any]]
    agent: str
    task_params: tuple[str, ...] = ("task_id",)
    # Where the derived run id goes (RUN_BOUND / TOKEN_REQUIRED).
    run_param: Optional[str] = None
    peer_pid_param: Optional[str] = None
    # Param that names the card whose run the token must match (defaults to the first task param).
    token_task_param: Optional[str] = None
    # Agent may pass only these (on top of the task params), when set.
    agent_allowed_params: Optional[frozenset[str]] = None
    # Filled in by the server for an agent from the verified token (``run_id`` / ``claim_lock``); an
    # agent may not send them.
    server_params: tuple[str, ...] = ()
    # A pid the board relies on for liveness: for an agent it must be the caller's own (kernel-reported).
    peer_pid_param: Optional[str] = None
    # The identity half of liveness, computed here from the peer pid for an agent: ``fingerprint``
    # (``_process_fingerprint``) or ``birth`` (``worker_birth``), keyed by the parameter it fills.
    peer_identity: tuple[tuple[str, str], ...] = ()
    # The token may prove a run that has since ended (events about the attempt after its verdict).
    token_any_run: bool = False


def _kb(name: str) -> Callable[[], Callable[..., Any]]:
    def resolve():
        from hermes_cli import kanban_db
        return getattr(kanban_db, name)
    return resolve


def _kbd(name: str) -> Callable[[], Callable[..., Any]]:
    def resolve():
        from hermes_cli import kanban_db_dispatch
        return getattr(kanban_db_dispatch, name)
    return resolve


def _kbw(name: str) -> Callable[[], Callable[..., Any]]:
    def resolve():
        from hermes_cli import kanban_worker_events
        return getattr(kanban_worker_events, name)
    return resolve


def _kbn(name: str) -> Callable[[], Callable[..., Any]]:
    def resolve():
        from hermes_cli import kanban_db_notify
        return getattr(kanban_db_notify, name)
    return resolve


_VERBS = (
    # Run lifecycle: the kernel's run fence takes the run id this server derives from the token.
    Verb("complete_task", _kb("complete_task"), RUN_BOUND, run_param="expected_run_id"),
    Verb("block_task", _kb("block_task"), RUN_BOUND, run_param="expected_run_id"),
    Verb("schedule_task", _kb("schedule_task"), RUN_BOUND, run_param="expected_run_id"),
    Verb("request_review", _kb("request_review"), RUN_BOUND, run_param="expected_run_id"),
    Verb("request_changes", _kb("request_changes"), RUN_BOUND, run_param="expected_run_id"),
    Verb("heartbeat_worker", _kbd("heartbeat_worker"), RUN_BOUND, run_param="expected_run_id"),
    Verb("link_tasks", _kb("link_tasks"), RUN_BOUND, task_params=("parent_id", "child_id"),
         run_param="expected_child_run_id", token_task_param="child_id"),
    # Claim-holder bookkeeping: only the run's own worker (its token) may do these.
    Verb("heartbeat_claim", _kb("heartbeat_claim"), TOKEN_REQUIRED, run_param="claimer"),
    Verb("adopt_worker_pid", _kbd("adopt_worker_pid"), TOKEN_REQUIRED, run_param="run_id",
         peer_pid_param="pid"),
    # A card attempt's owner (gateway) and worker events, one transaction each.
    Verb("admit_owner", _kbw("admit_owner"), TOKEN_REQUIRED, server_params=("run_id", "claim_lock"),
         peer_pid_param="pid", peer_identity=(("birth", "birth"),)),
    Verb("bind_worker", _kbw("bind_worker"), TOKEN_REQUIRED, server_params=("run_id", "claim_lock"),
         peer_pid_param="pid", peer_identity=(("started_at", "fingerprint"),)),
    Verb("record_worker_result", _kbw("record_worker_result"), TOKEN_REQUIRED,
         server_params=("run_id", "claim_lock"), peer_pid_param="pid", token_any_run=True),
    Verb("record_worker_lost", _kbw("record_worker_lost"), TOKEN_REQUIRED, server_params=("run_id", "claim_lock"),
         token_any_run=True),
    Verb("record_task_failure", _kbd("_record_task_failure"), TOKEN_REQUIRED, run_param="expected_run_id",
         agent_allowed_params=frozenset({"error", "outcome", "event_payload_extra"})),
    # No kernel fence ends these at a pending review; the agent is refused while it is pending.
    Verb("unlink_tasks", _kb("unlink_tasks"), NOT_IN_REVIEW, task_params=("parent_id", "child_id")),
    Verb("reclaim_task", _kb("reclaim_task"), NOT_IN_REVIEW),
    Verb("reassign_task", _kb("reassign_task"), NOT_IN_REVIEW),
    Verb("reopen_review_task", _kb("reopen_review_task"), NOT_IN_REVIEW),
    Verb("archive_task", _kb("archive_task"), NOT_IN_REVIEW),
    Verb("delete_archived_task", _kb("delete_archived_task"), NOT_IN_REVIEW),
    Verb("assign_task", _kb("assign_task"), NOT_IN_REVIEW),
    Verb("unblock_task", _kb("unblock_task"), NOT_IN_REVIEW),
    Verb("promote_task", _kb("promote_task"), NOT_IN_REVIEW),
    Verb("edit_task", _kb("edit_task"), NOT_IN_REVIEW),
    # Board-wide or additive.
    Verb("recompute_ready", _kb("recompute_ready"), ALLOW, task_params=()),
    Verb("create_task", _kb("create_task"), ALLOW, task_params=()),
    Verb("add_comment", _kb("add_comment"), ALLOW),
    Verb("store_attachment_bytes", _kb("store_attachment_bytes"), ALLOW),
    Verb("add_notify_sub", _kbn("add_notify_sub"), ALLOW),
    Verb("remove_notify_sub", _kbn("remove_notify_sub"), ALLOW),
    Verb("claim_unseen_events_for_sub", _kbn("claim_unseen_events_for_sub"), ALLOW),
    Verb("advance_notify_cursor", _kbn("advance_notify_cursor"), ALLOW),
    Verb("rewind_notify_cursor", _kbn("rewind_notify_cursor"), ALLOW),
    Verb("record_notify_ping", _kbn("record_notify_ping"), ALLOW),
    Verb("purge_stale_done_notify_subs", _kbn("purge_stale_done_notify_subs"), ALLOW, task_params=()),
    Verb("retarget_notify_subs", _kbn("retarget_notify_subs"), ALLOW, task_params=()),
    # People only.
    Verb("delete_attachment", _kb("delete_attachment"), OPERATOR_ONLY, task_params=()),
    Verb("set_model_override", _kb("set_model_override"), OPERATOR_ONLY),
    Verb("set_reasoning_effort", _kb("set_reasoning_effort"), OPERATOR_ONLY),
)
VERBS: dict[str, Verb] = {v.name: v for v in _VERBS}


def _own_uid() -> int:
    """This process's uid; -1 where the platform has none (boundary mode refuses to start there)."""
    getuid = getattr(os, "getuid", None)
    return getuid() if getuid is not None else -1


# --- config ------------------------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class BoardServerConfig:
    operator_uids: frozenset[int]
    agent_uids: frozenset[int]
    allow_root: bool = False
    socket_path: Optional[str] = None
    socket_group: Optional[str] = None
    max_attachment_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES
    max_connections: int = DEFAULT_MAX_CONNECTIONS
    io_timeout_s: float = DEFAULT_IO_TIMEOUT_S
    # ``dispatch:`` settings (the ``kanban.*`` dispatcher keys); None: this server does not dispatch.
    dispatch: Optional[dict] = None

    def __post_init__(self):
        if not isinstance(self.allow_root, bool):
            raise ConfigError(f"allow_root must be true or false, not {self.allow_root!r}")
        overlap = self.operator_uids & self.agent_uids
        if overlap:
            raise ConfigError(f"uids {sorted(overlap)} are listed as both operator and agent")
        if 0 in self.operator_uids and not self.allow_root:
            raise ConfigError("uid 0 requires allow_root=true")
        if 0 in self.agent_uids:
            raise ConfigError("uid 0 cannot be an agent uid")
        if not self.operator_uids and not self.allow_root:
            raise ConfigError("no operator: set operator_uids (or allow_root)")
        for name in ("max_attachment_bytes", "max_connections"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ConfigError(f"{name} must be a positive integer, not {value!r}")
        if isinstance(self.io_timeout_s, bool) or not isinstance(self.io_timeout_s, (int, float)) \
                or not 0 < self.io_timeout_s <= 86400 * 365 or not math.isfinite(self.io_timeout_s):
            raise ConfigError(f"io_timeout_s must be finite, positive and at most one year, not {self.io_timeout_s!r}")
        if self.socket_group is not None and not isinstance(self.socket_group, str):
            raise ConfigError("socket_group must be a group name")
        if self.dispatch is not None and not isinstance(self.dispatch, dict):
            raise ConfigError("dispatch must be a mapping of dispatcher settings")
        if self.dispatch is not None:
            from hermes_cli.kanban_board_dispatch import validate_dispatch_settings
            problems = validate_dispatch_settings(self.dispatch)
            if problems:
                raise ConfigError("; ".join(problems))

    def principal_for(self, uid: Optional[int]) -> Optional[str]:
        if uid is None:
            return None
        if uid == 0:
            return OPERATOR if self.allow_root else None
        if uid in self.operator_uids:
            return OPERATOR
        if uid in self.agent_uids:
            return AGENT
        return None

    def frame_limit(self, principal: str) -> int:
        if principal == OPERATOR:
            return MAX_FRAME_BYTES
        return min(MAX_FRAME_BYTES, -(-self.max_attachment_bytes // 3) * 4 + AGENT_FRAME_OVERHEAD_BYTES)


def _uid_list(raw: Any, key: str) -> frozenset[int]:
    if raw is None:
        return frozenset()
    if not isinstance(raw, (list, tuple)):
        raise ConfigError(f"{key} must be a list")
    out = set()
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, str)):
            raise ConfigError(f"{key}: {item!r} is not a uid or user name")
        if isinstance(item, int):
            out.add(item)
            continue
        try:
            import pwd
            out.add(pwd.getpwnam(item).pw_uid)
        except (ImportError, KeyError):
            raise ConfigError(f"{key}: unknown user {item!r}") from None
    return frozenset(out)


def _trusted_directory(path: Path, *, strict_leaf: bool = False) -> int:
    """Walk from / using no-follow directory descriptors, pinning every ancestor.

    Only root-owned sticky ancestors (e.g. /tmp) may be writable by others;
    the socket's immediate parent must always be private to trusted accounts.
    """
    path = Path(os.path.abspath(path))
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        for index, part in enumerate(path.parts[1:]):
            leaf = index == len(path.parts) - 2
            link_st = os.stat(part, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(link_st.st_mode) and not leaf and link_st.st_uid == 0:
                # /var and /tmp are system symlinks on macOS. Validate the
                # resolved target's entire chain as well as the link's owner.
                target = Path(path.anchor).joinpath(*path.parts[1:index + 2]).resolve()
                next_fd = _trusted_directory(target)
            else:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                                  dir_fd=fd)
            os.close(fd)
            fd = next_fd
            st = os.fstat(fd)
            if st.st_uid not in (0, _own_uid()):
                raise ConfigError(f"{path}: untrusted directory ownership")
            sticky_root = st.st_uid == 0 and bool(st.st_mode & stat.S_ISVTX)
            if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and (
                    not sticky_root or (strict_leaf and leaf)):
                raise ConfigError(f"{path}: directory is group- or world-writable")
        return fd
    except BaseException:
        os.close(fd)
        raise


def load_config(path: Path) -> BoardServerConfig:
    path = Path(path)
    try:
        if os.name == "posix":
            parent_fd = _trusted_directory(path.parent)
            try:
                fd = os.open(path.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                             | getattr(os, "O_NONBLOCK", 0), dir_fd=parent_fd)
            finally:
                os.close(parent_fd)
            with os.fdopen(fd, "r", encoding="utf-8-sig") as config_file:
                st = os.fstat(config_file.fileno())
                if not stat.S_ISREG(st.st_mode):
                    raise ConfigError(f"{path}: config must be a regular file")
                if st.st_uid not in (0, _own_uid()):
                    raise ConfigError(f"{path}: untrusted config ownership")
                if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                    raise ConfigError(f"{path}: config is group- or world-writable")
                text = config_file.read()
        else:
            text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from None
    try:
        import hermes_yaml
        data = hermes_yaml.safe_load(text)
    except Exception as exc:  # any YAML (or JSON, which is YAML) parse failure
        raise ConfigError(f"{path}: not valid YAML: {exc}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping")
    known = {"operator_uids", "agent_uids", "allow_root", "socket_path", "socket_group",
             "max_attachment_bytes", "max_connections", "io_timeout_s", "dispatch"}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"{path}: unknown keys {sorted(unknown)}")
    return BoardServerConfig(
        operator_uids=_uid_list(data.get("operator_uids"), "operator_uids"),
        agent_uids=_uid_list(data.get("agent_uids"), "agent_uids"),
        allow_root=data.get("allow_root", False),
        socket_path=data.get("socket_path"),
        socket_group=data.get("socket_group"),
        max_attachment_bytes=data.get("max_attachment_bytes", DEFAULT_MAX_ATTACHMENT_BYTES),
        max_connections=data.get("max_connections", DEFAULT_MAX_CONNECTIONS),
        io_timeout_s=data.get("io_timeout_s", DEFAULT_IO_TIMEOUT_S),
        dispatch=_dispatch_settings(data.get("dispatch")),
    )


def _dispatch_settings(raw: Any) -> Optional[dict]:
    """``dispatch:`` absent or ``enabled: false`` -> None (no dispatcher); otherwise the settings."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("dispatch must be a mapping of dispatcher settings")
    settings = dict(raw)
    enabled = settings.pop("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"dispatch.enabled must be true or false, not {enabled!r}")
    from hermes_cli.kanban_board_dispatch import validate_dispatch_settings
    problems = validate_dispatch_settings(settings)
    if problems:
        raise ConfigError("; ".join(problems))
    return settings if enabled else None


# --- run tokens and actors ---------------------------------------------------------------------------

def ensure_tables(conn) -> None:
    from hermes_cli.kanban_db_connect import write_txn

    run_ended_sql = (
        "CREATE TRIGGER board_tokens_run_ended AFTER UPDATE OF ended_at ON task_runs "
        "WHEN OLD.ended_at IS NULL AND NEW.ended_at IS NOT NULL BEGIN "
        "INSERT INTO board_reporting_tokens (run_id, task_id, token_hash, expires_at) "
        f"SELECT run_id, task_id, token_hash, NEW.ended_at + {REPORTING_TOKEN_GRACE_SECONDS} "
        "FROM board_run_tokens WHERE run_id = NEW.id; "
        "DELETE FROM board_run_tokens WHERE run_id = NEW.id; END"
    )
    required = {
        ('table', 'board_run_tokens'), ('index', 'idx_board_run_tokens_hash'),
        ('table', 'board_reporting_tokens'), ('index', 'idx_board_reporting_tokens_hash'),
        ('table', 'board_event_actors'), ('trigger', 'board_tokens_run_deleted'),
        ('trigger', 'board_reporting_run_deleted'), ('trigger', 'board_tokens_run_ended'),
        ('trigger', 'board_actors_event_deleted'), ('table', 'board_server_meta'),
    }

    def current():
        schema = {(row[0], row[1]): row[2] for row in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'index', 'trigger')")}
        return (required <= schema.keys()
                and schema[('trigger', 'board_tokens_run_ended')] == run_ended_sql
                and conn.execute("SELECT 1 FROM board_server_meta "
                                 "WHERE key='reporting_tokens_rev' AND value='2'").fetchone() is not None)

    if current():
        return
    with write_txn(conn, allow_nested=True):
        # A concurrent initializer may have finished while we waited for the writer lock.
        if current():
            return
        for sql in _TABLES_SQL:
            conn.execute(sql)
        for sql in (
            "CREATE TRIGGER IF NOT EXISTS board_tokens_run_deleted AFTER DELETE ON task_runs BEGIN "
            "DELETE FROM board_run_tokens WHERE run_id = OLD.id; END",
            "CREATE TRIGGER IF NOT EXISTS board_reporting_run_deleted AFTER DELETE ON task_runs BEGIN "
            "DELETE FROM board_reporting_tokens WHERE run_id = OLD.id; END",
            "CREATE TRIGGER IF NOT EXISTS board_actors_event_deleted AFTER DELETE ON task_events BEGIN "
            "DELETE FROM board_event_actors WHERE event_id = OLD.id; END",
        ):
            conn.execute(sql)
        trigger = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' "
                               "AND name='board_tokens_run_ended'").fetchone()
        if trigger is None or trigger[0] != run_ended_sql:
            conn.execute("DROP TRIGGER IF EXISTS board_tokens_run_ended")
            conn.execute(run_ended_sql)
        conn.execute("DELETE FROM board_run_tokens WHERE run_id IN "
                     "(SELECT id FROM task_runs WHERE ended_at IS NOT NULL)")
        # The revision certifies that historical orphans were reconciled in this transaction.
        conn.execute("INSERT OR REPLACE INTO board_server_meta (key, value) "
                     "VALUES ('reporting_tokens_rev', '2')")


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def purge_reporting_tokens(conn) -> None:
    """GC also runs on local boards that have never enabled run tokens."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='board_reporting_tokens'").fetchone():
        conn.execute("DELETE FROM board_reporting_tokens WHERE expires_at < ?", (int(time.time()),))


def retire_reporting_token(conn, run_id: int) -> None:
    """A terminal result consumes only an ended run's reporting capability, in its transaction."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='board_reporting_tokens'").fetchone():
        conn.execute("DELETE FROM board_reporting_tokens WHERE run_id = ? AND EXISTS "
                     "(SELECT 1 FROM task_runs WHERE id = ? AND ended_at IS NOT NULL)", (run_id, run_id))


def issue_run_token(conn, task_id: str, run_id: int) -> str:
    """Mint the secret that lets one run's worker act as that run. Only the hash is stored; the caller
    (the server's dispatcher) hands the token to the worker on a pipe, never in argv or env."""
    from hermes_cli.kanban_db_connect import write_txn
    ensure_tables(conn)
    token = secrets.token_hex(32)
    with write_txn(conn):
        purge_reporting_tokens(conn)
        conn.execute(
            "INSERT OR REPLACE INTO board_run_tokens (run_id, task_id, token_hash, created_at) "
            "VALUES (?, ?, ?, ?)", (int(run_id), task_id, _hash_token(token), int(time.time())),
        )
    return token


def _current_run(conn, task_id: str) -> tuple[Optional[int], Optional[str]]:
    row = conn.execute("SELECT current_run_id, claim_lock FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        return None, None
    return (int(row[0]) if row[0] is not None else None), row[1]


def verify_run_token(conn, task_id: str, token: str) -> tuple[int, Optional[str]]:
    """The card's current run id (and claim lock) when ``token`` was minted for exactly that run."""
    ensure_tables(conn)
    run_id, claim_lock = _current_run(conn, task_id)
    if run_id is None:
        raise RunTokenError(f"run token refused: {task_id} has no current run")
    row = conn.execute(
        "SELECT task_id, token_hash FROM board_run_tokens WHERE run_id = ?", (run_id,),
    ).fetchone()
    if row is None or row[0] != task_id or not hmac.compare_digest(row[1], _hash_token(str(token))):
        raise RunTokenError(f"run token refused: it does not belong to {task_id}'s current run")
    return run_id, claim_lock


def verify_token_run(conn, task_id: str, token: str) -> tuple[int, Optional[str]]:
    """The run (current or ended) ``token`` was minted for, with its claim lock, when that run is
    ``task_id``'s. For the attempt's own after-the-fact events (its result after its verdict)."""
    ensure_tables(conn)
    purge_reporting_tokens(conn)
    token_hash = _hash_token(str(token))
    row = conn.execute(
        "SELECT t.run_id, t.task_id FROM board_run_tokens t JOIN task_runs r ON r.id = t.run_id "
        "WHERE t.token_hash = ? AND r.ended_at IS NULL "
        "UNION ALL SELECT run_id, task_id FROM board_reporting_tokens "
        "WHERE token_hash = ? AND expires_at >= ?",
        (token_hash, token_hash, int(time.time())),
    ).fetchone()
    if row is None or row[1] != task_id:
        raise RunTokenError(f"run token refused: it does not belong to a run of {task_id}")
    run = conn.execute("SELECT claim_lock FROM task_runs WHERE id = ? AND task_id = ?", (row[0], task_id)).fetchone()
    if run is None:
        raise RunTokenError(f"run token refused: its run of {task_id} no longer exists")
    return int(row[0]), run[0]


def _claimed_ttl(conn, task_id: str, run_id: int) -> Optional[int]:
    """The TTL the dispatcher claimed this run with (``claimed`` event: expires - created_at)."""
    row = conn.execute("SELECT payload, created_at FROM task_events WHERE task_id=? AND run_id=? AND kind='claimed' "
                       "ORDER BY id DESC LIMIT 1", (task_id, run_id)).fetchone()
    try:
        expires = json.loads(row[0]).get("expires") if row and row[0] else None
    except ValueError:
        return None
    if isinstance(expires, int) and row[1]:
        return max(1, expires - int(row[1]))
    return None


def _peer_identity(kind: str, pid: int) -> Any:
    if kind == "fingerprint":
        from hermes_cli.kanban_db_dispatch import UNVERIFIED_WORKER_FINGERPRINT, _process_fingerprint
        return _process_fingerprint(int(pid)) or UNVERIFIED_WORKER_FINGERPRINT
    if kind == "birth":
        try:
            import psutil
            from hermes_cli.process_identity import worker_birth
            return worker_birth(psutil.Process(int(pid)))
        except Exception:
            return None
    raise ValueError(kind)


def _bind_actor(conn, actor: str) -> None:
    """Attribute every event this connection writes from now on to ``actor``, in the writing txn."""
    for sql in _ACTOR_SQL:
        conn.execute(sql)
    conn.execute("DELETE FROM temp.board_actor_ctx")
    conn.execute("INSERT INTO temp.board_actor_ctx (actor) VALUES (?)", (actor,))


# --- wire --------------------------------------------------------------------------------------------

def to_wire(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return {"__bytes__": base64.b64encode(value).decode("ascii")}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        # Tagged so a client can rebuild the kernel's own type (kanban_board_route.rebuild_result).
        out = {f.name: to_wire(getattr(value, f.name)) for f in dataclasses.fields(value)}
        out["__dataclass__"] = type(value).__name__
        return out
    if isinstance(value, dict):
        return {str(k): to_wire(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_wire(v) for v in value]
    if hasattr(value, "keys") and hasattr(value, "__getitem__"):  # sqlite3.Row
        return {k: to_wire(value[k]) for k in value.keys()}
    if isinstance(value, Path):
        return str(value)
    return str(value)


def from_wire(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"__bytes__"}:
            try:
                return base64.b64decode(value["__bytes__"], validate=True)
            except (binascii.Error, TypeError, ValueError):
                raise BadRequest("malformed __bytes__ value") from None
        return {k: from_wire(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_wire(v) for v in value]
    return value


def send_frame(sock: socket.socket, obj: Any) -> None:
    data = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_FRAME_BYTES:
        raise BadRequest(f"frame of {len(data)} bytes exceeds {MAX_FRAME_BYTES}")
    sock.sendall(struct.pack(">I", len(data)) + data)


def _recv_exact(sock: socket.socket, n: int, *, deadline: Optional[float] = None) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout("frame deadline exceeded")
            sock.settimeout(remaining)
        chunk = sock.recv(min(n - len(buf), 1 << 20))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def recv_frame(sock: socket.socket, limit: int = MAX_FRAME_BYTES, *,
               timeout_s: Optional[float] = None) -> Optional[Any]:
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    head = _recv_exact(sock, 4, deadline=deadline)
    if head is None:
        return None
    (size,) = struct.unpack(">I", head)
    if size > limit:
        raise BadRequest(f"frame of {size} bytes exceeds this caller's limit of {limit}")
    body = _recv_exact(sock, size, deadline=deadline)
    if body is None:
        raise BadRequest("connection closed mid-frame")
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise BadRequest(f"frame is not valid JSON: {type(exc).__name__}") from None


def peer_uid(sock: socket.socket) -> Optional[int]:
    from hermes_cli.gateway_runtime_discovery import socket_peer_uid
    return socket_peer_uid(sock)


def peer_pid(sock: socket.socket) -> Optional[int]:
    """Process identity comes only from OS credentials, never request data."""
    try:
        if sys.platform.startswith("linux") and hasattr(socket, "SO_PEERCRED"):
            return struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                       struct.calcsize("3i")))[0]
        if sys.platform == "darwin":
            # Darwin's sys/un.h: SOL_LOCAL=0, LOCAL_PEERPID=2.
            return struct.unpack("i", sock.getsockopt(getattr(socket, "SOL_LOCAL", 0),
                                                       getattr(socket, "LOCAL_PEERPID", 2), 4))[0]
    except (OSError, struct.error):
        pass
    return None


# --- request handling --------------------------------------------------------------------------------

class BoardServer:
    """Policy and execution, independent of the socket loop (which only supplies the peer uid)."""

    def __init__(self, config: BoardServerConfig):
        self.config = config
        self._lock = threading.Lock()
        self._closed = False
        self._shutdown_requested = threading.Event()
        self._keepers: dict[str, sqlite3.Connection] = {}

    def _keep_open(self, db_path: Path) -> None:
        """Hold a connection on each board for the server's life: when the last one closes SQLite removes
        ``-wal``/``-shm``, and a read-only agent cannot recreate them."""
        key = str(db_path)
        if key in self._keepers:
            return
        keeper = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)
        keeper.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        self._keepers[key] = keeper

    def begin_shutdown(self) -> None:
        self._shutdown_requested.set()
        with self._lock:
            self._closed = True

    def close(self) -> None:
        self._shutdown_requested.set()
        with self._lock:
            self._closed = True
            for key, keeper in list(self._keepers.items()):
                try:
                    keeper.close()
                except sqlite3.Error:
                    logger.exception("board server: closing the keeper for %s failed", key)
            self._keepers.clear()

    def handle(self, uid: Optional[int], request: Any, peer_pid: Optional[int] = None) -> dict:
        try:
            return {"ok": True, "result": to_wire(self._handle(uid, request, peer_pid=peer_pid))}
        except Exception as exc:  # relayed to the caller; the server keeps serving
            if not isinstance(exc, (BoardServerError, ValueError, LookupError, TypeError, PermissionError)):
                verb = request.get("verb") if isinstance(request, dict) else "?"
                logger.exception("board server: %s failed", verb)
            return {"ok": False, "error": {"type": type(exc).__name__, "message": str(exc)}}

    def _resolve_board(self, board: Any) -> str:
        from hermes_cli import kanban_db as kb
        if board is not None and not isinstance(board, str):
            raise BadRequest("board must be a string")
        slug = kb._normalize_board_slug(board) if board else kb.get_current_board()
        if not kb.board_exists(slug):
            raise BadRequest(f"no such board: {slug}")
        return slug

    def _handle(self, uid: Optional[int], request: Any, peer_pid: Optional[int] = None) -> Any:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc
        principal = self.config.principal_for(uid)
        if principal is None:
            raise PolicyRefused(f"peer uid {uid} is not an operator or agent of this board")
        if not isinstance(request, dict):
            raise BadRequest("request must be a JSON object")
        if request.get("v") != PROTOCOL_VERSION:
            raise BadRequest(f"protocol version {request.get('v')!r} not supported")
        if request.get("verb") == "whoami":  # how the server sees the caller; touches no board
            return {"principal": principal, "uid": uid}
        verb = VERBS.get(str(request.get("verb")))
        if verb is None:
            raise BadRequest(f"unknown verb {request.get('verb')!r}")
        args = from_wire(request.get("args") or [])
        kwargs = from_wire(request.get("kwargs") or {})
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise BadRequest("args must be a list and kwargs an object")
        run_token = request.get("run_token")
        if run_token is not None and not isinstance(run_token, str):
            raise BadRequest("run_token must be a string")
        if principal == AGENT and verb.server_params:
            sent_server = set(verb.server_params) & set(kwargs)
            if sent_server:
                raise PolicyRefused(f"{verb.name}: {', '.join(sorted(sent_server))} come from the run token, "
                                    f"not from an agent")
        if principal == AGENT and verb.agent == OPERATOR_ONLY:
            raise PolicyRefused(f"{verb.name} needs the operator account (peer uid {uid} is an agent)")
        if principal == AGENT and verb.name == "promote_task":
            if "actor" in kwargs:
                raise PolicyRefused("promote_task: an agent may not name the actor")
            kwargs["actor"] = f"agent:{uid}"  # promote_task records it; the caller cannot choose it

        fn = verb.resolve()
        with self._lock:
            if self._closed or self._shutdown_requested.is_set():
                raise BoardServerError("board server is shutting down")
            # Validate path segments and JSON before even resolving board
            # paths or opening the database. The connection is bound below.
            bound = self._bind(fn, None, args, kwargs, "")
            for param in verb.task_params:
                if param in bound.arguments:
                    try:
                        kb._validate_task_id(bound.arguments[param])
                    except ValueError as exc:
                        raise BadRequest(str(exc)) from None
            self._validate_metadata(bound.arguments.get("metadata"))
            slug = self._resolve_board(request.get("board"))
            if "board" in bound.arguments:
                bound.arguments["board"] = slug
            with kb.scoped_current_board(slug):
                conn = kbc.connect(board=slug)
                try:
                    self._keep_open(kb.kanban_db_path(board=slug).resolve())
                    ensure_tables(conn)
                    bound = self._bind(fn, conn, args, kwargs, slug)
                    if principal == AGENT:
                        self._apply_agent_policy(verb, conn, bound, run_token, uid, peer_pid=peer_pid)
                    elif verb.name == "store_attachment_bytes":
                        self._cap_attachment(bound)
                    _bind_actor(conn, f"{principal}:{uid}")
                    if principal == AGENT:
                        before, after = self._authorization_guard(verb, conn, bound, run_token)
                        with kbc.write_txn_guard(conn, before, after):
                            return fn(*bound.args, **bound.kwargs)
                    return fn(*bound.args, **bound.kwargs)
                finally:
                    conn.close()

    @staticmethod
    def _bind(fn, conn, args, kwargs, slug: str) -> inspect.BoundArguments:
        bad = ALWAYS_DENIED_PARAMS & set(kwargs)
        if bad:
            raise BadRequest(f"parameter(s) {sorted(bad)} cannot be sent")
        signature = inspect.signature(fn)
        try:
            bound = signature.bind(conn, *args, **kwargs)
        except TypeError as exc:
            raise BadRequest(f"bad arguments: {exc}") from None
        positional_denied = ALWAYS_DENIED_PARAMS & (set(bound.arguments) - {"conn"})
        if positional_denied:
            raise BadRequest(f"parameter(s) {sorted(positional_denied)} cannot be sent")
        if "board" in signature.parameters:
            bound.arguments["board"] = slug  # the kernel resolves board paths from it
        for name in ("comment",):  # tuple-typed params arrive as JSON lists
            if isinstance(bound.arguments.get(name), list):
                bound.arguments[name] = tuple(bound.arguments[name])
        return bound

    @staticmethod
    def _validate_metadata(metadata) -> None:
        if metadata is None:
            return
        if not isinstance(metadata, dict):
            raise BadRequest("metadata must be a JSON object")

        def check_keys(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if not isinstance(key, str) or key.startswith("_"):
                        raise BadRequest("metadata cannot contain internal keys")
                    check_keys(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    check_keys(item)
        try:
            check_keys(metadata)
            json.dumps(metadata, allow_nan=False)
        except (TypeError, ValueError, RecursionError) as exc:
            raise BadRequest(f"metadata must be JSON-safe: {exc}") from None

    @staticmethod
    def _authorization_guard(verb, conn, bound, run_token):
        """Repeat authorization after each BEGIN IMMEDIATE, before any mutation.

        A successful lifecycle mutation can consume its own token. Subsequent
        housekeeping transactions may proceed only while the exact task rows
        still match the state left by this request's previous transaction.
        A successor claim or review transition invalidates that continuation.
        """
        from hermes_cli import kanban_db as kb
        tids = [bound.arguments[p] for p in verb.task_params if p in bound.arguments]
        tid = bound.arguments.get(verb.token_task_param or (verb.task_params[0] if tids else ""))
        run_param = ("run_id" if "run_id" in verb.server_params else
                     "expected_run_id" if verb.run_param == "claimer" else verb.run_param)
        original_run = bound.arguments.get(run_param) if run_token is not None else None
        consumed_state = None

        def snapshot():
            state = []
            for task_id in tids:
                row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                event_id = conn.execute("SELECT MAX(id) FROM task_events WHERE task_id = ?",
                                        (task_id,)).fetchone()[0]
                state.append((tuple(row) if row is not None else None, event_id))
            return state

        def before():
            if consumed_state is not None:
                if snapshot() != consumed_state:
                    raise RunTokenError(f"{verb.name}: task changed after this request ended its run")
                return
            if verb.agent == NOT_IN_REVIEW:
                if any(kb.in_review_phase(conn, t) for t in tids):
                    raise PolicyRefused(f"{verb.name}: task is in its review phase")
            if verb.agent in (RUN_BOUND, TOKEN_REQUIRED):
                if run_token is None:
                    if kb.in_review_phase(conn, tid):
                        raise RunTokenError(f"{verb.name}: task is in its review phase")
                else:
                    verify = verify_token_run if verb.token_any_run else verify_run_token
                    if verify(conn, tid, run_token)[0] != original_run:
                        raise RunTokenError(f"{verb.name}: token run changed")

        def after():
            nonlocal consumed_state
            # An after-verdict event may start with an ended run. Keep any subsequent
            # housekeeping fenced to this request's exact state, just as for a verdict.
            if consumed_state is not None or (original_run is not None and
                                              _current_run(conn, tid)[0] != original_run):
                consumed_state = snapshot()
        return before, after

    def _cap_attachment(self, bound: inspect.BoundArguments) -> None:
        cap = self.config.max_attachment_bytes
        requested = bound.arguments.get("max_bytes")
        if requested is not None and (isinstance(requested, bool) or not isinstance(requested, int)):
            raise BadRequest("store_attachment_bytes: max_bytes must be an integer")
        bound.arguments["max_bytes"] = cap if requested is None else min(requested, cap)
        if not isinstance(bound.arguments.get("data"), (bytes, bytearray)):
            raise BadRequest("store_attachment_bytes: data must be bytes")

    def _apply_agent_policy(self, verb: Verb, conn, bound: inspect.BoundArguments,
                            run_token: Optional[str], uid: int, peer_pid: Optional[int] = None) -> None:
        from hermes_cli import kanban_db as kb
        sent = set(bound.arguments) - {"conn", "board"}
        denied = sent & AGENT_DENIED_PARAMS
        if denied:
            raise PolicyRefused(
                f"{verb.name}: {', '.join(sorted(denied))} cannot be set by an agent (peer uid {uid}); "
                f"force needs the operator account")
        if verb.agent_allowed_params is not None:
            extra = sent - set(verb.task_params) - verb.agent_allowed_params
            if extra:
                raise PolicyRefused(f"{verb.name}: an agent may not set {', '.join(sorted(extra))}")

        task_ids = [str(bound.arguments[p]) for p in verb.task_params if bound.arguments.get(p) is not None]
        if verb.agent == NOT_IN_REVIEW:
            for tid in task_ids:
                if kb.in_review_phase(conn, tid):
                    raise PolicyRefused(
                        f"{verb.name}: {tid} is in its review phase; only the operator account can do this")

        if verb.agent in (RUN_BOUND, TOKEN_REQUIRED):
            token_task = verb.token_task_param or verb.task_params[0]
            tid = str(bound.arguments.get(token_task))
            if run_token is None:
                if verb.agent == TOKEN_REQUIRED:
                    raise RunTokenError(f"{verb.name} needs the run token of {tid}'s current run")
                if kb.in_review_phase(conn, tid):
                    raise RunTokenError(
                        f"{verb.name}: {tid} is in its review phase; only its review run (with the run "
                        f"token) or the operator account can act on it")
            else:
                verify = verify_token_run if verb.token_any_run else verify_run_token
                run_id, claim_lock = verify(conn, tid, run_token)
                if verb.server_params:
                    bound.arguments["run_id"], bound.arguments["claim_lock"] = run_id, claim_lock
                elif verb.run_param == "claimer":
                    bound.arguments["claimer"] = claim_lock
                    bound.arguments["expected_run_id"] = run_id
                    ttl = _claimed_ttl(conn, tid, run_id)  # the worker's own claim TTL, not the server's default
                    if ttl is not None:
                        bound.arguments["ttl_seconds"] = ttl
                elif verb.run_param == "run_id":
                    named = bound.arguments.get("run_id")
                    if isinstance(named, bool) or not isinstance(named, int) or named != run_id:
                        raise RunTokenError(f"{verb.name}: run {named!r} is not the token's run")
                else:
                    bound.arguments[verb.run_param] = run_id

        if verb.peer_pid_param is not None:
            # The board judges liveness by this pid: an agent can only name itself.
            named = bound.arguments.get(verb.peer_pid_param)
            if isinstance(peer_pid, bool) or not isinstance(peer_pid, int) or peer_pid <= 0:
                raise PolicyRefused(f"{verb.name}: pid must match the authenticated peer process")
            if named is not None and (isinstance(named, bool) or not isinstance(named, int) or named != peer_pid):
                raise PolicyRefused(f"{verb.name}: pid {named!r} is not the calling process (authenticated peer process {peer_pid})")
            bound.arguments[verb.peer_pid_param] = peer_pid
            for param, kind in verb.peer_identity:
                bound.arguments[param] = _peer_identity(kind, peer_pid)
        if verb.name == "record_task_failure":
            outcome = bound.arguments.get("outcome")
            if not isinstance(outcome, str) or outcome not in {
                    "iteration_limit", "crashed", "failed", "timed_out", "error"}:
                raise PolicyRefused("record_task_failure: unsupported worker failure outcome")
            extra = bound.arguments.get("event_payload_extra")
            if extra is not None:
                reserved = {"retry_status", "sticky", "infrastructure", "protocol_violations",
                            "protocol_violation_limit", "terminal_provider", "effective_limit",
                            "limit_source", "failures", "trigger_outcome"}
                if not isinstance(extra, dict) or any(
                        not isinstance(k, str) or k.startswith("_") or k in reserved
                        or not isinstance(v, (str, int, float, bool, type(None)))
                        for k, v in extra.items()):
                    raise PolicyRefused("record_task_failure: invalid or reserved event_payload_extra")
                try:
                    json.dumps(extra, allow_nan=False)
                except (TypeError, ValueError):
                    raise BadRequest("event_payload_extra must be JSON-safe") from None
            bound.arguments["release_claim"] = True
            bound.arguments["end_run"] = True

        if verb.name == "store_attachment_bytes":
            self._cap_attachment(bound)


# --- socket server -----------------------------------------------------------------------------------

def _error(type_name: str, message: str) -> dict:
    return {"ok": False, "error": {"type": type_name, "message": message}}


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock: socket.socket = self.request
        server = self.server
        board_server: BoardServer = server.board_server  # type: ignore[attr-defined]
        config = board_server.config
        # Credentials require no peer input, so untrusted/agent connections
        # never take the capacity reserved for the operator.
        sock.settimeout(config.io_timeout_s)
        try:
            uid = peer_uid(sock)
        except OSError:
            return
        principal = config.principal_for(uid)
        if principal is None:
            self._reply(sock, _error("PolicyRefused", f"peer uid {uid} is not an operator or agent of this board"))
            return
        agent_slot = principal == AGENT
        if agent_slot and not server.agent_slots.acquire(blocking=False):
            self._reply(sock, _error("BadRequest", "board server busy: too many connections"))
            return
        if not server.slots.acquire(blocking=False):
            if agent_slot:
                server.agent_slots.release()
            self._reply(sock, _error("BadRequest", "board server busy: too many connections"))
            return
        try:
            pid = peer_pid(sock)
            limit = config.frame_limit(principal)
            while not server.shutting_down:
                try:
                    request = recv_frame(sock, limit, timeout_s=config.io_timeout_s)
                except BadRequest as exc:
                    self._reply(sock, _error("BadRequest", str(exc)))
                    return
                except OSError:  # timeout, reset
                    return
                if request is None:
                    return
                sock.settimeout(config.io_timeout_s)
                if not self._reply(sock, board_server.handle(uid, request, peer_pid=pid)):
                    return
        finally:
            server.slots.release()
            if agent_slot:
                server.agent_slots.release()

    @staticmethod
    def _reply(sock: socket.socket, reply: dict) -> bool:
        try:
            try:
                send_frame(sock, reply)
            except BadRequest as exc:  # the result itself is too large to send
                send_frame(sock, _error("BadRequest", f"reply not sent: {exc}"))
            return True
        except OSError:
            return False


if hasattr(socketserver, "UnixStreamServer"):
    class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        allow_reuse_address = False

        def __init__(self, *args, **kwargs):
            self.lifecycle_lock = threading.Lock()
            self.active_sockets = set()
            self.active_threads = set()
            self.shutting_down = False
            super().__init__(*args, **kwargs)

        def process_request(self, request, client_address):
            with self.lifecycle_lock:
                if self.shutting_down:
                    self.shutdown_request(request)
                    return
                thread = threading.Thread(target=self.process_request_thread,
                                          args=(request, client_address), daemon=True)
                self.active_sockets.add(request)
                self.active_threads.add(thread)
                try:
                    thread.start()
                except BaseException:
                    self.active_sockets.discard(request)
                    self.active_threads.discard(thread)
                    self.shutdown_request(request)
                    raise

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                with self.lifecycle_lock:
                    self.active_sockets.discard(request)
                    self.active_threads.discard(threading.current_thread())

        def shutdown(self):
            with self.lifecycle_lock:
                self.shutting_down = True
            self.board_server.begin_shutdown()
            super().shutdown()

        def drain(self, timeout_s):
            with self.lifecycle_lock:
                self.shutting_down = True
                sockets = list(self.active_sockets)
                threads = list(self.active_threads)
            self.board_server.begin_shutdown()
            for sock in sockets:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                sock.close()
            deadline = time.monotonic() + timeout_s
            for thread in threads:
                thread.join(max(0, deadline - time.monotonic()))
            # close() also takes the execution lock: even a long kernel operation
            # that outlives the bounded join must finish before its keeper closes.
            self.board_server.close()


def _agent_gids(agent_uids: frozenset[int]) -> set[int]:
    """Groups an agent account is in (primary and supplementary), as far as the host can tell."""
    gids: set[int] = set()
    try:
        import grp
        import pwd
    except ImportError:
        return gids
    names = set()
    for uid in agent_uids:
        try:
            entry = pwd.getpwuid(uid)
        except KeyError:
            continue
        gids.add(entry.pw_gid)
        names.add(entry.pw_name)
    for group in grp.getgrall():
        if names & set(group.gr_mem):
            gids.add(group.gr_gid)
    return gids


def _posix_acl_access(path_or_fd: str | Path | int) -> Optional[bytes]:
    if not hasattr(os, "getxattr"):
        return None
    try:
        if isinstance(path_or_fd, int):
            return os.getxattr(path_or_fd, "system.posix_acl_access")
        return os.getxattr(path_or_fd, "system.posix_acl_access", follow_symlinks=False)
    except OSError as exc:
        absent = {getattr(errno, name, None) for name in ("ENODATA", "EOPNOTSUPP", "ENOSYS", "ENOTSUP")}
        if exc.errno is not None and exc.errno in absent:
            return None
        raise ConfigError(f"cannot inspect POSIX ACL for {path_or_fd}: {exc}") from exc


def _posix_acl_agent_writable(path_or_fd: str | Path | int, st: os.stat_result,
                              agent_uids: frozenset[int], agent_gids: set[int], *,
                              acl: Optional[bytes] = None) -> bool:
    """Evaluate Linux access ACLs with their mask; absent ACLs grant no additional access.

    The caller may supply an already-read ACL to keep the ACL/mode fallback decision atomic
    with respect to that read (group mode bits represent the mask when an ACL is present).
    """
    if acl is None:
        acl = _posix_acl_access(path_or_fd)
    if acl is None:
        return False
    if len(acl) < 4 or (len(acl) - 4) % 8 or struct.unpack_from("<I", acl)[0] != 2:
        raise ConfigError(f"unrecognized POSIX ACL format for {path_or_fd}")
    entries = list(struct.iter_unpack("<HHI", acl[4:]))
    tags = {0x01, 0x02, 0x04, 0x08, 0x10, 0x20}
    if not entries or any(tag not in tags or perm & ~0x07
                          or (tag in {0x01, 0x04, 0x10, 0x20} and identity != 0xFFFFFFFF)
                          for tag, perm, identity in entries):
        raise ConfigError(f"unrecognized POSIX ACL format for {path_or_fd}")
    masks = [perm for tag, perm, _ in entries if tag == 0x10]
    if len(masks) > 1 or any(sum(tag == required for tag, _, _ in entries) != 1
                             for required in (0x01, 0x04, 0x20)):
        raise ConfigError(f"unrecognized POSIX ACL format for {path_or_fd}")
    for named_tag in (0x02, 0x08):
        identities = [identity for tag, _, identity in entries if tag == named_tag]
        if identities and (len(masks) != 1 or 0xFFFFFFFF in identities
                           or len(set(identities)) != len(identities)):
            raise ConfigError(f"unrecognized POSIX ACL format for {path_or_fd}")
    mask = masks[0] if masks else 0x07
    for tag, perm, identity in entries:
        if tag == 0x20 and perm & 0x02:
            return True
        if (tag == 0x02 and identity in agent_uids
                or tag == 0x08 and identity in agent_gids
                or tag == 0x04 and st.st_gid in agent_gids) and perm & mask & 0x02:
            return True
    return False


def check_not_agent_writable(path: Path | str, config: BoardServerConfig, *,
                             _gids: Optional[set[int]] = None) -> None:
    """Refuse a board location an agent account could replace or redirect.

    The path is walked as given (the server keeps using it unresolved), component by component with
    ``lstat``: no component may be owned by an agent account, and no symlink may sit in a directory an
    agent can write. Every directory above the location may be agent- or world-writable only with the
    sticky bit, and only when the next component exists and is not the agent's; the location itself (or,
    when it does not exist yet, the directory that will hold it) must not be writable by an agent at all."""
    agent_gids = _agent_gids(config.agent_uids) if _gids is None else _gids

    def agent_writable(node: Path, st: os.stat_result) -> bool:
        acl = _posix_acl_access(node)
        if acl is not None:
            return _posix_acl_agent_writable(node, st, config.agent_uids, agent_gids, acl=acl)
        return bool(st.st_mode & stat.S_IWOTH) or bool(st.st_mode & stat.S_IWGRP and st.st_gid in agent_gids)

    def validate(node: Path, st: os.stat_result, *, leaf: bool) -> None:
        if st.st_uid in config.agent_uids:
            raise ConfigError(f"{node} is owned by an agent account; the board must not live under it")
        if agent_writable(node, st) and (leaf or not stat.S_ISDIR(st.st_mode) or not st.st_mode & stat.S_ISVTX):
            raise ConfigError(f"{node} is writable by an agent account (or by everyone)")

    # Never abspath/resolve before inspection: a link followed by '..' must visit the link's target.
    raw = os.fspath(path)
    if not os.path.isabs(raw):
        raw = os.getcwd() + os.sep + raw
    pending = deque(part for part in raw.split(os.sep) if part)
    current = Path(os.sep)
    expansions = 0
    try:
        st = os.lstat(current)
        validate(current, st, leaf=not pending)
        while pending:
            part = pending.popleft()
            if not stat.S_ISDIR(st.st_mode):
                raise ConfigError(f"{current} is not a directory")
            if part in (".", ".."):
                if part == "..":
                    current = current.parent
                st = os.lstat(current)
                validate(current, st, leaf=not pending)
                continue
            candidate = current / part
            try:
                candidate_st = os.lstat(candidate)
            except FileNotFoundError:
                if st.st_uid in config.agent_uids or agent_writable(current, st):
                    raise ConfigError(f"{current} would hold {path} and an agent account can write it")
                if ".." in pending:
                    raise ConfigError(f"cannot validate '..' beyond missing board location {candidate}")
                return
            if candidate_st.st_uid in config.agent_uids:
                raise ConfigError(f"{candidate} is owned by an agent account; the board must not live under it")
            if stat.S_ISLNK(candidate_st.st_mode):
                if agent_writable(current, st):
                    raise ConfigError(f"{candidate} is a symlink in a directory an agent account can write")
                expansions += 1
                if expansions > 40:
                    raise ConfigError(f"too many symlink expansions for {path}")
                target = os.readlink(candidate)
                pending.extendleft(reversed([p for p in target.split(os.sep) if p]))
                if os.path.isabs(target):
                    current = Path(os.sep)
                    st = os.lstat(current)
                    validate(current, st, leaf=not pending)
            else:
                current, st = candidate, candidate_st
                validate(current, st, leaf=not pending)
        validate(current, st, leaf=True)
    except OSError as exc:
        raise ConfigError(f"cannot inspect board location {path}: {exc}") from exc


def check_board_locations(config: BoardServerConfig) -> None:
    """The kanban root and this server's own home (its config and hooks) must be beyond any agent."""
    from hermes_cli import kanban_db as kb
    from hermes_constants import get_hermes_home
    gids = _agent_gids(config.agent_uids)
    check_not_agent_writable(kb.kanban_home(), config, _gids=gids)
    check_not_agent_writable(Path(get_hermes_home()), config, _gids=gids)
    kanban_dir = kb.kanban_home() / "kanban"
    home = kanban_dir / ".worker-client-home"
    lock = kanban_dir / ".dispatcher.lock"
    for node in (kanban_dir, home, home / "tmp", lock):
        try:
            st = os.lstat(node)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ConfigError(f"cannot inspect dispatcher control path {node}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ConfigError(f"{node}: dispatcher control paths must not be symlinks")
        if node == lock:
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise ConfigError(f"{node}: dispatcher lock must be a single-link regular file")
        elif not stat.S_ISDIR(st.st_mode):
            raise ConfigError(f"{node}: dispatcher control path must be a directory")
        check_not_agent_writable(node, config, _gids=gids)


def _check_environment() -> None:
    if os.name != "posix" or not hasattr(socketserver, "UnixStreamServer"):
        raise ConfigError("the kanban board server needs Unix sockets with peer credentials (POSIX only)")
    pinned = [name for name in REFUSED_ENV_PINS if os.environ.get(name)]
    if pinned:
        raise ConfigError(f"unset {', '.join(pinned)}: the board server resolves boards itself")


def _prepare_socket_path(path: Path, *, dir_fd: Optional[int] = None) -> None:
    """Validate the parent; remove a stale socket only under serve's lifetime lock."""
    if dir_fd is None:
        try:
            fd = _trusted_directory(path.parent, strict_leaf=True)
        except OSError as exc:
            raise ConfigError(f"unsafe socket directory: {exc}") from None
        try:
            try:
                existing = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != _own_uid():
                raise ConfigError(f"{path} exists and is not this account's socket")
        finally:
            os.close(fd)
        return  # Validation alone never unlinks without serve's singleton lock.
    try:
        existing = os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != _own_uid():
        raise ConfigError(f"{path} exists and is not this account's socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        try:
            probe.connect(str(path))
        except (ConnectionRefusedError, FileNotFoundError):
            pass
        except OSError as exc:
            raise ConfigError(f"cannot establish that {path} is a stale socket: {exc}") from None
        else:
            raise ConfigError(f"another board server instance is already running for {path}")
    current = os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
    if (current.st_dev, current.st_ino) != (existing.st_dev, existing.st_ino):
        raise ConfigError("socket changed during startup")
    os.unlink(path.name, dir_fd=dir_fd)


def _unlink_socket_if_same(dir_fd: int, name: str, identity: tuple[int, int]) -> None:
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if stat.S_ISSOCK(st.st_mode) and (st.st_dev, st.st_ino) == identity:
            os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass


def _set_socket_permissions(dir_fd: int, name: str, identity: tuple[int, int], gid: int) -> None:
    """Change permissions on the bound inode without following a replacement link."""
    if sys.platform.startswith("linux"):
        fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=dir_fd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISSOCK(st.st_mode) or (st.st_dev, st.st_ino) != identity:
                raise ConfigError("bound socket was replaced")
            pinned = f"/proc/self/fd/{fd}"
            if gid != -1:
                os.chown(pinned, -1, gid)
            os.chmod(pinned, 0o660)
        finally:
            os.close(fd)
    else:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if not stat.S_ISSOCK(st.st_mode) or (st.st_dev, st.st_ino) != identity:
            raise ConfigError("bound socket was replaced")
        if gid != -1:
            os.chown(name, -1, gid, dir_fd=dir_fd, follow_symlinks=False)
        os.chmod(name, 0o660, dir_fd=dir_fd, follow_symlinks=False)


def serve(config: BoardServerConfig, socket_path: Path, *, ready: Optional[threading.Event] = None,
          server_box: Optional[list] = None) -> None:
    """Bind a singleton socket and drain requests before closing DB keepers."""
    _check_environment()
    if config.principal_for(_own_uid()) == AGENT:
        raise ConfigError("the board server must not run as an agent uid")
    check_board_locations(config)
    import fcntl
    gid = -1
    if config.socket_group:
        import grp
        try:
            gid = grp.getgrnam(config.socket_group).gr_gid
        except KeyError:
            raise ConfigError(f"unknown socket_group {config.socket_group!r}") from None
    socket_path = Path(os.path.abspath(socket_path))
    dir_fd = lock_fd = None
    srv = None
    dispatcher = None
    identity = None
    try:
        try:
            dir_fd = _trusted_directory(socket_path.parent, strict_leaf=True)
            lock_fd = os.open(socket_path.name + ".lock",
                              os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                              0o600, dir_fd=dir_fd)
            lock_st = os.fstat(lock_fd)
            if (not stat.S_ISREG(lock_st.st_mode) or lock_st.st_uid != _own_uid()
                    or lock_st.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or lock_st.st_nlink != 1):
                raise ConfigError("unsafe board server lock file")
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ConfigError("another board server instance is already running for this socket") from None
            _prepare_socket_path(socket_path, dir_fd=dir_fd)
        except OSError as exc:
            raise ConfigError(f"unsafe socket path: {exc}") from None
        # Linux can bind through the pinned descriptor. On other POSIX hosts
        # all ancestors are trusted and no-follow validated above.
        bind_path = (f"/proc/self/fd/{dir_fd}/{socket_path.name}"
                     if sys.platform.startswith("linux") else str(socket_path))
        old_umask = os.umask(0o177)
        try:
            srv = _UnixServer(bind_path, _Handler)
        finally:
            os.umask(old_umask)
        st = os.stat(socket_path.name, dir_fd=dir_fd, follow_symlinks=False)
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != _own_uid():
            raise ConfigError("bound socket was replaced")
        identity = (st.st_dev, st.st_ino)
        _set_socket_permissions(dir_fd, socket_path.name, identity, gid)
        srv.board_server = BoardServer(config)
        srv.slots = threading.BoundedSemaphore(config.max_connections)
        reserved = max(1, min(4, config.max_connections // 4)) if config.max_connections >= 2 else 0
        srv.agent_slots = threading.BoundedSemaphore(config.max_connections - reserved)
        if config.dispatch is not None:
            from hermes_cli.kanban_board_dispatch import BoardDispatcher
            dispatcher = BoardDispatcher(config.dispatch, agent_uids=config.agent_uids)
            dispatcher.start()
        srv.dispatcher = dispatcher  # type: ignore[attr-defined]
        if server_box is not None:
            server_box.append(srv)
        if ready is not None:
            ready.set()
        try:
            srv.serve_forever(poll_interval=0.05)
        finally:
            if dispatcher is not None:
                dispatcher.shutdown()
    finally:
        try:
            if srv is not None:
                try:
                    if hasattr(srv, "board_server"):
                        srv.drain(min(5.0, config.io_timeout_s))
                finally:
                    srv.server_close()
        finally:
            try:
                if identity is not None:
                    _unlink_socket_if_same(dir_fd, socket_path.name, identity)
            finally:
                # Keep the lock pathname: removing it would let two processes
                # flock different inodes for the same socket.
                if lock_fd is not None:
                    os.close(lock_fd)
                if dir_fd is not None:
                    os.close(dir_fd)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hermes_cli.kanban_board_server")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--socket", type=Path, default=None)
    ns = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        config = load_config(ns.config)
        check_board_locations(config)
        socket_path = ns.socket or (Path(config.socket_path) if config.socket_path else None)
        if socket_path is None:
            raise ConfigError("no socket path: pass --socket or set socket_path")
        serve(config, socket_path)
    except ConfigError as exc:
        print(f"kanban board server: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
