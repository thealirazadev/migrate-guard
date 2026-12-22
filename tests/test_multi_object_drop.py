"""DROP TABLE / DROP TYPE naming several objects in one statement.

sqlglot rejects the comma list, which used to leave the statement as a non-gating MG000
warning: a migration dropping two tables passed CI. Each named object now becomes its
own operation, so every table gets its own MG004 and the new-table exemption applies
table by table.
"""

from __future__ import annotations

import pytest

from migrate_guard.allows import apply, parse_inline
from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import sql
from migrate_guard.ir import OpKind


def findings(text: str, dialect: str = "postgres") -> list:
    result = sql.extract("db/0001.sql", text, dialect)
    return check_file(result, Config(dialect=dialect))


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
@pytest.mark.parametrize(
    "statement",
    [
        "DROP TABLE audit_legacy, sessions_old;",
        "drop table if exists audit_legacy ,sessions_old cascade;",
        "DROP TABLE\n    audit_legacy,\n    sessions_old\nRESTRICT;",
    ],
)
def test_every_dropped_table_is_an_operation(dialect: str, statement: str) -> None:
    result = sql.extract("db/0001.sql", "SELECT 1;\n" + statement + "\n", dialect)

    assert result.diagnostics == ()
    assert [(op.kind, op.table, op.span.line) for op in result.operations] == [
        (OpKind.drop_table, "audit_legacy", 2),
        (OpKind.drop_table, "sessions_old", 2),
    ]
    assert result.statement_count == 2


def test_schema_and_quotes_are_stripped_from_names() -> None:
    text = 'DROP TABLE public.audit_legacy, "Sessions", `orders_v1`;\n'
    result = sql.extract("db/0001.sql", text, "postgres")

    assert [op.table for op in result.operations] == ["audit_legacy", "Sessions", "orders_v1"]


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
def test_each_table_gates_with_its_own_mg004(dialect: str) -> None:
    found = findings("DROP TABLE audit_legacy, sessions_old;\n", dialect)

    assert [(f.code, f.table, f.severity) for f in found] == [
        ("MG004", "audit_legacy", "error"),
        ("MG004", "sessions_old", "error"),
    ]


def test_table_created_in_the_same_file_stays_exempt() -> None:
    text = "CREATE TABLE scratch (id int);\nDROP TABLE scratch, audit_legacy;\n"

    assert [(f.code, f.table) for f in findings(text)] == [("MG004", "audit_legacy")]


def test_one_inline_allow_covers_the_whole_statement() -> None:
    text = (
        '-- migrate-guard: allow MG004 reason="both retired 2026-06, OPS-1123"\n'
        "DROP TABLE audit_legacy, sessions_old;\n"
    )
    config = Config(dialect="postgres")
    warnings: list[str] = []
    found = apply(
        check_file(sql.extract("db/0001.sql", text, "postgres"), config),
        "db/0001.sql",
        parse_inline("db/0001.sql", text, "sql"),
        config,
        warnings,
    )

    assert [(f.table, f.allowed) for f in found] == [
        ("audit_legacy", True),
        ("sessions_old", True),
    ]
    assert warnings == []


def test_multi_type_drop_is_mg008_per_type() -> None:
    found = findings("DROP TYPE IF EXISTS order_status, payment_state CASCADE;\n")

    assert [(f.code, f.table) for f in found] == [
        ("MG008", "order_status"),
        ("MG008", "payment_state"),
    ]


@pytest.mark.parametrize(
    "statement",
    [
        "DROP TABLE a, b WHERE nonsense;",
        "DROP TEMPORARY TABLE a, b;",
        "DROP INDEX a, b;",
        "DROP TABLE a, ;",
    ],
)
def test_anything_beyond_a_plain_name_list_stays_mg000(statement: str) -> None:
    result = sql.extract("db/0001.sql", statement + "\n", "postgres")

    assert result.operations == ()
    assert [d.code for d in result.diagnostics] == ["MG000"]


def test_single_table_drop_is_unchanged() -> None:
    result = sql.extract("db/0001.sql", "DROP TABLE IF EXISTS audit_legacy CASCADE;\n", "postgres")

    assert [(op.kind, op.table) for op in result.operations] == [
        (OpKind.drop_table, "audit_legacy")
    ]


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
def test_every_truncated_table_gets_mg004(dialect: str) -> None:
    found = findings("TRUNCATE TABLE sessions, carts;\n", dialect)

    assert [(f.code, f.table) for f in found] == [("MG004", "sessions"), ("MG004", "carts")]


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
@pytest.mark.parametrize("statement", ["DROP SCHEMA app CASCADE;", "DROP DATABASE app;"])
def test_dropping_a_schema_or_database_is_mg004(dialect: str, statement: str) -> None:
    assert [f.code for f in findings(statement + "\n", dialect)] == ["MG004"]


def test_truncating_a_table_created_in_the_same_file_is_exempt() -> None:
    text = "CREATE TABLE staging_rows (id int);\nTRUNCATE staging_rows;\n"

    assert findings(text) == []
