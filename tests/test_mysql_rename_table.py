"""MySQL `RENAME TABLE a TO b`, a table rename that sqlglot keeps as a raw command.

It used to pass silently while `ALTER TABLE a RENAME TO b` was reported under MG005.
"""

from __future__ import annotations

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import sql
from migrate_guard.ir import OpKind

MYSQL = Config(dialect="mysql")


def extract(text: str) -> sql.ExtractionResult:
    return sql.extract("db/x.sql", text, "mysql")


def test_rename_table_is_reported_under_mg005() -> None:
    result = extract("RENAME TABLE users TO people;\n")

    assert [(op.kind, op.table, op.details) for op in result.operations] == [
        (OpKind.rename_table, "users", {"new_name": "people"})
    ]
    assert [f.code for f in check_file(result, MYSQL)] == ["MG005"]


def test_every_renamed_table_gets_its_own_finding() -> None:
    result = extract("RENAME TABLE app.a TO app.b, `c` TO `d`;\n")

    assert [(op.table, op.schema, op.details["new_name"]) for op in result.operations] == [
        ("a", "app", "b"),
        ("c", None, "d"),
    ]
    assert [f.code for f in check_file(result, MYSQL)] == ["MG005", "MG005"]


def test_renaming_a_table_created_in_the_same_file_is_exempt() -> None:
    result = extract("CREATE TABLE tmp (id int);\nRENAME TABLE tmp TO t2;\n")

    assert check_file(result, MYSQL) == []
