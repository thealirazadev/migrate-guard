"""Running the registered rules over one file's operations.

The new-table exemption lives here rather than in each rule: a table created in
the same file has no rows and no traffic, so no operation on it can lock or
rewrite anything that matters. Centralizing it removes the largest class of
false positives in one place. It covers only operations after the CREATE: one
before it (`DROP TABLE orders; CREATE TABLE orders ...`) still hits the live table.

Tables are matched by schema and name, so creating archive.orders does not exempt
public.orders. An unqualified name is in the default schema: `public` on Postgres.
MySQL has no fixed default (it is the connection's current database), so there an
unqualified name matches only another unqualified name.
"""

from __future__ import annotations

from collections.abc import Sequence

from .config import Config
from .extractors import ExtractionResult
from .ir import Finding, Operation, OpKind
from .rules import rules_for

# The schema an unqualified table name lives in, per dialect. MySQL has none to assume.
DEFAULT_SCHEMA: dict[str, str] = {"postgres": "public"}


def check_file(result: ExtractionResult, config: Config) -> list[Finding]:
    """Findings for one file: its diagnostics plus every applicable rule's verdict."""
    operations = result.operations
    default_schema = DEFAULT_SCHEMA.get(config.dialect)
    # Filled in file order: only statements after a table's CREATE are exempt. A DROP or
    # RENAME before it still acts on the live table the CREATE then replaces.
    new_tables: set[tuple[str | None, str]] = set()
    findings = list(result.diagnostics)
    rules = rules_for(config.dialect)

    for index, op in enumerate(operations):
        if op.kind is OpKind.create_table and op.table is not None:
            new_tables.add(_table_key(op, default_schema))
        if op.table is not None and _table_key(op, default_schema) in new_tables:
            continue
        for rule in rules:
            finding = rule.check(op, operations, index, config)
            if finding is not None:
                findings.append(finding)

    return sort_findings(findings)


def sort_findings(findings: Sequence[Finding]) -> list[Finding]:
    """Deterministic report order: file, then line, then rule code."""
    return sorted(findings, key=lambda f: (f.span.file, f.span.line, f.code))


def _table_key(op: Operation, default_schema: str | None) -> tuple[str | None, str]:
    """(schema, table), case-folded, with an unqualified name in the default schema."""
    name = op.table or ""
    schema = op.schema
    if schema is not None and name.casefold().startswith(schema.casefold() + "."):
        name = name[len(schema) + 1 :]  # Laravel keeps `schema.table` as the table name
    schema = schema if schema is not None else default_schema
    return (schema.casefold() if schema is not None else None, name.casefold())
