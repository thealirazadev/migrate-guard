"""Laravel migration extraction via bounded regexes.

The Laravel extractor uses regexes to identify schema builder calls
without parsing PHP, avoiding a heavy PHP parser dependency. Calls the
SQL extractor for DB::statement and DB::unprepared raw SQL literals.
Unrecognized calls are skipped silently; recognized calls with
unextractable arguments produce MG000.

Comments and string contents are masked before regex matching, so a
`Schema::drop` inside a string or a comment is never mistaken for a call.
Masking keeps every offset and newline in place: a position in the masked
text is the same position in the original, which is how line numbers stay
right and how string arguments (table names, raw SQL) are read back from the
original text.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable
from dataclasses import dataclass

from ..ir import Finding, Operation, OpKind, SourceSpan, excerpt
from ..rules import mg000
from . import ExtractionResult
from .sql import extract as extract_sql

# `Schema::connection('pgsql')->table(...)` targets the same builder as `Schema::table(...)`.
_SCHEMA = r"Schema::(?:connection\s*\([^()\n]{0,200}\)\s*->\s*)?"
SCHEMA_DROP = re.compile(_SCHEMA + r"(drop|dropIfExists)\s*\(", re.IGNORECASE)
SCHEMA_TABLE = re.compile(_SCHEMA + r"table\s*\(", re.IGNORECASE)
SCHEMA_CREATE = re.compile(_SCHEMA + r"create\s*\(", re.IGNORECASE)
SCHEMA_RENAME = re.compile(_SCHEMA + r"rename\s*\(", re.IGNORECASE)
SCHEMA_DROP_COLUMNS = re.compile(_SCHEMA + r"dropColumns\s*\(", re.IGNORECASE)
DB_STATEMENT = re.compile(r"DB::(statement|unprepared)\s*\(", re.IGNORECASE)
DB_TABLE = re.compile(r"DB::(?:connection\s*\([^()\n]{0,200}\)\s*->\s*)?table\s*\(", re.IGNORECASE)
TRUNCATE_CALL = re.compile(r"\s*->\s*truncate\s*\(", re.IGNORECASE)
# Column-level operations inside Schema::table closures
DROP_COLUMN = re.compile(r"->\s*dropColumn\s*\(", re.IGNORECASE)
# Blueprint helpers that drop columns they name themselves.
DROP_HELPER = re.compile(
    r"->\s*(dropTimestamps(?:Tz)?|dropSoftDeletes(?:Tz)?|dropRememberToken|dropMorphs"
    r"|dropConstrainedForeignId(?:For)?)\s*\(",
    re.IGNORECASE,
)
RENAME_COLUMN = re.compile(r"->\s*renameColumn\s*\(", re.IGNORECASE)
# `$table->rename('new')` inside Schema::table renames the table itself.
RENAME_TABLE = re.compile(r"->\s*rename\s*\(", re.IGNORECASE)
CREATE_INDEX = re.compile(r"->\s*(index|unique)\s*\(", re.IGNORECASE)
# `$table->primary(...)`, or `->primary()` chained on a new column: ADD PRIMARY KEY.
ADD_PRIMARY = re.compile(r"->\s*primary\s*\(", re.IGNORECASE)
# A Blueprint statement: `$table->method(...)` right after `{` or `;`, then its chain.
BLUEPRINT_STATEMENT = re.compile(r"(?<=[{;])(\s*)\$\w+\s*(?=->)")
# The body of an arrow function closure, `fn ($table) => $table->...`, is one chain.
ARROW_BODY = re.compile(r"(\s*)\$\w+\s*(?=->)")
CHAINED_CALL = re.compile(r"\s*->\s*(\w+)\s*\(")
PAREN = re.compile(r"[()]")
# An SQL expression rather than a PHP value: Laravel sends it verbatim as the DEFAULT.
SQL_EXPRESSION = re.compile(r"\bDB\s*::\s*raw\b|\bExpression\b", re.IGNORECASE)

# Blueprint methods that add one column named by their first argument. Laravel makes
# every column NOT NULL unless `->nullable()` is chained.
# Matched lowercased, as PHP method names are case-insensitive.
# fmt: off
COLUMN_TYPES = frozenset((
    "biginteger", "binary", "boolean", "char", "date", "datetime", "datetimetz", "decimal",
    "double", "enum", "float", "foreignid", "foreignidfor", "foreignulid", "foreignuuid",
    "geography", "geometry", "integer", "ipaddress", "json", "jsonb", "longtext",
    "macaddress", "mediuminteger", "mediumtext", "set", "smallinteger", "string", "text",
    "time", "timetz", "timestamp", "timestamptz", "tinyinteger", "tinytext", "ulid",
    "unsignedbiginteger", "unsigneddecimal", "unsignedinteger", "unsignedmediuminteger",
    "unsignedsmallinteger", "unsignedtinyinteger", "uuid", "vector", "year",
))
# Auto-increment columns: the sequence default is evaluated per row, so adding one to an
# existing table rewrites it, exactly like ADD COLUMN ... DEFAULT nextval(...).
INCREMENT_TYPES = frozenset((
    "id", "bigincrements", "increments", "mediumincrements", "smallincrements",
    "tinyincrements",
))
# fmt: on
# Helpers that add fixed, always nullable columns.
NULLABLE_HELPERS = {
    "timestamps": ("created_at", "updated_at"),
    "timestampstz": ("created_at", "updated_at"),
    "nullabletimestamps": ("created_at", "updated_at"),
    "softdeletes": ("deleted_at",),
    "softdeletestz": ("deleted_at",),
    "remembertoken": ("remember_token",),
}
# `morphs('taggable')` adds taggable_type and taggable_id plus an index on the pair.
MORPHS = frozenset(("morphs", "uuidmorphs", "ulidmorphs", "numericmorphs"))
NULLABLE_MORPHS = frozenset(("nullablemorphs", "nullableuuidmorphs", "nullableulidmorphs"))

UP_METHOD = re.compile(r"function\s+up\s*\(")
BRACE = re.compile(r"[{}]")
NEWLINE = re.compile(r"\n")
NOT_NEWLINE = re.compile(r"[^\n]")

# One alternation over everything that is not code. The string branches use the
# unrolled-loop form so a megabyte-long literal is matched in linear time. `#[` opens a
# PHP 8 attribute, not a comment.
_NOT_CODE = re.compile(
    r"""
      (?P<line_comment>//[^\n]*|\#(?!\[)[^\n]*)
    | (?P<block_comment>/\*.*?(?:\*/|\Z))
    | (?P<heredoc><<<[ \t]*(?P<quote>['"]?)(?P<label>[A-Za-z_]\w*)(?P=quote)[ \t]*\n
        .*?(?:\n[ \t]*(?P=label)\b|\Z))
    | (?P<single>'[^'\\]*(?:\\.[^'\\]*)*(?:'|\Z))
    | (?P<double>"[^"\\]*(?:\\.[^"\\]*)*(?:"|\Z))
    | (?P<backtick>`[^`\\]*(?:\\.[^`\\]*)*(?:`|\Z))
    """,
    re.DOTALL | re.VERBOSE,
)
_INTERPOLATION = re.compile(r"(?<!\\)\$[A-Za-z_{]|\{\$")
_SINGLE_ESCAPE = re.compile(r"\\([\\'])")
_DOUBLE_ESCAPE = re.compile(r"\\([nrtvef\\$\"])")
_DOUBLE_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "e": "\x1b",
    "f": "\f",
    "\\": "\\",
    "$": "$",
    '"': '"',
}

SpanAt = Callable[[int], SourceSpan]


@dataclass(frozen=True, slots=True)
class _Literal:
    """A PHP string token; `value` is its decoded text when it is a plain constant, else None.

    `content_start` is where the text itself begins: the opening quote for a quoted
    string, the line after `<<<LABEL` for a heredoc or nowdoc.
    """

    start: int
    end: int
    value: str | None
    content_start: int


class _Source:
    """The original text, its masked twin, and the string tokens found while masking."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.literals: dict[int, _Literal] = {}
        self.masked = _only_up_method(_NOT_CODE.sub(self._mask, text))
        self._line_starts = [0] + [match.end() for match in NEWLINE.finditer(text)]

    def _mask(self, match: re.Match[str]) -> str:
        token = match.group(0)
        kind = match.lastgroup
        if kind in ("line_comment", "block_comment"):
            return _blank(token)
        if kind == "heredoc":
            self.literals[match.start()] = _heredoc(match)
            return "<<<" + _blank(token[3:])
        self.literals[match.start()] = _quoted(match.start(), token, kind)
        # The opening quote stays so a call's argument can be found at this offset.
        return token[0] + _blank(token[1:])

    def line(self, offset: int) -> int:
        return bisect.bisect_right(self._line_starts, offset)

    def raw_line(self, offset: int) -> str:
        start = self._line_starts[self.line(offset) - 1]
        end = self.text.find("\n", start)
        return excerpt(self.text[start : end if end != -1 else len(self.text)])

    def skip_space(self, offset: int) -> int:
        while offset < len(self.masked) and self.masked[offset] in " \t\r\n":
            offset += 1
        return offset

    def char(self, offset: int) -> str:
        return self.masked[offset] if offset < len(self.masked) else ""

    def arguments(self, offset: int, limit: int) -> list[_Literal | None]:
        """Up to `limit` leading call arguments, reading from just after `(`.

        Each is the string literal it consists of, or None when it is anything else
        (a variable, a concatenation, a closure, an array).
        """
        found: list[_Literal | None] = []
        while len(found) < limit:
            offset, argument = self._argument(offset)
            found.append(argument)
            offset = self.skip_space(offset)
            if self.char(offset) != ",":
                break
            offset += 1
        return found

    def string_list(self, offset: int) -> list[str] | None:
        """`'a'`, `'a', 'b'` or `['a', 'b']` call arguments as names; None if any is dynamic."""
        offset = self.skip_space(offset)
        closer = ")"
        if self.char(offset) == "[":
            closer = "]"
            offset += 1
        names: list[str] = []
        while True:
            offset = self.skip_space(offset)
            if self.char(offset) == closer:
                break
            offset, argument = self._argument(offset)
            if argument is None or not argument.value:
                return None
            names.append(argument.value)
            offset = self.skip_space(offset)
            if self.char(offset) == ",":
                offset += 1
            elif self.char(offset) != closer:
                return None
        return names or None

    def _argument(self, offset: int) -> tuple[int, _Literal | None]:
        offset = self.skip_space(offset)
        literal = self.literals.get(offset)
        if literal is None:
            return offset, None
        after = self.skip_space(literal.end)
        if self.char(after) not in (",", ")", "]"):
            return literal.end, None  # concatenation or a method call on the string
        return literal.end, literal


def extract(path: str, text: str, dialect: str) -> ExtractionResult:
    """Map one Laravel migration file to operations plus MG000 diagnostics."""
    source = _Source(text)
    masked = source.masked

    # (offset, operation) pairs, sorted at the end so rules that look back at earlier
    # operations in the file (MG001's NOT VALID check, MG009) see true file order.
    found: list[tuple[int, Operation]] = []
    diagnostics: list[Finding] = []
    statements = 0

    def span_at(offset: int) -> SourceSpan:
        return SourceSpan(file=path, line=source.line(offset))

    def table_operation(
        offset: int, kind: OpKind, table: str | None, **details: object
    ) -> tuple[int, Operation]:
        return offset, Operation(
            kind=kind,
            span=span_at(offset),
            raw=source.raw_line(offset),
            table=table,
            details=dict(details),
            schema=_schema_of(table),
        )

    for match in SCHEMA_DROP.finditer(masked):
        statements += 1
        (table,) = _names(source.arguments(match.end(), limit=1), 1)
        found.append(table_operation(match.start(), OpKind.drop_table, table))

    for match in SCHEMA_CREATE.finditer(masked):
        statements += 1
        (table,) = _names(source.arguments(match.end(), limit=1), 1)
        found.append(table_operation(match.start(), OpKind.create_table, table))

    for match in SCHEMA_RENAME.finditer(masked):
        statements += 1
        table, new_name = _names(source.arguments(match.end(), limit=2), 2)
        found.append(table_operation(match.start(), OpKind.rename_table, table, new_name=new_name))

    for match in SCHEMA_DROP_COLUMNS.finditer(masked):
        # Schema::dropColumns('users', ['a', 'b']) drops columns with no closure at all.
        statements += 1
        first = source.arguments(match.end(), limit=1)[0]
        (table,) = _names([first], 1)
        after = source.skip_space(first.end) if first is not None else -1
        columns = None
        if after != -1 and source.char(after) == ",":
            columns = source.string_list(after + 1)
        for column in columns or [None]:
            found.append(
                (
                    match.start(),
                    Operation(
                        kind=OpKind.drop_column,
                        span=span_at(match.start()),
                        raw=source.raw_line(match.start()),
                        table=table,
                        column=column,
                        schema=_schema_of(table),
                    ),
                )
            )

    for match in SCHEMA_TABLE.finditer(masked):
        statements += 1
        (table,) = _names(source.arguments(match.end(), limit=1), 1)
        # The closure is looked for only inside this call, so a closure written as an
        # arrow function never borrows the body of the next Schema::table in the file.
        call_end = _find_matching_paren(masked, match.end() - 1, len(masked))
        if call_end == -1:
            continue
        closure_start = masked.find("{", match.end(), call_end)
        if closure_start != -1:
            closure_end = _find_matching_brace(masked, closure_start)
            if closure_end == -1 or closure_end > call_end:
                continue
            found.extend(
                _closure_operations(source, closure_start, closure_end, table, span_at, dialect)
            )
            continue
        arrow = masked.find("=>", match.end(), call_end)
        if arrow != -1:
            found.extend(
                _closure_operations(
                    source, arrow + 1, call_end, table, span_at, dialect, arrow=True
                )
            )

    for match in DB_TABLE.finditer(masked):
        # DB::table('sessions')->truncate() empties the table like TRUNCATE in SQL.
        call_end = _find_matching_paren(masked, match.end() - 1, len(masked))
        if call_end == -1 or TRUNCATE_CALL.match(masked, call_end + 1) is None:
            continue
        statements += 1
        (table,) = _names(source.arguments(match.end(), limit=1), 1)
        found.append(
            table_operation(match.start(), OpKind.other_ddl, table, statement_type="TRUNCATE")
        )

    for match in DB_STATEMENT.finditer(masked):
        literal = source.arguments(match.end(), limit=1)[0]
        if literal is None or literal.value is None:
            statements += 1
            diagnostics.append(
                mg000.diagnostic(
                    span_at(match.start()),
                    source.raw_line(match.start()),
                    f"DB::{match.group(1)} has a variable or complex argument; "
                    "migrate-guard could not analyze it.",
                )
            )
            continue
        result = extract_sql(
            path, literal.value, dialect, first_line=source.line(literal.content_start)
        )
        statements += result.statement_count
        found.extend((match.start(), op) for op in result.operations)
        diagnostics.extend(result.diagnostics)

    found.sort(key=lambda pair: (pair[1].span.line, pair[0]))
    return ExtractionResult(
        operations=tuple(op for _, op in found),
        diagnostics=tuple(diagnostics),
        statement_count=statements,
    )


def _helper_dropped_columns(source: _Source, offset: int, helper: str) -> list[str | None]:
    """The columns a drop helper removes; None stands for one whose name is not literal."""
    helper = helper.lower()
    if helper.startswith("droptimestamps"):
        return ["created_at", "updated_at"]
    if helper == "dropremembertoken":
        return ["remember_token"]
    (name,) = _names(source.arguments(offset, limit=1), 1)
    if helper.startswith("dropsoftdeletes"):
        empty = source.char(source.skip_space(offset)) == ")"
        return ["deleted_at" if empty else name]
    if helper == "dropmorphs":
        return [f"{name}_type", f"{name}_id"] if name else [None]
    if helper == "dropconstrainedforeignid":
        return [name]
    return [None]


def _schema_of(table: str | None) -> str | None:
    """`archive` for `Schema::table('archive.orders', ...)`: Laravel reads the part before
    the last dot as the schema, so the table name is kept as written."""
    if table is None or "." not in table:
        return None
    return table.rsplit(".", 1)[0] or None


def _closure_operations(
    source: _Source,
    start: int,
    end: int,
    table: str | None,
    span_at: SpanAt,
    dialect: str,
    arrow: bool = False,
) -> list[tuple[int, Operation]]:
    """Column operations inside one `Schema::table` closure, all on `table`.

    `start` is the closure's `{`, or for an arrow function the `>` of its `=>`, whose
    body is a single chain rather than statements.
    """
    closure = source.masked[start : end + 1]
    found: list[tuple[int, Operation]] = []

    def operation(offset: int, kind: OpKind, column: str | None, **details: object) -> None:
        found.append(
            (
                offset,
                Operation(
                    kind=kind,
                    span=span_at(offset),
                    raw=source.raw_line(offset),
                    table=table,
                    column=column,
                    details=dict(details),
                    schema=_schema_of(table),
                ),
            )
        )

    for match in DROP_COLUMN.finditer(closure):
        columns: list[str | None] = list(source.string_list(start + match.end()) or [None])
        for column in columns:
            operation(start + match.start(), OpKind.drop_column, column)

    for match in DROP_HELPER.finditer(closure):
        for column in _helper_dropped_columns(source, start + match.end(), match.group(1)):
            operation(start + match.start(), OpKind.drop_column, column)

    for match in RENAME_COLUMN.finditer(closure):
        column, new_name = _names(source.arguments(start + match.end(), limit=2), 2)
        operation(start + match.start(), OpKind.rename_column, column, new_name=new_name)

    for match in RENAME_TABLE.finditer(closure):
        (new_name,) = _names(source.arguments(start + match.end(), limit=1), 1)
        operation(start + match.start(), OpKind.rename_table, None, new_name=new_name)

    for match in CREATE_INDEX.finditer(closure):
        operation(
            start + match.start(),
            OpKind.create_index,
            None,
            unique=match.group(1).lower() == "unique",
            concurrent=False,
        )

    for match in ADD_PRIMARY.finditer(closure):
        operation(
            start + match.start(),
            OpKind.add_unique_constraint,
            None,
            using_index=False,
            primary_key=True,
        )

    heads = (
        [match for match in [ARROW_BODY.match(closure, 1)] if match is not None]
        if arrow
        else list(BLUEPRINT_STATEMENT.finditer(closure))
    )
    for match in heads:
        offset = start + match.end(1)
        calls = _call_chain(source, start + match.end(), end)
        for kind, column, details in _blueprint_command(source, calls, dialect):
            operation(offset, kind, column, **details)
    return found


@dataclass(frozen=True, slots=True)
class _Call:
    """One `->name(...)` link of a Blueprint chain; `arguments` starts just after `(`."""

    name: str
    arguments: int
    closing: int


def _call_chain(source: _Source, offset: int, limit: int) -> list[_Call]:
    """The `->name(...)` calls chained from `offset`, stopping at anything else."""
    calls: list[_Call] = []
    while offset < limit:
        match = CHAINED_CALL.match(source.masked, offset, limit)
        if match is None:
            break
        closing = _find_matching_paren(source.masked, match.end() - 1, limit)
        if closing == -1:
            break
        calls.append(_Call(name=match.group(1).lower(), arguments=match.end(), closing=closing))
        offset = closing + 1
    return calls


BlueprintOp = tuple[OpKind, str | None, dict[str, object]]


def _blueprint_command(source: _Source, calls: list[_Call], dialect: str) -> list[BlueprintOp]:
    """Column adds, `->change()` and foreign keys expressed by one Blueprint chain.

    dropColumn, renameColumn and index calls are matched on their own above, so a chain
    that starts with anything this does not know adds nothing here.
    """
    if not calls:
        return []
    head, modifiers = calls[0], {call.name: call for call in calls[1:]}
    (column,) = _names(source.arguments(head.arguments, limit=1), 1)

    if head.name == "foreign":
        columns = source.string_list(head.arguments) or [None]
        return [(OpKind.add_foreign_key, columns[0], {"not_valid": False})]

    if head.name in NULLABLE_HELPERS:
        if head.name.startswith("softdeletes") and column:
            names: tuple[str, ...] = (column,)
        else:
            names = NULLABLE_HELPERS[head.name]
        return [(OpKind.add_column, name, _column_details(head.name, False)) for name in names]

    if head.name in MORPHS or head.name in NULLABLE_MORPHS:
        details = _column_details(head.name, head.name in MORPHS)
        ops: list[BlueprintOp] = [
            (OpKind.add_column, f"{column}_{suffix}" if column else None, dict(details))
            for suffix in ("type", "id")
        ]
        ops.append((OpKind.create_index, None, {"unique": False, "concurrent": False}))
        return ops

    increments = head.name in INCREMENT_TYPES or "autoincrement" in modifiers
    if head.name not in COLUMN_TYPES and not increments:
        return []
    if head.name == "id" and column is None:
        column = "id"

    if "change" in modifiers:
        return [_column_change(source, head, modifiers, column, dialect)]

    details = _column_details(head.name, _not_null(source, modifiers.get("nullable")))
    default = modifiers.get("default")
    if increments:
        details.update(has_default=True, default_volatile=True, fill="serial")
    elif "storedas" in modifiers:
        # GENERATED ALWAYS AS (...) STORED computes a value for every existing row.
        details.update(has_default=True, default_volatile=True, fill="generated")
    elif "generatedas" in modifiers:
        # Postgres GENERATED ... AS IDENTITY draws a sequence value for every row.
        details.update(has_default=True, default_volatile=True, fill="identity")
    elif "virtualas" in modifiers:
        # Computed on read: existing rows are not touched and never lack a value.
        details.update(has_default=True, default_volatile=False)
    elif "usecurrent" in modifiers:
        # CURRENT_TIMESTAMP is STABLE, not volatile, so on Postgres 11+ the default is
        # stored once instead of rewriting the table. The SQL extractor reads the same
        # DEFAULT CURRENT_TIMESTAMP that way, and the two must agree so the same change
        # gets the same codes in every format.
        details.update(has_default=True, default_volatile=False)
    elif default is not None:
        expression = source.masked[default.arguments : default.closing]
        volatile = SQL_EXPRESSION.search(expression) is not None
        details.update(has_default=True, default_volatile=volatile)

    ops = [(OpKind.add_column, column, details)]
    if "constrained" in modifiers or "references" in modifiers:
        ops.append((OpKind.add_foreign_key, column, {"not_valid": False}))
    return ops


def _column_change(
    source: _Source, head: _Call, modifiers: dict[str, _Call], column: str | None, dialect: str
) -> BlueprintOp:
    """`->change()`, mapped the way the SQL extractor maps what Laravel compiles it to.

    On MySQL it is a MODIFY, so a table copy (or an enum redefinition); on Postgres a bare
    `->nullable(false)->change()` is a SET NOT NULL and anything else a type change. The
    old definition is not in this file, so no widening can be proven safe.
    """
    if dialect == "mysql" and head.name == "enum":
        return (OpKind.redefine_enum, column, {})
    nullable = modifiers.get("nullable")
    if dialect == "postgres" and nullable is not None and _not_null(source, nullable):
        return (OpKind.set_not_null, column, {})
    return (OpKind.alter_column_type, column, {"new_type": head.name, "old_type": None})


def _column_details(column_type: str, not_null: bool) -> dict[str, object]:
    return {
        "type": column_type,
        "not_null": not_null,
        "has_default": False,
        "default_volatile": False,
    }


def _not_null(source: _Source, nullable: _Call | None) -> bool:
    """Laravel columns are NOT NULL unless `->nullable()` (or `nullable(true)`) is chained."""
    if nullable is None:
        return True
    argument = source.masked[nullable.arguments : nullable.closing].strip().lower()
    return argument == "false"


def _find_matching_paren(masked: str, start: int, limit: int) -> int:
    """The offset of the `)` closing the `(` at `start`; strings are already masked out."""
    depth = 0
    for match in PAREN.finditer(masked, start, limit):
        depth += 1 if match.group(0) == "(" else -1
        if depth == 0:
            return match.start()
    return -1


def _names(arguments: list[_Literal | None], count: int) -> list[str | None]:
    """The first `count` arguments as plain names; a dynamic or missing one is None."""
    padded = [*arguments, *([None] * count)][:count]
    return [literal.value if literal is not None and literal.value else None for literal in padded]


def _only_up_method(masked: str) -> str:
    """Blank everything outside `up()`, keeping offsets and newlines so lines stay right.

    `down()` runs only on rollback, never on deploy, so its `Schema::dropIfExists` (present in
    every create-table migration) is not a deploy-time drop. Files without an `up()` method
    (unusual layouts) are scanned whole.
    """
    match = UP_METHOD.search(masked)
    if match is None:
        return masked
    start = masked.find("{", match.end())
    end = _find_matching_brace(masked, start) if start != -1 else -1
    if end == -1:
        return masked
    return _blank(masked[:start]) + masked[start : end + 1] + _blank(masked[end + 1 :])


def _blank(segment: str) -> str:
    """Spaces for every character but newlines, so offsets and line numbers survive."""
    return NOT_NEWLINE.sub(" ", segment)


def _quoted(start: int, token: str, kind: str | None) -> _Literal:
    end = start + len(token)
    terminated = len(token) >= 2 and token[-1] == token[0]
    if kind == "backtick" or not terminated:
        return _Literal(start=start, end=end, value=None, content_start=start)
    body = token[1:-1]
    value = _SINGLE_ESCAPE.sub(r"\1", body) if kind == "single" else _decode_double(body)
    return _Literal(start=start, end=end, value=value, content_start=start)


def _heredoc(match: re.Match[str]) -> _Literal:
    """A heredoc or nowdoc, with the closing marker's indentation removed (PHP 7.3+)."""
    token = match.group(0)
    start, end = match.start(), match.end()
    content_start = start + token.index("\n") + 1
    closing = re.search(rf"\n([ \t]*){re.escape(match.group('label'))}\Z", token)
    if closing is None:
        return _Literal(start=start, end=end, value=None, content_start=content_start)
    indent = closing.group(1)
    lines = token[content_start - start : closing.start()].split("\n")
    if any(line.strip() and not line.startswith(indent) for line in lines):
        return _Literal(start=start, end=end, value=None, content_start=content_start)
    body = "\n".join(line[len(indent) :] for line in lines)
    value = body if match.group("quote") == "'" else _decode_double(body)
    return _Literal(start=start, end=end, value=value, content_start=content_start)


def _decode_double(body: str) -> str | None:
    """A double-quoted or heredoc body, or None when it interpolates a variable."""
    if _INTERPOLATION.search(body):
        return None
    return _DOUBLE_ESCAPE.sub(lambda escape: _DOUBLE_ESCAPES[escape.group(1)], body)


def _find_matching_brace(masked: str, start: int) -> int:
    """The offset of the brace closing the one at `start`; strings are already masked out."""
    if start >= len(masked) or masked[start] != "{":
        return -1
    depth = 0
    for match in BRACE.finditer(masked, start):
        depth += 1 if match.group(0) == "{" else -1
        if depth == 0:
            return match.start()
    return -1
