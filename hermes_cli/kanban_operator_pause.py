"""Stop the exact worker captured at a committed, explicit operator pause."""
from __future__ import annotations

import logging
import os
import signal

from hermes_cli.config import load_config_readonly
from hermes_cli.config_backend import ConfigBackendUnavailable
from hermes_cli.kanban_db import kanban_home
from agent.runtime_scope import bind_profile_scope

_log = logging.getLogger(__name__)


def kanban_authority_flag(key: str) -> bool:
    # Reading does not hydrate profile credentials. The same board-owned flag is
    # used regardless of which worker profile or model gets the next run.
    try:
        with bind_profile_scope(str(kanban_home()), hydrate_secrets=False):
            section = load_config_readonly().get("kanban")
    except ConfigBackendUnavailable:
        _log.warning("kanban_authority_flag_unavailable")
        return False
    return isinstance(section, dict) and section.get(key) is True


def pause_enabled() -> bool:
    return kanban_authority_flag("operator_pause_immediate_stop")


def signal_paused_worker(pid, fingerprint, claim_lock, *, host_prefix: str) -> None:
    from hermes_cli.kanban_db_dispatch import _process_fingerprint

    if (not isinstance(pid, int) or pid <= 1 or pid == os.getpid()
            or not fingerprint or fingerprint == "unverified"
            or not str(claim_lock or "").startswith(host_prefix)):
        return
    if not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")):
        _log.warning("kanban_operator_pause_pidfd_unavailable")
        return
    try:
        descriptor = os.pidfd_open(pid)
        try:
            if _process_fingerprint(pid) == fingerprint:
                # A pause must not wait for a worker to cooperate. Already admitted
                # provider effects remain subject to durable reconciliation.
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
        finally:
            os.close(descriptor)
    except ProcessLookupError:
        return  # This exact worker is already gone.
    except OSError:
        _log.warning("kanban_operator_pause_signal_unavailable")