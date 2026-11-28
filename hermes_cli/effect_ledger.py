"""Dormant Core execution boundary for trusted Kanban effect adapters.

Not a generic tool interceptor. The serving caller must resolve the charter and
verify the adapter's idempotency contract before constructing an execution.
A same-UID worker is not a security boundary; production requires a separate writer.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_operator_pause import kanban_authority_flag, kanban_authority_home

_BUSY_SECONDS = 0.25
_SCHEMA_VERSION = 1
_SCHEMA = """CREATE TABLE effects (
    charter TEXT NOT NULL, seq INTEGER NOT NULL, effect_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('intent','result','unknown')),
    board_digest TEXT NOT NULL, task_id TEXT NOT NULL, run_id INTEGER NOT NULL, params_digest TEXT NOT NULL,
    adapter_digest TEXT NOT NULL, idempotent INTEGER NOT NULL CHECK(idempotent IN (0,1)),
    provider_ref TEXT, prev_hash TEXT NOT NULL, row_hash TEXT NOT NULL,
    PRIMARY KEY (charter, seq),
    CHECK ((state = 'result') = (provider_ref IS NOT NULL))
)"""
_FIELDS = ("charter", "seq", "effect_key", "state", "board_digest", "task_id", "run_id", "params_digest",
           "adapter_digest", "idempotent", "provider_ref", "prev_hash")
_log = logging.getLogger(__name__)


class LedgerUnavailable(RuntimeError):
    """Cannot establish authority or durable history; never call a provider."""


class EffectAdapter(Protocol):
    """Core-selected adapter; idempotency is verified capability, not model input."""

    supports_idempotency: bool
    # Non-secret ID for the exact adapter / provider-idempotency namespace.
    # It must be stable across worker and model changes, and distinct across accounts.
    binding_id: str

    def invoke(self, idempotency_key: str) -> str: ...


@dataclass(frozen=True)
class EffectAuthority:
    """Trusted call-site binding; not a user- or model-facing input model."""

    charter: str
    task_id: str
    run_id: int
    board_db: Path


@dataclass(frozen=True)
class EffectOutcome:
    state: str
    provider_ref: str | None = None


@dataclass(frozen=True)
class _Effect:
    board_digest: str
    key: str
    params_digest: str
    adapter_digest: str
    idempotent: int


def is_enabled() -> bool:
    return kanban_authority_flag("effect_ledger_enabled")


def _validate_json(value: object, depth: int = 0) -> None:
    if depth > 30:
        raise ValueError("effect parameters nested too deeply")
    if value is None or type(value) in (bool, int, str):
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    if isinstance(value, list):
        for item in value:
            _validate_json(item, depth + 1)
        return
    if isinstance(value, dict) and all(type(key) is str for key in value):
        for item in value.values():
            _validate_json(item, depth + 1)
        return
    raise ValueError("effect parameters must be JSON values")


def canonical(value: object) -> str:
    _validate_json(value)
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(encoded) > 65_536:
        raise ValueError("effect parameters too large")
    return encoded


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def effect_key(charter_id: str, step_key: str, params: dict) -> str:
    return _digest(canonical([charter_id, step_key, params]))


@contextmanager
def _txn(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    finally:
        if db.in_transaction:
            db.rollback()


def _admitted(db, authority: EffectAuthority) -> bool:
    task = db.execute("SELECT status,current_run_id,claim_lock FROM tasks WHERE id=?",
                      (authority.task_id,)).fetchone()
    return bool(task and task["status"] == "running" and task["claim_lock"]
                and task["current_run_id"] == authority.run_id
                and not kb._has_sticky_block(db, authority.task_id))


def _board_path(kconn, authority: EffectAuthority) -> Path:
    path = next((row[2] for row in kconn.execute("PRAGMA database_list") if row[1] == "main"), None)
    if not path:
        raise LedgerUnavailable("effect admission requires a persistent Kanban board")
    actual = Path(path).resolve()
    if actual != authority.board_db.resolve() or actual != kb.kanban_db_path().resolve():
        raise LedgerUnavailable("effect authority is bound to a different board")
    return actual


def _admission_conn(path: Path) -> sqlite3.Connection:
    # A separate short-timeout connection, not the dispatcher's 120-second writer wait.
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=_BUSY_SECONDS,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _private_store_path(*, create: bool = False) -> Path:
    # The board home is shared across worker profiles; their active HERMES_HOME is not.
    directory = kanban_authority_home() / "core_authority"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise LedgerUnavailable("effect ledger directory is not private")
    path = directory / "effects.db"
    with closing(_open_private_file(path, create=create)):
        return path


def _open_private_file(path: Path, *, create: bool):
    flags = os.O_RDWR | os.O_NOFOLLOW
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    file = os.fdopen(fd, "r+b")
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        file.close()
        raise LedgerUnavailable("effect ledger file is not private")
    return file


class EffectLedger:
    @classmethod
    def initialize(cls) -> None:
        """Explicit first bootstrap only; no runtime caller repairs or recreates history."""
        if not is_enabled():
            raise LedgerUnavailable("effect ledger is disabled")
        try:
            path = _private_store_path(create=True)
            with closing(cls._open(path)) as db, _txn(db):
                db.execute(_SCHEMA)
                db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        except (sqlite3.Error, OSError, AttributeError) as exc:
            raise LedgerUnavailable("effect ledger bootstrap unavailable") from exc

    def __init__(self) -> None:
        if not is_enabled():
            raise LedgerUnavailable("effect ledger is disabled")
        try:
            self._path = _private_store_path()
            with closing(self._connect()) as db, _txn(db):
                version = db.execute("PRAGMA user_version").fetchone()[0]
                objects = db.execute("SELECT name,sql FROM sqlite_schema ORDER BY name").fetchall()
                if version != _SCHEMA_VERSION or [tuple(row) for row in objects] != [
                    ("effects", _SCHEMA), ("sqlite_autoindex_effects_1", None),
                ]:
                    raise LedgerUnavailable("unsupported effect ledger schema")
        except (sqlite3.Error, OSError, AttributeError) as exc:
            raise LedgerUnavailable("effect ledger unavailable") from exc

    def _connect(self) -> sqlite3.Connection:
        return self._open(self._path)

    @staticmethod
    def _open(path: Path) -> sqlite3.Connection:
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=_BUSY_SECONDS,
                             isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
        except sqlite3.Error:
            db.close()
            raise
        return db

    @staticmethod
    def _checked_rows(db, charter):
        rows = db.execute("SELECT * FROM effects WHERE charter=? ORDER BY seq", (charter,)).fetchall()
        prev = ""
        for seq, row in enumerate(rows, start=1):
            expected = _digest(canonical([row[field] for field in _FIELDS]))
            if row["seq"] != seq or row["prev_hash"] != prev or row["row_hash"] != expected:
                raise LedgerUnavailable("effect history chain mismatch")
            prev = expected
        return rows

    def verify_chain(self, charter: str) -> bool:
        with closing(self._connect()) as db:
            return bool(self._checked_rows(db, charter))

    @staticmethod
    def _latest(rows, key):
        return next((row for row in reversed(rows) if row["effect_key"] == key), None)

    @staticmethod
    def _append(db, rows, authority, effect, state, provider_ref=None):
        prev = rows[-1]["row_hash"] if rows else ""
        values = (authority.charter, len(rows) + 1, effect.key, state, effect.board_digest, authority.task_id,
                  authority.run_id, effect.params_digest, effect.adapter_digest, effect.idempotent, provider_ref, prev)
        row_hash = _digest(canonical(list(values)))
        db.execute("INSERT INTO effects VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (*values, row_hash))
        return row_hash

    def _reserve(self, board_db, authority, effect):
        # Canonical lock order: Kanban first, then effects. The provider runs under neither.
        with closing(_admission_conn(board_db)) as kanban, _txn(kanban):
            if not _admitted(kanban, authority):
                return "denied", None
            with closing(self._connect()) as db, _txn(db):
                rows = self._checked_rows(db, authority.charter)
                latest = {row["effect_key"]: row for row in rows}
                other = next((row for key, row in latest.items()
                              if key != effect.key and row["state"] != "result"), None)
                if other is not None:
                    # Resolve/confirm the original key before a changed payload or a
                    # subsequent step can admit another action on this charter.
                    if other["state"] == "unknown" or (other["run_id"] < authority.run_id and not other["idempotent"]):
                        return "blocked_ambiguous", other["effect_key"]
                    return "reconcile_required", None
                last = self._latest(rows, effect.key)
                if last is not None and (last["task_id"], last["board_digest"]) != (
                    authority.task_id, effect.board_digest,
                ):
                    raise LedgerUnavailable("effect belongs to a different board or task")
                if last is not None and last["state"] == "result":
                    if last["adapter_digest"] != effect.adapter_digest:
                        raise LedgerUnavailable("confirmed effect uses a different provider namespace")
                    return "replayed_from_ledger", last["provider_ref"]
                if last is not None and last["state"] == "unknown":
                    return "blocked_ambiguous", None
                if last is not None and last["run_id"] >= authority.run_id:
                    return "attempt_in_progress", None
                if last is not None and not (
                    last["idempotent"] == effect.idempotent == 1 and last["adapter_digest"] == effect.adapter_digest
                ):
                    self._append(db, rows, authority, effect, "unknown")
                    return "blocked_ambiguous", None
                attempt = self._append(db, rows, authority, effect, "intent")
                return ("performed" if last is None else "resolved_via_provider_idempotency"), attempt

    def _record_outcome(self, authority, effect, attempt, state, provider_ref=None):
        with closing(self._connect()) as db, _txn(db):
            rows = self._checked_rows(db, authority.charter)
            last = self._latest(rows, effect.key)
            if last is None or last["row_hash"] != attempt:
                raise LedgerUnavailable("effect attempt no longer owns result recording")
            self._append(db, rows, authority, effect, state, provider_ref)

    @staticmethod
    def _block(kconn, authority, key):
        if not kb.block_task(kconn, authority.task_id, expected_run_id=authority.run_id, kind="needs_input",
                             reason=f"OWNER-A:spend: ambiguous effect {key[:12]}; no safe provider replay"):
            _log.warning("effect_ledger_block_not_recorded")
            return EffectOutcome("reconcile_required")
        return EffectOutcome("blocked_ambiguous")

    def execute(self, kconn, authority: EffectAuthority, *, step: str, params: dict,
                adapter: EffectAdapter) -> EffectOutcome:
        """Reconcile/claim, invoke and record. Duplicate calls cannot own the same attempt."""
        if not is_enabled():
            raise LedgerUnavailable("effect ledger is disabled")
        if not authority.charter or not authority.task_id or type(authority.run_id) is not int or authority.run_id < 1:
            return EffectOutcome("denied")
        if not isinstance(adapter.binding_id, str) or not adapter.binding_id or len(adapter.binding_id) > 256:
            raise LedgerUnavailable("effect adapter has no verified namespace")
        key = effect_key(authority.charter, step, params)
        try:
            board_db = _board_path(kconn, authority)
            effect = _Effect(_digest(str(board_db)), key, _digest(canonical(params)),
                             _digest(adapter.binding_id), int(adapter.supports_idempotency is True))
            state, value = self._reserve(board_db, authority, effect)
            if state == "blocked_ambiguous":
                return self._block(kconn, authority, value or key)
            if state == "replayed_from_ledger":
                return EffectOutcome(state, value)
            if state not in ("performed", "resolved_via_provider_idempotency"):
                return EffectOutcome(state)
            with closing(_admission_conn(board_db)) as kanban, _txn(kanban):
                if not _admitted(kanban, authority):
                    return EffectOutcome("denied")
            # Any crash/exception after durable intent leaves it unresolved, even if the
            # provider did not receive the call. Only a verified idempotent adapter may replay.
            try:
                ref = adapter.invoke(key)
                if not isinstance(ref, str) or not ref or len(ref) > 256:
                    raise LedgerUnavailable("adapter did not return a bounded opaque reference")
            except Exception:
                if effect.idempotent:
                    raise
                self._record_outcome(authority, effect, value, "unknown")
                return self._block(kconn, authority, key)
            self._record_outcome(authority, effect, value, "result", ref)
            return EffectOutcome(state, ref)
        except sqlite3.Error as exc:
            raise LedgerUnavailable("effect storage or admission unavailable") from exc
