"""Django RunSQL is checked at its real file lines."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from migrate_guard.cli import cli
from migrate_guard.extractors import django
from migrate_guard.ir import OpKind

HEADER = "from django.db import migrations, models\n\n\nclass Migration(migrations.Migration):\n"


def migration(operations: str) -> str:
    return HEADER + "    operations = [\n" + operations + "    ]\n"


def test_runsql_statements_are_numbered_from_the_literal() -> None:
    text = migration(
        "        migrations.RunSQL(\n"  # line 6
        '            """\n'  # line 7
        "            SELECT 1;\n"  # line 8
        "            CREATE INDEX users_email_idx ON users (email);\n"  # line 9
        '            """\n'
        "        ),\n"
    )
    (op,) = django.extract("app/migrations/0002.py", text, "postgres").operations
    assert (op.kind, op.table, op.span.line) == (OpKind.create_index, "users", 9)


def test_runsql_keyword_and_statement_lists_are_extracted() -> None:
    text = migration(
        "        migrations.RunSQL(\n"
        "            sql=[\n"
        '                "DROP TABLE audit_legacy;",\n'  # line 8
        '                "ALTER TABLE users DROP COLUMN legacy;",\n'  # line 9
        "            ],\n"
        '            reverse_sql="SELECT 1;",\n'
        "        ),\n"
    )
    result = django.extract("app/migrations/0003.py", text, "postgres")
    assert result.diagnostics == ()
    assert [(op.kind, op.span.line) for op in result.operations] == [
        (OpKind.drop_table, 8),
        (OpKind.drop_column, 9),
    ]


def test_runsql_with_params_or_variables_is_mg000() -> None:
    text = migration(
        '        migrations.RunSQL([("UPDATE users SET flag = %s", [True])]),\n'
        "        migrations.RunSQL(FORWARD_SQL),\n"
    )
    result = django.extract("app/migrations/0004.py", text, "postgres")
    assert not result.operations
    assert [(d.code, d.span.line) for d in result.diagnostics] == [("MG000", 6), ("MG000", 7)]


def test_inline_allow_above_runsql_applies(tmp_path: Path) -> None:
    folder = tmp_path / "app" / "migrations"
    folder.mkdir(parents=True)
    (folder / "0005_drop_audit.py").write_text(
        migration(
            "        migrations.RunSQL(\n"
            '            # migrate-guard: allow MG004 reason="audit_legacy retired, OPS-1123"\n'
            '            "DROP TABLE audit_legacy;"\n'
            "        ),\n"
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(cli, ["check", "--dialect", "postgres", str(folder)])

    assert result.exit_code == 0, result.output
    assert "  8  MG004" in result.output
    assert "matches no finding" not in result.output
