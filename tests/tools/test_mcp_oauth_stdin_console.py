"""``_is_interactive()`` must not trust ``isatty()`` alone on Windows: the CRT reports a DEVNULL /
detached stdin as a TTY, so the background gateway looked interactive and launched browser OAuth."""

import os
import subprocess
import sys

import pytest


@pytest.mark.platforms("windows")
def test_devnull_stdin_is_not_a_console_on_windows():
    code = ("import sys, os; sys.path.insert(0, os.getcwd()); "
            "from tools.mcp_oauth import _stdin_is_console; print(_stdin_is_console(), sys.stdin.isatty())")
    proc = subprocess.run([sys.executable, "-c", code], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, cwd=os.getcwd(), timeout=60, check=False)
    console, isatty = proc.stdout.split()
    assert isatty == "True", "premise: the Windows CRT calls DEVNULL a tty (else this guard is moot)"
    assert console == "False"



def test_paste_callback_annotation_accepts_native_thread_lock():
    """Import and resolve this hint on pre-3.13 Python, where Lock is a factory."""
    import threading
    from typing import get_type_hints

    from tools.mcp_oauth import _paste_callback_reader

    hint = get_type_hints(_paste_callback_reader)["lock"]
    assert isinstance(threading.Lock(), hint)
    assert isinstance(None, hint)
