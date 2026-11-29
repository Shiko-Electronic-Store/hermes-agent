"""Opt-in, single-use admission for an immutable private review packet.

This library has no provider, profile, kanban, or one-shot integration. Every
entry point requires a dedicated store path; only ``issue_grant`` creates it.
The operator supplies canonical principal IDs and an eligible included route.
The injected transport is a trusted adapter: it must honor the session's pinned
route/account, token limit, empty tools/history, and absence of fallback, and
must make exactly one attempt (including disabling SDK retries).

A committed claim consumes the grant *before* constructing the fresh session
or entering the transport. Any interruption, even before sending, leaves an
unresolved claim. There is no automatic retry, timeout refund, or lease expiry.
An operator can inspect ``get_claim`` and record an independently verified
result with ``reconcile_claim``; otherwise a new grant/request pair is needed.
Expiry and revocation prohibit new claims, not retrieval of completed results.
Store access and operator entry points belong behind the caller's authorization
boundary; principal strings and route eligibility are not authentication.
"""

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Callable
from uuid import uuid4


class AdmissionDenied(ValueError):
    """The invocation is not authorized by an available matching grant."""


class ReconciliationRequired(AdmissionDenied):
    """A consumed grant has no durable result; do not send again."""

    def __init__(self, grant_id: str, request_id: str):
        self.grant_id = grant_id
        self.request_id = request_id
        super().__init__(
            f"grant {grant_id} has an unresolved claim for request {request_id}; "
            "reconciliation required"
        )


@dataclass(frozen=True)
class ReviewRoute:
    """Non-secret route identity and eligibility, supplied by a trusted caller."""

    route_id: str
    account_id: str
    model: str
    included: bool
    fallback_routes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewResult:
    """Transport output; served_model must come from the actual response."""

    text: str
    served_model: str


@dataclass(frozen=True)
class ReviewSession:
    """Fresh dispatch envelope, with no ambient runtime or parent to inherit."""

    session_id: str
    request_id: str
    packet: bytes
    route: ReviewRoute
    max_tokens: int
    parent_session_id: None = field(default=None, init=False)
    thread_id: None = field(default=None, init=False)
    history: tuple = field(default=(), init=False)
    fallback_routes: tuple = field(default=(), init=False)

    @property
    def tools(self) -> list:
        return []


_SCHEMA = """
CREATE TABLE IF NOT EXISTS reviewer_grants (
    grant_id TEXT PRIMARY KEY,
    packet_digest TEXT NOT NULL,
    case_id TEXT NOT NULL,
    reviewer_principal TEXT NOT NULL,
    author_principal TEXT NOT NULL,
    route_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    model TEXT NOT NULL,
    max_tokens INTEGER NOT NULL CHECK (max_tokens > 0),
    tools_allowed INTEGER NOT NULL DEFAULT 0 CHECK (tools_allowed = 0),
    fallback_allowed INTEGER NOT NULL DEFAULT 0 CHECK (fallback_allowed = 0),
    parent_allowed INTEGER NOT NULL DEFAULT 0 CHECK (parent_allowed = 0),
    expires_at REAL NOT NULL,
    revoked_at REAL,
    CHECK (reviewer_principal != author_principal)
);
CREATE TABLE IF NOT EXISTS reviewer_claims (
    grant_id TEXT PRIMARY KEY REFERENCES reviewer_grants(grant_id),
    request_id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL UNIQUE,
    claimed_at REAL NOT NULL,
    receipt_json TEXT
);
"""


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise AdmissionDenied("identifiers must be nonempty canonical strings")
    return value


def _timestamp(value: float) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise AdmissionDenied("timestamps must be finite numbers")
    return float(value)


def packet_digest(packet: bytes) -> str:
    """SHA-256 of the exact packet bytes, without decoding or normalization."""
    if not isinstance(packet, bytes):
        raise AdmissionDenied("packet must be immutable bytes")
    return hashlib.sha256(packet).hexdigest()


def _eligible_route(route: ReviewRoute) -> None:
    if not isinstance(route, ReviewRoute):
        raise AdmissionDenied("an explicit included primary route is required")
    for value in (route.route_id, route.account_id, route.model):
        _identifier(value)
    if route.included is not True or route.fallback_routes != ():
        raise AdmissionDenied("only an included primary route without fallback is allowed")


@contextmanager
def _store(store_path: str | Path, *, create: bool = False):
    # mode=rw avoids creating a store as a side effect of a denied invocation.
    uri = Path(store_path).absolute().as_uri() + ("?mode=rwc" if create else "?mode=rw")
    try:
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=10)
    except sqlite3.OperationalError as exc:
        raise AdmissionDenied("admission store unavailable; issue a grant first") from exc
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = FULL")
        if create:
            conn.executescript(_SCHEMA)
        with conn:
            yield conn
    finally:
        conn.close()


def issue_grant(
    *, store_path: str | Path, packet: bytes, case_id: str,
    reviewer_principal: str, author_principal: str, route: ReviewRoute,
    expires_at: float, max_tokens: int = 1024,
    clock: Callable[[], float] = time.time,
) -> str:
    """Operator-only issuance. Pin a packet, independent reviewer and route."""
    digest = packet_digest(packet)
    for value in (case_id, reviewer_principal, author_principal):
        _identifier(value)
    if reviewer_principal == author_principal:
        raise AdmissionDenied("reviewer must be independent of the author")
    _eligible_route(route)
    if type(max_tokens) is not int or max_tokens <= 0:
        raise AdmissionDenied("max_tokens must be a positive integer")
    expiry = _timestamp(expires_at)
    grant_id = uuid4().hex
    with _store(store_path, create=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if expiry <= _timestamp(clock()):
            raise AdmissionDenied("grant must expire in the future")
        conn.execute(
            """INSERT INTO reviewer_grants
            (grant_id, packet_digest, case_id, reviewer_principal, author_principal,
             route_id, account_id, model, max_tokens, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (grant_id, digest, case_id, reviewer_principal, author_principal,
             route.route_id, route.account_id, route.model, max_tokens, expiry),
        )
    return grant_id


def revoke_grant(
    grant_id: str, *, store_path: str | Path,
    clock: Callable[[], float] = time.time,
) -> None:
    """Prevent a new admission. An already committed claim stays consumed."""
    with _store(store_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            "UPDATE reviewer_grants SET revoked_at = ? WHERE grant_id = ?",
            (_timestamp(clock()), _identifier(grant_id)),
        )
        if cursor.rowcount != 1:
            raise AdmissionDenied("unknown grant")


def get_claim(grant_id: str, *, store_path: str | Path) -> dict | None:
    """Read the original request, binding and result for operator reconciliation."""
    with _store(store_path) as conn:
        row = conn.execute(
            """SELECT g.*, c.request_id, c.session_id, c.claimed_at, c.receipt_json
            FROM reviewer_grants g JOIN reviewer_claims c USING (grant_id)
            WHERE g.grant_id = ?""", (_identifier(grant_id),),
        ).fetchone()
    if row is None:
        return None
    claim = dict(row)
    claim["receipt"] = json.loads(claim.pop("receipt_json") or "null")
    return claim


def get_case_receipts(case_id: str, *, store_path: str | Path) -> list[dict]:
    """Read durable receipts attached to a case, without accessing a board DB."""
    with _store(store_path) as conn:
        rows = conn.execute(
            """SELECT c.receipt_json FROM reviewer_claims c
            JOIN reviewer_grants g USING (grant_id)
            WHERE g.case_id = ? AND c.receipt_json IS NOT NULL
            ORDER BY c.claimed_at, c.grant_id""", (_identifier(case_id),),
        ).fetchall()
    return [json.loads(row[0]) for row in rows]


def reconcile_claim(
    *, store_path: str | Path, grant_id: str, request_id: str,
    result: ReviewResult, clock: Callable[[], float] = time.time,
) -> dict:
    """Operator-only: record a verified prior result; never refund or dispatch.

    Verify the external outcome against this exact claim/request first. Conflicting
    results cannot overwrite a receipt, including when a transport is still active.
    """
    if not isinstance(result, ReviewResult) or not isinstance(result.text, str):
        raise AdmissionDenied("transport must return ReviewResult with text")
    _identifier(result.served_model)
    result_fields = {"text": result.text, "served_model": result.served_model}
    with _store(store_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        claim = conn.execute(
            """SELECT g.*, c.request_id, c.session_id, c.claimed_at, c.receipt_json
            FROM reviewer_grants g JOIN reviewer_claims c USING (grant_id)
            WHERE g.grant_id = ? AND c.request_id = ?""",
            (_identifier(grant_id), _identifier(request_id)),
        ).fetchone()
        if claim is None:
            raise AdmissionDenied("no claim matches this grant and request")
        if claim["receipt_json"] is not None:
            receipt = json.loads(claim["receipt_json"])
            if any(receipt[key] != value for key, value in result_fields.items()):
                raise AdmissionDenied("conflicting result for completed claim")
            return receipt
        receipt = {key: claim[key] for key in (
            "grant_id", "request_id", "case_id", "packet_digest",
            "reviewer_principal", "author_principal", "route_id", "account_id",
            "model", "session_id", "claimed_at",
        )}
        receipt.update(result_fields, timestamp=_timestamp(clock()))
        conn.execute(
            "UPDATE reviewer_claims SET receipt_json = ? WHERE grant_id = ?",
            (json.dumps(receipt), grant_id),
        )
    return receipt


def dispatch_private_review(
    *, store_path: str | Path, grant_id: str, packet: bytes, case_id: str,
    reviewer_principal: str, route: ReviewRoute, fallback_available: bool,
    request_id: str, transport: Callable[[ReviewSession], ReviewResult],
    clock: Callable[[], float] = time.time,
) -> dict:
    """Authorize, durably claim once, then make one isolated transport attempt.

    Completed retries return the original receipt. Unresolved retries raise
    ReconciliationRequired with the *original* request ID, even if the wake used
    a different ID. Transport/session/result-persistence failures leave the claim
    consumed. This function never reads ambient routing or falls back to one-shot.
    """
    digest = packet_digest(packet)
    for value in (grant_id, case_id, reviewer_principal, request_id):
        _identifier(value)
    _eligible_route(route)
    if fallback_available is not False:
        raise AdmissionDenied("fallback availability must be explicitly false")
    with _store(store_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        grant = conn.execute(
            "SELECT * FROM reviewer_grants WHERE grant_id = ?", (grant_id,),
        ).fetchone()
        if grant is None:
            raise AdmissionDenied("unknown grant")
        expected = {
            "packet_digest": digest, "case_id": case_id,
            "reviewer_principal": reviewer_principal, "route_id": route.route_id,
            "account_id": route.account_id, "model": route.model,
        }
        if any(grant[key] != value for key, value in expected.items()):
            raise AdmissionDenied("invocation does not match the grant binding")
        if reviewer_principal == grant["author_principal"] or any(
            grant[key] != 0 for key in ("tools_allowed", "fallback_allowed", "parent_allowed")
        ):
            raise AdmissionDenied("grant violates reviewer capability limits")
        claim = conn.execute(
            "SELECT * FROM reviewer_claims WHERE grant_id = ?", (grant_id,),
        ).fetchone()
        if claim is not None:
            if claim["receipt_json"] is None:
                raise ReconciliationRequired(grant_id, claim["request_id"])
            if claim["request_id"] != request_id:
                raise AdmissionDenied("grant was consumed by a different request")
            return json.loads(claim["receipt_json"])
        now = _timestamp(clock())
        if grant["revoked_at"] is not None or grant["expires_at"] <= now:
            raise AdmissionDenied("grant is revoked or expired")
        if conn.execute(
            "SELECT 1 FROM reviewer_claims WHERE request_id = ?", (request_id,),
        ).fetchone():
            raise AdmissionDenied("request identifier already belongs to another grant")
        session_id = uuid4().hex
        conn.execute(
            """INSERT INTO reviewer_claims (grant_id, request_id, session_id, claimed_at)
            VALUES (?, ?, ?, ?)""", (grant_id, request_id, session_id, now),
        )
    # Commit and close the connection before session construction or transport.
    session = ReviewSession(session_id, request_id, packet, route, grant["max_tokens"])
    result = transport(session)
    return reconcile_claim(
        store_path=store_path, grant_id=grant_id, request_id=request_id,
        result=result, clock=clock,
    )
