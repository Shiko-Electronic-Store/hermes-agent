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
import dataclasses
import hashlib
import hmac
import inspect
import json
import logging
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
OPERATOR = "operator"
AGENT = "agent"
# Path pins a worker gets; the server resolves boards itself and must not inherit any of them.
REFUSED_ENV_PINS = ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT",
                    "HERMES_KANBAN_ATTACHMENTS_ROOT")

_TABLES_SQL = (
    "CREATE TABLE IF NOT EXISTS board_run_tokens ("
    " run_id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, token_hash TEXT NOT NULL,"
    " created_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS board_event_actors ("
    " event_id INTEGER PRIMARY KEY, actor TEXT NOT NULL)",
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
    # Param that names the card whose run the token must match (defaults to the first task param).
    token_task_param: Optional[str] = None
    # Agent may pass only these (on top of the task params), when set.
    agent_allowed_params: Optional[frozenset[str]] = None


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
    Verb("adopt_worker_pid", _kbd("adopt_worker_pid"), TOKEN_REQUIRED, run_param="run_id"),
    Verb("record_task_failure", _kbd("_record_task_failure"), TOKEN_REQUIRED, run_param="expected_run_id",
         agent_allowed_params=frozenset({"error", "outcome", "release_claim", "end_run",
                                         "event_payload_extra"})),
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
    # People only.
    Verb("delete_attachment", _kb("delete_attachment"), OPERATOR_ONLY, task_params=()),
    Verb("set_model_override", _kb("set_model_override"), OPERATOR_ONLY),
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

    def __post_init__(self):
        if not isinstance(self.allow_root, bool):
            raise ConfigError(f"allow_root must be true or false, not {self.allow_root!r}")
        overlap = self.operator_uids & self.agent_uids
        if overlap:
            raise ConfigError(f"uids {sorted(overlap)} are listed as both operator and agent")
        if 0 in self.agent_uids:
            raise ConfigError("uid 0 cannot be an agent uid")
        if not self.operator_uids and not self.allow_root:
            raise ConfigError("no operator: set operator_uids (or allow_root)")
        for name in ("max_attachment_bytes", "max_connections"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ConfigError(f"{name} must be a positive integer, not {value!r}")
        if isinstance(self.io_timeout_s, bool) or not isinstance(self.io_timeout_s, (int, float)) \
                or self.io_timeout_s <= 0:
            raise ConfigError(f"io_timeout_s must be a positive number, not {self.io_timeout_s!r}")
        if self.socket_group is not None and not isinstance(self.socket_group, str):
            raise ConfigError("socket_group must be a group name")

    def principal_for(self, uid: Optional[int]) -> Optional[str]:
        if uid is None:
            return None
        if uid in self.operator_uids or (uid == 0 and self.allow_root):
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


def _check_config_file_is_trusted(path: Path) -> None:
    """The config names who may use force: it must be writable only by root or this server's account."""
    st = path.stat()
    if os.name != "posix":
        return
    if st.st_uid not in (0, _own_uid()):
        raise ConfigError(f"{path} is owned by uid {st.st_uid}; it must be owned by root or this account")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise ConfigError(f"{path} is group- or world-writable")


def load_config(path: Path) -> BoardServerConfig:
    path = Path(path)
    try:
        _check_config_file_is_trusted(path)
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
             "max_attachment_bytes", "max_connections", "io_timeout_s"}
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
    )


# --- run tokens and actors ---------------------------------------------------------------------------

def ensure_tables(conn) -> None:
    for sql in _TABLES_SQL:
        conn.execute(sql)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_run_token(conn, task_id: str, run_id: int) -> str:
    """Mint the secret that lets one run's worker act as that run. Only the hash is stored; the caller
    (the server's dispatcher) hands the token to the worker on a pipe, never in argv or env."""
    from hermes_cli.kanban_db_connect import write_txn
    ensure_tables(conn)
    token = secrets.token_hex(32)
    with write_txn(conn):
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


def _recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(n - len(buf), 1 << 20))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def recv_frame(sock: socket.socket, limit: int = MAX_FRAME_BYTES) -> Optional[Any]:
    head = _recv_exact(sock, 4)
    if head is None:
        return None
    (size,) = struct.unpack(">I", head)
    if size > limit:
        raise BadRequest(f"frame of {size} bytes exceeds this caller's limit of {limit}")
    body = _recv_exact(sock, size)
    if body is None:
        raise BadRequest("connection closed mid-frame")
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise BadRequest(f"frame is not valid JSON: {type(exc).__name__}") from None


def peer_uid(sock: socket.socket) -> Optional[int]:
    from hermes_cli.gateway_runtime_discovery import socket_peer_uid
    return socket_peer_uid(sock)


# --- request handling --------------------------------------------------------------------------------

class BoardServer:
    """Policy and execution, independent of the socket loop (which only supplies the peer uid)."""

    def __init__(self, config: BoardServerConfig):
        self.config = config
        self._lock = threading.Lock()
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

    def close(self) -> None:
        with self._lock:
            for key, keeper in list(self._keepers.items()):
                try:
                    keeper.close()
                except sqlite3.Error:
                    logger.exception("board server: closing the keeper for %s failed", key)
            self._keepers.clear()

    def handle(self, uid: Optional[int], request: Any) -> dict:
        try:
            return {"ok": True, "result": to_wire(self._handle(uid, request))}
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

    def _handle(self, uid: Optional[int], request: Any) -> Any:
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
        if principal == AGENT and verb.agent == OPERATOR_ONLY:
            raise PolicyRefused(f"{verb.name} needs the operator account (peer uid {uid} is an agent)")
        if principal == AGENT and verb.name == "promote_task":
            if "actor" in kwargs:
                raise PolicyRefused("promote_task: an agent may not name the actor")
            kwargs["actor"] = f"agent:{uid}"  # promote_task records it; the caller cannot choose it

        fn = verb.resolve()
        with self._lock:
            slug = self._resolve_board(request.get("board"))
            with kb.scoped_current_board(slug):
                conn = kbc.connect(board=slug)
                try:
                    self._keep_open(kb.kanban_db_path(board=slug).resolve())
                    ensure_tables(conn)
                    bound = self._bind(fn, conn, args, kwargs, slug)
                    if principal == AGENT:
                        self._apply_agent_policy(verb, conn, bound, run_token, uid)
                    elif verb.name == "store_attachment_bytes":
                        self._cap_attachment(bound)
                    _bind_actor(conn, f"{principal}:{uid}")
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

    def _cap_attachment(self, bound: inspect.BoundArguments) -> None:
        cap = self.config.max_attachment_bytes
        requested = bound.arguments.get("max_bytes")
        if requested is not None and (isinstance(requested, bool) or not isinstance(requested, int)):
            raise BadRequest("store_attachment_bytes: max_bytes must be an integer")
        bound.arguments["max_bytes"] = cap if requested is None else min(requested, cap)
        if not isinstance(bound.arguments.get("data"), (bytes, bytearray)):
            raise BadRequest("store_attachment_bytes: data must be bytes")

    def _apply_agent_policy(self, verb: Verb, conn, bound: inspect.BoundArguments,
                            run_token: Optional[str], uid: int) -> None:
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
                run_id, claim_lock = verify_run_token(conn, tid, run_token)
                if verb.run_param == "claimer":
                    bound.arguments["claimer"] = claim_lock
                elif verb.run_param == "run_id":
                    named = bound.arguments.get("run_id")
                    if isinstance(named, bool) or not isinstance(named, int) or named != run_id:
                        raise RunTokenError(f"{verb.name}: run {named!r} is not the token's run")
                else:
                    bound.arguments[verb.run_param] = run_id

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
        if not server.slots.acquire(blocking=False):  # type: ignore[attr-defined]
            self._reply(sock, _error("BadRequest", "board server busy: too many connections"))
            return
        try:
            sock.settimeout(config.io_timeout_s)
            try:
                uid = peer_uid(sock)
            except OSError:
                return
            principal = config.principal_for(uid)
            if principal is None:  # refused before anything it sends is read
                self._reply(sock, _error("PolicyRefused", f"peer uid {uid} is not an operator or agent of this board"))
                return
            limit = config.frame_limit(principal)
            while True:
                try:
                    request = recv_frame(sock, limit)
                except BadRequest as exc:
                    self._reply(sock, _error("BadRequest", str(exc)))
                    return
                except OSError:  # timeout, reset
                    return
                if request is None:
                    return
                if not self._reply(sock, board_server.handle(uid, request)):
                    return
        finally:
            server.slots.release()  # type: ignore[attr-defined]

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


class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False


def _check_environment() -> None:
    if os.name != "posix":
        raise ConfigError("the kanban board server needs Unix sockets with peer credentials (POSIX only)")
    pinned = [name for name in REFUSED_ENV_PINS if os.environ.get(name)]
    if pinned:
        raise ConfigError(f"unset {', '.join(pinned)}: the board server resolves boards itself")


def _prepare_socket_path(path: Path) -> None:
    parent = path.parent
    st = parent.stat()
    if st.st_uid not in (0, _own_uid()):
        raise ConfigError(f"{parent} is owned by uid {st.st_uid}, not this account or root")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise ConfigError(f"{parent} is group- or world-writable; another account could replace the socket")
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != _own_uid():
        raise ConfigError(f"{path} exists and is not this account's socket")
    path.unlink()


def serve(config: BoardServerConfig, socket_path: Path, *, ready: Optional[threading.Event] = None,
          server_box: Optional[list] = None) -> None:
    """Bind ``socket_path`` (mode 0660, group ``socket_group`` when set) and serve until shut down."""
    _check_environment()
    if config.principal_for(_own_uid()) == AGENT:
        raise ConfigError("the board server must not run as an agent uid")
    gid = -1
    if config.socket_group:
        import grp
        try:
            gid = grp.getgrnam(config.socket_group).gr_gid
        except KeyError:
            raise ConfigError(f"unknown socket_group {config.socket_group!r}") from None
    socket_path = Path(socket_path)
    _prepare_socket_path(socket_path)
    old_umask = os.umask(0o177)  # owner-only until the group and mode are set below
    try:
        srv = _UnixServer(str(socket_path), _Handler)
    finally:
        os.umask(old_umask)
    try:
        if gid != -1:
            os.chown(socket_path, -1, gid)
        os.chmod(socket_path, 0o660)
        srv.board_server = BoardServer(config)  # type: ignore[attr-defined]
        srv.slots = threading.BoundedSemaphore(config.max_connections)  # type: ignore[attr-defined]
        if server_box is not None:
            server_box.append(srv)
        if ready is not None:
            ready.set()
        try:
            srv.serve_forever()
        finally:
            srv.board_server.close()  # type: ignore[attr-defined]
    finally:
        srv.server_close()
        try:
            socket_path.unlink()
        except FileNotFoundError:
            pass


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hermes_cli.kanban_board_server")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--socket", type=Path, default=None)
    ns = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        config = load_config(ns.config)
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
