#!/usr/bin/env python3
"""Pick the Python test files to run for a change (Forgejo workflow `python-tests`).

Reads the changed paths (`git diff --name-only -z`) and prints one pytest target per line. Standard library only.

Rules:
  * every non-empty change runs the bounded CORE_TESTS set, a floor that does not depend on the narrower mapping
    (so docs, config, locale, lock, toolchain, deleted or unmapped files are never left untested);
  * a changed `tests/**/test_*.py` runs itself; any other changed file under `tests/` (helper, conftest, fixture,
    data) runs the nearest enclosing directory that has tests, never the whole `tests/` tree;
  * a changed non-test module `a/b/m.py` runs every `tests/**/test_m*.py` ("the module's tests");
  * `tests/acceptance/` is added when the change touches it or a module it exercises (ACCEPTANCE_TRIGGERS) and it
    has test files.
Heavy or service-backed trees are excluded except for the explicitly scoped Kanban review regression. More than MAX_TARGETS files, no base commit to
diff against, or a core set that no longer resolves fails the job (exit 1) instead of quietly testing less.
Only an empty diff selects nothing. Stdout is the target list; the reasons go to stderr.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ACCEPTANCE = "tests/acceptance"
# Source trees whose behaviour the interrupted-task acceptance suite exercises.
ACCEPTANCE_TRIGGERS = ("hermes_cli/", "gateway/", "plugins/kanban/", "utils/", "hermes_state.py", "persistence/")
# Cheap and green on a core-only test environment; part of every run.
CORE_TESTS = (
    "tests/ci/test_forgejo_changed_tests.py",
    "tests/persistence_sqlite/core/test_sqlite_wal_reset_gate.py",
    "tests/hermes_cli/test_sqlite_runtime.py",
)
# Trees that need real services, browsers, containers or other OSes; the upstream lanes own them.
EXCLUDED_DIRS = ("tests/e2e/", "tests/docker/", "tests/desktop/", "tests/install/", "tests/installation/",
                 "tests/integration/", "tests/manual/", "tests/evals/", "tests/perf_guards/")
# This file exercises real worker subprocesses with only a loopback fake provider.
# Do not opt any parent directory or other E2E suite into the Forgejo runner.
KANBAN_REVIEW_TEST = "tests/e2e/core/kanban/test_kanban_rate_limit_review.py"
KANBAN_REVIEW_TRIGGERS = frozenset({
    "hermes_cli/kanban_db.py",
    "hermes_cli/kanban_db_dispatch.py",
    "tests/e2e/core/kanban/_helpers.py",
    KANBAN_REVIEW_TEST,
})
MAX_TARGETS = 150


class TooManyTargets(Exception):
    """The change maps to more test files than one run is allowed to take."""


class NoRunnableTests(Exception):
    """The core test set does not resolve in this checkout."""


def _excluded(path: str) -> bool:
    return path.startswith(EXCLUDED_DIRS)


def _has_tests(folder: Path, root: Path) -> bool:
    """True when *folder* holds a runnable (non-excluded) test file."""
    return any(not _excluded(p.relative_to(root).as_posix()) for p in (root / folder).glob("**/test_*.py"))


def _nearest_test_dir(path: str, root: Path) -> Path | None:
    """Nearest enclosing directory below `tests/` that holds a runnable test file, or None."""
    folder = Path(path).parent
    while folder != Path("tests") and not _has_tests(folder, root):
        folder = folder.parent
    return None if folder == Path("tests") else folder


def select(changed: list[str], root: Path) -> tuple[list[str], list[str]]:
    """Return (targets, reasons) for the changed repo-relative paths; targets exist under *root*."""
    targets: set[str] = set()
    reasons: list[str] = []
    acceptance_runnable = _has_tests(Path(ACCEPTANCE), root)  # a directory without test files covers nothing

    def add(path: str, why: str) -> None:
        if (root / path).exists() and not _excluded(path) and path not in targets:
            targets.add(path)
            reasons.append(f"{path}: {why}")

    changed_paths = set(changed)
    if changed_paths & KANBAN_REVIEW_TRIGGERS:
        if not (root / KANBAN_REVIEW_TEST).is_file():
            raise NoRunnableTests(f"required Kanban review regression is missing: {KANBAN_REVIEW_TEST}")
        targets.add(KANBAN_REVIEW_TEST)
        reasons.append(f"{KANBAN_REVIEW_TEST}: targeted Kanban worker and review handoff regression")

    for path in sorted(changed_paths):
        if path == KANBAN_REVIEW_TEST:
            continue
        if acceptance_runnable and (path.startswith(ACCEPTANCE_TRIGGERS) or path.startswith(ACCEPTANCE + "/")):
            add(ACCEPTANCE, "touches or feeds the acceptance suite")
        if path.startswith("tests/"):
            if _excluded(path):
                reasons.append(f"{path}: heavy test tree, left to the upstream lanes")
            elif Path(path).name.startswith("test_") and path.endswith(".py"):
                add(path, "changed test file")
            elif (folder := _nearest_test_dir(path, root)) is not None:
                add(folder.as_posix(), "changed test helper or data -> nearest directory with tests")
        elif path.endswith(".py"):
            stem = Path(path).stem
            for test in sorted((root / "tests").glob(f"**/test_{stem}*.py")):
                add(test.relative_to(root).as_posix(), f"tests of changed module {path}")
    if not changed:
        return [], ["empty diff: nothing to test"]
    missing = [core for core in CORE_TESTS if not (root / core).exists()]
    if missing:  # checked on its own: other selected tests must not hide a floor that no longer resolves
        raise NoRunnableTests(f"the core test set is missing {', '.join(missing)}; update CORE_TESTS")
    for core in CORE_TESTS:
        add(core, "core floor")
    # A directory target already runs the files inside it.
    ordered = sorted(t for t in targets if not any(t.startswith(d + "/") for d in targets))
    if len(ordered) > MAX_TARGETS:
        raise TooManyTargets(f"{len(ordered)} test targets exceed the cap of {MAX_TARGETS}; "
                             "split the change or run the tests locally")
    return ordered, reasons


def _changed_paths(base: str) -> list[str]:
    out = subprocess.run(["git", "diff", "--name-only", "-z", "--no-renames", base, "HEAD"], check=True,
                         capture_output=True).stdout
    names = [os.fsdecode(name) for name in out.split(b"\0") if name]  # -z: names are never quoted or escaped
    if any("\n" in name for name in names):
        raise ValueError("a changed path contains a newline; the target list cannot carry it")
    return names


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", help="commit to diff HEAD against (the merge base)")
    parser.add_argument("--paths", nargs="*", help="changed paths instead of git diff (testing)")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[2]
    if args.paths is not None:
        changed = args.paths
    elif args.base:
        try:
            changed = _changed_paths(args.base)
        except (subprocess.CalledProcessError, ValueError) as error:
            print(f"error: cannot list the changed paths: {error}", file=sys.stderr)
            return 1
    else:
        print("error: no base commit to diff against", file=sys.stderr)
        return 1
    try:
        targets, reasons = select(changed, root)
    except (TooManyTargets, NoRunnableTests) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    for line in reasons:
        print(line, file=sys.stderr)
    print(f"{len(changed)} changed path(s) -> {len(targets)} test target(s)", file=sys.stderr)
    for target in targets:
        print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
