"""Laravel extraction keeps true file lines, reads string arguments, and checks raw SQL."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from migrate_guard.cli import cli
from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import laravel
from migrate_guard.ir import OpKind

POSTGRES = Config(dialect="postgres")


def wrap(body: str) -> str:
    return (
        "<?php\n\nreturn new class extends Migration\n{\n    public function up(): void\n    {\n"
        + (body + "    }\n};\n")
    )


def test_lines_stay_right_after_a_multi_line_string() -> None:
    text = wrap(
        "        $note = 'first\nsecond\nthird';\n"  # lines 7-9
        "        Schema::table('users', function (Blueprint $table) {\n"  # line 10
        "            $table->dropColumn('legacy');\n"  # line 11
        "        });\n"
    )
    (op,) = laravel.extract("m.php", text, "postgres").operations
    assert (op.kind, op.span.line, op.raw) == (
        OpKind.drop_column,
        11,
        "$table->dropColumn('legacy');",
    )


def test_db_statement_literal_is_checked_at_its_own_line() -> None:
    text = wrap(
        "        Schema::table('users', function (Blueprint $table) {\n"  # line 7
        "            $table->string('nickname')->nullable();\n"
        "        });\n"
        "        DB::statement('CREATE INDEX users_email_idx ON users (email)');\n"  # line 10
    )
    result = laravel.extract("m.php", text, "postgres")
    assert result.diagnostics == ()
    added, op = result.operations
    assert (added.kind, added.column, added.span.line) == (OpKind.add_column, "nickname", 8)
    assert (op.kind, op.table, op.span.line) == (OpKind.create_index, "users", 10)


def test_escaped_quotes_in_a_single_quoted_literal_are_decoded() -> None:
    text = wrap("        DB::statement('UPDATE users SET note = \\'n/a\\' WHERE note IS NULL');\n")
    (op,) = laravel.extract("m.php", text, "mysql").operations
    assert (op.kind, op.table) == (OpKind.dml, "users")


def test_nowdoc_sql_keeps_per_statement_lines() -> None:
    text = wrap(
        "        DB::unprepared(<<<'SQL'\n"  # line 7
        "            ALTER TABLE users ADD COLUMN email text;\n"  # line 8
        "\n"
        "            CREATE UNIQUE INDEX users_email_key ON users (email);\n"  # line 10
        "            SQL);\n"
    )
    result = laravel.extract("m.php", text, "postgres")
    assert result.diagnostics == ()
    assert [(op.kind, op.span.line) for op in result.operations] == [
        (OpKind.add_column, 8),
        (OpKind.create_index, 10),
    ]
    assert result.statement_count == 2


def test_heredoc_with_interpolation_is_mg000() -> None:
    text = wrap(
        "        DB::statement(<<<SQL\n            DROP TABLE {$name};\n            SQL);\n"
    )
    result = laravel.extract("m.php", text, "postgres")
    assert not result.operations
    assert [(d.code, d.span.line) for d in result.diagnostics] == [("MG000", 7)]


def test_interpolated_or_concatenated_sql_is_mg000() -> None:
    text = wrap(
        '        DB::statement("DROP TABLE $table");\n'
        "        DB::statement('DROP TABLE ' . $table);\n"
    )
    result = laravel.extract("m.php", text, "postgres")
    assert not result.operations
    assert [(d.code, d.span.line) for d in result.diagnostics] == [("MG000", 7), ("MG000", 8)]


def test_operations_carry_table_and_column_names() -> None:
    text = wrap(
        "        Schema::rename('accounts', 'customers');\n"
        "        Schema::connection('pgsql')->table('users', function (Blueprint $table) {\n"
        "            $table->dropColumn(['legacy', 'old_flag']);\n"
        "            $table->renameColumn('email', 'primary_email');\n"
        "            $table->index('created_at');\n"
        "        });\n"
        "        Schema::dropIfExists('audit_legacy');\n"
    )
    ops = laravel.extract("m.php", text, "postgres").operations
    assert [(op.kind, op.table, op.column, op.details.get("new_name")) for op in ops] == [
        (OpKind.rename_table, "accounts", None, "customers"),
        (OpKind.drop_column, "users", "legacy", None),
        (OpKind.drop_column, "users", "old_flag", None),
        (OpKind.rename_column, "users", "email", "primary_email"),
        (OpKind.create_index, "users", None, None),
        (OpKind.drop_table, "audit_legacy", None, None),
    ]


def test_an_index_on_a_table_created_in_the_same_file_is_exempt() -> None:
    text = wrap(
        "        Schema::create('widgets', function (Blueprint $table) {\n"
        "            $table->id();\n"
        "            $table->string('name');\n"
        "        });\n"
        "        Schema::table('widgets', function (Blueprint $table) {\n"
        "            $table->index('name');\n"
        "        });\n"
    )
    assert check_file(laravel.extract("m.php", text, "postgres"), POSTGRES) == []


def test_php_attributes_are_not_comments() -> None:
    text = (
        "<?php\n\nreturn new class extends Migration\n{\n"
        "    #[\\Override] public function up(): void { Schema::drop('sessions'); }\n"
        "};\n"
    )
    (op,) = laravel.extract("m.php", text, "postgres").operations
    assert (op.kind, op.table, op.span.line) == (OpKind.drop_table, "sessions", 5)


def test_inline_allow_above_db_statement_waives_its_finding(tmp_path: Path) -> None:
    migration = tmp_path / "2026_01_01_000000_drop_audit.php"
    migration.write_text(
        wrap(
            "        $intro = 'two\nlines';\n"
            '        // migrate-guard: allow MG004 reason="audit_legacy retired, OPS-1123"\n'
            "        DB::statement('DROP TABLE audit_legacy');\n"
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(cli, ["check", "--dialect", "postgres", str(migration)])

    assert result.exit_code == 0, result.output
    assert " 10  MG004" in result.output
    assert "matches no finding" not in result.output
