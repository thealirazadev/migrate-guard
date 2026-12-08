"""Diff-base mode against a real scratch git repository (the only tests that spawn git)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from migrate_guard.cli import cli

pytestmark = pytest.mark.skipif(
    subprocess.run(["git", "--version"], capture_output=True).returncode != 0,
    reason="git is not available",
)

DROP = "DROP TABLE audit_legacy;\n"
SAFE = "CREATE TABLE fresh (id bigint);\n"


def git(repo: Path, *args: str) -> str:
    environment = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    return subprocess.run(
        ["git", *args], cwd=repo, env=environment, check=True, capture_output=True, text=True
    ).stdout


def commit(repo: Path, message: str, files: dict[str, str]) -> None:
    for name, text in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "-m", message)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo whose main branch already holds a dangerous migration, plus a feature branch."""
    root = tmp_path / "app"
    root.mkdir()
    git(root, "init", "--quiet", "--initial-branch=main")
    commit(root, "history", {"db/migrations/0001_old_drop.sql": DROP})
    git(root, "checkout", "--quiet", "-b", "feature")
    monkeypatch.chdir(root)
    monkeypatch.setenv("NO_COLOR", "1")
    return root


def check(*args: str) -> Result:
    return CliRunner().invoke(cli, ["check", "db/migrations", "--dialect", "postgres", *args])


def test_untouched_history_is_not_checked(repo: Path) -> None:
    full = check()
    narrowed = check("--diff-base", "main")

    assert full.exit_code == 1
    assert narrowed.exit_code == 0, narrowed.output
    assert narrowed.stdout == "no migration files to check\nverdict: PASS (fail_on = error)\n"


def test_only_files_changed_on_the_branch_are_checked(repo: Path) -> None:
    commit(repo, "new", {"db/migrations/0002_new_drop.sql": DROP, "README.md": "notes\n"})

    result = check("--diff-base", "main")

    assert result.exit_code == 1
    assert "db/migrations/0002_new_drop.sql" in result.stdout
    assert "0001_old_drop" not in result.stdout
    assert "checked 1 file" in result.stdout


def test_comparison_starts_at_the_merge_base(repo: Path) -> None:
    """Work merged to main after the branch point is not this branch's change."""
    git(repo, "checkout", "--quiet", "main")
    commit(repo, "on main", {"db/migrations/0003_main_drop.sql": DROP})
    git(repo, "checkout", "--quiet", "feature")
    commit(repo, "on feature", {"db/migrations/0002_feature.sql": SAFE})
    git(repo, "merge", "--quiet", "--no-edit", "main")

    result = check("--diff-base", "main")

    assert result.exit_code == 0, result.output
    assert "checked 1 file" in result.stdout


def test_modified_renamed_and_untracked_files_count_deleted_do_not(repo: Path) -> None:
    commit(repo, "base", {"db/migrations/0004_keep.sql": SAFE, "db/migrations/0005_old.sql": SAFE})
    git(repo, "branch", "--force", "base")
    (repo / "db/migrations/0004_keep.sql").write_text(SAFE + DROP, encoding="utf-8")
    git(repo, "mv", "db/migrations/0005_old.sql", "db/migrations/0005_renamed.sql")
    git(repo, "rm", "--quiet", "db/migrations/0001_old_drop.sql")
    (repo / "db/migrations/0006_untracked.sql").write_text(SAFE, encoding="utf-8")

    result = check("--diff-base", "base")

    assert "checked 3 files" in result.stdout
    assert "0004_keep.sql" in result.stdout  # the drop it gained is reported
    assert result.exit_code == 1


def test_works_from_a_subdirectory_with_relative_paths(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit(repo, "new", {"db/migrations/0002_new_drop.sql": DROP})
    monkeypatch.chdir(repo / "db")

    result = CliRunner().invoke(
        cli, ["check", "migrations", "--dialect", "postgres", "--diff-base", "main"]
    )

    assert result.exit_code == 1
    assert "migrations/0002_new_drop.sql" in result.stdout
    assert "checked 1 file" in result.stdout


def test_an_unknown_ref_is_an_exit_2_error_with_empty_stdout(repo: Path) -> None:
    result = check("--diff-base", "no-such-branch")

    assert result.exit_code == 2
    assert result.stdout == ""
    assert "git merge-base failed for --diff-base" in result.stderr


def test_a_ref_that_looks_like_an_option_is_refused(repo: Path) -> None:
    result = check("--diff-base", "--output=/tmp/pwned")

    assert result.exit_code == 2
    assert 'invalid --diff-base "--output=/tmp/pwned"' in result.stderr
    assert not Path("/tmp/pwned").exists()


def test_outside_a_git_repository_is_an_exit_2_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "plain"
    (plain / "db/migrations").mkdir(parents=True)
    (plain / "db/migrations/0001.sql").write_text(DROP, encoding="utf-8")
    monkeypatch.chdir(plain)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    result = check("--diff-base", "main")

    assert result.exit_code == 2
    assert result.stdout == ""
    assert "git rev-parse failed for --diff-base" in result.stderr


def test_a_shallow_clone_gets_a_fetch_depth_hint(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(repo, "checkout", "--quiet", "main")
    commit(repo, "main 2", {"db/migrations/0007.sql": SAFE})
    git(repo, "checkout", "--quiet", "feature")
    commit(repo, "feature 2", {"db/migrations/0008.sql": SAFE})
    shallow = tmp_path / "shallow"
    git(
        tmp_path,
        "clone",
        "--quiet",
        "--depth=1",
        "--no-single-branch",
        f"file://{repo}",
        str(shallow),
    )
    git(shallow, "checkout", "--quiet", "feature")
    monkeypatch.chdir(shallow)

    result = check("--diff-base", "origin/main")

    assert result.exit_code == 2
    assert "fetch-depth: 0" in result.stderr


def test_git_missing_from_path_is_an_exit_2_error(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(repo / "no-bin-here"))

    result = check("--diff-base", "main")

    assert result.exit_code == 2
    assert "git was not found on PATH" in result.stderr
