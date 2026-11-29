"""Synthetic CLI and isolated transport coverage; all provider I/O is mocked."""

import argparse
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import fields, replace
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from hermes_cli.reviewer_admission import (
    AdmissionDenied, ReviewResult, ReviewRoute, ReviewSession, get_claim, issue_grant,
)
from hermes_cli import reviewer_admission_cmd as cmd


REPO = Path(__file__).resolve().parents[2]


def response(text="Synthetic review", model="actual-served-model"):
    return SimpleNamespace(
        model=model, choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
    )


class NoNetworkTests(unittest.TestCase):
    def setUp(self):
        for target in ("socket.socket", "socket.create_connection"):
            guard = patch(target, side_effect=AssertionError("network is forbidden"))
            guard.start()
            self.addCleanup(guard.stop)


class ReviewerAdmissionCommandTests(NoNetworkTests):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory(prefix=".reviewer-cli-test-", dir=REPO)
        self.addCleanup(self.temp.cleanup)
        self.store = Path(self.temp.name) / "admission.sqlite3"
        self.packet = b"Synthetic packet\r\nexact bytes\x00\xff\n"
        self.packet_path = Path(self.temp.name) / "packet.bin"
        self.packet_path.write_bytes(self.packet)
        self.parser = argparse.ArgumentParser()
        cmd.register_reviewer_admission_subparser(self.parser.add_subparsers(dest="command"))
        self.transport = Mock(return_value=ReviewResult("Synthetic review", "served-primary"))
        complete_patch = patch.object(
            cmd, "_single_attempt_complete", side_effect=AssertionError("unmocked completion"),
        )
        self.complete = complete_patch.start()
        self.addCleanup(complete_patch.stop)

    def argv(self, action, **overrides):
        options = {"store": self.store}
        if action in ("revoke", "status", "dispatch"):
            options["grant-id"] = getattr(self, "grant_id", "unknown-grant")
        if action in ("issue", "dispatch"):
            options.update({
                "packet": self.packet_path, "case-id": "case-synthetic",
                "reviewer": "reviewer-synthetic", "route-id": "included-primary",
                "account-id": "review-account", "model": "primary", "included": True,
            })
        if action == "issue":
            options.update({"author": "author-synthetic", "expires-in": 600})
        if action == "dispatch":
            options["request-id"] = "request-original"
        if "expires_at" in overrides:
            options.pop("expires-in", None)
        options.update({key.replace("_", "-"): value for key, value in overrides.items()})
        argv = ["reviewer-admission", action]
        for key, value in options.items():
            if value is None or value is False:
                continue
            argv.append("--" + key)
            if value is not True:
                argv.append(str(value))
        return argv

    def run_cli(self, action, *, transport=None, **overrides):
        args = self.parser.parse_args(self.argv(action, **overrides))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = args.func(args, transport=transport)
        return rc, out.getvalue(), err.getvalue()

    def issue(self, **overrides):
        rc, out, err = self.run_cli("issue", **overrides)
        self.assertEqual((rc, err), (0, ""))
        issued = json.loads(out)
        self.grant_id = issued["grant_id"]
        return issued

    def test_issue_status_dispatch_receipt_and_exact_byte_digest(self):
        issued = self.issue(max_tokens=321)
        digest = hashlib.sha256(self.packet).hexdigest()
        self.assertEqual(issued["packet_digest"], digest)
        rc, out, err = self.run_cli("status")
        self.assertEqual((rc, err), (0, ""))
        status = json.loads(out)
        self.assertEqual(status["grant"]["grant_id"], self.grant_id)
        self.assertEqual(status["grant"]["packet_digest"], digest)
        self.assertIsNone(status["claim"])
        self.assertIsNone(status["receipt"])

        def observe(session):
            claim = get_claim(self.grant_id, store_path=self.store)
            self.assertEqual(claim["session_id"], session.session_id)
            self.assertIsNone(claim["receipt"])
            self.assertEqual(session.packet, self.packet)
            self.assertEqual(session.max_tokens, 321)
            return ReviewResult("Synthetic review", "served-primary")

        self.transport.side_effect = observe
        rc, out, err = self.run_cli("dispatch", transport=self.transport)
        self.assertEqual((rc, err), (0, ""))
        receipt = json.loads(out)
        self.assertEqual(receipt["packet_digest"], digest)
        self.assertEqual(receipt["grant_id"], self.grant_id)
        for key in ("grant_id", "packet_digest", "session_id", "claimed_at", "timestamp"):
            self.assertIn(key, receipt)
        for key in ("text", "served_model", "request_id", "case_id", "reviewer_principal",
                    "author_principal", "route_id", "account_id", "model"):
            self.assertNotIn(key, receipt)
        self.assertTrue(receipt["text_present"])
        self.assertEqual(receipt["text_chars"], len("Synthetic review"))
        self.assertTrue(receipt["receipt_written"])
        stored = get_claim(self.grant_id, store_path=self.store)["receipt"]
        self.assertEqual(stored["text"], "Synthetic review")
        self.assertEqual(stored["served_model"], "served-primary")
        artifact = cmd._receipt_artifact_path(self.store, receipt["grant_id"], receipt["session_id"])
        self.assertEqual(oct(artifact.stat().st_mode & 0o777), "0o600")
        self.assertEqual(json.loads(artifact.read_text())["text"], "Synthetic review")
        self.transport.assert_called_once()
        rc, out, err = self.run_cli("status", case_id="case-synthetic")
        self.assertEqual((rc, err), (0, ""))
        status = json.loads(out)
        self.assertEqual(status["receipt"], receipt)
        self.assertEqual(status["receipts"], [receipt])
        self.assertEqual(status["receipt_count"], 1)
        self.complete.assert_not_called()

    def test_missing_store_is_default_off_for_all_read_and_dispatch_paths(self):
        for action, overrides in (
            ("revoke", {}), ("status", {}),
            ("status", {"grant_id": None, "case_id": "case-synthetic"}), ("dispatch", {}),
        ):
            with self.subTest(action=action, overrides=overrides):
                rc, out, err = self.run_cli(action, transport=self.transport, **overrides)
                self.assertEqual(rc, 1)
                self.assertEqual(out, "")
                self.assertIn("admission denied", err)
                self.assertFalse(self.store.exists())
        self.transport.assert_not_called()
        self.complete.assert_not_called()

    def test_issue_refuses_author_reviewer_expiry_and_invalid_token_limits(self):
        for overrides in (
            {"reviewer": "author-synthetic"},
            {"expires_at": time.time() - 1},
            {"expires_in": -60},
            {"expires_in": 0},
            {"expires_at": "nan"},
            {"expires_in": "inf"},
            {"max_tokens": 0},
            {"reviewer": " reviewer-synthetic"},
        ):
            with self.subTest(overrides=overrides):
                rc, out, err = self.run_cli("issue", **overrides)
                self.assertEqual((rc, out), (1, ""))
                self.assertIn("admission denied", err)
        self.complete.assert_not_called()

    def test_absolute_expiry_and_default_token_limit(self):
        expiry = time.time() + 300
        self.issue(expires_at=expiry)
        rc, out, err = self.run_cli("status")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(json.loads(out)["grant"]["expires_at"], expiry)
        self.assertEqual(json.loads(out)["grant"]["max_tokens"], 1024)

    def test_dispatch_refuses_every_binding_mismatch_without_claiming(self):
        self.issue()
        changed_packet = Path(self.temp.name) / "changed.bin"
        changed_packet.write_bytes(self.packet.replace(b"\r\n", b"\n"))
        for overrides in (
            {"packet": changed_packet}, {"case_id": "other-case"},
            {"reviewer": "other-reviewer"}, {"reviewer": "author-synthetic"},
            {"route_id": "other-route"}, {"account_id": "other-account"},
            {"model": "other-model"}, {"grant_id": "unknown-grant"},
            {"request_id": " noncanonical"}, {"request_id": ""},
        ):
            with self.subTest(overrides=overrides):
                rc, out, err = self.run_cli("dispatch", transport=self.transport, **overrides)
                self.assertEqual((rc, out), (1, ""))
                self.assertTrue(err)
                self.assertIsNone(get_claim(self.grant_id, store_path=self.store))
        self.transport.assert_not_called()

    def test_dispatch_refuses_expired_grant(self):
        self.grant_id = issue_grant(
            store_path=self.store, packet=self.packet, case_id="case-synthetic",
            reviewer_principal="reviewer-synthetic", author_principal="author-synthetic",
            route=ReviewRoute("included-primary", "review-account", "primary", True),
            expires_at=time.time() - 30, clock=lambda: time.time() - 60,
        )
        rc, out, err = self.run_cli("dispatch", transport=self.transport)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("admission denied", err)
        self.transport.assert_not_called()

    def test_unknown_grant_refused_by_revoke_and_status(self):
        self.issue()
        for action in ("revoke", "status"):
            with self.subTest(action=action):
                rc, out, err = self.run_cli(action, grant_id="unknown-grant")
                self.assertEqual((rc, out), (1, ""))
                self.assertIn("admission denied", err)

    def test_completed_dispatch_returns_original_receipt_without_resending(self):
        self.issue()
        rc, original, err = self.run_cli("dispatch", transport=self.transport)
        self.assertEqual((rc, err), (0, ""))
        forbidden = Mock(side_effect=AssertionError("must not resend"))
        for _ in range(2):
            self.assertEqual(self.run_cli("dispatch", transport=forbidden), (0, original, ""))
        rc, out, err = self.run_cli("dispatch", transport=forbidden, request_id="other-request")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("admission denied", err)
        forbidden.assert_not_called()
        self.transport.assert_called_once()

    def test_unresolved_claim_reports_original_request_and_does_not_retry(self):
        self.issue()
        self.transport.side_effect = TimeoutError("api_key=synthetic-secret; packet body")
        rc, out, err = self.run_cli("dispatch", transport=self.transport)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("reconcile", err)
        self.assertNotIn("synthetic-secret", err)
        for request_id in ("request-original", "request-new-wake"):
            rc, out, err = self.run_cli("dispatch", transport=self.transport, request_id=request_id)
            self.assertEqual((rc, out), (3, ""))
            self.assertNotIn("request-original", err)
            self.assertIn("reconciliation required", err)
        self.transport.assert_called_once()
        rc, out, err = self.run_cli("status")
        self.assertEqual((rc, err), (0, ""))
        status = json.loads(out)
        self.assertIsNotNone(status["claim"])
        self.assertNotIn("request_id", status["claim"])
        self.assertIsNone(status["receipt"])
        self.assertEqual(status["grant"]["state"], "claimed")
        self.assertEqual(get_claim(self.grant_id, store_path=self.store)["request_id"], "request-original")

    def test_request_identifier_cannot_move_to_another_grant(self):
        self.issue()
        self.assertEqual(self.run_cli("dispatch", transport=self.transport)[0], 0)
        self.issue()
        rc, out, err = self.run_cli("dispatch", transport=self.transport)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("admission denied", err)
        self.transport.assert_called_once()

    def test_revoke_blocks_new_dispatch_and_retains_completed_receipts(self):
        self.issue()
        for _ in range(2):
            self.assertEqual(self.run_cli("revoke")[0], 0)
        rc, out, err = self.run_cli("dispatch", transport=self.transport)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("admission denied", err)
        self.transport.assert_not_called()
        self.issue()
        rc, original, err = self.run_cli("dispatch", transport=self.transport)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(self.run_cli("revoke")[0], 0)
        rc, out, err = self.run_cli("status")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(json.loads(out)["receipt"], json.loads(original))
        self.assertIsNotNone(json.loads(out)["grant"]["revoked_at"])

    def test_allowlist_output_never_echoes_secrets_from_any_input_path(self):
        secrets = (
            'api_key="prefix"synthetic-concat-secret',
            "password: `synthetic-backtick-secret`",
            "https://user:alpha:synthetic-colon-secret@example.invalid",
        )
        for index, secret in enumerate(secrets):
            with self.subTest(secret=secret):
                request_id = f"request-allowlist-{index}"
                rc, out, err = self.run_cli(
                    "issue", case_id=secret, route_id=secret,
                    account_id=secret, model=secret,
                )
                self.assertEqual(rc, 0, err)
                for blob in (out, err):
                    self.assertNotIn(secret, blob)
                grant_id = json.loads(out)["grant_id"]
                self.grant_id = grant_id
                transport = Mock(return_value=ReviewResult(secret, secret))
                rc, out, err = self.run_cli(
                    "dispatch", transport=transport, request_id=request_id,
                    case_id=secret, route_id=secret, account_id=secret, model=secret,
                )
                self.assertEqual(rc, 0, err)
                for blob in (out, err):
                    self.assertNotIn(secret, blob)
                receipt = json.loads(out)
                self.assertNotIn("text", receipt)
                self.assertTrue(receipt["text_present"])
                self.assertEqual(receipt["text_chars"], len(secret))
                stored = get_claim(grant_id, store_path=self.store)["receipt"]
                self.assertEqual(stored["text"], secret)
                rc, out, err = self.run_cli("status", case_id=secret)
                self.assertEqual((rc, err), (0, ""))
                self.assertNotIn(secret, out)
                debug_log = Path(str(self.store) + ".debug.log")
                if debug_log.is_file():
                    self.assertEqual(oct(debug_log.stat().st_mode & 0o777), "0o600")

    def test_status_and_dispatch_strip_unknown_secret_fields_and_nested_blobs(self):
        self.issue()
        self.assertEqual(self.run_cli("dispatch", transport=self.transport)[0], 0)
        claim = get_claim(self.grant_id, store_path=self.store)
        receipt = claim["receipt"]
        receipt.update({
            "api_key": "synthetic-key", "token": "synthetic-token",
            "Authorization": "synthetic-auth", "env": {"CREDENTIAL": "synthetic-env"},
            "packet": self.packet.decode("latin-1"), "blob": {"secret": "synthetic-blob"},
            "text": (
                "Authorization: Bearer synthetic-secret\n"
                "Authorization: Basic c3ludGhldGljOnNlY3JldA==\n"
                "Authorization: Digest username=\"x\", response=\"synthetic-digest-secret\"\n"
                "api_key=synthetic-inline-key\n"
                "token=synthetic-bare-token\n"
                "password: synthetic-password\n"
                "password: \"synthetic quoted password\"\n"
                "password: \"two words with an apostrophe's secret\"\n"
                "{\"api_key\": \"synthetic-json-secret\"}\n"
                "{\"Authorization\": \"Bearer xyz-secret\"}\n"
                "Authorization=Bearer synthetic-eq-bearer\n"
                "Authorization=Basic synthetic-eq-basic\n"
                "password: `synthetic backtick password`\n"
                "https://user:synthetic-url-secret@example.invalid\n"
                "https://user:alpha:synthetic-colon-secret@example.invalid\n"
                "api_key=\"prefix\"synthetic-concat-secret"
            ),
        })
        with closing(sqlite3.connect(self.store)) as conn, conn:
            conn.execute(
                "UPDATE reviewer_claims SET receipt_json = ? WHERE grant_id = ?",
                (json.dumps(receipt), self.grant_id),
            )
        for action, overrides in (
            ("status", {}),
            ("status", {"grant_id": None, "case_id": "case-synthetic"}),
            ("status", {"case_id": "case-synthetic"}), ("dispatch", {}),
        ):
            with self.subTest(action=action, overrides=overrides):
                rc, out, err = self.run_cli(action, transport=self.transport, **overrides)
                self.assertEqual((rc, err), (0, ""))
                self.assertIn(self.grant_id, out)
                lowered = out.lower()
                for secret in ("synthetic-key", "synthetic-token", "synthetic-auth",
                               "synthetic-env", "synthetic-blob", "synthetic-secret",
                               "synthetic-inline-key", "synthetic-password",
                               "synthetic quoted password", "synthetic-json-secret",
                               "synthetic-digest-secret", "synthetic-bare-token",
                               "apostrophe's secret", "xyz-secret",
                               "synthetic-eq-bearer", "synthetic-eq-basic",
                               "c3ludGhldGljOnNlY3JldA==", "Synthetic packet",
                               "synthetic backtick password", "synthetic-url-secret",
                               "synthetic-colon-secret", "synthetic-concat-secret"):
                    self.assertNotIn(secret.lower(), lowered)
                def reject_secret_keys(value):
                    if isinstance(value, dict):
                        for key in ("api_key", "token", "Authorization", "packet", "env", "blob"):
                            self.assertNotIn(key, value)
                        for inner in value.values():
                            reject_secret_keys(inner)
                    elif isinstance(value, list):
                        for inner in value:
                            reject_secret_keys(inner)
                reject_secret_keys(json.loads(out))
                def reject_text_key(value):
                    if isinstance(value, dict):
                        self.assertNotIn("text", value)
                        self.assertNotIn("served_model", value)
                        for inner in value.values():
                            reject_text_key(inner)
                    elif isinstance(value, list):
                        for inner in value:
                            reject_text_key(inner)
                reject_text_key(json.loads(out))
                self.assertNotIn("synthetic review", out.lower())
        # Use a valid unclaimed grant so the failure and reconciliation
        # paths actually run (an unknown grant is refused before transport).
        self.issue()
        rc, out, err = self.run_cli(
            "dispatch", transport=Mock(side_effect=RuntimeError("synthetic timeout")),
            request_id="api_key=synthetic-request-secret",
        )
        self.assertEqual((rc, out), (1, ""))
        self.assertNotIn("synthetic-request-secret", err.lower())
        rc, out, err = self.run_cli(
            "dispatch", transport=Mock(side_effect=AssertionError("must not resend")),
            request_id="api_key=synthetic-request-secret",
        )
        self.assertEqual((rc, out), (3, ""))
        self.assertNotIn("synthetic-request-secret", err.lower())
        self.transport.assert_called_once()
        # Backtick-quoted values and URL userinfo must not leak on failure or reconcile.
        for request_id in (
            "password: `synthetic-backtick-secret`",
            "https://user:synthetic-url-secret@example.invalid",
            "https://user:alpha:synthetic-colon-secret@example.invalid",
            'api_key="prefix"synthetic-concat-secret',
        ):
            self.issue()
            rc, out, err = self.run_cli(
                "dispatch", transport=Mock(side_effect=RuntimeError("synthetic timeout")),
                request_id=request_id,
            )
            self.assertEqual((rc, out), (1, ""))
            lowered = err.lower()
            self.assertNotIn("synthetic-backtick-secret", lowered)
            self.assertNotIn("synthetic-url-secret", lowered)
            self.assertNotIn("synthetic-colon-secret", lowered)
            self.assertNotIn("alpha:synthetic", lowered)
            self.assertNotIn("synthetic-concat-secret", lowered)
            rc, out, err = self.run_cli(
                "dispatch", transport=Mock(side_effect=AssertionError("must not resend")),
                request_id=request_id,
            )
            self.assertEqual((rc, out), (3, ""))
            lowered = err.lower()
            self.assertNotIn("synthetic-backtick-secret", lowered)
            self.assertNotIn("synthetic-url-secret", lowered)
            self.assertNotIn("synthetic-colon-secret", lowered)
            self.assertNotIn("alpha:synthetic", lowered)
            self.assertNotIn("synthetic-concat-secret", lowered)
        # Argparse conversion and usage errors must be sanitized too.
        for argv in (
            self.argv("issue", max_tokens="api_key=synthetic-parse-secret"),
            self.argv("issue", expires_at="api_key=synthetic-parse-secret"),
            self.argv("status") + ["--api-key=synthetic-parse-secret"],
            self.argv("status") + ["--api-key", "synthetic-parse-secret"],
            self.argv("status") + ["--access-token", "synthetic-parse-secret"],
            self.argv("status") + ["--api-key=leading synthetic-parse-secret"],
            self.argv("status") + ["--api-key=leading\nsynthetic-parse-secret"],
            self.argv("status") + ["--api-key=leading --synthetic-parse-secret"],
            self.argv("issue", max_tokens="api_key=leading synthetic-parse-secret"),
            self.argv("issue") + ["--included=api_key=leading synthetic-parse-secret"],
            self.argv("issue") + ["--included=api_key=leading\nsynthetic-parse-secret"],
            self.argv("status") + ["--help=api_key=leading synthetic-parse-secret"],
            self.argv("status") + ['--api-key="prefix"synthetic-parse-secret'],
        ):
            errbuf = io.StringIO()
            with redirect_stderr(errbuf), self.assertRaises(SystemExit) as raised:
                self.parser.parse_args(argv)
            self.assertEqual(raised.exception.code, 2)
            err = errbuf.getvalue().lower()
            self.assertNotIn("synthetic-parse-secret", err)

    def test_default_transport_calls_mocked_complete_and_uses_response_model(self):
        self.issue()
        self.complete.side_effect = None
        self.complete.return_value = response(model="actual-response-model")
        rc, out, err = self.run_cli("dispatch")
        self.assertEqual((rc, err), (0, ""))
        self.assertNotIn("served_model", json.loads(out))
        self.assertNotIn("actual-response-model", out)
        self.assertEqual(
            get_claim(self.grant_id, store_path=self.store)["receipt"]["served_model"],
            "actual-response-model",
        )
        self.complete.assert_called_once()

    def test_fallback_and_ineligible_routes_cannot_be_expressed(self):
        for action in ("issue", "dispatch"):
            for extra in (["false"], ["--fallback-available"], ["--fallback-routes", "other"],
                          ["--no-included"], ["--fallback", "other"]):
                with self.subTest(action=action, extra=extra):
                    with patch.object(cmd, "dispatch_private_review") as dispatch:
                        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                            self.parser.parse_args(self.argv(action) + extra)
                        self.assertEqual(raised.exception.code, 2)
                        dispatch.assert_not_called()
        args = self.parser.parse_args(self.argv("dispatch"))
        for field, value in (("fallback_available", True), ("included", False)):
            with self.subTest(field=field):
                modified = argparse.Namespace(**{**vars(args), field: value})
                with patch.object(cmd, "dispatch_private_review") as dispatch:
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(cmd.cmd_reviewer_admission(modified), 1)
                    dispatch.assert_not_called()

    def test_parser_registration_and_required_arguments(self):
        self.assertFalse(self.store.exists())
        for action in ("issue", "revoke", "status", "dispatch"):
            args = self.parser.parse_args(self.argv(action))
            self.assertIs(args.func, cmd.cmd_reviewer_admission)
            self.assertEqual(args.admission_command, action)
            required = ["--store"]
            if action in ("issue", "dispatch"):
                required += ["--packet", "--case-id", "--reviewer", "--route-id",
                             "--account-id", "--model", "--included"]
            if action == "issue":
                required += ["--author", "--expires-in"]
            if action in ("revoke", "dispatch"):
                required += ["--grant-id"]
            if action == "dispatch":
                required += ["--request-id"]
            for flag in required:
                with self.subTest(action=action, flag=flag):
                    argv = self.argv(action)
                    start = argv.index(flag)
                    del argv[start:start + (1 if flag == "--included" else 2)]
                    with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                        self.parser.parse_args(argv)
                    self.assertEqual(raised.exception.code, 2)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.parser.parse_args(["reviewer-admission"])
        rc, out, err = self.run_cli("status", grant_id=None)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("admission denied", err)
        self.assertFalse(self.store.exists())
        self.complete.assert_not_called()

    def test_other_command_argparse_errors_are_not_sanitized(self):
        root = argparse.ArgumentParser(prog="hermes")
        subparsers = root.add_subparsers(dest="command")
        other = subparsers.add_parser("send")
        other.add_argument("message")
        cmd.register_reviewer_admission_subparser(subparsers)
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            root.parse_args(["send", "hello", "--not-a-real-reviewer-admission-flag"])
        self.assertEqual(raised.exception.code, 2)
        text = err.getvalue()
        self.assertIn("not-a-real-reviewer-admission-flag", text)
        self.assertNotIn("invalid or unrecognized arguments", text)
        secret_argv = self.argv("status") + ["--api-key=synthetic-parse-secret"]
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit):
            self.parser.parse_args(secret_argv)
        self.assertNotIn("synthetic-parse-secret", err.getvalue())

    def test_unexpected_error_uses_catalog_and_drops_secret(self):
        secret = 'api_key="prefix"synthetic-concat-secret'
        self.issue()
        with patch.object(cmd, "get_case_receipts", side_effect=ValueError("case_id=" + secret)):
            rc, out, err = self.run_cli("status", grant_id=None, case_id="case-synthetic")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("unexpected error", err)
        self.assertNotIn("admission denied", err)
        self.assertNotIn(secret, err)
        self.assertNotIn("synthetic-concat-secret", err)
        self.assertNotIn("case_id=", err)

    def test_missing_packet_is_reported_without_dispatching(self):
        for action in ("issue", "dispatch"):
            rc, out, err = self.run_cli(
                action, packet=Path(self.temp.name) / "missing.bin", transport=self.transport,
            )
            self.assertEqual((rc, out), (1, ""))
            self.assertIn("cannot read packet", err)
        self.transport.assert_not_called()


class TrustedReviewTransportTests(NoNetworkTests):
    def setUp(self):
        super().setUp()
        self.session = ReviewSession(
            "session-synthetic", "request-synthetic", b"Synthetic packet\r\n",
            ReviewRoute("included-primary", "review-account", "primary", True), 256,
        )

    def test_clean_session_makes_one_call_and_returns_actual_served_model(self):
        complete = Mock(return_value=response())
        self.assertEqual(
            cmd.trusted_review_transport(self.session, complete=complete),
            ReviewResult("Synthetic review", "actual-served-model"),
        )
        complete.assert_called_once_with(self.session)

    def test_contaminated_sessions_are_refused_before_completion(self):
        session_fields = {
            field.name: getattr(self.session, field.name) for field in fields(self.session)
        }
        session_fields["tools"] = []
        for field, value in (
            ("tools", ["shell"]), ("parent_session_id", "parent"), ("thread_id", "thread"),
            ("history", ("prior message",)), ("fallback_routes", ("other",)),
            ("packet", bytearray(b"mutable")), ("packet", "decoded text"),
            ("max_tokens", 0), ("max_tokens", -1), ("max_tokens", True),
            ("route", replace(self.session.route, included=False)),
            ("route", replace(self.session.route, fallback_routes=("other",))),
        ):
            with self.subTest(field=field, value=value):
                complete = Mock()
                contaminated = SimpleNamespace(**{**session_fields, field: value})
                with self.assertRaises(AdmissionDenied):
                    cmd.trusted_review_transport(contaminated, complete=complete)
                complete.assert_not_called()

    def test_completion_failure_is_not_retried(self):
        complete = Mock(side_effect=TimeoutError("synthetic timeout"))
        with self.assertRaises(TimeoutError):
            cmd.trusted_review_transport(self.session, complete=complete)
        complete.assert_called_once_with(self.session)

    def test_missing_response_model_or_text_is_not_invented_or_retried(self):
        for result in (response(model=""), response(model=None), response(text=None),
                       response(model=" noncanonical")):
            complete = Mock(return_value=result)
            with self.subTest(result=result), self.assertRaises(RuntimeError):
                cmd.trusted_review_transport(self.session, complete=complete)
            complete.assert_called_once()

    def route_env(self, **overrides):
        binding = {
            "account_id": "review-account", "model": "primary",
            "base_url": "https://review.invalid/v1", "api_key_env": "SYNTHETIC_REVIEW_KEY",
        }
        binding.update(overrides)
        return {
            "HERMES_REVIEWER_ADMISSION_ROUTES": json.dumps({"included-primary": binding}),
            "SYNTHETIC_REVIEW_KEY": "synthetic-credential",
        }

    def sdk_mocks(self):
        openai = ModuleType("openai")
        openai.OpenAI = MagicMock()
        client = openai.OpenAI.return_value.__enter__.return_value
        client.chat.completions.create.return_value = response()
        httpx = ModuleType("httpx")
        httpx.Client = MagicMock()
        return openai, httpx, client

    def test_default_complete_pins_route_and_disables_sdk_retries_and_redirects(self):
        openai, httpx, client = self.sdk_mocks()
        with patch.dict(sys.modules, {"openai": openai, "httpx": httpx}):
            with patch.dict(cmd.os.environ, self.route_env(), clear=True):
                result = cmd.trusted_review_transport(self.session)
        self.assertEqual(result.served_model, "actual-served-model")
        httpx.Client.assert_called_once_with(follow_redirects=False, trust_env=False, timeout=60.0)
        openai.OpenAI.assert_called_once_with(
            api_key="synthetic-credential", base_url="https://review.invalid/v1",
            max_retries=0, timeout=60.0, organization="", project="",
            http_client=httpx.Client.return_value.__enter__.return_value,
        )
        client.chat.completions.create.assert_called_once_with(
            model="primary", messages=[{"role": "user", "content": "Synthetic packet\r\n"}],
            max_tokens=256,
        )

    def test_default_complete_does_not_retry_or_fallback_on_sdk_failure(self):
        openai, httpx, client = self.sdk_mocks()
        client.chat.completions.create.side_effect = TimeoutError("synthetic timeout")
        with patch.dict(sys.modules, {"openai": openai, "httpx": httpx}):
            with patch.dict(cmd.os.environ, self.route_env(), clear=True):
                with self.assertRaises(TimeoutError):
                    cmd.trusted_review_transport(self.session)
        openai.OpenAI.assert_called_once()
        client.chat.completions.create.assert_called_once()

    def test_default_complete_fails_closed_without_exact_explicit_route(self):
        openai, httpx, _ = self.sdk_mocks()
        configurations = [{}, self.route_env(account_id="other-account"),
                          self.route_env(model="other-model"), self.route_env(base_url="http://review.invalid"),
                          self.route_env(base_url="https://user:pass@review.invalid"),
                          self.route_env(base_url="https://review.invalid?credential=synthetic"),
                          self.route_env(api_key_env="MISSING_SYNTHETIC_KEY"),
                          {"HERMES_REVIEWER_ADMISSION_ROUTES": "invalid JSON"}]
        with patch.dict(sys.modules, {"openai": openai, "httpx": httpx}):
            for env in configurations:
                with self.subTest(env=env), patch.dict(cmd.os.environ, env, clear=True):
                    with self.assertRaisesRegex(RuntimeError, "route is unavailable or does not match"):
                        cmd.trusted_review_transport(self.session)
        openai.OpenAI.assert_not_called()
        httpx.Client.assert_not_called()

    def test_binary_packet_fails_before_client_io(self):
        openai, httpx, _ = self.sdk_mocks()
        with patch.dict(sys.modules, {"openai": openai, "httpx": httpx}):
            with patch.dict(cmd.os.environ, self.route_env(), clear=True):
                with self.assertRaises(UnicodeDecodeError):
                    cmd.trusted_review_transport(replace(self.session, packet=b"\xff"))
        openai.OpenAI.assert_not_called()
        httpx.Client.assert_not_called()


    def test_sdk_debug_logging_does_not_leak_request_body(self):
        try:
            import logging
            import httpx
            from openai import OpenAI  # noqa: F401
        except ImportError:
            self.skipTest("openai and httpx are required for the real-SDK logging regression")
        secret = 'api_key="prefix"synthetic-concat-secret'
        session = replace(self.session, packet=secret.encode("utf-8"))
        completion = {
            "id": "chatcmpl-synthetic",
            "object": "chat.completion",
            "created": 0,
            "model": "primary",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "Synthetic review"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

        def handler(request):
            return httpx.Response(200, json=completion, request=request)

        class MockedClient(httpx.Client):
            def __init__(self, *args, **kwargs):
                kwargs["transport"] = httpx.MockTransport(handler)
                super().__init__(*args, **kwargs)

        out, err = io.StringIO(), io.StringIO()
        openai_logger = logging.getLogger("openai")
        httpx_logger = logging.getLogger("httpx")
        previous_levels = (openai_logger.level, httpx_logger.level)
        openai_logger.setLevel(logging.DEBUG)
        httpx_logger.setLevel(logging.DEBUG)
        handler_out = logging.StreamHandler(err)
        handler_out.setLevel(logging.DEBUG)
        for name in ("openai", "httpx", "httpcore"):
            logging.getLogger(name).addHandler(handler_out)
        restored = {}
        try:
            with patch.object(httpx, "Client", MockedClient):
                with patch.dict(cmd.os.environ, {**self.route_env(), "OPENAI_LOG": "debug"}, clear=False):
                    with redirect_stdout(out), redirect_stderr(err):
                        result = cmd.trusted_review_transport(session)
                    restored["openai_log"] = cmd.os.environ.get("OPENAI_LOG")
                    restored["openai_level"] = openai_logger.level
                    restored["httpx_level"] = httpx_logger.level
        finally:
            for name in ("openai", "httpx", "httpcore"):
                logging.getLogger(name).removeHandler(handler_out)
            openai_logger.setLevel(previous_levels[0])
            httpx_logger.setLevel(previous_levels[1])
        self.assertEqual(result, ReviewResult("Synthetic review", "primary"))
        combined = out.getvalue() + err.getvalue()
        self.assertNotIn(secret, combined)
        self.assertNotIn("synthetic-concat-secret", combined)
        self.assertNotIn("synthetic-credential", combined)
        self.assertNotIn("Building HTTP request", combined)
        self.assertNotIn("HTTP Request: POST", combined)
        self.assertNotIn(secret.encode("utf-8").decode("utf-8"), combined)
        lowered = combined.lower()
        self.assertNotIn('"content"', lowered)
        self.assertEqual(restored["openai_log"], "debug")
        self.assertEqual(restored["openai_level"], logging.DEBUG)
        self.assertEqual(restored["httpx_level"], logging.DEBUG)



if __name__ == "__main__":
    unittest.main()
