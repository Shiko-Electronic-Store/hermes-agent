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
from typing import Any, Iterator, Optional

from hermes_cli import kanban_board_server as bs

OPERATOR = bs.OPERATOR
AGENT = bs.AGENT
# Run identity a person may still name (the operator); an agent's is derived from its token by the server.
_RUN_PARAMS = ("expected_run_id", "expected_child_run_id")


class BoundaryConfigError(RuntimeError):
    """Boundary mode is half-configured: a socket without the board account, or the reverse."""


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
            from hermes_cli.config import cfg_get, load_config_readonly
            cfg = load_config_readonly()
        except Exception:
            cfg = {}
        socket_path = str(cfg_get(cfg, "kanban", "board_server", "socket", default="") or "").strip()
        account = cfg_get(cfg, "kanban", "board_server", "account", default="")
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
    """The board a routed write targets: the same one the read-only connection opened. A worker whose
    ``HERMES_KANBAN_DB`` pin outranks ``--board`` (the kernel's fence) stays on its pinned board."""
    from pathlib import Path
    from hermes_cli import kanban_db as kb
    pinned_db = os.environ.get("HERMES_KANBAN_DB", "").strip()
    if pinned_db and kb.kanban_db_path(board=None).resolve() == Path(pinned_db).resolve():
        # The read follows the pin (the kernel's fence decided that), so the write does too.
        return kb._normalize_board_slug(os.environ.get("HERMES_KANBAN_BOARD")) or kb.DEFAULT_BOARD
    # The read resolved the explicit --board (or board=) when there was one; never fall back past it.
    return kb._explicit_board_slug(None) or kb.get_current_board()


# --- reads -------------------------------------------------------------------------------------------

def _connect_readonly(board: Optional[str] = None) -> sqlite3.Connection:
    from hermes_cli import kanban_db as kb
    path = kb.kanban_db_path(board=board)
    if not path.exists():
        raise BoardNotReady(f"kanban board DB {path} does not exist yet; the board server creates it")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.text_factory = kb._lossy_text
    return conn


@contextlib.contextmanager
def connect_closing(board: Optional[str] = None) -> Iterator[sqlite3.Connection]:
    """The CLI's board connection: read-only in boundary mode, the kernel's own otherwise."""
    if boundary() is None:
        from hermes_cli import kanban_db_connect as kbc
        # Exactly the call the CLI made before boundary mode existed.
        with (kbc.connect_closing() if board is None else kbc.connect_closing(board=board)) as conn:
            yield conn
        return
    conn = _connect_readonly(board)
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


def write(conn: sqlite3.Connection, verb: str, *args: Any, **kwargs: Any) -> Any:
    """Run one registered kanban write. Outside boundary mode: the kernel function, in-process, on
    ``conn``. In boundary mode: a request to the board server for the board the reads use."""
    spec = bs.VERBS[verb]
    b = boundary()
    if b is None:
        return spec.resolve()(conn, *args, **kwargs)
    from hermes_cli.kanban_board_client import BoardCallError, BoardPolicyError
    if not kwargs.get("force"):
        kwargs.pop("force", None)
    if principal() != OPERATOR:
        for name in _RUN_PARAMS:  # an agent's run comes from its token (agent tools), never from here
            kwargs.pop(name, None)
        if verb == "promote_task":
            kwargs.pop("actor", None)  # the server records the agent account as the actor
    try:
        return rebuild_result(client(b).call(verb, *args, board=current_board(), **kwargs))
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
