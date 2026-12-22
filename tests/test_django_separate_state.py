"""`SeparateDatabaseAndState`, whose `database_operations` run against the database.

Its operations used to be skipped as one unknown call, so a field removal written the
zero-downtime way passed the gate.
"""

from __future__ import annotations

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import django
from migrate_guard.ir import OpKind

TEXT = """from django.db import migrations


class Migration(migrations.Migration):
    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RenameField(model_name="user", old_name="a", new_name="b"),
            ],
            database_operations=[
                migrations.RemoveField(model_name="user", name="legacy"),
                migrations.RunSQL("ALTER TABLE app_user DROP COLUMN old"),
            ],
        ),
        migrations.SeparateDatabaseAndState(
            [migrations.DeleteModel(name="archive")],
        ),
    ]
"""


def test_database_operations_are_checked_and_state_operations_are_not() -> None:
    result = django.extract("app/migrations/0003_cleanup.py", TEXT, "postgres")

    assert [(op.kind, op.table, op.column, op.span.line) for op in result.operations] == [
        (OpKind.drop_column, "app_user", "legacy", 11),
        (OpKind.drop_column, "app_user", "old", 12),
        (OpKind.drop_table, "app_archive", None, 16),
    ]
    findings = check_file(result, Config(dialect="postgres"))
    assert [f.code for f in findings] == ["MG004", "MG004", "MG004"]
