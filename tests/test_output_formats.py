"""The json and github formats, and --fail-on as a flag."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from click.testing import Result
from conftest import SQL_SAFE, SQL_UNSAFE

from migrate_guard import __version__
from migrate_guard.config import Config
from migrate_guard.ir import Finding, SourceSpan
from migrate_guard.reporters import Report, github

FINDING_KEYS = [
    "code",
    "severity",
    "file",
    "line",
    "table",
    "message",
    "safe_alternative",
    "statement",
    "allowed",
    "allow_reason",
]


def test_json_document_follows_the_schema(run_cli: Callable[..., Result]) -> None:
    result = run_cli("check", SQL_UNSAFE, "--dialect", "postgres", "--format", "json")

    document = json.loads(result.stdout)
    assert list(document) == [
        "migrate_guard_version",
        "schema_version",
        "dialect",
        "postgres_version",
        "fail_on",
        "files_checked",
        "statements_checked",
        "findings",
        "summary",
        "verdict",
    ]
    assert document["migrate_guard_version"] == __version__
    assert document["schema_version"] == 1
    assert (document["dialect"], document["postgres_version"]) == ("postgres", 16)
    assert all(list(finding) == FINDING_KEYS for finding in document["findings"])
    order = [(f["file"], f["line"], f["code"]) for f in document["findings"]]
    assert order == sorted(order)
    assert list(document["summary"]) == ["error", "warning", "allowed", "gating"]
    assert document["verdict"] == "fail"
    assert result.exit_code == 1


def test_json_verdict_agrees_with_the_exit_code(run_cli: Callable[..., Result]) -> None:
    result = run_cli("check", SQL_SAFE, "--dialect", "postgres", "--format", "json")

    document = json.loads(result.stdout)
    assert (document["verdict"], result.exit_code) == ("pass", 0)
    assert document["findings"] == []
    assert document["summary"] == {"error": 0, "warning": 0, "allowed": 0, "gating": 0}


def test_json_marks_allowed_findings_and_has_null_postgres_version_on_mysql(
    run_cli: Callable[..., Result], tmp_path: Path
) -> None:
    migration = tmp_path / "0001_drop.sql"
    migration.write_text(
        '-- migrate-guard: allow MG004 reason="retired, OPS-1123"\nDROP TABLE audit_legacy;\n',
        encoding="utf-8",
    )
    result = run_cli("check", str(migration), "--dialect", "mysql", "--format", "json")

    document = json.loads(result.stdout)
    (finding,) = document["findings"]
    assert (finding["allowed"], finding["allow_reason"]) == (True, "retired, OPS-1123")
    assert document["postgres_version"] is None
    assert document["summary"]["allowed"] == 1
    assert (document["verdict"], result.exit_code) == ("pass", 0)


def test_github_format_emits_one_annotation_per_finding(
    run_cli: Callable[..., Result], tmp_path: Path
) -> None:
    migration = tmp_path / "0001_mixed.sql"
    migration.write_text(
        "CREATE INDEX users_email_idx ON users (email);\n"
        '-- migrate-guard: allow MG004 reason="retired, OPS-1123"\n'
        "DROP TABLE audit_legacy;\n"
        "THIS IS NOT SQL AT ALL;\n",
        encoding="utf-8",
    )
    result = run_cli("check", str(migration), "--dialect", "postgres", "--format", "github")

    lines = result.stdout.splitlines()
    assert lines[0].startswith(f"::error file={migration},line=1,title=MG002::CREATE INDEX")
    assert "Safe alternative: CREATE INDEX CONCURRENTLY" in lines[0]
    assert lines[1].startswith(f"::notice file={migration},line=3,title=MG004 (allowed)::")
    assert lines[1].endswith("Allowed: retired, OPS-1123")
    assert lines[2].startswith(f"::warning file={migration},line=4,title=MG000::")
    assert lines[3:] == [
        "checked 1 file, 3 statements",
        "3 findings: 1 error (1 gating), 1 warning, 1 allowed",
        "verdict: FAIL (fail_on = error)",
    ]
    assert result.exit_code == 1


def test_github_annotations_cannot_inject_workflow_commands() -> None:
    finding = Finding(
        code="MG004",
        severity="error",
        span=SourceSpan(file="db/a,b:c%.sql", line=2),
        message='DROP TABLE removes "x\n::add-mask::secret" and its data permanently.',
        safe_alternative="Stop using it\r\n::stop-commands::token",
        statement="DROP TABLE x",
    )
    report = Report(
        findings=(finding,), files_checked=1, statements_checked=1, config=Config("postgres")
    )

    annotation, *summary = github.render(report).splitlines()

    # Commands are only recognized at the start of a line, so `::` left inside the
    # single-line message is inert text.
    assert annotation.startswith("::error file=db/a%2Cb%3Ac%25.sql,line=2,title=MG004::")
    assert 'removes "x ::add-mask::secret" and' in annotation
    assert summary == [
        "checked 1 file, 1 statement",
        "1 finding: 1 error (1 gating), 0 warnings, 0 allowed",
        "verdict: FAIL (fail_on = error)",
    ]


def test_github_format_on_an_empty_file_set(run_cli: Callable[..., Result], tmp_path: Path) -> None:
    empty = tmp_path / "migrations"
    empty.mkdir()
    result = run_cli("check", str(empty), "--dialect", "postgres", "--format", "github")

    assert result.stdout == "no migration files to check\nverdict: PASS (fail_on = error)\n"
    assert result.exit_code == 0


def unparseable(tmp_path: Path) -> str:
    """A file whose only finding is the MG000 warning."""
    migration = tmp_path / "0001_garbage.sql"
    migration.write_text("THIS IS NOT SQL AT ALL;\n", encoding="utf-8")
    return str(migration)


def test_fail_on_warning_flag_gates_warnings(
    run_cli: Callable[..., Result], tmp_path: Path
) -> None:
    garbage = unparseable(tmp_path)

    default = run_cli("check", garbage, "--dialect", "postgres")
    strict = run_cli("check", garbage, "--dialect", "postgres", "--fail-on", "warning")

    assert default.exit_code == 0
    assert strict.exit_code == 1
    assert "verdict: FAIL (fail_on = warning)" in strict.stdout


def test_fail_on_flag_overrides_the_config(run_cli: Callable[..., Result], tmp_path: Path) -> None:
    config = tmp_path / "strict.toml"
    config.write_text('[migrate-guard]\ndialect = "postgres"\nfail_on = "warning"\n')
    garbage = unparseable(tmp_path)

    from_config = run_cli("check", garbage, "--config", str(config), "--format", "json")
    overridden = run_cli(
        "check", garbage, "--config", str(config), "--fail-on", "error", "--format", "json"
    )

    assert (json.loads(from_config.stdout)["fail_on"], from_config.exit_code) == ("warning", 1)
    assert (json.loads(overridden.stdout)["fail_on"], overridden.exit_code) == ("error", 0)


def test_unknown_format_is_a_usage_error(run_cli: Callable[..., Result]) -> None:
    result = run_cli("check", SQL_SAFE, "--dialect", "postgres", "--format", "xml")

    assert result.exit_code == 2
    assert result.stdout == ""
