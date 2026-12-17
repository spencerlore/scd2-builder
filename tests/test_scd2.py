import contextlib
import io
import random
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scd2_builder import OPEN, Plan, Scd2Error, apply, as_of, connect, rebuild, script
from scd2_builder.__main__ import main

try:
    import duckdb  # noqa: F401
except ImportError:
    duckdb = None


class Case(unittest.TestCase):
    dialect = "sqlite"

    def setUp(self):
        self.db = connect(":memory:", self.dialect)
        self.addCleanup(self.db.close)
        self.db.run("CREATE TABLE src (id INTEGER, name TEXT, city TEXT, tier TEXT)")

    def source(self, *rows):
        self.db.run("DELETE FROM src")
        for r in rows:
            self.db.run("INSERT INTO src VALUES (?, ?, ?, ?)", r)

    def load(self, day, *rows, **kw):
        self.source(*rows)
        return apply(self.db, "src", "dim", ["id"], day, **kw)

    def dim(self):
        rows = self.db.run("SELECT id, name, city, tier, valid_from, valid_to, is_current FROM dim ORDER BY dim_sk")
        return [(*r[:4], str(r[4]), str(r[5]), int(r[6])) for r in rows]


class ApplyTests(Case):
    def test_first_load_opens_a_row_per_key(self):
        c = self.load("2026-03-01", (1, "Ada", "Athens", "gold"), (2, "Bram", "Corinth", None))
        self.assertEqual((c["new"], c["rows"]), (2, 2))
        self.assertEqual(self.dim(), [(1, "Ada", "Athens", "gold", "2026-03-01", OPEN, 1),
                                      (2, "Bram", "Corinth", None, "2026-03-01", OPEN, 1)])

    def test_a_change_closes_the_row_and_opens_another(self):
        self.load("2026-03-01", (1, "Ada", "Athens", "gold"), (2, "Bram", "Corinth", "silver"))
        c = self.load("2026-03-02", (1, "Ada", "Athens", "gold"), (2, "Bram", "Athens", "silver"))
        self.assertEqual((c["changed"], c["unchanged"], c["new"]), (1, 1, 0))
        self.assertEqual(self.dim(), [(1, "Ada", "Athens", "gold", "2026-03-01", OPEN, 1),
                                      (2, "Bram", "Corinth", "silver", "2026-03-01", "2026-03-02", 0),
                                      (2, "Bram", "Athens", "silver", "2026-03-02", OPEN, 1)])

    def test_the_same_day_twice_changes_nothing(self):
        rows = [(1, "Ada", "Athens", "gold"), (2, "Bram", "Corinth", None)]
        self.load("2026-03-01", *rows)
        self.load("2026-03-02", (1, "Ada", "Delphi", "gold"), rows[1])
        before = self.dim()
        c = self.load("2026-03-02", (1, "Ada", "Delphi", "gold"), rows[1])
        self.assertEqual(self.dim(), before)
        self.assertEqual((c["changed"], c["new"], c["gone"], c["back"]), (0, 0, 0, 0))

    def test_no_change_adds_no_rows_on_a_later_day(self):
        rows = [(1, "Ada", "Athens", "gold")]
        self.load("2026-03-01", *rows)
        c = self.load("2026-03-05", *rows)
        self.assertEqual((c["unchanged"], c["rows"]), (1, 1))

    def test_nulls_compare_safely(self):
        self.load("2026-03-01", (1, "Ada", None, None), (2, "Bram", "Corinth", None))
        self.load("2026-03-02", (1, "Ada", None, None), (2, "Bram", None, None))        # value to null
        self.load("2026-03-03", (1, "Ada", "Athens", None), (2, "Bram", None, None))    # null to value
        self.assertEqual([r for r in self.dim() if r[0] == 1], [(1, "Ada", None, None, "2026-03-01", "2026-03-03", 0),
                                                                 (1, "Ada", "Athens", None, "2026-03-03", OPEN, 1)])
        self.assertEqual([r[2] for r in self.dim() if r[0] == 2], ["Corinth", None])

    def test_rows_with_nulls_are_counted_as_unchanged(self):
        rows = [(1, "Ada", None, None), (2, "Bram", "Corinth", None), (3, "Chidi", "Delphi", "gold")]
        self.load("2026-03-01", *rows)
        c = self.load("2026-03-02", rows[0], rows[1], (3, "Chidi", "Sparta", "gold"))
        self.assertEqual((c["changed"], c["unchanged"]), (1, 2))
        self.assertNotIn("matched", c)

    def test_a_deleted_key_is_closed_and_can_come_back(self):
        ada, bram = (1, "Ada", "Athens", "gold"), (2, "Bram", "Corinth", "silver")
        self.load("2026-03-01", ada, bram)
        c = self.load("2026-03-02", ada)
        self.assertEqual(c["gone"], 1)
        c = self.load("2026-03-04", ada, bram)
        self.assertEqual(c["back"], 1)
        self.assertEqual([r for r in self.dim() if r[0] == 2], [(2, "Bram", "Corinth", "silver", "2026-03-01", "2026-03-02", 0),
                                                                 (2, "Bram", "Corinth", "silver", "2026-03-04", OPEN, 1)])
        # while Bram was gone, nothing stood for him
        self.assertEqual([r[1] for r in as_of(self.db, "dim", "2026-03-03")[1]], [1])

    def test_deletes_can_be_left_open(self):
        self.load("2026-03-01", (1, "Ada", "Athens", "gold"), (2, "Bram", "Corinth", "silver"))
        c = self.load("2026-03-02", (1, "Ada", "Athens", "gold"), deletes="keep")
        self.assertEqual((c["gone"], c["rows"]), (0, 2))
        self.assertTrue(all(r[6] == 1 for r in self.dim()))

    def test_untracked_columns_are_overwritten_in_place(self):
        self.load("2026-03-01", (1, "Ada", "Athens", "gold"), track=["city"])
        c = self.load("2026-03-02", (1, "Adah", "Athens", "silver"), track=["city"])
        self.assertEqual((c["changed"], c["rows"]), (0, 1))
        self.assertEqual(self.dim(), [(1, "Adah", "Athens", "silver", "2026-03-01", OPEN, 1)])
        self.load("2026-03-03", (1, "Adah", "Delphi", "silver"), track=["city"])
        self.assertEqual([r[:3] for r in self.dim()], [(1, "Adah", "Athens"), (1, "Adah", "Delphi")])

    def test_an_earlier_day_is_refused(self):
        self.load("2026-03-01", (1, "Ada", "Athens", "gold"))
        self.load("2026-03-05", (1, "Ada", "Delphi", "gold"))
        before = self.dim()
        with self.assertRaisesRegex(Scd2Error, "2026-03-03 is earlier"):
            self.load("2026-03-03", (1, "Ada", "Sparta", "gold"))
        self.assertEqual(self.dim(), before)
        # a delete counts as the newest day too
        self.load("2026-03-07")
        with self.assertRaisesRegex(Scd2Error, "already holds 2026-03-07"):
            self.load("2026-03-06", (1, "Ada", "Athens", "gold"))

    def test_a_rerun_of_a_day_corrects_it_where_it_stands(self):
        self.load("2026-03-01", (1, "Ada", "Athens", "gold"))
        self.load("2026-03-02", (1, "Ada", "Delphi", "gold"), (2, "Bram", "Corinth", None))
        self.load("2026-03-02", (1, "Ada", "Sparta", "gold"))  # the day's file was wrong: fixed and run again
        self.assertEqual(self.dim(), [(1, "Ada", "Athens", "gold", "2026-03-01", "2026-03-02", 0),
                                      (1, "Ada", "Sparta", "gold", "2026-03-02", OPEN, 1)])

    def test_bad_sources_are_refused(self):
        with self.assertRaisesRegex(Scd2Error, "empty key"):
            self.load("2026-03-01", (None, "Ada", "Athens", "gold"))
        with self.assertRaisesRegex(Scd2Error, "more than once"):
            self.load("2026-03-01", (1, "Ada", "Athens", "gold"), (1, "Ada", "Delphi", "gold"))
        with self.assertRaisesRegex(Scd2Error, "not a date"):
            self.load("3 March", (1, "Ada", "Athens", "gold"))
        with self.assertRaisesRegex(Scd2Error, "no column called town"):
            self.load("2026-03-01", (1, "Ada", "Athens", "gold"), track=["town"])
        with self.assertRaisesRegex(Scd2Error, "no table called nowhere"):
            apply(self.db, "nowhere", "dim", ["id"], "2026-03-01")

    def test_names_are_checked_before_they_reach_sql(self):
        for bad in ('dim"; DROP TABLE src; --', "dim customer", "a.b.c", ""):
            with self.assertRaises(Scd2Error):
                apply(self.db, "src", bad, ["id"], "2026-03-01")
        with self.assertRaises(Scd2Error):
            Plan("src", "dim", ["id; --"], ["city"])
        self.assertEqual(self.db.run("SELECT COUNT(*) FROM src"), [(0,)])

    def test_a_source_column_cannot_take_one_of_our_names(self):
        self.db.run("CREATE TABLE odd (id INTEGER, valid_to TEXT)")
        with self.assertRaisesRegex(Scd2Error, "called valid_to"):
            apply(self.db, "odd", "dim", ["id"], "2026-03-01")

    def test_composite_keys(self):
        self.db.run("CREATE TABLE price (shop TEXT, item TEXT, price REAL)")
        put = lambda *rows: (self.db.run("DELETE FROM price"), [self.db.run("INSERT INTO price VALUES (?, ?, ?)", r) for r in rows])
        put(("north", "figs", 2.0), ("south", "figs", 2.5))
        apply(self.db, "price", "dim_price", ["shop", "item"], "2026-03-01")
        put(("north", "figs", 2.0), ("south", "figs", 3.0))
        c = apply(self.db, "price", "dim_price", ["shop", "item"], "2026-03-02")
        self.assertEqual((c["changed"], c["unchanged"]), (1, 1))
        rows = self.db.run("SELECT shop, price, is_current FROM dim_price ORDER BY dim_price_sk")
        self.assertEqual([(a, b, int(c)) for a, b, c in rows], [("north", 2.0, 1), ("south", 2.5, 0), ("south", 3.0, 1)])

    def test_surrogate_keys_never_repeat(self):
        self.load("2026-03-01", (1, "Ada", "Athens", "gold"), (2, "Bram", "Corinth", None))
        self.load("2026-03-02", (1, "Ada", "Delphi", "gold"), (3, "Chidi", "Delphi", None))
        keys = [r[0] for r in self.db.run("SELECT dim_sk FROM dim")]
        self.assertEqual(sorted(keys), [1, 2, 3, 4])


def history(seed, keys=30, days=14):
    """A made-up fortnight: every day some rows change, some go and some come back."""
    r = random.Random(seed)
    cities, tiers = ["Athens", "Corinth", "Delphi", "Sparta", None], ["gold", "silver", None]
    live = {k: [f"name{k}", r.choice(cities), r.choice(tiers)] for k in range(1, keys + 1)}
    gone, out = {}, {}
    for d in range(1, days + 1):
        for k in list(live):
            roll = r.random()
            if roll < 0.12:
                live[k][1] = r.choice(cities)
            elif roll < 0.18:
                live[k][2] = r.choice(tiers)
            elif roll < 0.23:
                gone[k] = live.pop(k)
        for k in list(gone):
            if r.random() < 0.25:
                live[k] = gone.pop(k)
        out[f"2026-03-{d:02d}"] = sorted((k, *v) for k, v in live.items())
    return out


class RebuildTests(Case):
    def fill(self, snaps):
        self.db.run("CREATE TABLE hist (snapshot_date TEXT, id INTEGER, name TEXT, city TEXT, tier TEXT)")
        for day, rows in snaps.items():
            for row in rows:
                self.db.run("INSERT INTO hist VALUES (?, ?, ?, ?, ?)", (day, *row))

    def test_as_of_any_day_gives_back_that_days_snapshot(self):
        for seed in (1, 2, 3):
            with self.subTest(seed=seed):
                self.db.run("DROP TABLE IF EXISTS hist")
                snaps = history(seed)
                self.fill(snaps)
                list(rebuild(self.db, "hist", "dim", ["id"], replace=True))
                for day, rows in snaps.items():
                    cols, got = as_of(self.db, "dim", day, ["id"])
                    self.assertEqual(cols[1:5], ["id", "name", "city", "tier"])
                    self.assertEqual([r[1:5] for r in got], rows, day)
                # every key has at most one current row, and no two of its rows overlap
                self.assertEqual(self.db.run("SELECT id FROM dim WHERE is_current = 1 GROUP BY id HAVING COUNT(*) > 1"), [])
                self.assertEqual(self.db.run("SELECT a.id FROM dim a JOIN dim b ON a.id = b.id AND a.dim_sk < b.dim_sk "
                                             "WHERE a.valid_from < b.valid_to AND b.valid_from < a.valid_to"), [])

    def test_rebuild_matches_loading_day_by_day(self):
        snaps = history(7, keys=12, days=8)
        self.fill(snaps)
        for day, rows in snaps.items():
            self.load(day, *rows)
        by_day = self.dim()
        self.db.run("ALTER TABLE dim RENAME TO dim_daily")
        days = [day for day, _ in rebuild(self.db, "hist", "dim", ["id"])]
        self.assertEqual(days, list(snaps))
        self.assertEqual(self.dim(), by_day)

    def test_rebuild_will_not_overwrite_unless_told(self):
        self.fill(history(4, keys=3, days=2))
        list(rebuild(self.db, "hist", "dim", ["id"]))
        with self.assertRaisesRegex(Scd2Error, "already there"):
            list(rebuild(self.db, "hist", "dim", ["id"]))
        list(rebuild(self.db, "hist", "dim", ["id"], replace=True))

    def test_the_dimension_keeps_the_history_tables_types(self):
        self.fill(history(4, keys=3, days=2))
        list(rebuild(self.db, "hist", "dim", ["id"]))
        types = {k: v.upper() for k, v in self.db.columns("dim").items()}
        self.assertIn(types["id"], ("INTEGER", "BIGINT"))
        self.assertIn(types["city"], ("TEXT", "VARCHAR"))


@unittest.skipUnless(duckdb, "duckdb is not installed")
class DuckApplyTests(ApplyTests):
    dialect = "duckdb"


@unittest.skipUnless(duckdb, "duckdb is not installed")
class DuckRebuildTests(RebuildTests):
    dialect = "duckdb"


class FabricSqlTests(unittest.TestCase):
    def setUp(self):
        self.plan = Plan("dbo.stg_customer", "dbo.dim_customer", ["customer_id"], ["city", "tier"], ["name"], dialect="fabric", sk="customer_sk")
        self.types = {"customer_id": "INTEGER", "city": "TEXT", "tier": "TEXT", "name": "nvarchar(50)", "joined": "DATETIME", "spend": "MONEY"}
        self.text = script(self.plan, self.types, "2026-03-02")

    def test_it_says_it_has_not_been_run_there(self):
        self.assertIn("has not been run on one", self.text)
        self.assertIn("DECLARE @as_of date = '2026-03-02';", self.text)

    def test_every_statement_is_there_and_ends_with_a_semicolon(self):
        for start in ("CREATE TABLE [dbo].[dim_customer]", "UPDATE [dbo].[dim_customer] SET valid_to = @as_of, is_current = 0",
                      "DELETE FROM [dbo].[dim_customer]", "INSERT INTO [dbo].[dim_customer]", "MERGE [dbo].[dim_customer] AS d"):
            self.assertIn(start, self.text)
        statements = [s for s in self.text.split(";\n") if s.strip()]
        self.assertEqual(len(statements), 10)  # declare, create, six of form A, merge, insert
        merge = next(s for s in statements if "MERGE" in s)
        for part in ("USING [dbo].[stg_customer] AS s", "WHEN MATCHED AND", "WHEN NOT MATCHED BY TARGET", "WHEN NOT MATCHED BY SOURCE AND d.is_current = 1"):
            self.assertIn(part, merge)

    def test_names_are_bracketed_and_the_marker_is_a_variable(self):
        self.assertNotIn('"', self.text)
        self.assertNotIn("?", self.text)
        self.assertNotIn("{D}", self.text)
        self.assertIn("s.[customer_id] = [dbo].[dim_customer].[customer_id]", self.text)

    def test_only_types_a_fabric_warehouse_takes(self):
        self.assertIn("[customer_sk] bigint IDENTITY NOT NULL", self.text)
        self.assertNotIn("IDENTITY(", self.text)
        plan = Plan("s", "d", ["customer_id"], ["city", "name", "joined", "spend"], dialect="fabric")
        ddl = plan.create(self.types).lower()
        for banned in ("nvarchar", "datetime ", "datetime,", "money", "text", "primary key", "autoincrement"):
            self.assertNotIn(banned, ddl)
        self.assertIn("[joined] datetime2(6)", ddl)
        self.assertIn("valid_from date not null", ddl)
        self.assertIn("is_current bit not null", ddl)

    def test_the_identity_column_is_left_out_of_the_insert(self):
        insert = self.plan.open()
        self.assertNotIn("customer_sk", insert)
        self.assertNotIn("ROW_NUMBER", insert)

    def test_keep_drops_the_delete_branches(self):
        plan = Plan("s", "d", ["id"], ["city"], deletes="keep", dialect="fabric")
        self.assertNotIn("NOT MATCHED BY SOURCE", plan.merge())
        self.assertEqual(len(plan.steps()), 3)


class CliTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name) / "wh.db")
        con = sqlite3.connect(self.path)
        con.execute("CREATE TABLE stg (id INTEGER, city TEXT)")
        con.executemany("INSERT INTO stg VALUES (?, ?)", [(1, "Athens"), (2, "Corinth")])
        con.commit()
        con.close()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_apply_then_as_of(self):
        base = ("--db", self.path, "--source", "stg", "--dim", "dim_place", "--key", "id")
        code, out, _ = self.run_cli("apply", *base, "--as-of", "2026-03-01")
        self.assertEqual((code, out.strip()), (0, "2026-03-01  2 new, 0 changed, 0 gone, 0 back, 0 unchanged  -> 2 rows"))
        con = sqlite3.connect(self.path)
        con.execute("UPDATE stg SET city = 'Delphi' WHERE id = 2")
        con.commit()
        con.close()
        code, out, _ = self.run_cli("apply", *base, "--as-of", "2026-03-02")
        self.assertIn("1 changed", out)
        code, out, _ = self.run_cli("as-of", "--db", self.path, "--dim", "dim_place", "--date", "2026-03-01", "--order", "id")
        lines = out.splitlines()
        self.assertEqual(lines[0].split(), ["dim_place_sk", "id", "city", "valid_from", "valid_to", "is_current"])
        self.assertEqual([l.split()[2] for l in lines[1:]], ["Athens", "Corinth"])

    def test_errors_go_to_stderr_with_code_2(self):
        code, out, err = self.run_cli("apply", "--db", self.path, "--source", "stg", "--dim", "dim_place", "--key", "nope", "--as-of", "2026-03-01")
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err.strip(), "scd2: stg has no column called nope")

    def test_sql_prints_what_apply_runs(self):
        code, out, _ = self.run_cli("sql", "--db", self.path, "--source", "stg", "--dim", "dim_place", "--key", "id")
        self.assertEqual(code, 0)
        self.assertIn('INSERT INTO "dim_place"', out)
        self.assertIn(":as_of", out)
        code, out, _ = self.run_cli("sql", "--db", self.path, "--source", "stg", "--dim", "dim_place", "--key", "id",
                                    "--dialect", "fabric", "--target-dim", "dbo.dim_place", "--target-source", "dbo.stg_place")
        self.assertIn("MERGE [dbo].[dim_place] AS d", out)


if __name__ == "__main__":
    unittest.main()
