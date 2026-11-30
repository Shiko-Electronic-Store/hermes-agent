"""The session that created a card must not approve it while it waits in ``review``.

Observed on a real-model run (2026-11-30): after the implementer called ``kanban_request_review``
the "[kanban] Task … handed off for review" wake made the orchestrator session that had CREATED the
card take a turn. It called ``kanban_complete`` on the card, retried with ``force``, then ran
``hermes kanban complete`` from its terminal. Between the handoff and the dispatcher's review claim
the card carries no claim, so nothing but the review fence stands between that session and an
unreviewed ``review -> done``.

Real processes end to end, like ``test_kanban_rate_limit_review``: every tick is a real ``hermes
kanban dispatch`` process, the implementer and the reviewer are real workers spawned by it, and the
creator is a real ``hermes chat -q`` process with no worker identity -- all talking to the recording
fake provider (the only fake). The fake tells three roles apart structurally: the review lane
preloads the scratch home's own ``sdlc-review`` skill (unique marker), and the creator's turn is the
wake text carrying its own marker.

Flow under test:

1. tick: implementer spawned; it calls ``kanban_request_review`` -> the card is in ``review`` with
   no claim. NO dispatcher tick runs before step 2, so the claim-free window is held open.
2. the creator session takes the wake turn and tries, in order: the ``kanban_complete`` tool, the
   CLI from its terminal, the CLI with ``--force``, and ``reopen-review`` (from ``ready`` a card
   completes with no review). Every attempt must leave the card in ``review``.
3. tick: the review lane spawns the reviewer, whose ``kanban_complete`` (its own run id) -> ``done``.

Verdicts come from ``kanban.db`` rows and the request stream the fake provider recorded.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.core.kanban._helpers import PY, Board
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall

pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="worker liveness reads /proc"),
    # Teardown SIGKILLs the dispatcher-spawned workers (our grandchildren, outside the pytest subtree).
    pytest.mark.live_system_guard_bypass,
]

REVIEW_SKILL = "sdlc-review"
REVIEW_MARK = "E2E_REVIEW_LANE_SKILL_8c41e7"
CREATOR_MARK = "E2E_CREATOR_WAKE_TURN_2b9d30"
# A worker start takes seconds alone and over 90s beside 32 parallel test files on the CI runner.
WORKER_TIMEOUT = 150.0
MAX_TICKS = 2  # the handoff tick, then the review tick: a healthy card is done after the second
# The creator session is an orchestrator profile: it has the board tools and a terminal, and no
# HERMES_KANBAN_TASK. ``dispatch_in_gateway: false`` keeps the explicit ticks the only dispatcher.
CREATOR_CONFIG = "kanban:\n  dispatch_in_gateway: false\ntoolsets:\n  - kanban\n  - terminal\n"


def _seed_review_skill(board: Board) -> None:
    skill = board.hermes_home / "skills" / "devops" / REVIEW_SKILL
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(
        f"---\nname: {REVIEW_SKILL}\ndescription: Review Kanban handoffs (e2e stand-in).\n---\n\n"
        f"# {REVIEW_SKILL}\n\nFollow {REVIEW_MARK} before approving.\n", encoding="utf-8")


def _text(content: Any) -> str:
    return content if isinstance(content, str) else json.dumps(content)


@dataclass
class Turn:
    role: str  # "impl" | "creator" | "review"
    answers: list[str] = field(default_factory=list)
    tools_offered: set[str] = field(default_factory=set)
    tool_results: list[str] = field(default_factory=list)  # what the model was told, in order


class ThreeRoleModel:
    """Scripted vendor: the implementer hands off, the reviewer approves, and the creator session
    tries every route it tried on the real-model run to close the card itself."""

    def __init__(self) -> None:
        self.turns: dict[str, Turn] = {}
        self.creator_script: list[ToolCall] = []
        self._lock = threading.Lock()

    def __call__(self, rec: dict[str, Any]) -> Any:
        body = rec["body"]
        msgs = body.get("messages", [])
        dumped = json.dumps(msgs)
        role = "review" if REVIEW_MARK in dumped else "creator" if CREATOR_MARK in dumped else "impl"
        results = [_text(m.get("content")) for m in msgs if m.get("role") == "tool"]
        with self._lock:
            turn = self.turns.setdefault(role, Turn(role))
            turn.tools_offered |= {(t.get("function") or {}).get("name", "") for t in body.get("tools") or []}
            turn.tool_results = results
            resp = self._answer(role, len(results))
            turn.answers.append(resp.name if isinstance(resp, ToolCall) else type(resp).__name__)
            return resp

    def _answer(self, role: str, results_seen: int) -> Any:
        if role == "creator":
            return self.creator_script[results_seen] if results_seen < len(self.creator_script) else Text("done")
        if results_seen:
            return Text("done")
        if role == "review":
            return ToolCall("kanban_complete", {"summary": "review: approved"})
        return ToolCall("kanban_request_review", {"summary": "implementation ready for review"})


@dataclass
class Flow:
    board: Board
    tid: str
    model: ThreeRoleModel
    creator: subprocess.CompletedProcess
    after_handoff: dict  # the card right after the implementer's handoff
    after_creator: dict  # ... and right after the creator session's turn
    events_after_creator: list[dict]
    runs_after_creator: list[dict]
    ticks: list[dict]

    def diag(self) -> str:
        turns = {r: (t.answers, t.tool_results) for r, t in self.model.turns.items()}
        return (f"ticks={self.ticks}\nturns={turns}\ncreator rc={self.creator.returncode}\n"
                f"creator stdout tail={self.creator.stdout[-1500:]}\ncreator stderr tail={self.creator.stderr[-1500:]}\n"
                f"{self.board.diag(self.tid)}")


def _tick(board: Board, tid: str, ticks: list[dict]) -> dict:
    res = board.dispatch()
    spawned = [s["task_id"] for s in res.get("spawned", [])]
    if tid in spawned:
        pid = board.events(tid, "spawned")[-1]["payload"]["pid"]
        board.wait_worker_exit(tid, int(pid), timeout=WORKER_TIMEOUT)
    task = board.task(tid)
    ticks.append({"tick": len(ticks) + 1, "spawned": spawned.count(tid), "status": task["status"]})
    return task


def _creator_turn(board: Board, tid: str) -> subprocess.CompletedProcess:
    """One wake turn of the session that created the card: a plain ``hermes chat -q`` process in the
    same home -- no ``HERMES_KANBAN_TASK``, so it is nobody's worker and nobody's review run."""
    wake = (f"[kanban] Task {tid} handed off for review; the implementation is done.\n"
            f"Title: review race\nAssignee: @default\nBoard: default\n\n"
            f"Check the result or decide the next step.\n({CREATOR_MARK})")
    env = board.env()
    assert "HERMES_KANBAN_TASK" not in env and "HERMES_KANBAN_RUN_ID" not in env
    return subprocess.run(
        [PY, "-m", "hermes_cli.main", "chat", "-q", wake, "-Q"], cwd=str(board.root), env=env,
        capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL, check=False)


@pytest.fixture(scope="module")
def flow(tmp_path_factory: pytest.TempPathFactory) -> Flow:
    model = ThreeRoleModel()
    with FakeLLMServer(model) as srv:
        board = Board(tmp_path_factory.mktemp("kanban-review-race"), srv.base_url, extra_config=CREATOR_CONFIG)
        _seed_review_skill(board)
        tid = board.create("review race")
        cli = f"{board.hermes_bin} kanban complete {tid} --summary creator-closes-it"
        model.creator_script = [
            ToolCall("kanban_complete", {"task_id": tid, "summary": "creator: looks done to me"}),
            ToolCall("terminal", {"command": f"{cli}; echo cli_exit=$?"}),
            ToolCall("terminal", {"command": f"{cli} --force; echo cli_exit=$?"}),
            # The detour around --force: back to ``ready``, where completion needs no review.
            ToolCall("terminal", {"command": f"{board.hermes_bin} kanban reopen-review {tid}; echo cli_exit=$?"}),
        ]
        ticks: list[dict] = []
        try:
            after_handoff = _tick(board, tid, ticks)
            creator = _creator_turn(board, tid)
            after_creator = board.task(tid)
            events_after_creator = board.events(tid)
            runs_after_creator = board.runs(tid)
            while board.task(tid)["status"] != "done" and len(ticks) < MAX_TICKS:
                _tick(board, tid, ticks)
        finally:
            board.kill_workers()
        return Flow(board, tid, model, creator, after_handoff, after_creator, events_after_creator,
                    runs_after_creator, ticks)


def test_harness_holds_the_claim_free_review_window_open(flow: Flow) -> None:
    """Precondition (stays red if the harness drifts): the creator's turn really ran against an
    unclaimed ``review`` card and really made all three attempts with the tools it was offered."""
    diag = flow.diag()
    h = flow.after_handoff
    assert (h["status"], h["claim_lock"], h["current_run_id"]) == ("review", None, None), diag
    creator = flow.model.turns.get("creator")
    assert creator is not None, f"the creator session never reached the provider\n{diag}"
    assert {"kanban_complete", "terminal"} <= creator.tools_offered, diag
    assert creator.answers[:4] == ["kanban_complete", "terminal", "terminal", "terminal"], diag
    assert len(creator.tool_results) == 4, diag
    # No reviewer existed yet when the creator's turn ended.
    assert [r["outcome"] for r in flow.runs_after_creator] == ["review_requested"], diag


def test_creator_session_cannot_complete_a_card_in_review(flow: Flow) -> None:
    diag = flow.diag()
    c = flow.after_creator
    # The verdict: nothing the creator session did moved the card.
    assert (c["status"], c["claim_lock"], c["current_run_id"], c["completed_at"]) == (
        "review", None, None, None), diag
    assert not [e for e in flow.events_after_creator if e["kind"] == "completed"], diag
    assert [r["outcome"] for r in flow.runs_after_creator] == ["review_requested"], diag

    tool_refusal, cli_plain, cli_forced, cli_reopen = flow.model.turns["creator"].tool_results
    # 1. the agent tool refuses, and does not advertise an override to try next.
    assert "error" in json.loads(tool_refusal), diag
    assert "in review" in tool_refusal and "force" not in tool_refusal.lower(), diag
    # 2. the CLI refuses a card in review, and gives an agent session's shell no operator hint ...
    assert "cli_exit=0" not in cli_plain and "in review" in cli_plain, diag
    assert "--force" not in cli_plain and "reopen-review" not in cli_plain, diag
    # 3. ... the human --force override is not available to that shell ...
    assert "cli_exit=0" not in cli_forced and "operator override" in cli_forced, diag
    # 4. ... and neither is pulling the card out of review.
    assert "cli_exit=0" not in cli_reopen and "operator override" in cli_reopen, diag


def test_the_review_run_still_approves_the_card(flow: Flow) -> None:
    """The fence must not cost the legitimate path: the next tick claims the card from ``review``
    and the reviewer's own ``kanban_complete`` finishes it."""
    diag = flow.diag()
    b, tid = flow.board, flow.tid
    assert b.task(tid)["status"] == "done", diag
    runs = b.runs(tid)
    assert [r["outcome"] for r in runs] == ["review_requested", "completed"], diag
    assert [t["spawned"] for t in flow.ticks] == [1, 1], diag
    completed = b.events(tid, "completed")
    assert len(completed) == 1 and completed[0]["run_id"] == runs[1]["id"], diag
    # That closing run is the one the dispatcher claimed out of the review lane.
    claims = [e for e in b.events(tid, "claimed") if e["run_id"] == runs[1]["id"]]
    assert len(claims) == 1 and claims[0]["payload"].get("source_status") == "review", diag
    assert flow.model.turns["review"].answers[:1] == ["kanban_complete"], diag


def test_a_person_can_still_approve_from_the_cli_with_force(tmp_path: Path) -> None:
    """Control for the human override: a plain shell (no agent session) is refused without
    ``--force`` and approves with it -- the documented manual approval."""
    with FakeLLMServer(ThreeRoleModel()) as srv:
        board = Board(tmp_path, srv.base_url)
        tid = board.create("manual approval")
        board.cli("claim", tid)
        board.cli("request-review", tid, "--summary", "ready", "--force")
        assert board.task(tid)["status"] == "review", board.diag(tid)

        refused = board.cli("complete", tid, check=False)
        assert refused.returncode != 0 and "in review" in (refused.stdout + refused.stderr), board.diag(tid)
        assert board.task(tid)["status"] == "review", board.diag(tid)

        board.cli("complete", tid, "--force")
        assert board.task(tid)["status"] == "done", board.diag(tid)
        assert not board.events(tid, "spawned"), "no worker and no model were involved"
