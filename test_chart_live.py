import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import chart_live
import engine
import live
from test_live import Exchange


class IndependentOrders(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(engine, "PATH", str(Path(tmp) / "test.db")))
        self.api = Exchange()
        self.enterContext(patch.object(live, "execution", live.Execution("live", self.api, 3_000_000, 5_000_000)))
        self.feed = chart_live.Feed()
        self.enterContext(patch.object(chart_live, "feed", self.feed))
        self.now = 1700000100
        self.enterContext(patch("time.time", return_value=self.now))
        self.feed.latest = self.now, [100 + i*.01 for i in range(30)]
        self.feed.tick(self.now, 101, "Coinbase proxy", self.now)
        engine.init()
        self.market = dict(ticker="KXBTC15M-TEST", floor_strike=100, yes_ask_dollars=".53",
                           no_ask_dollars=".48", yes_bid_size_fp="500", yes_ask_size_fp="500")
        self.api.set_asks(self.market["ticker"], ".53", ".48")
        self.chart = dict(direction="MIXED", drift=.0001, recent=.001, rms=.006, end=self.now)

    def scan(self, seconds=500):
        engine.record(1, self.market, self.now+seconds, 101, self.now, self.chart)

    def test_independent_entry_while_paper_skips(self):
        self.scan()
        self.scan()
        self.assertEqual(len(self.api.posts), 1)
        with engine.db() as c:
            self.assertIsNone(c.execute("SELECT actual FROM observations").fetchone()[0])
            self.assertEqual(c.execute("SELECT count(*) FROM live_forecast_pairs").fetchone()[0], 1)
            forecast, baseline = c.execute("SELECT entry_forecast, baseline_forecast FROM live_orders").fetchone()
            self.assertGreaterEqual(forecast, .60)
            self.assertGreater(baseline, .50)

    def test_stale_chart_and_incomplete_final_minute(self):
        self.scan(seconds=30)
        self.feed.latest = self.now-60, self.feed.latest[1]
        self.scan()
        self.assertFalse(self.api.posts)

    def test_final_average(self):
        self.feed.ticks = [(self.now-i,101) for i in (30,20,10,0)]
        self.assertEqual(self.feed.closing_target(100,self.now+30,self.now),99)

    def test_quote_rises_above_forecast(self):
        self.chart["rms"] = .025
        self.api.set_asks(self.market["ticker"], ".95", ".06")
        self.scan()
        self.assertFalse(self.api.posts)
