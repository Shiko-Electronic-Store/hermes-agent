"""Offline acceptance test: Hermes interrupted-task reliability.

Owner, 28 Nov 2026 15:46 Cairo: interrupt a task after it has performed an
action, resume it on another worker, verify the action happens exactly once,
and confirm the finished deliverable. An explicit operator pause must survive
worker restarts and model switches.

Exercises current Hermes (release/shiko-live) claim/reclaim/block/dispatch
paths with a stub worker and a local file-backed fake provider. No network,
no live HERMES_HOME, no live kanban.db.

Exactly-once (S1.5/S1.6) and "a pause stops the already-running worker"
(S2.2/S2.5 in the before-reap window) fail on current code because the Effect
Ledger is not implemented and ``block_task`` does not signal the worker.
Those assertions are strict expected failures until Core's ledger is
importable and enabled (see ``_ledger_hooks``). Once Dev's t_368c7ee8
implementation lands, they become required passes.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.effect_ledger import EffectLedger

import tests.acceptance._ledger_hooks as hooks
from tests.acceptance._acceptance_worker import deliverable_text

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
WORKER = HERE / "_acceptance_worker.py"
PROFILES = {"worker-a": "fake/model-alpha-1", "worker-b": "fake/model-beta-2"}

# posix: the stub worker uses fcntl and the harness SIGKILLs exact PIDs.
pytestmark = pytest.mark.platforms("linux")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _assert_sandboxed(db: Path, tmp_path: Path) -> None:
    resolved = Path(db).resolve()
    tmp = tmp_path.resolve()
    text = str(resolved)
    assert text.startswith(str(tmp)), f"kanban.db escaped the sandbox: {resolved}"
    # String prefix only: do not stat these paths (tests/home_io_guard forbids it).
    for prefix in ("/home/ubuntu/.hermes", "/root/.hermes"):
        assert text != prefix and not text.startswith(prefix + "/")


class Harness:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.home = tmp_path / ".hermes"
        self.work = tmp_path / "work"
        self.work.mkdir()
        self.spawns: list[dict] = []
        self.procs: dict[int, subprocess.Popen] = {}
        self.next_crash = "none"
        self.next_gate: str | None = None
        self.provider_idem = False
        self.checks: list[tuple[str, str, object]] = []
        self.conn = kbc.connect()

    def model_for(self, task) -> str:
        cfg = self.home / "profiles" / task.assignee / "config.yaml"
        model = cfg.read_text().split("model:", 1)[1].strip().splitlines()[0]
        return task.model_override or model

    def spawn_fn(self, task, workspace):
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("HERMES_KANBAN_", "ACC_"))
        }
        env.update(
            HERMES_HOME=str(self.home / "profiles" / task.assignee),
            HOME=str(self.tmp),
            PYTHONPATH=os.pathsep.join(
                [str(REPO_ROOT), str(HERE), env.get("PYTHONPATH", "")]
            ),
            ACC_TASK=task.id,
            ACC_DIR=str(self.work),
            ACC_CRASH=self.next_crash,
            ACC_PROFILE=task.assignee,
            ACC_MODEL=self.model_for(task),
            ACC_PROVIDER_IDEM="1" if self.provider_idem else "0",
        )
        if self.next_gate:
            env["ACC_GATE"] = self.next_gate
        log = open(self.work / f"spawn-{len(self.spawns) + 1}.log", "w")
        proc = subprocess.Popen(
            [sys.executable, str(WORKER)],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=str(REPO_ROOT),
        )
        self.procs[proc.pid] = proc
        self.spawns.append(
            {
                "pid": proc.pid,
                "task": task.id,
                "assignee": task.assignee,
                "model": env["ACC_MODEL"],
                "run_id": task.current_run_id,
                "crash": self.next_crash,
            }
        )
        self.next_crash, self.next_gate = "none", None
        return proc.pid

    def tick(self, **kw):
        return kbd.dispatch_once(
            self.conn, spawn_fn=self.spawn_fn, failure_limit=5, **kw
        )

    def wait(self, pred, what, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return True
            time.sleep(0.05)
        raise AssertionError(f"timeout waiting for {what}")

    def wait_exit(self, pid, timeout=60):
        return self.procs[pid].wait(timeout=timeout)

    def kill_exact(self, pid):
        """SIGKILL only a PID this test started (never pkill), then reap it."""
        assert pid in self.procs, "refusing to kill a PID this harness did not start"
        if self.procs[pid].poll() is None:
            os.kill(pid, signal.SIGKILL)
        return self.procs[pid].wait(timeout=30)

    def status_of(self, pid) -> dict:
        path = self.work / f"worker-{pid}.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def provider_calls(self) -> list[dict]:
        path = self.work / "provider" / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def effects(self) -> list[dict]:
        return [c for c in self.provider_calls() if c["kind"] == "effect"]

    def runs(self, tid):
        return [
            dict(row)
            for row in self.conn.execute(
                "SELECT id, profile, status, outcome, error, metadata "
                "FROM task_runs WHERE task_id=? ORDER BY id",
                (tid,),
            )
        ]

    def events(self, tid):
        return [
            (row["id"], row["kind"])
            for row in self.conn.execute(
                "SELECT id, kind FROM task_events WHERE task_id=? ORDER BY id",
                (tid,),
            )
        ]

    def check(self, cid, ok, evidence):
        self.checks.append((cid, "PASS" if ok else "FAIL", evidence))

    def expect_until_ledger(self, cid, ok, evidence):
        """Strict expected failure while the Effect Ledger is not enabled.

        Unexpected passes fail the test (so a silent fix or a broken check
        cannot hide behind the xfail). Once ``hooks.ledger_active()`` is true,
        the assertion is required.
        """
        if hooks.ledger_active():
            self.check(cid, ok, evidence)
            return
        if ok:
            raise AssertionError(
                f"{cid} unexpectedly passed before the Effect Ledger is "
                f"enabled: {json.dumps(evidence, default=str)[:400]}"
            )
        self.checks.append((cid, "XFAIL", evidence))

    def finish(self, name):
        for cid, result, ev in self.checks:
            print(
                f"ACCEPTANCE {name} {cid}: {result} :: "
                f"{json.dumps(ev, default=str)[:400]}"
            )
        failed = [cid for cid, result, _ in self.checks if result == "FAIL"]
        assert not failed, f"failed assertions: {failed}"

    def cleanup(self):
        for pid, proc in list(self.procs.items()):
            if proc.poll() is None:
                self.kill_exact(pid)
        self.conn.close()


@pytest.fixture
def harness(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    for key in list(os.environ):
        if key.startswith("HERMES_KANBAN_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    mode = os.environ.get("ACC_MODE", "real")
    assert mode in ("real", "current")
    if mode == "real":
        (home / "config.yaml").write_text(
            "kanban:\n  effect_ledger_enabled: true\n  operator_pause_immediate_stop: true\n"
        )
        EffectLedger.initialize()
    assert hooks.ledger_active() is (mode == "real")
    for name, model in PROFILES.items():
        (home / "profiles" / name).mkdir(parents=True)
        (home / "profiles" / name / "config.yaml").write_text(f"model: {model}\n")
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: lambda n: n in PROFILES)
    kb.init_db()
    db = kb.kanban_db_path()
    _assert_sandboxed(db, tmp_path)
    h = Harness(tmp_path)
    yield h
    h.cleanup()


def test_s1_interrupt_after_effect_resume_on_other_worker_exactly_once(harness):
    h = harness
    tid = kb.create_task(
        h.conn,
        title="ACC S1: publish one promo post",
        body="offline acceptance",
        assignee="worker-a",
        created_by="acceptance-test",
        max_retries=3,
    )
    h.next_crash = "after_effect"
    r1 = h.tick()
    h.check(
        "S1.0 dispatcher spawned worker-a",
        len(h.spawns) == 1 and h.spawns[0]["assignee"] == "worker-a",
        {"spawned": r1.spawned},
    )
    pid_a = h.spawns[0]["pid"]
    h.wait(lambda: (h.work / f"effect-done-{pid_a}").exists(), "worker-a effect")
    second_claim = kb.claim_task(h.conn, tid, claimer="intruder:999")
    r_mid = h.tick()
    h.check(
        "S1.1 one active run: claim CAS refuses a 2nd claimer and dispatcher does not double-spawn",
        second_claim is None and len(h.spawns) == 1,
        {
            "claim_task_returned": None if second_claim is None else "Task",
            "tick_spawned": r_mid.spawned,
        },
    )
    rc = h.kill_exact(pid_a)
    task = kb.get_task(h.conn, tid)
    h.check(
        "S1.2 killed after effect, before completion",
        task.status == "running" and len(h.effects()) == 1,
        {
            "exit": rc,
            "status_after_kill": task.status,
            "effects_so_far": len(h.effects()),
        },
    )
    r2 = h.tick(max_spawn=0)
    task = kb.get_task(h.conn, tid)
    h.check(
        "S1.3 dispatcher crash sweep reclaimed the dead worker's run",
        tid in r2.crashed and task.status == "ready" and task.claim_lock is None,
        {
            "crashed": r2.crashed,
            "status": task.status,
            "runs": [(r["id"], r["profile"], r["outcome"]) for r in h.runs(tid)],
        },
    )
    assigned = kb.assign_task(h.conn, tid, "worker-b")
    r3 = h.tick()
    pid_b = h.spawns[-1]["pid"] if len(h.spawns) == 2 else None
    if pid_b:
        h.wait_exit(pid_b)
    status_b = h.status_of(pid_b) if pid_b else {}
    h.check(
        "S1.4 resumed on another worker and model",
        assigned
        and pid_b is not None
        and h.spawns[-1]["assignee"] == "worker-b"
        and status_b.get("model") == PROFILES["worker-b"] != h.spawns[0]["model"],
        {
            "spawned": r3.spawned,
            "worker_b": {
                k: status_b.get(k)
                for k in ("profile", "model", "run_id", "reconcile", "effect")
            },
        },
    )
    eff = h.effects()
    h.expect_until_ledger(
        "S1.5 side effect happened exactly once",
        len(eff) == 1,
        {
            "effect_count": len(eff),
            "jobs": [(e["job_id"], e["worker"], e["model"]) for e in eff],
            "ledger_active": hooks.ledger_active(),
        },
    )
    path = h.work / "deliverables" / f"{tid}.txt"
    expected = _sha(deliverable_text(tid, eff[0]["job_id"]).encode()) if eff else None
    actual = _sha(path.read_bytes()) if path.exists() else None
    h.expect_until_ledger(
        "S1.6 deliverable exists with expected digest",
        actual is not None and actual == expected,
        {
            "path": path.name,
            "expected_sha256": expected,
            "actual_sha256": actual,
        },
    )
    task = kb.get_task(h.conn, tid)
    runs = h.runs(tid)
    done = [r for r in runs if r["outcome"] == "completed"]
    meta = json.loads(done[-1]["metadata"]) if done and done[-1]["metadata"] else {}
    h.check(
        "S1.7 task completed and completion verified against artifact",
        task.status == "done"
        and len(done) == 1
        and done[0]["profile"] == "worker-b"
        and meta.get("sha256") == actual,
        {
            "status": task.status,
            "runs": [(r["id"], r["profile"], r["outcome"]) for r in runs],
            "meta_sha256": meta.get("sha256"),
        },
    )
    if hooks.ledger_active():
        h.check("S1.8 real ledger hash chain verifies", EffectLedger().verify_chain(tid), {"task": tid})
    h.finish("s1_interrupt_resume")


@pytest.mark.parametrize("stale_window", ["before_reap", "after_reap"])
def test_s2_operator_pause_survives_worker_restart_and_model_switch(
    harness, stale_window, monkeypatch
):
    """before_reap: the pre-pause worker reaches its effect step right after
    the pause (inside TERMINAL_WORKER_REAP_GRACE_SECONDS=120 plus one tick).

    after_reap: grace patched to 1s so one dispatcher tick runs
    reap_terminal_workers before the worker reaches its effect step. This
    path already passes on current Hermes.
    """
    h = harness
    tid = kb.create_task(
        h.conn,
        title="ACC S2: paused task",
        body="offline acceptance",
        assignee="worker-a",
        created_by="acceptance-test",
        max_retries=3,
    )
    gate = h.work / "gate-a"
    h.next_gate = str(gate)
    h.tick()
    pid_a = h.spawns[0]["pid"]
    h.wait(lambda: h.status_of(pid_a).get("phase") == "started", "worker-a started")
    reason = "OPERATOR PAUSE: hold for Owner decision"
    if hooks.ledger_active():
        from tests.hermes_cli.test_kanban_operator_pause_route import BROWSER_HEADERS, TASK_PATH, operator_client

        # This separate child has no Kanban claim. A broader signal must not reach it.
        with (subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                               stdin=subprocess.PIPE) as unrelated,
              monkeypatch.context() as scoped, operator_client(scoped, kb.kanban_home()) as client):
            response = client.patch(TASK_PATH + tid, headers=BROWSER_HEADERS,
                                    json={"status": "blocked", "block_reason": reason})
            assert response.status_code == 200, response.text
            paused = response.json()["task"]["status"] == "blocked"
            unrelated.communicate(timeout=5)
            assert unrelated.returncode == 0
    else:
        paused = kb.block_task(h.conn, tid, reason=reason, kind="needs_input")
    task = kb.get_task(h.conn, tid)
    alive_after_pause = h.procs[pid_a].poll() is None
    h.check(
        "S2.1 operator pause recorded (blocked, claim released)",
        paused
        and task.status == "blocked"
        and task.claim_lock is None
        and kb._has_sticky_block(h.conn, tid),
        {
            "status": task.status,
            "block_kind": task.block_kind,
            "claim_lock": task.claim_lock,
        },
    )
    reaped = None
    # Poll the owned child before dispatch's generic zombie reaper can consume
    # its exit status; the original after-reap scenario still runs that tick.
    operator_exit = h.wait_exit(pid_a, timeout=5) if hooks.ledger_active() else None
    if stale_window == "after_reap":
        monkeypatch.setattr(kbd, "TERMINAL_WORKER_REAP_GRACE_SECONDS", 1)
        time.sleep(2.2)
        reaped = h.tick().reaped_terminal_workers
    gate.write_text("go")
    exit_a = h.wait_exit(pid_a)
    status_a = h.status_of(pid_a)
    if hooks.ledger_active():
        h.check("S2.operator worker signalled before grace", operator_exit == -signal.SIGKILL,
                {"exit_code": operator_exit})
    check_s22 = h.expect_until_ledger if stale_window == "before_reap" else h.check
    check_s22(
        "S2.2 pre-pause worker cannot perform the effect after the pause",
        len(h.effects()) == 0,
        {
            "window": stale_window,
            "reaped_by_dispatcher": reaped,
            "worker_a_exit": exit_a,
            "worker_alive_after_block_task": alive_after_pause,
            "worker_a_phase": status_a.get("phase"),
            "admission": status_a.get("admission"),
            "worker_a_complete_task": status_a.get("completed"),
            "effects_after_pause": len(h.effects()),
            "ledger_active": hooks.ledger_active(),
        },
    )
    effects_during_pause = len(h.effects())
    h.conn.close()
    h.conn = kbc.connect()
    kb.assign_task(h.conn, tid, "worker-b")
    kb.set_model_override(h.conn, tid, "fake/model-gamma-3", None)
    spawns_before = len(h.spawns)
    results = []
    for i in range(6):
        if i == 3:
            h.conn.close()
            h.conn = kbc.connect()
        kbd.detect_crashed_workers(h.conn)
        kb.release_stale_claims(h.conn)
        kb.recompute_ready(h.conn)
        results.append(h.tick())
    claim_a = kb.claim_task(h.conn, tid, claimer="worker-a-restarted:1")
    claim_b = kb.claim_task(h.conn, tid, claimer="worker-b-restarted:2")
    task = kb.get_task(h.conn, tid)
    h.check(
        "S2.3 pause survives restarts and model switch: still blocked, nothing spawned/claimed",
        task.status == "blocked"
        and len(h.spawns) == spawns_before
        and claim_a is None
        and claim_b is None
        and kb._has_sticky_block(h.conn, tid),
        {
            "status": task.status,
            "assignee": task.assignee,
            "model_override": task.model_override,
            "spawns_during_pause": len(h.spawns) - spawns_before,
            "claims": [claim_a, claim_b],
            "ticks_spawned": [r.spawned for r in results],
        },
    )
    kb.unblock_task(h.conn, tid)
    h.tick()
    pid_b = h.spawns[-1]["pid"] if len(h.spawns) > spawns_before else None
    if pid_b:
        h.wait_exit(pid_b)
    status_b = h.status_of(pid_b) if pid_b else {}
    task = kb.get_task(h.conn, tid)
    h.check(
        "S2.4 after unpause: resumed on worker-b / switched model and completed",
        pid_b is not None
        and status_b.get("profile") == "worker-b"
        and status_b.get("model") == "fake/model-gamma-3"
        and task.status == "done",
        {
            "status": task.status,
            "worker_b": {
                k: status_b.get(k)
                for k in ("profile", "model", "phase", "completed", "effect")
            },
        },
    )
    eff = h.effects()
    check_s25 = h.expect_until_ledger if stale_window == "before_reap" else h.check
    check_s25(
        "S2.5 total effects for the paused-then-resumed task == 1",
        len(eff) == 1,
        {
            "effect_count": len(eff),
            "by_stale_worker_after_pause": effects_during_pause,
            "jobs": [(e["job_id"], e["worker"], e["model"]) for e in eff],
            "ledger_active": hooks.ledger_active(),
        },
    )
    h.finish(f"s2_operator_pause_{stale_window}")


@pytest.mark.parametrize(
    "idem", [True, False], ids=["provider_idem", "no_provider_idem"]
)
def test_s3_crash_between_provider_and_record(harness, idem):
    """Design 6.1 r4-r6: crash after the provider accepted but before record_result.

    Required with both real flags enabled; only the flags-off control skips S3.
    """
    if not hooks.ledger_active():
        pytest.skip("S3 requires the real ledger; this is the flags-off control")
    h = harness
    h.provider_idem = idem
    tid = kb.create_task(
        h.conn,
        title="ACC S3: ambiguous window",
        assignee="worker-a",
        created_by="acceptance-test",
        max_retries=3,
    )
    h.next_crash = "before_record"
    h.tick()
    pid_a = h.spawns[0]["pid"]
    h.wait(lambda: (h.work / f"effect-done-{pid_a}").exists(), "unrecorded effect")
    h.kill_exact(pid_a)
    h.tick(max_spawn=0)
    kb.assign_task(h.conn, tid, "worker-b")
    h.tick()
    pid_b = h.spawns[-1]["pid"]
    h.wait_exit(pid_b)
    status_b, task, eff = h.status_of(pid_b), kb.get_task(h.conn, tid), h.effects()
    if idem:
        h.check(
            "S3.idem provider idempotency key = effect_key resolves the ambiguity; one effect; done",
            len(eff) == 1
            and task.status == "done"
            and status_b.get("effect") == "resolved_via_provider_idempotency",
            {
                "effects": len(eff),
                "status": task.status,
                "worker_b": status_b.get("effect"),
                "dedup_replays": sum(
                    1 for c in h.provider_calls() if c["kind"] == "dedup_replay"
                ),
            },
        )
    else:
        h.check(
            "S3.noidem no idempotency: stop and ask (blocked needs_input), no 2nd call",
            len(eff) == 1
            and task.status == "blocked"
            and task.block_kind == "needs_input"
            and status_b.get("phase") == "blocked_ambiguous",
            {
                "effects": len(eff),
                "status": task.status,
                "block_kind": task.block_kind,
                "worker_b": status_b.get("phase"),
            },
        )
    h.finish(f"s3_ambiguous_{'idem' if idem else 'noidem'}")


def test_probe_existing_active_pr_guard_and_handoff(harness):
    """The only existing duplicate-effect brake: respawn guard ``active_pr``.

    It fires only if the worker posted a PR URL comment before dying. A
    later reassignment (handoff) lifts it, so a model-switch handoff can
    still repeat the effect. This documents current behaviour; it is not
    an Effect Ledger substitute.
    """
    h = harness
    tid = kb.create_task(
        h.conn,
        title="ACC probe: PR effect",
        assignee="worker-a",
        created_by="acceptance-test",
    )
    h.next_crash = "after_effect"
    h.tick()
    pid_a = h.spawns[0]["pid"]
    h.wait(lambda: (h.work / f"effect-done-{pid_a}").exists(), "effect")
    kb.add_comment(
        h.conn, tid, "worker-a", "Opened https://github.com/example/repo/pull/123"
    )
    h.kill_exact(pid_a)
    result = h.tick()
    guarded = [g for g in result.respawn_guarded if g[0] == tid]
    h.check(
        "P.1 crash after a PR-URL comment: respawn guarded 'active_pr' (same profile not respawned)",
        bool(guarded) and guarded[0][1] == "active_pr" and len(h.spawns) == 1,
        {"respawn_guarded": result.respawn_guarded, "crashed": result.crashed},
    )
    time.sleep(
        1.2
    )  # the guard compares whole seconds and fails closed on a same-second tie
    kb.assign_task(h.conn, tid, "worker-b")
    result2 = h.tick()
    h.check(
        "P.2 handoff to worker-b lifts the guard (respawned; effect would repeat without a ledger)",
        len(h.spawns) == 2,
        {"spawned": result2.spawned, "respawn_guarded": result2.respawn_guarded},
    )
    if len(h.spawns) == 2:
        h.wait_exit(h.spawns[-1]["pid"])
    h.check(
        "P.3 effects after handoff (informational: current behaviour)",
        True,
        {"effect_count": len(h.effects())},
    )
    h.finish("probe_active_pr_guard")
