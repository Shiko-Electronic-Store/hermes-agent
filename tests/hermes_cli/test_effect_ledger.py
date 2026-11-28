"""Durable dormant effect admission: independent connections; local providers only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import sqlite3
from threading import Event

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.effect_ledger import EffectAuthority, EffectLedger, LedgerUnavailable

pytestmark = pytest.mark.platforms("posix")


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    return home


def enable(home):
    (home / "config.yaml").write_text("kanban:\n  effect_ledger_enabled: true\n")


def test_off_never_creates_effects_store(board):
    with pytest.raises(LedgerUnavailable, match="disabled"):
        EffectLedger()
    assert not (board / "core_authority").exists()


def test_admission_claim_and_result_are_durable_across_connections(board):
    enable(board)
    with pytest.raises(LedgerUnavailable, match="unavailable"):
        EffectLedger()
    assert not (board / "core_authority").exists()
    EffectLedger.initialize()
    kb.init_db()
    started, release = Event(), Event()
    called = []
    db_path = board / "core_authority" / "effects.db"

    class Provider:
        supports_idempotency = False
        binding_id = "isolated-fixture-provider"

        def invoke(self, idempotency_key):
            called.append(idempotency_key)
            with closing(sqlite3.connect(db_path)) as db:
                # An independent connection observes the intent before the fake effect.
                assert db.execute("SELECT state FROM effects").fetchall() == [("intent",)]
            started.set()
            assert release.wait(8), "test did not release the synthetic provider"
            return "fixture-ref"

    with closing(kbc.connect()) as conn:
        task_id = kb.create_task(conn, title="effect fixture", assignee="fixture")
        task = kb.claim_task(conn, task_id)
        assert task is not None and task.current_run_id is not None
        authority = EffectAuthority("fixture-charter", task_id, task.current_run_id, kb.kanban_db_path())
        ledger = EffectLedger()
        provider = Provider()
        def invoke():
            with closing(kbc.connect()) as own:
                return ledger.execute(own, authority, step="publish", params={"synthetic": True}, adapter=provider)
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(invoke)
            try:
                assert started.wait(8)
                stale = ledger.execute(conn, replace(authority, run_id=authority.run_id + 1),
                                       step="publish", params={"synthetic": True}, adapter=provider)
                assert stale.state == "denied"
                wrong_board = replace(authority, board_db=board / "different.db")
                with pytest.raises(LedgerUnavailable, match="different board"):
                    ledger.execute(conn, wrong_board, step="publish", params={}, adapter=provider)
                duplicate = ledger.execute(conn, authority, step="publish", params={"synthetic": True}, adapter=provider)
                assert duplicate.state == "attempt_in_progress"
                different_step = ledger.execute(conn, authority, step="another-step", params={}, adapter=provider)
                assert different_step.state == "reconcile_required"
            finally:
                release.set()
            assert first.result(timeout=8).provider_ref == "fixture-ref"
        assert len(called) == 1
        reopened = EffectLedger()
        assert reopened.verify_chain("fixture-charter")
        replay = reopened.execute(conn, authority, step="publish", params={"synthetic": True}, adapter=provider)
        assert replay.state == "replayed_from_ledger" and replay.provider_ref == "fixture-ref"
        provider.binding_id = "different-fixture-provider"
        with pytest.raises(LedgerUnavailable, match="different provider namespace"):
            reopened.execute(conn, authority, step="publish", params={"synthetic": True}, adapter=provider)
        provider.binding_id = "isolated-fixture-provider"
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("UPDATE effects SET provider_ref='changed' WHERE state='result'")  # fixture only
        with pytest.raises(LedgerUnavailable, match="chain mismatch"):
            reopened.execute(conn, authority, step="publish", params={"synthetic": True}, adapter=provider)
        assert len(called) == 1


def test_bootstrap_does_not_repair_missing_or_corrupt_established_history(board):
    enable(board)
    EffectLedger.initialize()
    path = board / "core_authority" / "effects.db"
    original = path.read_bytes()
    with pytest.raises(LedgerUnavailable, match="bootstrap unavailable"):
        EffectLedger.initialize()
    assert path.read_bytes() == original
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA user_version=999")
    invalid = path.read_bytes()
    with pytest.raises(LedgerUnavailable, match="unsupported"):
        EffectLedger()
    assert path.read_bytes() == invalid
    path.rename(path.with_suffix(".fixture-backup"))
    with pytest.raises(LedgerUnavailable, match="unavailable"):
        EffectLedger()
    assert not path.exists()
