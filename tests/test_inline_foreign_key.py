"""ADD COLUMN ... REFERENCES adds a foreign key inline, which MG006 must see."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import Result

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import sql
from migrate_guard.ir import OpKind


def kinds(statement: str, dialect: str = "postgres") -> list[tuple[OpKind, str | None]]:
    result = sql.extract("db/0001.sql", statement + ";", dialect)
    assert result.diagnostics == ()
    return [(op.kind, op.column) for op in result.operations]


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE orders ADD COLUMN user_id bigint REFERENCES users (id)",
        "ALTER TABLE orders ADD COLUMN user_id bigint REFERENCES users",
        "ALTER TABLE orders ADD COLUMN user_id bigint NOT NULL DEFAULT 0 REFERENCES users (id)",
        "ALTER TABLE orders ADD COLUMN user_id bigint "
        "CONSTRAINT orders_user_fk REFERENCES users (id) ON DELETE CASCADE",
    ],
)
def test_inline_references_adds_a_foreign_key_after_the_column(statement: str) -> None:
    assert kinds(statement) == [
        (OpKind.add_column, "user_id"),
        (OpKind.add_foreign_key, "user_id"),
    ]


def test_the_inline_foreign_key_is_marked_inline_and_never_not_valid() -> None:
    result = sql.extract(
        "db/0001.sql",
        "ALTER TABLE orders ADD COLUMN user_id bigint REFERENCES users (id);",
        "postgres",
    )
    fk = result.operations[1]

    assert fk.table == "orders"
    assert fk.details == {"not_valid": False, "inline": True}


def test_a_plain_add_column_adds_no_foreign_key() -> None:
    assert kinds("ALTER TABLE orders ADD COLUMN note text") == [(OpKind.add_column, "note")]


def test_only_the_referencing_column_of_a_multi_column_alter_gets_a_foreign_key() -> None:
    statement = "ALTER TABLE orders ADD COLUMN a bigint REFERENCES users (id), ADD COLUMN b int"

    assert kinds(statement) == [
        (OpKind.add_column, "a"),
        (OpKind.add_foreign_key, "a"),
        (OpKind.add_column, "b"),
    ]


def test_mg006_fires_on_an_inline_reference_with_a_tailored_fix() -> None:
    result = sql.extract(
        "db/0001.sql",
        "ALTER TABLE orders ADD COLUMN user_id bigint REFERENCES users (id);",
        "postgres",
    )
    findings = check_file(result, Config(dialect="postgres"))

    assert [f.code for f in findings] == ["MG006"]
    assert "inline REFERENCES" in findings[0].message
    assert "orders.user_id" in findings[0].message
    assert "Add user_id without REFERENCES" in findings[0].safe_alternative
    assert "NOT VALID" in findings[0].safe_alternative


def test_an_inline_reference_on_a_table_created_in_the_same_file_is_exempt() -> None:
    text = (
        "CREATE TABLE orders (id bigserial PRIMARY KEY);\n"
        "ALTER TABLE orders ADD COLUMN user_id bigint REFERENCES users (id);\n"
    )
    result = sql.extract("db/0001.sql", text, "postgres")

    assert check_file(result, Config(dialect="postgres")) == []


def test_mysql_does_not_report_an_inline_reference() -> None:
    result = sql.extract(
        "db/0001.sql",
        "ALTER TABLE orders ADD COLUMN user_id bigint REFERENCES users (id);",
        "mysql",
    )

    assert [f.code for f in check_file(result, Config(dialect="mysql"))] == []


def test_the_cli_fails_a_migration_with_an_inline_reference(
    run_cli: Callable[..., Result], tmp_path: Path
) -> None:
    migration = tmp_path / "0053_orders_user_id.sql"
    migration.write_text(
        "-- link orders to users\n"
        "ALTER TABLE orders ADD COLUMN user_id bigint REFERENCES users (id);\n",
        encoding="utf-8",
    )

    result = run_cli("check", str(migration), "--dialect", "postgres")

    assert result.exit_code == 1
    assert "MG006" in result.stdout
    assert "inline REFERENCES" in result.stdout
