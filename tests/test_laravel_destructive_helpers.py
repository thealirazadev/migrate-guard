"""Laravel calls that destroy data without the words dropColumn or Schema::drop.

The Blueprint drop helpers remove columns they name themselves, and the query builder's
`truncate()` empties a table. Each used to pass silently while its SQL form gated under
MG004.
"""

from __future__ import annotations

import pytest

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import laravel
from migrate_guard.ir import OpKind


def wrap(body: str) -> str:
    return (
        "<?php\n"
        "return new class extends Migration\n"
        "{\n"
        "    public function up(): void\n"
        "    {\n"
        f"{body}"
        "    }\n"
        "};\n"
    )


def in_table(line: str) -> str:
    return wrap(
        "        Schema::table('users', function (Blueprint $table) {\n"
        f"            {line}\n"
        "        });\n"
    )


@pytest.mark.parametrize(
    ("call", "columns"),
    [
        ("$table->dropTimestamps();", ["created_at", "updated_at"]),
        ("$table->dropTimestampsTz();", ["created_at", "updated_at"]),
        ("$table->dropSoftDeletes();", ["deleted_at"]),
        ("$table->dropSoftDeletesTz('archived_at');", ["archived_at"]),
        ("$table->dropRememberToken();", ["remember_token"]),
        ("$table->dropMorphs('owner');", ["owner_type", "owner_id"]),
        ("$table->dropConstrainedForeignId('org_id');", ["org_id"]),
        ("$table->dropConstrainedForeignIdFor(Org::class);", [None]),
    ],
)
def test_drop_helpers_drop_their_columns(call: str, columns: list[str | None]) -> None:
    operations = laravel.extract("m.php", in_table(call), "postgres").operations

    assert [(op.kind, op.table, op.column, op.span.line) for op in operations] == [
        (OpKind.drop_column, "users", column, 7) for column in columns
    ]


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
def test_drop_helpers_gate_under_mg004(dialect: str) -> None:
    result = laravel.extract("m.php", in_table("$table->dropSoftDeletes();"), dialect)

    assert [f.code for f in check_file(result, Config(dialect=dialect))] == ["MG004"]


@pytest.mark.parametrize(
    "call",
    [
        "DB::table('sessions')->truncate();",
        "DB::table('sessions')\n            ->truncate();",
        "DB::connection('pgsql')->table('sessions')->truncate();",
    ],
)
def test_query_builder_truncate_is_mg004(call: str) -> None:
    result = laravel.extract("m.php", wrap(f"        {call}\n"), "postgres")

    assert [(op.kind, op.table, op.details) for op in result.operations] == [
        (OpKind.other_ddl, "sessions", {"statement_type": "TRUNCATE"})
    ]
    assert [f.code for f in check_file(result, Config(dialect="postgres"))] == ["MG004"]


def test_other_query_builder_calls_are_not_truncates() -> None:
    text = wrap("        DB::table('sessions')->where('expired', true)->delete();\n")

    assert laravel.extract("m.php", text, "postgres").operations == ()
