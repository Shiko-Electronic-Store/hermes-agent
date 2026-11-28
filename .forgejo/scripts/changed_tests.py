#!/usr/bin/env python3
"""Pick the Python test files to run for a change (Forgejo workflow `python-tests`).

Reads changed paths (`git diff --name-only`) and prints one pytest target per line. Only the standard library.

Rules, in order:
  * a changed `tests/**/test_*.py` runs itself; any other changed file under `tests/` (a helper, a conftest,
    a fixture) runs its own directory (never the whole `tests/` tree);
  * a changed non-test module `a/b/m.py` runs every `tests/**/test_m*.py` ("the module's tests");
  * `tests/acceptance/` is added when the change touches it or a module it exercises (ACCEPTANCE_TRIGGERS);
  * a change that touches this workflow, the PM toolchain, the dependency locks or test configuration, a helper
    directly under `tests/`, a deleted Python file, or Python that maps to no test, adds the bounded CORE_TESTS set;
  * a changed non-Python file under `tests/` (fixture, data) runs the nearest enclosing directory that has tests, else the core set;
  * a Python module with no test file of its own (an acceptance-triggering one counts as covered only when
    `tests/acceptance` exists) and any other non-Python file outside the known no-test trees (SKIP_PREFIXES, SKIP_SUFFIXES) also fall
    back to the core set; only documentation, web/UI, assets and the upstream CI files select nothing.
Heavy or service-backed trees (EXCLUDED_DIRS) are never selected. More than MAX_TARGETS files, no base commit to
diff against, or a needed fallback that resolves to nothing fails the job (exit 1) instead of quietly testing less. Stdout is the target list; reasons go to stderr.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ACCEPTANCE = "tests/acceptance"
# Source trees whose behaviour the interrupted-task acceptance suite exercises.
ACCEPTANCE_TRIGGERS = ("hermes_cli/", "gateway/", "plugins/kanban/", "utils/", "hermes_state", "persistence/")
# Always cheap and green on a core-only test environment; run when nothing narrower is known.
CORE_TESTS = (
    "tests/ci/test_forgejo_changed_tests.py",
    "tests/persistence_sqlite/core/test_sqlite_wal_reset_gate.py",
    "tests/hermes_cli/test_sqlite_runtime.py",
)
# Trees that need real services, browsers, containers or other OSes; the upstream lanes own them.
EXCLUDED_DIRS = ("tests/e2e/", "tests/docker/", "tests/desktop/", "tests/install/", "tests/installation/",
                 "tests/integration/", "tests/manual/", "tests/evals/", "tests/perf_guards/")
# Changes that can break any test: the toolchain, the locks, or this workflow itself.
BROAD_PREFIXES = (".forgejo/", "pm/", "scripts/run_tests", "scripts/ci/setup_toolchain.py", ".github/actions/setup-pm/",
                  "requirements")
BROAD_FILES = ("pyproject.toml", "uv.lock", "pytest.ini", "setup.cfg", "setup.py", "tox.ini", ".python-version")
# Changes that cannot affect a Python test: docs, web/UI sources, media and the upstream (GitHub) CI files.
SKIP_PREFIXES = ("website/", "web/", "apps/", "ui-tui/", "tests-js/", "docs/", "assets/", "locales/", "contributors/",
                 ".github/")
SKIP_SUFFIXES = (".md", ".mdx", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico")
MAX_TARGETS = 150


class TooManyTargets(Exception):
    """The change maps to more test files than one run is allowed to take."""


class NoRunnableTests(Exception):
    """The change needs tests but the fallback set resolved to nothing runnable."""


def _excluded(path: str) -> bool:
    return path.startswith(EXCLUDED_DIRS)


def _has_tests(folder: Path, root: Path) -> bool:
    """True when *folder* holds a runnable (non-excluded) test file."""
    return any(not _excluded(str(p.relative_to(root))) for p in (root / folder).glob("**/test_*.py"))


def select(changed: list[str], root: Path) -> tuple[list[str], list[str]]:
    """Return (targets, reasons) for the changed repo-relative paths; targets exist under *root*."""
    targets: set[str] = set()
    reasons: list[str] = []
    python_unmapped = False
    broad = False

    def add(path: str, why: str) -> None:
        if (root / path).exists() and not _excluded(path) and path not in targets:
            targets.add(path)
            reasons.append(f"{path}: {why}")

    for path in sorted(set(changed)):
        if path.startswith(BROAD_PREFIXES) or path in BROAD_FILES:
            broad = True
            reasons.append(f"{path}: toolchain, lock, test configuration or workflow change -> core set")
        elif path.endswith(".py") and not (root / path).exists():
            broad = True
            reasons.append(f"{path}: deleted Python file -> core set")
        if path.startswith(ACCEPTANCE_TRIGGERS) or path.startswith(ACCEPTANCE + "/"):
            add(ACCEPTANCE, "touches or feeds the acceptance suite")
        if not path.endswith(".py"):
            if path.startswith("tests/") and not _excluded(path):
                folder = Path(path).parent
                while folder != Path("tests") and not _has_tests(folder, root):
                    folder = folder.parent  # nearest enclosing directory that has tests
                if folder != Path("tests"):
                    add(str(folder), "changed test data -> nearest directory with tests")
                else:
                    broad = True
                    reasons.append(f"{path}: test data with no tests beside it -> core set")
            elif not (path.startswith(SKIP_PREFIXES) or path.endswith(SKIP_SUFFIXES) or path.startswith(BROAD_PREFIXES)
                      or path in BROAD_FILES or _excluded(path)):
                python_unmapped = True
                reasons.append(f"{path}: not known to be test-free -> core set")
            continue
        name = Path(path).name
        if path.startswith("tests/"):
            if _excluded(path):
                reasons.append(f"{path}: heavy test tree, left to the upstream lanes")
            elif name.startswith("test_"):
                add(path, "changed test file")
            elif str(Path(path).parent) == "tests":
                broad = True  # a root helper (conftest, shared fixtures) reaches every test: never the whole tree
                reasons.append(f"{path}: helper at the root of tests/ -> core set")
            elif (root / path).parent.exists():
                add(str(Path(path).parent), "changed test helper -> its directory")
            continue
        stem = Path(path).stem
        found = [str(p.relative_to(root)) for p in sorted((root / "tests").glob(f"**/test_{stem}*.py"))
                 if not _excluded(str(p.relative_to(root)))]
        for test in found:
            add(test, f"tests of changed module {path}")
        # Per path: a module with no test file of its own is covered only by a suite that really exists here.
        if not found and not (path.startswith(ACCEPTANCE_TRIGGERS) and (root / ACCEPTANCE).exists()):
            python_unmapped = True
            reasons.append(f"{path}: no matching test file -> core set")
    if broad or python_unmapped:
        for core in CORE_TESTS:
            add(core, "core set")
        add(ACCEPTANCE, "core set")
        if not targets:
            raise NoRunnableTests("this change needs tests but none of the core set exists in this checkout")
    # A directory target already runs the files inside it.
    ordered = sorted(t for t in targets if not any(t.startswith(d + "/") for d in targets))
    if len(ordered) > MAX_TARGETS:
        raise TooManyTargets(f"{len(ordered)} test targets exceed the cap of {MAX_TARGETS}; "
                             "split the change or run the tests locally")
    return ordered, reasons


def _changed_paths(base: str) -> list[str]:
    out = subprocess.run(["git", "diff", "--name-only", "-z", "--no-renames", base, "HEAD"], check=True,
                         capture_output=True, text=True).stdout
    return [name for name in out.split("\0") if name]  # -z: names are never quoted or escaped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", help="commit to diff HEAD against (the merge base)")
    parser.add_argument("--paths", nargs="*", help="changed paths instead of git diff (testing)")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[2]
    if args.paths is not None:
        changed = args.paths
    elif args.base:
        changed = _changed_paths(args.base)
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
