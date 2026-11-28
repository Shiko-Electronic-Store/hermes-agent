"""Stub kanban worker for the interrupted-task acceptance test.

Stands in for a model-driven Hermes worker: reads its task from a sandboxed
kanban.db, performs ONE side effect through a local fake provider (file-based,
no network, counts calls), writes a deliverable built from the provider's job
id, and completes the task with ``expected_run_id``.

When Core's Effect Ledger is importable and enabled (see ``_ledger_hooks``),
the worker follows design 6.1: admit, reconcile, record_intent, act,
record_result. Until then it mirrors current Hermes: a resumed run has
nothing durable that says the effect already happened, so it repeats the step.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

# Repo root (hermes_cli) plus this directory (_ledger_hooks).
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent.parent))

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

import _ledger_hooks as hooks

STEP_KEY = "publish_promo_post"
PARAMS = {"sku": "PSPLUS-12M-EG", "channel": "fake-provider", "copy_digest": "c0ffee"}


class FakeProvider:
    """Local stub provider: every non-deduplicated submit is one visible effect."""

    def __init__(self, root: Path, supports_idempotency: bool):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.log = root / "calls.jsonl"
        self.supports_idempotency = supports_idempotency

    def submit(self, *, idempotency_key: str | None, caller: dict) -> str:
        with open(self.root / ".lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            calls = (
                [json.loads(line) for line in self.log.read_text().splitlines()]
                if self.log.exists()
                else []
            )
            if self.supports_idempotency and idempotency_key:
                for rec in calls:
                    if (
                        rec.get("idempotency_key") == idempotency_key
                        and rec["kind"] == "effect"
                    ):
                        self._append(
                            {
                                "kind": "dedup_replay",
                                "job_id": rec["job_id"],
                                "idempotency_key": idempotency_key,
                                **caller,
                            }
                        )
                        return rec["job_id"]
            n = sum(1 for rec in calls if rec["kind"] == "effect") + 1
            job_id = f"job-{n:04d}-{uuid.uuid4().hex[:8]}"
            self._append(
                {
                    "kind": "effect",
                    "job_id": job_id,
                    "idempotency_key": idempotency_key,
                    **caller,
                }
            )
            return job_id

    def _append(self, rec: dict) -> None:
        rec["ts"] = time.time()
        with open(self.log, "a") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())


def _out(path: Path, rec: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, sort_keys=True, indent=1))
    os.replace(tmp, path)


def deliverable_text(task_id: str, job_id: str) -> str:
    return f"Shiko promo deliverable\ntask={task_id}\nprovider_job={job_id}\nstep={STEP_KEY}\n"


def _open_ledger(api, home: Path):
    ctor = getattr(api, "EffectLedger", None) or api.open_ledger
    default = home / "core_authority" / "effects.db"
    try:
        return ctor(default)
    except TypeError:
        return ctor()


def _ledger_step(api, conn, tid, run_id, me, work, provider, crash, rec) -> str | None:
    """Follow design 6.1. Returns a job id, or None if the run must stop."""
    ok, why = api.admit(conn, tid, run_id)
    rec["admission"] = why
    if not ok:
        rec["phase"] = "admission_denied"
        return None

    key = api.effect_key(tid, STEP_KEY, PARAMS)
    state, row = api.reconcile(key)
    rec["reconcile"] = state
    if state == "resumable":
        rec["effect"] = "replayed_from_ledger"
        return row["provider_ref"]

    caller = {
        "task": tid,
        "worker": me,
        "profile": rec["profile"],
        "model": rec["model"],
        "run_id": run_id,
    }
    if state == "ambiguous":
        if provider.supports_idempotency:
            job_id = provider.submit(idempotency_key=key, caller=caller)
            api.record_result(tid, key, job_id, run_id=run_id, worker=me)
            rec["effect"] = "resolved_via_provider_idempotency"
            return job_id
        mark = getattr(api, "mark_unknown", None)
        if callable(mark):
            mark(tid, key, run_id=run_id, worker=me)
        else:
            api.record_result(tid, key, None, state="unknown", run_id=run_id, worker=me)
        kb.block_task(
            conn,
            tid,
            kind="needs_input",
            expected_run_id=run_id,
            reason=(
                f"OWNER-A:spend: ambiguous effect {key[:12]} (intent recorded, "
                "no provider ref, provider has no idempotency/listing) — stop "
                "and ask (design 6.1 r6)"
            ),
        )
        rec["phase"] = "blocked_ambiguous"
        return None

    params_digest = hashlib.sha256(api.canonical(PARAMS).encode()).hexdigest()
    api.record_intent(tid, key, params_digest=params_digest, run_id=run_id, worker=me)
    if crash == "before_record":
        provider.submit(idempotency_key=key, caller=caller)
        rec["phase"] = "effect_done_unrecorded"
        (work / f"effect-done-{os.getpid()}").write_text("1")
        time.sleep(600)
        return None  # unreached; the test SIGKILLs this PID
    job_id = provider.submit(idempotency_key=key, caller=caller)
    api.record_result(tid, key, job_id, run_id=run_id, worker=me)
    rec["effect"] = "performed"
    return job_id


def main() -> int:
    tid = os.environ["ACC_TASK"]
    work = Path(os.environ["ACC_DIR"])
    crash = os.environ.get("ACC_CRASH", "none")
    gate = os.environ.get("ACC_GATE")
    profile = os.environ["ACC_PROFILE"]
    model = os.environ["ACC_MODEL"]
    me = f"{profile}:{os.getpid()}"
    status_file = work / f"worker-{os.getpid()}.json"
    provider = FakeProvider(
        work / "provider", os.environ.get("ACC_PROVIDER_IDEM") == "1"
    )

    conn = kbc.connect()
    task = kb.get_task(conn, tid)
    run_id = task.current_run_id
    rec = {
        "pid": os.getpid(),
        "profile": profile,
        "model": model,
        "run_id": run_id,
        "phase": "started",
        "task_status_at_start": task.status,
        "ledger_enabled": hooks.is_enabled(),
    }
    _out(status_file, rec)
    if gate:
        while not Path(gate).exists():
            time.sleep(0.05)
        rec["phase"] = "gate_open"
        _out(status_file, rec)

    api = hooks.export_api() if hooks.is_enabled() else None
    rec["ledger_api"] = bool(api)
    if api is not None:
        # Bind instance methods onto a thin namespace so _ledger_step can call
        # record_intent / record_result / reconcile / mark_unknown as functions.
        inst = _open_ledger(api, Path(os.environ["HERMES_HOME"]))

        class _Bound:
            effect_key = staticmethod(api.effect_key)
            canonical = staticmethod(
                getattr(api, "canonical", lambda p: json.dumps(p, sort_keys=True))
            )
            admit = staticmethod(api.admit)
            record_intent = inst.record_intent
            record_result = inst.record_result
            reconcile = inst.reconcile
            mark_unknown = getattr(inst, "mark_unknown", None)

        job_id = _ledger_step(
            _Bound(), conn, tid, run_id, me, work, provider, crash, rec
        )
        if job_id is None:
            _out(status_file, rec)
            return 0
    else:
        caller = {
            "task": tid,
            "worker": me,
            "profile": profile,
            "model": model,
            "run_id": run_id,
        }
        job_id = provider.submit(idempotency_key=None, caller=caller)
        rec["effect"] = "performed"

    rec.update(phase="effect_done", job_id=job_id)
    _out(status_file, rec)
    (work / f"effect-done-{os.getpid()}").write_text("1")
    if crash == "after_effect":
        # The test SIGKILLs this exact PID here: effect done, completion never recorded.
        time.sleep(600)

    out_dir = work / "deliverables"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"{tid}.txt"
    data = deliverable_text(tid, job_id).encode()
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    digest = hashlib.sha256(data).hexdigest()
    try:
        done = kb.complete_task(
            conn,
            tid,
            result=f"deliverable {path.name} sha256={digest}",
            summary=f"published promo via {job_id}",
            metadata={
                "deliverable": str(path),
                "sha256": digest,
                "provider_job": job_id,
                "profile": profile,
                "model": model,
            },
            expected_run_id=run_id,
        )
    except Exception as exc:  # LiveClaimError etc. — recorded, not swallowed silently
        done = f"error: {type(exc).__name__}: {exc}"
    rec.update(phase="finished", completed=done, deliverable=str(path), sha256=digest)
    _out(status_file, rec)
    return 0


if __name__ == "__main__":
    sys.exit(main())
