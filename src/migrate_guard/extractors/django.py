"""Django migration extraction via ast.parse.

The Django extractor parses the migration file as Python AST, locates the
Migration class and its operations list, then maps each operation to the
shared IR. RunSQL statements are routed to the SQL extractor; RunPython
operations are ignored by design (they execute arbitrary Python and
cannot be statically analyzed for database risks).

Non-migration Python files are reported as MG000.
"""

from __future__ import annotations

import ast
import dataclasses
from pathlib import PurePath
from typing import Any

from ..ir import Finding, Operation, OpKind, SourceSpan, excerpt
from ..rules import mg000
from . import ExtractionResult
from .sql import extract as extract_sql


def extract(path: str, text: str, dialect: str) -> ExtractionResult:
    """Map one Django migration file to operations plus MG000 diagnostics."""
    # Parse the Python file
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError as exc:
        span = SourceSpan(file=path, line=exc.lineno or 1)
        return ExtractionResult(
            diagnostics=(
                mg000.diagnostic(
                    span,
                    excerpt(text),
                    f"{path} is not valid Python, so no operation in it was checked.",
                ),
            )
        )
    except Exception:
        span = SourceSpan(file=path, line=1)
        return ExtractionResult(
            diagnostics=(
                mg000.diagnostic(
                    span,
                    excerpt(text),
                    f"{path} could not be parsed as Python, so no operation in it was checked.",
                ),
            )
        )

    # Find the Migration class and its operations
    migration_class = _find_migration_class(tree)
    if migration_class is None:
        span = SourceSpan(file=path, line=1)
        return ExtractionResult(
            diagnostics=(
                mg000.diagnostic(
                    span,
                    excerpt(text),
                    f"{path} does not define a Migration class, so it is not a Django "
                    "migration file.",
                ),
            )
        )

    operations_list = _find_operations_list(migration_class, text)
    if operations_list is None:
        span = SourceSpan(file=path, line=1)
        return ExtractionResult(
            diagnostics=(
                mg000.diagnostic(
                    span,
                    excerpt(text),
                    f"{path} Migration class does not define an operations list, so no "
                    "operation in it was checked.",
                ),
            )
        )

    # Extract operations
    operations: list[Operation] = []
    diagnostics: list[Finding] = []

    app_label = _app_label(path)
    for op_node in _database_operations(operations_list):
        first_new = len(operations)

        span = SourceSpan(file=path, line=op_node.lineno or 1)
        raw = _get_operation_raw(text, op_node)

        # Get the operation class name
        op_class = _get_call_name(op_node.func)
        if op_class is None:
            continue

        # Map known operations
        if op_class == "CreateModel":
            operations.append(Operation(kind=OpKind.create_table, span=span, raw=raw))
        elif op_class == "DeleteModel":
            operations.append(Operation(kind=OpKind.drop_table, span=span, raw=raw))
        elif op_class == "RenameModel":
            operations.append(Operation(kind=OpKind.rename_table, span=span, raw=raw))
        elif op_class == "AlterModelTable":
            # Renames the model's database table to `table`.
            operations.append(
                Operation(
                    kind=OpKind.rename_table,
                    span=span,
                    raw=raw,
                    details={"new_name": _arg(op_node, "table", 1)},
                )
            )
        elif op_class == "AddField":
            details = _extract_add_field(op_node)
            if details is None:
                continue  # a many-to-many field creates a join table, not a column
            operations.append(
                Operation(
                    kind=OpKind.add_column,
                    span=span,
                    raw=raw,
                    details=details,
                )
            )
            operations.extend(_relation_operations(op_node, span, raw))
        elif op_class == "RemoveField":
            operations.append(Operation(kind=OpKind.drop_column, span=span, raw=raw))
        elif op_class == "RenameField":
            operations.append(Operation(kind=OpKind.rename_column, span=span, raw=raw))
        elif op_class == "AlterField":
            operations.append(
                Operation(
                    kind=OpKind.alter_column_type,
                    span=span,
                    raw=raw,
                    details={"old_type": None, "new_type": None},
                )
            )
        elif op_class == "AddIndex":
            operations.append(
                Operation(
                    kind=OpKind.create_index,
                    span=span,
                    raw=raw,
                    details={"unique": False, "concurrent": False},
                )
            )
        elif op_class == "AddIndexConcurrently":
            atomic = _get_atomic_setting(migration_class, text)
            operations.append(
                Operation(
                    kind=OpKind.create_index,
                    span=span,
                    raw=raw,
                    details={
                        "unique": False,
                        "concurrent": atomic is False,
                        # Asked for CONCURRENTLY but left atomic: Postgres refuses it in a
                        # transaction, so the rule explains the atomic fix, not CONCURRENTLY.
                        "needs_non_atomic": atomic is not False,
                    },
                )
            )
        elif op_class == "AlterUniqueTogether" and _clears_unique_together(op_node):
            pass  # only drops the old constraints
        elif op_class == "AddConstraint" and _constraint_class(op_node) == "CheckConstraint":
            # Django adds a check constraint validated at once: ACCESS EXCLUSIVE plus a scan.
            operations.append(
                Operation(
                    kind=OpKind.add_check_constraint,
                    span=span,
                    raw=raw,
                    details={"constraint": _constraint_name(op_node)},
                )
            )
        elif op_class == "AddConstraint" or op_class == "AlterUniqueTogether":
            operations.append(
                Operation(
                    kind=OpKind.add_unique_constraint,
                    span=span,
                    raw=raw,
                    details={"using_index": False},
                )
            )
        elif op_class == "RunSQL":
            # Route each SQL literal through the SQL extractor, numbered from its own line.
            literals = _runsql_literals(op_node)
            if literals is None:
                diagnostics.append(
                    mg000.diagnostic(
                        span,
                        raw,
                        "RunSQL has a variable or complex argument; "
                        "migrate-guard could not analyze it.",
                    )
                )
            else:
                for sql_literal, first_line in literals:
                    result = extract_sql(path, sql_literal, dialect, first_line=first_line)
                    operations.extend(result.operations)
                    diagnostics.extend(result.diagnostics)
        # RunPython is ignored by design
        if op_class != "RunSQL":
            table, column = _names(op_class, op_node, app_label)
            for i in range(first_new, len(operations)):
                operations[i] = dataclasses.replace(operations[i], table=table, column=column)

    return ExtractionResult(
        operations=tuple(operations),
        diagnostics=tuple(diagnostics),
        statement_count=len(operations),
    )


def _database_operations(nodes: list[ast.expr]) -> list[ast.Call]:
    """The operation calls that run against the database, in order.

    `SeparateDatabaseAndState` runs its `database_operations` (keyword or first
    argument) and only records `state_operations`, so the former are checked in its
    place and the latter are not.
    """
    found: list[ast.Call] = []
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        if _get_call_name(node.func) != "SeparateDatabaseAndState":
            found.append(node)
            continue
        inner = next(
            (kw.value for kw in node.keywords if kw.arg == "database_operations"),
            node.args[0] if node.args else None,
        )
        if isinstance(inner, (ast.List, ast.Tuple)):
            found.extend(_database_operations(inner.elts))
    return found


# Fields whose AddField creates a join table rather than a column on the model's table.
NO_COLUMN_FIELDS = frozenset({"ManyToManyField"})
# Fields whose values the database computes, so existing rows never lack one.
COMPUTED_FIELDS = frozenset({"GeneratedField"})
# Fields that reference another model. On Postgres Django adds them as
# `ADD COLUMN ... REFERENCES ...`, validated against every existing row, then builds a
# plain (blocking) index on the column, or an inline UNIQUE for a one-to-one.
RELATION_FIELDS = frozenset({"ForeignKey", "OneToOneField"})
# Fields Django indexes unless told `db_index=False`.
INDEXED_FIELDS = RELATION_FIELDS | {"SlugField"}

# Where each operation keeps its model and field name: (keyword, position).
_MODEL_ARG: dict[str, tuple[str, int]] = {
    "CreateModel": ("name", 0),
    "DeleteModel": ("name", 0),
    "RenameModel": ("old_name", 0),
    "AlterModelTable": ("name", 0),
    "AlterUniqueTogether": ("name", 0),
}
_FIELD_ARG: dict[str, tuple[str, int]] = {
    "AddField": ("name", 1),
    "RemoveField": ("name", 1),
    "AlterField": ("name", 1),
    "RenameField": ("old_name", 1),
}


def _app_label(path: str) -> str | None:
    """The app owning `<app>/migrations/<file>.py`, which prefixes Django's default table name."""
    parts = PurePath(path).parts
    return parts[-3] if len(parts) >= 3 and parts[-2] == "migrations" else None


def _arg(op_node: ast.Call, keyword: str, position: int) -> str | None:
    for kw in op_node.keywords:
        if kw.arg == keyword and isinstance(kw.value, ast.Constant):
            value = kw.value.value
            return value if isinstance(value, str) else None
    if len(op_node.args) > position and isinstance(op_node.args[position], ast.Constant):
        value = op_node.args[position].value
        return value if isinstance(value, str) else None
    return None


def _names(
    op_class: str, op_node: ast.Call, app_label: str | None
) -> tuple[str | None, str | None]:
    """Table and column for an operation, using Django's default `<app>_<model>` table name."""
    model = _arg(op_node, *_MODEL_ARG.get(op_class, ("model_name", 0)))
    column = _arg(op_node, *_FIELD_ARG[op_class]) if op_class in _FIELD_ARG else None
    if model is None:
        return None, column
    table = f"{app_label}_{model.lower()}" if app_label else model.lower()
    return table, column


def _find_migration_class(tree: ast.Module) -> ast.ClassDef | None:
    """Find the Migration class in the module."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "Migration":
            return node
    return None


def _find_operations_list(migration_class: ast.ClassDef, text: str) -> list[ast.expr] | None:
    """Find the operations list assignment in the Migration class."""
    for node in migration_class.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "operations"
                    and isinstance(node.value, ast.List)
                ):
                    return node.value.elts
    return None


def _get_call_name(func: ast.expr) -> str | None:
    """Get the name of a function being called."""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _extract_add_field(op_node: ast.Call) -> dict[str, Any] | None:
    """Column details for an AddField, or None when the field adds no column.

    Django fields are NOT NULL unless `null=True`. A `default=` is evaluated once in
    Python and written into the ALTER as a constant (then dropped again), so it is
    never volatile in the database; only a `db_default=` built from a volatile
    database function such as `RandomUUID()` is evaluated per row.
    """
    details: dict[str, Any] = {
        "type": None,
        "not_null": True,
        "has_default": False,
        "default_volatile": False,
    }

    field = _field_call(op_node)
    if field is None:
        # A field built elsewhere (a variable, a helper) cannot be read: no guess.
        details["not_null"] = False
        return details
    field_class = _get_call_name(field.func)
    if field_class in NO_COLUMN_FIELDS:
        return None
    details["type"] = field_class or None
    if field_class in COMPUTED_FIELDS:
        details["not_null"] = False
        if _keyword_is_true(field, "db_persist"):
            # A persisted GeneratedField is GENERATED ALWAYS AS (...) STORED, which
            # computes a value for every existing row and rewrites the table.
            details.update(has_default=True, default_volatile=True, fill="generated")
        return details

    for field_kw in field.keywords:
        if field_kw.arg == "null":
            # Anything but a literal False may be True at runtime: assume nullable.
            details["not_null"] = (
                isinstance(field_kw.value, ast.Constant) and field_kw.value.value is False
            )
        elif field_kw.arg == "default":
            details["has_default"] = True
        elif field_kw.arg == "db_default":
            details["has_default"] = True
            details["default_volatile"] = _is_volatile_db_default(field_kw.value)

    return details


def _clears_unique_together(op_node: ast.Call) -> bool:
    """True for `unique_together=set()` (or an empty literal, or None), which adds nothing."""
    value: ast.expr | None = op_node.args[1] if len(op_node.args) > 1 else None
    for keyword in op_node.keywords:
        if keyword.arg == "unique_together":
            value = keyword.value
    if isinstance(value, ast.Constant):
        return value.value is None
    if isinstance(value, (ast.Set, ast.Dict, ast.List, ast.Tuple)):
        return not (value.elts if not isinstance(value, ast.Dict) else value.keys)
    return (
        isinstance(value, ast.Call)
        and _get_call_name(value.func) == "set"
        and not value.args
        and not value.keywords
    )


def _relation_operations(op_node: ast.Call, span: SourceSpan, raw: str) -> list[Operation]:
    """The foreign key and index Django adds with the column of an AddField.

    A ForeignKey or OneToOneField gets a foreign key and an index; `db_constraint=False`
    leaves out the constraint and `db_index=False` the index of a ForeignKey. A SlugField
    is indexed unless `db_index=False`, any other field with `db_index=True`, and a
    one-to-one, `unique=True` or `primary_key=True` column always gets a unique index.
    Only a literal False turns a part off, so a value computed at runtime errs toward a
    finding.
    """
    field = _field_call(op_node)
    if field is None:
        return []
    field_class = _get_call_name(field.func)
    operations: list[Operation] = []
    if field_class in RELATION_FIELDS and not _keyword_is_false(field, "db_constraint"):
        operations.append(
            Operation(
                kind=OpKind.add_foreign_key,
                span=span,
                raw=raw,
                details={"not_valid": False, "inline": True},
            )
        )
    unique = (
        field_class == "OneToOneField"
        or _keyword_is_true(field, "unique")
        or _keyword_is_true(field, "primary_key")
    )
    if field_class in INDEXED_FIELDS:
        indexed = not _keyword_is_false(field, "db_index")
    else:
        indexed = _keyword_is_true(field, "db_index")
    if unique or indexed:
        operations.append(
            Operation(
                kind=OpKind.create_index,
                span=span,
                raw=raw,
                details={"unique": unique, "concurrent": False},
            )
        )
    return operations


def _constraint_call(op_node: ast.Call) -> ast.Call | None:
    """The `constraint=` argument of an AddConstraint, when it is written as a call."""
    value = next((kw.value for kw in op_node.keywords if kw.arg == "constraint"), None)
    if value is None and len(op_node.args) >= 2:
        value = op_node.args[1]
    return value if isinstance(value, ast.Call) else None


def _constraint_class(op_node: ast.Call) -> str | None:
    call = _constraint_call(op_node)
    return _get_call_name(call.func) if call is not None else None


def _constraint_name(op_node: ast.Call) -> str | None:
    call = _constraint_call(op_node)
    if call is None:
        return None
    for keyword in call.keywords:
        if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
            return keyword.value.value if isinstance(keyword.value.value, str) else None
    return None


def _keyword_is_false(call: ast.Call, name: str) -> bool:
    """True only when `name=` is passed as a literal False."""
    return any(
        keyword.arg == name
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value is False
        for keyword in call.keywords
    )


def _keyword_is_true(call: ast.Call, name: str) -> bool:
    """True when `name=` is passed as anything but a literal False or None."""
    for keyword in call.keywords:
        if keyword.arg == name:
            value = keyword.value
            return not (isinstance(value, ast.Constant) and value.value in (False, None))
    return False


def _field_call(op_node: ast.Call) -> ast.Call | None:
    """The `field=` argument of AddField (keyword or third positional) when it is a call."""
    for keyword in op_node.keywords:
        if keyword.arg == "field":
            return keyword.value if isinstance(keyword.value, ast.Call) else None
    if len(op_node.args) > 2 and isinstance(op_node.args[2], ast.Call):
        return op_node.args[2]
    return None


# Database functions whose db_default is evaluated once per statement. On Postgres
# Django compiles Now() to STATEMENT_TIMESTAMP() and the contrib TransactionNow() to
# CURRENT_TIMESTAMP; both are STABLE, so on 11+ ADD COLUMN stores the value once
# instead of rewriting the table, exactly as the SQL extractor reads DEFAULT now().
STABLE_DB_DEFAULT_CALLS = frozenset({"Value", "Now", "TransactionNow"})


def _is_volatile_db_default(node: ast.expr) -> bool:
    """A db_default evaluated per row: any expression call not known to be stable.

    `Value(...)` is a constant and `Now()` / `TransactionNow()` are stable current-time
    functions. Every other call, such as `RandomUUID()`, is treated as volatile so an
    unrecognized function errs toward a finding.
    """
    return isinstance(node, ast.Call) and _get_call_name(node.func) not in STABLE_DB_DEFAULT_CALLS


def _runsql_literals(op_node: ast.Call) -> list[tuple[str, int]] | None:
    """The SQL of a RunSQL as (text, first file line) pairs, or None if any part is dynamic.

    `sql` may be positional or a keyword, a string, or a list or tuple of strings. A
    statement with parameters (an `(sql, params)` pair) or any non-literal is not analyzable.
    """
    sql_node: ast.expr | None = op_node.args[0] if op_node.args else None
    for keyword in op_node.keywords:
        if keyword.arg == "sql":
            sql_node = keyword.value
    if sql_node is None:
        return None
    parts = sql_node.elts if isinstance(sql_node, (ast.List, ast.Tuple)) else [sql_node]
    literals: list[tuple[str, int]] = []
    for part in parts:
        if not (isinstance(part, ast.Constant) and isinstance(part.value, str)):
            return None
        literals.append((part.value, part.lineno))
    return literals or None


def _get_atomic_setting(migration_class: ast.ClassDef, text: str) -> bool | None:
    """Check if the migration sets atomic = False."""
    for node in migration_class.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "atomic"
                    and isinstance(node.value, ast.Constant)
                ):
                    return node.value.value
    return None


def _get_operation_raw(text: str, op_node: ast.Call) -> str:
    """Extract raw text for an operation node."""
    try:
        if op_node.lineno is not None:
            lines = text.split("\n")
            if op_node.lineno <= len(lines):
                return excerpt(lines[op_node.lineno - 1])
    except Exception:
        pass
    return excerpt(text)
