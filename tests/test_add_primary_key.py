"""ADD PRIMARY KEY on an existing table (Postgres).

ADD PRIMARY KEY builds its unique index under ACCESS EXCLUSIVE, the same outage as a
self-building UNIQUE constraint, so it is MG007 unless it attaches an index built
beforehand with USING INDEX.
"""

from __future__ import annotations

import pytest

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import laravel, sql

PG = Config(dialect="postgres", postgres_version=16)


def sql_findings(statements: str) -> list[tuple[str, str]]:
    result = sql.extract("db/x.sql", statements, "postgres")
    return [(f.code, f.message) for f in check_file(result, PG)]


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE orders ADD PRIMARY KEY (id);",
        "ALTER TABLE orders ADD CONSTRAINT orders_pkey PRIMARY KEY (id);",
        "ALTER TABLE orders ADD COLUMN note text, ADD PRIMARY KEY (id);",
    ],
)
def test_add_primary_key_builds_its_index_under_the_lock(statement: str) -> None:
    findings = check_file(sql.extract("db/x.sql", statement, "postgres"), PG)

    assert [f.code for f in findings] == ["MG007"]
    (finding,) = findings
    assert "PRIMARY KEY" in finding.message
    assert "UNIQUE constraint" not in finding.message
    assert "CREATE UNIQUE INDEX CONCURRENTLY" in finding.safe_alternative
    assert "PRIMARY KEY USING INDEX" in finding.safe_alternative


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE orders ADD CONSTRAINT orders_pkey PRIMARY KEY USING INDEX orders_id_idx;",
        "ALTER TABLE orders ADD PRIMARY KEY USING INDEX orders_id_idx;",
        "ALTER TABLE orders ADD UNIQUE USING INDEX orders_code_idx;",
        "ALTER TABLE orders ADD CONSTRAINT orders_code_key UNIQUE USING INDEX orders_code_idx "
        "DEFERRABLE INITIALLY DEFERRED;",
    ],
)
def test_attaching_a_prebuilt_index_is_clean(statement: str) -> None:
    result = sql.extract("db/x.sql", statement, "postgres")

    assert result.diagnostics == ()
    assert check_file(result, PG) == []


def test_unique_constraint_wording_is_unchanged() -> None:
    findings = sql_findings("ALTER TABLE users ADD CONSTRAINT users_email_key UNIQUE (email);")

    assert [code for code, _ in findings] == ["MG007"]
    assert "UNIQUE constraint" in findings[0][1]


def test_primary_key_on_a_table_created_in_the_same_file_is_exempt() -> None:
    assert (
        sql_findings(
            "CREATE TABLE orders (id bigint);\n" "ALTER TABLE orders ADD PRIMARY KEY (id);\n"
        )
        == []
    )


LARAVEL = """<?php

return new class extends Migration
{
    public function up(): void
    {
        Schema::table('orders', function (Blueprint $table) {
            $table->primary('id');
        });
    }
};
"""


def test_laravel_primary_on_an_existing_table_is_mg007() -> None:
    result = laravel.extract("database/migrations/m.php", LARAVEL, "postgres")

    findings = check_file(result, PG)
    assert [f.code for f in findings] == ["MG007"]
    assert "PRIMARY KEY" in findings[0].message
