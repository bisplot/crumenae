"""P2 defects of the test campaign, as automated tests: RPC URLs kept as secrets and never returned
(DEF-06), saved keys masked wherever an error or log line is shown (DEF-07), bad input answered
with 400 instead of 500 (DEF-08), report values rounded like the exports (DEF-10), one report
folder per portfolio (DEF-11), and the page router's guard against a late, older render (DEF-05)."""
import csv
import io
import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from crumenae import exports, report, sync
from crumenae.context import Context
from crumenae.http import HttpError
from crumenae.server import ApiError, App, LocalHTTPServer, make_handler

from helpers import TempContext, add_wallet

KEYED = "https://eth-mainnet.g.alchemy.com/v2/SeCrEtRpcKey12345"
KEY = "SeCrEtRpcKey12345"


def dump(obj):
    return json.dumps(obj, default=str)


class RpcUrlSecretTest(unittest.TestCase):
    def setUp(self):
        self.t = TempContext()
        self.ctx = self.t.ctx
        self.app = App(self.ctx)

    def tearDown(self):
        self.t.close()

    def call(self, method, path, body=None):
        return self.app.dispatch(method, path, {}, body)

    def visible(self):
        return dump(self.call("GET", "/api/settings")) + dump(self.call("GET", "/api/networks"))

    def test_through_settings_overrides(self):
        self.call("PUT", "/api/settings", {"network_overrides": {"ethereum": {"rpc_url": KEYED, "explorer_key": "x"}}})
        self.assertEqual(self.ctx.secrets.get("rpc_url:ethereum"), KEYED)
        self.assertNotIn("rpc_url", self.ctx.settings.get("network_overrides")["ethereum"])
        self.assertNotIn(KEY, self.visible())
        self.call("PUT", "/api/settings", {"network_overrides": {"ethereum": {"rpc_url": ""}}})
        self.assertIsNone(self.ctx.secrets.get("rpc_url:ethereum"))                 # empty removes it

    def test_through_the_builtin_network(self):
        self.call("PUT", "/api/networks/ethereum", {"rpc_url": KEYED})
        self.assertEqual(self.ctx.secrets.get("rpc_url:ethereum"), KEYED)
        self.assertNotIn("ethereum", self.ctx.settings.get("network_overrides") or {})
        self.assertNotIn(KEY, self.visible())
        from crumenae.adapters import get_adapter
        self.assertEqual(get_adapter(self.ctx, self.ctx.networks.get("ethereum"))._rpc_url(), KEYED)

    def test_builtin_public_default_is_still_shown(self):
        sol = next(n for n in self.call("GET", "/api/networks") if n["id"] == "solana")
        self.assertTrue(sol["rpc_url_default"].startswith("https://"))

    def test_through_a_custom_network(self):
        self.call("POST", "/api/providers", {"type": "alchemy", "name": "My Alchemy", "api_key": "AlchemyKey9876543"})
        pid = next(p["id"] for p in self.ctx.settings.get("providers"))
        net = self.call("POST", "/api/networks", {
            "id": "mychain", "name": "My chain", "provider": pid, "chain_id": 100, "alchemy_network": "my-mainnet",
            "native_symbol": "XDAI", "rpc_url": KEYED})
        self.assertTrue(net["rpc_url_set"])
        self.assertEqual(self.ctx.secrets.get("rpc_url:mychain"), KEYED)
        self.assertNotIn(KEY, self.ctx.db.scalar("SELECT config FROM custom_networks WHERE id='mychain'"))
        self.assertNotIn(KEY, self.visible())
        self.call("PUT", "/api/networks/mychain", {"name": "My chain 2", "rpc_url": ""})   # empty keeps it
        self.assertEqual(self.ctx.secrets.get("rpc_url:mychain"), KEYED)
        self.call("DELETE", "/api/networks/mychain")
        self.assertIsNone(self.ctx.secrets.get("rpc_url:mychain"))

    def test_urls_stored_by_an_older_version_are_moved(self):
        db = self.ctx.db
        db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('network_overrides', ?)",
                   (json.dumps({"ethereum": {"rpc_url": KEYED}, "base": {"rpc_url": KEYED, "explorer_key": "k"}}),))
        db.execute("INSERT INTO custom_networks(id, config) VALUES('old', ?)",
                   (json.dumps({"name": "Old", "adapter": "evm", "chain_id": 7, "explorer_api": "",
                                "rpc_url": KEYED + "old", "native": {"symbol": "OLD", "name": "OLD", "decimals": 18}}),))
        db.set_meta("rpc_to_secrets_v1", "")
        ctx = Context(self.ctx.data_dir, secrets_backend="file", offline=True)
        try:
            self.assertEqual(ctx.secrets.get("rpc_url:ethereum"), KEYED)
            self.assertEqual(ctx.secrets.get("rpc_url:old"), KEYED + "old")
            self.assertEqual(ctx.settings.get("network_overrides"), {"base": {"explorer_key": "k"}})
            self.assertNotIn(KEY, ctx.db.scalar("SELECT config FROM custom_networks WHERE id='old'"))
            self.assertNotIn(KEY, dump(App(ctx).dispatch("GET", "/api/networks", {}, None)))
        finally:
            ctx.db.close()


class MaskingTest(unittest.TestCase):
    def setUp(self):
        self.t = TempContext()
        self.ctx = self.t.ctx
        self.ctx.secrets.set("etherscan_api_key", "EtherscanKey0001")
        self.ctx.secrets.set("rpc_url:ethereum", KEYED)

    def tearDown(self):
        self.t.close()

    def test_url_parameters(self):
        for name in ("token", "access_token", "apiKey", "auth"):
            text = str(HttpError(401, "denied", f"https://x.example/api?{name}=abc123secret&q=1"))
            self.assertNotIn("abc123secret", text, name)
            self.assertIn("q=1", text)

    def test_saved_keys_masked_everywhere(self):
        msg = f"HTTP 403: invalid key EtherscanKey0001 for /v2/{KEY}"
        self.assertEqual(self.ctx.redact(msg).count("***"), 2)
        self.ctx.log(msg, "error")
        rows = App(self.ctx).dispatch("GET", "/api/log", {}, None)
        self.assertNotIn("EtherscanKey0001", dump(rows))
        self.assertNotIn(KEY, dump(rows))
        w = add_wallet(self.ctx, "ethereum", "0x" + "ab" * 20)
        self.ctx.db.execute("UPDATE wallets SET last_error=?, last_warning=? WHERE id=?", (msg, msg, w["id"]))   # old version
        seen = dump(App(self.ctx).dispatch("GET", "/api/wallets", {}, None)) + \
            dump(App(self.ctx).dispatch("GET", "/api/dashboard", {}, None))
        self.assertNotIn("EtherscanKey0001", seen)
        self.assertNotIn(KEY, seen)
        runner = sync.JobRunner(self.ctx)

        def job(log):
            log(msg)
            raise RuntimeError(msg)
        j = runner.start("sync", job)
        for _ in range(100):
            if j.finished_at is not None:
                break
            time.sleep(0.02)
        self.assertIsNotNone(j.finished_at)
        self.assertNotIn("EtherscanKey0001", dump(j.public()))
        self.assertNotIn(KEY, dump(j.public()))
        self.assertIn("***", str(j.error))

    def test_500_body(self):
        app = App(self.ctx)
        app.routes = [(m, rx, (lambda **_: (_ for _ in ()).throw(RuntimeError("boom EtherscanKey0001"))))
                      if rx.pattern == "^/api/status$" else (m, rx, fn) for m, rx, fn in app.routes]
        httpd = LocalHTTPServer(("127.0.0.1", 0), None)
        port = httpd.server_address[1]
        httpd.RequestHandlerClass = make_handler(app, [f"127.0.0.1:{port}"])
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=10)
            body = e.exception.read().decode()
            self.assertEqual(e.exception.code, 500)
            self.assertNotIn("EtherscanKey0001", body)
            self.assertIn("***", body)
        finally:
            httpd.shutdown()
            httpd.server_close()


class BadInputTest(unittest.TestCase):
    def setUp(self):
        self.t = TempContext(offline=True)
        self.ctx = self.t.ctx
        self.app = App(self.ctx)
        self.w = add_wallet(self.ctx, "manual", "", label="Ledger Live")
        self.app.dispatch("PUT", f"/api/manual/{self.w['id']}", {},
                          {"year": "2025", "entries": [{"symbol": "DOT", "amount": "1"}]})

    def tearDown(self):
        self.t.close()

    def status(self, method, path, body=None):
        try:
            self.app.dispatch(method, path, {}, body)
        except ApiError as e:
            return e.status
        return 200

    def test_array_bodies(self):
        for method, path in (("PUT", f"/api/wallets/{self.w['id']}"), ("PUT", "/api/transactions/1"),
                             ("PUT", f"/api/manual/{self.w['id']}"), ("PUT", "/api/assets/manual:DOT"),
                             ("POST", "/api/wallets"), ("PUT", "/api/settings"), ("POST", "/api/networks")):
            self.assertEqual(self.status(method, path, [1, 2]), 400, path)

    def test_wallet_ids_and_mapping(self):
        self.assertEqual(self.status("POST", "/api/jobs/sync", {"wallet_ids": ["x"]}), 400)
        self.assertEqual(self.status("POST", "/api/jobs/sync", {"wallet_ids": "1"}), 400)
        self.assertEqual(self.status("PUT", "/api/assets/manual:DOT", {"coingecko_id": 12345}), 400)

    def test_years(self):
        for y in ("0000", "9999", "1900"):
            for path in (f"/api/years/{y}", f"/api/report/{y}", f"/api/report/{y}/rw_crypto.csv"):
                self.assertEqual(self.status("GET", path), 400, path)
            self.assertEqual(self.status("POST", f"/api/report/{y}/write"), 400)


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.t = TempContext(offline=True)
        self.ctx = self.t.ctx
        self.ctx.settings.set("first_fiscal_year", 2025)
        app = App(self.ctx)
        for label, pf, amount in (("Ledger", "Personal", "3.3333"), ("Kraken", "Client A", "1.7777")):
            w = add_wallet(self.ctx, "manual", "", label=label, portfolio=pf)
            app.dispatch("PUT", f"/api/manual/{w['id']}", {},
                         {"year": "2025", "entries": [{"symbol": "EUR", "amount": amount}]})
        sync.recompute(self.ctx, lambda m: None)

    def tearDown(self):
        self.t.close()

    def test_values_rounded_like_the_exports(self):
        rep = {r["wallet"]: r["value_eur"] for r in csv.DictReader(io.StringIO(report.balances_csv(self.ctx, 2025)))
               if r.get("value_eur")}
        exp = {r["wallet"]: r["value_eur"] for r in csv.DictReader(io.StringIO(exports.balances_csv(self.ctx, 2025)))}
        self.assertTrue(rep)
        for wallet, value in rep.items():
            self.assertRegex(value, r"^-?\d+\.\d{2}$")
            self.assertEqual(value, exp[wallet])

    def test_folder_per_portfolio(self):
        full = report.write_folder(self.ctx, 2025)
        client = report.write_folder(self.ctx, 2025, "Client A")
        self.assertNotEqual(full, client)
        self.assertEqual(client.name, "crypto_report_TY2025_client-a")
        self.assertTrue((full / "year_end_balances.csv").exists() and (client / "year_end_balances.csv").exists())
        self.assertIn("Ledger", (full / "year_end_balances.csv").read_text(encoding="utf-8"))
        self.assertNotIn("Ledger", (client / "year_end_balances.csv").read_text(encoding="utf-8"))


class RouterGuardTest(unittest.TestCase):
    def test_route_renders_off_page_and_drops_stale_results(self):
        js = (Path(__file__).parent.parent / "web" / "app.js").read_text(encoding="utf-8")
        body = js[js.index("async function route("):]
        body = body[:body.index("\n  }\n")]
        self.assertIn("++state.routeSeq", body)
        self.assertIn("if (seq !== state.routeSeq) return;", body)
        self.assertLess(body.index("seq !== state.routeSeq"), body.index("fill(host, view)"))


if __name__ == "__main__":
    unittest.main()
