import base64
import io
import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

import app
import engine
import live
import strategy


class Exchange:
    def __init__(self):
        self.posts = []
        self.orders = {}
        self.fills = {}
        self.balance = "100.00"
        self.positions = []
        self.resting = []
        self.submit_error = None
        self.before_position_read = None

    def call(self, method, path, *, body=None, query=None):
        if method == "POST":
            assert path == "/portfolio/events/orders"
            self.posts.append(body)
            if self.submit_error:
                raise self.submit_error
            return {"order_id": body["ticker"], "client_order_id": body["client_order_id"]}
        if path == "/portfolio/balance":
            return {"balance_dollars": self.balance}
        if path.startswith("/portfolio/orders/"):
            return {"order": self.orders[path.split("/")[-1]]}
        raise AssertionError((method, path))

    def pages(self, path, field, **filters):
        if field == "market_positions":
            if self.before_position_read:
                self.before_position_read()
            yield from self.positions
        elif field == "orders" and "status" in filters:
            yield from self.resting
        elif field == "orders":
            yield from self.orders.values()
        elif field == "fills":
            yield from self.fills.get(filters["order_id"], [])
        else:
            raise AssertionError("Unexpected page " + field)


class LiveOrdersTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(engine, "PATH", str(Path(tmp.name) / "anytime.sqlite3")))
        self.api = Exchange()
        self.execution = live.Execution("live", self.api, 3_000_000, 5_000_000)
        self.enterContext(patch.object(live, "execution", self.execution))
        engine.init()

    def signal(self, ticker="KXBTC15M-A", side="YES", age=0, seconds=60):
        now = time.time()
        self.execution.on_signal(engine.db, 1, ticker, now + seconds, now - age,
                                 {"side": side, "price": 0.4, "n": 40})

    def orders(self):
        return {o["ticker"]: o for o in app.snapshot()["execution"]["orders"]}

    def test_yes_no_caps_and_concurrent_duplicates(self):
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda _: self.signal(), range(3)))
        self.signal("KXBTC15M-B", "NO")
        self.assertEqual(len(self.api.posts), 2)
        yes, no = self.api.posts
        self.assertEqual((yes["side"], yes["price"], yes["count"]), ("bid", "0.4000", "7.00"))
        self.assertEqual((no["side"], no["price"], no["count"]), ("ask", "0.6000", "5.00"))
        self.assertEqual(no["time_in_force"], "immediate_or_cancel")
        self.signal("KXBTC15M-C")
        self.assertEqual(len(self.api.posts), 2)
        self.assertEqual(self.orders()["KXBTC15M-C"]["state"], "skipped")

    def test_timeout_restart_recovers_partial_without_resubmit(self):
        self.api.submit_error = TimeoutError()
        self.signal(side="NO")
        post = self.api.posts[0]
        ticker = post["ticker"]
        self.assertEqual(self.orders()[ticker]["state"], "unconfirmed")
        engine.init()
        self.signal(side="NO")
        self.execution.poll(engine.db)
        self.assertEqual(len(self.api.posts), 1)
        self.api.orders[ticker] = dict(ticker=ticker, client_order_id=post["client_order_id"],
                                       order_id=ticker, status="canceled", fill_count_fp="2.50")
        row = self.orders()[ticker]
        self.execution.reconcile(engine.db, row)
        self.assertEqual(self.orders()[ticker]["state"], "unconfirmed")
        fill = dict(ticker=ticker, order_id=ticker, outcome_side="no", count_fp="2.50",
                    fill_id="fill1", yes_price_dollars="0.6200", no_price_dollars="0.3800", fee_cost="0.0450")
        self.api.fills[ticker] = [fill, dict(fill)]
        self.execution.reconcile(engine.db, row)
        row = self.orders()[ticker]
        self.assertEqual((row["state"], row["filled"], row["principal"], row["fees"]), ("partial", "2.50", 950000, 45000))
        self.assertEqual(app.snapshot()["execution"]["used"], 950000)
        self.assertEqual(len(self.api.posts), 1)

    def test_unfilled_releases_daily_reservation_when_paused(self):
        self.signal()
        a = self.api.posts[0]
        self.api.orders[a["ticker"]] = dict(ticker=a["ticker"], order_id=a["ticker"], status="canceled",
                                             fill_count_fp="0.00", client_order_id=a["client_order_id"])
        app.control("pause", 1)
        self.execution.poll(engine.db)
        self.assertEqual(self.orders()[a["ticker"]]["state"], "unfilled")
        self.assertEqual(app.snapshot()["execution"]["used"], 0)

    def test_fresh_signal_only_and_position_conflicts(self):
        self.api.positions = [{"position_fp": "-1.00"}]
        self.signal("KXBTC15M-HELD")
        self.api.positions = []
        self.api.resting = [{"order_id": "o"}]
        self.signal("KXBTC15M-RESTING")
        self.api.resting = []
        self.signal("KXBTC15M-STALE", age=20)
        self.signal("KXBTC15M-CLOSED", seconds=-1)
        self.api.balance = ".01"
        self.signal("KXBTC15M-CASH")
        self.api.balance = "100.00"
        self.api.before_position_read = lambda: app.control("pause", 1)
        self.signal("KXBTC15M-PAUSE")
        self.assertFalse(self.api.posts)
        self.assertEqual([r["state"] for r in self.orders().values()], ["skipped"] * 6)

    def test_rejected_releases_budget_and_server_error_reserves(self):
        self.api.submit_error = live.APIError(403, "orders")
        self.signal("KXBTC15M-A")
        self.assertEqual(self.orders()["KXBTC15M-A"]["state"], "rejected")
        self.assertEqual(app.snapshot()["execution"]["used"], 0)
        self.api.submit_error = live.APIError(503, "orders")
        self.signal("KXBTC15M-B")
        self.assertEqual(self.orders()["KXBTC15M-B"]["state"], "unconfirmed")
        self.assertEqual(app.snapshot()["execution"]["used"], 2800000)

    def test_existing_entry_not_replayed_on_switch_and_no_publication_before_commit(self):
        now = time.time()
        end = int(now // 300) * 300
        chart = strategy.chart_forecast([[end-(36-i)*300,0,0,100+i,101+i,1] for i in range(36)], end)
        market = dict(ticker="KXBTC15M-PAPER", floor_strike=98, yes_ask_dollars=".50", no_ask_dollars=".51",
                      yes_bid_size_fp="500", yes_ask_size_fp="500")
        for mode in ("paper", "check", "live"):
            self.execution.mode = mode
            engine.record(1, market, now + 750, 100, now, chart)
            self.execution.poll(engine.db)
        self.assertFalse(self.api.posts)
        self.api.before_position_read = lambda: self.assertEqual(app.snapshot()["open_count"], 2)
        market["ticker"] = "KXBTC15M-NEW"
        engine.record(1, market, now + 750, 100, now, chart)
        engine.record(1, market, now + 750, 100, now, chart)
        self.assertEqual(len(self.api.posts), 1)

    def test_full_fill_persists_through_paper_reset_and_daily_rollover(self):
        self.signal()
        a = self.api.posts[0]
        t = a["ticker"]
        self.api.orders[t] = dict(ticker=t, client_order_id=a["client_order_id"], order_id=t,
                                   status="executed", fill_count_fp=a["count"])
        self.api.fills[t] = [dict(ticker=t, order_id=t, fill_id="exact", outcome_side="yes",
                                  count_fp=a["count"], yes_price_dollars="0.40", fee_cost="0.04")]
        self.execution.poll(engine.db)
        self.assertEqual(self.orders()[t]["state"], "filled")
        self.assertEqual(app.control("reset", 1)[0], 200)
        self.assertEqual(app.snapshot()["execution"]["used"], 2800000)
        with engine.db() as c:
            self.assertEqual(live.day_used(c, time.time() + 86400), 0)

    def test_paused_paper_reset_does_not_rearm_real_money(self):
        app.control("pause", 1)
        self.assertEqual(app.control("reset", 1)[0], 200)
        self.assertFalse(app.snapshot()["enabled"])

    def test_balance_check_cannot_submit(self):
        self.execution.mode = "check"
        self.execution.poll(engine.db)
        self.signal()
        self.assertEqual(app.snapshot()["execution"]["connection"], "Production balance verified")
        self.assertFalse(self.api.posts)
        self.assertFalse(self.orders())


class SigningTest(unittest.TestCase):
    def test_production_signatures_and_query_exclusion(self):
        keys = [ed25519.Ed25519PrivateKey.generate(), rsa.generate_private_key(public_exponent=65537, key_size=2048)]
        for key in keys:
            client = live.Kalshi("test-id", key)
            client.opener = Mock()
            client.opener.open.return_value = io.BytesIO(b'{"balance":123}')
            with patch.object(time, "time", return_value=1700000000):
                data = client.call("GET", "/portfolio/balance", query={"subaccount": 0})
            req = client.opener.open.call_args.args[0]
            self.assertEqual(req.full_url, live.API_ROOT + live.API_PATH + "/portfolio/balance?subaccount=0")
            sig = base64.b64decode(dict(req.header_items())["Kalshi-access-signature"])
            message = b"1700000000000GET/trade-api/v2/portfolio/balance"
            if isinstance(key, ed25519.Ed25519PrivateKey):
                key.public_key().verify(sig, message)
            else:
                sha = hashes.SHA256()
                key.public_key().verify(sig, message, padding.PSS(mgf=padding.MGF1(sha), salt_length=32), sha)
            self.assertEqual(data["balance"], 123)

    def test_missing_secret_keeps_read_only_diagnostics_visible(self):
        with patch.dict(os.environ, {"KALSHI_MODE": "check", "DASHBOARD_PASSWORD": "test"}, clear=True):
            execution = live.Execution.from_env()
            self.assertIsNone(execution.api)
            self.assertIn("KALSHI_API_KEY_ID", execution.connection)
            execution.poll(None)

    def test_optional_position_cursor_and_paginated_order_reads(self):
        api = live.Kalshi("test", None)
        api.call = Mock(side_effect=[{"market_positions": []},
                                    {"orders": [{"order_id": "one"}], "cursor": "next"},
                                    {"orders": [{"order_id": "two"}], "cursor": ""}])
        self.assertEqual(list(api.pages("/portfolio/positions", "market_positions")), [])
        self.assertEqual([o["order_id"] for o in api.pages("/portfolio/orders", "orders")], ["one", "two"])
        self.assertEqual(api.call.call_args.kwargs["query"]["cursor"], "next")

    def test_environment_and_secret_file(self):
        with patch.dict(os.environ, {}, clear=True), tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(live.Execution.from_env().mode, "paper")
            os.environ.update(KALSHI_MODE="live", DASHBOARD_PASSWORD="test-only")
            with self.assertRaisesRegex(ValueError, "LIVE_MAX_ORDER_USD"):
                live.Execution.from_env()
            path = Path(tmp) / "kalshi.key"
            path.write_bytes(ed25519.Ed25519PrivateKey.generate().private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            os.environ.update(LIVE_MAX_ORDER_USD="0.01", LIVE_MAX_DAILY_SPEND_USD="5.25",
                              KALSHI_API_KEY_ID="test", KALSHI_PRIVATE_KEY_PATH=str(path))
            self.assertEqual(live.Execution.from_env().per_day, 5250000)
            for amount in ("nan", "-1", "0", "2.001", "n/a"):
                os.environ["LIVE_MAX_ORDER_USD"] = amount
                with self.assertRaisesRegex(ValueError, "LIVE_MAX_ORDER_USD"):
                    live.Execution.from_env()
