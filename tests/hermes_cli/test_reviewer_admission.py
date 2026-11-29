"""Real SQLite admission paths, with exclusively fake transports (stdlib only)."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from hermes_cli.reviewer_admission import (
    AdmissionDenied,
    ReconciliationRequired,
    ReviewResult,
    ReviewRoute,
    dispatch_private_review,
    get_case_receipts,
    get_claim,
    issue_grant,
    packet_digest,
    reconcile_claim,
    revoke_grant,
)


REPO = Path(__file__).resolve().parents[2]


class FakeTransport:
    def __init__(self, *, error=None, release=None, on_call=None):
        self.calls = []
        self.lock = threading.Lock()
        self.error = error
        self.release = release
        self.on_call = on_call
        self.result = ReviewResult("Independent review result", "served-primary-v1")

    def __call__(self, session):
        with self.lock:
            self.calls.append(session)
        if self.on_call:
            self.on_call(session)
        if self.release and not self.release.wait(timeout=10):
            raise TimeoutError("fake transport was not released")
        if self.error:
            raise self.error
        return self.result


class ReviewerAdmissionTests(unittest.TestCase):
    def setUp(self):
        # unittest does not run conftest.py. Keep even temporary state in this
        # checkout, with no implicit HERMES_HOME/profile/config access.
        self.temp = tempfile.TemporaryDirectory(prefix=".reviewer-test-", dir=REPO)
        self.addCleanup(self.temp.cleanup)
        self.store = Path(self.temp.name) / "admission.sqlite3"
        self.now = 1000.0
        self.packet = b"Synthetic review packet\r\n{\"change\": 1}\n"
        self.route = ReviewRoute("included-primary", "review-account", "primary", True)
        self.transport = FakeTransport()
        self.grant_id = self.issue()

    def clock(self):
        return self.now

    def issue(self, **overrides):
        args = dict(
            store_path=self.store, packet=self.packet, case_id="case-1",
            reviewer_principal="reviewer-1", author_principal="author-1",
            route=self.route, expires_at=self.now + 60, max_tokens=256,
            clock=self.clock,
        )
        args.update(overrides)
        return issue_grant(**args)

    def dispatch(self, **overrides):
        args = dict(
            store_path=self.store, grant_id=self.grant_id, packet=self.packet,
            case_id="case-1", reviewer_principal="reviewer-1", route=self.route,
            fallback_available=False, request_id="request-1",
            transport=self.transport, clock=self.clock,
        )
        args.update(overrides)
        return dispatch_private_review(**args)

    def claim_count(self):
        with sqlite3.connect(self.store) as conn:
            return conn.execute("SELECT COUNT(*) FROM reviewer_claims").fetchone()[0]

    def test_matching_admission_records_claim_before_transport_and_case_receipt(self):
        def observe(session):
            # A second connection sees the committed claim while transport runs.
            claim = get_claim(self.grant_id, store_path=self.store)
            self.assertEqual(claim["request_id"], session.request_id)
            self.assertEqual(claim["session_id"], session.session_id)
            self.assertEqual(claim["packet_digest"], hashlib.sha256(self.packet).hexdigest())
            self.assertEqual(claim["claimed_at"], self.now)
            self.assertIsNone(claim["receipt"])
            self.assertEqual(claim["tools_allowed"], 0)
            self.assertEqual(claim["fallback_allowed"], 0)
            self.assertEqual(claim["parent_allowed"], 0)
            self.assertEqual(session.tools, [])
            self.assertEqual(session.history, ())
            self.assertEqual(session.fallback_routes, ())
            self.assertIsNone(session.parent_session_id)
            self.assertIsNone(session.thread_id)
            self.assertEqual(session.route, self.route)
            self.assertEqual(session.packet, self.packet)
            self.assertEqual(session.max_tokens, 256)
            self.now += 1

        self.transport.on_call = observe
        receipt = self.dispatch()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(receipt["grant_id"], self.grant_id)
        self.assertEqual(receipt["request_id"], "request-1")
        self.assertEqual(receipt["case_id"], "case-1")
        self.assertEqual(receipt["served_model"], self.transport.result.served_model)
        self.assertEqual(receipt["text"], self.transport.result.text)
        self.assertEqual(receipt["timestamp"], self.now)
        self.assertEqual(receipt["packet_digest"], packet_digest(self.packet))
        self.assertEqual(receipt["route_id"], self.route.route_id)
        self.assertEqual(receipt["account_id"], self.route.account_id)
        self.assertEqual(get_case_receipts("case-1", store_path=self.store), [receipt])
        self.assertEqual(get_case_receipts("another-case", store_path=self.store), [])
        self.assertEqual(get_claim(self.grant_id, store_path=self.store)["receipt"], receipt)
        self.assertEqual(self.claim_count(), 1)

    def test_binding_and_fallback_rejections_do_not_consume_or_dispatch(self):
        invocations = [
            {"packet": self.packet.replace(b"\r\n", b"\n")},
            {"case_id": "another-case"},
            {"reviewer_principal": "another-reviewer"},
            {"reviewer_principal": "author-1"},
            {"route": replace(self.route, account_id="another-account")},
            {"route": replace(self.route, route_id="another-route")},
            {"route": replace(self.route, model="another-model")},
            {"route": replace(self.route, included=False)},
            {"route": replace(self.route, fallback_routes=("secondary",))},
            {"fallback_available": True},
            {"fallback_available": None},
            {"fallback_available": 0},
            {"grant_id": "missing-grant"},
            {"request_id": ""},
            {"packet": bytearray(self.packet)},
        ]
        for invocation in invocations:
            with self.subTest(invocation=invocation):
                with self.assertRaises(AdmissionDenied):
                    self.dispatch(**invocation)
                self.assertEqual(self.transport.calls, [])
                self.assertEqual(self.claim_count(), 0)
        self.dispatch()  # Denied attempts did not burn the matching grant.
        self.assertEqual(len(self.transport.calls), 1)

    def test_revoked_grant_cannot_dispatch(self):
        revoke_grant(self.grant_id, store_path=self.store, clock=self.clock)
        with self.assertRaises(AdmissionDenied):
            self.dispatch()
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.claim_count(), 0)

    def test_expiry_boundary_cannot_dispatch(self):
        self.now += 60
        with self.assertRaises(AdmissionDenied):
            self.dispatch()
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.claim_count(), 0)

    def test_invalid_issuance_cannot_authorize_a_dispatch(self):
        for invalid in (
            {"reviewer_principal": "author-1"},
            {"route": replace(self.route, included=False)},
            {"route": replace(self.route, fallback_routes=("secondary",))},
            {"expires_at": self.now}, {"expires_at": float("nan")},
            {"expires_at": float("inf")}, {"reviewer_principal": ""},
            {"max_tokens": 0}, {"max_tokens": True},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(AdmissionDenied):
                    self.issue(**invalid)
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.claim_count(), 0)

    def test_missing_store_is_default_off_and_not_created_by_dispatch(self):
        missing = Path(self.temp.name) / "missing.sqlite3"
        with self.assertRaises(AdmissionDenied):
            self.dispatch(store_path=missing)
        self.assertFalse(missing.exists())
        self.assertEqual(self.transport.calls, [])

    def test_known_result_retry_returns_same_receipt_without_transport(self):
        receipt = self.dispatch()
        forbidden = FakeTransport(error=AssertionError("retry sent again"))
        for _ in range(2):
            self.assertEqual(self.dispatch(transport=forbidden), receipt)
        self.assertEqual(forbidden.calls, [])
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.claim_count(), 1)
        with self.assertRaises(AdmissionDenied):
            self.dispatch(request_id="another-wake")
        self.assertEqual(len(self.transport.calls), 1)
        # A cached result remains readable after expiry/revocation, never sent again.
        revoke_grant(self.grant_id, store_path=self.store, clock=self.clock)
        self.now += 100
        self.assertEqual(self.dispatch(transport=forbidden), receipt)
        self.assertEqual(forbidden.calls, [])

    def test_cached_results_still_require_the_original_binding(self):
        self.dispatch()
        for invalid in ({"packet": b"changed"}, {"reviewer_principal": "author-1"},
                        {"case_id": "another-case"}, {"fallback_available": True}):
            with self.subTest(invalid=invalid):
                with self.assertRaises(AdmissionDenied):
                    self.dispatch(**invalid)
        self.assertEqual(len(self.transport.calls), 1)

    def test_simultaneous_workers_share_one_claim_and_at_most_one_transport(self):
        for same_request in (True, False):
            with self.subTest(same_request=same_request):
                grant_id = self.issue()
                prior_receipts = get_case_receipts("case-1", store_path=self.store)
                start = threading.Barrier(2)
                release = threading.Event()
                transport = FakeTransport(release=release)

                def worker(index):
                    start.wait(timeout=5)
                    try:
                        return self.dispatch(
                            grant_id=grant_id, transport=transport,
                            request_id=f"concurrent-{same_request}-{0 if same_request else index}",
                        )
                    except AdmissionDenied as exc:
                        return exc

                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(worker, index) for index in range(2)]
                    try:
                        done, _ = wait(futures, timeout=5, return_when=FIRST_COMPLETED)
                        self.assertEqual(len(done), 1)
                        loser = next(iter(done)).result()
                        self.assertIsInstance(loser, ReconciliationRequired)
                        self.assertEqual(loser.grant_id, grant_id)
                        self.assertEqual(get_case_receipts("case-1", store_path=self.store),
                                         prior_receipts)
                    finally:
                        release.set()
                    outcomes = [future.result(timeout=5) for future in futures]
                receipts = [item for item in outcomes if isinstance(item, dict)]
                self.assertEqual(len(receipts), 1)
                self.assertEqual(len(transport.calls), 1)
                self.assertEqual(get_claim(grant_id, store_path=self.store)["receipt"], receipts[0])
        self.assertEqual(self.claim_count(), 2)

    def test_interruption_before_session_construction_keeps_claim_consumed(self):
        with patch("hermes_cli.reviewer_admission.ReviewSession", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.dispatch()
        self.assertEqual(self.transport.calls, [])
        self.assert_unresolved_retry()

    def assert_unresolved_retry(self):
        calls_before = len(self.transport.calls)
        for request_id in ("request-1", "repeated-wake"):
            with self.assertRaises(ReconciliationRequired) as raised:
                self.dispatch(request_id=request_id)
            self.assertEqual(raised.exception.request_id, "request-1")
            self.assertEqual(raised.exception.grant_id, self.grant_id)
        self.assertEqual(len(self.transport.calls), calls_before)
        claim = get_claim(self.grant_id, store_path=self.store)
        self.assertEqual(claim["request_id"], "request-1")
        self.assertIsNone(claim["receipt"])
        self.assertEqual(self.claim_count(), 1)
        self.assertEqual(get_case_receipts("case-1", store_path=self.store), [])

    def test_transport_error_is_ambiguous_and_never_retried(self):
        self.transport.error = TimeoutError("synthetic ambiguous timeout")
        with self.assertRaises(TimeoutError):
            self.dispatch()
        self.assertEqual(len(self.transport.calls), 1)
        self.assert_unresolved_retry()

    def test_interruption_after_response_before_receipt_does_not_replay(self):
        with patch("hermes_cli.reviewer_admission.reconcile_claim", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.dispatch()
        self.assertEqual(len(self.transport.calls), 1)
        self.assert_unresolved_retry()

    def test_invalid_transport_result_leaves_an_unresolved_claim(self):
        self.transport.result = ReviewResult("result without served model", "")
        with self.assertRaises(AdmissionDenied):
            self.dispatch()
        self.assert_unresolved_retry()

    def test_reconciliation_requires_exact_claim_and_preserves_known_result(self):
        self.transport.error = TimeoutError("unknown provider outcome")
        with self.assertRaises(TimeoutError):
            self.dispatch()
        for grant_id, request_id in (("other-grant", "request-1"),
                                     (self.grant_id, "other-request")):
            with self.subTest(grant_id=grant_id, request_id=request_id):
                with self.assertRaises(AdmissionDenied):
                    reconcile_claim(store_path=self.store, grant_id=grant_id,
                                    request_id=request_id, result=self.transport.result)
        receipt = reconcile_claim(
            store_path=self.store, grant_id=self.grant_id, request_id="request-1",
            result=self.transport.result, clock=self.clock,
        )
        self.assertEqual(self.dispatch(), receipt)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(get_case_receipts("case-1", store_path=self.store), [receipt])
        self.assertEqual(reconcile_claim(
            store_path=self.store, grant_id=self.grant_id, request_id="request-1",
            result=self.transport.result, clock=self.clock), receipt)
        with self.assertRaises(AdmissionDenied):
            reconcile_claim(store_path=self.store, grant_id=self.grant_id,
                            request_id="request-1", result=ReviewResult("conflict", "other"))
        self.assertEqual(self.dispatch(), receipt)
        self.assertEqual(self.claim_count(), 1)

    def test_only_new_grant_and_request_can_dispatch_after_ambiguous_outcome(self):
        self.transport.error = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.dispatch()
        self.transport.error = None
        new_grant = self.issue()
        with self.assertRaises(AdmissionDenied):
            self.dispatch(grant_id=new_grant)  # Request IDs cannot move across grants.
        self.assertEqual(len(self.transport.calls), 1)
        receipt = self.dispatch(grant_id=new_grant, request_id="request-2")
        self.assertEqual(receipt["grant_id"], new_grant)
        self.assertEqual(len(self.transport.calls), 2)
        self.assertNotEqual(self.transport.calls[0].session_id, self.transport.calls[1].session_id)
        self.assertIsNone(get_claim(self.grant_id, store_path=self.store)["receipt"])
        self.assertEqual(self.claim_count(), 2)

    def test_ordinary_oneshot_and_template_contract_without_admission(self):
        # Import the real one-shot in a subprocess so its auxiliary import can be
        # mocked without optional SDK packages or leaking mocks into CI tests.
        code = '''
import sys
from types import ModuleType
from unittest.mock import Mock
aux = ModuleType("agent.auxiliary_client")
aux.call_llm = Mock(return_value="  ```\\nfeat: synthetic change\\n```  ")
aux.extract_content_or_reasoning = lambda response: response
sys.modules[aux.__name__] = aux
from agent.oneshot import render_template, run_oneshot
variables = {"diff": "+payload = {value}", "recent_commits": "fix: synthetic prior"}
instructions, user_input = render_template("commit_message", variables)
assert variables["diff"] in user_input
assert variables["recent_commits"] in user_input
runtime = {"provider": "synthetic", "model": "ordinary-model"}
result = run_oneshot(template="commit_message", variables=variables, main_runtime=runtime)
assert result == "feat: synthetic change"
aux.call_llm.assert_called_once_with(
    task="title_generation", messages=[{"role": "system", "content": instructions},
    {"role": "user", "content": user_input}], max_tokens=1024, temperature=0.3,
    timeout=60.0, main_runtime=runtime)
aux.call_llm.reset_mock()
assert run_oneshot(instructions="be brief", user_input="synthetic input") == result
assert aux.call_llm.call_args.kwargs["main_runtime"] is None
assert "hermes_cli.reviewer_admission" not in sys.modules
'''
        env = dict(os.environ, HOME=self.temp.name, HERMES_HOME=self.temp.name,
                   PYTHONPATH=str(REPO), PYTHONDONTWRITEBYTECODE="1")
        process = subprocess.run([sys.executable, "-c", code], cwd=REPO,
                                 env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.claim_count(), 0)


if __name__ == "__main__":
    unittest.main()
