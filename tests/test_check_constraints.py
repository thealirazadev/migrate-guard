"""CHECK constraints added to an existing table (Postgres).

ADD CONSTRAINT ... CHECK without NOT VALID takes ACCESS EXCLUSIVE and scans every row,
the same lock and scan as SET NOT NULL, so it is MG001. Django's AddConstraint with a
CheckConstraint compiles to exactly that statement.
"""

from __future__ import annotations

import pytest

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import django, sql

PG = Config(dialect="postgres", postgres_version=16)


def sql_findings(statements: str) -> list[tuple[str, str]]:
    result = sql.extract("db/x.sql", statements, "postgres")
    return [(f.code, f.message) for f in check_file(result, PG)]


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE orders ADD CONSTRAINT orders_total_positive CHECK (total > 0);",
        "ALTER TABLE orders ADD CHECK (total > 0);",
        "ALTER TABLE orders ADD COLUMN note text, ADD CONSTRAINT c CHECK (total > 0);",
    ],
)
def test_check_without_not_valid_scans_under_access_exclusive(statement: str) -> None:
    findings = check_file(sql.extract("db/x.sql", statement, "postgres"), PG)

    assert [f.code for f in findings] == ["MG001"]
    (finding,) = findings
    assert "CHECK" in finding.message
    assert "ACCESS EXCLUSIVE" in finding.message
    assert "UNIQUE" not in finding.message
    assert "NOT VALID" in finding.safe_alternative
    assert "VALIDATE CONSTRAINT" in finding.safe_alternative


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE orders ADD CONSTRAINT orders_total_positive CHECK (total > 0) NOT VALID;",
        "ALTER TABLE orders ADD CHECK (total > 0) NOT VALID;",
    ],
)
def test_check_with_not_valid_is_clean(statement: str) -> None:
    result = sql.extract("db/x.sql", statement, "postgres")

    assert result.diagnostics == ()
    assert check_file(result, PG) == []


def test_check_on_mysql_is_not_reported_as_a_postgres_lock() -> None:
    result = sql.extract(
        "db/x.sql", "ALTER TABLE orders ADD CONSTRAINT c CHECK (total > 0);", "mysql"
    )

    assert check_file(result, Config(dialect="mysql")) == []


def test_a_validated_not_null_check_still_lets_set_not_null_skip_its_scan() -> None:
    findings = sql_findings(
        "ALTER TABLE users ADD CONSTRAINT users_email_nn CHECK (email IS NOT NULL);\n"
        "ALTER TABLE users ALTER COLUMN email SET NOT NULL;\n"
    )

    assert [code for code, _ in findings] == ["MG001"]
    assert "CHECK" in findings[0][1]


def test_check_on_a_table_created_in_the_same_file_is_exempt() -> None:
    assert (
        sql_findings(
            "CREATE TABLE orders (id bigint, total int);\n"
            "ALTER TABLE orders ADD CONSTRAINT c CHECK (total > 0);\n"
        )
        == []
    )


DJANGO = """from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("shop", "0001_initial")]

    operations = [
        migrations.AddConstraint(
            model_name="order",
            constraint={constraint},
        ),
    ]
"""


def django_findings(constraint: str) -> list[tuple[str, str]]:
    path = "shop/migrations/0002_constraint.py"
    result = django.extract(path, DJANGO.format(constraint=constraint), "postgres")
    return [(f.code, f.message) for f in check_file(result, PG)]


def test_django_check_constraint_gets_check_wording() -> None:
    findings = django_findings(
        'models.CheckConstraint(condition=models.Q(total__gt=0), name="total_positive")'
    )

    assert [code for code, _ in findings] == ["MG001"]
    assert "CHECK" in findings[0][1]
    assert "UNIQUE" not in findings[0][1]


def test_django_unique_constraint_keeps_mg007() -> None:
    findings = django_findings('models.UniqueConstraint(fields=["code"], name="order_code_key")')

    assert [code for code, _ in findings] == ["MG007"]
    assert "UNIQUE" in findings[0][1]
