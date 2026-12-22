"""Django operations whose SQL locks or breaks the deploy window without saying so.

AddField of a unique, primary-key, `db_index=True` or SlugField column builds an index
in the same transaction, without CONCURRENTLY; AlterModelTable renames the table. Both
used to pass silently while the SQL they compile to gated.
"""

from __future__ import annotations

import pytest

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import django
from migrate_guard.ir import OpKind

HEADER = "from django.db import migrations, models\n\n\nclass Migration(migrations.Migration):\n"
POSTGRES = Config(dialect="postgres", postgres_version=16)


def migration(operations: str) -> str:
    return HEADER + "    operations = [\n" + operations + "    ]\n"


def add_field(field: str) -> str:
    return migration(
        f"        migrations.AddField(model_name='order', name='code', field={field}),\n"
    )


def extract(text: str) -> tuple:
    return django.extract("shop/migrations/0002_code.py", text, "postgres").operations


@pytest.mark.parametrize(
    ("field", "unique"),
    [
        ("models.CharField(max_length=10, null=True, unique=True)", True),
        ("models.IntegerField(null=True, db_index=True)", False),
        ("models.SlugField(null=True)", False),
        ("models.SlugField(null=True, unique=True)", True),
    ],
)
def test_an_indexed_field_builds_a_blocking_index(field: str, unique: bool) -> None:
    operations = extract(add_field(field))

    assert [(op.kind, op.table, op.column) for op in operations] == [
        (OpKind.add_column, "shop_order", "code"),
        (OpKind.create_index, "shop_order", "code"),
    ]
    assert operations[1].details == {"unique": unique, "concurrent": False}
    result = django.extract("shop/migrations/0002_code.py", add_field(field), "postgres")
    assert [f.code for f in check_file(result, POSTGRES)] == ["MG002"]


@pytest.mark.parametrize(
    "field",
    [
        "models.CharField(max_length=10, null=True)",
        "models.SlugField(null=True, db_index=False)",
        "models.IntegerField(null=True, db_index=False)",
    ],
)
def test_an_unindexed_field_adds_only_its_column(field: str) -> None:
    assert [op.kind for op in extract(add_field(field))] == [OpKind.add_column]


def test_alter_model_table_is_a_rename() -> None:
    text = migration("        migrations.AlterModelTable(name='order', table='orders_v2'),\n")
    operations = extract(text)

    assert [(op.kind, op.table, op.details) for op in operations] == [
        (OpKind.rename_table, "shop_order", {"new_name": "orders_v2"})
    ]
    result = django.extract("shop/migrations/0002_code.py", text, "postgres")
    assert [f.code for f in check_file(result, POSTGRES)] == ["MG005"]
