"""Django AddField with a ForeignKey or OneToOneField.

On Postgres Django adds such a field as `ADD COLUMN ... REFERENCES ...` (validated
against every existing row) followed by a plain `CREATE INDEX` on the new column, or
an inline UNIQUE for a OneToOneField. Written as SQL that is MG006 plus MG002; the
Django spelling used to report nothing for a nullable foreign key.
"""

from __future__ import annotations

import pytest

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import django, sql
from migrate_guard.ir import OpKind

HEADER = "from django.db import migrations, models\n\n\nclass Migration(migrations.Migration):\n"
POSTGRES = Config(dialect="postgres", postgres_version=16)


def migration(operations: str) -> str:
    return HEADER + "    operations = [\n" + operations + "    ]\n"


def add_field(field: str) -> str:
    return migration(
        "        migrations.AddField(\n"
        "            model_name='order',\n"
        "            name='customer',\n"
        f"            field={field},\n"
        "        ),\n"
    )


def codes(text: str, config: Config = POSTGRES) -> list[str]:
    result = django.extract("shop/migrations/0002_customer.py", text, config.dialect)
    return [f.code for f in check_file(result, config)]


FK = "models.ForeignKey(null=True, on_delete=models.CASCADE, to='shop.customer'{extra})"


def test_a_nullable_foreign_key_is_validated_and_indexed_like_its_sql() -> None:
    text = add_field(FK.format(extra=""))
    result = django.extract("shop/migrations/0002_customer.py", text, "postgres")

    assert [(op.kind, op.table) for op in result.operations] == [
        (OpKind.add_column, "shop_order"),
        (OpKind.add_foreign_key, "shop_order"),
        (OpKind.create_index, "shop_order"),
    ]
    assert result.operations[1].details == {"not_valid": False, "inline": True}
    assert result.operations[2].details == {"unique": False, "concurrent": False}
    assert codes(text) == ["MG002", "MG006"]

    django_sql = (
        'ALTER TABLE "shop_order" ADD COLUMN "customer_id" bigint NULL CONSTRAINT "fk" '
        'REFERENCES "shop_customer"("id") DEFERRABLE INITIALLY DEFERRED;\n'
        'CREATE INDEX "shop_order_customer_id" ON "shop_order" ("customer_id");\n'
    )
    sql_codes = [f.code for f in check_file(sql.extract("m.sql", django_sql, "postgres"), POSTGRES)]
    assert sorted(sql_codes) == codes(text)


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        (", db_index=False", ["MG006"]),
        (", db_constraint=False", ["MG002"]),
        (", db_constraint=False, db_index=False", []),
    ],
)
def test_db_index_and_db_constraint_turn_each_part_off(extra: str, expected: list[str]) -> None:
    assert codes(add_field(FK.format(extra=extra))) == expected


def test_a_one_to_one_field_builds_a_unique_index() -> None:
    text = add_field("models.OneToOneField(null=True, on_delete=models.CASCADE, to='shop.c')")
    result = django.extract("shop/migrations/0002_customer.py", text, "postgres")

    assert [op.kind for op in result.operations] == [
        OpKind.add_column,
        OpKind.add_foreign_key,
        OpKind.create_index,
    ]
    assert result.operations[2].details["unique"] is True
    assert codes(text) == ["MG002", "MG006"]


def test_a_foreign_key_on_a_model_created_in_the_same_file_is_exempt() -> None:
    text = migration(
        "        migrations.CreateModel(name='Order', fields=[]),\n"
        "        migrations.AddField(\n"
        "            model_name='order',\n"
        "            name='customer',\n"
        f"            field={FK.format(extra='')},\n"
        "        ),\n"
    )
    assert codes(text) == []


def test_mysql_reports_neither_postgres_rule() -> None:
    assert codes(add_field(FK.format(extra="")), Config(dialect="mysql")) == []
