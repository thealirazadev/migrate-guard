"""Command line entry point: flags, orchestration, exit codes. No analysis here.

Exit codes are frozen: 0 clean, 1 gating findings, 2 configuration or
environment error. Stdout carries the report and nothing else; on exit 2 it
stays empty, because a partial report is worse than none.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import NoReturn

import click

from . import __version__, allows
from .config import FAIL_ON_VALUES, MigrateGuardError, load_config
from .discovery import discover, read_source
from .engine import check_file, sort_findings
from .extractors import django, laravel, sql
from .reporters import FORMATS, Report, printable
from .reporters import github as github_reporter
from .reporters import json as json_reporter
from .reporters import text as text_reporter
from .rules import catalog, find
from .vcs import changed_since

EXTRACTORS = {"sql": sql.extract, "laravel": laravel.extract, "django": django.extract}


@click.group()
@click.version_option(__version__, "--version", message="migrate-guard %(version)s")
def cli() -> None:
    """Catch dangerous database migrations before they reach production."""


@cli.command()
@click.argument("paths", nargs=-1)
@click.option(
    "--diff-base",
    "diff_base",
    metavar="REF",
    default=None,
    help="Check only files changed since merge-base(REF, HEAD), for example origin/main.",
)
@click.option(
    "--config",
    "config_path",
    default=None,
    help="Config file to load  [default: ./.migrateguard.toml]",
)
@click.option(
    "--dialect",
    type=click.Choice(["postgres", "mysql"]),
    default=None,
    help="SQL dialect; overrides the config file.",
)
@click.option(
    "--postgres-version",
    type=int,
    default=None,
    help="Major PostgreSQL version driving MG001 and MG003  [default: 16]",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(FORMATS),
    default="text",
    show_default=True,
    help="Report format: text for people, json for tools, github for PR annotations.",
)
@click.option(
    "--fail-on",
    type=click.Choice(FAIL_ON_VALUES),
    default=None,
    help="Lowest severity that fails the run; overrides the config  [default: error]",
)
@click.option("--no-color", is_flag=True, help="Force plain output (same as NO_COLOR).")
def check(
    paths: tuple[str, ...],
    diff_base: str | None,
    config_path: str | None,
    dialect: str | None,
    postgres_version: int | None,
    output_format: str,
    fail_on: str | None,
    no_color: bool,
) -> None:
    """Lint migration files in PATHS (or the configured paths) and report findings."""
    try:
        config = load_config(config_path, dialect, postgres_version, fail_on)
        files = discover(list(paths) or list(config.paths))
        if diff_base is not None:
            files = changed_since(diff_base, files)

        findings = []
        warnings: list[str] = []
        statements = 0
        for migration in files:
            source = read_source(migration.path)
            inline = allows.parse_inline(migration.path, source, migration.format)
            result = EXTRACTORS[migration.format](migration.path, source, config.dialect)
            statements += result.statement_count
            findings.extend(
                allows.apply(check_file(result, config), migration.path, inline, config, warnings)
            )

        report = Report(
            findings=tuple(sort_findings(findings)),
            files_checked=len(files),
            statements_checked=statements,
            config=config,
        )
        output = _render(report, output_format, _use_color(no_color))
    except MigrateGuardError as exc:
        _abort(exc.message, exc.remedy)
    except Exception as exc:  # noqa: BLE001 - the CLI boundary never leaks a traceback
        if os.environ.get("MIGRATE_GUARD_DEBUG") == "1":
            raise
        _abort(f"internal error: {exc}")

    for warning in warnings:
        click.echo(f"warning: {printable(warning)}", err=True)
    click.echo(output, nl=False)
    sys.exit(1 if report.failed else 0)


@cli.command(name="rules")
def rules_command() -> None:
    """List every rule code with its default severity, dialects, and summary."""
    for entry in catalog():
        dialects = ",".join(entry.dialects)
        click.echo(f"{entry.code}  {entry.severity:<7}  {dialects:<14}  {entry.summary}")


@cli.command()
@click.argument("code")
def explain(code: str) -> None:
    """Print the full explanation for rule CODE, for example MG001."""
    entry = find(code.strip().upper())
    if entry is None:
        _abort(f'unknown rule code "{code}"; run migrate-guard rules for the list')
    click.echo(f"{entry.code}  {entry.severity}  {','.join(entry.dialects)}")
    click.echo(entry.summary)
    click.echo("")
    click.echo(entry.explanation.strip())


def _render(report: Report, output_format: str, color: bool) -> str:
    if output_format == "json":
        return json_reporter.render(report)
    if output_format == "github":
        return github_reporter.render(report)
    return text_reporter.render(
        report.findings,
        files_checked=report.files_checked,
        statements_checked=report.statements_checked,
        config=report.config,
        color=color,
    )


def _use_color(no_color: bool) -> bool:
    return not no_color and not os.environ.get("NO_COLOR") and sys.stdout.isatty()


def _abort(message: str, remedy: str | None = None) -> NoReturn:
    # Messages name paths and quote files, which may hold a newline or an escape sequence.
    click.echo(f"error: {printable(message)}", err=True)
    if remedy:
        click.echo(remedy, err=True)
    sys.exit(2)


def main() -> None:
    # sqlglot logs a warning whenever it falls back to a generic Command node;
    # that is normal for statements this tool does not model, and stderr belongs
    # to migrate-guard's own messages.
    logging.getLogger("sqlglot").setLevel(logging.ERROR)
    cli()


if __name__ == "__main__":
    main()
