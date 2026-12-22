"""Reporters turn findings into output. They never inspect an Operation.

Every format renders the same `Report`, and the gate is computed once here, so the
JSON `verdict`, the text verdict line and the exit code can never disagree.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypedDict

from ..config import Config
from ..ir import Finding

FORMATS = ("text", "json", "github")


class Counts(TypedDict):
    total: int
    error: int
    warning: int
    allowed: int
    gating: int


@dataclass(frozen=True, slots=True)
class Report:
    """One run's result: sorted findings plus what was checked and under which config."""

    findings: tuple[Finding, ...]
    files_checked: int
    statements_checked: int
    config: Config

    @property
    def counts(self) -> Counts:
        return summarize(self.findings, self.config.fail_on)

    @property
    def failed(self) -> bool:
        return self.counts["gating"] > 0


def summarize(findings: Sequence[Finding], fail_on: str) -> Counts:
    """Counts for the summary block. Allowed findings never gate and never count as severity."""
    active = [finding for finding in findings if not finding.allowed]
    gating_severities = ("error", "warning") if fail_on == "warning" else ("error",)
    return {
        "total": len(findings),
        "error": sum(1 for finding in active if finding.severity == "error"),
        "warning": sum(1 for finding in active if finding.severity == "warning"),
        "allowed": sum(1 for finding in findings if finding.allowed),
        "gating": sum(1 for finding in active if finding.severity in gating_severities),
    }


def summary_lines(report: Report, verdict: str) -> list[str]:
    """The closing block shared by the text and GitHub formats: counts, then the verdict."""
    lines: list[str] = []
    if report.files_checked:
        lines.append(
            f"checked {plural(report.files_checked, 'file')}, "
            f"{plural(report.statements_checked, 'statement')}"
        )
    counts = report.counts
    if counts["total"]:
        lines.append(
            f"{plural(counts['total'], 'finding')}: "
            f"{plural(counts['error'], 'error')} ({counts['gating']} gating), "
            f"{plural(counts['warning'], 'warning')}, "
            f"{counts['allowed']} allowed"
        )
    lines.append(f"verdict: {verdict} (fail_on = {report.config.fail_on})")
    return lines


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


# C0 controls, DEL and C1 controls. A path, an identifier or a statement from the scanned
# files can carry them: a file named with a newline would put a line of its own into the
# report, which GitHub Actions reads as a workflow command when it starts with `::`, and an
# escape sequence would act on the terminal.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# What textwrap folds into spaces, so prose that wraps may keep it.
_WRAPPED_WHITESPACE = frozenset("\t\n\r\x0b\x0c")
_NAMED_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def printable(text: str, *, keep_whitespace: bool = False) -> str:
    """`text` with every control character shown as an escape such as `\\n` or `\\x1b`.

    `keep_whitespace` leaves tabs and line breaks for a caller that wraps the text, which
    turns them into spaces.
    """

    def escape(match: re.Match[str]) -> str:
        char = match.group()
        if keep_whitespace and char in _WRAPPED_WHITESPACE:
            return char
        return _NAMED_ESCAPES.get(char, f"\\x{ord(char):02x}")

    return _CONTROL.sub(escape, text)
