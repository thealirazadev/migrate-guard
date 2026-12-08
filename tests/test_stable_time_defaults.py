"""ADD COLUMN ... DEFAULT now() is metadata-only on PostgreSQL 11+, so MG001 stays quiet."""

from __future__ import annotations

import pytest

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import sql


def mg001_lines(default: str, version: int = 16, column_type: str = "timestamptz") -> list[int]:
    text = f"ALTER TABLE users ADD COLUMN created_at {column_type} NOT NULL DEFAULT {default};\n"
    result = sql.extract("db/0001.sql", text, "postgres")
    config = Config(dialect="postgres", postgres_version=version)
    return [f.span.line for f in check_file(result, config) if f.code == "MG001"]


@pytest.mark.parametrize(
    "default",
    [
        "now()",
        "NOW()",
        "CURRENT_TIMESTAMP",
        "current_timestamp(6)",
        "CURRENT_DATE",
        "CURRENT_TIME",
        "LOCALTIMESTAMP",
        "LOCALTIME",
        "transaction_timestamp()",
        "Statement_Timestamp()",
        "now()::timestamptz",
        "(now() AT TIME ZONE 'utc')",
    ],
)
def test_a_stable_time_default_is_metadata_only_from_postgres_11(default: str) -> None:
    assert mg001_lines(default, version=11) == []
    assert mg001_lines(default, version=16) == []


@pytest.mark.parametrize("default", ["now()", "CURRENT_TIMESTAMP"])
def test_any_default_still_rewrites_before_postgres_11(default: str) -> None:
    assert mg001_lines(default, version=10) == [1]


@pytest.mark.parametrize(
    ("default", "column_type"),
    [
        ("clock_timestamp()", "timestamptz"),
        ("timeofday()", "text"),
        ("random()", "float8"),
        ("gen_random_uuid()", "uuid"),
        ("now() + interval '1 day'", "timestamptz"),
        ("(clock_timestamp() AT TIME ZONE 'utc')", "timestamp"),
        ("(SELECT now())", "timestamptz"),
    ],
)
def test_volatile_or_unrecognized_defaults_still_report(default: str, column_type: str) -> None:
    assert mg001_lines(default, version=16, column_type=column_type) == [1]


def test_mg001_explanation_no_longer_calls_now_volatile() -> None:
    from migrate_guard.rules.mg001 import RULE

    assert "now()" in RULE.explanation
    assert "clock_timestamp()" in RULE.explanation
    assert "now() or gen_random_uuid() must be evaluated per row" not in RULE.explanation
