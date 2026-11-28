"""Debian/Ubuntu builds that backport the SQLite WAL-reset fix under the old version number are not "vulnerable".

The upstream version predicate (``tests/hermes_cli/test_sqlite_runtime.py``) cannot see a backport such as Ubuntu's
``3.46.1-9ubuntu0.4``. ``sqlite_support.is_sqlite_wal_reset_vulnerable()`` (the linked library) therefore also asks
dpkg, and answers "not vulnerable" only when every unknown or odd signal has been ruled out.
"""

from __future__ import annotations

import shutil
import subprocess
import types
from pathlib import Path

import pytest

import sqlite_support

V = (3, 46, 1)
LIB = "/usr/lib/x86_64-linux-gnu/libsqlite3.so.0.8.6"


@pytest.fixture(autouse=True)
def _fresh_cache():
    cached = sqlite_support._distro_backport_fixes_wal_reset  # tests below may monkeypatch the name
    cached.cache_clear()
    yield
    cached.cache_clear()


def _cp(returncode: int = 0, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")


class FakeDpkg:
    """Stand-in for ``_run_dpkg``: owner of the library, installed status|version, and the ``ge`` verdict."""

    def __init__(self, *, owner="libsqlite3-0:amd64", status="install ok installed", version="3.46.1-9ubuntu0.4",
                 ge=True, owner_rc=0):
        self.owner, self.status, self.version, self.ge, self.owner_rc = owner, status, version, ge, owner_rc
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[1] == "-S":
            return _cp(self.owner_rc, f"{self.owner}: {argv[2]}\n" if self.owner else "")
        if argv[1] == "-W":
            return _cp(0, f"{self.status}|{self.version}\n")
        if argv[1] == "--compare-versions":
            return _cp(0 if self.ge else 1)
        raise AssertionError(argv)


@pytest.fixture
def linux_system_sqlite(monkeypatch):
    monkeypatch.setattr(sqlite_support, "_IS_LINUX", True)
    monkeypatch.setattr(sqlite_support, "_mapped_libsqlite3_paths", lambda: [LIB])


def _fixed(monkeypatch, fake):
    monkeypatch.setattr(sqlite_support, "_run_dpkg", fake)
    return sqlite_support._distro_backport_fixes_wal_reset_uncached(V)


def test_fixed_ubuntu_package_counts_as_fixed(linux_system_sqlite, monkeypatch):
    fake = FakeDpkg()
    assert _fixed(monkeypatch, fake) is True
    assert fake.calls[-1] == [sqlite_support._DPKG, "--compare-versions", "3.46.1-9ubuntu0.4", "ge", "3.46.1-9ubuntu0.4"]


def test_older_package_stays_vulnerable(linux_system_sqlite, monkeypatch):
    assert _fixed(monkeypatch, FakeDpkg(version="3.46.1-9ubuntu0.3", ge=False)) is False


@pytest.mark.skipif(not shutil.which("dpkg"), reason="needs dpkg's real version comparison")
def test_real_dpkg_orders_ubuntu_revisions_numerically():
    def ge(a, b):
        return sqlite_support._run_dpkg([sqlite_support._DPKG, "--compare-versions", a, "ge", b]).returncode == 0
    assert ge("3.46.1-9ubuntu0.10", "3.46.1-9ubuntu0.4")
    assert ge("3.46.1-9ubuntu0.4", "3.46.1-9ubuntu0.4")
    assert not ge("3.46.1-9ubuntu0.3", "3.46.1-9ubuntu0.4")
    assert not ge("3.46.1-9", "3.46.1-9ubuntu0.4")


@pytest.mark.parametrize("fake", [
    FakeDpkg(owner="python3.13-minimal:amd64"),            # library owned by something else
    FakeDpkg(owner=""),                                    # dpkg-query -S found no owner line
    FakeDpkg(owner_rc=1),                                  # file not owned by any package
    FakeDpkg(status="deinstall ok config-files"),          # removed, config left behind
    FakeDpkg(version="3.47.0-1"),                          # a different upstream than the running 3.46.1
    FakeDpkg(version="3.46.10-1"),                         # prefix trap: 3.46.10 is not 3.46.1
])
def test_odd_dpkg_state_stays_vulnerable(linux_system_sqlite, monkeypatch, fake):
    assert _fixed(monkeypatch, fake) is False


def test_unrunnable_dpkg_stays_vulnerable(linux_system_sqlite, monkeypatch):
    assert _fixed(monkeypatch, lambda argv: None) is False


@pytest.mark.parametrize("paths", [[], None])
def test_no_known_system_library_stays_vulnerable(monkeypatch, paths):
    """Bundled/static SQLite (``[]``) or a library replaced after loading (``None``): the package says nothing."""
    monkeypatch.setattr(sqlite_support, "_IS_LINUX", True)
    monkeypatch.setattr(sqlite_support, "_mapped_libsqlite3_paths", lambda: paths)
    monkeypatch.setattr(sqlite_support, "_run_dpkg", lambda argv: pytest.fail("dpkg must not be asked"))
    assert sqlite_support._distro_backport_fixes_wal_reset_uncached(V) is False


def test_every_mapped_library_must_be_the_fixed_package(monkeypatch):
    monkeypatch.setattr(sqlite_support, "_IS_LINUX", True)
    monkeypatch.setattr(sqlite_support, "_mapped_libsqlite3_paths", lambda: [LIB, "/opt/app/libsqlite3.so.0"])
    fake = FakeDpkg()
    real = fake.__call__

    def owner_differs(argv):
        if argv[1] == "-S" and argv[2].startswith("/opt/"):
            return _cp(1, "")
        return real(argv)

    assert _fixed(monkeypatch, owner_differs) is False


def test_non_linux_and_unlisted_versions_never_consult_dpkg(monkeypatch):
    monkeypatch.setattr(sqlite_support, "_run_dpkg", lambda argv: pytest.fail("dpkg must not be asked"))
    monkeypatch.setattr(sqlite_support, "_mapped_libsqlite3_paths", lambda: [LIB])
    monkeypatch.setattr(sqlite_support, "_IS_LINUX", False)
    assert sqlite_support._distro_backport_fixes_wal_reset_uncached(V) is False
    monkeypatch.setattr(sqlite_support, "_IS_LINUX", True)
    assert sqlite_support._distro_backport_fixes_wal_reset_uncached((3, 45, 1)) is False


def test_probe_exceptions_fail_closed(monkeypatch):
    def boom(version):
        raise RuntimeError("probe broke")
    monkeypatch.setattr(sqlite_support, "_distro_backport_fixes_wal_reset_uncached", boom)
    assert sqlite_support._distro_backport_fixes_wal_reset(V) is False


def test_maps_parser(tmp_path: Path, monkeypatch):
    maps = tmp_path / "maps"
    monkeypatch.setattr(sqlite_support, "_PROC_SELF_MAPS", str(maps))
    base = "7f0000000000-7f0000100000 r-xp 00000000 fd:00 123  "
    maps.write_text(f"{base}{LIB}\n{base}{LIB}\n{base}/usr/lib/libc.so.6\n{base}[heap]\n")
    assert sqlite_support._mapped_libsqlite3_paths() == [LIB]
    maps.write_text(f"{base}/usr/lib/libc.so.6\n")
    assert sqlite_support._mapped_libsqlite3_paths() == []
    maps.write_text(f"{base}{LIB} (deleted)\n")
    assert sqlite_support._mapped_libsqlite3_paths() is None
    monkeypatch.setattr(sqlite_support, "_PROC_SELF_MAPS", str(tmp_path / "missing"))
    assert sqlite_support._mapped_libsqlite3_paths() is None


def _linked(monkeypatch, version):
    monkeypatch.setattr(sqlite_support, "sqlite3", types.SimpleNamespace(sqlite_version_info=version))


def test_public_check_uses_the_backport_only_for_the_linked_library(monkeypatch):
    monkeypatch.setattr(sqlite_support, "_distro_backport_fixes_wal_reset", lambda version: True)
    _linked(monkeypatch, V)
    assert sqlite_support.is_sqlite_wal_reset_vulnerable() is False          # linked 3.46.1 + backport
    assert sqlite_support.is_sqlite_wal_reset_vulnerable(V) is True          # explicit version: upstream rule only
    assert sqlite_support.is_sqlite_wal_reset_vulnerable((3, 51, 2)) is True


def test_public_check_keeps_real_vulnerable_builds_vulnerable(monkeypatch):
    monkeypatch.setattr(sqlite_support, "_distro_backport_fixes_wal_reset", lambda version: False)
    _linked(monkeypatch, V)
    assert sqlite_support.is_sqlite_wal_reset_vulnerable() is True
    _linked(monkeypatch, (3, 51, 2))
    assert sqlite_support.is_sqlite_wal_reset_vulnerable() is True


def test_public_check_skips_dpkg_when_upstream_already_fixed(monkeypatch):
    monkeypatch.setattr(sqlite_support, "_distro_backport_fixes_wal_reset",
                        lambda version: pytest.fail("not needed for a fixed upstream version"))
    _linked(monkeypatch, (3, 51, 3))
    assert sqlite_support.is_sqlite_wal_reset_vulnerable() is False


def test_real_host_probe_never_raises():
    """Runs the real maps + dpkg path on whatever host this is (listed version), and an unlisted version."""
    assert isinstance(sqlite_support._distro_backport_fixes_wal_reset_uncached(V), bool)
    assert sqlite_support._distro_backport_fixes_wal_reset_uncached((9, 9, 9)) is False


def test_probe_runs_once_per_process(linux_system_sqlite, monkeypatch):
    fake = FakeDpkg()
    monkeypatch.setattr(sqlite_support, "_run_dpkg", fake)
    assert [sqlite_support._distro_backport_fixes_wal_reset(V) for _ in range(5)] == [True] * 5
    assert len(fake.calls) == 3  # -S, -W, --compare-versions: once, then cached


def test_duplicate_ownership_lines_for_the_same_package_are_fine(linux_system_sqlite, monkeypatch):
    def owner(argv):
        if argv[1] == "-S":
            return _cp(0, f"libsqlite3-0:amd64: {argv[2]}\nlibsqlite3-0:amd64: {argv[2]}\n")
        return FakeDpkg()(argv)
    assert _fixed(monkeypatch, owner) is True


def test_a_diversion_line_naming_another_owner_stays_vulnerable(linux_system_sqlite, monkeypatch):
    def owner(argv):
        if argv[1] == "-S":
            return _cp(0, f"diversion by libsqlite3-fake from: {argv[2]}\nlibsqlite3-0:amd64: {argv[2]}\n")
        return FakeDpkg()(argv)
    assert _fixed(monkeypatch, owner) is False
