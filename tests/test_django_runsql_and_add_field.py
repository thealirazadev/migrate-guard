"""Django RunSQL is checked at its real file lines, and AddField follows Django's defaults."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from migrate_guard.cli import cli
from migrate_guard.config import Config
from migrate_guard.engine import check_file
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


def add_field(field: str, postgres_version: int = 16) -> list[str]:
    text = migration(
        f'        migrations.AddField(model_name="order", name="status", field={field}),\n'
    )
    result = django.extract("shop/migrations/0006.py", text, "postgres")
    findings = check_file(result, Config(dialect="postgres", postgres_version=postgres_version))
    return [finding.code for finding in findings]


def test_add_field_is_not_null_unless_null_true() -> None:
    assert add_field("models.CharField(max_length=10)") == ["MG003"]
    assert add_field("models.CharField(max_length=10, null=False)") == ["MG003"]
    assert add_field("models.CharField(max_length=10, null=True)") == []


def test_python_defaults_are_constants_in_the_database() -> None:
    assert add_field('models.CharField(max_length=10, default="new")') == []
    assert add_field('models.DecimalField(default=Decimal("0"))') == []
    assert add_field("models.DateTimeField(default=timezone.now)") == []


def test_db_default_from_a_volatile_database_function_rewrites() -> None:
    assert add_field("models.UUIDField(db_default=RandomUUID())") == ["MG001"]
    assert add_field("models.FloatField(db_default=Random())") == ["MG001"]
    assert add_field('models.CharField(max_length=10, db_default=Value("new"))') == []


def test_db_default_now_is_stable_like_default_now_in_sql() -> None:
    # Django emits DEFAULT STATEMENT_TIMESTAMP() for Now(), which the SQL extractor
    # already treats as stable; the two formats must agree on PostgreSQL 11+.
    assert add_field("models.DateTimeField(db_default=Now())") == []
    assert add_field("models.DateTimeField(db_default=models.functions.Now())") == []
    assert add_field("models.DateTimeField(db_default=TransactionNow())") == []
    assert add_field("models.DateTimeField(db_default=Now())", postgres_version=10) == ["MG001"]


def test_fields_without_a_plain_column_are_not_mg003() -> None:
    assert add_field('models.ManyToManyField("tags.Tag")') == []
    generated = 'models.GeneratedField(expression=F("a"), output_field=models.IntegerField())'
    assert add_field(generated) == []


def test_add_field_with_an_unreadable_field_is_not_guessed() -> None:
    ops = django.extract(
        "shop/migrations/0007.py",
        migration('        migrations.AddField("order", "status", STATUS_FIELD),\n'),
        "postgres",
    ).operations
    assert [(op.kind, op.details["not_null"]) for op in ops] == [(OpKind.add_column, False)]
