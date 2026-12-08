"""GitHub Actions workflow commands: one annotation per finding, then the plain summary.

Everything interpolated into a command is escaped. Messages carry identifiers taken
from the scanned migrations, and a file path or a quoted table name containing a
newline or `::` must never be able to start a workflow command of its own
(`::add-mask::`, `::stop-commands::` and the like).
"""

from __future__ import annotations

from ..ir import Finding
from . import Report, summary_lines

COMMAND_BY_SEVERITY = {"error": "error", "warning": "warning"}


def render(report: Report) -> str:
    """Annotations followed by the summary block, ending with a newline."""
    lines = [_annotation(finding) for finding in report.findings]
    if not report.files_checked:
        lines.append("no migration files to check")
    lines.extend(summary_lines(report, "FAIL" if report.failed else "PASS"))
    return "\n".join(lines) + "\n"


def _annotation(finding: Finding) -> str:
    if finding.allowed:
        command = "notice"
        title = f"{finding.code} (allowed)"
        message = f"{finding.message} Allowed: {finding.allow_reason}"
    else:
        command = COMMAND_BY_SEVERITY.get(finding.severity, "warning")
        title = finding.code
        message = f"{finding.message} Safe alternative: {finding.safe_alternative}"
    properties = ",".join(
        f"{key}={_property(value)}"
        for key, value in (
            ("file", finding.span.file),
            ("line", str(finding.span.line)),
            ("title", title),
        )
    )
    return f"::{command} {properties}::{_data(message)}"


def _data(value: str) -> str:
    """Escape a command's message; workflow commands are single-line."""
    flat = " ".join(value.split())
    return flat.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _property(value: str) -> str:
    """Escape a property value, where `:` and `,` are delimiters too."""
    return (
        value.replace("%", "%25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
        .replace(":", "%3A")
        .replace(",", "%2C")
    )
