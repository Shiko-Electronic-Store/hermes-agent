"""Where a kanban write goes: the local kernel, or the board server in boundary mode.

Boundary mode is on when a board server is configured: ``HERMES_KANBAN_SOCKET`` plus
``HERMES_KANBAN_BOARD_ACCOUNT`` (the board account's uid or user name), or ``kanban.board_server.socket`` and
``kanban.board_server.account`` in config.yaml. Then:

* every write is a request to the server (:func:`write`), which decides from the kernel-reported uid
  whether ``force`` is allowed; nothing here asserts an identity;
* reads use a read-only connection (:func:`connect_closing`), so a write that was not routed fails on
  the spot instead of reaching the file (whose permissions refuse it on a real host anyway);
* "am I the operator" (:func:`principal`) is the server's answer, used only for wording and early
  refusals: the server enforces the policy whatever the client does.

Without a board server the kernel is called in-process, exactly as before.
"""
from __future__ import annotations

import contextlib
import dataclasses
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterator, Optional

from hermes_cli import kanban_board_server as bs

OPERATOR = bs.OPERATOR
AGENT = bs.AGENT
# Run identity a person may still name (the operator); an agent's is derived from its token by the server.
_RUN_PARAMS = ("expected_run_id", "expected_child_run_id")
# Worker bookkeeping the server fills in for an agent (claim lock, the TTL it was claimed with).
_AGENT_DERIVED_PARAMS = ("claimer", "ttl_seconds")


class BoundaryConfigError(RuntimeError):
    """The board boundary configuration is unreadable, incomplete, or inconsistent."""


@dataclasses.dataclass(frozen=True)
class Boundary:
    socket_path: str
    server_uid: int


def _account_uid(raw: Any) -> int:
    if isinstance(raw, bool):
        raise BoundaryConfigError(f"board account {raw!r} is not a uid or user name")
    if isinstance(raw, int):
        return raw
    text = str(raw).strip()
    if text.isdigit():
        return int(text)
    try:
        import pwd
        return pwd.getpwnam(text).pw_uid
    except (ImportError, KeyError):
        raise BoundaryConfigError(f"board account {text!r} is not a known user") from None


def boundary() -> Optional[Boundary]:
    """The configured board server, or None (no boundary mode)."""
    socket_path = os.environ.get("HERMES_KANBAN_SOCKET", "").strip()
    account: Any = os.environ.get("HERMES_KANBAN_BOARD_ACCOUNT", "").strip()
    if not socket_path and not account:
        try:
            from hermes_cli.config import FailedConfigRead, load_config_readonly
            cfg = load_config_readonly()
            # The loader may return defaults or last-known-good settings tagged with the
            # read failure. Neither is safe evidence that boundary mode is disabled.
            if isinstance(cfg, FailedConfigRead):
                raise cfg.read_error
            if cfg is None:
                cfg = {}
            if not isinstance(cfg, dict):
                raise ValueError("config must be a mapping")
        except Exception as exc:
            raise BoundaryConfigError(f"kanban board server: could not load config: {exc}") from exc
        kanban = cfg.get("kanban")
        cfg = kanban.get("board_server") if isinstance(kanban, dict) else None
        if cfg is not None and not isinstance(cfg, dict):
            raise BoundaryConfigError("kanban board server: board_server config must be a mapping")
        if cfg is None:
            cfg = {}
        socket_path = str(cfg.get("socket") or "").strip()
        account = cfg.get("account", "")
        account = account if isinstance(account, int) and not isinstance(account, bool) else \
            str(account or "").strip()
    if not socket_path and account in ("", None):
        return None
    if not socket_path or account in ("", None):
        raise BoundaryConfigError("kanban board server: set both the socket and the board account "
                                  "(HERMES_KANBAN_SOCKET / HERMES_KANBAN_BOARD_ACCOUNT, or "
                                  "kanban.board_server.socket / .account)")
    return Boundary(socket_path=socket_path, server_uid=_account_uid(account))


def client(b: Boundary):
    from hermes_cli.kanban_board_client import BoardClient
    return BoardClient(b.socket_path, expected_server_uid=b.server_uid)


_PRINCIPAL_CACHE: dict[tuple[str, int, int], dict] = {}


def whoami(b: Optional[Boundary] = None) -> Optional[dict]:
    """``{"principal", "uid"}`` as the server sees this process, or None outside boundary mode."""
    b = b or boundary()
    if b is None:
        return None
    key = (b.socket_path, b.server_uid, getattr(os, "getuid", lambda: -1)())
    if key not in _PRINCIPAL_CACHE:
        _PRINCIPAL_CACHE[key] = client(b).call("whoami")
    return _PRINCIPAL_CACHE[key]


def principal() -> Optional[str]:
    """``operator`` / ``agent`` per the board server; None outside boundary mode."""
    me = whoami()
    return None if me is None else me.get("principal")


class BoardNotReady(RuntimeError):
    """The board's DB does not exist yet (the board server creates it on first use)."""


def current_board() -> str:
    """Resolve the board for a new connection, respecting the kernel's path-pin fence."""
    return _read_target(None)[1]


def _board_for_path(path: Path) -> str:
    """Map a canonical DB path to a known board, independent of env pins and the pointer."""
    from hermes_cli import kanban_db as kb
    path = path.expanduser().resolve()
    if path == (kb.kanban_home() / "kanban.db").resolve():
        return kb.DEFAULT_BOARD
    try:
        relative = path.relative_to(kb.boards_root().resolve())
        if len(relative.parts) == 2 and relative.name == "kanban.db":
            slug = kb._normalize_board_slug(relative.parts[0])
            if slug == relative.parts[0] and slug != kb.DEFAULT_BOARD and kb.board_exists(slug):
                return slug
    except ValueError:
        pass
    raise BoundaryConfigError(f"kanban board DB {path} does not belong to a known board")


def _read_target(board: Optional[str]) -> tuple[Path, str]:
    from hermes_cli import kanban_db as kb
    pin = os.environ.get("HERMES_KANBAN_DB", "").strip()
    if pin:
        pinned_board = _board_for_path(Path(pin))
        try:
            named_board = kb._normalize_board_slug(os.environ.get("HERMES_KANBAN_BOARD"))
        except ValueError as exc:
            raise BoundaryConfigError(str(exc)) from exc
        if named_board and named_board != pinned_board:
            raise BoundaryConfigError("HERMES_KANBAN_DB and HERMES_KANBAN_BOARD name different boards")
    path = kb.kanban_db_path(board=board).expanduser().resolve()
    return path, _board_for_path(path)


class _ReadOnlyConnection(sqlite3.Connection):
    # Lifetime is the connection's: no global identity map or stale entries after close.
    board_slug: str


def board_for(board: Optional[str]) -> str:
    """The board a write for ``board`` (None: the caller's current board) must target: the one whose
    DB a read for ``board`` opens, enforcing ``HERMES_KANBAN_DB`` pin validation."""
    return _read_target(board)[1]


# --- reads -------------------------------------------------------------------------------------------

def _connect_readonly(board: Optional[str], b: Optional[Boundary]) -> sqlite3.Connection:
    from hermes_cli import kanban_db as kb
    path, slug = _read_target(board)
    if not path.exists():
        if b is None:
            raise BoardNotReady(f"kanban board DB {path} does not exist")
        # Authenticated server-side first use creates the schema, WAL and keeper under the
        # board account. Never fall back to a write-capable client connection.
        client(b).call("recompute_ready", board=slug)
        if not path.exists():
            raise BoardNotReady(f"kanban board DB {path} was not created by the board server")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, factory=_ReadOnlyConnection)
    conn.board_slug = slug
    conn.row_factory = sqlite3.Row
    conn.text_factory = kb._lossy_text
    return conn


def connect_readonly(board: Optional[str] = None) -> sqlite3.Connection:
    """A read-only connection to the board's DB (the caller closes it); no write, no init."""
    return _connect_readonly(board, boundary())


@contextlib.contextmanager
def connect_closing(board: Optional[str] = None) -> Iterator[sqlite3.Connection]:
    """The CLI's board connection: read-only in boundary mode, the kernel's own otherwise."""
    b = boundary()
    if b is None:
        from hermes_cli import kanban_db_connect as kbc
        # Exactly the call the CLI made before boundary mode existed.
        with (kbc.connect_closing() if board is None else kbc.connect_closing(board=board)) as conn:
            yield conn
        return
    conn = _connect_readonly(board, b)
    try:
        yield conn
    finally:
        conn.close()


# --- writes ------------------------------------------------------------------------------------------

def _kernel_exception(remote_type: str, message: str) -> Optional[BaseException]:
    """Rebuild a kernel exception the server relayed, so the CLI's ``except kb.X`` handlers still
    apply. Only classes defined by the kanban kernel modules are rebuilt."""
    from hermes_cli import kanban_db, kanban_db_dispatch, kanban_db_notify
    for module in (kanban_db, kanban_db_dispatch, kanban_db_notify):
        cls = getattr(module, remote_type, None)
        if isinstance(cls, type) and issubclass(cls, Exception) and cls.__module__ == module.__name__:
            exc = cls.__new__(cls)
            Exception.__init__(exc, message)
            return exc
    if remote_type in {"ValueError", "KeyError", "LookupError", "TypeError"}:
        return ValueError(message)
    return None


def rebuild_result(value: Any) -> Any:
    """Turn the server's tagged dataclass dicts back into the kernel's own types (``Task``,
    ``Attachment``...), so CLI code that reads attributes works the same in both modes."""
    if isinstance(value, list):
        return [rebuild_result(v) for v in value]
    if not isinstance(value, dict):
        return value
    fields = {k: rebuild_result(v) for k, v in value.items() if k != "__dataclass__"}
    name = value.get("__dataclass__")
    if not isinstance(name, str):
        return fields
    from hermes_cli import kanban_db, kanban_db_dispatch, kanban_db_notify
    for module in (kanban_db, kanban_db_dispatch, kanban_db_notify):
        cls = getattr(module, name, None)
        if isinstance(cls, type) and dataclasses.is_dataclass(cls):
            known = {f.name for f in dataclasses.fields(cls) if f.init}
            return cls(**{k: v for k, v in fields.items() if k in known})
    return fields


def own_run_hint(task_id: str) -> Optional[str]:
    """For an agent account in boundary mode acting on the card its own worker env names: why the CLI
    cannot act as that run (it carries no run token; the worker's kanban tools do)."""
    if boundary() is None or principal() == OPERATOR:
        return None
    if (os.environ.get("HERMES_KANBAN_TASK") or "").strip() != task_id:
        return None
    return ("Nothing changed: with the kanban board server, a worker hands off its own card through its "
            "kanban tools (they hold the run token); the CLI cannot act as the run.")


def open_writer() -> Optional[sqlite3.Connection]:
    """A connection for :func:`write` (closed by the caller): the kernel's own without a board server,
    None with one (the server owns every write)."""
    if boundary() is not None:
        return None
    from hermes_cli import kanban_db_connect as kbc
    return kbc.connect()


def write(conn: Optional[sqlite3.Connection], verb: str, *args: Any, board: Optional[str] = None,
          run_token: Optional[str] = None, route_board: Optional[str] = None, **kwargs: Any) -> Any:
    """Run one registered kanban write. Outside boundary mode: the kernel function, in-process, on
    ``conn`` (``run_token`` is ignored; the caller's own run-id arguments apply). In boundary mode: a
    request to the board server for ``route_board`` or the board the reads use; an agent's run
    identity is ``run_token`` (its own run's), never a run id or claim lock it names."""
    spec = bs.VERBS[verb]
    b = boundary()
    if b is None:
        if board is not None:
            kwargs["board"] = board
        return spec.resolve()(conn, *args, **kwargs)
    if board is None and route_board is not None:
        board = route_board
    if board is None and conn is None:
        board = current_board()
    if board is None:
        board = getattr(conn, "board_slug", None)
        if board is None:
            from hermes_cli import kanban_db_connect as kbc
            path = kbc._main_db_file(conn)
            if not path:
                raise BoundaryConfigError("kanban connection is not bound to a known board DB")
            board = _board_for_path(Path(path))
    from hermes_cli.kanban_board_client import BoardCallError, BoardPolicyError
    if not kwargs.get("force"):
        kwargs.pop("force", None)
    if principal() != OPERATOR:
        for name in (*_RUN_PARAMS, *_AGENT_DERIVED_PARAMS, *spec.server_params):
            kwargs.pop(name, None)  # the server derives these from the token and the peer
        if verb == "promote_task":
            kwargs.pop("actor", None)  # the server records the agent account as the actor
    else:
        run_token = None
    try:
        return rebuild_result(client(b).call(verb, *args, board=board, run_token=run_token, **kwargs))
    except BoardPolicyError:
        raise
    except BoardCallError as exc:
        rebuilt = _kernel_exception(exc.remote_type, str(exc))
        if rebuilt is None:
            raise
        raise rebuilt from None


# Actions that only read the board (they work for any principal on a read-only connection), and the
# ones whose writes all go through :func:`write`. Anything else is not available in boundary mode yet.
READ_ACTIONS = frozenset({
    "list", "ls", "show", "diagnostics", "diag", "attachments", "stats", "log", "runs", "context",
    "notify-list", "assignees", "tail", "watch",
})
ROUTED_ACTIONS = frozenset({
    "create", "assign", "set-model", "reclaim", "reassign", "link", "unlink", "comment", "attach",
    "attach-rm", "complete", "edit", "block", "schedule", "unblock", "request-review",
    "request-changes", "reopen-review", "promote", "archive", "heartbeat", "notify-subscribe",
    "notify-unsubscribe",
})
