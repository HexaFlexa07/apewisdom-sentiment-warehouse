"""Tests for migrate_to_english.py: planning, refusals and a full run against an
in-memory stand-in for the mariadb client (no database needed)."""

import re
import unittest
from pathlib import Path

import migrate_to_english as m

STATUS_OLD = "enum('ok','teilweise','fehler','uebersprungen')"
STATUS_NEW = "enum('ok','partial','failed','skipped')"
STATUS_BOTH = "enum('ok','teilweise','fehler','uebersprungen','partial','failed','skipped')"
KIND_OLD = "enum('split','dividende')"
KIND_NEW = "enum('split','dividend')"


def german_state():
    """A database as the German version left it: every table under its old
    name with its old columns, some rows and the old stored values."""
    state = m.State()
    for old, new in m.TABLES:
        columns = {"Ticker": ("varchar(10)", False)}
        for old_col, _ in m.COLUMNS.get(new, ()):
            columns[old_col] = ("varchar(20)", True)
        state.columns[old] = columns
        state.counts[old] = 3
    state.columns["sammel_lauf"].update(job=("varchar(20)", False), status=(STATUS_OLD, False))
    state.columns["kapitalmassnahme"]["art"] = (KIND_OLD, False)
    state.indexes["sammel_lauf"] = {"PRIMARY", "job_datum"}
    state.values = {
        ("collector_run", "status"): {"ok": 1, "teilweise": 1, "uebersprungen": 1},
        ("collector_run", "job"): {"apewisdom": 1, "leihe_1605": 1, "kurse": 1},
        ("corporate_action", "kind"): {"split": 1, "dividende": 2},
        ("mcap_reconstructed", "method"): {"runde2_edgar_v1": 3},
    }
    return state


class FakeClient:
    """Answers the SQL migrate_to_english.py sends, from and onto a State."""

    def __init__(self, state):
        self.state = state
        self.changes = []

    def run(self, sql):
        s = self.state
        sql = sql.replace(m.SESSION_SETUP, "")
        if "information_schema.COLUMNS" in sql:
            return [[t, c, typ, "YES" if null else "NO"]
                    for t, cols in s.columns.items() for c, (typ, null) in cols.items()]
        if "information_schema.STATISTICS" in sql:
            return [[t, i] for t, idx in s.indexes.items() for i in idx]
        if "information_schema.PROCESSLIST" in sql:
            return []
        count = re.fullmatch(r"SELECT COUNT\(\*\) FROM `(\w+)`", sql)
        if count:
            return [[str(s.counts[count.group(1)])]]
        group = re.fullmatch(r"SELECT `(\w+)`, COUNT\(\*\) FROM `(\w+)` GROUP BY `\w+`", sql)
        if group:
            new = next(n for o, n in m.TABLES if group.group(2) in (o, n))
            column = group.group(1)
            column = dict(m.COLUMNS.get(new, ())).get(column, column)
            return [[v, str(c)] for v, c in s.values.get((new, column), {}).items()]
        self.changes.append(sql)
        if sql.startswith("RENAME TABLE"):
            for old, new in re.findall(r"`(\w+)` TO `(\w+)`", sql):
                s.columns[new] = s.columns.pop(old)
                s.counts[new] = s.counts.pop(old)
                if old in s.indexes:
                    s.indexes[new] = s.indexes.pop(old)
            return []
        table = re.match(r"ALTER TABLE `(\w+)` ", sql)
        if table and "MODIFY" in sql:
            column, values = re.search(r"MODIFY `(\w+)` (enum\(.*\)) NOT NULL", sql).groups()
            s.columns[table.group(1)][column] = (values.replace(", ", ","), False)
            return []
        if table:
            cols = s.columns[table.group(1)]
            for old, new in re.findall(r"RENAME COLUMN `(\w+)` TO `(\w+)`", sql):
                cols[new] = cols.pop(old)
            for old, new in re.findall(r"RENAME INDEX `(\w+)` TO `(\w+)`", sql):
                s.indexes[table.group(1)].remove(old)
                s.indexes[table.group(1)].add(new)
            return []
        if sql.startswith("START TRANSACTION"):
            for t, c, cases in re.findall(r"UPDATE `(\w+)` SET `(\w+)` = CASE `\w+` (.*?) END", sql):
                values = s.values[(t, c)]
                for old, new in re.findall(r"WHEN '(\w+)' THEN '(\w+)'", cases):
                    if old in values:
                        values[new] = values.get(new, 0) + values.pop(old)
            return []
        raise AssertionError(f"unexpected SQL: {sql}")


def quiet(*_):
    pass


class PlanTest(unittest.TestCase):
    def test_german_database_gets_every_step(self):
        plan = m.plan_migration(german_state())
        sql = [s for _, s in plan.steps]
        self.assertTrue(sql[0].startswith("RENAME TABLE `daten_sammlung` TO `apewisdom_daily`"))
        self.assertNotIn("`ticker_cik` TO", sql[0])
        self.assertIn("ALTER TABLE `apewisdom_daily` RENAME COLUMN `Rang` TO `Rank`", sql)
        self.assertIn("RENAME INDEX `job_datum` TO `job_date`",
                      next(s for s in sql if s.startswith("ALTER TABLE `collector_run` RENAME")))
        widen = sql.index("ALTER TABLE `collector_run` MODIFY `status` enum('ok', 'teilweise', "
                          "'fehler', 'uebersprungen', 'partial', 'failed', 'skipped') NOT NULL")
        update = next(i for i, s in enumerate(sql) if s.startswith("START TRANSACTION"))
        narrow = sql.index("ALTER TABLE `collector_run` MODIFY `status` enum('ok', 'partial', "
                           "'failed', 'skipped') NOT NULL")
        self.assertLess(widen, update)
        self.assertLess(update, narrow)
        self.assertIn("WHEN 'leihe_1605' THEN 'borrow_1605'", sql[update])
        self.assertIn("WHEN 'runde2_edgar_v1' THEN 'round2_edgar_v1'", sql[update])
        self.assertTrue(sql[update].endswith("COMMIT"))

    def test_english_database_needs_nothing(self):
        client = FakeClient(german_state())
        m.migrate(client, out=quiet)
        self.assertEqual(m.plan_migration(m.read_state(client)).steps, [])

    def test_table_under_both_names_is_refused(self):
        state = german_state()
        state.columns["apewisdom_daily"] = {"Date": ("date", False)}
        state.counts["apewisdom_daily"] = 0
        with self.assertRaisesRegex(m.Refused, r"daten_sammlung / apewisdom_daily \(0 rows\)"):
            m.plan_migration(state)

    def test_missing_column_is_refused(self):
        state = german_state()
        del state.columns["leihe_snapshot"]["gebuehr_pct"]
        with self.assertRaisesRegex(m.Refused, "neither column gebuehr_pct nor column fee_pct"):
            m.plan_migration(state)

    def test_column_under_both_names_is_refused(self):
        state = german_state()
        state.columns["ticker_cik"]["valid_from"] = ("date", False)
        with self.assertRaisesRegex(m.Refused, "both column gueltig_ab and column valid_from"):
            m.plan_migration(state)

    def test_unexpected_enum_type_is_refused(self):
        state = german_state()
        state.columns["sammel_lauf"]["status"] = ("enum('ok','kaputt')", False)
        with self.assertRaisesRegex(m.Refused, "collector_run.status has the type"):
            m.plan_migration(state)

    def test_unexpected_stored_status_is_refused(self):
        state = german_state()
        state.values[("collector_run", "status")]["kaputt"] = 1
        with self.assertRaisesRegex(m.Refused, "unexpected values: kaputt"):
            m.plan_migration(state)

    def test_old_and_new_values_together_are_refused(self):
        state = german_state()
        state.values[("mcap_reconstructed", "method")]["round2_edgar_v1"] = 1
        with self.assertRaisesRegex(m.Refused, "both old and new values"):
            m.plan_migration(state)

    def test_missing_tables_are_skipped_not_refused(self):
        state = german_state()
        for old in ("finra_short_volumen", "finra_short_interest"):
            del state.columns[old]
        plan = m.plan_migration(state)
        self.assertIn("table finra_short_volume does not exist (schema.sql creates it): skipped",
                      plan.notes)
        self.assertNotIn("finra_short_volumen", plan.steps[0][1])

    def test_database_without_project_tables_is_refused(self):
        with self.assertRaisesRegex(m.Refused, "none of this project's tables"):
            m.plan_migration(m.State(columns={"other": {"x": ("int", True)}}))


class MigrateTest(unittest.TestCase):
    def test_run_twice_second_is_a_no_op(self):
        client = FakeClient(german_state())
        lines = []
        self.assertEqual(m.migrate(client, out=lines.append), 0)
        self.assertIn("Migration done: the database uses the English names.", lines)
        counts = [line for line in lines if re.match(r"^  \w+ +\d+ -> +\d+", line)]
        self.assertEqual(len(counts), len(m.TABLES))
        self.assertTrue(all(line.endswith("  ok") for line in counts))
        state = client.state
        self.assertEqual(state.columns["collector_run"]["status"], (STATUS_NEW, False))
        self.assertEqual(state.columns["corporate_action"]["kind"], (KIND_NEW, False))
        self.assertEqual(state.values[("collector_run", "job")],
                         {"apewisdom": 1, "borrow_1605": 1, "prices": 1})
        self.assertEqual(state.values[("collector_run", "status")],
                         {"ok": 1, "partial": 1, "skipped": 1})
        self.assertEqual(state.indexes["collector_run"], {"PRIMARY", "job_date"})
        changes = len(client.changes)

        lines = []
        self.assertEqual(m.migrate(client, out=lines.append), 0)
        self.assertEqual(lines[0], "Nothing to do: the database already uses the English names.")
        self.assertEqual(len(client.changes), changes)

    def test_dry_run_changes_nothing(self):
        client = FakeClient(german_state())
        self.assertEqual(m.migrate(client, dry_run=True, out=quiet), 0)
        self.assertEqual(client.changes, [])
        self.assertIn("daten_sammlung", client.state.columns)

    def test_interrupted_run_continues(self):
        client = FakeClient(german_state())
        plan = m.plan_migration(m.read_state(client))
        # Stop right after the status column was widened.
        widened = next(i for i, (d, _) in enumerate(plan.steps)
                       if d.startswith("collector_run.status: allow the new"))
        for _, sql in plan.steps[:widened + 1]:
            client.run(sql)
        self.assertEqual(client.state.columns["collector_run"]["status"], (STATUS_BOTH, False))
        self.assertEqual(m.migrate(client, out=quiet), 0)
        self.assertEqual(client.state.columns["collector_run"]["status"], (STATUS_NEW, False))
        self.assertEqual(client.state.values[("mcap_reconstructed", "method")],
                         {"round2_edgar_v1": 3})

    def test_lost_row_fails_the_check(self):
        client = FakeClient(german_state())
        real_run = client.run

        def losing_run(sql):
            result = real_run(sql)
            if sql.startswith(m.SESSION_SETUP + "RENAME TABLE") or sql.startswith("RENAME TABLE"):
                client.state.counts["edgar_shares"] -= 1
            return result
        client.run = losing_run
        lines = []
        self.assertEqual(m.migrate(client, out=lines.append), 1)
        self.assertTrue(any("edgar_shares" in line and "MISMATCH" in line for line in lines))

    def test_refusal_says_nothing_was_changed(self):
        state = german_state()
        state.columns["apewisdom_daily"] = {"Date": ("date", False)}
        state.counts["apewisdom_daily"] = 0
        client = FakeClient(state)
        with self.assertRaisesRegex(m.Refused, r"\(nothing was changed\)"):
            m.migrate(client, out=quiet)
        self.assertEqual(client.changes, [])


class DocumentationTest(unittest.TestCase):
    def test_mapping_page_lists_every_rename(self):
        text = (Path(__file__).resolve().parent / "docs" / "name-mapping.md").read_text("utf-8")
        for old, new in m.TABLES:
            self.assertIn(f"| `{old}` | `{new}`", text)
        for table, pairs in m.COLUMNS.items():
            for old, new in pairs:
                self.assertIn(f"| `{table}` | `{old}` | `{new}` |", text)
        for enum in m.ENUMS:
            for old, new in enum.mapping.items():
                self.assertIn(f"| `{enum.table}.{enum.column}` | `{old}` | `{new}` |", text)
        for table, column, mapping in m.VALUES:
            for old, new in mapping.items():
                self.assertIn(f"| `{table}.{column}` | `{old}` | `{new}` |", text)


if __name__ == "__main__":
    unittest.main()
