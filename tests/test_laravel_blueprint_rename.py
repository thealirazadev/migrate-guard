"""`$table->rename('new')` inside `Schema::table`, which renames the table itself.

It used to pass silently while `Schema::rename` was reported under MG005.
"""

from __future__ import annotations

import pytest

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import laravel
from migrate_guard.ir import OpKind


@pytest.mark.parametrize(
    "call",
    [
        "Schema::table('users', function (Blueprint $table) {\n"
        "            $table->rename('people');\n"
        "        });",
        "Schema::table('users', fn (Blueprint $table) => $table->rename('people'));",
    ],
)
def test_blueprint_rename_is_a_table_rename(call: str) -> None:
    text = (
        "<?php\nreturn new class extends Migration\n{\n    public function up(): void\n"
        f"    {{\n        {call}\n    }}\n}};\n"
    )
    result = laravel.extract("m.php", text, "postgres")

    assert [(op.kind, op.table, op.details) for op in result.operations] == [
        (OpKind.rename_table, "users", {"new_name": "people"})
    ]
    assert [f.code for f in check_file(result, Config(dialect="postgres"))] == ["MG005"]
