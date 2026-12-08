"""Django AlterUniqueTogether that only clears unique_together.

`unique_together=set()` drops the old constraints, usually as the first step of moving
them to Meta.constraints. It adds nothing, so it used to be a false MG007.
"""

from __future__ import annotations

import pytest

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import django

HEADER = "from django.db import migrations, models\n\n\nclass Migration(migrations.Migration):\n"


def migration(operations: str) -> str:
    return HEADER + "    operations = [\n" + operations + "    ]\n"


def codes(text: str) -> list[str]:
    result = django.extract("shop/migrations/0003.py", text, "postgres")
    return [f.code for f in check_file(result, Config(dialect="postgres", postgres_version=16))]


@pytest.mark.parametrize("value", ["set()", "{}", "[]", "()", "None"])
def test_clearing_unique_together_adds_no_constraint(value: str) -> None:
    text = migration(
        f"        migrations.AlterUniqueTogether(name='order', unique_together={value}),\n"
    )
    assert django.extract("shop/migrations/0003.py", text, "postgres").operations == ()
    assert codes(text) == []


def test_setting_unique_together_is_still_a_unique_constraint() -> None:
    text = migration(
        "        migrations.AlterUniqueTogether(\n"
        "            name='order', unique_together={('customer', 'number')}\n"
        "        ),\n"
    )
    assert codes(text) == ["MG007"]
