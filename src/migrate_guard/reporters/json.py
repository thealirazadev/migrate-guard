"""Machine-readable report: one JSON document, schema fixed in docs/api-contracts.md.

Key order is part of the contract (runs are diffed in CI), so the document is built
from dicts in schema order and never sorted or filtered.
"""

from __future__ import annotations

import json
from typing import Any

from .. import __version__
from ..ir import Finding
from . import Report

SCHEMA_VERSION = 1


def render(report: Report) -> str:
    """The whole document, pretty-printed, ending with a newline."""
    config = report.config
    counts = report.counts
    document: dict[str, Any] = {
        "migrate_guard_version": __version__,
        "schema_version": SCHEMA_VERSION,
        "dialect": config.dialect,
        "postgres_version": config.postgres_version if config.dialect == "postgres" else None,
        "fail_on": config.fail_on,
        "files_checked": report.files_checked,
        "statements_checked": report.statements_checked,
        "findings": [_finding(finding) for finding in report.findings],
        "summary": {
            "error": counts["error"],
            "warning": counts["warning"],
            "allowed": counts["allowed"],
            "gating": counts["gating"],
        },
        "verdict": "fail" if report.failed else "pass",
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def _finding(finding: Finding) -> dict[str, Any]:
    return {
        "code": finding.code,
        "severity": finding.severity,
        "file": finding.span.file,
        "line": finding.span.line,
        "table": finding.table,
        "message": finding.message,
        "safe_alternative": finding.safe_alternative,
        "statement": finding.statement,
        "allowed": finding.allowed,
        "allow_reason": finding.allow_reason if finding.allowed else None,
    }
