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
    ("apewisdom_daily", "Date", "date"),
    ("apewisdom_daily", "Rank", "int"),
    ("apewisdom_daily", "Ticker", "varchar"),
    ("apewisdom_daily", "Name", "varchar"),
    ("apewisdom_daily", "Mentions", "int"),
    ("collector_run", "id", "bigint"),
    ("collector_run", "job", "varchar"),
    ("collector_run", "start_utc", "datetime"),
    ("collector_run", "status", "enum"),
    ("borrow_snapshot", "Date", "date"),
    ("borrow_snapshot", "Ticker", "varchar"),
    ("borrow_snapshot", "slot", "enum"),
    ("borrow_snapshot", "fee_pct", "decimal"),
]
PKS = [("apewisdom_daily", "Date"), ("apewisdom_daily", "Ticker"), ("collector_run", "id"),
       ("borrow_snapshot", "Date"), ("borrow_snapshot", "Ticker"), ("borrow_snapshot", "slot")]


def schema():
    return db.schema_from_rows(COLUMNS, PKS)


def cond(table, column, text):
    return db.parse_filter(schema().table(table).column(column), text)


class SchemaTest(unittest.TestCase):
    def test_tables_columns_and_primary_keys_in_order(self):
        s = schema()
        self.assertEqual(sorted(s.tables), ["apewisdom_daily", "borrow_snapshot", "collector_run"])
        self.assertEqual(s.table("apewisdom_daily").column_names,
                         ["Date", "Rank", "Ticker", "Name", "Mentions"])
        self.assertEqual(s.table("borrow_snapshot").primary_key, ["Date", "Ticker", "slot"])

    def test_unknown_table_and_column_are_rejected(self):
        s = schema()
        with self.assertRaises(db.QueryError):
            s.table("mysql.user")
        with self.assertRaises(db.QueryError):
            s.table("apewisdom_daily; DROP TABLE x")
        with self.assertRaises(db.QueryError):
            s.table("apewisdom_daily").column("password")

    def test_column_kinds(self):
        t = schema().table("collector_run")
        self.assertEqual([c.kind for c in t.columns], ["number", "text", "datetime", "text"])


class FilterTest(unittest.TestCase):
    def test_empty_filter_is_none(self):
        self.assertIsNone(cond("apewisdom_daily", "Ticker", "  "))

    def test_plain_text_is_contains_and_plain_number_is_equals(self):
        self.assertEqual(cond("apewisdom_daily", "Ticker", "gm"),
                         db.Condition("Ticker", "contains", "gm"))
        self.assertEqual(cond("apewisdom_daily", "Rank", "5"), db.Condition("Rank", "=", Decimal(5)))
        self.assertEqual(cond("apewisdom_daily", "Date", "2026-12-01"),
                         db.Condition("Date", "=", date(2026, 12, 1)))

    def test_operators_range_and_empty(self):
        self.assertEqual(cond("apewisdom_daily", "Ticker", "=GME"), db.Condition("Ticker", "=", "GME"))
        self.assertEqual(cond("apewisdom_daily", "Rank", "<= 10"),
                         db.Condition("Rank", "<=", Decimal(10)))
        self.assertEqual(cond("apewisdom_daily", "Rank", "!=3").op, "!=")
        self.assertEqual(cond("apewisdom_daily", "Date", "2026-12-01..2026-12-20"),
                         db.Condition("Date", "between", date(2026, 12, 1), date(2026, 12, 20)))
        self.assertEqual(cond("borrow_snapshot", "fee_pct", "empty").op, "null")
        self.assertEqual(cond("borrow_snapshot", "fee_pct", "!EMPTY").op, "notnull")
        self.assertEqual(cond("borrow_snapshot", "fee_pct", ">0.5").value, Decimal("0.5"))
        self.assertEqual(cond("collector_run", "start_utc", ">=2026-12-01").value,
                         datetime(2026, 12, 1))

    def test_commas_between_thousands_are_accepted_in_every_number_form(self):
        for text, number in (("1,000", "1000"), ("10,000,000", "10000000"),
                             ("-1,234.5", "-1234.5"), ("999,999.25", "999999.25")):
            for op in ("", "=", "!=", ">", ">=", "<", "<="):
                with self.subTest(text=op + text):
                    self.assertEqual(cond("borrow_snapshot", "fee_pct", op + text),
                                     db.Condition("fee_pct", op or "=", Decimal(number)))
        self.assertEqual(cond("apewisdom_daily", "Mentions", "1,000..10,000,000"),
                         db.Condition("Mentions", "between", Decimal(1000), Decimal(10000000)))

    def test_other_commas_are_rejected_in_every_number_form(self):
        for number in ("0,5", "1,00", "1000,000", "1,0000", "1,000,00", ",000", "1,", "1,,000",
                       "1.000,5", "1.5,000", "0,391", "-0,391", "00,391", "012,345"):
            for text in [op + number for op in ("", "=", "!=", ">", ">=", "<", "<=")] + [
                    f"{number}..9", f"0..{number}"]:
                with self.subTest(text=text), self.assertRaisesRegex(db.QueryError, "comma"):
                    cond("borrow_snapshot", "fee_pct", text)

    def test_commas_in_text_filters_are_kept(self):
        self.assertEqual(cond("apewisdom_daily", "Name", "Foo, Inc"),
                         db.Condition("Name", "contains", "Foo, Inc"))

    def test_values_are_checked_against_the_column_type(self):
        for column, text in (("Rank", "abc"), ("Rank", ">NaN"), ("Date", "yesterday"),
                             ("Rank", "1..x"), ("Rank", ">"), ("Date", "..2026-01-01")):
            with self.subTest(text=text), self.assertRaises(db.QueryError):
                cond("apewisdom_daily", column, text)


class QueryTest(unittest.TestCase):
    def test_select_quotes_names_and_passes_values_as_parameters(self):
        s = schema()
        conditions = [db.Condition("Ticker", "=", "GME' OR 1=1 --"),
                      db.Condition("Rank", "<=", Decimal(10))]
        sql, params, sort, direction = db.build_select(s, "apewisdom_daily", conditions,
                                                       "Mentions", "desc", limit=50, offset=100)
        self.assertEqual(
            sql,
            "SELECT `Date`, `Rank`, `Ticker`, `Name`, `Mentions` FROM `apewisdom_daily`"
            " WHERE `Ticker` = %s AND `Rank` <= %s"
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
        sql, _, sort, direction = db.build_select(s, "collector_run")
        self.assertTrue(sql.endswith("ORDER BY `id` DESC"))
        self.assertEqual((sort, direction), ("id", "desc"))
        sql, _, _, _ = db.build_select(s, "borrow_snapshot")
        self.assertTrue(sql.endswith("ORDER BY `Date` DESC, `Ticker` ASC, `slot` ASC"))

    def test_contains_escapes_like_wildcards(self):
        s = schema()
        sql, params, _, _ = db.build_select(s, "apewisdom_daily",
                                            [db.Condition("Name", "contains", "50%_a\\b")])
        self.assertIn("`Name` LIKE %s", sql)
        self.assertEqual(params, ["%50\\%\\_a\\\\b%"])

    def test_between_and_null(self):
        s = schema()
        sql, params = db.build_count(s, "borrow_snapshot", [
            db.Condition("Date", "between", date(2026, 1, 1), date(2026, 2, 1)),
            db.Condition("fee_pct", "null")])
        self.assertEqual(sql, "SELECT COUNT(*) FROM `borrow_snapshot` WHERE `Date` BETWEEN %s AND %s"
                              " AND `fee_pct` IS NULL")
        self.assertEqual(params, [date(2026, 1, 1), date(2026, 2, 1)])

    def test_unknown_names_are_rejected(self):
        s = schema()
        cases = [
            lambda: db.build_select(s, "users"),
            lambda: db.build_select(s, "apewisdom_daily", sort="Rank; DROP TABLE apewisdom_daily"),
            lambda: db.build_select(s, "apewisdom_daily", sort="Rank", direction="desc; --"),
            lambda: db.build_select(s, "apewisdom_daily", [db.Condition("secret", "=", 1)]),
            lambda: db.build_select(s, "apewisdom_daily", columns=["Ticker", "1"]),
            lambda: db.build_select(s, "apewisdom_daily", [db.Condition("Rank", "OR", 1)]),
            lambda: db.build_select(s, "apewisdom_daily", limit=0),
            lambda: db.build_select(s, "apewisdom_daily", limit=10, offset=-1),
        ]
        for i, case in enumerate(cases):
            with self.subTest(case=i), self.assertRaises(db.QueryError):
                case()

    def test_filters_from_request_parameters(self):
        table = schema().table("apewisdom_daily")
        conditions = db.conditions_from_params(
            table, {"f.Ticker": "=GME", "f.Rank": "", "page": "2", "sort": "Rank"})
        self.assertEqual(conditions, [db.Condition("Ticker", "=", "GME")])
        with self.assertRaises(db.QueryError):
            db.conditions_from_params(table, {"f.password": "x"})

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
            "GRANT SELECT (`Ticker`, `Date`) ON `apewisdom_database`.`apewisdom_daily` TO `c`@`%`",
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
            "GRANT DELETE ON `apewisdom_database`.`collector_run` TO `c`@`localhost`": {"DELETE"},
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
