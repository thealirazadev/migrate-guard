"""Multi-action ALTER TABLE statements that sqlglot cannot parse as a whole.

sqlglot keeps many comma-separated ALTER TABLE forms as a raw command. They used to
surface only as a non-gating MG000 warning, so a DROP COLUMN, a type change or a SET
NOT NULL hidden among other actions passed the gate. Each action is now checked on
its own, and only an action that still cannot be mapped is reported as MG000.
"""

from __future__ import annotations

from migrate_guard.config import Config
from migrate_guard.engine import check_file
from migrate_guard.extractors import sql
from migrate_guard.ir import OpKind


def ops(statement: str, dialect: str = "postgres") -> sql.ExtractionResult:
    return sql.extract("db/x.sql", f"-- lead\n{statement};\n", dialect)


def test_a_drop_among_other_actions_is_found_and_gates() -> None:
    result = ops("ALTER TABLE users ADD COLUMN a int, DROP COLUMN legacy_flag")

    assert [(op.kind, op.table, op.column) for op in result.operations] == [
        (OpKind.add_column, "users", "a"),
        (OpKind.drop_column, "users", "legacy_flag"),
    ]
    assert result.diagnostics == ()
    assert all(op.span.line == 2 for op in result.operations)
    findings = check_file(result, Config(dialect="postgres", postgres_version=16))
    assert [(f.code, f.severity) for f in findings] == [("MG004", "error")]


def test_alter_column_actions_are_each_checked() -> None:
    result = ops("ALTER TABLE users ALTER COLUMN a SET NOT NULL, ALTER COLUMN b TYPE bigint")

    assert [(op.kind, op.column) for op in result.operations] == [
        (OpKind.set_not_null, "a"),
        (OpKind.alter_column_type, "b"),
    ]
    findings = check_file(result, Config(dialect="postgres", postgres_version=16))
    assert [f.code for f in findings] == ["MG001", "MG001"]


def test_not_valid_belongs_to_its_own_action() -> None:
    result = ops(
        "ALTER TABLE orders ADD CONSTRAINT a_fk FOREIGN KEY (a_id) REFERENCES a (id), "
        "ADD CONSTRAINT b_fk FOREIGN KEY (b_id) REFERENCES b (id) NOT VALID"
    )

    assert [(op.kind, op.details["not_valid"]) for op in result.operations] == [
        (OpKind.add_foreign_key, False),
        (OpKind.add_foreign_key, True),
    ]
    findings = check_file(result, Config(dialect="postgres", postgres_version=16))
    assert [f.code for f in findings] == ["MG006"]


def test_commas_inside_parentheses_do_not_split_an_action() -> None:
    result = ops(
        'ALTER TABLE "public"."prices" ALTER COLUMN amount TYPE numeric(12, 2), '
        "ALTER COLUMN currency SET DEFAULT 'EUR'"
    )

    assert [(op.kind, op.table) for op in result.operations] == [
        (OpKind.alter_column_type, "prices"),
        (OpKind.other_ddl, "prices"),
    ]
    assert result.operations[0].details["new_type"] == "decimal(12, 2)"
    assert result.diagnostics == ()


def test_safe_recovered_forms_inside_a_multi_action_alter_stay_safe() -> None:
    result = ops(
        "ALTER TABLE ONLY users ADD CONSTRAINT users_email_key UNIQUE USING INDEX ix, "
        "VALIDATE CONSTRAINT users_email_nn"
    )

    assert [op.kind for op in result.operations] == [
        OpKind.add_unique_constraint,
        OpKind.validate_constraint,
    ]
    assert result.diagnostics == ()
    assert check_file(result, Config(dialect="postgres", postgres_version=16)) == []


def test_an_action_that_still_cannot_be_mapped_is_reported_next_to_the_rest() -> None:
    result = ops("ALTER TABLE rooms ADD EXCLUDE USING gist (during WITH &&), DROP COLUMN legacy")

    assert [(op.kind, op.column) for op in result.operations] == [(OpKind.drop_column, "legacy")]
    (diagnostic,) = result.diagnostics
    assert diagnostic.code == "MG000"
    assert diagnostic.span.line == 2


def test_mysql_multi_action_alters_are_split_too() -> None:
    changed = ops("ALTER TABLE users CHANGE a b int, ADD COLUMN c int", "mysql")
    modified = ops("ALTER TABLE users MODIFY a varchar(10), MODIFY b varchar(20)", "mysql")

    assert [op.kind for op in changed.operations] == [
        OpKind.rename_column,
        OpKind.alter_column_type,
        OpKind.add_column,
    ]
    assert [(op.kind, op.column) for op in modified.operations] == [
        (OpKind.alter_column_type, "a"),
        (OpKind.alter_column_type, "b"),
    ]
    assert changed.diagnostics == modified.diagnostics == ()


def test_mysql_algorithm_and_lock_clauses_are_not_actions() -> None:
    result = ops("ALTER TABLE users MODIFY a bigint, ALGORITHM=INPLACE, LOCK=NONE", "mysql")

    assert [(op.kind, op.column) for op in result.operations] == [(OpKind.alter_column_type, "a")]
    assert result.diagnostics == ()
