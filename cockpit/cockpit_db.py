"""Read-only database access for the Pi-Cockpit (cockpit.py).

Everything the cockpit reads goes through a separate MariaDB account that may
only SELECT (RO_DB_USER / RO_DB_PASSWORD in .env, see docs/cockpit.md). Three layers keep the browser from writing:

1. the account itself: connect() refuses an account whose grants allow more
   than SELECT (allowed_grants), so a misconfigured RO_DB_USER=root fails
   instead of working with write rights;
2. every session is set to READ ONLY, so even such a grant could not write;
3. queries are only ever SELECTs built here: table and column names come from
   the live schema (information_schema) and are rejected when unknown; every
   value is passed as a query parameter.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

DB_NAME = "apewisdom_database"
PROJECT_DIR = Path(__file__).resolve().parent.parent  # the project root (cockpit/ is one level down)

PAGE_SIZE_DEFAULT = 50
PAGE_SIZE_MAX = 500
# Upper bound for one statement (MariaDB's max_statement_time, seconds), so a
# heavy filter cannot keep the Pi's database busy. A CSV export may take longer.
STATEMENT_SECONDS = 30
EXPORT_STATEMENT_SECONDS = 300

NUMERIC_TYPES = {"tinyint", "smallint", "mediumint", "int", "integer", "bigint",
                 "decimal", "numeric", "float", "double", "real", "bit", "year"}
DATE_TYPES = {"date"}
DATETIME_TYPES = {"datetime", "timestamp"}

# Privileges a read-only account may have. USAGE means "no privilege".
ALLOWED_PRIVILEGES = {"USAGE", "SELECT", "SHOW VIEW"}

OPERATORS = ("=", "!=", ">", ">=", "<", "<=", "contains", "between", "null", "notnull")
SQL_OPERATORS = {"=": "=", "!=": "<>", ">": ">", ">=": ">=", "<": "<", "<=": "<="}


class QueryError(ValueError):
    """A request the browser cannot answer (unknown table or column, bad value).

    The message is shown to the user as is.
    """


class NotReadOnlyError(RuntimeError):
    """The configured account may do more than SELECT."""


class ConfigError(RuntimeError):
    """The read-only account is not configured."""


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Column:
    name: str
    data_type: str

    @property
    def kind(self):
        t = self.data_type.lower()
        if t in NUMERIC_TYPES:
            return "number"
        if t in DATE_TYPES:
            return "date"
        if t in DATETIME_TYPES:
            return "datetime"
        return "text"


@dataclass
class Table:
    name: str
    columns: list = field(default_factory=list)
    primary_key: list = field(default_factory=list)

    def column(self, name):
        for col in self.columns:
            if col.name == name:
                return col
        raise QueryError(f"Unknown column '{name}' in table '{self.name}'.")

    @property
    def column_names(self):
        return [col.name for col in self.columns]


@dataclass
class Schema:
    tables: dict = field(default_factory=dict)

    def table(self, name):
        try:
            return self.tables[name]
        except KeyError:
            raise QueryError(f"Unknown table '{name}'.") from None

    def has(self, table, *columns):
        t = self.tables.get(table)
        return t is not None and all(c in t.column_names for c in columns)


SCHEMA_COLUMNS_SQL = """SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE
    FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
    ORDER BY TABLE_NAME, ORDINAL_POSITION"""
SCHEMA_PK_SQL = """SELECT TABLE_NAME, COLUMN_NAME
    FROM information_schema.KEY_COLUMN_USAGE
    WHERE TABLE_SCHEMA = DATABASE() AND CONSTRAINT_NAME = 'PRIMARY'
    ORDER BY TABLE_NAME, ORDINAL_POSITION"""


def schema_from_rows(column_rows, pk_rows):
    """Build the Schema from information_schema rows (name, column, type) and
    primary-key rows (name, column), both in order."""
    schema = Schema()
    for table_name, column_name, data_type in column_rows:
        table = schema.tables.setdefault(table_name, Table(table_name))
        table.columns.append(Column(column_name, data_type))
    for table_name, column_name in pk_rows:
        if table_name in schema.tables:
            schema.tables[table_name].primary_key.append(column_name)
    return schema


def load_schema(cursor):
    cursor.execute(SCHEMA_COLUMNS_SQL)
    column_rows = [tuple(r) for r in cursor.fetchall()]
    cursor.execute(SCHEMA_PK_SQL)
    pk_rows = [tuple(r) for r in cursor.fetchall()]
    return schema_from_rows(column_rows, pk_rows)


def quote_ident(name):
    """Backtick-quote an identifier. Only names taken from the live schema
    reach this, the doubling of backticks is a second line of defence."""
    return "`" + name.replace("`", "``") + "`"


# --------------------------------------------------------------------------
# Filters
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Condition:
    column: str
    op: str
    value: object = None
    value2: object = None


FILTER_RE = re.compile(r"^(>=|<=|!=|=|>|<)\s*(.*)$", re.S)
THOUSANDS_RE = re.compile(r"[+-]?[1-9][0-9]{0,2}(,[0-9]{3})+(\.[0-9]*)?")


def parse_filter(column, text):
    """Turn the text of a column filter into a Condition (None when empty).

    Syntax (shown in the UI):
      GME        text columns: contains (case-insensitive); others: equals
      =GME       equals;  != not equal;  >, >=, <, <= compare
      a..b       range from a to b (both included)
      empty      empty (NULL);  !empty  not empty
    Numbers: 1,234.5 (period = decimal point, commas only between thousands)
    """
    text = (text or "").strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered == "empty":
        return Condition(column.name, "null")
    if lowered == "!empty":
        return Condition(column.name, "notnull")
    match = FILTER_RE.match(text)
    if match:
        op, raw = match.group(1), match.group(2).strip()
        if not raw:
            raise QueryError(f"Filter for '{column.name}': a value is missing after '{op}'.")
        return Condition(column.name, op, convert_value(column, raw))
    if ".." in text:
        low, high = (part.strip() for part in text.split("..", 1))
        if not low or not high:
            raise QueryError(f"Filter for '{column.name}': a range needs the form a..b.")
        return Condition(column.name, "between", convert_value(column, low),
                         convert_value(column, high))
    if column.kind == "text":
        return Condition(column.name, "contains", text)
    return Condition(column.name, "=", convert_value(column, text))


def convert_value(column, raw):
    """Check and convert a filter value for the column's type."""
    kind = column.kind
    if kind == "number" and "," in raw and not THOUSANDS_RE.fullmatch(raw):
        raise QueryError(f"Filter for '{column.name}': '{raw}' has a misplaced comma. Use a period as"
                         " the decimal point (0.5) and commas only between thousands (1,000).")
    try:
        if kind == "number":
            value = Decimal(raw.replace(",", ""))
            if not value.is_finite():
                raise InvalidOperation
            return value
        if kind == "date":
            return date.fromisoformat(raw)
        if kind == "datetime":
            if len(raw) == 10:
                return datetime.fromisoformat(raw + " 00:00:00")
            return datetime.fromisoformat(raw.replace("T", " "))
    except (InvalidOperation, ValueError):
        expected = {"number": "not a number", "date": "not a date (YYYY-MM-DD)",
                    "datetime": "not a time (YYYY-MM-DD [HH:MM[:SS]])"}[kind]
        raise QueryError(f"Filter for '{column.name}': '{raw}' is {expected}.") from None
    if len(raw) > 200:
        raise QueryError(f"Filter for '{column.name}' is too long.")
    return raw


def like_pattern(text):
    """A LIKE pattern for 'contains', with the wildcards in text escaped
    (MariaDB's default LIKE escape character is the backslash)."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def where_clause(table, conditions):
    """(sql, params) of the WHERE part; every column is checked against the table."""
    parts, params = [], []
    for cond in conditions:
        col = quote_ident(table.column(cond.column).name)
        if cond.op in SQL_OPERATORS:
            parts.append(f"{col} {SQL_OPERATORS[cond.op]} %s")
            params.append(cond.value)
        elif cond.op == "contains":
            parts.append(f"{col} LIKE %s")
            params.append(like_pattern(str(cond.value)))
        elif cond.op == "between":
            parts.append(f"{col} BETWEEN %s AND %s")
            params.extend([cond.value, cond.value2])
        elif cond.op == "null":
            parts.append(f"{col} IS NULL")
        elif cond.op == "notnull":
            parts.append(f"{col} IS NOT NULL")
        else:
            raise QueryError(f"Unknown filter '{cond.op}'.")
    if not parts:
        return "", []
    return " WHERE " + " AND ".join(parts), params


# --------------------------------------------------------------------------
# Queries
# --------------------------------------------------------------------------

def default_sort(table):
    """Newest first: the first primary-key column, descending for dates,
    times and numbers (e.g. collector_run.id), else the first column ascending."""
    if table.primary_key:
        first = table.column(table.primary_key[0])
        return first.name, ("desc" if first.kind in ("date", "datetime", "number") else "asc")
    return table.columns[0].name, "asc"


def order_clause(table, sort=None, direction=None):
    if sort:
        table.column(sort)
    else:
        sort, default_dir = default_sort(table)
        direction = direction or default_dir
    direction = (direction or "asc").lower()
    if direction not in ("asc", "desc"):
        raise QueryError("Sort direction must be 'asc' or 'desc'.")
    keys = [f"{quote_ident(sort)} {direction.upper()}"]
    # The rest of the primary key keeps the order stable across pages.
    keys += [f"{quote_ident(c)} ASC" for c in table.primary_key if c != sort]
    return " ORDER BY " + ", ".join(keys), sort, direction


def build_select(schema, table_name, conditions=(), sort=None, direction=None,
                 limit=None, offset=0, columns=None):
    """(sql, params, sort, direction) of a SELECT on one table."""
    table = schema.table(table_name)
    names = [table.column(c).name for c in columns] if columns else table.column_names
    select = ", ".join(quote_ident(c) for c in names)
    where, params = where_clause(table, conditions)
    order, sort, direction = order_clause(table, sort, direction)
    sql = f"SELECT {select} FROM {quote_ident(table.name)}{where}{order}"
    if limit is not None:
        limit, offset = int(limit), int(offset)
        if limit < 1 or offset < 0:
            raise QueryError("Invalid page.")
        sql += " LIMIT %s OFFSET %s"
        params = params + [limit, offset]
    return sql, params, sort, direction


def build_count(schema, table_name, conditions=()):
    table = schema.table(table_name)
    where, params = where_clause(table, conditions)
    return f"SELECT COUNT(*) FROM {quote_ident(table.name)}{where}", params


def conditions_from_params(table, params):
    """Filter conditions from request parameters 'f.<column>'. A parameter for
    a column the table does not have is rejected."""
    conditions = []
    for key, text in params.items():
        if not key.startswith("f."):
            continue
        cond = parse_filter(table.column(key[2:]), text)
        if cond:
            conditions.append(cond)
    return conditions


# --------------------------------------------------------------------------
# Values for JSON and CSV
# --------------------------------------------------------------------------

def display_value(value):
    """A cell value for the JSON views (decimals without trailing zeros)."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        text = format(value.normalize(), "f")
        return "0" if text in ("-0", "") else text
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    return value


FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def csv_value(value):
    """A cell value for the CSV export. Text that a spreadsheet would run as a
    formula (=, +, -, @) gets a leading apostrophe; numbers stay as they are."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (date, Decimal, int, float)):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    text = str(value)
    if text.startswith(FORMULA_START):
        return "'" + text
    return text


# --------------------------------------------------------------------------
# Read-only account
# --------------------------------------------------------------------------

GRANT_RE = re.compile(r"^GRANT\s+(.+?)\s+ON\s+", re.I | re.S)


def grant_privileges(grant_line):
    """The privilege names of one SHOW GRANTS line, upper case; a role grant
    (no ON clause) is returned as {'ROLE'}."""
    match = GRANT_RE.match(grant_line.strip())
    if not match:
        return {"ROLE"}
    privileges = set()
    # Column privileges look like SELECT (`a`, `b`): drop the column lists.
    text = re.sub(r"\([^)]*\)", "", match.group(1))
    for part in text.split(","):
        name = " ".join(part.split()).upper()
        if name:
            privileges.add(name)
    if re.search(r"WITH\s+GRANT\s+OPTION", grant_line, re.I):
        privileges.add("GRANT OPTION")
    return privileges


def disallowed_privileges(grant_lines):
    """Privileges beyond SELECT in the account's grants (empty = read-only)."""
    found = set()
    for line in grant_lines:
        found |= grant_privileges(line) - ALLOWED_PRIVILEGES
    return found


def ro_settings(config):
    """Connection settings of the read-only account from the .env values."""
    user = (config.get("RO_DB_USER") or "").strip()
    if not user:
        raise ConfigError("RO_DB_USER is not set in .env: the cockpit reads the database "
                          "only with its own read-only account (see docs/cockpit.md).")
    try:
        port = int(config.get("RO_DB_PORT") or 3306)
    except ValueError:
        raise ConfigError("RO_DB_PORT in .env is not a number.") from None
    return {
        "host": config.get("RO_DB_HOST") or "localhost",
        "port": port,
        "user": user,
        "password": config.get("RO_DB_PASSWORD") or "",
        "database": DB_NAME,
    }


def connect(config, statement_seconds=STATEMENT_SECONDS, cursorclass=None):
    """Open a read-only session with the RO account; raises ConfigError,
    NotReadOnlyError or the driver's error."""
    import pymysql

    settings = ro_settings(config)
    conn = pymysql.connect(**settings, charset="utf8mb4", connect_timeout=10,
                           read_timeout=statement_seconds + 30,
                           cursorclass=cursorclass or pymysql.cursors.Cursor)
    try:
        with conn.cursor(pymysql.cursors.Cursor) as cur:
            cur.execute("SHOW GRANTS FOR CURRENT_USER()")
            extra = disallowed_privileges([row[0] for row in cur.fetchall()])
            if extra:
                raise NotReadOnlyError(
                    f"The account '{settings['user']}' may do more than read "
                    f"({', '.join(sorted(extra))}). The cockpit needs an account with "
                    "SELECT only (see docs/cockpit.md).")
            cur.execute("SET SESSION TRANSACTION READ ONLY")
            try:
                # MariaDB only; MySQL has no such variable (ignored there).
                cur.execute(f"SET SESSION max_statement_time = {int(statement_seconds)}")
            except pymysql.MySQLError:
                pass
    except Exception:
        conn.close()
        raise
    return conn
