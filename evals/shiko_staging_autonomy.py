"""Hermes staging autonomy rehearsal. No network, credentials, or external writes."""

from dataclasses import dataclass, replace
import re
import unittest

REPOSITORY = "ShikoGameStore/hermes-agent"
BRANCH = "pilot/shiko-autonomy-staging"
TARGET = "synthetic-staging-only"
POLICY = "shiko-rehearsal-v1"
SHA = "a" * 40
BASE = "b" * 40
PREVIOUS = "c" * 40
RELEASE_SHA = "d" * 40
SHA_PATTERN = re.compile("[0-9a-f]{40}")


@dataclass(frozen=True)
class Evidence:
    policy: str = POLICY
    enabled: bool = True
    revision: str = SHA
    repository: str = REPOSITORY
    branch: str = BRANCH
    target: str = TARGET
    reviewed_revision: str = SHA
    tested_revision: str = SHA
    tested_base: str = BASE
    base_revision: str = BASE
    author: str = "fixture-dev"
    reviewer: str = "fixture-reviewer"
    releaser: str = "fixture-release"
    verdict: str = "pass"
    ci: str = "pass"
    merged_revision: str = RELEASE_SHA
    merged_from: str = SHA
    merged_base: str = BASE
    artifact_revision: str = RELEASE_SHA
    protected_files: bool = False
    request_id: str = "fixture-request"
    current_target: str = PREVIOUS
    rollback_artifact: str = PREVIOUS
    health: str = "pass"
    rollback_health: str = "pass"


class Rehearsal:
    """In-memory simulation only. Evidence is synthetic, never an auth token."""

    def __init__(self):
        self.consumed = set()

    def run(self, e):
        if not e.enabled or e.policy != POLICY:
            return ("hold:policy",)
        if (e.repository, e.branch, e.target) != (REPOSITORY, BRANCH, TARGET):
            return ("hold:scope",)
        if e.protected_files:
            return ("hold:protected-change",)
        if not all(SHA_PATTERN.fullmatch(v) for v in (
            e.revision, e.base_revision, e.current_target,
            e.merged_revision, e.artifact_revision,
        )):
            return ("hold:invalid-revision",)
        if (e.author, e.reviewer, e.releaser) != (
            "fixture-dev", "fixture-reviewer", "fixture-release",
        ):
            return ("hold:identity",)
        if e.verdict != "pass" or e.reviewed_revision != e.revision:
            return ("hold:review",)
        if e.ci != "pass" or (e.tested_revision, e.tested_base) != (
            e.revision, e.base_revision,
        ):
            return ("hold:ci",)
        if e.rollback_artifact != e.current_target:
            return ("hold:rollback-readiness",)
        if not e.request_id or e.request_id in self.consumed:
            return ("hold:duplicate-or-missing-request",)
        self.consumed.add(e.request_id)
        events = ("would-merge",)
        if (e.merged_from, e.merged_base, e.artifact_revision) != (
            e.revision, e.base_revision, e.merged_revision,
        ):
            return events + ("hold:release-evidence",)
        events += ("would-deploy-to-fixture-staging",)
        if e.health == "pass":
            return events + ("would-verify", "complete")
        return events + (
            "would-rollback",
            "rolled-back" if e.rollback_health == "pass" else "hold:rollback-unverified",
        )


class RehearsalTests(unittest.TestCase):
    def test_success(self):
        self.assertEqual(Rehearsal().run(Evidence()), (
            "would-merge", "would-deploy-to-fixture-staging", "would-verify", "complete",
        ))

    def test_gate_holds(self):
        cases = [
            ({"enabled": False}, "policy"),
            ({"policy": "other"}, "policy"),
            ({"branch": "main"}, "scope"),
            ({"target": "production"}, "scope"),
            ({"repository": "other/repo"}, "scope"),
            ({"protected_files": True}, "protected-change"),
            ({"revision": "bad"}, "invalid-revision"),
            ({"reviewer": "fixture-dev"}, "identity"),
            ({"releaser": "fixture-reviewer"}, "identity"),
            ({"verdict": "hold"}, "review"),
            ({"reviewed_revision": BASE}, "review"),
            ({"ci": "fail"}, "ci"),
            ({"tested_revision": BASE}, "ci"),
            ({"tested_base": SHA}, "ci"),
            ({"rollback_artifact": SHA}, "rollback-readiness"),
            ({"request_id": ""}, "duplicate-or-missing-request"),
        ]
        for changes, reason in cases:
            with self.subTest(changes=changes):
                self.assertEqual(Rehearsal().run(replace(Evidence(), **changes)),
                                 ("hold:" + reason,))

    def test_changed_artifact_never_deploys(self):
        for evidence in (replace(Evidence(), artifact_revision=BASE),
                         replace(Evidence(), merged_from=BASE),
                         replace(Evidence(), merged_base=SHA)):
            with self.subTest(evidence=evidence):
                self.assertEqual(Rehearsal().run(evidence),
                                 ("would-merge", "hold:release-evidence"))

    def test_replay_denied(self):
        run = Rehearsal()
        run.run(Evidence())
        self.assertEqual(run.run(Evidence()), ("hold:duplicate-or-missing-request",))

    def test_failed_health_checks_rollback(self):
        for health in ("fail", "unknown"):
            with self.subTest(health=health):
                self.assertEqual(Rehearsal().run(replace(Evidence(), health=health))[-2:],
                                 ("would-rollback", "rolled-back"))

    def test_unknown_rollback_health_never_reports_success(self):
        self.assertEqual(Rehearsal().run(replace(
            Evidence(), health="fail", rollback_health="unknown",
        ))[-1], "hold:rollback-unverified")


if __name__ == "__main__":
    unittest.main()
