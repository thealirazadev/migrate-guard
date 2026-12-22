"""Extractor edge cases: the atomic rule, unextractable calls, regex bounds, parser crashes."""

from __future__ import annotations

import time
from pathlib import Path

from click.testing import CliRunner

from migrate_guard.cli import cli
from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import laravel
from migrate_guard.extractors import sql as sql_extractor

CONCURRENT = """from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
{atomic}
    operations = [
        AddIndexConcurrently(
            model_name="order", index=models.Index(fields=["created"], name="order_created_idx")
        ),
    ]
"""


def check(tmp_path: Path, name: str, text: str) -> str:
    folder = tmp_path / "shop" / "migrations"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)
    result = CliRunner().invoke(cli, ["check", "--dialect", "postgres", str(folder)])
    return result.output


def test_add_index_concurrently_needs_atomic_false(tmp_path: Path) -> None:
    unsafe = check(tmp_path / "a", "0002_idx.py", CONCURRENT.format(atomic=""))
    safe = check(tmp_path / "b", "0002_idx.py", CONCURRENT.format(atomic="    atomic = False\n"))
    assert "MG002" in unsafe and "atomic" in unsafe.lower()
    assert "MG002" not in safe


def test_db_statement_with_a_variable_is_mg000_not_a_guess() -> None:
    text = "<?php\nfunction up() {\n    DB::statement($sql);\n}\n"
    result = laravel.extract("m.php", text, "postgres")
    assert [d.code for d in result.diagnostics] == ["MG000"]
    assert not result.operations


def test_schema_calls_inside_comments_yield_nothing() -> None:
    text = (
        "<?php\nfunction up() {\n"
        "    // Schema::drop('users');\n"
        "    /* Schema::table('t', function ($t) { $t->dropColumn('x'); }); */\n"
        "}\n"
    )
    assert not laravel.extract("m.php", text, "postgres").operations


def _fastest_extract(text: str, runs: int = 3) -> float:
    """Best of a few timings, so one scheduler hiccup does not decide the result."""
    timings = []
    for _ in range(runs):
        started = time.perf_counter()
        laravel.extract("big.php", text, "postgres")
        timings.append(time.perf_counter() - started)
    return min(timings)


def test_a_one_megabyte_single_line_file_finishes_quickly() -> None:
    """The regexes stay linear on a long line with many near-matches.

    A fixed wall-clock budget alone failed on a busy machine (1.15 s at load 32 against
    a 1.0 s limit) while the extractor was fine. The main check now compares against a
    baseline measured in the same run: an eighth of the input must take about an eighth
    of the time. Linear code stays near 8x however loaded the machine is; quadratic
    backtracking would show 64x. The absolute bound remains as a backstop for a
    constant-factor slowdown, at 3 s: about ten times the quiet-machine time.
    """
    unit = "$x = 'Schema::table(' . $y; "
    text = "<?php " + unit * 40_000
    assert len(text) > 1_000_000
    small = "<?php " + unit * 5_000

    baseline = _fastest_extract(small)
    full = _fastest_extract(text)

    assert full < max(baseline, 0.005) * 8 * 3, (baseline, full)
    assert full < 3.0, (baseline, full)


def test_a_statement_that_crashes_the_sql_parser_is_mg000_and_the_rest_is_checked() -> None:
    # sqlglot's MySQL parser raises a TypeError on this input instead of a ParseError; it used
    # to escape as an internal error that ended the run (exit 2) with nothing checked.
    text = "CREATE PRIMARY KEY CREATE ON USING INDEX DEFAULT TO;\nDROP TABLE users;\n"
    result = sql_extractor.extract("db/x.sql", text, "mysql")

    assert [(f.code, f.span.line) for f in result.diagnostics] == [("MG000", 1)]
    assert [f.code for f in check_file(result, Config(dialect="mysql"))] == ["MG000", "MG004"]
