"""Core #2 decision-receipt registrar — HTTP route tests (synthetic, offline).

Mounts the router on a bare FastAPI app with an injected enabled service and synthetic
adapters. A middleware stamps a synthetic verified principal onto request.state, standing in
for the trusted interactive-provenance adapter (which denies in production until approved).
No production storage, board DB, or business action is touched.
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway.decision_receipts import (
    DecisionReceiptService, ReceiptRepository, Scope, RawPrincipal, VerifiedDecision,
    VerifiedRevocation,
)
from plugins.kanban.dashboard.decision_registrar import create_router

TENANT, PROFILE, BOARD, CARD = "t1", "p1", "default", "card-1"
ACTION, REV = "merge", "rev-1"
NOW = 1_000_000.0
P1 = RawPrincipal("https://issuer.example", "nous", "user-1")


def scope(card=CARD, rev=REV):
    return Scope(TENANT, PROFILE, BOARD, card, ACTION, rev)


class FakeClock:
    def __init__(self):
        self._t = NOW

    def now(self):
        return self._t


class FakeProvenance:
    def prove(self, request_state):
        from gateway.decision_receipts import RegistrarDeny
        p = getattr(request_state, "principal", None)
        if p is None:
            raise RegistrarDeny(403, "interactive_provenance_unavailable")
        return p


class FakeEntitlement:
    def __init__(self, keys):
        self.keys = set(keys)

    def entitled(self, principal, scope):
        return (principal.key(), scope.as_tuple()) in self.keys


class FakeVerifier:
    def __init__(self, table):
        self.table = table

    def verify(self, reference, expected):
        from gateway.decision_receipts import RegistrarDeny
        vd = self.table.get(reference)
        if vd is None:
            raise RegistrarDeny(403, "decision_verifier_unavailable")
        return vd


class FakeCards:
    def __init__(self, revisions):
        self.revisions = revisions

    def current_revision(self, scope):
        return self.revisions.get(scope.as_tuple())


class FakeCsrf:
    def __init__(self, ok=True):
        self.ok = ok

    def validate(self, request_state, principal):
        return self.ok


class FakeRevocationVerifier:
    target = ""

    def verify_revocation(self, reference, expected):
        from gateway.decision_receipts import RegistrarDeny
        if reference != "rev-ref-1":
            raise RegistrarDeny(403, "revocation_verifier_unavailable")
        return VerifiedRevocation(
            rev_issuer="https://issuer.example", rev_decision_id="rev-dec-1",
            target_receipt_id=self.target, tenant=TENANT, profile=PROFILE, board=BOARD,
            card_id=expected.card_id, case_action=expected.case_action,
            card_revision=expected.card_revision, verbatim_digest="d" * 64,
            evidence_ref="ev-r", evidence_digest="e" * 64,
            verified_at=NOW - 10, expires_at=NOW + 3600)


def vd():
    return VerifiedDecision(
        decision_issuer="https://issuer.example", decision_id="dec-1", original_actor="owner",
        tenant=TENANT, profile=PROFILE, board=BOARD, card_id=CARD, case_action=ACTION,
        card_revision=REV, verbatim_digest="d" * 64, evidence_ref="ev-1",
        evidence_digest="e" * 64, verified_at=NOW - 10, expires_at=NOW + 3600)


def build_app(*, csrf=True, enabled=True):
    tmp = tempfile.mkdtemp()
    repo = ReceiptRepository(str(Path(tmp) / "registrar.sqlite3"))
    keys = [(P1.key(), scope().as_tuple())]
    svc = DecisionReceiptService(
        repo, provenance=FakeProvenance(), entitlement=FakeEntitlement(keys),
        verifier=FakeVerifier({"ref-1": vd()}), revocation_verifier=FakeRevocationVerifier(),
        cards=FakeCards({scope().as_tuple(): REV}),
        csrf=FakeCsrf(csrf), clock=FakeClock(), enabled=enabled)
    app = FastAPI()

    @app.middleware("http")
    async def _stamp_principal(request, call_next):
        request.state.principal = P1
        return await call_next(request)

    app.include_router(create_router(svc))
    return TestClient(app), svc


def body(card=CARD, rev=REV, **extra):
    b = {"tenant": TENANT, "profile": PROFILE, "board": BOARD, "card_id": card,
         "case_action": ACTION, "card_revision": rev, "reference": "ref-1"}
    b.update(extra)
    return b


def qparams(card=CARD, rev=REV):
    return {"tenant": TENANT, "profile": PROFILE, "board": BOARD, "card_id": card,
            "case_action": ACTION, "card_revision": rev}


def test_register_route_success():
    client, _ = build_app()
    r = client.post("/decision-registrations", json=body())
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["created"] is True and data["status"] == "active" and data["receipt_id"]


def test_register_body_forgery_ignored():
    client, _ = build_app()
    r = client.post("/decision-registrations",
                    json=body(decision_issuer="evil", author="evil", role="owner",
                              original_actor="evil", evidence_digest="f" * 64))
    assert r.status_code == 200, r.text
    rid = r.json()["receipt_id"]
    got = client.get(f"/decision-registrations/{rid}", params=qparams())
    assert got.status_code == 200
    # The stored issuer comes ONLY from the verifier, never the forged body field.
    assert got.json()["decision_issuer"] == "https://issuer.example"


def test_register_replay_same_receipt():
    client, _ = build_app()
    a = client.post("/decision-registrations", json=body()).json()
    b = client.post("/decision-registrations", json=body()).json()
    assert a["receipt_id"] == b["receipt_id"] and b["created"] is False


def test_read_route_no_store():
    client, _ = build_app()
    rid = client.post("/decision-registrations", json=body()).json()["receipt_id"]
    r = client.get(f"/decision-registrations/{rid}", params=qparams())
    assert r.status_code == 200
    assert r.headers.get("cache-control") == "no-store"
    assert r.json()["status"] == "active"


def test_read_wrong_scope_uniform_404():
    client, _ = build_app()
    rid = client.post("/decision-registrations", json=body()).json()["receipt_id"]
    r = client.get(f"/decision-registrations/{rid}", params=qparams(card="other"))
    assert r.status_code == 404


def test_no_delete_route():
    client, _ = build_app()
    rid = client.post("/decision-registrations", json=body()).json()["receipt_id"]
    assert client.delete(f"/decision-registrations/{rid}").status_code == 405


def test_no_list_route():
    client, _ = build_app()
    assert client.get("/decision-registrations").status_code == 405


def test_disabled_default_denies_all_routes():
    client, _ = build_app(enabled=False)
    assert client.post("/decision-registrations", json=body()).status_code == 404
    assert client.get("/decision-registrations/x", params=qparams()).status_code == 404


def test_csrf_failure_route_403():
    client, _ = build_app(csrf=False)
    assert client.post("/decision-registrations", json=body()).status_code == 403


def test_revocation_route():
    client, service = build_app()
    rid = client.post("/decision-registrations", json=body()).json()["receipt_id"]
    assert isinstance(service._revocation_verifier, FakeRevocationVerifier)
    service._revocation_verifier.target = rid
    r = client.post(f"/decision-registrations/{rid}/revocations", json=body(reference="rev-ref-1"))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "revoked"
    assert client.get(f"/decision-registrations/{rid}", params=qparams()).json()["status"] == "revoked"


def test_disabled_malformed_request_is_404_not_422():
    # The enabled dependency runs before body/query validation: a disabled registrar must
    # not leak route existence via a 422 on a malformed request.
    client, _ = build_app(enabled=False)
    assert client.post("/decision-registrations", json={}).status_code == 404
    assert client.get("/decision-registrations/x").status_code == 404


def test_read_error_response_no_store():
    client, _ = build_app()
    rid = client.post("/decision-registrations", json=body()).json()["receipt_id"]
    r = client.get(f"/decision-registrations/{rid}", params=qparams(card="other"))
    assert r.status_code == 404
    assert r.headers.get("cache-control") == "no-store"


def test_disabled_get_no_store():
    # The disabled-dependency 404 never reaches the endpoint, yet must still be no-store.
    client, _ = build_app(enabled=False)
    r = client.get("/decision-registrations/x", params=qparams())
    assert r.status_code == 404
    assert r.headers.get("cache-control") == "no-store"


def test_enabled_validation_422_no_store():
    # A missing-query validation 422 is produced outside the endpoint; still no-store.
    client, _ = build_app()
    r = client.get("/decision-registrations/x")
    assert r.status_code == 422
    assert r.headers.get("cache-control") == "no-store"


def test_uncaught_error_500_no_store():
    import logging
    from unittest.mock import patch

    class BoomService:
        def _require_enabled(self):
            pass

        def read(self, *a, **k):
            raise RuntimeError("boom")

    app = FastAPI()
    app.include_router(create_router(cast(DecisionReceiptService, BoomService())))
    client = TestClient(app, raise_server_exceptions=False)
    with patch.object(logging.Logger, "error", autospec=True) as log:
        r = client.get("/decision-registrations/x", params=qparams())
    assert log.call_count == 1
    assert log.call_args.args[1:] == ("decision_registrar_internal_error",)
    assert not log.call_args.kwargs
    assert r.status_code == 500
    assert r.headers.get("cache-control") == "no-store"


def test_disabled_invalid_json_is_generic_no_store_404():
    client, _ = build_app(enabled=False)
    response = client.post("/decision-registrations", content=b"{",
                           headers={"Content-Type": "application/json"})
    assert response.status_code == 404
    assert response.json() == client.get("/missing").json() == {"detail": "Not Found"}
    assert response.headers["cache-control"] == "no-store"


def test_dashboard_namespace_no_store_after_routing():
    from starlette.responses import Response
    from hermes_cli.web_server_registrar_cache import RegistrarNoStoreMiddleware

    prefix = "/api/plugins/kanban"
    app = FastAPI()
    app.include_router(create_router(), prefix=prefix)

    @app.get(prefix + "/decision-registrations/cached/probe")
    def duplicate_headers():
        response = Response("body", status_code=202)
        response.raw_headers.extend([(b"cache-control", b"public"), (b"Cache-Control", b"max-age=5"),
                                     (b"x-fixture", b"kept")])
        return response

    app.add_middleware(RegistrarNoStoreMiddleware)
    client = TestClient(app, root_path="/mounted", follow_redirects=False)
    base = "/mounted" + prefix + "/decision-registrations"
    denied = client.delete(base)
    assert denied.status_code == 405 and denied.headers["allow"] == "POST"
    missing = client.get(base + "/x/unmatched")
    assert missing.status_code == 404 and missing.json() == {"detail": "Not Found"}
    assert denied.headers["cache-control"] == missing.headers["cache-control"] == "no-store"
    redirected = client.post(base + "/")
    assert redirected.status_code == 307 and redirected.headers["location"].endswith(base)
    assert redirected.headers["cache-control"] == "no-store"
    duplicate = client.get(base + "/cached/probe")
    assert duplicate.status_code == 202 and duplicate.text == "body"
    assert duplicate.headers.get_list("cache-control") == ["no-store"]
    assert duplicate.headers["x-fixture"] == "kept"
    assert "cache-control" not in client.get(base + "-other").headers
    assert "cache-control" not in client.get(base.replace("/kanban/", "/adjacent/")).headers

    _, service = build_app()
    enabled = FastAPI()
    enabled.include_router(create_router(service), prefix=prefix)
    enabled.add_middleware(RegistrarNoStoreMiddleware)
    invalid = TestClient(enabled, root_path="/mounted").post(base, json={})
    assert invalid.status_code == 422 and invalid.headers["cache-control"] == "no-store"


def test_real_dashboard_no_store_on_auth_denial_and_hot_mount_miss():
    from hermes_cli import web_server as web
    from hermes_cli import web_server_dashboard as dashboard
    from unittest.mock import patch

    client = TestClient(web.app)
    path = "/api/plugins/kanban/decision-registrations/a/nonexistent/suffix"
    denied = client.get(path)
    assert denied.status_code == 401 and denied.headers["cache-control"] == "no-store"
    with patch.object(web, "_plugin_api_request_refused", return_value=False), patch.object(
        dashboard, "_try_hot_mount_plugin_api", return_value=False
    ) as fallback:
        missing = client.get(path, headers={web._SESSION_HEADER_NAME: web._SESSION_TOKEN})
    fallback.assert_called_once_with("kanban")
    assert missing.status_code == 404 and missing.json() == {"detail": "Not Found"}
    assert missing.headers["cache-control"] == "no-store"


def test_typed_storage_and_ordinary_denials_do_not_emit_error_log():
    import logging
    from unittest.mock import patch
    from gateway.decision_receipts import RegistrarDeny

    class TypedDenials:
        def _require_enabled(self):
            pass

        def read(self, _state, *, receipt_id, expected):
            if receipt_id == "down":
                raise RegistrarDeny(503, "storage_unavailable")
            raise RegistrarDeny(404, "not_found")

    app = FastAPI()
    app.include_router(create_router(cast(DecisionReceiptService, TypedDenials())))
    client = TestClient(app)
    with patch.object(logging.Logger, "error", autospec=True) as log:
        unavailable = client.get("/decision-registrations/down", params=qparams())
        absent = client.get("/decision-registrations/unknown", params=qparams())
    assert unavailable.status_code == 503 and unavailable.json() == {"detail": "storage_unavailable"}
    assert absent.status_code == 404
    log.assert_not_called()


if __name__ == "__main__":
    import sys
    fns = [(n, f) for n, f in sorted(globals().items())
           if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in fns:
        try:
            f()
            print("PASS", n)
        except Exception as e:  # noqa: BLE001
            failed += 1
            print("FAIL", n, repr(e))
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)