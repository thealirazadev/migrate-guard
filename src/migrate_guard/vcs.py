"""Git integration for diff-base mode: narrow the discovered files to those changed since a ref.

Only the file set changes; rules, severities and config stay exactly as in a full
run, so a full run over the same tree is always a superset. The comparison starts
at `git merge-base REF HEAD`, not at REF itself, so a target branch that moved on
since the branch point never makes unrelated files look changed.

Changed means added, copied, modified or renamed (the new path) between the merge
base and the working tree, plus untracked files git does not ignore, so a new
migration is checked locally before it is staged. In CI the working tree is the
commit under test, so this is exactly the PR's change set.

git runs as a list of arguments (never through a shell), and a ref that starts
with `-` is refused so it cannot be read as an option.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from .config import MigrateGuardError
from .discovery import MigrationFile

GIT_TIMEOUT_SECONDS = 60
SHALLOW_REMEDY = (
    "the clone is shallow; fetch the history back to the merge base, "
    "for example actions/checkout with fetch-depth: 0"
)


def changed_since(ref: str, files: Sequence[MigrationFile]) -> list[MigrationFile]:
    """The subset of `files` changed since merge-base(ref, HEAD), in their given order."""
    if not ref.strip() or ref.startswith("-"):
        raise MigrateGuardError(f'invalid --diff-base "{ref}"; pass a branch, tag or commit')

    toplevel = Path(_git("rev-parse", "--show-toplevel").strip())
    try:
        base = _git("merge-base", ref, "HEAD").strip()
    except MigrateGuardError as exc:
        if _git("rev-parse", "--is-shallow-repository").strip() == "true":
            raise MigrateGuardError(exc.message, SHALLOW_REMEDY) from exc
        raise

    changed = _null_separated(
        _git("diff", "--name-only", "--diff-filter=ACMR", "-z", base, "--", cwd=toplevel)
    ) + _null_separated(_git("ls-files", "--others", "--exclude-standard", "-z", cwd=toplevel))
    wanted = {_resolve(toplevel / name) for name in changed}
    return [migration for migration in files if _resolve(Path(migration.path)) in wanted]


def _git(*args: str, cwd: Path | None = None) -> str:
    """Run one git command and return stdout; any failure is an exit-2 error."""
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as exc:
        raise MigrateGuardError(
            "--diff-base needs git, and git was not found on PATH",
            "install git or run without --diff-base",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise MigrateGuardError(
            f"git {args[0]} did not finish within {GIT_TIMEOUT_SECONDS} seconds"
        ) from exc
    if completed.returncode != 0:
        detail = _first_line(completed.stderr) or f"exit status {completed.returncode}"
        raise MigrateGuardError(f"git {args[0]} failed for --diff-base: {detail}")
    return completed.stdout


def _null_separated(output: str) -> list[str]:
    return [name for name in output.split("\0") if name]


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()
