"""Human-readable report, laid out per docs/design.md.

Color never carries meaning on its own: the severity word and the verdict text
say the same thing in plain output.
"""

from __future__ import annotations

import textwrap
from collections.abc import Sequence

from ..config import Config
from ..ir import Finding
from . import Report, printable, summarize, summary_lines

__all__ = ["render", "summarize"]

WIDTH = 80
RESET = "\033[0m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
DIM = "\033[2m"


def render(
    findings: Sequence[Finding],
    files_checked: int,
    statements_checked: int,
    config: Config,
    color: bool = False,
) -> str:
    """The whole report as one string, ending with a newline."""
    lines: list[str] = []

    if files_checked == 0:
        lines.append("no migration files to check")
    else:
        current_file: str | None = None
        for finding in findings:
            if finding.span.file != current_file:
                if current_file is not None:
                    lines.append("")
                current_file = finding.span.file
                lines.append(printable(current_file))
            lines.extend(_finding_lines(finding, color))
        lines.append("" if findings else "no problems found")

    report = Report(
        findings=tuple(findings),
        files_checked=files_checked,
        statements_checked=statements_checked,
        config=config,
    )
    verdict = _paint("FAIL", RED, color) if report.failed else _paint("PASS", GREEN, color)
    lines.extend(summary_lines(report, verdict))

    return "\n".join(lines) + "\n"


def _finding_lines(finding: Finding, color: bool) -> list[str]:
    severity_color = RED if finding.severity == "error" else YELLOW
    prefix = (
        f"{finding.span.line:>3}  "
        f"{_paint(finding.code, CYAN, color)}  "
        f"{_paint(f'{finding.severity:<7}', severity_color, color)}  "
    )
    indent = " " * _visible_length(finding.span.line, finding.severity)
    lines = _wrap(printable(finding.message, keep_whitespace=True), indent, indent)
    lines[0] = prefix + lines[0].lstrip()
    statement = printable(finding.statement)
    lines.append(f"{indent}statement: {_paint(statement, DIM, color)}")
    if finding.allowed:
        lines.append(f'{indent}allowed: "{printable(finding.allow_reason or "")}"')
    else:
        fix = printable(finding.safe_alternative, keep_whitespace=True)
        lines.extend(_wrap(f"fix: {fix}", indent, indent + " " * 5))
    return lines


def _wrap(body: str, initial_indent: str, subsequent_indent: str) -> list[str]:
    """Wrap on spaces only: identifiers and statements are never split mid-token."""
    return textwrap.wrap(
        body,
        width=WIDTH,
        initial_indent=initial_indent,
        subsequent_indent=subsequent_indent,
        break_long_words=False,
        break_on_hyphens=False,
    )


def _visible_length(line: int, severity: str) -> int:
    """Message column: line number, code, and padded severity, ignoring ANSI codes."""
    return len(f"{line:>3}  ") + len("MG000  ") + len(f"{severity:<7}  ")


def _paint(text: str, code: str, color: bool) -> str:
    return f"{code}{text}{RESET}" if color else text
