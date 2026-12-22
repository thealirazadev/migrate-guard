# Changelog

## Unreleased

### Added
- The `check` command exits with codes that map to the lint result.
- The `rules` and `explain` commands were added.
- The text reporter prints a verdict line.
- Rule MG009 flags mixed DDL and DML on MySQL.
- Rule MG008 flags enum value removal.
- Rule MG007 flags unique constraints added without a concurrent index.
- Rule MG006 flags foreign keys added without NOT VALID.
- Rule MG005 flags renames of columns and tables.
- Rule MG004 flags dropped columns and tables.
- Rule MG003 flags NOT NULL columns added without a default.
- Rule MG002 flags index creation without CONCURRENTLY.
- Rule MG001 detects table rewrites and lock-taking ALTER statements.
- The SQL extractor covers the full set of supported operations.
- Laravel and Django migration files are extracted and linted.
- Migration files are discovered from the configured paths, with PHP and Python formats wired in.
- `--format json` and `--format github` reporters, and `--fail-on` as a flag.
- `--diff-base REF` lints only migration files changed since the merge base with REF.
- Laravel `DB::statement` SQL, column adds, `->change()` and foreign keys are checked.
- Django `RunSQL` statements are checked at their file lines.

### Fixed
- The new-table exemption also covered statements before the `CREATE TABLE`, so dropping or
  renaming a live table and then recreating it (`DROP TABLE orders; CREATE TABLE orders ...`)
  reported nothing. Only statements after the CREATE are exempt now.
- Inline allow comments, config `[[allow]]` entries and the `ignore` list are applied; before,
  they were validated but every finding still gated. Malformed inline allows exit 2, and allows
  that match nothing print a warning.
- Rule codes in `ignore` and `[[allow]]` must exist, so a typo is rejected.
- The MG002 message explains why `atomic = False` is needed for concurrent index creation.
- Migrations package `__init__` files are skipped during discovery.
- Django operations get their default table and field names.
- Laravel linting covers only `up()`, so rollback drops in `down()` are not reported.
- Black was upgraded to patch security advisories.
- Seed data no longer silences MG009 for the rest of the file.
- Every parser failure is contained to the file that caused it.
- Unmapped ALTER TABLE statements are reported as MG000.
- The MG009 message wording was corrected.
- Laravel and Django findings point at the right file line.
- Django `AddField` follows Django's NOT NULL and default rules.
- A multi-table `DROP TABLE` reports every table under MG004.
- An inline `REFERENCES` on `ADD COLUMN` is reported under MG006.
- `DEFAULT now()` and the other stable current-time defaults (including Laravel
  `useCurrent()` and Django `db_default=Now()`) are no longer reported as rewrites on
  Postgres 11+.
- Serial, identity and stored generated column adds are reported under MG001 on every Postgres
  version; virtual generated columns are not.
- A multi-action `ALTER TABLE` that sqlglot cannot parse whole is checked one action at a
  time, so a `DROP COLUMN`, type change or `SET NOT NULL` among other actions gates instead of
  showing only as an MG000 warning, and `NOT VALID` applies only to the action it follows.
- A Laravel `Schema::table` closure written as an arrow function (`fn ($table) => ...`) is
  checked. Before, its drop or column change was missed, and the next closure in the file was
  read in its place and reported a second time under the wrong table.
- Laravel `Schema::dropColumns('table', [...])` is reported under MG004 for every column.
- Django `AddField` of a `ForeignKey` or `OneToOneField` reports the validated foreign key
  (MG006) and the blocking index (MG002) that Django creates with it on Postgres, as the same
  change written in SQL does. `db_constraint=False` and `db_index=False` are respected.
- Django `AlterUniqueTogether(unique_together=set())`, which only drops constraints, is no
  longer reported under MG007.
- `ADD PRIMARY KEY` on an existing table (and Laravel `->primary()` in `Schema::table`) is
  reported under MG007, since it builds its index under ACCESS EXCLUSIVE like a UNIQUE
  constraint. `... PRIMARY KEY USING INDEX` and an unnamed `ADD UNIQUE USING INDEX` are
  recognized as the safe form instead of being reported as MG000. A migration that adds a
  primary key to an existing table without an allow now fails the check.
- `ADD CONSTRAINT ... CHECK` (and `ADD CHECK`) without `NOT VALID` on an existing table is
  reported under MG001: it takes ACCESS EXCLUSIVE and scans every row. Django
  `AddConstraint` with a `CheckConstraint`, which compiles to the same statement, is reported
  there too instead of under MG007 with UNIQUE wording. An unnamed `ADD CHECK (...) NOT VALID`
  is recognized as safe instead of being reported as MG000.
- The new-table exemption compares schema-qualified names: `CREATE TABLE archive.orders` no
  longer silences findings on `public.orders` (or on an unqualified `orders`, which is
  `public.orders` on Postgres). On MySQL an unqualified name and a `db.table` name are not
  assumed to be the same table, so such a pair is now reported instead of exempted.
- `TRUNCATE`, `DROP SCHEMA` and `DROP DATABASE` are reported under MG004. Before, they passed
  silently, though each destroys data as permanently as `DROP TABLE`. Every table a `TRUNCATE`
  names gets its own finding, and one created earlier in the same file is exempt.
- Laravel's column drop helpers (`dropTimestamps`, `dropSoftDeletes`, `dropRememberToken`,
  `dropMorphs`, `dropConstrainedForeignId`, and their `Tz`/`For` variants) and
  `DB::table(...)->truncate()` are reported under MG004 like the SQL they run.
- Django `AddField` of a `unique=True`, `primary_key=True`, `db_index=True` or `SlugField`
  column reports the blocking index Django builds with it (MG002), and `AlterModelTable`, which
  renames the table, is reported under MG005.
- `ALTER TABLE t DROP name`, a column drop written without the `COLUMN` keyword, is reported
  under MG004, and actions listed after it in the same statement are checked. Before, sqlglot
  kept it as raw text and the whole statement passed silently.
- MySQL `RENAME TABLE a TO b` is reported under MG005 for every table it renames, as
  `ALTER TABLE a RENAME TO b` already was.
- Laravel `$table->rename('new')` inside `Schema::table` is reported under MG005 like
  `Schema::rename`.
- Django `SeparateDatabaseAndState` is checked through its `database_operations`, which run
  against the database. Before, a field removal written that way passed silently.
- A Postgres `DO` block is reported as MG000: its statements are procedural code that is not
  analyzed, and before, a drop or blocking index inside one passed without a word.
- Postgres `ALTER INDEX ... RENAME TO` no longer fails the gate under MG005: it was read as a
  table rename, and the index name as a table name.
- A SQL statement on which sqlglot's parser fails with an internal error (a `TypeError`
  rather than a parse error) is reported as MG000 and the rest of the file is still checked.
  Before, it ended the whole run as an internal error (exit 2).
- An inline allow in a file with a form feed, vertical tab or U+2028 before it (in a comment
  or a string) could waive the next statement instead of its own: its line was counted with
  `splitlines`, which also breaks at those characters, while statements are counted at
  newlines. Allows are counted at newlines too now.
- The text report and the `error:` and `warning:` lines print control characters from the
  scanned files as escapes (`\n`, `\x1b`). A migration file named with a newline followed by
  `::notice::...` put a workflow command into the CI log under the default text format, and an
  escape sequence in a quoted identifier acted on the terminal.
- `ADD COLUMN ... DEFAULT` with a typed literal (`interval '30 days'`, `E'...'`, `B'1010'`) or
  a constant cast to a user-defined type (`'active'::account_status`, the usual enum default)
  is no longer reported under MG001 as a volatile default on Postgres 11+. Operators and
  function calls in a default are still treated as volatile.
- A migration file saved with a UTF-8 byte order mark is checked in full. The mark made the
  first SQL statement unparseable, so a `DROP TABLE` there was only an MG000 warning and did
  not gate, and it made a whole Django migration "not valid Python".
