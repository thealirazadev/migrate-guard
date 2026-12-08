"""The new-table exemption compares schema-qualified names.

Creating archive.orders says nothing about public.orders, so an ALTER on the other
table must still be checked. An unqualified name is the default schema: public on
Postgres. MySQL has no fixed default (it is whatever database the connection uses), so
there an unqualified name is matched only by another unqualified name.
"""

from __future__ import annotations

import pytest

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import laravel, sql

PG = Config(dialect="postgres", postgres_version=16)
MYSQL = Config(dialect="mysql")


def codes(statements: str, config: Config = PG) -> list[str]:
    result = sql.extract("db/x.sql", statements, config.dialect)
    return [f.code for f in check_file(result, config)]


@pytest.mark.parametrize(
    ("create", "alter", "expected"),
    [
        ("archive.orders", "public.orders", ["MG004"]),
        ("archive.orders", "orders", ["MG004"]),
        ("orders", "archive.orders", ["MG004"]),
        ("archive.orders", "archive.orders", []),
        ("orders", "orders", []),
        ("orders", "public.orders", []),
        ("public.orders", "orders", []),
        ('"Archive".orders', "archive.orders", []),
    ],
)
def test_postgres_exemption_respects_the_schema(
    create: str, alter: str, expected: list[str]
) -> None:
    statements = (
        f"CREATE TABLE {create} (id bigint, legacy int);\nALTER TABLE {alter} DROP COLUMN legacy;\n"
    )

    assert codes(statements) == expected


def test_schema_applies_to_every_kind_of_statement() -> None:
    statements = (
        "CREATE TABLE archive.orders (id bigint, email text);\n"
        "CREATE INDEX orders_email_idx ON orders (email);\n"
        "ALTER TABLE orders ADD CONSTRAINT orders_email_key UNIQUE (email);\n"
        "ALTER TABLE orders VALIDATE CONSTRAINT orders_email_key;\n"
        "DROP TABLE orders;\n"
    )

    assert codes(statements) == ["MG002", "MG007", "MG004"]


def test_multi_table_drop_keeps_each_schema() -> None:
    statements = (
        "CREATE TABLE archive.orders (id bigint);\nDROP TABLE archive.orders, public.orders;\n"
    )

    result = sql.extract("db/x.sql", statements, "postgres")
    findings = check_file(result, PG)
    assert [(f.code, f.span.line) for f in findings] == [("MG004", 2)]


@pytest.mark.parametrize(
    ("create", "alter", "expected"),
    [
        ("shop.orders", "shop.orders", []),
        ("orders", "orders", []),
        ("shop.orders", "orders", ["MG004"]),
        ("orders", "shop.orders", ["MG004"]),
    ],
)
def test_mysql_unqualified_matches_only_unqualified(
    create: str, alter: str, expected: list[str]
) -> None:
    statements = (
        f"CREATE TABLE {create} (id bigint, legacy int);\nALTER TABLE {alter} DROP COLUMN legacy;\n"
    )

    assert codes(statements, MYSQL) == expected


LARAVEL = """<?php

return new class extends Migration
{{
    public function up(): void
    {{
        Schema::create('{create}', function (Blueprint $table) {{
            $table->id();
        }});
        Schema::table('{alter}', function (Blueprint $table) {{
            $table->dropColumn('legacy');
        }});
    }}
}};
"""


@pytest.mark.parametrize(
    ("create", "alter", "expected"),
    [
        ("archive.orders", "orders", ["MG004"]),
        ("public.orders", "orders", []),
        ("orders", "orders", []),
    ],
)
def test_laravel_schema_qualified_tables(create: str, alter: str, expected: list[str]) -> None:
    text = LARAVEL.format(create=create, alter=alter)
    result = laravel.extract("database/migrations/m.php", text, "postgres")

    assert [f.code for f in check_file(result, PG)] == expected
