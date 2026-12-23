"""Tests for cockpit_db.py: read-only query building and the read-only account check.

No database: the schema is built from rows as information_schema returns them.
Run with: python3 -m unittest test_cockpit_db
"""

import sys
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cockpit_db as db  # noqa: E402

COLUMNS = [
    ("daten_sammlung", "Date", "date"),
    ("daten_sammlung", "Rang", "int"),
    ("daten_sammlung", "Ticker", "varchar"),
    ("daten_sammlung", "Name", "varchar"),
    ("daten_sammlung", "Mentions", "int"),
    ("sammel_lauf", "id", "bigint"),
    ("sammel_lauf", "job", "varchar"),
    ("sammel_lauf", "start_utc", "datetime"),
    ("sammel_lauf", "status", "enum"),
    ("leihe_snapshot", "Date", "date"),
    ("leihe_snapshot", "Ticker", "varchar"),
    ("leihe_snapshot", "slot", "enum"),
    ("leihe_snapshot", "gebuehr_pct", "decimal"),
]
PKS = [("daten_sammlung", "Date"), ("daten_sammlung", "Ticker"), ("sammel_lauf", "id"),
       ("leihe_snapshot", "Date"), ("leihe_snapshot", "Ticker"), ("leihe_snapshot", "slot")]


def schema():
    return db.schema_from_rows(COLUMNS, PKS)


def cond(table, column, text):
    return db.parse_filter(schema().table(table).column(column), text)


class SchemaTest(unittest.TestCase):
    def test_tables_columns_and_primary_keys_in_order(self):
        s = schema()
        self.assertEqual(sorted(s.tables), ["daten_sammlung", "leihe_snapshot", "sammel_lauf"])
        self.assertEqual(s.table("daten_sammlung").column_names,
                         ["Date", "Rang", "Ticker", "Name", "Mentions"])
        self.assertEqual(s.table("leihe_snapshot").primary_key, ["Date", "Ticker", "slot"])

    def test_unknown_table_and_column_are_rejected(self):
        s = schema()
        with self.assertRaises(db.QueryError):
            s.table("mysql.user")
        with self.assertRaises(db.QueryError):
            s.table("daten_sammlung; DROP TABLE x")
        with self.assertRaises(db.QueryError):
            s.table("daten_sammlung").column("password")

    def test_column_kinds(self):
        t = schema().table("sammel_lauf")
        self.assertEqual([c.kind for c in t.columns], ["zahl", "text", "zeit", "text"])


class FilterTest(unittest.TestCase):
    def test_empty_filter_is_none(self):
        self.assertIsNone(cond("daten_sammlung", "Ticker", "  "))

    def test_plain_text_is_contains_and_plain_number_is_equals(self):
        self.assertEqual(cond("daten_sammlung", "Ticker", "gm"),
                         db.Condition("Ticker", "contains", "gm"))
        self.assertEqual(cond("daten_sammlung", "Rang", "5"), db.Condition("Rang", "=", Decimal(5)))
        self.assertEqual(cond("daten_sammlung", "Date", "2026-12-01"),
                         db.Condition("Date", "=", date(2026, 12, 1)))

    def test_operators_range_and_empty(self):
        self.assertEqual(cond("daten_sammlung", "Ticker", "=GME"), db.Condition("Ticker", "=", "GME"))
        self.assertEqual(cond("daten_sammlung", "Rang", "<= 10"),
                         db.Condition("Rang", "<=", Decimal(10)))
        self.assertEqual(cond("daten_sammlung", "Rang", "!=3").op, "!=")
        self.assertEqual(cond("daten_sammlung", "Date", "2026-12-01..2026-12-20"),
                         db.Condition("Date", "between", date(2026, 12, 1), date(2026, 12, 20)))
        self.assertEqual(cond("leihe_snapshot", "gebuehr_pct", "leer").op, "null")
        self.assertEqual(cond("leihe_snapshot", "gebuehr_pct", "!LEER").op, "notnull")
        self.assertEqual(cond("leihe_snapshot", "gebuehr_pct", ">0,5").value, Decimal("0.5"))
        self.assertEqual(cond("sammel_lauf", "start_utc", ">=2026-12-01").value,
                         datetime(2026, 12, 1))

    def test_values_are_checked_against_the_column_type(self):
        for column, text in (("Rang", "abc"), ("Rang", ">NaN"), ("Date", "gestern"),
                             ("Rang", "1..x"), ("Rang", ">"), ("Date", "..2026-01-01")):
            with self.subTest(text=text), self.assertRaises(db.QueryError):
                cond("daten_sammlung", column, text)


class QueryTest(unittest.TestCase):
    def test_select_quotes_names_and_passes_values_as_parameters(self):
        s = schema()
        conditions = [db.Condition("Ticker", "=", "GME' OR 1=1 --"),
                      db.Condition("Rang", "<=", Decimal(10))]
        sql, params, sort, direction = db.build_select(s, "daten_sammlung", conditions,
                                                       "Mentions", "desc", limit=50, offset=100)
        self.assertEqual(
            sql,
            "SELECT `Date`, `Rang`, `Ticker`, `Name`, `Mentions` FROM `daten_sammlung`"
            " WHERE `Ticker` = %s AND `Rang` <= %s"
            " ORDER BY `Mentions` DESC, `Date` ASC, `Ticker` ASC LIMIT %s OFFSET %s")
        self.assertEqual(params, ["GME' OR 1=1 --", Decimal(10), 50, 100])
        self.assertEqual((sort, direction), ("Mentions", "desc"))

    def test_only_select_statements_are_built(self):
        s = schema()
        for table in s.tables:
            sql, _, _, _ = db.build_select(s, table)
            self.assertTrue(sql.startswith("SELECT "))
            self.assertTrue(db.build_count(s, table)[0].startswith("SELECT COUNT(*) FROM "))

    def test_default_order_is_newest_first(self):
        s = schema()
        sql, _, sort, direction = db.build_select(s, "sammel_lauf")
        self.assertTrue(sql.endswith("ORDER BY `id` DESC"))
        self.assertEqual((sort, direction), ("id", "desc"))
        sql, _, _, _ = db.build_select(s, "leihe_snapshot")
        self.assertTrue(sql.endswith("ORDER BY `Date` DESC, `Ticker` ASC, `slot` ASC"))

    def test_contains_escapes_like_wildcards(self):
        s = schema()
        sql, params, _, _ = db.build_select(s, "daten_sammlung",
                                            [db.Condition("Name", "contains", "50%_a\\b")])
        self.assertIn("`Name` LIKE %s", sql)
        self.assertEqual(params, ["%50\\%\\_a\\\\b%"])

    def test_between_and_null(self):
        s = schema()
        sql, params = db.build_count(s, "leihe_snapshot", [
            db.Condition("Date", "between", date(2026, 1, 1), date(2026, 2, 1)),
            db.Condition("gebuehr_pct", "null")])
        self.assertEqual(sql, "SELECT COUNT(*) FROM `leihe_snapshot` WHERE `Date` BETWEEN %s AND %s"
                              " AND `gebuehr_pct` IS NULL")
        self.assertEqual(params, [date(2026, 1, 1), date(2026, 2, 1)])

    def test_unknown_names_are_rejected(self):
        s = schema()
        cases = [
            lambda: db.build_select(s, "users"),
            lambda: db.build_select(s, "daten_sammlung", sort="Rang; DROP TABLE daten_sammlung"),
            lambda: db.build_select(s, "daten_sammlung", sort="Rang", direction="desc; --"),
            lambda: db.build_select(s, "daten_sammlung", [db.Condition("secret", "=", 1)]),
            lambda: db.build_select(s, "daten_sammlung", columns=["Ticker", "1"]),
            lambda: db.build_select(s, "daten_sammlung", [db.Condition("Rang", "OR", 1)]),
            lambda: db.build_select(s, "daten_sammlung", limit=0),
            lambda: db.build_select(s, "daten_sammlung", limit=10, offset=-1),
        ]
        for i, case in enumerate(cases):
            with self.subTest(case=i), self.assertRaises(db.QueryError):
                case()

    def test_filters_from_request_parameters(self):
        table = schema().table("daten_sammlung")
        conditions = db.conditions_from_params(
            table, {"f.Ticker": "=GME", "f.Rang": "", "page": "2", "sort": "Rang"})
        self.assertEqual(conditions, [db.Condition("Ticker", "=", "GME")])
        with self.assertRaises(db.QueryError):
            db.conditions_from_params(table, {"f.passwort": "x"})

    def test_quote_ident_doubles_backticks(self):
        self.assertEqual(db.quote_ident("a`b"), "`a``b`")


class ValueTest(unittest.TestCase):
    def test_display_values(self):
        self.assertEqual(db.display_value(Decimal("23.450000")), "23.45")
        self.assertEqual(db.display_value(Decimal("100.000000")), "100")
        self.assertEqual(db.display_value(Decimal("0.000000")), "0")
        self.assertEqual(db.display_value(date(2026, 12, 1)), "2026-12-01")
        self.assertEqual(db.display_value(datetime(2026, 12, 1, 3, 4, 5)), "2026-12-01 03:04:05")
        self.assertIsNone(db.display_value(None))

    def test_csv_values_neutralise_formulas_but_keep_numbers(self):
        self.assertEqual(db.csv_value('=HYPERLINK("x")'), '\'=HYPERLINK("x")')
        self.assertEqual(db.csv_value("@SUM(A1)"), "'@SUM(A1)")
        self.assertEqual(db.csv_value("-1+2"), "'-1+2")
        self.assertEqual(db.csv_value(Decimal("-1.5")), "-1.5")
        self.assertEqual(db.csv_value(-3), "-3")
        self.assertEqual(db.csv_value(None), "")
        self.assertEqual(db.csv_value("GME"), "GME")


class ReadOnlyAccountTest(unittest.TestCase):
    def test_select_only_accounts_pass(self):
        grants = [
            "GRANT USAGE ON *.* TO `cockpit`@`localhost` IDENTIFIED BY PASSWORD '*ABC'",
            "GRANT SELECT ON `apewisdom_database`.* TO `cockpit`@`localhost`",
            "GRANT SELECT (`Ticker`, `Date`) ON `apewisdom_database`.`daten_sammlung` TO `c`@`%`",
            "GRANT SELECT, SHOW VIEW ON `apewisdom_database`.* TO `c`@`localhost`",
        ]
        self.assertEqual(db.disallowed_privileges(grants), set())

    def test_write_rights_are_found(self):
        cases = {
            "GRANT ALL PRIVILEGES ON *.* TO `root`@`localhost` IDENTIFIED VIA unix_socket "
            "WITH GRANT OPTION": {"ALL PRIVILEGES", "GRANT OPTION"},
            "GRANT SELECT, INSERT ON `apewisdom_database`.* TO `apewisdom`@`localhost`": {"INSERT"},
            "GRANT PROXY ON ''@'%' TO 'root'@'localhost' WITH GRANT OPTION":
                {"PROXY", "GRANT OPTION"},
            "GRANT DELETE ON `apewisdom_database`.`sammel_lauf` TO `c`@`localhost`": {"DELETE"},
            "GRANT `writer` TO `c`@`localhost`": {"ROLE"},
        }
        for line, expected in cases.items():
            with self.subTest(line=line):
                self.assertEqual(db.disallowed_privileges([line]), expected)

    def test_account_must_be_configured(self):
        with self.assertRaises(db.ConfigError):
            db.ro_settings({"DB_USER": "apewisdom", "DB_PASSWORD": "x"})
        with self.assertRaises(db.ConfigError):
            db.ro_settings({"RO_DB_USER": "cockpit", "RO_DB_PORT": "abc"})
        settings = db.ro_settings({"RO_DB_USER": "cockpit", "RO_DB_PASSWORD": "pw"})
        self.assertEqual(settings, {"host": "localhost", "port": 3306, "user": "cockpit",
                                    "password": "pw", "database": "apewisdom_database"})


if __name__ == "__main__":
    unittest.main()
