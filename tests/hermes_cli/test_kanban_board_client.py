"""Board client: it never talks to a socket served by the wrong account, and it maps refusals."""
from __future__ import annotations

import os
import shutil
import socket
import tempfile
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_board_server as bs
from hermes_cli.kanban_board_client import BoardCallError, BoardClient, BoardPolicyError, BoardUnavailable

pytestmark = pytest.mark.skipif(os.name != "posix", reason="boundary mode is POSIX only")


@pytest.fixture
def fake_server():
    """A bare listener answering every request with a canned reply, recording what it was sent."""
    folder = Path(tempfile.mkdtemp(prefix="kbc-", dir="/var/tmp"))
    path = folder / "board.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(4)
    state = {"reply": {"ok": True, "result": None}, "seen": []}

    def loop():
        while True:
            try:
                sock, _ = listener.accept()
            except OSError:
                return
            with sock:
                try:
                    frame = bs.recv_frame(sock)
                    if frame is None:  # the client hung up without sending
                        continue
                    state["seen"].append(frame)
                    bs.send_frame(sock, state["reply"])
                except OSError:
                    pass

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    yield path, state
    listener.close()
    shutil.rmtree(folder, ignore_errors=True)


def test_a_socket_served_by_another_account_is_refused_before_anything_is_sent(fake_server):
    path, state = fake_server
    with pytest.raises(BoardUnavailable, match="not the board account"):
        BoardClient(path, expected_server_uid=os.getuid() + 1).call(
            "complete_task", "t1", run_token="secret")
    assert state["seen"] == []


def test_bytes_and_the_run_token_travel_as_sent(fake_server):
    path, state = fake_server
    state["reply"] = {"ok": True, "result": bs.to_wire(b"\x00\xff")}

    assert BoardClient(path, expected_server_uid=os.getuid()).call(
        "store_attachment_bytes", "t1", "f.bin", b"\x01\x02", run_token="tok") == b"\x00\xff"

    sent = state["seen"][0]
    assert sent["verb"] == "store_attachment_bytes" and sent["run_token"] == "tok"
    assert bs.from_wire(sent["args"]) == ["t1", "f.bin", b"\x01\x02"]


@pytest.mark.parametrize("remote_type, cls", [("PolicyRefused", BoardPolicyError),
                                              ("RunTokenError", BoardPolicyError),
                                              ("ReviewApprovalError", BoardCallError)])
def test_refusals_keep_their_server_side_type(fake_server, remote_type, cls):
    path, state = fake_server
    state["reply"] = {"ok": False, "error": {"type": remote_type, "message": "no"}}

    with pytest.raises(cls) as info:
        BoardClient(path, expected_server_uid=os.getuid()).call("complete_task", "t1")
    assert info.value.remote_type == remote_type
    assert isinstance(info.value, PermissionError) is (cls is BoardPolicyError)


def test_no_server_is_unavailable_not_a_crash(tmp_path):
    with pytest.raises(BoardUnavailable):
        BoardClient(tmp_path / "no-such.sock", expected_server_uid=os.getuid()).call("create_task", title="x")


@pytest.mark.parametrize("uid", [None, True, "0"])
def test_the_board_accounts_uid_is_mandatory(uid):
    with pytest.raises(TypeError):
        BoardClient("/nonexistent/board.sock", expected_server_uid=uid)


@pytest.mark.parametrize("timeout", [float("nan"), float("inf"), -float("inf"), 1e300,
                                     10**1000, True, False, "30", None, 0, -1])
def test_invalid_timeouts_are_rejected_before_connect(timeout):
    with pytest.raises(ValueError, match="timeout"):
        BoardClient("/nonexistent/board.sock", expected_server_uid=1, timeout=timeout)


@pytest.mark.parametrize("timeout", [0.01, 60, 86400 * 365])
def test_finite_supported_timeouts_are_accepted(timeout):
    assert BoardClient("/unused", expected_server_uid=1, timeout=timeout).timeout == timeout
