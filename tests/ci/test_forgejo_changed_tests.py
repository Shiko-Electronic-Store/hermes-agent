"""The Forgejo `python-tests` workflow picks tests with .forgejo/scripts/changed_tests.py."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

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
    assert _pick(root, "README.md", "website/docs/x.md", "web/app.tsx", ".github/workflows/ci.yaml") == []


def test_unmapped_python_and_workflow_changes_fall_back_to_the_core_set(tmp_path):
    root = _tree(tmp_path, "lonely.py", *changed_tests.CORE_TESTS)
    core = sorted(changed_tests.CORE_TESTS)
    assert _pick(root, "lonely.py") == core
    assert _pick(root, ".forgejo/workflows/python-tests.yml") == core
    assert _pick(root, "pyproject.toml") == core


def test_core_set_only_lists_tests_that_exist(tmp_path):
    assert all((ROOT / path).exists() for path in changed_tests.CORE_TESTS)


def test_heavy_trees_are_never_selected(tmp_path):
    root = _tree(tmp_path, "pkg/mod.py", "tests/e2e/core/test_mod.py", "tests/docker/test_z.py", *changed_tests.CORE_TESTS)
    assert _pick(root, "pkg/mod.py", "tests/docker/test_z.py") == sorted(changed_tests.CORE_TESTS)
    assert _pick(root, "tests/e2e/data.json", "tests/docker/test_z.py") == []


def test_too_many_targets_fails_instead_of_testing_less(tmp_path):
    names = [f"tests/many/test_m{i:03d}.py" for i in range(changed_tests.MAX_TARGETS + 5)]
    root = _tree(tmp_path, *names)
    with pytest.raises(changed_tests.TooManyTargets):
        changed_tests.select(names, root)


def test_tests_root_helper_never_selects_the_whole_tree(tmp_path):
    root = _tree(tmp_path, "tests/conftest.py", "tests/e2e/test_a.py", *changed_tests.CORE_TESTS)
    targets = _pick(root, "tests/conftest.py")
    assert "tests" not in targets
    assert targets == sorted(changed_tests.CORE_TESTS)


def test_deleted_python_file_and_test_config_fall_back_to_the_core_set(tmp_path):
    root = _tree(tmp_path, *changed_tests.CORE_TESTS)
    core = sorted(changed_tests.CORE_TESTS)
    assert _pick(root, "tests/hermes_cli/test_removed.py") == core
    for name in ("pytest.ini", "tox.ini", "setup.cfg", ".python-version", "requirements-dev.txt"):
        assert _pick(root, name) == core, name


def test_missing_base_commit_is_an_error():
    assert changed_tests.main([]) == 1


def test_non_python_files_are_never_silently_skipped(tmp_path):
    root = _tree(tmp_path, "tests/unit/fixtures/case.json", "tests/unit/test_x.py", "tests/lonely/data.sql",
                 "hermes_cli/defaults.yaml", *changed_tests.CORE_TESTS)
    core = sorted(changed_tests.CORE_TESTS)
    assert _pick(root, "tests/unit/fixtures/case.json") == ["tests/unit"]
    assert _pick(root, "tests/lonely/data.sql") == core
    assert _pick(root, "hermes_cli/defaults.yaml") == core


def test_acceptance_trigger_without_the_suite_still_gets_the_core_set(tmp_path):
    root = _tree(tmp_path, "hermes_cli/new_feature.py", *changed_tests.CORE_TESTS)
    assert _pick(root, "hermes_cli/new_feature.py") == sorted(changed_tests.CORE_TESTS)


def test_a_needed_fallback_that_does_not_resolve_is_an_error(tmp_path):
    with pytest.raises(changed_tests.NoRunnableTests):
        changed_tests.select(["lonely.py"], _tree(tmp_path, "lonely.py"))
    assert changed_tests.select(["README.md"], tmp_path) == ([], [])


def test_other_selected_tests_do_not_hide_a_missing_core_set(tmp_path):
    root = _tree(tmp_path, "lonely.py", "tests/unit/test_a.py")
    with pytest.raises(changed_tests.NoRunnableTests):
        changed_tests.select(["lonely.py", "tests/unit/test_a.py"], root)


def test_fallback_is_decided_per_changed_path(tmp_path):
    root = _tree(tmp_path, "hermes_cli/new_feature.py", "tests/unit/test_unrelated.py", *changed_tests.CORE_TESTS)
    assert _pick(root, "hermes_cli/new_feature.py", "tests/unit/test_unrelated.py") == sorted(
        [*changed_tests.CORE_TESTS, "tests/unit/test_unrelated.py"])


def test_excluded_tests_do_not_make_a_directory_runnable(tmp_path):
    root = _tree(tmp_path, "tests/e2e/data.json", "tests/e2e/test_a.py", *changed_tests.CORE_TESTS)
    assert not changed_tests._has_tests(Path("tests/e2e"), root)
    assert _pick(root, "tests/e2e/data.json") == []


def test_changed_paths_are_read_unquoted(tmp_path):
    import subprocess
    run = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=tmp_path, check=True,
                                    capture_output=True)
    run("init", "-q")
    (tmp_path / "base").write_text("")
    run("add", "-A")
    run("commit", "-qm", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True).stdout.strip()
    (tmp_path / "tests" / "caf\u00e9").mkdir(parents=True)
    (tmp_path / "tests" / "caf\u00e9" / "test_x.py").write_text("")
    run("add", "-A")
    run("commit", "-qm", "change")
    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        assert changed_tests._changed_paths(base) == ["tests/caf\u00e9/test_x.py"]
    finally:
        os.chdir(cwd)


def test_python_test_helpers_use_the_nearest_directory_with_tests(tmp_path):
    root = _tree(tmp_path, "tests/unit/fixtures/helper.py", "tests/unit/test_consumer.py", "tests/other/test_unrelated.py")
    assert _pick(root, "tests/unit/fixtures/helper.py", "tests/other/test_unrelated.py") == [
        "tests/other/test_unrelated.py", "tests/unit"]


def test_a_helper_with_no_tests_around_it_gets_the_core_set(tmp_path):
    root = _tree(tmp_path, "tests/lonely/helper.py", *changed_tests.CORE_TESTS)
    assert _pick(root, "tests/lonely/helper.py") == sorted(changed_tests.CORE_TESTS)


def test_unusable_base_is_a_tidy_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert changed_tests.main(["--base", "deadbeef"]) == 1


def test_acceptance_directory_without_tests_covers_nothing(tmp_path):
    root = _tree(tmp_path, "hermes_cli/new_feature.py", "tests/acceptance/README.md", "tests/acceptance/_helper.py",
                 "tests/unit/test_unrelated.py", *changed_tests.CORE_TESTS)
    assert _pick(root, "hermes_cli/new_feature.py", "tests/unit/test_unrelated.py") == sorted(
        [*changed_tests.CORE_TESTS, "tests/unit/test_unrelated.py"])
    assert "tests/acceptance" not in _pick(root, "tests/acceptance/_helper.py")
