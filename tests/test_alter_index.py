"""Postgres `ALTER INDEX`, which sqlglot parses with the same node as ALTER TABLE.

Its RENAME TO used to be read as a table rename, so renaming an index failed the
gate under MG005 with expand-contract advice that makes no sense for an index.
"""

from __future__ import annotations

import pytest

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import sql
from migrate_guard.ir import OpKind

POSTGRES = Config(dialect="postgres", postgres_version=16)


def extract(text: str) -> sql.ExtractionResult:
    return sql.extract("db/x.sql", text, "postgres")


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER INDEX idx_orders_a RENAME TO idx_orders_b",
        "ALTER INDEX IF EXISTS public.idx_orders_a RENAME TO idx_orders_b",
        "ALTER INDEX idx_orders_a SET TABLESPACE fast",
        "ALTER INDEX idx_orders_a SET (fillfactor = 50)",
    ],
)
def test_alter_index_is_not_a_table_operation(statement: str) -> None:
    result = extract(statement + ";\n")

    assert [(op.kind, op.table) for op in result.operations] == [(OpKind.other_ddl, None)]
    assert check_file(result, POSTGRES) == []


def test_table_and_view_renames_are_still_reported() -> None:
    result = extract("ALTER TABLE orders RENAME TO orders_v2;\nALTER VIEW v RENAME TO w;\n")

    assert [f.code for f in check_file(result, POSTGRES)] == ["MG005", "MG005"]
