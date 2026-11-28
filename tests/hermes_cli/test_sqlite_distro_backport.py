"""Debian/Ubuntu builds that backport the SQLite WAL-reset fix under the old version number are not "vulnerable".

The upstream version predicate (``tests/hermes_cli/test_sqlite_runtime.py``) cannot see a backport such as Ubuntu's
``3.46.1-9ubuntu0.4``. ``sqlite_support.is_sqlite_wal_reset_vulnerable()`` (the linked library) therefore also asks
dpkg, and answers "not vulnerable" only when every unknown or odd signal has been ruled out.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import struct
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
    monkeypatch.setattr(sqlite_support, "_python_sqlite_uses_shared_libsqlite3", lambda: True)
    monkeypatch.setattr(sqlite_support, "_sqlite3_provider_path", lambda: LIB)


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
    FakeDpkg(version="3.46.1-9ubuntu1", ge=True),          # sibling Ubuntu revision that sorts above ubuntu0.4
    FakeDpkg(version="3.46.1-10"),                         # another packaging branch that merely sorts higher
    FakeDpkg(version="3.46.1-7+deb13u2", ge=True),         # Debian build; dpkg ordering must not vouch for it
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
    monkeypatch.setattr(sqlite_support, "_python_sqlite_uses_shared_libsqlite3", lambda: True)
    monkeypatch.setattr(sqlite_support, "_sqlite3_provider_path", lambda: LIB)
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


def test_library_replaced_between_maps_read_and_package_query_stays_vulnerable(monkeypatch):
    """An upgrade that finishes after the first maps read makes the new package describe a library never loaded."""
    monkeypatch.setattr(sqlite_support, "_IS_LINUX", True)
    monkeypatch.setattr(sqlite_support, "_python_sqlite_uses_shared_libsqlite3", lambda: True)
    monkeypatch.setattr(sqlite_support, "_sqlite3_provider_path", lambda: LIB)
    reads = iter([[LIB], None])  # second read sees the mapping marked (deleted)
    monkeypatch.setattr(sqlite_support, "_mapped_libsqlite3_paths", lambda: next(reads))
    assert _fixed(monkeypatch, FakeDpkg()) is False
    reads = iter([[LIB], [LIB, "/usr/lib/x86_64-linux-gnu/libsqlite3.so.0.9.9"]])
    monkeypatch.setattr(sqlite_support, "_mapped_libsqlite3_paths", lambda: next(reads))
    assert _fixed(monkeypatch, FakeDpkg()) is False


def test_python_not_linked_to_the_shared_library_stays_vulnerable(monkeypatch):
    """A static/built-in _sqlite3 carries its own SQLite: the mapped system library proves nothing about it."""
    monkeypatch.setattr(sqlite_support, "_IS_LINUX", True)
    monkeypatch.setattr(sqlite_support, "_mapped_libsqlite3_paths", lambda: [LIB])
    monkeypatch.setattr(sqlite_support, "_python_sqlite_uses_shared_libsqlite3", lambda: False)
    monkeypatch.setattr(sqlite_support, "_run_dpkg", lambda argv: pytest.fail("dpkg must not be asked"))
    assert sqlite_support._distro_backport_fixes_wal_reset_uncached(V) is False


def _fake_elf(needed: list[str]) -> bytes:
    """Minimal ELF64-LE shared object: one PT_LOAD covering the file, one PT_DYNAMIC with DT_NEEDED + DT_STRTAB."""
    strtab = b"\0" + b"".join(name.encode() + b"\0" for name in needed)
    offsets, cursor = [], 1
    for name in needed:
        offsets.append(cursor)
        cursor += len(name) + 1
    ehdr_size, phdr_size, nph = 64, 56, 2
    dyn_off = ehdr_size + nph * phdr_size
    entries = [(1, off) for off in offsets]
    str_off = dyn_off + 16 * (len(entries) + 2)
    entries += [(5, str_off), (0, 0)]
    dyn = b"".join(struct.pack("<qQ", tag, value) for tag, value in entries)
    total = str_off + len(strtab)
    header = b"\x7fELF" + bytes([2, 1, 1, 0]) + bytes(8) + struct.pack(
        "<HHIQQQIHHHHHH", 3, 62, 1, 0, ehdr_size, 0, 0, ehdr_size, phdr_size, nph, 0, 0, 0)
    load = struct.pack("<IIQQQQQQ", 1, 5, 0, 0, 0, total, total, 0x1000)
    dynamic = struct.pack("<IIQQQQQQ", 2, 6, dyn_off, dyn_off, dyn_off, len(dyn), len(dyn), 8)
    return header + load + dynamic + dyn + strtab


def test_elf_needed_parser(tmp_path: Path):
    shared = tmp_path / "shared.so"
    shared.write_bytes(_fake_elf(["libsqlite3.so.0", "libc.so.6"]))
    assert sqlite_support._elf_needed_libraries(str(shared)) == ["libsqlite3.so.0", "libc.so.6"]
    static = tmp_path / "static.so"
    static.write_bytes(_fake_elf(["libc.so.6"]))
    assert sqlite_support._elf_needed_libraries(str(static)) == ["libc.so.6"]
    junk = tmp_path / "junk.so"
    junk.write_bytes(b"not an elf at all")
    assert sqlite_support._elf_needed_libraries(str(junk)) is None
    truncated = tmp_path / "truncated.so"
    truncated.write_bytes(_fake_elf(["libsqlite3.so.0"])[:100])
    assert sqlite_support._elf_needed_libraries(str(truncated)) is None
    assert sqlite_support._elf_needed_libraries(str(tmp_path / "missing.so")) is None


def test_python_sqlite_link_check_reads_the_extension(tmp_path: Path, monkeypatch):
    def with_extension(path: Path, mapped: bool = True):
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: types.SimpleNamespace(origin=str(path)))
        monkeypatch.setattr(sqlite_support, "_mapped_object_paths",
                            lambda: {os.path.realpath(path)} if mapped else set())
        return sqlite_support._python_sqlite_uses_shared_libsqlite3()
    linked = tmp_path / "_sqlite3.cpython-313-x86_64-linux-gnu.so"
    linked.write_bytes(_fake_elf(["libsqlite3.so.0", "libc.so.6"]))
    assert with_extension(linked) is True
    assert with_extension(linked, mapped=False) is False   # file on disk is not the one this process loaded
    embedded = tmp_path / "_sqlite3_embedded.so"
    embedded.write_bytes(_fake_elf(["libc.so.6"]))
    assert with_extension(embedded) is False
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: types.SimpleNamespace(origin="built-in"))
    assert sqlite_support._python_sqlite_uses_shared_libsqlite3() is False
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert sqlite_support._python_sqlite_uses_shared_libsqlite3() is False


def test_real_interpreter_link_check_never_raises():
    assert isinstance(sqlite_support._python_sqlite_uses_shared_libsqlite3(), bool)


def test_object_paths_skip_deleted_mappings(tmp_path: Path, monkeypatch):
    maps = tmp_path / "maps"
    monkeypatch.setattr(sqlite_support, "_PROC_SELF_MAPS", str(maps))
    base = "7f0000000000-7f0000100000 r-xp 00000000 fd:00 123  "
    maps.write_text(f"{base}/a/_sqlite3.so\n{base}/b/old.so (deleted)\n{base}[heap]\n")
    assert sqlite_support._mapped_object_paths() == {"/a/_sqlite3.so"}
    monkeypatch.setattr(sqlite_support, "_PROC_SELF_MAPS", str(tmp_path / "missing"))
    assert sqlite_support._mapped_object_paths() == set()


def test_elf_parser_swallows_overflowing_offsets(tmp_path: Path):
    blob = bytearray(_fake_elf(["libsqlite3.so.0"]))
    dyn_off = 64 + 2 * 56
    struct.pack_into("<qQ", blob, dyn_off, 1, 2**64 - 1)  # DT_NEEDED name offset beyond sys.maxsize
    hostile = tmp_path / "hostile.so"
    hostile.write_bytes(bytes(blob))
    assert sqlite_support._elf_needed_libraries(str(hostile)) is None


@pytest.mark.parametrize("provider", [None, "/opt/sqlite/oldsqlite.so", "/usr/lib/x86_64-linux-gnu/libsqlite3.so.0.9.9"])
def test_the_sqlite_that_underscore_sqlite3_binds_must_be_a_verified_system_library(linux_system_sqlite, monkeypatch,
                                                                                    provider):
    """A vulnerable copy under another file name (e.g. behind a libsqlite3.so.0 symlink) escapes the mapped-name
    filter; the provider ``_sqlite3`` really binds must itself be one of the dpkg-verified libraries."""
    monkeypatch.setattr(sqlite_support, "_sqlite3_provider_path", lambda: provider)
    assert _fixed(monkeypatch, FakeDpkg()) is False


def test_provider_path_on_this_host_is_a_real_file_or_none():
    path = sqlite_support._sqlite3_provider_path()
    assert path is None or os.path.isabs(path)


def test_a_preloaded_sqlite_under_another_name_is_not_vouched_for_by_the_provider_probe(tmp_path):
    """Real dynamic loader, no fakes: an ``LD_PRELOAD`` object defining ``sqlite3_libversion`` interposes on the
    system library for ``_sqlite3``'s relocations. The probe must not name the patched system library then."""
    import shutil
    import subprocess
    import sys
    if not sqlite_support._IS_LINUX or not shutil.which("gcc") or not sqlite_support._python_sqlite_uses_shared_libsqlite3():
        pytest.skip("needs Linux, gcc and a dynamically linked _sqlite3")
    shim = tmp_path / "oldsqlite_shim.so"
    source = tmp_path / "shim.c"
    source.write_text('const char *sqlite3_libversion(void){return "3.46.1";}\n')
    subprocess.run(["gcc", "-shared", "-fPIC", "-o", str(shim), str(source)], check=True)
    probe = ("import sys; sys.path.insert(0, %r); import sqlite_support as s; print(s._sqlite3_provider_path())"
             % os.path.dirname(os.path.abspath(sqlite_support.__file__)))
    clean = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True).stdout.strip()
    preloaded = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True,
                               env={**os.environ, "LD_PRELOAD": str(shim)}).stdout.strip()
    assert clean != "None"
    assert preloaded == "None"
