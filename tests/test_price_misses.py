"""Historical prices no provider has are remembered, so each sync does not ask for them again."""
import unittest

from crumenae import assets as assets_mod
from crumenae.http import HttpError
from crumenae.models import AssetInfo
from crumenae.prices import MISS_PREFIX, PriceService, forget_misses
from crumenae.prices.coingecko import HISTORY_DAYS
from crumenae.util import now

from helpers import FakeHttp, TempContext

OLD = now() - 2 * 365 * 86400   # beyond CoinGecko's 365 days without a Pro key
OLD -= OLD % 60


class PriceMissTest(unittest.TestCase):
    def setUp(self):
        self.binance_status = None   # None: valid pair, no candle at that time
        self.http = FakeHttp().on("https://", self.handler)
        self.t = TempContext(self.http)
        self.ctx = self.t.ctx
        assets_mod.upsert(self.ctx, [
            AssetInfo("binance:XYZ", "binance", "XYZ", binance_symbol="XYZ", status="known"),
            AssetInfo("ethereum:0xtoken", "ethereum", "TKN", contract="0xtoken", coingecko_id="some-token",
                      status="known")])

    def tearDown(self):
        self.t.close()

    def handler(self, method, url, params, payload):
        if "data-api.binance.vision" in url:
            if self.binance_status:
                raise HttpError(self.binance_status, "server error", url)
            return []
        if "coingecko.com" in url:
            return {"prices": [[(OLD - 60) * 1000, 1.5]]}
        return None

    def price(self, key, ts=OLD):
        return PriceService(self.ctx).price_at(assets_mod.get(self.ctx, key), ts)

    def calls(self, host):
        return sum(1 for c in self.http.calls if host in c[1])

    def test_coingecko_not_asked_beyond_its_history(self):
        self.ctx.secrets.set("coingecko_api_key", "test-key")   # Demo plan
        self.assertIsNone(self.price("ethereum:0xtoken").price)
        self.assertEqual(self.calls("coingecko"), 0)
        recent = now() - (HISTORY_DAYS - 10) * 86400
        self.assertIsNotNone(self.price("ethereum:0xtoken", recent - recent % 60).price)
        self.assertEqual(self.calls("coingecko"), 1)

    def test_coingecko_pro_reads_old_prices(self):
        self.ctx.secrets.set("coingecko_api_key", "test-key")
        self.ctx.settings.set("coingecko_plan", "pro")
        self.assertEqual(str(self.price("ethereum:0xtoken").price), "1.5")

    def test_miss_is_remembered_across_runs(self):
        self.assertIsNone(self.price("binance:XYZ").price)
        asked = self.calls("binance")
        self.assertGreater(asked, 0)
        r = self.price("binance:XYZ")                      # a later sync: new PriceService
        self.assertIsNone(r.price)
        self.assertIn("asked in the last", r.note)
        self.assertEqual(self.calls("binance"), asked)

    def test_miss_expires(self):
        self.price("binance:XYZ")
        asked = self.calls("binance")
        self.ctx.db.set_meta(f"{MISS_PREFIX}bn:XYZ:{OLD}", str(now() - 8 * 86400))
        self.price("binance:XYZ")
        self.assertGreater(self.calls("binance"), asked)

    def test_error_is_not_remembered(self):
        self.binance_status = 503
        self.assertIsNone(self.price("binance:XYZ").price)
        self.assertIsNone(self.ctx.db.get_meta(f"{MISS_PREFIX}bn:XYZ:{OLD}"))
        asked = self.calls("binance")
        self.price("binance:XYZ")
        self.assertGreater(self.calls("binance"), asked)

    def test_mapping_change_forgets_misses(self):
        self.price("binance:XYZ")
        self.assertIsNotNone(self.ctx.db.get_meta(f"{MISS_PREFIX}bn:XYZ:{OLD}"))
        assets_mod.update_mapping(self.ctx, "binance:XYZ", {"binance_symbol": "XYZ2"})
        self.assertIsNone(self.ctx.db.get_meta(f"{MISS_PREFIX}bn:XYZ:{OLD}"))

    def test_forget_all_misses(self):
        self.price("binance:XYZ")
        self.ctx.db.set_meta("cg_lookup:other", "1")            # other meta keys are kept
        forget_misses(self.ctx)
        self.assertIsNone(self.ctx.db.get_meta(f"{MISS_PREFIX}bn:XYZ:{OLD}"))
        self.assertEqual(self.ctx.db.get_meta("cg_lookup:other"), "1")


if __name__ == "__main__":
    unittest.main()
