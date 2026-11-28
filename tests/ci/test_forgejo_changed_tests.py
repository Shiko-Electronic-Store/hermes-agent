"""The Forgejo `python-tests` workflow picks tests with .forgejo/scripts/changed_tests.py."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("forgejo_changed_tests", ROOT / ".forgejo/scripts/changed_tests.py")
changed_tests = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(changed_tests)


def _tree(tmp_path: Path, *files: str) -> Path:
    for name in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    return tmp_path


def _pick(root: Path, *changed: str) -> list[str]:
    return changed_tests.select(list(changed), root)[0]


def test_module_runs_its_own_tests(tmp_path):
    root = _tree(tmp_path, "pkg/mod.py", "tests/pkg/test_mod.py", "tests/pkg/test_mod_extra.py", "tests/pkg/test_other.py")
    assert _pick(root, "pkg/mod.py") == ["tests/pkg/test_mod.py", "tests/pkg/test_mod_extra.py"]


def test_changed_test_file_runs_itself_and_a_helper_runs_its_directory(tmp_path):
    root = _tree(tmp_path, "tests/a/test_x.py", "tests/a/_helper.py", "tests/a/test_y.py")
    assert _pick(root, "tests/a/test_x.py") == ["tests/a/test_x.py"]
    assert _pick(root, "tests/a/_helper.py") == ["tests/a"]


def test_acceptance_suite_follows_the_modules_it_exercises(tmp_path):
    root = _tree(tmp_path, "hermes_cli/kanban_db.py", "tests/acceptance/test_a.py")
    assert _pick(root, "hermes_cli/kanban_db.py") == ["tests/acceptance"]
    assert _pick(root, "tests/acceptance/test_a.py") == ["tests/acceptance"]


def test_docs_and_web_changes_select_nothing(tmp_path):
    root = _tree(tmp_path, *changed_tests.CORE_TESTS)
    assert _pick(root, "README.md", "website/docs/x.md", "web/app.tsx") == []


def test_unmapped_python_and_workflow_changes_fall_back_to_the_core_set(tmp_path):
    root = _tree(tmp_path, "lonely.py", *changed_tests.CORE_TESTS)
    core = sorted(changed_tests.CORE_TESTS)
    assert _pick(root, "lonely.py") == core
    assert _pick(root, ".forgejo/workflows/python-tests.yml") == core
    assert _pick(root, "pyproject.toml") == core


def test_core_set_only_lists_tests_that_exist(tmp_path):
    assert _pick(_tree(tmp_path, "lonely.py"), "lonely.py") == []
    assert all((ROOT / path).exists() for path in changed_tests.CORE_TESTS)


def test_heavy_trees_are_never_selected(tmp_path):
    root = _tree(tmp_path, "pkg/mod.py", "tests/e2e/core/test_mod.py", "tests/docker/test_z.py")
    assert _pick(root, "pkg/mod.py", "tests/docker/test_z.py") == []


def test_result_is_capped(tmp_path, monkeypatch):
    names = [f"tests/many/test_m{i:03d}.py" for i in range(changed_tests.MAX_TARGETS + 5)]
    root = _tree(tmp_path, *names)
    targets, reasons = changed_tests.select(names, root)
    assert len(targets) == changed_tests.MAX_TARGETS
    assert any(reason.startswith("capped:") for reason in reasons)
