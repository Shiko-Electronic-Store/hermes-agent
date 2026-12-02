"""The Forgejo `python-tests` workflow picks tests with .forgejo/scripts/changed_tests.py."""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("forgejo_changed_tests", ROOT / ".forgejo/scripts/changed_tests.py")
changed_tests = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(changed_tests)

CORE = sorted(changed_tests.CORE_TESTS)


def _tree(tmp_path: Path, *files: str, core: bool = True) -> Path:
    for name in (*files, *(changed_tests.CORE_TESTS if core else ())):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    return tmp_path


def _pick(root: Path, *changed: str) -> list[str]:
    return changed_tests.select(list(changed), root)[0]


def test_module_runs_its_own_tests_and_the_core_floor(tmp_path):
    root = _tree(tmp_path, "pkg/mod.py", "tests/pkg/test_mod.py", "tests/pkg/test_mod_extra.py",
                 "tests/pkg/test_other.py")
    assert _pick(root, "pkg/mod.py") == sorted([*CORE, "tests/pkg/test_mod.py", "tests/pkg/test_mod_extra.py"])


def test_changed_test_file_runs_itself_and_a_helper_runs_its_directory(tmp_path):
    root = _tree(tmp_path, "tests/a/test_x.py", "tests/a/_helper.py", "tests/a/test_y.py")
    assert _pick(root, "tests/a/test_x.py") == sorted([*CORE, "tests/a/test_x.py"])
    assert _pick(root, "tests/a/_helper.py") == sorted([*CORE, "tests/a"])


@pytest.mark.parametrize("helper", ["_helper.py", "conftest.py", "fixtures/helper.py", "fixtures/case.json"])
def test_gateway_helpers_select_the_directory_and_deduplicate_test_files(tmp_path, helper):
    helper = f"tests/gateway/{helper}"
    root = _tree(tmp_path, helper, "tests/gateway/test_foo.py", "tests/gateway/sub/test_bar.py")
    assert _pick(root, helper, "tests/gateway/test_foo.py", "tests/gateway/sub/test_bar.py") == sorted(
        [*CORE, "tests/gateway"])


@pytest.fixture
def run_selected_tests(tmp_path):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is unavailable")
    probe = subprocess.run([bash, "-c", "type mapfile >/dev/null 2>&1 || exit 77"],
                           capture_output=True, text=True, timeout=10)
    if probe.returncode == 77:
        pytest.skip("bash lacks mapfile (requires Bash 4+)")
    probe.check_returncode()
    workflow = YAML(typ="safe").load((ROOT / ".forgejo/workflows/python-tests.yml").read_text(encoding="utf-8"))
    step = next(step for step in workflow["jobs"]["python-tests"]["steps"]
                if step.get("name") == "Run the selected tests")
    stub = tmp_path / "scripts/run_tests.sh"
    stub.parent.mkdir()
    stub.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> invocations.txt\n'
                    'case "$1" in -j) exit "$GATEWAY_RC" ;; *) exit "$OTHER_RC" ;; esac\n',
                    encoding="utf-8", newline="\n")
    stub.chmod(0o755)

    def run(targets, other_rc=0, gateway_rc=0):
        (tmp_path / "targets.txt").write_text("".join(f"{target}\n" for target in targets),
                                             encoding="utf-8", newline="\n")
        result = subprocess.run([bash, "-c", step["run"]], cwd=tmp_path, capture_output=True, text=True,
                                timeout=10, env={**os.environ, **step["env"], "RUNNER_TEMP": ".",
                                                 "OTHER_RC": str(other_rc), "GATEWAY_RC": str(gateway_rc)})
        calls = tmp_path / "invocations.txt"
        return result, [line.split() for line in calls.read_text().splitlines()] if calls.exists() else []

    return run


@pytest.mark.parametrize("other,gateway", [
    ([], []),
    ([], ["tests/gateway"]),
    ([], ["tests/gateway/test_foo.py"]),
    ([], ["tests/gateway/sub/test_bar.py"]),
    (["tests/unit/test_a.py"], []),
    (["tests/gateway_extra/test_b.py"], []),
    (["tests/gateway_extra"], []),
    (["tests/unit/test_a.py", "tests/gateway_extra/test_b.py", "tests/gateway_extra"],
     ["tests/gateway", "tests/gateway/test_foo.py", "tests/gateway/sub/test_bar.py"]),
])
def test_workflow_routes_only_gateway_targets_to_the_limited_pass(run_selected_tests, other, gateway):
    result, calls = run_selected_tests([*gateway, *other])
    assert result.returncode == 0, result.stderr
    assert calls == ([other] if other else []) + ([["-j", "8", *gateway]] if gateway else [])


@pytest.mark.parametrize("other_rc,gateway_rc", [(0, 0), (7, 0), (0, 9), (7, 9)])
def test_workflow_runs_both_passes_and_preserves_failures(run_selected_tests, other_rc, gateway_rc):
    result, calls = run_selected_tests(["tests/gateway", "tests/unit/test_a.py"], other_rc, gateway_rc)
    assert calls == [["tests/unit/test_a.py"], ["-j", "8", "tests/gateway"]]
    assert result.returncode == (gateway_rc or other_rc), result.stderr


def test_acceptance_suite_follows_the_modules_it_exercises(tmp_path):
    root = _tree(tmp_path, "hermes_cli/kanban_db.py", "tests/acceptance/test_a.py")
    assert _pick(root, "hermes_cli/kanban_db.py") == sorted([*CORE, "tests/acceptance"])
    assert _pick(root, "tests/acceptance/test_a.py") == sorted([*CORE, "tests/acceptance"])


def test_docs_web_locale_and_config_changes_run_the_core_floor(tmp_path):
    root = _tree(tmp_path)
    for name in ("README.md", "website/docs/x.md", "web/app.tsx", "locales/en.yaml", "hermes_cli/defaults.yaml",
                 ".github/workflows/ci.yaml", ".forgejo/workflows/python-tests.yml", "pyproject.toml", "uv.lock",
                 "pytest.ini", "requirements-dev.txt", "lonely.py", "tests/hermes_cli/test_removed.py"):
        assert _pick(root, name) == CORE, name


def test_an_empty_diff_selects_nothing(tmp_path):
    assert changed_tests.select([], _tree(tmp_path)) == ([], ["empty diff: nothing to test"])


def test_core_set_exists_in_this_checkout():
    assert all((ROOT / path).exists() for path in changed_tests.CORE_TESTS)


def test_heavy_trees_are_never_selected(tmp_path):
    root = _tree(tmp_path, "pkg/mod.py", "tests/e2e/core/test_mod.py", "tests/docker/test_z.py")
    assert _pick(root, "pkg/mod.py", "tests/docker/test_z.py") == CORE
    assert _pick(root, "tests/e2e/data.json", "tests/docker/test_z.py") == CORE


def test_too_many_targets_fails_instead_of_testing_less(tmp_path):
    names = [f"tests/many/test_m{i:03d}.py" for i in range(changed_tests.MAX_TARGETS + 5)]
    with pytest.raises(changed_tests.TooManyTargets):
        changed_tests.select(names, _tree(tmp_path, *names))


def test_tests_root_helper_never_selects_the_whole_tree(tmp_path):
    root = _tree(tmp_path, "tests/conftest.py", "tests/e2e/test_a.py")
    assert _pick(root, "tests/conftest.py") == CORE


def test_missing_base_commit_is_an_error():
    assert changed_tests.main([]) == 1


def test_unusable_base_is_a_tidy_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert changed_tests.main(["--base", "deadbeef"]) == 1


def test_a_core_set_that_does_not_resolve_is_an_error_whatever_else_is_selected(tmp_path):
    with pytest.raises(changed_tests.NoRunnableTests):
        changed_tests.select(["lonely.py"], _tree(tmp_path, "lonely.py", core=False))
    root = _tree(tmp_path / "other", "lonely.py", "tests/unit/test_a.py", core=False)
    with pytest.raises(changed_tests.NoRunnableTests):
        changed_tests.select(["lonely.py", "tests/unit/test_a.py"], root)


def test_non_python_files_are_never_silently_skipped(tmp_path):
    root = _tree(tmp_path, "tests/unit/fixtures/case.json", "tests/unit/test_x.py", "tests/lonely/data.sql",
                 "hermes_cli/defaults.yaml")
    assert _pick(root, "tests/unit/fixtures/case.json") == sorted([*CORE, "tests/unit"])
    assert _pick(root, "tests/lonely/data.sql") == CORE
    assert _pick(root, "hermes_cli/defaults.yaml") == CORE


def test_fallback_is_decided_per_changed_path(tmp_path):
    root = _tree(tmp_path, "hermes_cli/new_feature.py", "tests/unit/test_unrelated.py")
    assert _pick(root, "hermes_cli/new_feature.py", "tests/unit/test_unrelated.py") == sorted(
        [*CORE, "tests/unit/test_unrelated.py"])


def test_acceptance_directory_without_tests_covers_nothing(tmp_path):
    root = _tree(tmp_path, "hermes_cli/new_feature.py", "tests/acceptance/README.md", "tests/acceptance/_helper.py")
    assert "tests/acceptance" not in _pick(root, "hermes_cli/new_feature.py", "tests/acceptance/_helper.py")


def test_python_test_helpers_use_the_nearest_directory_with_tests(tmp_path):
    root = _tree(tmp_path, "tests/unit/fixtures/helper.py", "tests/unit/test_consumer.py",
                 "tests/other/test_unrelated.py", "tests/lonely/helper.py")
    assert _pick(root, "tests/unit/fixtures/helper.py", "tests/other/test_unrelated.py") == sorted(
        [*CORE, "tests/other/test_unrelated.py", "tests/unit"])
    assert _pick(root, "tests/lonely/helper.py") == CORE


def test_changed_paths_are_read_unquoted(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=tmp_path, check=True,
                              capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    (tmp_path / "base").write_text("")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "tests" / "caf\u00e9").mkdir(parents=True)
    (tmp_path / "tests" / "caf\u00e9" / "test_x.py").write_text("")
    git("add", "-A")
    git("commit", "-qm", "change")
    monkeypatch.chdir(tmp_path)
    assert changed_tests._changed_paths(base) == ["tests/caf\u00e9/test_x.py"]
