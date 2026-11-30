"""P1 defects of the test campaign, as automated tests: settings validated before anything is saved
(DEF-02/03), settings broken by older versions repaired on open, manual balances that are not
numbers refused and never turned into a NaN total (DEF-01), CSV cells safe for spreadsheets (DEF-04)."""
import csv
import io
import unittest

from crumenae import exports, report, sync, views, yearend
from crumenae.context import Context
from crumenae.server import ApiError, App
from crumenae.util import csv_cell

from helpers import TempContext, add_wallet


class SettingsValidationTest(unittest.TestCase):
    def setUp(self):
        self.t = TempContext()
        self.ctx = self.t.ctx
        self.app = App(self.ctx)

    def tearDown(self):
        self.t.close()

    def put(self, body):
        return self.app.dispatch("PUT", "/api/settings", {}, body)

    def refused(self, body):
        with self.assertRaises(ApiError) as e:
            self.put(body)
        self.assertEqual(e.exception.status, 400)
        return str(e.exception)

    def test_ic_rate(self):
        for bad in ("Infinity", "NaN", "-1", "0.5", "abc", ""):
            self.assertIn("between 0 and 0.1", self.refused({"ic_rate": bad}), bad)
        self.assertEqual(self.ctx.settings.get("ic_rate"), "0.002")              # untouched
        self.put({"ic_rate": "0,003"})                                             # comma decimal
        self.assertEqual(self.ctx.settings.get("ic_rate"), "0.003")

    def test_rate_limits_not_finite(self):
        for bad in ("nan", "inf", "-inf"):
            for field in ("rate", "per_day"):
                self.refused({"rate_limits": {"esplora": {"rate": 3, "unit": "second", field: bad}}})
        self.assertEqual(self.ctx.settings.get("rate_limits"), {})

    def test_providers_refused_and_nothing_stored(self):
        self.assertIn("API providers", self.refused({"providers": [{"id": "x", "type": "bogus"}]}))
        self.assertEqual(self.ctx.settings.get("providers"), [])
        self.assertIsInstance(self.app.dispatch("GET", "/api/settings", {}, None)["settings"], dict)   # still readable

    def test_one_bad_key_stores_nothing(self):
        self.refused({"ic_rate": "0.004", "snapshot_tolerance_seconds": "forever"})
        self.assertEqual(self.ctx.settings.get("ic_rate"), "0.002")
        self.refused({"snapshot_tolerance_seconds": 999999})                       # more than a day


class RepairOnOpenTest(unittest.TestCase):
    def test_settings_broken_by_an_older_version_are_repaired(self):
        t = TempContext()
        try:
            db = t.ctx.db
            for key, value in (("ic_rate", '"Infinity"'),
                               ("providers", '[{"id": "etherscan", "type": "bogus", "base_url": "ftp://x"}]'),
                               ("rate_limits", '{"esplora": {"unit": "second", "rate": NaN, "per_day": null},'
                                               ' "etherscan": {"unit": "second", "rate": 3, "per_day": 100000}}')):
                db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", (key, value))
            man = add_wallet(t.ctx, "manual", "", label="Ledger Live")
            db.execute("INSERT INTO snapshots(wallet_id, taken_at, asset_key, amount, source, note)"
                       " VALUES(?,?,?,?,?,?)", (man["id"], 1767221999, "manual:DOT", "NaN", "manual", ""))
            ctx = Context(t.ctx.data_dir, secrets_backend="file", offline=True)    # reopen: repair runs
            s = App(ctx).dispatch("GET", "/api/settings", {}, None)["settings"]
            self.assertEqual((s["ic_rate"], s["providers"]), ("0.002", []))
            self.assertEqual(list(s["rate_limits"]), ["etherscan"])                 # the valid entry is kept
            self.assertEqual(ctx.db.scalar("SELECT COUNT(*) FROM snapshots WHERE amount='NaN'"), 1)   # kept: flagged
            self.assertIn("IC rate", ctx.db.get_meta("settings_repaired"))
            ctx.db.close()
        finally:
            t.close()


class ManualAmountsTest(unittest.TestCase):
    def setUp(self):
        self.t = TempContext(offline=True)
        self.ctx = self.t.ctx
        self.ctx.settings.set("first_fiscal_year", 2025)
        self.app = App(self.ctx)
        self.man = add_wallet(self.ctx, "manual", "", label="Ledger Live")

    def tearDown(self):
        self.t.close()

    def put(self, amount):
        return self.app.dispatch("PUT", f"/api/manual/{self.man['id']}", {},
                                 {"year": "2025", "entries": [{"symbol": "DOT", "amount": amount}]})

    def test_not_a_number_or_negative_is_refused(self):
        for bad in ("NaN", "Infinity", "-50", "abc"):
            with self.assertRaises(ApiError) as e:
                self.put(bad)
            self.assertIn("must be a number ≥ 0", str(e.exception), bad)
        self.assertEqual(self.ctx.db.scalar("SELECT COUNT(*) FROM snapshots"), 0)
        self.put("108")
        self.assertEqual(self.ctx.db.scalar("SELECT amount FROM snapshots"), "108")

    def test_an_old_nan_balance_never_becomes_a_total(self):
        self.put("108")
        self.ctx.db.execute("UPDATE snapshots SET amount='NaN'")                   # as stored by an older version
        sync.recompute(self.ctx, lambda m: None)
        totals = yearend.wallet_totals(self.ctx, 2025)[self.man["id"]]
        self.assertFalse(totals["complete"])
        self.assertNotIn("nan", str(totals["value"]).lower())
        flags = [f for w in views.year_detail(self.ctx, 2025)["wallets"] for a in w["assets"] for f in a["flags"]]
        self.assertTrue(any(f.startswith("⛔ Invalid amount") for f in flags))


class SafeCsvTest(unittest.TestCase):
    def test_cells(self):
        for text in ('=HYPERLINK("http://evil.example","x")', "+cmd|' /C calc'!A0", "-cmd", "@SUM(A1:A9)", "\t=1"):
            self.assertEqual(csv_cell(text), "'" + text)
        for keep in ("-1.5", "-0.000021", "+2", "1e-7", "2500.00", "Ledger", "", 3, None):
            self.assertEqual(csv_cell(keep), "" if keep is None else keep)

    def test_exports_and_report(self):
        t = TempContext(offline=True)
        try:
            ctx = t.ctx
            ctx.settings.set("first_fiscal_year", 2025)
            w = add_wallet(ctx, "manual", "", label='=HYPERLINK("http://evil.example","click")')
            App(ctx).dispatch("PUT", f"/api/manual/{w['id']}", {}, {"year": "2025", "entries": [{"symbol": "DOT", "amount": "3"}]})
            sync.recompute(ctx, lambda m: None)
            texts = [exports.wallets_csv(ctx), report.balances_csv(ctx, 2025)]
            for text in texts:
                cells = [c for row in csv.reader(io.StringIO(text)) for c in row]
                self.assertTrue(any(c.startswith("'=HYPERLINK") for c in cells))
                self.assertFalse([c for c in cells if c and (c[0] == "=" or (c[0] in "+-@" and not c[1:2].isdigit()))])
        finally:
            t.close()


if __name__ == "__main__":
    unittest.main()
