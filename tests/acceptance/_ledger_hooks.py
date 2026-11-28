"""Stable test interface to Core's Effect Ledger (design sections 5.2 and 6.1).

This is NOT an Effect Ledger. Dev card t_368c7ee8 implements the real ledger
behind a disabled-by-default flag. These acceptance tests talk to that
implementation only through this hook, so Dev can land the ledger without
rewriting the scenarios:

1. Put the implementation on one of ``CANDIDATE_MODULES`` (preferred:
   ``hermes_cli.effect_ledger``).
2. Expose the duck-typed API documented on ``LedgerAPI`` below. Aliases are
   fine; update this hook in the same PR if the names differ.
3. ``is_enabled()`` must become true when the flag is on. The tests set
   ``HERMES_EFFECT_LEDGER=1`` in the pytest process and in the stub worker
   so the disabled-by-default flag is on for this hermetic run only.

Until ``ledger_active()`` is true, S1.5/S1.6 and S2.2/S2.5 (before-reap
window) are strict expected failures, and S3 is skipped. ``ledger_active()``
is the single predicate used by the stub worker, the expected-failure gate
and the S3 skip: the module must be importable, the flag/probe must be on,
and the duck-typed API must be present. Once it is true, those checks are
required passes.
"""

from __future__ import annotations

import importlib
import os
from typing import Any, Optional, Protocol

# Test-side name for the disabled-by-default Core flag. Dev should honour this
# env var or map it onto the real config key and, if needed, extend FLAG_ENVS.
FLAG_ENV = "HERMES_EFFECT_LEDGER"
FLAG_ENVS = (FLAG_ENV, "HERMES_CORE_EFFECT_LEDGER", "HERMES_CORE_AUTHORITY")
CANDIDATE_MODULES = (
    "hermes_cli.effect_ledger",
    "hermes_cli.core_authority",
    "hermes_cli.core_authority.effect_ledger",
    "gateway.effect_ledger",
)


class LedgerAPI(Protocol):
    """Duck-typed surface the stub worker calls. All of these are required."""

    def is_enabled(self) -> bool: ...

    def EffectLedger(self, path: Any = None) -> Any:
        """Durable per-home store (default: ``$HERMES_HOME/core_authority/effects.db``)."""
        ...

    def effect_key(self, charter_id: str, step_key: str, params: dict) -> str:
        """``sha256(charter_id | step_key | canonical(params))`` (design 6.1 r3)."""
        ...

    def canonical(self, params: dict) -> str: ...

    def admit(
        self, kconn: Any, task_id: str, run_id: Optional[int]
    ) -> tuple[bool, str]:
        """Refuse unless the task is running, ``run_id`` is current, and there is no sticky block."""
        ...


# Methods on the ledger instance the worker uses:
#   record_intent(charter_id, key, *, params_digest, run_id, worker) -> (row, created)
#   record_result(charter_id, key, provider_ref, *, state="confirmed", run_id, worker)
#   mark_unknown(charter_id, key, *, run_id, worker)
#   reconcile(key) -> ("clean"|"resumable"|"ambiguous", row|None)
#   verify_chain(charter_id) -> bool


def flag_requested() -> bool:
    for name in FLAG_ENVS:
        if os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}:
            return True
    return False


def load_module():
    """First importable candidate, or None. Never instantiates a store."""
    for name in CANDIDATE_MODULES:
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    return None


def available() -> bool:
    return load_module() is not None


def is_enabled() -> bool:
    """True only when the implementation is importable and reports (or is) on."""
    mod = load_module()
    if mod is None:
        return False
    probe = getattr(mod, "is_enabled", None)
    if callable(probe):
        try:
            return bool(probe())
        except Exception:
            return False
    return flag_requested()


def apply_test_flag(env: Optional[dict] = None) -> dict:
    """Turn the test-side flag on in ``env`` (or ``os.environ``)."""
    target = env if env is not None else os.environ
    target[FLAG_ENV] = "1"
    return target


def export_api():
    """The loaded module if it is enabled and looks usable, else None."""
    if not is_enabled():
        return None
    mod = load_module()
    if mod is None:
        return None
    needed = ("effect_key", "admit")
    if not all(callable(getattr(mod, name, None)) for name in needed):
        return None
    if not (
        callable(getattr(mod, "EffectLedger", None))
        or callable(getattr(mod, "open_ledger", None))
    ):
        return None
    return mod


def ledger_active() -> bool:
    """True when the stub worker will actually follow the ledger path.

    This is the only predicate the expected-failure gate, the S3 skip and
    the worker may use. A module that is merely importable, or enabled
    without the duck-typed API, is not enough.
    """
    return export_api() is not None
