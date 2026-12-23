#!/usr/bin/env python3
"""One-time, in-place upgrade of an existing apewisdom_database from the
German table, column and value names to the English ones.

The full old -> new list is in docs/name-mapping.md. The stored data is not
copied or reloaded: tables are renamed with RENAME TABLE, columns with ALTER
TABLE ... RENAME COLUMN, and the fixed values (run status, job names, the
corporate action kind, the market cap method) are mapped with UPDATE. The
free-text remarks already in the run log are left as they were written.

    sudo python3 migrate_to_english.py --dry-run   # show the plan, change nothing
    sudo python3 migrate_to_english.py             # migrate

It talks to MariaDB through the `mariadb` command-line client (or `mysql`),
logging in like backup.py does: as the user running the script, through that
user's client config or the unix socket (on Raspberry Pi OS `sudo` logs in as
the database's root). The account needs ALTER and UPDATE on the database.
Other client options, e.g. a user or a socket, are passed with --client-arg.

Safe to run again: every step looks at the live schema first and is skipped
when it is done already, so a second run, or a run after an interrupted one,
only does what is left. It refuses, before changing anything, when the
database is in a state it does not expect (for example a table present under
both its old and its new name, or a column missing). Row counts of every
table are taken before and after; the run fails if any differs.

Only the Python standard library is used, so the system python3 can run it.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from dataclasses import dataclass, field

DB_NAME = "apewisdom_database"

# (old name, new name), in the order of schema.sql.
TABLES = (
    ("daten_sammlung", "apewisdom_daily"),
    ("sammel_lauf", "collector_run"),
    ("leihe_snapshot", "borrow_snapshot"),
    ("kurs_taeglich", "price_daily"),
    ("kapitalmassnahme", "corporate_action"),
    ("aktien_snapshot", "shares_snapshot"),
    ("edgar_aktien", "edgar_shares"),
    ("ticker_cik", "ticker_cik"),
    ("mcap_rekonstruiert", "mcap_reconstructed"),
    ("finra_short_volumen", "finra_short_volume"),
    ("finra_short_interest", "finra_short_interest"),
)

# Column renames per table (by its new name). Columns not listed keep their name.
COLUMNS = {
    "apewisdom_daily": (("Rang", "Rank"),),
    "collector_run": (
        ("datum", "collection_date"),
        ("ende_utc", "end_utc"),
        ("seiten_ok", "pages_ok"),
        ("zeilen", "rows_written"),
        ("quelle_stand", "source_timestamp"),
        ("bemerkung", "remark"),
    ),
    "borrow_snapshot": (
        ("datei_stand_et", "file_time_et"),
        ("in_datei", "in_file"),
        ("verfuegbar", "available"),
        ("verfuegbar_mehr", "available_capped"),
        ("gebuehr_pct", "fee_pct"),
        ("abgerufen_utc", "fetched_utc"),
    ),
    "price_daily": (
        ("quelle", "source"),
        ("abgerufen_utc", "fetched_utc"),
        ("rekonstruiert", "reconstructed"),
    ),
    "corporate_action": (
        ("art", "kind"),
        ("stichtag", "effective_date"),
        ("quelle", "source"),
        ("split_von", "split_from"),
        ("split_zu", "split_to"),
        ("betrag", "amount"),
        ("waehrung", "currency"),
        ("abgerufen_utc", "fetched_utc"),
        ("rekonstruiert", "reconstructed"),
    ),
    "shares_snapshot": (
        ("quelle", "source"),
        ("aktien", "shares"),
        ("aktien_gewichtet", "shares_weighted"),
        ("gelistet_seit", "list_date"),
        ("typ", "ticker_type"),
        ("abgerufen_utc", "fetched_utc"),
        ("rekonstruiert", "reconstructed"),
    ),
    "edgar_shares": (
        ("konzept", "concept"),
        ("stichtag", "period_end"),
        ("wert", "shares"),
        ("eingereicht", "filed"),
        ("formular", "form"),
        ("abgerufen_utc", "fetched_utc"),
    ),
    "ticker_cik": (("gueltig_ab", "valid_from"),),
    "mcap_reconstructed": (
        ("methode", "method"),
        ("aktien", "shares"),
        ("aktien_quelle", "shares_source"),
        ("aktien_bekannt_ab", "shares_known_from"),
        ("split_korrigiert", "split_corrected"),
        ("kurs", "close_price"),
        ("erzeugt_utc", "created_utc"),
    ),
    "finra_short_volume": (
        ("short_volumen", "short_volume"),
        ("short_exempt_volumen", "short_exempt_volume"),
        ("gesamt_volumen", "total_volume"),
        ("markt", "market"),
        ("abgerufen_utc", "fetched_utc"),
        ("rekonstruiert", "reconstructed"),
    ),
    "finra_short_interest": (
        ("stichtag", "settlement_date"),
        ("short_interest_vorher", "short_interest_prev"),
        ("avg_tagesvolumen", "avg_daily_volume"),
        ("markt", "market"),
        ("revidiert", "revised"),
        ("veroeffentlicht", "published"),
        ("datei_stand_utc", "file_time_utc"),
        ("abgerufen_utc", "fetched_utc"),
        ("rekonstruiert", "reconstructed"),
    ),
}

# Index renames: (table, old index, new index).
INDEXES = (("collector_run", "job_datum", "job_date"),)


@dataclass(frozen=True)
class EnumColumn:
    """An ENUM column whose allowed values change; stored values are mapped."""
    table: str
    column: str
    old: tuple
    new: tuple
    mapping: dict

    def definition(self, values):
        return f"`{self.column}` enum({', '.join(quote(v) for v in values)}) NOT NULL"

    def type_of(self, values):
        return "enum(" + ",".join(quote(v) for v in values) + ")"

    @property
    def union(self):
        return self.old + tuple(v for v in self.new if v not in self.old)


ENUMS = (
    EnumColumn("collector_run", "status",
               ("ok", "teilweise", "fehler", "uebersprungen"),
               ("ok", "partial", "failed", "skipped"),
               {"teilweise": "partial", "fehler": "failed", "uebersprungen": "skipped"}),
    EnumColumn("corporate_action", "kind",
               ("split", "dividende"),
               ("split", "dividend"),
               {"dividende": "dividend"}),
)

# Fixed values in VARCHAR columns: (table, column, {old: new}).
VALUES = (
    ("collector_run", "job", {
        "leihe_1605": "borrow_1605",
        "leihe_2145": "borrow_2145",
        "kurse": "prices",
        "aktien": "shares",
        "backfill_kurse": "backfill_prices",
    }),
    ("mcap_reconstructed", "method", {"runde2_edgar_v1": "round2_edgar_v1"}),
)


# Prefixed to every change: wait at most a minute for a table lock, and never
# store a value an ENUM does not allow as '' (strict mode makes it an error).
SESSION_SETUP = ("SET SESSION lock_wait_timeout = 60; "
                 "SET SESSION sql_mode = CONCAT_WS(',', @@SESSION.sql_mode, 'STRICT_ALL_TABLES'); ")


class Refused(Exception):
    """The database is not in a state this script knows how to migrate."""


class ClientError(Exception):
    """The mariadb client failed."""


def quote(value):
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


def ident(name):
    return "`" + name.replace("`", "``") + "`"


# --------------------------------------------------------------------------
# Talking to the database
# --------------------------------------------------------------------------

class Client:
    """Runs SQL through the mariadb (or mysql) command-line client."""

    def __init__(self, database=DB_NAME, client_args=(), binary=None):
        self.binary = binary or shutil.which("mariadb") or shutil.which("mysql")
        if not self.binary:
            raise ClientError("neither the mariadb nor the mysql client was found")
        self.database = database
        self.client_args = list(client_args)

    def run(self, sql):
        """The result rows of the last statement in sql, as lists of strings
        (NULL is None)."""
        argv = [self.binary, *self.client_args, "--batch", "--skip-column-names",
                "--database", self.database, "--execute", sql]
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise ClientError(proc.stderr.strip() or f"client exited with {proc.returncode}")
        return [[None if v == "NULL" else v for v in line.split("\t")]
                for line in proc.stdout.splitlines()]


@dataclass
class State:
    """What the live database looks like: {table: {column: (type, nullable)}},
    {table: {index names}} and the row count per table."""
    columns: dict = field(default_factory=dict)
    indexes: dict = field(default_factory=dict)
    counts: dict = field(default_factory=dict)
    values: dict = field(default_factory=dict)   # {(table, column): {value: count}}


def read_state(client):
    state = State()
    for table, column, column_type, nullable in client.run(
            "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE "
            "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
            "ORDER BY TABLE_NAME, ORDINAL_POSITION"):
        state.columns.setdefault(table, {})[column] = (column_type.lower(), nullable == "YES")
    for table, index in client.run(
            "SELECT DISTINCT TABLE_NAME, INDEX_NAME FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = DATABASE()"):
        state.indexes.setdefault(table, set()).add(index)
    known = {name for pair in TABLES for name in pair}
    for table in sorted(known & set(state.columns)):
        state.counts[table] = int(client.run(f"SELECT COUNT(*) FROM {ident(table)}")[0][0])
    for table, column in watched_columns():
        for name in (table, old_table_name(table)):
            if column_names(state, name) & {column, old_column_name(table, column)}:
                col = column if column in state.columns[name] else old_column_name(table, column)
                state.values[(table, column)] = {
                    row[0]: int(row[1]) for row in client.run(
                        f"SELECT {ident(col)}, COUNT(*) FROM {ident(name)} GROUP BY {ident(col)}")}
                break
    return state


def watched_columns():
    """(new table, new column) of every column whose stored values are mapped."""
    return ([(e.table, e.column) for e in ENUMS]
            + [(table, column) for table, column, _ in VALUES])


def old_table_name(new):
    return next(old for old, n in TABLES if n == new)


def old_column_name(table, new):
    return next((old for old, n in COLUMNS.get(table, ()) if n == new), new)


def column_names(state, table):
    return set(state.columns.get(table, {}))


# --------------------------------------------------------------------------
# Planning (no database access: tested with hand-made states)
# --------------------------------------------------------------------------

@dataclass
class Plan:
    steps: list = field(default_factory=list)        # (description, SQL)
    notes: list = field(default_factory=list)
    present: dict = field(default_factory=dict)      # {new table: name it has now}

    def add(self, description, sql):
        self.steps.append((description, sql))


def plan_migration(state):
    """The steps that bring the database from state to the English names.
    Raises Refused when the state is not one this script expects."""
    plan = Plan()
    if not any(old in state.columns or new in state.columns for old, new in TABLES):
        raise Refused(f"none of this project's tables is in the database; is "
                      f"{DB_NAME} the right database?")

    both = [(old, new) for old, new in TABLES
            if old != new and old in state.columns and new in state.columns]
    if both:
        raise Refused(
            "these tables exist under their old and their new name: "
            + ", ".join(f"{o} / {n} ({state.counts.get(n, '?')} rows)" for o, n in both)
            + ". Was schema.sql of the new version imported before the migration? If the new "
            "tables are empty, drop them (DROP TABLE " + ", ".join(n for _, n in both)
            + ") and run this again.")

    renames = []
    for old, new in TABLES:
        has_old, has_new = old in state.columns, new in state.columns
        if has_old and old != new:
            renames.append((old, new))
            plan.present[new] = old
        elif has_new:
            plan.present[new] = new
        else:
            plan.notes.append(f"table {new} does not exist (schema.sql creates it): skipped")
    if renames:
        plan.add("rename tables " + ", ".join(f"{o} -> {n}" for o, n in renames),
                 "RENAME TABLE " + ", ".join(f"{ident(o)} TO {ident(n)}" for o, n in renames))

    for table, pairs in COLUMNS.items():
        if table not in plan.present:
            continue
        columns = state.columns[plan.present[table]]
        changes = []
        for old, new in pairs:
            if old in columns and new in columns:
                raise Refused(f"table {table} has both column {old} and column {new}")
            if old in columns:
                changes.append((old, new))
            elif new not in columns:
                raise Refused(f"table {table} has neither column {old} nor column {new}: "
                              "unexpected schema")
        clauses = [f"RENAME COLUMN {ident(o)} TO {ident(n)}" for o, n in changes]
        indexes = state.indexes.get(plan.present[table], set())
        for index_table, old, new in INDEXES:
            if index_table != table:
                continue
            if old in indexes and new in indexes:
                raise Refused(f"table {table} has both index {old} and index {new}")
            if old in indexes:
                clauses.append(f"RENAME INDEX {ident(old)} TO {ident(new)}")
            elif new not in indexes:
                raise Refused(f"table {table} has neither index {old} nor index {new}")
        if clauses:
            names = [f"{o} -> {n}" for o, n in changes]
            names += [f"index {o} -> {n}" for t, o, n in INDEXES if t == table and o in indexes]
            plan.add(f"{table}: rename " + ", ".join(names),
                     f"ALTER TABLE {ident(table)} " + ", ".join(clauses))

    updates = []
    finals = []
    for enum in ENUMS:
        if enum.table not in plan.present:
            continue
        current = state.columns[plan.present[enum.table]]
        column_type, nullable = current.get(enum.column) or current.get(
            old_column_name(enum.table, enum.column))
        if nullable:
            raise Refused(f"{enum.table}.{enum.column} is nullable: unexpected schema")
        unknown = set(state.values.get((enum.table, enum.column), {})) - set(enum.union)
        if unknown:
            raise Refused(f"{enum.table}.{enum.column} holds unexpected values: "
                          + ", ".join(sorted(map(str, unknown))))
        if column_type == enum.type_of(enum.new):
            continue
        if column_type == enum.type_of(enum.old):
            plan.add(f"{enum.table}.{enum.column}: allow the new values next to the old ones",
                     f"ALTER TABLE {ident(enum.table)} MODIFY {enum.definition(enum.union)}")
        elif column_type != enum.type_of(enum.union):
            raise Refused(f"{enum.table}.{enum.column} has the type {column_type}; expected "
                          f"{enum.type_of(enum.old)} or {enum.type_of(enum.new)}")
        updates.append((f"{enum.table}.{enum.column}: map the values "
                        + ", ".join(f"{o} -> {n}" for o, n in enum.mapping.items()),
                        mapping_update(enum.table, enum.column, enum.mapping)))
        finals.append((f"{enum.table}.{enum.column}: allow only the new values",
                       f"ALTER TABLE {ident(enum.table)} MODIFY {enum.definition(enum.new)}"))

    for table, column, mapping in VALUES:
        if table not in plan.present:
            continue
        values = state.values.get((table, column), {})
        old_present = [v for v in mapping if values.get(v)]
        if not old_present:
            continue
        both = [v for v in old_present if values.get(mapping[v])]
        if both:
            raise Refused(f"{table}.{column} holds both old and new values "
                          f"({', '.join(f'{v} / {mapping[v]}' for v in both)})")
        updates.append((f"{table}.{column}: map the values "
                        + ", ".join(f"{o} -> {mapping[o]}" for o in old_present),
                        mapping_update(table, column, {o: mapping[o] for o in old_present})))

    if updates:
        plan.add("; ".join(d for d, _ in updates),
                 "START TRANSACTION; " + " ".join(sql + ";" for _, sql in updates) + " COMMIT")
    for description, sql in finals:
        plan.add(description, sql)
    return plan


def mapping_update(table, column, mapping):
    cases = " ".join(f"WHEN {quote(o)} THEN {quote(n)}" for o, n in mapping.items())
    keys = ", ".join(quote(o) for o in mapping)
    return (f"UPDATE {ident(table)} SET {ident(column)} = CASE {ident(column)} {cases} END "
            f"WHERE {ident(column)} IN ({keys})")


# --------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------

def expected_values(before, table, column):
    """The value counts of a mapped column after the migration."""
    mapping = next((e.mapping for e in ENUMS if (e.table, e.column) == (table, column)), None)
    if mapping is None:
        mapping = next(m for t, c, m in VALUES if (t, c) == (table, column))
    out = {}
    for value, count in before.get((table, column), {}).items():
        new = mapping.get(value, value)
        out[new] = out.get(new, 0) + count
    return out


def compare(before, after, plan):
    """Lines of the row count report and whether everything matches."""
    lines, ok = [], True
    for old, new in TABLES:
        if new not in plan.present:
            continue
        count_before = before.counts.get(plan.present[new])
        count_after = after.counts.get(new)
        same = count_before == count_after
        ok = ok and same
        lines.append(f"  {new:<22} {count_before:>9} -> {count_after:>9}  "
                     f"{'ok' if same else 'MISMATCH'}")
    for table, column in watched_columns():
        if table not in plan.present:
            continue
        wanted = expected_values(before.values, table, column)
        got = after.values.get((table, column), {})
        if wanted != got:
            ok = False
            lines.append(f"  {table}.{column}: values {got} differ from the expected {wanted}")
    return lines, ok


def check_final(after):
    """Raise when the migrated database still has an old name or value."""
    leftovers = []
    for old, new in TABLES:
        if old != new and old in after.columns:
            leftovers.append(f"table {old}")
    for table, pairs in COLUMNS.items():
        for old, new in pairs:
            if old in after.columns.get(table, {}):
                leftovers.append(f"column {table}.{old}")
    for enum in ENUMS:
        if enum.table in after.columns and \
                after.columns[enum.table][enum.column][0] != enum.type_of(enum.new):
            leftovers.append(f"type of {enum.table}.{enum.column}")
    for table, column, mapping in VALUES:
        stale = [v for v in mapping if after.values.get((table, column), {}).get(v)]
        if stale:
            leftovers.append(f"values {', '.join(stale)} in {table}.{column}")
    if leftovers:
        raise Refused("still German after the migration: " + "; ".join(leftovers))


def other_sessions(client):
    """Other connections using the database (seen with the PROCESS privilege)."""
    return client.run("SELECT ID, USER, COMMAND FROM information_schema.PROCESSLIST "
                      "WHERE DB = DATABASE() AND ID <> CONNECTION_ID()")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def migrate(client, dry_run=False, out=print):
    """Plan and (unless dry_run) apply the migration; returns the exit status."""
    before = read_state(client)
    try:
        plan = plan_migration(before)
    except Refused as exc:
        raise Refused(f"{exc} (nothing was changed)") from None
    for note in plan.notes:
        out(note)
    if not plan.steps:
        out("Nothing to do: the database already uses the English names.")
        lines, ok = compare(before, before, plan)
        out("Row counts:")
        for line in lines:
            out(line)
        check_final(before)
        return 0 if ok else 1

    out(f"{len(plan.steps)} steps:")
    for n, (description, sql) in enumerate(plan.steps, 1):
        out(f"  {n}. {description}")
    if dry_run:
        out("Dry run: nothing changed. Row counts now:")
        for table, count in sorted(before.counts.items()):
            out(f"  {table:<22} {count:>9}")
        return 0

    sessions = other_sessions(client)
    if sessions:
        out(f"Warning: {len(sessions)} other connection(s) use the database "
            "(stop the collectors, the cockpit, api.py and Grafana first, see the README).")
    for n, (description, sql) in enumerate(plan.steps, 1):
        out(f"[{n}/{len(plan.steps)}] {description}")
        client.run(SESSION_SETUP + sql)

    after = read_state(client)
    lines, ok = compare(before, after, plan)
    out("Row counts before -> after:")
    for line in lines:
        out(line)
    check_final(after)
    if not ok:
        out("ERROR: the row counts or values differ; restore the backup and report this.")
        return 1
    out("Migration done: the database uses the English names.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="show the plan and the row counts, change nothing")
    parser.add_argument("--database", default=DB_NAME, help=f"database (default {DB_NAME})")
    parser.add_argument("--client-arg", action="append", default=[], metavar="ARG",
                        help="extra option for the mariadb client, e.g. --client-arg=--user=root "
                             "(repeat for several)")
    args = parser.parse_args(argv)
    try:
        return migrate(Client(args.database, args.client_arg), args.dry_run)
    except Refused as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 2
    except ClientError as exc:
        print(f"Database error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
