"""Kanban board server: the one writer of the board DB when agents run as their own OS user.

Boundary mode (opt-in, POSIX only). The board's files belong to the server's account; agents keep a
read-only view of the DB file (a ``?mode=ro`` WAL reader needs no write access while this process keeps a
connection open) and send every write here over a Unix socket. Who is asking is never taken from the
request: the kernel reports the peer uid of the connection (``SO_PEERCRED`` / ``getpeereid``), and the
config maps it to a principal.

* ``operator`` -- a person's uid listed in ``operator_uids``. Any registered verb, ``force`` included.
* ``agent`` -- a uid listed in ``agent_uids`` (the gateway, its managed workers and their shells). Never
  ``force``; never a caller-supplied run id. A run-bound verb (one that can end a run) runs as the owning
  run only when the request carries that run's token, which this server minted at claim time and stores
  only as a hash (``board_run_tokens``); ``expected_run_id`` is then derived here. Without a token the verb
  runs run-less, where the kernel's own fences (``LiveClaimError``, ``ReviewApprovalError``) apply. Verbs
  with no kernel fence that can move a card out of its review phase or release its children are refused
  while ``in_review_phase`` holds.
* anything else -- refused.

Claims (``claim_task``, ``claim_review_task``) are not registered verbs: a claim yields a run that can
approve a review, so only the server's own dispatcher issues them (:func:`issue_run_token`).

Every event a verb writes is attributed to the authenticated caller in ``board_event_actors``.

Wire format: a 4-byte big-endian length, then a UTF-8 JSON object, both ways. Request
``{"verb", "args", "kwargs", "board", "run_token"}``; reply ``{"ok": true, "result"}`` or
``{"ok": false, "error": {"type", "message"}}``. ``bytes`` travel as ``{"__bytes__": <base64>}``.

Run with ``python -m hermes_cli.kanban_board_server --config /etc/hermes/board-server.yaml``.
"""
from __future__ import annotations

import argparse
import base64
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
DEFAULT_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
OPERATOR = "operator"
AGENT = "agent"

_TABLES_SQL = (
    "CREATE TABLE IF NOT EXISTS board_run_tokens ("
    " run_id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, token_hash TEXT NOT NULL,"
    " created_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS board_event_actors ("
    " event_id INTEGER PRIMARY KEY, actor TEXT NOT NULL)",
)

# Parameters an agent may never pass, whatever the verb: the override itself, a run identity the server
# derives from the token, process control, and knobs that would change the kernel's own bookkeeping.
AGENT_DENIED_PARAMS = frozenset({
    "force", "expected_run_id", "expected_child_run_id", "signal_fn", "claimer", "ttl_seconds",
    "spawning", "force_trip", "failure_limit", "infrastructure", "fire_lifecycle_hook",
})
# Never accepted from anyone: not representable on the wire, and the server's defaults apply.
ALWAYS_DENIED_PARAMS = frozenset({"signal_fn", "conn"})


class BoardServerError(Exception):
    """Base for refusals this server raises itself (as opposed to kernel errors it relays)."""


class PolicyRefused(BoardServerError, PermissionError):
    """The caller's principal may not do this."""


class RunTokenError(PolicyRefused):
    """A run token was required, or did not belong to the card's current run."""


class BadRequest(BoardServerError, ValueError):
    """Malformed request: unknown verb, wrong arguments, bad framing."""


class ConfigError(BoardServerError):
    """The server config is unsafe or inconsistent."""


# --- verb registry -----------------------------------------------------------------------------------

ALLOW = "allow"            # agent may call it (denied params still apply)
RUN_BOUND = "run_bound"    # agent: token optional; with a token the run id is derived from it
TOKEN_REQUIRED = "token"   # agent: a valid token for the card's current run is mandatory
NOT_IN_REVIEW = "not_in_review"  # agent: refused while any named card is in its review phase
OPERATOR_ONLY = "operator_only"


@dataclasses.dataclass(frozen=True)
class Verb:
    name: str
    resolve: Callable[[], Callable[..., Any]]
    agent: str
    task_params: tuple[str, ...] = ("task_id",)
    # Where the derived run id goes (RUN_BOUND / TOKEN_REQUIRED); None = the verb has no run parameter.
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

    def __post_init__(self):
        overlap = self.operator_uids & self.agent_uids
        if overlap:
            raise ConfigError(f"uids {sorted(overlap)} are listed as both operator and agent")
        if 0 in self.agent_uids:
            raise ConfigError("uid 0 cannot be an agent uid")
        if not self.operator_uids and not self.allow_root:
            raise ConfigError("no operator: set operator_uids (or allow_root)")

    def principal_for(self, uid: Optional[int]) -> Optional[str]:
        if uid is None:
            return None
        if uid in self.operator_uids or (uid == 0 and self.allow_root):
            return OPERATOR
        if uid in self.agent_uids:
            return AGENT
        return None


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
    _check_config_file_is_trusted(path)
    text = path.read_text(encoding="utf-8-sig")
    try:
        import yaml
        data = yaml.safe_load(text)
    except ImportError:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping")
    return BoardServerConfig(
        operator_uids=_uid_list(data.get("operator_uids"), "operator_uids"),
        agent_uids=_uid_list(data.get("agent_uids"), "agent_uids"),
        allow_root=bool(data.get("allow_root", False)),
        socket_path=data.get("socket_path"),
        socket_group=data.get("socket_group"),
        max_attachment_bytes=int(data.get("max_attachment_bytes", DEFAULT_MAX_ATTACHMENT_BYTES)),
    )


# --- run tokens and actors ---------------------------------------------------------------------------

_TABLES_READY: set[str] = set()
_TABLES_LOCK = threading.Lock()


def _db_key(conn) -> str:
    row = conn.execute("PRAGMA database_list").fetchone()
    return str(row[2] if row is not None else id(conn))


def ensure_tables(conn) -> None:
    key = _db_key(conn)
    with _TABLES_LOCK:
        if key in _TABLES_READY:
            return
        for sql in _TABLES_SQL:
            conn.execute(sql)
        _TABLES_READY.add(key)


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


def _max_event_id(conn) -> int:
    return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM task_events").fetchone()[0])


def _record_actor(conn, after_id: int, actor: str) -> None:
    from hermes_cli.kanban_db_connect import write_txn
    with write_txn(conn):
        conn.execute(
            "INSERT OR IGNORE INTO board_event_actors (event_id, actor) "
            "SELECT id, ? FROM task_events WHERE id > ?", (actor, after_id),
        )


# --- wire --------------------------------------------------------------------------------------------

def to_wire(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return {"__bytes__": base64.b64encode(value).decode("ascii")}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_wire(getattr(value, f.name)) for f in dataclasses.fields(value)}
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
            return base64.b64decode(value["__bytes__"], validate=True)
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
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def recv_frame(sock: socket.socket) -> Optional[Any]:
    head = _recv_exact(sock, 4)
    if head is None:
        return None
    (size,) = struct.unpack(">I", head)
    if size > MAX_FRAME_BYTES:
        raise BadRequest(f"frame of {size} bytes exceeds {MAX_FRAME_BYTES}")
    body = _recv_exact(sock, size)
    if body is None:
        raise BadRequest("connection closed mid-frame")
    return json.loads(body.decode("utf-8"))


def peer_uid(sock: socket.socket) -> Optional[int]:
    from hermes_cli.gateway_runtime_discovery import socket_peer_uid
    return socket_peer_uid(sock)


# --- request handling --------------------------------------------------------------------------------

class BoardServer:
    """Policy and execution, independent of the socket loop (which only supplies the peer uid)."""

    def __init__(self, config: BoardServerConfig):
        self.config = config
        self._lock = threading.Lock()
        self._keepers: dict[str, Any] = {}

    def _connect(self, board: Optional[str]):
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc
        slug = kb._normalize_board_slug(board) if board is not None else None
        if slug is not None and not kb.board_exists(slug):
            raise BadRequest(f"no such board: {slug}")
        key = slug or ""
        if key not in self._keepers:
            # Held open for the server's life: the last connection closing would remove -wal/-shm, and a
            # read-only agent cannot recreate them.
            self._keepers[key] = kbc.connect(board=slug)
            ensure_tables(self._keepers[key])
        return kbc.connect(board=slug)

    def close(self) -> None:
        with self._lock:
            for keeper in self._keepers.values():
                keeper.close()
            self._keepers.clear()

    def handle(self, uid: Optional[int], request: Any) -> dict:
        try:
            return {"ok": True, "result": to_wire(self._handle(uid, request))}
        except Exception as exc:  # relayed to the caller; the server keeps serving
            if not isinstance(exc, (BoardServerError, ValueError, LookupError, TypeError, PermissionError)):
                logger.exception("board server: %s failed", (request or {}).get("verb") if isinstance(request, dict) else "?")
            return {"ok": False, "error": {"type": type(exc).__name__, "message": str(exc)}}

    def _handle(self, uid: Optional[int], request: Any) -> Any:
        principal = self.config.principal_for(uid)
        if principal is None:
            raise PolicyRefused(f"peer uid {uid} is not an operator or agent of this board")
        if not isinstance(request, dict):
            raise BadRequest("request must be a JSON object")
        if request.get("v", PROTOCOL_VERSION) != PROTOCOL_VERSION:
            raise BadRequest(f"protocol version {request.get('v')!r} not supported")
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
            conn = self._connect(request.get("board"))
            try:
                bound = self._bind(fn, conn, args, kwargs)
                if principal == AGENT:
                    self._apply_agent_policy(verb, conn, bound, run_token, uid)
                else:
                    self._apply_operator_defaults(verb, bound)
                before = _max_event_id(conn)
                actor = f"{principal}:{uid}"
                try:
                    return fn(*bound.args, **bound.kwargs)
                finally:
                    try:
                        _record_actor(conn, before, actor)
                    except Exception:  # the audit row is best effort; never mask the verb's own result
                        logger.exception("board server: could not attribute events after %d to %s",
                                         before, actor)
            finally:
                conn.close()

    @staticmethod
    def _bind(fn, conn, args, kwargs) -> inspect.BoundArguments:
        bad = ALWAYS_DENIED_PARAMS & set(kwargs)
        if bad:
            raise BadRequest(f"parameter(s) {sorted(bad)} cannot be sent")
        try:
            bound = inspect.signature(fn).bind(conn, *args, **kwargs)
        except TypeError as exc:
            raise BadRequest(f"bad arguments: {exc}") from None
        for name in ("comment",):  # tuple-typed params arrive as JSON lists
            if isinstance(bound.arguments.get(name), list):
                bound.arguments[name] = tuple(bound.arguments[name])
        return bound

    def _apply_operator_defaults(self, verb: Verb, bound: inspect.BoundArguments) -> None:
        if verb.name == "store_attachment_bytes":
            self._cap_attachment(bound)

    def _cap_attachment(self, bound: inspect.BoundArguments) -> None:
        cap = self.config.max_attachment_bytes
        requested = bound.arguments.get("max_bytes")
        bound.arguments["max_bytes"] = cap if requested is None else min(int(requested), cap)
        data = bound.arguments.get("data")
        if not isinstance(data, (bytes, bytearray)):
            raise BadRequest("store_attachment_bytes: data must be bytes")

    def _apply_agent_policy(self, verb: Verb, conn, bound: inspect.BoundArguments,
                            run_token: Optional[str], uid: int) -> None:
        from hermes_cli import kanban_db as kb
        sent = set(bound.arguments) - {"conn"}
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
            tid = bound.arguments.get(token_task)
            if run_token is None:
                if verb.agent == TOKEN_REQUIRED:
                    raise RunTokenError(f"{verb.name} needs the run token of {tid}'s current run")
            else:
                run_id, claim_lock = verify_run_token(conn, str(tid), run_token)
                if verb.run_param == "claimer":
                    bound.arguments["claimer"] = claim_lock
                elif verb.run_param == "run_id":
                    if int(bound.arguments["run_id"]) != run_id:
                        raise RunTokenError(f"{verb.name}: run {bound.arguments['run_id']} is not the token's run")
                else:
                    bound.arguments[verb.run_param] = run_id

        if verb.name == "store_attachment_bytes":
            self._cap_attachment(bound)


# --- socket server -----------------------------------------------------------------------------------

class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock: socket.socket = self.request
        uid = peer_uid(sock)
        board_server: BoardServer = self.server.board_server  # type: ignore[attr-defined]
        while True:
            try:
                request = recv_frame(sock)
            except (BadRequest, ValueError, OSError) as exc:
                try:
                    send_frame(sock, {"ok": False, "error": {"type": "BadRequest", "message": str(exc)}})
                except OSError:
                    pass
                return
            if request is None:
                return
            try:
                send_frame(sock, board_server.handle(uid, request))
            except OSError:
                return


class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False


def _prepare_socket_path(path: Path) -> None:
    parent = path.parent
    st = parent.stat()
    if os.name == "posix":
        if st.st_uid not in (0, _own_uid()):
            raise ConfigError(f"{parent} is owned by uid {st.st_uid}, not this account or root")
        if st.st_mode & stat.S_IWOTH:
            raise ConfigError(f"{parent} is world-writable")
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
    if os.name != "posix":
        raise ConfigError("the kanban board server needs Unix sockets with peer credentials (POSIX only)")
    if config.principal_for(_own_uid()) == AGENT:
        raise ConfigError("the board server must not run as an agent uid")
    socket_path = Path(socket_path)
    _prepare_socket_path(socket_path)
    old_umask = os.umask(0o117)
    try:
        srv = _UnixServer(str(socket_path), _Handler)
    finally:
        os.umask(old_umask)
    os.chmod(socket_path, 0o660)
    if config.socket_group:
        import grp
        os.chown(socket_path, -1, grp.getgrnam(config.socket_group).gr_gid)
    srv.board_server = BoardServer(config)  # type: ignore[attr-defined]
    if server_box is not None:
        server_box.append(srv)
    if ready is not None:
        ready.set()
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        srv.board_server.close()  # type: ignore[attr-defined]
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
