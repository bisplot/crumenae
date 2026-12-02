"""Defects of the re-test after the second campaign, as automated tests: custom network decimals,
chain id and links (DEF-31), an unknown or mis-cased portfolio on the exports and pages (DEF-32),
provider fields coerced by str() and bool() (DEF-33) and unchecked price ids (DEF-34)."""
import csv
import io
import unittest
from decimal import Decimal

from crumenae import exports, sync
from crumenae.server import ApiError, App
from crumenae.util import as_flag, as_text, as_whole, scaled

from helpers import TempContext, add_wallet

EVM = {"id": "qa-chain", "name": "QA chain", "chain_id": 999001, "native_symbol": "QAC",
       "explorer_api": "https://api.qa.example/api"}


class AppTest(unittest.TestCase):
    def setUp(self):
        self.t = TempContext(offline=True)
        self.ctx = self.t.ctx
        self.app = App(self.ctx)

    def tearDown(self):
        self.t.close()

    def call(self, method, path, body=None, query=None):
        return self.app.dispatch(method, path, query or {}, body)

    def status(self, method, path, body=None, query=None):
        try:
            self.call(method, path, body, query)
            return 200
        except ApiError as e:
            return e.status


class CustomNetworkTest(AppTest):
    """DEF-31: decimals -5 turned 1.5 ETH into 1.5e23, 1,000,000 overflowed every sync; chain ids
    true, -1 and 10^30 and javascript: explorer links were stored."""
    def setUp(self):
        super().setUp()
        self.provider = self.call("POST", "/api/providers", {
            "name": "QA explorer", "type": "etherscan", "base_url": "https://api.qa.example/api"})["id"]

    def test_why_it_matters(self):
        self.assertEqual(scaled(1500000000000000000, -5), Decimal("1.5E+23"))

    def test_decimals(self):
        for path_body in (EVM, dict(EVM, provider=self.provider)):
            for i, dec in enumerate((-5, 37, 1000000, "abc", 18.7, True, "1e3")):
                with self.subTest(provider="provider" in path_body, decimals=dec):
                    body = dict(path_body, id=f"qa-d{i}", native_decimals=dec)
                    self.assertEqual(self.status("POST", "/api/networks", body), 400)
                    self.assertNotIn(f"qa-d{i}", [n.id for n in self.ctx.networks.all()])
        for i, (dec, expected) in enumerate(((None, 18), ("", 18), (0, 0), ("6", 6), (36, 36))):
            with self.subTest(decimals=dec):
                n = self.call("POST", "/api/networks", dict(EVM, id=f"qa-ok{i}", native_decimals=dec))
                self.assertEqual(n["native"]["decimals"], expected)

    def test_chain_id(self):
        for path_body in (EVM, dict(EVM, provider=self.provider)):
            for i, cid in enumerate((True, -1, 0, 10 ** 30, 2 ** 53, "12.5", None, [1])):
                with self.subTest(provider="provider" in path_body, chain_id=cid):
                    self.assertEqual(self.status("POST", "/api/networks", dict(path_body, id=f"qa-c{i}", chain_id=cid)), 400)
        self.assertEqual(self.call("POST", "/api/networks", dict(EVM, chain_id="42161"))["chain_id"], 42161)

    def test_links_and_flags(self):
        for k in ("tx_url", "address_url"):
            with self.subTest(field=k):
                self.assertEqual(self.status("POST", "/api/networks", dict(EVM, **{k: "javascript:alert(1)"})), 400)
        self.assertEqual(self.status("POST", "/api/networks", dict(EVM, chainid_param="maybe")), 400)
        n = self.call("POST", "/api/networks", dict(EVM, chainid_param="false"))
        self.assertIs(self.ctx.networks.get(n["id"] if "id" in n else "qa-chain").chainid_param, False)
        self.call("POST", "/api/networks", dict(EVM, id="qa-l2", provider=self.provider, l2="false"))
        self.assertFalse(self.ctx.networks.get("qa-l2").cfg.get("l2"))


class PortfolioEverywhereTest(AppTest):
    """DEF-32: the exports and the Year-end page answered "client a" (stored "Client A") or an unknown
    portfolio with headers only; DEF-21 had fixed this for the report only."""
    def setUp(self):
        super().setUp()
        self.ctx.settings.set("first_fiscal_year", 2025)
        w = add_wallet(self.ctx, "manual", "", label="Cassa", portfolio="Client A")
        add_wallet(self.ctx, "manual", "", label="Mine", portfolio="Personal")
        self.call("PUT", f"/api/manual/{w['id']}", {"year": "2025", "entries": [{"symbol": "EUR", "amount": "5"}]})
        sync.recompute(self.ctx, lambda m: None)

    def csv_rows(self, name, portfolio):
        resp = self.call("GET", f"/api/exports/{name}", query={"portfolio": portfolio})
        return list(csv.DictReader(io.StringIO(resp.data.decode("utf-8-sig"))))

    def test_exports_find_the_stored_name(self):
        balances = exports.balances_name(self.ctx, 2025)
        for name in ("wallets.csv", balances):
            with self.subTest(name=name):
                exact = self.csv_rows(name, "Client A")
                self.assertEqual([r["wallet"] for r in exact], ["Cassa"])
                for spelling in ("client a", " CLIENT A "):
                    self.assertEqual(self.csv_rows(name, spelling), exact)

    def test_unknown_portfolio_is_a_400_everywhere(self):
        for path in ("/api/exports/wallets.csv", "/api/exports/transactions_2025.csv",
                     f"/api/exports/{exports.balances_name(self.ctx, 2025)}", "/api/years/2025", "/api/dashboard",
                     "/api/history", "/api/transactions", "/api/report/2025"):
            with self.subTest(path=path):
                with self.assertRaises(ApiError) as cm:
                    self.call("GET", path, query={"portfolio": "Client B"})
                self.assertEqual(cm.exception.status, 400)
                self.assertIn("Client A", str(cm.exception))

    def test_all_portfolios_unchanged(self):
        self.assertEqual(len(self.csv_rows("wallets.csv", "")), 2)
        self.assertEqual(len(self.call("GET", "/api/years/2025")["wallets"]), 2)
        self.assertEqual([x["wallet"]["label"] for x in self.call("GET", "/api/years/2025",
                                                                     query={"portfolio": "client a"})["wallets"]], ["Cassa"])


class ProviderFieldsTest(AppTest):
    """DEF-33: needs_key / chainid_param "false" were saved as true (bool("false")) and an object
    sent as hint or name was saved as the text "{'a': 1}"."""
    def setUp(self):
        super().setUp()
        self.pid = self.call("POST", "/api/providers", {"name": "QA explorer", "type": "etherscan",
                                                        "base_url": "https://api.qa.example/api"})["id"]

    def provider(self):
        return next(p for p in self.call("GET", "/api/providers") if p["id"] == self.pid)

    def test_yes_no_words(self):
        for k in ("needs_key", "chainid_param"):
            for value, expected in (("false", False), ("true", True), (0, False), (True, True)):
                with self.subTest(field=k, value=value):
                    self.assertIs(self.call("PUT", f"/api/providers/{self.pid}", {k: value})[k], expected)
            self.assertEqual(self.status("PUT", f"/api/providers/{self.pid}", {k: "maybe"}), 400)

    def test_text_fields(self):
        before = self.provider()
        for body in ({"name": ["x"]}, {"hint": {"a": 1}}, {"link": 5}, {"base_url": {"u": 1}}, {"type": 3},
                     {"link": "javascript:alert(1)"}, {"base_url": "file:///etc/passwd"}):
            with self.subTest(body=body):
                self.assertEqual(self.status("PUT", f"/api/providers/{self.pid}", body), 400)
        self.assertEqual(self.provider(), before)   # nothing stored
        self.assertEqual(self.status("POST", "/api/providers", {"name": {"a": 1}, "type": "etherscan"}), 400)
        p = self.call("PUT", f"/api/providers/{self.pid}", {"hint": "  Free plan  ", "link": "https://qa.example/key"})
        self.assertEqual((p["hint"], p["link"], p["name"]), ("Free plan", "https://qa.example/key", "QA explorer"))


class PriceIdTest(AppTest):
    """DEF-34: a 5,000-character CoinGecko id was stored and would go into CoinGecko URLs."""
    def setUp(self):
        super().setUp()
        w = add_wallet(self.ctx, "manual", "")
        self.call("PUT", f"/api/manual/{w['id']}", {"year": "now", "entries": [{"symbol": "QAT", "amount": "1"}]})
        self.key = "manual:QAT"

    def test_shapes(self):
        for body in ({"coingecko_id": "x" * 101}, {"coingecko_id": "../coins/list?x="}, {"coingecko_id": "usd coin"},
                     {"binance_symbol": "BTC/USDT"}, {"binance_symbol": "B" * 21}, {"coingecko_id": 5}):
            with self.subTest(body=body):
                self.assertEqual(self.status("PUT", f"/api/assets/{self.key}", body), 400)
        a = self.call("PUT", f"/api/assets/{self.key}", {"coingecko_id": " USD-Coin ", "binance_symbol": "usdc"})
        self.assertEqual((a["coingecko_id"], a["binance_symbol"], a["status"]), ("usd-coin", "USDC", "mapped"))
        a = self.call("PUT", f"/api/assets/{self.key}", {"coingecko_id": "", "binance_symbol": ""})
        self.assertEqual((a["coingecko_id"], a["binance_symbol"], a["status"]), (None, None, "unmapped"))


class HelperTest(unittest.TestCase):
    def test_shared_parsers(self):
        self.assertEqual(as_whole(" 42 ", "n"), 42)
        for bad in (True, 1.5, "²", "-1", "1e3", None, [1]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                as_whole(bad, "n")
        self.assertIs(as_flag("FALSE", "f"), False)
        self.assertIs(as_flag(None, "f"), False)
        with self.assertRaises(ValueError):
            as_flag(2, "f")
        self.assertEqual(as_text("  abc  ", "t", 2), "ab")
        self.assertEqual(as_text(None, "t"), "")
        with self.assertRaises(ValueError):
            as_text({"a": 1}, "t")


if __name__ == "__main__":
    unittest.main()
