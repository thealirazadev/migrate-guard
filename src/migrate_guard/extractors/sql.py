"""Raw SQL extraction on sqlglot.

The file is tokenized once so statements can be split on semicolons with their
true starting line, then each statement is parsed on its own: one unparseable
statement becomes an MG000 diagnostic and the rest of the file still gets
checked.

sqlglot models most ALTER forms as an `Alter` node with typed actions, but a few
Postgres forms fall back to a generic `Command` holding the raw tail. The two
that matter to the rules (VALIDATE CONSTRAINT and ADD ... UNIQUE / PRIMARY KEY
USING INDEX) are recovered from that tail with anchored, bounded regexes;
everything else a `Command` covers stays unmapped rather than guessed at. A
multi-action ALTER TABLE that lands there is split into its actions, each parsed
on its own; any ALTER TABLE action that still maps to nothing is reported as
MG000, because silence would read as a clean bill of health.
"""

from __future__ import annotations

import dataclasses
import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, SqlglotError
from sqlglot.tokens import Token, TokenType

from ..ir import Finding, Operation, OpKind, SourceSpan, excerpt
from ..rules import mg000
from . import ExtractionResult

IDENTIFIER = r'[\w."`]{1,128}'
# `DROP [COLUMN] [IF EXISTS] name [CASCADE | RESTRICT]`, the COLUMN keyword being optional in
# both dialects. sqlglot keeps the form without it as a raw command tail.
BARE_DROP_COLUMN = re.compile(
    rf"^(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?(?P<column>{IDENTIFIER})(?:\s+(?:CASCADE|RESTRICT))?$",
    re.IGNORECASE,
)
# What else can follow DROP in an ALTER TABLE: none of these removes a column.
NON_COLUMN_DROP = re.compile(
    r"^(?:CONSTRAINT|INDEX|KEY|PRIMARY|FOREIGN|CHECK|PARTITION|DEFAULT)\b", re.IGNORECASE
)
# MySQL `RENAME TABLE a TO b[, c TO d]`, which sqlglot keeps as a raw command.
RENAME_TABLE_PAIR = re.compile(
    rf"^(?P<old>{IDENTIFIER})\s+TO\s+(?P<new>{IDENTIFIER})$", re.IGNORECASE
)
VALIDATE_CONSTRAINT = re.compile(
    rf"^TABLE\s+(?:ONLY\s+)?(?P<table>{IDENTIFIER})"
    rf"\s+VALIDATE\s+CONSTRAINT\s+(?P<name>{IDENTIFIER})\s*$",
    re.IGNORECASE,
)
# `ADD [CONSTRAINT name] UNIQUE | PRIMARY KEY USING INDEX idx [DEFERRABLE ...]`: attaching
# an index built beforehand, the safe form of MG007.
CONSTRAINT_USING_INDEX = re.compile(
    rf"^TABLE\s+(?:ONLY\s+)?(?P<table>{IDENTIFIER})"
    rf"\s+ADD\s+(?:CONSTRAINT\s+{IDENTIFIER}\s+)?(?P<kind>UNIQUE|PRIMARY\s+KEY)"
    rf"\s+USING\s+INDEX\s+{IDENTIFIER}"
    r"(?:\s+(?:NOT\s+)?DEFERRABLE)?(?:\s+INITIALLY\s+(?:DEFERRED|IMMEDIATE))?\s*$",
    re.IGNORECASE,
)
# `ADD CHECK (...) [NOT VALID]` without a constraint name, which sqlglot keeps as a raw
# command. The tail is whitespace-collapsed and one statement long, so `.*` stays bounded.
UNNAMED_CHECK = re.compile(
    rf"^TABLE\s+(?:ONLY\s+)?(?P<table>{IDENTIFIER})"
    r"\s+ADD\s+CHECK\s*(?P<body>\(.*\))(?P<not_valid>\s+NOT\s+VALID)?\s*$",
    re.IGNORECASE,
)
ALTER_TABLE_TAIL = re.compile(r"^TABLE\s", re.IGNORECASE)
# The head of an ALTER TABLE, so a statement sqlglot cannot parse whole can be split
# into its comma-separated actions and each action parsed as its own ALTER TABLE.
ALTER_TABLE_HEAD = re.compile(
    rf"^ALTER\s+TABLE\s+(?P<if_exists>IF\s+EXISTS\s+)?(?:ONLY\s+)?(?P<table>{IDENTIFIER})\s+",
    re.IGNORECASE,
)
# MySQL table options that can trail the actions. They choose how the ALTER runs and
# change nothing in the schema, so they are not actions to check.
MYSQL_ALTER_OPTION = re.compile(r"^(?:ALGORITHM|LOCK)\s*=?\s*\w{1,16}$", re.IGNORECASE)
# sqlglot rejects a DROP that names more than one object, so `DROP TABLE a, b` would
# otherwise surface only as an MG000 warning and a two-table drop would pass the gate.
# The statement is matched whole (whitespace collapsed first), so anything beyond a
# plain list of identifiers still falls through to MG000 rather than being guessed at.
MULTI_DROP = re.compile(
    rf"^DROP\s+(?P<kind>TABLE|TYPE)\s+(?:IF\s+EXISTS\s+)?"
    rf"(?P<names>{IDENTIFIER}(?:\s*,\s*{IDENTIFIER})+)"
    r"(?:\s+(?:CASCADE|RESTRICT))?$",
    re.IGNORECASE,
)
DROP_KINDS = {"TABLE": OpKind.drop_table, "TYPE": OpKind.drop_type}

# A default is metadata-only on Postgres 11+ only when it is not volatile: constant
# expressions, plus the stable current-time functions below. Anything else built
# from a function or a subquery is treated as volatile, so an unrecognized default
# errs toward a finding.
CONSTANT_NODES = (
    exp.Literal,
    exp.Boolean,
    exp.Null,
    exp.Neg,
    exp.Paren,
    exp.Cast,
    exp.DataType,
    exp.DataTypeParam,
    exp.Array,
    exp.Tuple,
    # Typed and prefixed literals: `interval '30 days'`, `E'...'`, `X'...'`, `B'...'`, `N'...'`.
    exp.Interval,
    exp.ByteString,
    exp.HexString,
    exp.BitString,
    exp.National,
    exp.RawString,
)
# now(), CURRENT_TIMESTAMP and the other SQL-standard current-time functions are
# STABLE in Postgres: one value for the whole statement, which ADD COLUMN stores
# once as the missing value. sqlglot normalizes them to these nodes; AT TIME ZONE
# over a stable value is still stable. clock_timestamp() and timeofday() are
# volatile, parse as anonymous functions, and stay out of both lists.
STABLE_TIME_NODES = (
    exp.CurrentTimestamp,
    exp.CurrentDate,
    exp.CurrentTime,
    exp.Localtimestamp,
    exp.Localtime,
    exp.AtTimeZone,
)
STABLE_TIME_FUNCTIONS = frozenset({"transaction_timestamp", "statement_timestamp"})
# Postgres serial pseudo-types: shorthand for an integer column with DEFAULT nextval(...).
SERIAL_TYPES = frozenset({"serial", "bigserial", "smallserial", "serial2", "serial4", "serial8"})


def extract(path: str, text: str, dialect: str, first_line: int = 1) -> ExtractionResult:
    """Map one SQL file to operations plus MG000 diagnostics.

    `first_line` is the file line `text` starts on. It is 1 for a .sql file and the
    line of the string literal when the SQL is embedded in a Laravel or Django
    migration, so findings and inline allows line up with the file the user edits.
    """
    try:
        statements = _split(text, dialect, first_line)
    except (SqlglotError, RecursionError):
        span = SourceSpan(file=path, line=first_line)
        return ExtractionResult(
            diagnostics=(
                mg000.diagnostic(
                    span,
                    excerpt(text),
                    f"{path} could not be tokenized as {dialect} SQL, so no statement in it "
                    "was checked.",
                ),
            )
        )

    operations: list[Operation] = []
    diagnostics: list[Finding] = []
    for statement, line in statements:
        span = SourceSpan(file=path, line=line)
        raw = excerpt(statement)
        try:
            expression = _parse_one(statement, dialect)
            mapped = _operations(expression, span, raw)
        except (SqlglotError, RecursionError):
            multi_drop = _multi_drop(statement, span, raw)
            if multi_drop:
                operations.extend(multi_drop)
                continue
            # A parser failure is a problem with the scanned file, so it stays a
            # finding: one bad statement must not abort the whole run.
            diagnostics.append(
                mg000.diagnostic(
                    span,
                    raw,
                    f"Statement could not be parsed as {dialect} SQL, so migrate-guard could "
                    "not check it.",
                )
            )
            continue
        if isinstance(expression, exp.Command) and str(expression.this or "").upper() == "DO":
            diagnostics.append(
                mg000.diagnostic(
                    span,
                    raw,
                    "This DO block runs procedural code that migrate-guard does not analyze, "
                    "so the statements inside it were not checked.",
                )
            )
            continue
        if (not mapped and _is_unmapped_alter_table(expression)) or _has_raw_action_list(
            expression
        ):
            split = _alter_actions(statement, dialect, span, raw)
            if split is not None:
                mapped, unmapped = split
            if split is None or unmapped:
                diagnostics.append(
                    mg000.diagnostic(
                        span,
                        raw,
                        (
                            "This ALTER TABLE uses a form migrate-guard cannot map to a known "
                            "operation, so nothing in it was checked."
                            if not mapped
                            else "Part of this ALTER TABLE uses a form migrate-guard cannot map "
                            "to a known operation, so that part was not checked."
                        ),
                    )
                )
        operations.extend(mapped)

    return ExtractionResult(
        operations=tuple(operations),
        diagnostics=tuple(diagnostics),
        statement_count=len(statements),
    )


def _parse_one(text: str, dialect: str | None = None) -> exp.Expression:
    """`sqlglot.parse_one` in raise mode, with every parser failure raised as a ParseError.

    On some malformed input sqlglot's parser fails with its own TypeError or AttributeError
    rather than a ParseError. That is still a statement it could not parse, so it has to
    become an MG000 finding like any other, not an internal error that aborts the whole run
    and leaves the rest of the file unchecked.
    """
    try:
        return sqlglot.parse_one(text, read=dialect, error_level=sqlglot.ErrorLevel.RAISE)
    except (SqlglotError, RecursionError):
        raise
    except Exception as exc:  # noqa: BLE001 - any parser crash means "could not parse"
        raise ParseError(f"sqlglot failed with {type(exc).__name__}") from exc


def _split(text: str, dialect: str, first_line: int = 1) -> list[tuple[str, int]]:
    """Split on semicolon tokens, keeping each statement's first line number."""
    groups: list[list[Token]] = []
    current: list[Token] = []
    for token in sqlglot.tokenize(text, read=dialect):
        if token.token_type is TokenType.SEMICOLON:
            if current:
                groups.append(current)
                current = []
            continue
        current.append(token)
    if current:
        groups.append(current)
    offset = first_line - 1
    return [(text[group[0].start : group[-1].end + 1], group[0].line + offset) for group in groups]


def _operations(expression: exp.Expression, span: SourceSpan, raw: str) -> list[Operation]:
    if isinstance(expression, exp.Drop):
        return _drop(expression, span, raw)
    if isinstance(expression, exp.Command):
        return _command(expression, span, raw)
    if isinstance(expression, exp.Create):
        operations = _create(expression, span, raw)
    elif isinstance(expression, exp.Alter):
        operations = _alter(expression, span, raw)
    elif isinstance(expression, (exp.Insert, exp.Update, exp.Delete)):
        operations = _dml(expression, span, raw)
    elif isinstance(expression, exp.TruncateTable):
        # One operation per emptied table, so each gets its own MG004 and the new-table
        # exemption applies table by table.
        return [
            dataclasses.replace(
                _other(span, raw, "TRUNCATE", table.name or None), schema=_schema(table)
            )
            for table in expression.find_all(exp.Table)
        ] or [_other(span, raw, "TRUNCATE", None)]
    else:
        return []
    # The table each operation names is the one `_table`/`_table_of` read the name from.
    node = expression.this if isinstance(expression, exp.Alter) else expression.find(exp.Table)
    schema = _schema(node)
    return [
        dataclasses.replace(op, schema=schema) if op.table is not None else op for op in operations
    ]


def _create(expression: exp.Create, span: SourceSpan, raw: str) -> list[Operation]:
    kind = str(expression.args.get("kind") or "").upper()
    if kind == "TABLE":
        return [
            Operation(kind=OpKind.create_table, span=span, raw=raw, table=_table(expression)),
        ]
    if kind == "INDEX":
        return [
            Operation(
                kind=OpKind.create_index,
                span=span,
                raw=raw,
                table=_table(expression),
                details={
                    "unique": bool(expression.args.get("unique")),
                    "concurrent": bool(expression.args.get("concurrently")),
                },
            )
        ]
    return [_other(span, raw, f"CREATE {kind}" if kind else "CREATE", None)]


def _drop(expression: exp.Drop, span: SourceSpan, raw: str) -> list[Operation]:
    kind = str(expression.args.get("kind") or "").upper()
    if kind in DROP_KINDS:
        # One operation per dropped object, so each table gets its own MG004 and the
        # new-table exemption applies table by table.
        tables = list(expression.find_all(exp.Table))
        if not tables:
            return [Operation(kind=DROP_KINDS[kind], span=span, raw=raw)]
        return [
            Operation(
                kind=DROP_KINDS[kind],
                span=span,
                raw=raw,
                table=table.name or None,
                schema=_schema(table),
            )
            for table in tables
        ]
    return [_other(span, raw, f"DROP {kind}" if kind else "DROP", None)]


def _multi_drop(statement: str, span: SourceSpan, raw: str) -> list[Operation]:
    """`DROP TABLE a, b` and `DROP TYPE a, b`, which sqlglot cannot parse, one op per name."""
    match = MULTI_DROP.match(" ".join(statement.split()))
    if match is None:
        return []
    kind = DROP_KINDS[match["kind"].upper()]
    return [
        Operation(
            kind=kind,
            span=span,
            raw=raw,
            table=_identifier(name.strip()),
            schema=_raw_schema(name.strip()),
        )
        for name in match["names"].split(",")
    ]


def _dml(expression: exp.Expression, span: SourceSpan, raw: str) -> list[Operation]:
    verbs = {exp.Insert: "insert", exp.Update: "update", exp.Delete: "delete"}
    verb = verbs[type(expression)]
    return [
        Operation(
            kind=OpKind.dml,
            span=span,
            raw=raw,
            table=_table(expression),
            details={"verb": verb},
        )
    ]


def _is_unmapped_alter_table(expression: exp.Expression) -> bool:
    """True for an ALTER TABLE that sqlglot could only keep as a raw command tail.

    A multi-action ALTER lands here, and it can carry a DROP COLUMN, a type
    change, or a SET NOT NULL. Dropping it silently would report the file as
    clean, so the caller raises MG000 instead.
    """
    if not isinstance(expression, exp.Command):
        return False
    if str(expression.this or "").upper() != "ALTER":
        return False
    return ALTER_TABLE_TAIL.match(_command_tail(expression)) is not None


def _has_raw_action_list(expression: exp.Expression) -> bool:
    """True for an ALTER TABLE whose later actions sqlglot kept in one raw command tail.

    `ALTER TABLE t DROP a, ADD b int` parses as a single DROP command carrying
    `a, ADD b int`, so the actions after the first would go unchecked.
    """
    if not isinstance(expression, exp.Alter):
        return False
    for action in expression.args.get("actions") or []:
        if isinstance(action, exp.Command):
            tail = _command_tail(action)
            if "," in tail and not _bare_drop_columns(tail):
                return True
    return False


def _alter_actions(
    statement: str, dialect: str, span: SourceSpan, raw: str
) -> tuple[list[Operation], bool] | None:
    """Check a multi-action ALTER TABLE one action at a time.

    sqlglot cannot parse many comma-separated ALTER TABLE forms as a whole, which would
    leave a DROP COLUMN or a SET NOT NULL among them unchecked. The actions are split
    on top-level commas and each is parsed as `ALTER TABLE <table> <action>`, so NOT
    VALID also stays with the action it belongs to. Returns the operations and whether
    any action still could not be mapped, or None when the statement does not split.
    """
    head = ALTER_TABLE_HEAD.match(statement)
    if head is None:
        return None
    actions = _top_level_parts(statement[head.end() :], dialect)
    if actions is None or len(actions) < 2:
        return None

    prefix = f"ALTER TABLE {head['if_exists'] or ''}{head['table']} "
    operations: list[Operation] = []
    unmapped = False
    for action in actions:
        if dialect == "mysql" and MYSQL_ALTER_OPTION.match(action):
            continue
        try:
            expression = _parse_one(prefix + action, dialect)
            mapped = _operations(expression, span, raw)
        except (SqlglotError, RecursionError):
            mapped = []
        if not mapped:
            unmapped = True
        operations.extend(mapped)
    return operations, unmapped


def _top_level_parts(text: str, dialect: str) -> list[str] | None:
    """`text` split on commas outside parentheses and brackets, each part stripped."""
    try:
        tokens = sqlglot.tokenize(text, read=dialect)
    except (SqlglotError, RecursionError):
        return None
    opening = {TokenType.L_PAREN, TokenType.L_BRACKET}
    closing = {TokenType.R_PAREN, TokenType.R_BRACKET}
    parts: list[str] = []
    depth = 0
    start = 0
    for token in tokens:
        if token.token_type in opening:
            depth += 1
        elif token.token_type in closing:
            depth -= 1
        elif token.token_type is TokenType.COMMA and depth == 0:
            parts.append(text[start : token.start].strip())
            start = token.end + 1
    parts.append(text[start:].strip())
    return parts if all(parts) else None


def _command_tail(expression: exp.Command) -> str:
    return " ".join(str(expression.args.get("expression") or "").split())


def _command(expression: exp.Command, span: SourceSpan, raw: str) -> list[Operation]:
    """Recover the ALTER and RENAME TABLE forms sqlglot does not model from the command tail."""
    command = str(expression.this or "").upper()
    tail = _command_tail(expression)
    if command == "RENAME":
        # The tail arrives as a string literal here, not as raw SQL text.
        node = expression.args.get("expression")
        text = node.name if isinstance(node, exp.Literal) else tail
        return _rename_tables(" ".join(text.split()), span, raw)
    if command != "ALTER":
        return []

    match = VALIDATE_CONSTRAINT.match(tail)
    if match:
        return [
            Operation(
                kind=OpKind.validate_constraint,
                span=span,
                raw=raw,
                table=_identifier(match["table"]),
                details={"constraint": _identifier(match["name"])},
                schema=_raw_schema(match["table"]),
            )
        ]

    match = UNNAMED_CHECK.match(tail)
    if match:
        check = _check_operation(
            span,
            raw,
            _identifier(match["table"]),
            None,
            _not_null_column(_parse_condition(match["body"])),
            bool(match["not_valid"]),
        )
        return [dataclasses.replace(check, schema=_raw_schema(match["table"]))]

    match = CONSTRAINT_USING_INDEX.match(tail)
    if match:
        return [
            Operation(
                kind=OpKind.add_unique_constraint,
                span=span,
                raw=raw,
                table=_identifier(match["table"]),
                schema=_raw_schema(match["table"]),
                details={
                    "using_index": True,
                    "primary_key": match["kind"].upper().startswith("PRIMARY"),
                },
            )
        ]
    return []


def _rename_tables(tail: str, span: SourceSpan, raw: str) -> list[Operation]:
    """One rename_table per `old TO new` pair of a `RENAME TABLE` statement."""
    keyword, _, pairs = tail.partition(" ")
    if keyword.upper() != "TABLE":
        return []
    operations = []
    for pair in pairs.split(","):
        match = RENAME_TABLE_PAIR.match(pair.strip())
        if match is None:
            return []
        operations.append(
            Operation(
                kind=OpKind.rename_table,
                span=span,
                raw=raw,
                table=_identifier(match["old"]),
                details={"new_name": _identifier(match["new"])},
                schema=_raw_schema(match["old"]),
            )
        )
    return operations


def _alter(expression: exp.Alter, span: SourceSpan, raw: str) -> list[Operation]:
    if str(expression.args.get("kind") or "").upper() == "INDEX":
        # ALTER INDEX renames an index or changes its storage. Queries never name an index,
        # so a rename does not break the previous release the way a table rename does, and
        # the index name must not be taken for a table name by the rules.
        return [_other(span, raw, "ALTER INDEX", None)]
    table = _table_of(expression.this)
    not_valid = bool(expression.args.get("not_valid"))
    operations: list[Operation] = []
    for action in expression.args.get("actions") or []:
        operations.extend(_action(action, span, raw, table, not_valid))
    return operations


def _action(
    action: exp.Expression,
    span: SourceSpan,
    raw: str,
    table: str | None,
    not_valid: bool,
) -> list[Operation]:
    if isinstance(action, exp.ColumnDef):
        return _add_column(action, span, raw, table)
    if isinstance(action, exp.AlterColumn):
        return [_alter_column(action, span, raw, table)]
    if isinstance(action, exp.ModifyColumn):
        return _modify_column(action, span, raw, table)
    if isinstance(action, exp.RenameColumn):
        return [
            Operation(
                kind=OpKind.rename_column,
                span=span,
                raw=raw,
                table=table,
                column=_name(action.this),
                details={"new_name": _name(action.args.get("to"))},
            )
        ]
    if isinstance(action, exp.AlterRename):
        return [
            Operation(
                kind=OpKind.rename_table,
                span=span,
                raw=raw,
                table=table,
                details={"new_name": _table_of(action.this)},
            )
        ]
    if isinstance(action, exp.AddConstraint):
        return _add_constraint(action, span, raw, table, not_valid)
    if isinstance(action, exp.Drop):
        kind = str(action.args.get("kind") or "").upper()
        if kind == "COLUMN":
            return [
                Operation(
                    kind=OpKind.drop_column,
                    span=span,
                    raw=raw,
                    table=table,
                    column=_name(action.this),
                )
            ]
        return [_other(span, raw, f"ALTER TABLE DROP {kind}".strip(), table)]
    if isinstance(action, exp.Command) and str(action.this or "").upper() == "DROP":
        columns = _bare_drop_columns(_command_tail(action))
        if columns:
            return [
                Operation(
                    kind=OpKind.drop_column,
                    span=span,
                    raw=raw,
                    table=table,
                    column=_identifier(column),
                )
                for column in columns
            ]
    return [_other(span, raw, "ALTER TABLE", table)]


def _bare_drop_columns(tail: str) -> list[str]:
    """Columns dropped by `DROP a` or `DROP a, DROP b` written without COLUMN, else [].

    Each later action has to be another DROP of a column: anything else in the list is
    left to the caller, which reports the statement as one it could not map.
    """
    columns: list[str] = []
    for index, part in enumerate(part.strip() for part in tail.split(",")):
        if index:
            head, _, part = part.partition(" ")
            if head.upper() != "DROP":
                return []
        if NON_COLUMN_DROP.match(part):
            return []
        match = BARE_DROP_COLUMN.match(part.strip())
        if match is None:
            return []
        columns.append(match["column"])
    return columns


def _add_column(
    action: exp.ColumnDef, span: SourceSpan, raw: str, table: str | None
) -> list[Operation]:
    """ADD COLUMN, plus a foreign key when the new column carries an inline REFERENCES.

    `ADD COLUMN user_id int REFERENCES users (id)` adds a foreign key in the same
    statement and validates it against every existing row. NOT VALID is only
    accepted on a table constraint, so the inline form can never skip that scan.
    The operation is emitted for every dialect; today only the Postgres rule MG006
    reads `add_foreign_key`.
    """
    column = _name(action.this)
    column_type = _type_name(action.args.get("kind"))
    default = _constraint_of(action, exp.DefaultColumnConstraint)
    details: dict[str, object] = {
        "type": column_type,
        "not_null": _is_not_null(action),
        "has_default": default is not None,
        "default_volatile": default is not None and _volatile(default.this),
    }
    per_row = _per_row_fill(action, column_type)
    if per_row is not None:
        details.update(has_default=True, default_volatile=True, fill=per_row)
    operations = [
        Operation(
            kind=OpKind.add_column,
            span=span,
            raw=raw,
            table=table,
            column=column,
            details=details,
        )
    ]
    if _constraint_of(action, exp.Reference) is not None:
        operations.append(
            Operation(
                kind=OpKind.add_foreign_key,
                span=span,
                raw=raw,
                table=table,
                column=column,
                details={"not_valid": False, "inline": True},
            )
        )
    return operations


def _per_row_fill(action: exp.ColumnDef, column_type: str | None) -> str | None:
    """How a new column gets a value computed for each existing row, or None.

    serial types are DEFAULT nextval(...), identity columns draw from a sequence, and a
    STORED generated column evaluates its expression per row: all three rewrite the
    table on every Postgres version. sqlglot reads GENERATED ALWAYS AS (expr) without
    STORED, a virtual column on PostgreSQL 18, as an identity constraint carrying the
    expression; that form is computed on read and fills nothing.
    """
    if column_type in SERIAL_TYPES:
        return "serial"
    identity = _constraint_of(action, exp.GeneratedAsIdentityColumnConstraint)
    if identity is not None and identity.args.get("expression") is None:
        return "identity"
    if _constraint_of(action, exp.ComputedColumnConstraint) is not None:
        return "generated"
    return None


def _alter_column(
    action: exp.AlterColumn, span: SourceSpan, raw: str, table: str | None
) -> Operation:
    column = _name(action.this)
    dtype = action.args.get("dtype")
    if dtype is not None:
        return Operation(
            kind=OpKind.alter_column_type,
            span=span,
            raw=raw,
            table=table,
            column=column,
            details={"new_type": _type_name(dtype), "old_type": None},
        )
    if action.args.get("allow_null") is False:
        return Operation(kind=OpKind.set_not_null, span=span, raw=raw, table=table, column=column)
    return _other(span, raw, "ALTER TABLE ALTER COLUMN", table)


def _modify_column(
    action: exp.ModifyColumn, span: SourceSpan, raw: str, table: str | None
) -> list[Operation]:
    """MySQL MODIFY/CHANGE: always a type change, plus a rename when CHANGE renames."""
    definition = action.this
    if not isinstance(definition, exp.ColumnDef):
        return [_other(span, raw, "ALTER TABLE MODIFY", table)]

    column = _name(definition.this)
    previous = _name(action.args.get("rename_from"))
    dtype = definition.args.get("kind")
    operations: list[Operation] = []

    if previous is not None and previous != column:
        operations.append(
            Operation(
                kind=OpKind.rename_column,
                span=span,
                raw=raw,
                table=table,
                column=previous,
                details={"new_name": column},
            )
        )

    if isinstance(dtype, exp.DataType) and dtype.this is exp.DataType.Type.ENUM:
        operations.append(
            Operation(kind=OpKind.redefine_enum, span=span, raw=raw, table=table, column=column)
        )
    else:
        operations.append(
            Operation(
                kind=OpKind.alter_column_type,
                span=span,
                raw=raw,
                table=table,
                column=column,
                details={"new_type": _type_name(dtype), "old_type": None},
            )
        )
    return operations


def _add_constraint(
    action: exp.AddConstraint,
    span: SourceSpan,
    raw: str,
    table: str | None,
    not_valid: bool,
) -> list[Operation]:
    operations: list[Operation] = []
    for entry in action.args.get("expressions") or []:
        name = _name(entry.this) if isinstance(entry, exp.Constraint) else None
        body = entry.expressions if isinstance(entry, exp.Constraint) else [entry]
        for node in body:
            operations.append(_constraint_operation(node, span, raw, table, name, not_valid))
    return operations


def _constraint_operation(
    node: exp.Expression,
    span: SourceSpan,
    raw: str,
    table: str | None,
    name: str | None,
    not_valid: bool,
) -> Operation:
    if isinstance(node, exp.ForeignKey):
        return Operation(
            kind=OpKind.add_foreign_key,
            span=span,
            raw=raw,
            table=table,
            details={"not_valid": not_valid},
        )
    if isinstance(node, (exp.UniqueColumnConstraint, exp.PrimaryKey)):
        return Operation(
            kind=OpKind.add_unique_constraint,
            span=span,
            raw=raw,
            table=table,
            details={"using_index": False, "primary_key": isinstance(node, exp.PrimaryKey)},
        )
    if isinstance(node, exp.CheckColumnConstraint):
        return _check_operation(span, raw, table, name, _not_null_column(node.this), not_valid)
    return _other(span, raw, "ALTER TABLE ADD CONSTRAINT", table)


def _check_operation(
    span: SourceSpan,
    raw: str,
    table: str | None,
    name: str | None,
    column: str | None,
    not_valid: bool,
) -> Operation:
    """A CHECK added NOT VALID (no scan), or validated at once (scan under the lock)."""
    return Operation(
        kind=OpKind.add_check_not_valid if not_valid else OpKind.add_check_constraint,
        span=span,
        raw=raw,
        table=table,
        column=column,
        details={"constraint": name},
    )


def _parse_condition(text: str) -> exp.Expression | None:
    try:
        return _parse_one(text)
    except (SqlglotError, RecursionError):
        return None


def _not_null_column(body: exp.Expression | None) -> str | None:
    """The column of a CHECK (col IS NOT NULL) body, or None for any other check."""
    if isinstance(body, exp.Paren):
        body = body.this
    if (
        isinstance(body, exp.Is)
        and body.args.get("negate")
        and isinstance(body.expression, exp.Null)
        and isinstance(body.this, exp.Column)
    ):
        return body.this.name or None
    return None


def _other(span: SourceSpan, raw: str, statement_type: str, table: str | None) -> Operation:
    return Operation(
        kind=OpKind.other_ddl,
        span=span,
        raw=raw,
        table=table,
        details={"statement_type": statement_type},
    )


def _is_not_null(definition: exp.ColumnDef) -> bool:
    constraint = _constraint_of(definition, exp.NotNullColumnConstraint)
    return constraint is not None and not constraint.args.get("allow_null")


def _constraint_of(definition: exp.ColumnDef, kind: type[exp.Expression]) -> exp.Expression | None:
    for constraint in definition.args.get("constraints") or []:
        if isinstance(constraint.kind, kind):
            return constraint.kind
    return None


def _volatile(default: exp.Expression | None) -> bool:
    if default is None:
        return False
    return not all(_non_volatile_node(node) for node in default.walk())


def _non_volatile_node(node: exp.Expression) -> bool:
    if isinstance(node, CONSTANT_NODES + STABLE_TIME_NODES):
        return True
    # The unit of an interval literal (`'30 days'` is the literal, DAY a Var), and the name of
    # a user-defined type in a cast such as `'active'::status`: neither is evaluated.
    if isinstance(node, exp.Var) and isinstance(node.parent, exp.Interval):
        return True
    if isinstance(node, exp.Identifier) and isinstance(node.parent, exp.DataType):
        return True
    return isinstance(node, exp.Anonymous) and node.name.casefold() in STABLE_TIME_FUNCTIONS


def _type_name(dtype: exp.Expression | None) -> str | None:
    if dtype is None:
        return None
    return dtype.sql().lower() or None


def _table(expression: exp.Expression) -> str | None:
    table = expression.find(exp.Table)
    return table.name if table is not None else None


def _table_of(node: exp.Expression | None) -> str | None:
    if node is None:
        return None
    return node.name or None


def _schema(node: exp.Expression | None) -> str | None:
    """The schema a table node is qualified with, or None for an unqualified name."""
    if isinstance(node, exp.Schema):
        node = node.this
    if isinstance(node, exp.Table):
        return node.db or None
    return None


def _raw_schema(text: str) -> str | None:
    """The schema part of a raw `schema.table` identifier, with quoting removed."""
    parts = text.split(".")
    if len(parts) < 2:
        return None
    return parts[-2].strip('"`') or None


def _identifier(text: str) -> str | None:
    """Last dotted part of a raw identifier, with quoting removed."""
    name = text.split(".")[-1].strip('"`')
    return name or None


def _name(node: exp.Expression | None) -> str | None:
    return node.name if node is not None and node.name else None
