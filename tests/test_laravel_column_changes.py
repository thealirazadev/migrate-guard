"""Column adds, `->change()` and foreign keys inside a Laravel `Schema::table` closure.

These used to produce no operation at all, so the Laravel spelling of an MG001, MG003 or
MG006 change passed silently while the same change written as SQL was caught. Each case
here is checked against the SQL it compiles to, through the engine, so the two formats
keep reporting the same codes.
"""

from __future__ import annotations

import pytest

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import laravel, sql
from migrate_guard.ir import OpKind


def wrap(body: str, method: str = "up") -> str:
    before = "    public function up(): void\n    {\n    }\n" if method == "down" else ""
    return (
        "<?php\n"
        "return new class extends Migration\n"
        "{\n"
        f"{before}"
        f"    public function {method}(): void\n"
        "    {\n"
        "        Schema::table('users', function (Blueprint $table) {\n"  # line 6
        f"{body}"
        "        });\n"
        "    }\n"
        "};\n"
    )


def codes(text: str, dialect: str = "postgres", version: int = 16) -> list[str]:
    config = Config(dialect=dialect, postgres_version=version)
    return [f.code for f in check_file(laravel.extract("m.php", text, dialect), config)]


def sql_codes(text: str, dialect: str = "postgres", version: int = 16) -> list[str]:
    config = Config(dialect=dialect, postgres_version=version)
    return [f.code for f in check_file(sql.extract("m.sql", text, dialect), config)]


def test_column_add_carries_table_column_line_and_nullability() -> None:
    text = wrap(
        "            $table->string('nickname')->nullable();\n"
        "            $table->integer('score')\n"
        "                ->default(0);\n"
    )
    added = laravel.extract("m.php", text, "postgres").operations

    assert [(op.kind, op.table, op.column, op.span.line) for op in added] == [
        (OpKind.add_column, "users", "nickname", 7),
        (OpKind.add_column, "users", "score", 8),
    ]
    assert added[0].details == {
        "type": "string",
        "not_null": False,
        "has_default": False,
        "default_volatile": False,
    }
    assert added[1].details == {
        "type": "integer",
        "not_null": True,
        "has_default": True,
        "default_volatile": False,
    }


@pytest.mark.parametrize(
    ("chain", "sql_text", "expected"),
    [
        # Laravel columns are NOT NULL unless ->nullable() is chained.
        (
            "$table->string('email');",
            "ALTER TABLE users ADD COLUMN email varchar(255) NOT NULL;",
            ["MG003"],
        ),
        (
            "$table->string('email')->nullable(false);",
            "ALTER TABLE users ADD COLUMN email varchar(255) NOT NULL;",
            ["MG003"],
        ),
        ("$table->string('email')->nullable();", "ALTER TABLE users ADD COLUMN email text;", []),
        (
            "$table->boolean('active')->default(true);",
            "ALTER TABLE users ADD COLUMN active boolean NOT NULL DEFAULT true;",
            [],
        ),
        (
            "$table->uuid('token')->default(DB::raw('gen_random_uuid()'));",
            "ALTER TABLE users ADD COLUMN token uuid NOT NULL DEFAULT gen_random_uuid();",
            ["MG001"],
        ),
        (
            "$table->timestamp('seen_at')->useCurrent();",
            "ALTER TABLE users ADD COLUMN seen_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP;",
            ["MG001"],
        ),
        (
            "$table->string('email', 320)->change();",
            "ALTER TABLE users ALTER COLUMN email TYPE varchar(320);",
            ["MG001"],
        ),
        (
            "$table->foreign('team_id')->references('id')->on('teams');",
            "ALTER TABLE users ADD CONSTRAINT users_team_fk FOREIGN KEY (team_id) "
            "REFERENCES teams (id);",
            ["MG006"],
        ),
        (
            "$table->foreignId('team_id')->nullable()->constrained();",
            # Laravel compiles constrained() to a separate ADD CONSTRAINT statement.
            "ALTER TABLE users ADD COLUMN team_id bigint;\n"
            "ALTER TABLE users ADD CONSTRAINT users_team_id_foreign FOREIGN KEY (team_id) "
            "REFERENCES teams (id);",
            ["MG006"],
        ),
    ],
)
def test_same_codes_as_the_equivalent_sql(chain: str, sql_text: str, expected: list[str]) -> None:
    laravel_codes = codes(wrap(f"            {chain}\n"))

    assert laravel_codes == expected
    assert sorted(sql_codes(sql_text)) == expected


def test_constrained_foreign_id_is_a_not_null_add_and_a_foreign_key() -> None:
    text = wrap("            $table->foreignId('team_id')->constrained()->cascadeOnDelete();\n")
    ops = laravel.extract("m.php", text, "postgres").operations

    assert [(op.kind, op.column) for op in ops] == [
        (OpKind.add_column, "team_id"),
        (OpKind.add_foreign_key, "team_id"),
    ]
    assert ops[1].details == {"not_valid": False}
    assert sorted(codes(text)) == ["MG003", "MG006"]


def test_constant_default_rewrites_only_before_postgres_11() -> None:
    text = wrap("            $table->string('status')->default('active');\n")

    assert codes(text, version=10) == ["MG001"]
    assert codes(text, version=11) == []


def test_increments_column_rewrites_the_table() -> None:
    text = wrap("            $table->bigIncrements('legacy_id');\n")
    (op,) = laravel.extract("m.php", text, "postgres").operations

    assert (op.column, op.details["has_default"], op.details["default_volatile"]) == (
        "legacy_id",
        True,
        True,
    )
    assert codes(text) == ["MG001"]


def test_change_is_a_type_change_not_a_column_add() -> None:
    text = wrap("            $table->text('bio')->nullable()->change();\n")
    (op,) = laravel.extract("m.php", text, "mysql").operations

    assert (op.kind, op.table, op.column, op.span.line) == (
        OpKind.alter_column_type,
        "users",
        "bio",
        7,
    )
    assert op.details == {"new_type": "text", "old_type": None}
    assert codes(text, dialect="mysql") == ["MG001"]


def test_helpers_add_nullable_columns_and_stay_quiet() -> None:
    text = wrap(
        "            $table->timestamps();\n"
        "            $table->softDeletes('archived_at');\n"
        "            $table->rememberToken();\n"
    )
    ops = laravel.extract("m.php", text, "postgres").operations

    assert [(op.kind, op.column, op.details["not_null"]) for op in ops] == [
        (OpKind.add_column, "created_at", False),
        (OpKind.add_column, "updated_at", False),
        (OpKind.add_column, "archived_at", False),
        (OpKind.add_column, "remember_token", False),
    ]
    assert codes(text) == []


def test_morphs_adds_two_not_null_columns_and_an_index() -> None:
    text = wrap("            $table->morphs('taggable');\n")
    ops = laravel.extract("m.php", text, "postgres").operations

    assert [(op.kind, op.column) for op in ops] == [
        (OpKind.add_column, "taggable_type"),
        (OpKind.add_column, "taggable_id"),
        (OpKind.create_index, None),
    ]
    assert sorted(codes(text)) == ["MG002", "MG003", "MG003"]
    assert codes(wrap("            $table->nullableMorphs('taggable');\n")) == ["MG002"]


def test_chained_index_is_reported_once_beside_the_column_add() -> None:
    text = wrap("            $table->string('email')->nullable()->unique();\n")
    ops = laravel.extract("m.php", text, "postgres").operations

    assert sorted(op.kind for op in ops) == [OpKind.add_column, OpKind.create_index]


def test_calls_that_are_not_blueprint_columns_add_nothing() -> None:
    text = wrap(
        "            $table->dropColumn('legacy');\n"
        "            $table->renameColumn('a', 'b');\n"
        "            $table->dropForeign(['team_id']);\n"
        "            $this->helper('x');\n"
        "            // $table->string('commented_out');\n"
        "            $note = '$table->string(\"in_a_string\");';\n"
    )
    ops = laravel.extract("m.php", text, "postgres").operations

    assert sorted(op.kind for op in ops) == [OpKind.drop_column, OpKind.rename_column]


def test_create_and_down_closures_are_not_column_changes() -> None:
    create = (
        "<?php\n"
        "Schema::create('teams', function (Blueprint $table) {\n"
        "    $table->id();\n"
        "    $table->string('name');\n"
        "    $table->foreignId('owner_id')->constrained('users');\n"
        "});\n"
    )
    assert codes(create) == []
    assert codes(wrap("            $table->string('email');\n", method="down")) == []


def test_new_table_exemption_covers_columns_added_after_create() -> None:
    text = (
        "<?php\n"
        "Schema::create('teams', function (Blueprint $table) {\n"
        "    $table->id();\n"
        "});\n"
        "Schema::table('teams', function (Blueprint $table) {\n"
        "    $table->string('slug');\n"
        "    $table->foreign('owner_id')->references('id')->on('users');\n"
        "});\n"
    )
    assert codes(text) == []


def test_nullable_false_change_is_set_not_null_on_postgres() -> None:
    text = wrap("            $table->string('email')->nullable(false)->change();\n")
    (op,) = laravel.extract("m.php", text, "postgres").operations

    assert (op.kind, op.column) == (OpKind.set_not_null, "email")
    assert codes(text) == ["MG001"]
    (mysql_op,) = laravel.extract("m.php", text, "mysql").operations
    assert mysql_op.kind is OpKind.alter_column_type


def test_enum_change_is_an_enum_redefinition_on_mysql() -> None:
    text = wrap("            $table->enum('status', ['open', 'closed'])->change();\n")
    (op,) = laravel.extract("m.php", text, "mysql").operations

    assert (op.kind, op.column) == (OpKind.redefine_enum, "status")
    assert codes(text, dialect="mysql") == ["MG008"]
    assert sql_codes(
        "ALTER TABLE users MODIFY status ENUM('open', 'closed') NOT NULL;", dialect="mysql"
    ) == ["MG008"]
