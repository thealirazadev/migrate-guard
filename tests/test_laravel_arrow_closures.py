"""`Schema::table` with an arrow function, and `Schema::dropColumns`.

The closure was found by searching for the next `{` after `Schema::table(`. An arrow
function has none, so its drop was missed, and the search ran on into the next
closure in the file, whose columns were then reported a second time under the wrong
table. `Schema::dropColumns` drops columns without a closure at all.
"""

from __future__ import annotations

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import laravel
from migrate_guard.ir import OpKind


def wrap(body: str) -> str:
    return (
        "<?php\n"
        "return new class extends Migration\n"
        "{\n"
        "    public function up(): void\n"
        "    {\n"
        f"{body}"  # line 6
        "    }\n"
        "};\n"
    )


def ops(text: str) -> list[tuple[OpKind, str | None, str | None, int]]:
    result = laravel.extract("m.php", text, "postgres")
    return [(op.kind, op.table, op.column, op.span.line) for op in result.operations]


def test_a_drop_in_an_arrow_function_is_found_and_gates() -> None:
    text = wrap(
        "        Schema::table('users', fn (Blueprint $table) => $table->dropColumn('legacy'));\n"
    )

    assert ops(text) == [(OpKind.drop_column, "users", "legacy", 6)]
    result = laravel.extract("m.php", text, "postgres")
    assert [f.code for f in check_file(result, Config(dialect="postgres"))] == ["MG004"]


def test_an_arrow_function_does_not_borrow_the_next_closure() -> None:
    text = wrap(
        "        Schema::table('users', fn (Blueprint $t) => $t->renameColumn('a', 'b'));\n"
        "        Schema::table('posts', function (Blueprint $table) {\n"
        "            $table->string('slug');\n"
        "        });\n"
    )

    assert ops(text) == [
        (OpKind.rename_column, "users", "a", 6),
        (OpKind.add_column, "posts", "slug", 8),
    ]


def test_a_column_added_in_an_arrow_function_is_checked() -> None:
    text = wrap("        Schema::table('users', fn ($table) => $table->string('nickname'));\n")

    result = laravel.extract("m.php", text, "postgres")
    assert [(op.kind, op.table, op.column) for op in result.operations] == [
        (OpKind.add_column, "users", "nickname")
    ]
    assert result.operations[0].details["not_null"] is True
    assert [f.code for f in check_file(result, Config(dialect="postgres"))] == ["MG003"]


def test_schema_drop_columns_reports_every_column() -> None:
    text = wrap(
        "        Schema::dropColumns('users', ['legacy', 'old_flag']);\n"
        "        Schema::dropColumns('posts', 'draft');\n"
    )

    assert ops(text) == [
        (OpKind.drop_column, "users", "legacy", 6),
        (OpKind.drop_column, "users", "old_flag", 6),
        (OpKind.drop_column, "posts", "draft", 7),
    ]
