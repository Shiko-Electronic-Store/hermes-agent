"""How the kanban board account's worker client reaches the agent account's gateway (boundary mode).

The worker client runs as the board account; the gateway (the card's owner) runs as the agent account.
The usual discovery (``hermes_cli.gateway_runtime_discovery``) trusts only the caller's own uid and reads
pointer files and state from the caller's home. This path is narrower and trusts neither the agent's home
contents nor its own environment beyond what the board server handed it:

* the owner's uids come from the board server's root-owned config (``HERMES_KANBAN_OWNER_UIDS``);
* only the gateway's board listener, ``<owner home>/gateway.board.sock`` (or the multiplexer root's, for a
  served profile), is used, checked by ``lstat`` (a socket, owned by an owner uid, no access for others),
  never a pointer file; the gateway's own private socket stays out of reach;
* the listener is authenticated by ``SO_PEERCRED`` before a byte is sent;
* the ticket asked for is ``kanban-dispatch``: the gateway grants it to the configured board account only,
  and a connection redeemed with it may call ``kanban.run`` and ``prompt.receipt`` and nothing else.
"""
from __future__ import annotations

import json
import os
import socket
import stat
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Iterable, Optional

PURPOSE = "kanban-dispatch"
# The gateway's board listener (boundary mode), beside its private gateway.sock.
BOARD_SOCKET_NAME = "gateway.board.sock"
_MAX_ANSWER = 524288


def owner_uids_from_env(raw: Optional[str]) -> frozenset[int]:
    out = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return frozenset(out)


def _candidate_sockets(owner_home: Path) -> list[Path]:
    """The owner's own socket, then (a profile served by the default multiplexer) the root's."""
    home = Path(owner_home)
    candidates = [home / BOARD_SOCKET_NAME]
    if home.parent.name == "profiles":
        candidates.append(home.parent.parent / BOARD_SOCKET_NAME)
    return candidates


def _check_dir(path: Path, owner_uids: frozenset[int]) -> None:
    from hermes_cli.gateway_runtime_discovery import DiscoveryError, home_mode_unsafe
    node = path.lstat()
    if not stat.S_ISDIR(node.st_mode) or node.st_uid not in owner_uids or home_mode_unsafe(node, path):
        raise DiscoveryError("unsafe_control_path", f"{path} is not a directory only the owner account can write")


def owner_sockets(owner_home: Path, owner_uids: frozenset[int]) -> list[Path]:
    """The owner's board sockets that pass the checks, in order (its own, then the multiplexer
    root's); empty when none exists. The home is resolved first (a symlinked Hermes root is a supported
    spelling); the listener's uid is what authenticates it, checked on connect."""
    from hermes_cli.gateway_runtime_discovery import DiscoveryError
    if not owner_uids:
        raise DiscoveryError("unsafe_control_peer", "no owner account configured")
    try:
        owner_home = Path(owner_home).resolve(strict=True)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise DiscoveryError("unsafe_control_path",
                             f"cannot reach {owner_home} ({exc.strerror}): give the board account search access "
                             f"to the owner's home (HERMES_HOME_MODE=0710 with the board group)") from None
    found = []
    for path in _candidate_sockets(owner_home):
        try:
            node = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:  # an owner home this account cannot search: a setup problem, not a restart
            raise DiscoveryError("unsafe_control_path",
                                 f"cannot reach {path} ({exc.strerror}): give the board account search access "
                                 f"to the owner's home (HERMES_HOME_MODE=0710 with the board group)") from None
        _check_dir(path.parent, owner_uids)
        if (not stat.S_ISSOCK(node.st_mode) or node.st_uid not in owner_uids
                or stat.S_IMODE(node.st_mode) & 0o007):
            raise DiscoveryError("unsafe_control_path", f"{path} is not the owner account's private socket")
        found.append(path)
    return found


def owner_socket(owner_home: Path, owner_uids: frozenset[int]) -> Path:
    """The first of :func:`owner_sockets`, or ``FileNotFoundError`` when none exists."""
    found = owner_sockets(owner_home, owner_uids)
    if not found:
        raise FileNotFoundError(f"no gateway socket for {owner_home}")
    return found[0]


def _query(path: Path, owner_uids: frozenset[int], request: dict, timeout: float) -> dict:
    """One request line to the owner's control socket, after the listener's uid is verified."""
    from hermes_cli.gateway_runtime_discovery import DiscoveryError, socket_peer_uid
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(timeout)
        peer.connect(str(path))
        if socket_peer_uid(peer) not in owner_uids:
            raise DiscoveryError("unsafe_control_peer", "the socket's listener is not the owner account")
        peer.sendall(json.dumps(request).encode() + b"\n")
        data = bytearray()
        while b"\n" not in data:
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise TimeoutError
            peer.settimeout(budget)
            chunk = peer.recv(65536)
            if not chunk:
                raise DiscoveryError("incomplete_control_response")
            data.extend(chunk)
            if len(data) > _MAX_ANSWER:
                raise DiscoveryError("oversized_control_response")
    from hermes_cli.gateway_runtime_discovery import _identify_response
    return _identify_response(bytes(data))


def discover_owner(owner_home: Path, owner_uids: frozenset[int], *, timeout: float = 5.0):
    """``(GatewayDiscovery, socket path)`` for the owner of ``owner_home``, never starting anything."""
    from hermes_cli.gateway_runtime import GatewayDiscovery, _endpoint
    from hermes_cli.gateway_runtime_discovery import DiscoveryError
    try:
        paths = owner_sockets(owner_home, owner_uids)
    except DiscoveryError as exc:
        return GatewayDiscovery("inaccessible", reason_code=exc.reason, detail=exc.bounded_detail(500)), None
    home = Path(owner_home).resolve() if paths else Path(owner_home)
    for path in paths:  # a stale socket left by a dead gateway refuses; the next candidate may be live
        try:
            payload = _query(path, owner_uids, {"protocol": 1, "verb": "identify", "id": 1}, timeout)
        except (FileNotFoundError, ConnectionRefusedError):
            continue
        except TimeoutError:
            return GatewayDiscovery("inaccessible", reason_code="control_timeout"), None
        except DiscoveryError as exc:
            return GatewayDiscovery("inaccessible", reason_code=exc.reason, detail=exc.bounded_detail(500)), None
        except (OSError, ValueError, TypeError):
            return GatewayDiscovery("inaccessible", reason_code="invalid_control_peer"), None
        result = _endpoint(payload, home, path.parent)
        if result.state == "inaccessible" and result.reason_code == "profile_mismatch" and path.parent != home:
            continue  # the multiplexer root does not serve this profile: its own gateway is not up (yet)
        return result, path
    return GatewayDiscovery("absent", reason_code="no_owner"), None


def mint_ticket(path: Path, owner_uids: frozenset[int], endpoint, *, timeout: float = 5.0) -> str:
    from hermes_cli.gateway_client import GatewayClientError
    params = {"profile_id": endpoint.profile_id, "instance_id": endpoint.instance_id, "purpose": PURPOSE,
              "restart_wait": "refuse"}
    grant = _query(path, owner_uids, {"protocol": 1, "id": 1, "verb": "session-ticket", "params": params},
                   timeout)
    if any(grant.get(k) != v for k, v in {"profile_id": endpoint.profile_id,
                                          "instance_id": endpoint.instance_id, "runtime_protocol": 1}.items()) \
            or not isinstance(grant.get("ticket"), str) or not grant["ticket"]:
        raise GatewayClientError("Gateway bootstrap identity changed; retry launch")
    return grant["ticket"]


@asynccontextmanager
async def connect_owner(owner_home: Path, owner_uids: Iterable[int], *, max_size=8 * 1024 * 1024):
    """A ``GatewayClient`` on the owner's gateway with a ``kanban-dispatch`` grant. Errors are the
    usual ``GatewayUnavailableError`` / ``GatewayClientError`` the worker client already retries."""
    import asyncio
    from websockets.asyncio.client import connect
    from hermes_cli.gateway_client import (GATEWAY_WS_PROTOCOL, GatewayClient, GatewayClientError,
                                           GatewayUnavailableError, gateway_ws_target)
    from hermes_cli.gateway_runtime import attachable
    from hermes_cli.gateway_runtime_discovery import DiscoveryError
    uids = frozenset(owner_uids)
    result, path = await asyncio.to_thread(discover_owner, Path(owner_home), uids)
    if path is None or not attachable(result) or result.state != "ready":
        detail = f" ({result.detail})" if getattr(result, "detail", None) else ""
        raise GatewayUnavailableError(f"Gateway {result.state}: {result.reason_code or 'not_ready'}{detail}",
                                      result.state, result.reason_code)
    try:
        ticket = await asyncio.to_thread(mint_ticket, path, uids, result.endpoint)
    except DiscoveryError as exc:
        raise GatewayUnavailableError(f"Gateway inaccessible: {exc.reason}", "inaccessible", exc.reason) from exc
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        raise GatewayUnavailableError("Gateway absent: no_owner", "absent", "no_owner") from exc
    url, protocols = gateway_ws_target(result.endpoint, ticket)
    try:
        async with _no_redirect_connect(connect, url, subprotocols=protocols,
                                        open_timeout=10, max_size=max_size, proxy=None) as ws:
            if ws.subprotocol != GATEWAY_WS_PROTOCOL:
                raise GatewayClientError("Gateway protocol mismatch; update/restart required")
            async with GatewayClient(ws) as client:
                yield client
    except GatewayClientError:
        raise
    except (OSError, TimeoutError) as exc:
        raise GatewayClientError("Gateway connection failed; no local fallback") from exc


def _no_redirect_connect(connect_cls, *args, **kwargs):
    """Never follow handshake redirects, even to another path on the same owner."""
    if isinstance(connect_cls, type):
        class _NoRedirectConnect(connect_cls):
            def process_redirect(self, exc: Exception) -> Exception:
                return exc
        return _NoRedirectConnect(*args, **kwargs)
    return connect_cls(*args, **kwargs)  # preserve function fakes' call signatures


def board_socket_group() -> Optional[str]:
    """The group the gateway gives its control socket so the board account can reach it (boundary mode):
    ``HERMES_KANBAN_GATEWAY_SOCKET_GROUP`` or ``kanban.board_server.gateway_socket_group``; None otherwise."""
    value = os.environ.get("HERMES_KANBAN_GATEWAY_SOCKET_GROUP", "").strip()
    if value:
        return value
    try:
        from hermes_cli.config import cfg_get, load_config_readonly
        value = cfg_get(load_config_readonly(), "kanban", "board_server", "gateway_socket_group", default="")
    except Exception:
        return None
    return str(value).strip() or None
