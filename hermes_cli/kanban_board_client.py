"""Client for the kanban board server (:mod:`hermes_cli.kanban_board_server`).

One request per call over a Unix socket. The server decides who the caller is from the kernel-reported
peer uid, so nothing here asserts an identity: ``force`` is sent as intent and refused unless the caller's
account is an operator's. The client checks the other direction: when ``expected_server_uid`` is given, it
refuses to talk to a socket whose listener runs as anyone else, so an agent cannot stand up a look-alike
server and collect operator requests or run tokens. ``expected_server_uid`` is therefore mandatory.
"""
from __future__ import annotations

import math
import socket
from pathlib import Path
from typing import Any, Optional

from hermes_cli.gateway_runtime_discovery import socket_peer_uid as peer_uid
from hermes_cli.kanban_board_server import (
    PROTOCOL_VERSION,
    from_wire,
    recv_frame,
    send_frame,
    to_wire,
)


class BoardCallError(RuntimeError):
    """The server refused or the verb raised. ``remote_type`` is the server-side exception class name."""

    def __init__(self, remote_type: str, message: str):
        super().__init__(message)
        self.remote_type = remote_type


class BoardPolicyError(BoardCallError, PermissionError):
    """The caller's account may not do this (``PolicyRefused`` / ``RunTokenError`` on the server)."""


class BoardUnavailable(ConnectionError):
    """No server on the socket, or it is not the expected account's."""


_POLICY_TYPES = frozenset({"PolicyRefused", "RunTokenError"})


class BoardClient:
    def __init__(self, socket_path: Path | str, *, expected_server_uid: int, timeout: float = 60.0):
        if isinstance(expected_server_uid, bool) or not isinstance(expected_server_uid, int):
            raise TypeError("expected_server_uid must be the board account's uid")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not 0 < timeout <= 86400 * 365 or not math.isfinite(timeout)):
            raise ValueError("timeout must be a finite positive number no greater than one year")
        self.socket_path = str(socket_path)
        self.expected_server_uid = expected_server_uid
        self.timeout = timeout

    def _connect(self) -> socket.socket:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except OSError as exc:
            sock.close()
            raise BoardUnavailable(f"kanban board server not reachable at {self.socket_path}: {exc}") from None
        try:
            uid = peer_uid(sock)
        except OSError:
            uid = None
        if uid != self.expected_server_uid:  # checked before a single byte is sent
            sock.close()
            raise BoardUnavailable(
                f"{self.socket_path} is served by uid {uid}, not the board account "
                f"(uid {self.expected_server_uid}); refusing to talk to it")
        return sock

    def call(self, verb: str, *args: Any, board: Optional[str] = None, run_token: Optional[str] = None,
             **kwargs: Any) -> Any:
        request = {"v": PROTOCOL_VERSION, "verb": verb, "args": to_wire(list(args)),
                   "kwargs": to_wire(kwargs), "board": board, "run_token": run_token}
        sock = self._connect()
        try:
            try:
                send_frame(sock, request)
            except OSError:
                # The server stops reading a request it refuses (an agent frame over its limit) and
                # says why before closing; read that answer instead of surfacing a broken pipe.
                pass
            try:
                reply = recv_frame(sock, timeout_s=self.timeout)
            except OSError as exc:
                raise BoardUnavailable(f"kanban board server at {self.socket_path} dropped the request: "
                                       f"{exc}") from None
        finally:
            sock.close()
        if not isinstance(reply, dict):
            raise BoardCallError("BadReply", "the board server closed the connection without a reply")
        if reply.get("ok"):
            return from_wire(reply.get("result"))
        error = reply.get("error") or {}
        remote_type = str(error.get("type") or "Error")
        cls = BoardPolicyError if remote_type in _POLICY_TYPES else BoardCallError
        raise cls(remote_type, str(error.get("message") or remote_type))
