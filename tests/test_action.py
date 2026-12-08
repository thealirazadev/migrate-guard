"""The composite GitHub Action: action.yml wiring and scripts/action-run.sh.

The run script is exercised with a stub executable that records its arguments, and once
with the real CLI. The diff-base preparation runs against a shallow clone of a scratch
repository over file://, the way actions/checkout leaves a pull request checkout.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import REPO_ROOT

ACTION = REPO_ROOT / "action.yml"
SCRIPT = REPO_ROOT / "scripts" / "action-run.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("git") is None or os.name == "nt",
    reason="needs bash and git",
)

STUB = """#!/bin/sh
for arg in "$@"; do printf '%s\\n' "$arg"; done >"$STUB_OUT"
exit "${STUB_EXIT:-0}"
"""


def git_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_", "GITHUB_", "MG_"))
    }
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.invalid",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.invalid",
    )
    return env


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=git_env(), check=True, capture_output=True, text=True
    ).stdout.strip()


def run_action(
    cwd: Path, tmp_path: Path, bin_path: Path | None = None, **env: str
) -> tuple[int, list[str]]:
    stub = tmp_path / "stub"
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(0o755)
    out = tmp_path / "args.txt"
    full_env = git_env() | {"MG_BIN": str(bin_path or stub), "STUB_OUT": str(out)} | env
    completed = subprocess.run(
        ["bash", str(SCRIPT)], cwd=cwd, env=full_env, capture_output=True, text=True
    )
    args = out.read_text(encoding="utf-8").splitlines() if out.exists() else []
    return completed.returncode, args


def commits(repo: Path, branch: str, count: int, start_from: str | None = None) -> None:
    """`count` empty commits on `branch` (from `start_from`, else its tip), via fast-import."""
    try:
        parent = git(repo, "rev-parse", "--verify", "--quiet", start_from or branch)
    except subprocess.CalledProcessError:
        parent = None  # a branch with no commits yet
    lines = []
    for number in range(count):
        message = f"{branch} {number}"
        lines += [
            f"commit refs/heads/{branch}",
            "committer t <t@example.invalid> 1700000000 +0000",
            f"data {len(message)}",
            message,
        ]
        if number == 0 and parent:
            lines.append(f"from {parent}")
        lines.append("")
    subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo,
        env=git_env(),
        input="\n".join(lines) + "\n",
        text=True,
        check=True,
    )


def pull_request_checkout(tmp_path: Path, base_commits: int, main_ahead: int) -> Path:
    """A depth-1 clone of `feature`, branched `main_ahead` commits behind main's tip."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(origin))
    commits(origin, "main", base_commits)
    commits(origin, "feature", 2, start_from="main")
    commits(origin, "main", main_ahead)
    work = tmp_path / "work"
    git(
        tmp_path,
        "clone",
        "--quiet",
        "--depth=1",
        "--no-tags",
        "--branch=feature",
        f"file://{origin}",
        str(work),
    )
    git(work, "config", "--unset-all", "remote.origin.fetch")
    return work


def test_no_inputs_runs_a_plain_check(tmp_path: Path) -> None:
    code, args = run_action(tmp_path, tmp_path)

    assert code == 0
    assert args == ["check", "--"]


def test_inputs_map_to_flags_and_paths_follow_the_separator(tmp_path: Path) -> None:
    code, args = run_action(
        tmp_path,
        tmp_path,
        MG_PATHS="db/migrations\n  database/migrations  -odd",
        MG_CONFIG="ci/migrateguard.toml",
        MG_FORMAT="github",
        MG_FAIL_ON="warning",
        MG_DIFF_BASE="v1.2.0",
    )

    assert code == 0
    assert args == [
        "check",
        "--config",
        "ci/migrateguard.toml",
        "--format",
        "github",
        "--fail-on",
        "warning",
        "--diff-base",
        "v1.2.0",
        "--",
        "db/migrations",
        "database/migrations",
        "-odd",
    ]


def test_shell_syntax_in_inputs_is_passed_as_text(tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    code, args = run_action(tmp_path, tmp_path, MG_PATHS=f"$(touch {marker}) *")

    assert code == 0
    assert args == ["check", "--", "$(touch", f"{marker})", "*"]
    assert not marker.exists()


def test_empty_diff_base_runs_every_file_on_a_pull_request(tmp_path: Path) -> None:
    _, args = run_action(tmp_path, tmp_path, MG_DIFF_BASE="", GITHUB_BASE_REF="main")

    assert args == ["check", "--"]


def test_exit_code_of_the_cli_is_the_step_result(tmp_path: Path) -> None:
    code, _ = run_action(tmp_path, tmp_path, STUB_EXIT="1")

    assert code == 1


def test_auto_diff_base_fetches_just_enough_history(tmp_path: Path) -> None:
    work = pull_request_checkout(tmp_path, base_commits=200, main_ahead=80)
    trace = tmp_path / "git-trace.txt"

    code, args = run_action(
        work, tmp_path, MG_DIFF_BASE="auto", GITHUB_BASE_REF="main", GIT_TRACE=str(trace)
    )

    assert code == 0
    assert args == ["check", "--diff-base", "origin/main", "--"]
    assert git(work, "log", "-1", "--format=%s", git(work, "merge-base", "origin/main", "HEAD"))
    assert git(work, "rev-parse", "--is-shallow-repository") == "true", fetch_report(work, trace)


def test_auto_diff_base_deepens_a_head_that_no_remote_branch_contains(tmp_path: Path) -> None:
    """Relative deepening only moves shallow boundaries the server can reach from its own refs.

    A checkout whose commit is on no remote branch (here the branch was deleted after the
    clone) kept HEAD one commit deep through every round and fell back to the full history,
    which is what the CI runner's git did for the test above. Each side is deepened by its own
    fetch, so HEAD's history grows whether or not a remote ref contains it.
    """
    work = pull_request_checkout(tmp_path, base_commits=200, main_ahead=80)
    git(tmp_path / "origin.git", "update-ref", "-d", "refs/heads/feature")
    trace = tmp_path / "git-trace.txt"

    code, args = run_action(
        work, tmp_path, MG_DIFF_BASE="auto", GITHUB_BASE_REF="main", GIT_TRACE=str(trace)
    )

    assert code == 0
    assert args == ["check", "--diff-base", "origin/main", "--"]
    assert git(work, "merge-base", "origin/main", "HEAD")
    assert git(work, "rev-parse", "--is-shallow-repository") == "true", fetch_report(work, trace)


def fetch_report(work: Path, trace: Path) -> str:
    """What the run script fetched, so a history-depth failure shows its own cause."""
    commands = [
        line.split("trace: built-in: ", 1)[1]
        for line in trace.read_text(encoding="utf-8").splitlines()
        if "trace: built-in: git fetch" in line or "trace: built-in: git merge-base" in line
    ]
    depths = {ref: git(work, "rev-list", "--count", ref) for ref in ("HEAD", "origin/main")}
    return f"{git(work, 'version')}; commits fetched {depths}; ran {commands}"


def test_auto_diff_base_unshallows_when_the_branch_point_is_far_back(tmp_path: Path) -> None:
    work = pull_request_checkout(tmp_path, base_commits=5, main_ahead=1400)

    _, args = run_action(work, tmp_path, GITHUB_BASE_REF="main")

    assert "origin/main" in args
    assert git(work, "merge-base", "origin/main", "HEAD")
    assert git(work, "rev-parse", "--is-shallow-repository") == "false"


def test_real_cli_gates_through_the_script(tmp_path: Path) -> None:
    cli = Path(sys.executable).parent / "migrate-guard"
    if not cli.exists():
        pytest.skip("migrate-guard is not installed next to the interpreter")

    code, _ = run_action(
        REPO_ROOT,
        tmp_path,
        bin_path=cli,
        MG_PATHS="tests/fixtures/sql/postgres/unsafe",
        MG_CONFIG=str(tmp_path / "missing-is-an-error.toml"),
    )
    assert code == 2

    config = tmp_path / "migrateguard.toml"
    config.write_text('[migrate-guard]\ndialect = "postgres"\n', encoding="utf-8")
    code, _ = run_action(
        REPO_ROOT,
        tmp_path,
        bin_path=cli,
        MG_PATHS="tests/fixtures/sql/postgres/unsafe",
        MG_CONFIG=str(config),
        MG_DIFF_BASE="",
    )
    assert code == 1
    code, _ = run_action(
        REPO_ROOT,
        tmp_path,
        bin_path=cli,
        MG_PATHS="tests/fixtures/sql/postgres/safe",
        MG_CONFIG=str(config),
    )
    assert code == 0


def test_action_yml_never_expands_inputs_inside_a_script() -> None:
    """`${{ }}` is only allowed as a whole `key: value`, never inside a `run:` body."""
    text = ACTION.read_text(encoding="utf-8")
    expressions = [line for line in text.splitlines() if "${{" in line]

    assert expressions
    for line in expressions:
        assert re.fullmatch(r"\s+[A-Za-z_-]+: \$\{\{ [\w.-]+ \}\}", line), line


def test_action_yml_passes_every_input_to_the_script() -> None:
    text = ACTION.read_text(encoding="utf-8")
    inputs = re.findall(r"^  ([a-z-]+):\n    description:", text, re.MULTILINE)
    script = SCRIPT.read_text(encoding="utf-8")

    assert inputs == ["paths", "config", "diff-base", "fail-on", "format", "version"]
    for name in inputs:
        assert f"${{{{ inputs.{name} }}}}" in text
    for variable in re.findall(r"(MG_[A-Z_]+): \$\{\{", text):
        assert variable in script or variable in ("MG_PYTHON", "MG_VERSION")
