"""P3 defects of the test campaign, as automated tests: a bad Content-Length answered at once
(DEF-09), CSV files with a BOM for Excel (DEF-12), concurrent settings edits all kept (DEF-13), an
old database with duplicate wallets still opening (DEF-14), labelled filter controls (DEF-15), 404
for a missing transaction (DEF-16), the network overrides round trip (DEF-17), literal % and _ in
the transaction search (DEF-18) and light-theme badge contrast (DEF-19)."""
import csv
import io
import re
import socket
import threading
import unittest
from decimal import Decimal
from pathlib import Path

from crumenae import exports, ledger, report, sync, views
from crumenae.context import Context
from crumenae.models import AssetInfo, Movement, SyncResult
from crumenae.server import ApiError, App, LocalHTTPServer, make_handler

from helpers import TempContext, add_wallet

BOM = b"\xef\xbb\xbf"
WEB = Path(__file__).parent.parent / "web"


class ServerTest(unittest.TestCase):
    """A real server on a free port (no AutoSnapshot)."""
    def setUp(self):
        self.t = TempContext(offline=True)
        self.app = App(self.t.ctx)
        self.httpd = LocalHTTPServer(("127.0.0.1", 0), None)
        self.port = self.httpd.server_address[1]
        self.httpd.RequestHandlerClass = make_handler(self.app, [f"127.0.0.1:{self.port}"])
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.t.close()

    def raw(self, length):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=2)
        try:
            s.sendall((f"PUT /api/settings HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nX-Crumenae: 1\r\n"
                       f"Content-Type: application/json\r\nContent-Length: {length}\r\n\r\n").encode())
            return s.recv(4096).split(b"\r\n")[0].decode()
        finally:
            s.close()

    def test_bad_content_length_is_refused_at_once(self):
        for length in ("abc", "-1"):
            self.assertIn(" 400 ", self.raw(length), length)     # socket.timeout (2 s) would fail the test


class CsvBomTest(unittest.TestCase):
    def setUp(self):
        self.t = TempContext(offline=True)
        self.ctx = self.t.ctx
        self.ctx.settings.set("first_fiscal_year", 2025)
        w = add_wallet(self.ctx, "manual", "", label="Cassa €")
        App(self.ctx).dispatch("PUT", f"/api/manual/{w['id']}", {}, {"year": "2025", "entries": [{"symbol": "EUR", "amount": "5"}]})
        sync.recompute(self.ctx, lambda m: None)

    def tearDown(self):
        self.t.close()

    def test_files_and_downloads_start_with_a_bom(self):
        exports.write_all(self.ctx)
        folder = report.write_folder(self.ctx, 2025)
        files = [exports.exports_dir(self.ctx) / "wallets.csv",
                 exports.exports_dir(self.ctx) / exports.balances_name(self.ctx, 2025),
                 folder / "year_end_balances.csv", folder / "rw_crypto.csv", folder / "transactions.csv"]
        for f in files:
            data = f.read_bytes()
            self.assertTrue(data.startswith(BOM), f.name)
            self.assertFalse(data[3:].startswith(BOM), f.name)                 # once
        rows = list(csv.reader(io.StringIO(files[0].read_text(encoding="utf-8-sig"))))
        self.assertEqual(rows[0][0], "wallet")
        self.assertEqual(rows[1][0], "Cassa €")
        self.assertFalse((folder / "evidence.md").read_bytes().startswith(BOM))   # Markdown stays plain
        app = App(self.ctx)
        self.assertTrue(app.dispatch("GET", "/api/exports/wallets.csv", {}, None).data.startswith(BOM))
        self.assertTrue(app.dispatch("GET", "/api/report/2025/rw_crypto.csv", {}, None).data.startswith(BOM))
        self.assertFalse(app.dispatch("GET", "/api/report/2025/evidence.md", {}, None).data.startswith(BOM))

    def test_files_without_a_bom_are_rewritten_once(self):
        path = exports.exports_dir(self.ctx) / "wallets.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(exports.wallets_csv(self.ctx).encode("utf-8"))      # written by an older version
        self.assertTrue(exports.write_wallets(self.ctx))
        self.assertTrue(path.read_bytes().startswith(BOM))
        self.assertFalse(exports.write_wallets(self.ctx))                     # unchanged: not touched again


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.t = TempContext(offline=True)
        self.ctx = self.t.ctx
        self.app = App(self.ctx)

    def tearDown(self):
        self.t.close()

    def call(self, method, path, body=None):
        return self.app.dispatch(method, path, {}, body)

    def status(self, method, path, body=None):
        try:
            self.call(method, path, body)
        except ApiError as e:
            return e.status
        return 200

    def test_concurrent_hides_are_all_kept(self):
        nets = [n["id"] for n in self.call("GET", "/api/networks") if n["builtin"] and not n.get("hidden")][:8]
        self.assertEqual(len(nets), 8)
        barrier = threading.Barrier(len(nets))

        def hide(nid):
            barrier.wait()
            self.call("PUT", f"/api/networks/{nid}", {"hidden": True})
        threads = [threading.Thread(target=hide, args=(n,)) for n in nets]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        hidden = {nid for nid, ov in self.ctx.settings.get("network_overrides").items() if ov.get("hidden")}
        self.assertEqual(hidden, set(nets))

    def test_missing_transaction(self):
        self.assertEqual(self.status("PUT", "/api/transactions/999999", {"note": "x"}), 404)

    def test_network_overrides_round_trip(self):
        self.call("PUT", "/api/networks/ethereum", {"hidden": True})
        self.call("PUT", "/api/networks/arbitrum", {"provider": "alchemy", "alchemy_network": "arb-mainnet"})
        before = self.call("GET", "/api/settings")["settings"]["network_overrides"]
        self.assertTrue(before["arbitrum"]["provider"])
        self.call("PUT", "/api/settings", {"network_overrides": before})
        self.assertEqual(self.call("GET", "/api/settings")["settings"]["network_overrides"], before)
        for bad in ({"ethereum": {"provider": "nope"}}, {"bitcoin": {"provider": "alchemy"}},
                    {"ethereum": {"hidden": "yes"}}, {"ethereum": {"alchemy_network": "Bad Name!"}}):
            self.assertEqual(self.status("PUT", "/api/settings", {"network_overrides": bad}), 400, bad)

    def test_search_wildcards_are_literal(self):
        w = add_wallet(self.ctx, "ethereum", "0x" + "1" * 40)
        ledger.store_sync_result(self.ctx, w, SyncResult(
            assets=[AssetInfo("ethereum:native", "ethereum", "ETH", "Ether", 18, status="known")],
            movements=[Movement(f"m{i}", f"0xh{i}", 1735689600 + i, "ethereum:native", Decimal(1), "in", "x")
                       for i in range(3)]))
        ids = [r["id"] for r in self.ctx.db.query("SELECT id FROM movements ORDER BY id")]
        self.ctx.db.execute("UPDATE movements SET note='fee 50% off' WHERE id=?", (ids[0],))
        self.ctx.db.execute("UPDATE movements SET note='a_b' WHERE id=?", (ids[1],))
        self.ctx.db.execute("UPDATE movements SET note='axb' WHERE id=?", (ids[2],))
        found = lambda q: {r["note"] for r in views.transactions(self.ctx, q=q)["rows"]}  # noqa: E731
        self.assertEqual(found("%"), {"fee 50% off"})
        self.assertEqual(found("a_b"), {"a_b"})
        self.assertEqual(found("50%"), {"fee 50% off"})


class DuplicateWalletsTest(unittest.TestCase):
    def test_an_old_database_with_duplicates_opens(self):
        t = TempContext()
        try:
            db = t.ctx.db
            db.execute("DROP INDEX wallets_uniq")                         # as before the index existed
            for _ in range(3):
                add_wallet(t.ctx, "bitcoin", "1BoatSLRHtKNngkdXEeobR76b53LETtpyT", label="Cold")
            db.close()
            ctx = Context(t.ctx.data_dir, secrets_backend="file", offline=True)
            try:
                labels = sorted(w["label"] for w in ctx.wallets())
                self.assertEqual(labels, ["Cold", "Cold (duplicate 2)", "Cold (duplicate 3)"])
                self.assertTrue(ctx.db.scalar("SELECT 1 FROM sqlite_master WHERE name='wallets_uniq'"))
                self.assertIn("2 duplicate wallet(s)", ctx.db.get_meta("settings_repaired"))
            finally:
                ctx.db.close()
        finally:
            t.close()


class UiTest(unittest.TestCase):
    def test_filter_and_mapping_controls_are_labelled(self):
        js = (WEB / "app.js").read_text(encoding="utf-8")
        for name in ("wSel", "ySel", "cSel", "qIn"):
            line = next(x for x in js.splitlines() if re.search(rf"const {name} = el\(", x))
            self.assertIn("'aria-label'", line, name)
        for prefix in ("CoinGecko id of", "Binance symbol of"):
            self.assertIn(prefix, js)
        line = next(x for x in js.splitlines() if "secretInputs[name] = el('input'" in x)
        self.assertIn("'aria-label'", line)                                  # Settings key fields

    def test_light_theme_gold_text_contrast(self):
        css = (WEB / "brand.css").read_text(encoding="utf-8")
        light = css[css.index(':root[data-theme="light"]'):]
        light = light[:light.index("}")]

        def hex_of(token):
            return re.search(rf"--{token}:\s*(#[0-9A-Fa-f]{{6}})", light).group(1)

        def lum(rgb):
            f = lambda v: v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4  # noqa: E731
            r, g, b = (f(c / 255) for c in rgb)
            return 0.2126 * r + 0.7152 * g + 0.0722 * b

        def rgb(h):
            return [int(h[i:i + 2], 16) for i in (1, 3, 5)]
        soft = [212 * .18 + 255 * .82, 175 * .18 + 255 * .82, 55 * .18 + 255 * .82]   # warn-soft on white
        for token in ("warn", "highlight"):
            a, b = lum(rgb(hex_of(token))), lum(soft)
            self.assertGreaterEqual((max(a, b) + .05) / (min(a, b) + .05), 4.5, token)


if __name__ == "__main__":
    unittest.main()
