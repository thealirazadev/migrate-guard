"""`ALTER TABLE t DROP name`, which drops a column without the COLUMN keyword.

Both dialects accept it, but sqlglot keeps the action as a raw command, so it used to
pass the gate silently, and so did any action listed after it.
"""

from __future__ import annotations

import pytest

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import sql
from migrate_guard.ir import OpKind


def ops(statement: str, dialect: str) -> sql.ExtractionResult:
    return sql.extract("db/x.sql", f"{statement};\n", dialect)


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
@pytest.mark.parametrize(
    ("statement", "columns"),
    [
        ("ALTER TABLE users DROP legacy_flag", ["legacy_flag"]),
        ('ALTER TABLE "users" DROP "Legacy"', ["Legacy"]),
        ("ALTER TABLE users DROP IF EXISTS legacy_flag CASCADE", ["legacy_flag"]),
        ("ALTER TABLE users DROP a, DROP b", ["a", "b"]),
    ],
)
def test_a_bare_drop_is_a_column_drop(dialect: str, statement: str, columns: list[str]) -> None:
    result = ops(statement, dialect)

    assert [(op.kind, op.table, op.column) for op in result.operations] == [
        (OpKind.drop_column, "users", column) for column in columns
    ]
    assert [f.code for f in check_file(result, Config(dialect=dialect))] == ["MG004"] * len(columns)


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
def test_actions_after_a_bare_drop_are_checked(dialect: str) -> None:
    result = ops("ALTER TABLE users DROP legacy_flag, ADD c int NOT NULL", dialect)

    assert [(op.kind, op.column) for op in result.operations] == [
        (OpKind.drop_column, "legacy_flag"),
        (OpKind.add_column, "c"),
    ]


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
@pytest.mark.parametrize("action", ["DROP PRIMARY KEY", "DROP KEY ix_email"])
def test_dropping_a_key_is_not_a_column_drop(dialect: str, action: str) -> None:
    result = ops(f"ALTER TABLE users {action}", dialect)

    assert OpKind.drop_column not in [op.kind for op in result.operations]
