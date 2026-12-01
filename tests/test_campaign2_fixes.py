"""Defects of the second test campaign, as automated tests: absurd manual amounts that broke the
year-end (DEF-20), an empty report for an unknown portfolio or a year without values (DEF-21),
integer inputs (DEF-22) and wrong JSON types (DEF-23) answered with 500, the archive RPC URL and
file:// URLs (DEF-24), unchecked built-in network edits (DEF-25), a deeply nested JSON body
(DEF-26), "false" read as true (DEF-27), HTTP methods, missing files and the Server header
(DEF-28), the report year on the command line (DEF-29) and parallel adds of one address (DEF-30)."""
import contextlib
import gc
import io
import os
import socket
import tempfile
import threading
import unittest
import warnings
from decimal import Decimal
from pathlib import Path

from crumenae import report, sync
from crumenae.__main__ import main
from crumenae.http import HttpClient, HttpError
from crumenae.server import ApiError, App, LocalHTTPServer, make_handler
from crumenae.util import now, valid_amount

from helpers import TempContext, add_wallet

HUGE = "99999999999999999999"   # beyond SQLite's 64-bit INTEGER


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


class ManualAmountTest(AppTest):
    """DEF-20: "1e999999" was stored (a million digits) and broke the recompute, report and export."""
    def setUp(self):
        super().setUp()
        self.ctx.settings.set("first_fiscal_year", 2025)
        self.w = add_wallet(self.ctx, "manual", "", label="Cassa")
        self.call("PUT", f"/api/manual/{self.w['id']}", {"year": "2025", "entries": [{"symbol": "ADA", "amount": "1200"}]})

    def entries(self):
        return [(e["asset_key"], e["amount"]) for e in self.call("GET", f"/api/manual/{self.w['id']}")["entries"]]

    def test_absurd_amounts_are_refused_and_nothing_is_stored(self):
        before = self.entries()
        for amount in ("1e999999", "1e31", "1e-999999", "1e-40", "1" + "0" * 70, "1." + "1" * 70):
            with self.subTest(amount=amount):
                self.assertEqual(self.status("PUT", f"/api/manual/{self.w['id']}",
                                             {"year": "2025", "entries": [{"symbol": "ADA", "amount": amount}]}), 400)
        self.assertEqual(self.entries(), before)

    def test_real_amounts_are_kept_exactly(self):
        for amount in ("0", "1000000000000000", "0.000000000000000001", "1e30", "12,5"):
            with self.subTest(amount=amount):
                self.assertEqual(self.status("PUT", f"/api/manual/{self.w['id']}",
                                             {"year": "2025", "entries": [{"symbol": "ADA", "amount": amount}]}), 200)
                self.assertEqual(Decimal(self.entries()[0][1]), Decimal(amount.replace(",", ".")))

    def test_year_end_report_and_export_still_work(self):
        self.call("PUT", f"/api/manual/{self.w['id']}", {"year": "2025", "entries": [{"symbol": "ADA", "amount": "1e30"}]})
        sync.recompute(self.ctx, lambda m: None)
        self.assertEqual(report.build(self.ctx, 2025)["wallets"][0]["label"], "Cassa")
        self.assertIn("Cassa", report.balances_csv(self.ctx, 2025))

    def test_valid_amount(self):
        self.assertEqual(valid_amount(" 1,5 "), Decimal("1.5"))
        self.assertEqual(valid_amount("0E+999999"), Decimal(0))
        for bad in ("NaN", "Infinity", "-1", "abc", "", None, "1e999999"):
            self.assertIsNone(valid_amount(bad), bad)


class ReportPortfolioTest(AppTest):
    """DEF-21: "client a" (the portfolio is "Client A") or a year without values gave an empty report
    with no flag, which reads as "nothing to declare"."""
    def setUp(self):
        super().setUp()
        self.ctx.settings.set("first_fiscal_year", 2025)
        w = add_wallet(self.ctx, "manual", "", label="Cassa", portfolio="Client A")
        self.call("PUT", f"/api/manual/{w['id']}", {"year": "2025", "entries": [{"symbol": "EUR", "amount": "5"}]})
        sync.recompute(self.ctx, lambda m: None)

    def test_case_and_spaces_find_the_stored_portfolio(self):
        for name in ("Client A", "client a", " CLIENT A "):
            rep = report.build(self.ctx, 2025, name)
            self.assertEqual(rep["portfolio"], "Client A")
            self.assertEqual([w["label"] for w in rep["wallets"]], ["Cassa"])
            self.assertEqual(rep["flags"], [])
        folder = report.write_folder(self.ctx, 2025, "client a")
        self.assertEqual(folder.name, "crypto_report_TY2025_client-a")

    def test_unknown_portfolio_is_an_error_not_an_empty_report(self):
        for path in ("/api/report/2025", "/api/report/2025/rw_crypto.csv", "/api/report/2025/year_end_balances.csv"):
            with self.subTest(path=path):
                with self.assertRaises(ApiError) as cm:
                    self.call("GET", path, query={"portfolio": "Client B"})
                self.assertEqual(cm.exception.status, 400)
                self.assertIn("Client A", str(cm.exception))   # the known names are listed
        with self.assertRaises(report.UnknownPortfolio):
            report.write_folder(self.ctx, 2025, "Client B")
        self.assertFalse((self.ctx.data_dir / "reports" / "crypto_report_TY2025_client-b").exists())

    def test_year_without_values_is_flagged(self):
        rep = report.build(self.ctx, 2010)
        self.assertTrue(rep["flags"] and rep["flags"][0].startswith("⛔ No year-end values for TY2010"))
        self.assertIn("⛔ No year-end values for TY2010", report.evidence_md(self.ctx, rep))
        year = self.ctx.calendar.last_completed_year(now()) + 1   # the running fiscal year
        self.assertTrue(report.build(self.ctx, year)["flags"][0].startswith(f"⛔ TY{year} is not over"))

    def cli(self, *args):
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out), warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)   # the command's own database, closed at exit
            try:
                main(["--data-dir", str(self.ctx.data_dir)] + list(args))
                code = 0
            except SystemExit as e:
                code = e.code
            gc.collect()
        return code, out.getvalue() + err.getvalue()

    def test_command_line(self):
        code, text = self.cli("report", "2025", "--portfolio", "Client B")
        self.assertIn("Report not written: unknown portfolio 'Client B'", str(code))
        code, text = self.cli("report", "2010")
        self.assertEqual(code, 0)
        self.assertIn("⛔ No year-end values for TY2010", text)
        # DEF-29: a year out of range is a usage error, not a traceback
        for year in ("99999", "²", "1900"):
            code, text = self.cli("report", year)
            self.assertEqual(code, 2, year)
            self.assertIn("is not a year between 1970 and 2100", text)
            self.assertNotIn("Traceback", text)


class StalePortfolioUiTest(unittest.TestCase):
    def test_a_saved_portfolio_that_no_longer_exists_goes_back_to_all(self):
        """DEF-21 in the UI: the dropdown showed "All" while pages kept asking for the deleted portfolio
        (an empty report, now a 400). fillPortfolios (run at every start) clears it."""
        js = (Path(__file__).parent.parent / "web" / "app.js").read_text(encoding="utf-8")
        body = js[js.index("function fillPortfolios("):]
        body = body[:body.index("\n  }\n")]
        self.assertIn("!(list || []).includes(current)", body)
        self.assertIn("state.portfolio = ''", body)
        self.assertIn("localStorage.removeItem('cl.portfolio')", body)
        self.assertLess(body.index("state.portfolio = ''"), body.index("fill(sel"))


class IntegerInputTest(AppTest):
    """DEF-22: "²" passes str.isdigit() but not int(); 20 digits overflow SQLite. Both gave 500."""
    def test_ids_in_the_url(self):
        for method, path, body in (("PUT", f"/api/wallets/{HUGE}", {"label": "x"}), ("DELETE", f"/api/wallets/{HUGE}", None),
                                   ("GET", f"/api/manual/{HUGE}", None), ("PUT", f"/api/manual/{HUGE}", {"year": "now"}),
                                   ("PUT", f"/api/transactions/{HUGE}", {"note": "x"})):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.status(method, path, body), 404)

    def test_query_parameters(self):
        for k, v in (("limit", "²"), ("wallet", "²"), ("year", "¹²"), ("offset", HUGE), ("wallet", HUGE), ("limit", "-1")):
            with self.subTest(**{k: v}):
                self.assertEqual(self.status("GET", "/api/transactions", query={k: v}), 400)
        self.assertEqual(self.status("GET", "/api/transactions", query={"limit": "5", "wallet": "", "year": ""}), 200)

    def test_body_numbers(self):
        wallet = {"network": "ethereum", "address": "0x00000000000000000000000000000000000c0a03"}
        for slot in ("²", 10 ** 20, -1, True):
            with self.subTest(slot=slot):
                self.assertEqual(self.status("POST", "/api/wallets", dict(wallet, rw_slot=slot)), 400)
        self.assertEqual(self.call("POST", "/api/wallets", dict(wallet, rw_slot="3"))[0]["rw_slot"], 3)
        self.assertEqual(self.status("PUT", "/api/settings", {"first_fiscal_year": "²"}), 400)
        self.assertEqual(self.status("PUT", "/api/settings", {"snapshot_tolerance_seconds": "³"}), 400)
        self.assertEqual(self.call("PUT", "/api/settings", {"first_fiscal_year": "2024"})["settings"]["first_fiscal_year"], 2024)
        self.assertEqual(self.status("POST", "/api/jobs/assets", {"wallet_ids": ["²"]}), 400)
        self.assertEqual(self.status("POST", "/api/jobs/assets", {"wallet_ids": [int(HUGE)]}), 400)
        w = add_wallet(self.ctx, "manual", "")
        for year in ("²", "99999", "1900", 2025.5):
            with self.subTest(year=year):
                self.assertEqual(self.status("PUT", f"/api/manual/{w['id']}", {"year": year, "entries": []}), 400)


class JsonTypeTest(AppTest):
    """DEF-23: a number where a list or text was expected, or the same item twice, gave 500."""
    def test_wallet_networks(self):
        addr = "0x00000000000000000000000000000000000c0a02"
        for nets in (5, {"a": 1}, "polygon", [None], [1]):
            with self.subTest(networks=nets):
                self.assertEqual(self.status("POST", "/api/wallets", {"networks": nets, "address": addr}), 400)
        created = self.call("POST", "/api/wallets", {"networks": ["polygon", "polygon"], "address": addr})
        self.assertEqual(len(created), 1)
        self.assertEqual(self.status("POST", "/api/wallets", {"network": "base", "address": addr, "label": 5}), 400)

    def test_secret_values(self):
        for value in (12345, {"a": 1}, ["x"], True):
            with self.subTest(value=value):
                self.assertEqual(self.status("PUT", "/api/secrets", {"coingecko_api_key": value}), 400)

    def test_manual_entries(self):
        w = add_wallet(self.ctx, "manual", "")
        path = f"/api/manual/{w['id']}"
        self.call("PUT", path, {"year": "now", "entries": [{"symbol": "BTC", "amount": "1"}]})
        before = self.call("GET", path)["entries"]
        for entries in (["BTC"], {"BTC": 1}, "BTC", [{"symbol": "BTC", "amount": "1"}, {"symbol": "btc", "amount": "2"}],
                        [{"asset_key": 5, "amount": "1"}], [{"symbol": "BTC", "amount": "1", "note": {"a": 1}}]):
            with self.subTest(entries=entries):
                self.assertEqual(self.status("PUT", path, {"year": "now", "entries": entries}), 400)
        self.assertEqual(self.call("GET", path)["entries"], before)

    def test_transaction_fields(self):
        w = add_wallet(self.ctx, "manual", "")
        mid = self.ctx.db.execute("INSERT INTO movements(wallet_id, uid, ts, asset_key, amount, kind)"
                                  " VALUES(?,?,?,?,?,?)", (w["id"], "u1", 1735000000, "manual:BTC", "1", "in")).lastrowid
        for body in ({"category": ["x"]}, {"category": 5}, {"note": {"a": 1}}, {"note": 5}):
            with self.subTest(body=body):
                self.assertEqual(self.status("PUT", f"/api/transactions/{mid}", body), 400)
        self.assertEqual(self.call("PUT", f"/api/transactions/{mid}", {"note": "ok"})["note"], "ok")


class UrlTest(AppTest):
    """DEF-24: "rpc_url:<network>" does not end with "url", so any text was saved; urllib opens file://."""
    def test_archive_rpc_url_must_be_a_url(self):
        for value in ("javascript:alert(1)", "file:///etc/passwd", "ftp://x.example/rpc", "rpc.example"):
            with self.subTest(value=value):
                self.assertEqual(self.status("PUT", "/api/secrets", {"rpc_url:ethereum": value}), 400)
        self.assertIsNone(self.ctx.secrets.get("rpc_url:ethereum"))
        self.call("PUT", "/api/secrets", {"rpc_url:ethereum": "https://rpc.example/v2/key"})
        self.assertEqual(self.ctx.secrets.get("rpc_url:ethereum"), "https://rpc.example/v2/key")

    def test_http_client_reads_no_local_file(self):
        fd, path = tempfile.mkstemp()
        os.write(fd, b"local secret")
        os.close(fd)
        try:
            for url in ("file://" + path, "FILE://" + path, "ftp://example.invalid/x"):
                with self.subTest(url=url):
                    with self.assertRaises(HttpError) as cm:
                        HttpClient(retries=0).request("GET", url, count=False)
                    self.assertIn("unsupported URL scheme", str(cm.exception))
                    self.assertNotIn("local secret", str(cm.exception))
        finally:
            os.unlink(path)


class BuiltinNetworkTest(AppTest):
    """DEF-25: PUT /api/networks/<built-in> stored values that Settings → network_overrides refuses."""
    def overrides(self):
        return self.ctx.settings.get("network_overrides") or {}

    def test_same_rules_as_the_settings(self):
        for body in ({"alchemy_network": "../../evil?x="}, {"alchemy_network": ["x"]}, {"explorer_api": "javascript:x"},
                     {"explorer_key": 5}, {"chainid_param": "yes please"}, {"hidden": {"x": 1}},
                     {"provider": "nope"}, {"explorer_key": "fine", "alchemy_network": "bad name!"}):
            with self.subTest(body=body):
                self.assertEqual(self.status("PUT", "/api/networks/ethereum", body), 400)
                self.assertEqual(self.overrides(), {})   # one bad key stores nothing
        self.call("PUT", "/api/networks/ethereum", {"alchemy_network": "eth-mainnet", "hidden": "false"})
        self.assertEqual(self.overrides().get("ethereum"), {"alchemy_network": "eth-mainnet"})
        self.call("PUT", "/api/networks/ethereum", {"hidden": "true"})
        self.assertIs(self.overrides()["ethereum"]["hidden"], True)


class YesNoTest(AppTest):
    """DEF-27: {"lost": "false"} marked a wallet lost, {"active": "false"} kept it active."""
    def test_words_mean_the_same_everywhere(self):
        w = self.call("POST", "/api/wallets", {"network": "manual", "label": "Cassa"})[0]
        path = f"/api/wallets/{w['id']}"
        for value, expected in (("false", False), ("true", True), ("0", False), ("1", True), (False, False),
                                (True, True), ("FALSE", False), (0, False), (1, True)):
            with self.subTest(value=value):
                got = self.call("PUT", path, {"lost": value, "active": value, "bollo_applied": value})
                self.assertEqual((got["lost"], got["active"], got["bollo_applied"]), (expected,) * 3)
        for value in ("maybe", 2, [True], {"a": 1}):
            with self.subTest(value=value):
                self.assertEqual(self.status("PUT", path, {"lost": value}), 400)
        self.assertIs(self.call("PUT", "/api/settings", {"auto_snapshot": "false"})["settings"]["auto_snapshot"], False)
        self.assertEqual(self.status("PUT", "/api/settings", {"value_transactions": "perhaps"}), 400)


class HttpTest(unittest.TestCase):
    """DEF-26 (nested JSON) and DEF-28 (methods, HEAD, missing files, Server header) on a real server."""
    def setUp(self):
        self.t = TempContext(offline=True)
        self.httpd = LocalHTTPServer(("127.0.0.1", 0), None)
        self.port = self.httpd.server_address[1]
        self.httpd.RequestHandlerClass = make_handler(App(self.t.ctx), [f"127.0.0.1:{self.port}"])
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.t.close()

    def send(self, method, path, body=b"", headers=""):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            head = f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n{headers}"
            if body:
                head += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            s.sendall(head.encode() + b"\r\n" + body)
            data = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        finally:
            s.close()
        head, _, payload = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = dict(line.split(": ", 1) for line in lines[1:] if ": " in line)
        return int(lines[0].split()[1]), headers, payload

    def test_deeply_nested_json_is_a_400(self):
        body = b'{"a": ' + b"[" * 100000 + b"]" * 100000 + b"}"
        status, _, payload = self.send("PUT", "/api/settings", body, "X-Crumenae: 1\r\n")
        self.assertEqual((status, payload), (400, b'{"error": "invalid JSON"}'))

    def test_methods(self):
        for method in ("PATCH", "OPTIONS", "TRACE"):
            with self.subTest(method=method):
                status, headers, payload = self.send(method, "/api/settings")
                self.assertEqual(status, 405)
                self.assertIn(b'"error"', payload)
                self.assertNotIn("Access-Control-Allow-Origin", headers)
                self.assertIn("PUT", headers.get("Allow", ""))
        status, _, payload = self.send("DELETE", "/api/settings", headers="X-Crumenae: 1\r\n")
        self.assertEqual(status, 405)
        self.assertIn(b"GET", payload)
        self.assertEqual(self.send("GET", "/api/nope")[0], 404)

    def test_head_is_a_get_without_body(self):
        status, headers, payload = self.send("HEAD", "/api/status")   # no X-Crumenae: HEAD changes nothing
        self.assertEqual((status, payload), (200, b""))
        self.assertGreater(int(headers["Content-Length"]), 0)

    def test_missing_files_are_404(self):
        for path in ("/missing.js", "/icons/nope.png", "/../crumenae/server.py"):
            with self.subTest(path=path):
                status, headers, payload = self.send("GET", path)
                self.assertEqual(status, 404)
                self.assertNotIn(b"import", payload)
        status, headers, payload = self.send("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<html", payload.lower())
        self.assertEqual(self.send("GET", "/app.js")[0], 200)

    def test_parallel_adds_of_one_address_make_one_wallet(self):
        """DEF-30: "already tracked?" then INSERT without a lock: a double click added the address twice
        (labels differ, so the unique index did not stop it) and its balances counted twice."""
        for round_ in range(3):
            addr = f"0x00000000000000000000000000000000000e{round_:04x}"
            codes = []

            def add(i):
                body = ('{"network": "base", "label": "race %d-%d", "address": "%s"}' % (round_, i, addr)).encode()
                codes.append(self.send("POST", "/api/wallets", body, "X-Crumenae: 1\r\n")[0])
            threads = [threading.Thread(target=add, args=(i,)) for i in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            n = self.t.ctx.db.scalar("SELECT COUNT(*) FROM wallets WHERE address=?", (addr,))
            self.assertEqual((n, codes.count(200), codes.count(409)), (1, 1, 11), f"round {round_}")

    def test_server_header(self):
        _, headers, _ = self.send("GET", "/api/status")
        self.assertTrue(headers["Server"].startswith("Crumenae/"))
        self.assertNotIn("Python", headers["Server"])


if __name__ == "__main__":
    unittest.main()
