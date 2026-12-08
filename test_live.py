import base64
import io
import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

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
        self.exchange_index = 2
        self.balance_queries = []
        self.positions = []
        self.resting = []
        self.submit_error = None
        self.before_position_read = None
        self.books = {}

    def set_asks(self, ticker, yes, no, depth="500"):
        self.books[ticker] = {"orderbook_fp": {
            "yes_dollars": [[str(1 - Decimal(no)), depth]],
            "no_dollars": [[str(1 - Decimal(yes)), depth]]}}

    def call(self, method, path, *, body=None, query=None):
        if method == "POST":
            assert path == "/portfolio/events/orders"
            self.posts.append(body)
            if self.submit_error:
                raise self.submit_error
            number = sum(p["ticker"] == body["ticker"] for p in self.posts)
            exchange_id = body["ticker"] if number == 1 else f"{body['ticker']}-{number}"
            return {"order_id": exchange_id, "client_order_id": body["client_order_id"]}
        if path == "/portfolio/balance":
            self.balance_queries.append(query)
            if query == {"subaccount": 0}:
                return {"balance_dollars": "118.01"}
            assert query == {"subaccount": 0, "exchange_index": self.exchange_index}
            return {"balance_dollars": self.balance}
        if path.endswith("/orderbook"):
            assert method == "GET" and query == {"depth": 1}
            return self.books[path.split("/")[2]]
        if path.startswith("/markets/"):
            return {"market": {"ticker": path.split("/")[-1], "exchange_index": self.exchange_index}}
        if path == "/series/KXBTC15M":
            return {"series": {"ticker": "KXBTC15M", "exchange_index": self.exchange_index}}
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
        if ticker not in self.api.books:
            self.api.set_asks(ticker, ".4" if side == "YES" else ".61", ".61" if side == "YES" else ".4")
        self.execution.on_signal(engine.db, 1, ticker, now + seconds, now - age,
                                 {"side": side, "price": 0.4, "n": 40, "confidence": .52})

    def orders(self):
        return {o["ticker"]: o for o in reversed(app.snapshot()["execution"]["orders"])}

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

    def test_combined_balance_cannot_fund_a_market_on_an_empty_exchange(self):
        self.api.balance = "0.00"
        self.api.exchange_index = 4  # Read the actual market assignment.
        self.signal()
        self.assertEqual(self.api.balance_queries, [{"subaccount": 0, "exchange_index": 4}])
        self.assertFalse(self.api.posts)
        snap = app.snapshot()["execution"]
        self.assertEqual((snap["balance"], snap["balance_index"]), (0, 4))
        self.assertEqual(snap["orders"][0]["state"], "skipped")
        self.assertIn("BTC exchange cash $0.00", snap["orders"][0]["details"])

    def test_missing_exchange_assignment_cannot_reuse_an_old_balance(self):
        self.execution.refresh_display_balance()
        self.assertEqual(app.snapshot()["execution"]["balance_index"], 2)
        self.api.exchange_index = None
        self.signal()
        snap = app.snapshot()["execution"]
        self.assertFalse(self.api.posts)
        self.assertIsNone(snap["balance"])
        self.assertIn("unavailable", snap["connection"])
        self.assertEqual(snap["orders"][0]["state"], "skipped")
        self.assertEqual(len(self.api.balance_queries), 1)

    def test_display_reads_series_but_order_checks_the_market_and_reserves_fee_room(self):
        self.execution.refresh_display_balance()
        self.api.exchange_index = 3
        self.execution.per_order = 24_000_000
        self.execution.per_day = 2_000_000_000
        for suffix, cash, count in [("LOW", "20.52", "26.00"), ("ENOUGH", "20.87", "27.00")]:
            ticker = "KXBTC15M-" + suffix
            self.api.set_asks(ticker, ".76", ".25")
            self.api.balance = cash
            now = time.time()
            self.execution.on_signal(engine.db, 1, ticker, now + 60, now,
                                     {"side": "YES", "price": .76, "n": 27, "confidence": .88})
            self.assertEqual(self.api.posts[-1]["count"], count)
            self.assertEqual(self.api.balance_queries[-1], {"subaccount": 0, "exchange_index": 3})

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

    def test_exchange_rejection_reason_reaches_the_dashboard(self):
        client = live.Kalshi("test", ed25519.Ed25519PrivateKey.generate())
        client.opener = Mock()
        cases = [
            ({"error": {"code": "invalid_price", "message": "Invalid price", "details": "Off tick"}},
             "invalid_price · Invalid price · Off tick (HTTP 400)"),
            ({"code": "bad_request", "message": "Bad request", "details": "Invalid field"},
             "bad_request · Bad request · Invalid field (HTTP 400)"),
        ]
        for index, (body, expected) in enumerate(cases):
            with self.subTest(body=body):
                stream = io.BytesIO(json.dumps(body).encode())
                client.opener.open.side_effect = HTTPError("https://example.invalid", 400, "", {}, stream)
                # Exercise the real transport for submission, with fixture market and balance reads.
                fixture_call = self.api.call
                def route(method, path, **kwargs):
                    return (client.call if method == "POST" else fixture_call)(method, path, **kwargs)
                ticker = f"KXBTC15M-ERROR-{index}"
                with patch.object(self.api, "call", side_effect=route):
                    self.signal(ticker)
                row = self.orders()[ticker]
                self.assertEqual((row["state"], row["details"]), ("rejected", expected))
                self.assertEqual(app.snapshot()["execution"]["used"], 0)
                self.assertTrue(stream.closed)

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
        self.api.set_asks(market["ticker"], ".50", ".51")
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

    def test_live_dashboard_uses_actual_fills_and_saved_side_forecast(self):
        self.signal(side="NO")
        order = self.api.posts[0]
        ticker = order["ticker"]
        self.api.orders[ticker] = dict(ticker=ticker, client_order_id=order["client_order_id"],
                                       order_id=ticker, status="canceled", fill_count_fp="3")
        self.api.fills[ticker] = [
            dict(ticker=ticker, order_id=ticker, fill_id=str(index), outcome_side="no",
                 count_fp=qty, no_price_dollars=price, fee_cost=fee, created_time=stamp)
            for index, (qty, price, fee, stamp) in enumerate([
                ("1",".38",".01","2026-12-08T03:30:02Z"), ("2",".35",".02","2026-12-08T03:30:01Z")])]
        self.execution.poll(engine.db)
        with engine.db(True) as c:
            item, = app.live_history(c)
            self.assertAlmostEqual(item["entry"], .36)
            self.assertEqual(item["forecast"], .52)
            self.assertEqual(item["fill_time"], engine.stamp("2026-12-08T03:30:01Z"))
            self.assertIsNone(item["pnl"])
            c.execute("INSERT INTO observations(account,ticker,result) VALUES(1,?,'NO')",(ticker,))
            self.assertAlmostEqual(app.live_history(c)[0]["pnl"], 1.89)
            c.execute("UPDATE observations SET result='YES'")
            self.assertAlmostEqual(app.live_history(c)[0]["pnl"], -1.11)
            c.execute("UPDATE live_orders SET first_fill_time=NULL,entry_forecast=NULL")
            c.execute("UPDATE observations SET actual=?,result='SCALAR',settlement_value=.25",
                      (json.dumps(dict(side="NO",confidence=.76)),))
            item, = app.live_history(c)
            self.assertAlmostEqual(item["pnl"], 1.14)
            self.assertIsNone(item["forecast"])
            self.assertEqual(item["paper_forecast"], .76)
            self.assertIsNone(item["fill_time"])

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

    def confirm_last(self, filled="0"):
        post = self.api.posts[-1]
        ticker = post["ticker"]
        row = app.snapshot()["execution"]["orders"][0]
        exchange_id = row["exchange_id"]
        self.api.orders[exchange_id] = dict(ticker=ticker, order_id=exchange_id, status="canceled",
                                            fill_count_fp=filled, client_order_id=post["client_order_id"])
        if Decimal(filled):
            self.api.fills[exchange_id] = [dict(
                ticker=ticker, order_id=exchange_id, fill_id="f1", outcome_side=row["side"].lower(),
                count_fp=filled, yes_price_dollars=".66", no_price_dollars=".34", fee_cost=".01")]
        self.execution.poll(engine.db)

    def retry_market(self):
        clock = self.enterContext(patch.object(time, "time", return_value=1700000100))
        self.market = dict(ticker="KXBTC15M-RETRY", floor_strike=102,
                           yes_ask_dollars=".68", no_ask_dollars=".33",
                           yes_ask_size_fp="500", no_ask_size_fp="500")
        self.api.set_asks(self.market["ticker"], ".68", ".33")
        self.chart = dict(direction="DOWN", rms=.01, drift=-.005, recent=-.005,
                          end=int(time.time()//300)*300)
        close = time.time() + 240
        self.enterContext(patch.object(engine, "load_chart", return_value=self.chart))
        self.enterContext(patch.object(engine, "market_feed", return_value=[(close,self.market)]))
        self.enterContext(patch.object(engine, "latest_tick", side_effect=lambda: (100, time.time())))
        return clock

    def test_worker_retries_zero_fills_with_fresh_data_and_keeps_one_paper_trade(self):
        clock = self.retry_market()
        engine.cycle()
        self.assertEqual((self.api.posts[0]["side"], self.api.posts[0]["price"]), ("ask", "0.6700"))
        first = app.snapshot()
        self.confirm_last()
        engine.cycle()  # Too soon.
        self.assertEqual(len(self.api.posts), 1)
        clock.return_value += 15
        self.market.update(no_ask_dollars=".36", yes_ask_dollars=".65", no_ask_size_fp="1")
        self.chart["direction"] = "DOWN"  # The current chart still supports the paper side.
        self.api.set_asks(self.market["ticker"], ".62", ".39")
        engine.init()  # Resume the open market on the same database.
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: engine.cycle(), range(2)))
        self.assertEqual(len(self.api.posts), 2)
        latest, original = app.snapshot()["execution"]["orders"]
        self.assertEqual((latest["attempt"], latest["signal_price"], latest["price"]), (2, "0.33", "0.39"))
        self.assertEqual(self.api.posts[-1]["price"], "0.6100")
        self.assertNotEqual(latest["client_id"], original["client_id"])
        # An old reconciliation response cannot finalize the second order.
        self.execution.reconcile(engine.db, original)
        self.assertEqual(app.snapshot()["execution"]["orders"][0]["state"], "confirming")
        self.confirm_last("2")
        clock.return_value += 20
        engine.cycle()
        last = app.snapshot()
        self.assertEqual((len(self.api.posts), last["execution"]["orders"][0]["state"]), (2, "partial"))
        self.assertEqual(last["execution"]["used"], 680000)
        self.assertEqual((last["open_count"], last["cash"], last["recent"]), (1, first["cash"], first["recent"]))

    def test_worker_retries_past_three_and_stops_at_market_close(self):
        clock = self.retry_market()
        close = time.time() + 240
        for attempt in range(1, 8):
            if attempt == 4:
                engine.init()
            engine.cycle()
            self.assertEqual(len(self.api.posts), attempt)
            self.confirm_last()
            clock.return_value += 15
        clock.return_value = close
        engine.record(1, self.market, close, 100, time.time(), self.chart)
        rows = app.snapshot()["execution"]["orders"]
        self.assertEqual([r["attempt"] for r in rows], list(range(7, 0, -1)))
        self.assertEqual(len({r["client_id"] for r in rows}), 7)
        self.assertEqual(app.snapshot()["execution"]["used"], 0)
        self.assertEqual(len(self.api.posts), 7)

    def test_retry_waits_for_confirmation_and_rechecks_live_limits(self):
        clock = self.retry_market()
        self.api.submit_error = TimeoutError()
        engine.cycle()
        clock.return_value += 30
        engine.cycle()
        self.assertEqual(len(self.api.posts), 1)
        post = self.api.posts[0]
        self.api.orders["lost"] = dict(ticker=post["ticker"], order_id="lost", status="canceled",
                                       fill_count_fp="0", client_order_id=post["client_order_id"])
        clock.return_value += 30
        self.api.balance = ".35"  # One 33-cent contract and its estimated fee.
        self.api.submit_error = None
        engine.cycle()
        self.assertEqual(len(self.api.posts), 2)
        self.assertEqual((self.api.posts[-1]["count"], self.api.posts[-1]["price"]), ("1.00", "0.6700"))

    def test_balance_429_backs_off_then_uses_fresh_balance_and_ask(self):
        clock = self.retry_market()
        real_call = self.api.call
        reads = []

        def sometimes_limited(method, path, **kwargs):
            if path == "/portfolio/balance":
                reads.append(time.time())
                if len(reads) <= 2:
                    raise live.APIError(429, path)
            return real_call(method, path, **kwargs)

        self.enterContext(patch.object(self.api, "call", side_effect=sometimes_limited))
        engine.cycle()
        self.assertEqual(len(reads), 1)
        self.assertEqual(self.orders()[self.market["ticker"]]["state"], "rate_limited")
        self.assertFalse(self.api.posts)
        self.assertEqual(app.snapshot()["execution"]["used"], 0)
        engine.init()
        clock.return_value += 9
        engine.cycle()
        self.assertEqual(len(reads), 1)
        clock.return_value += 1
        engine.cycle()
        self.assertEqual(len(reads), 2)
        clock.return_value += 19
        engine.cycle()
        self.assertEqual(len(reads), 2)
        self.assertFalse(self.api.posts)
        self.api.balance = ".43"  # One 41-cent contract and its estimated fee.
        self.api.set_asks(self.market["ticker"], ".60", ".41")
        clock.return_value += 1
        engine.cycle()
        engine.cycle()
        self.assertEqual(len(reads), 3)
        self.assertEqual([(p["price"], p["count"]) for p in self.api.posts], [("0.5900", "1.00")])

    def test_submit_429_requires_confirmation(self):
        clock = self.retry_market()
        self.api.submit_error = live.APIError(429, "/portfolio/events/orders")
        engine.cycle()
        clock.return_value += 30
        engine.cycle()
        self.assertEqual(self.orders()[self.market["ticker"]]["state"], "unconfirmed")
        self.assertEqual(len(self.api.posts), 1)

    def test_repeated_rate_limits_resume_without_creating_duplicate_orders(self):
        clock = self.retry_market()
        ticker = self.market["ticker"]
        real_call = self.api.call
        def limited(method, path, **kwargs):
            if path == "/portfolio/balance":
                raise live.APIError(429, path)
            return real_call(method, path, **kwargs)

        with patch.object(self.api, "call", side_effect=limited):
            for attempt, delay in enumerate((10, 20, 40, 60, 60), 1):
                engine.cycle()
                self.assertEqual(self.orders()[ticker]["attempt"], attempt)
                clock.return_value += delay - 1
                engine.cycle()
                self.assertEqual(self.orders()[ticker]["attempt"], attempt)
                clock.return_value += 1
        self.assertFalse(self.api.posts)
        engine.cycle()
        self.assertEqual(self.orders()[ticker]["attempt"], 6)
        self.assertEqual(len(self.api.posts), 1)

    def test_legacy_orders_keep_identity_reservations_and_do_not_replay(self):
        with engine.db(True) as c:
            c.execute("DROP TABLE live_orders")
            c.execute("""CREATE TABLE live_orders(ticker TEXT PRIMARY KEY,client_id TEXT UNIQUE,opened REAL,
                       side TEXT,price TEXT,requested INTEGER,reserved INTEGER,state TEXT,details TEXT,
                       exchange_id TEXT,filled TEXT,principal INTEGER,fees INTEGER,checked REAL)""")
            for ticker,state in (("old","unfilled"),("pending","unconfirmed")):
                c.execute("INSERT INTO live_orders VALUES(?,?,?,'NO','0.33',2,?,?, '',NULL,?, ?,NULL,0)",
                          (ticker, ticker, time.time(), 660000, state,
                           "0" if ticker == "old" else None, 0 if ticker == "old" else None))
        engine.init()
        engine.init()
        with engine.db() as c:
            self.assertIsNone(live.next_attempt(c, "old", 1, "NO", time.time()+30))
            self.assertIsNone(live.next_attempt(c, "pending", 1, "NO", time.time()+30))
        rows = app.snapshot()["execution"]["orders"]
        self.assertEqual({(r["client_id"], r["attempt"], r["signal_price"]) for r in rows},
                         {("old",1,"0.33"), ("pending",1,"0.33")})
        self.assertEqual(app.snapshot()["execution"]["used"], 660000)

    def test_flexible_limit_respects_budget_fees_and_fractional_prices(self):
        def limit(ask, flex=2, affordable="1", cash=1_000_000):
            return live.buy_limit(Decimal(ask), flex, Decimal(affordable), cash)
        self.assertEqual(limit(".33"), Decimal(".35"))
        self.assertEqual(limit(".362", flex=0), Decimal(".362"))
        self.assertEqual(limit(".36", affordable=".37"), Decimal(".37"))
        self.assertEqual(limit(".36", cash=380_000), Decimal(".36"))
        self.assertEqual(limit(".90"), Decimal(".92"))
        self.assertEqual(limit(".99", flex=10), Decimal(".99"))


    def test_fresh_yes_ask_and_depth_before_submit(self):
        ticker = "KXBTC15M-A"
        self.api.before_position_read = lambda: self.api.set_asks(ticker, ".397", ".61", "2.5")
        self.signal(ticker)
        body = self.api.posts[0]
        self.assertEqual((body["price"], body["count"]), ("0.3970", "2.00"))
        self.assertEqual(app.snapshot()["execution"]["used"], 794000)

    def test_higher_live_ask_resizes_first_order_within_its_signal_budget(self):
        ticker = "KXBTC15M-REPRICE"
        self.api.set_asks(ticker, ".41", ".60")
        now = time.time()
        order = {"side": "YES", "price": .37, "n": 7, "confidence": .55}
        self.execution.on_signal(engine.db, 1, ticker, now + 60, now, order)
        body = self.api.posts[0]
        self.assertEqual((body["price"], body["count"]), ("0.4100", "6.00"))
        self.assertEqual(app.snapshot()["execution"]["used"], 2460000)

    def test_wide_live_spread_cannot_use_an_old_ask(self):
        self.api.set_asks("KXBTC15M-A", ".39", ".80")
        self.signal()
        self.assertFalse(self.api.posts)
        self.assertIn("spread", self.orders()["KXBTC15M-A"]["details"])

    def test_ineligible_live_quote_retries_without_reserving_funds(self):
        clock = self.retry_market()
        ticker = self.market["ticker"]
        self.api.books[ticker]["orderbook_fp"]["yes_dollars"] = []
        engine.cycle()
        self.assertEqual(self.orders()[ticker]["state"], "quote_missed")
        self.assertFalse(self.api.posts)
        self.assertEqual(app.snapshot()["execution"]["used"], 0)
        clock.return_value += 15
        self.api.set_asks(ticker, ".65", ".39")
        engine.cycle()
        self.assertEqual(self.api.posts[0]["price"], "0.6100")

    def test_drop_requires_new_forecast_and_current_direction_without_changing_paper(self):
        clock = self.retry_market()
        ticker = self.market["ticker"]
        self.market.update(no_ask_dollars=".52", yes_ask_dollars=".49")
        self.api.set_asks(ticker, ".19", ".82")
        with patch.object(engine, "chart_signal", return_value=(.40, [1,0,0,0,0])):
            engine.cycle()
        def paper_records():
            with engine.db() as c:
                return tuple(tuple(tuple(row) for row in c.execute("SELECT * FROM " + table))
                             for table in ("observations", "confidence_samples", "confidence_policy"))
        original = paper_records()
        self.assertEqual(app.snapshot()["open_count"], 1)
        self.api.set_asks(ticker, ".79", ".22")
        for direction, yes, reason in (("DOWN", .85, "15.0%"),
                                       ("UP", .40, "chart"),
                                       ("DOWN", .78, "estimated fees")):
            clock.return_value += 10
            self.chart["direction"] = direction
            with patch.object(engine, "chart_signal", return_value=(yes, [1,0,0,0,0])):
                engine.cycle()
            self.assertFalse(self.api.posts)
            self.assertIn(reason, self.orders()[ticker]["details"])
            self.assertEqual(paper_records(), original)
            self.assertEqual(app.snapshot()["execution"]["used"], 0)
        clock.return_value += 10
        with patch.object(engine, "chart_signal", return_value=(.60, [1,0,0,0,0])):
            engine.cycle()
        self.assertEqual([(p["side"], p["price"]) for p in self.api.posts], [("ask", "0.7800")])
        self.assertEqual(paper_records(), original)

    def test_paper_accepts_break_even_while_live_waits_for_fee_coverage(self):
        self.retry_market()
        self.market.update(no_ask_dollars=".75", yes_ask_dollars=".26")
        self.api.set_asks(self.market["ticker"], ".26", ".75")
        with patch.object(engine, "chart_signal", return_value=(.251, [1,0,0,0,0])):
            engine.cycle()
        self.assertEqual(app.snapshot()["open_count"], 0)
        with patch.object(engine, "chart_signal", return_value=(.25, [1,0,0,0,0])):
            engine.cycle()
        self.assertEqual(app.snapshot()["open_count"], 1)
        self.assertFalse(self.api.posts)
        self.assertIn("estimated fees", self.orders()[self.market["ticker"]]["details"])

    def test_fourth_try_buys_above_paper_when_new_forecast_covers_live_ask(self):
        clock = self.retry_market()
        ticker = self.market["ticker"]
        self.market.update(no_ask_dollars=".52", yes_ask_dollars=".49")
        self.execution.flex_cents = 0
        with patch.object(engine, "chart_signal", return_value=(.46, [1,0,0,0,0])):
            for yes, no in ((".19", ".82"), (".38", ".63"), (".39", ".6201")):
                self.api.set_asks(ticker, yes, no)
                engine.cycle()
                self.assertFalse(self.api.posts)
                self.assertEqual(self.orders()[ticker]["state"], "quote_missed")
                self.assertEqual(app.snapshot()["execution"]["used"], 0)
                clock.return_value += 10
                self.market.update(no_ask_dollars=".82", yes_ask_dollars=".19")
        engine.init()
        self.api.set_asks(ticker, ".19", ".82")
        with patch.object(engine, "chart_signal", return_value=(.10, [1,0,0,0,0])):
            engine.cycle()
        row = self.orders()[ticker]
        self.assertEqual((row["signal_price"], row["price"], row["attempt"]), ("0.52", "0.82", 4))
        self.assertEqual([(p["side"], p["price"]) for p in self.api.posts], [("ask", "0.1800")])



class SigningTest(unittest.TestCase):
    def test_missing_or_unreadable_error_body_preserves_http_status(self):
        client = live.Kalshi("test", ed25519.Ed25519PrivateKey.generate())
        client.opener = Mock()
        unreadable = Mock(wraps=io.BytesIO())
        unreadable.read.side_effect = TimeoutError()
        for stream in [io.BytesIO(b""), io.BytesIO(b"<html>Bad gateway</html>"), unreadable]:
            client.opener.open.side_effect = HTTPError("https://example.invalid", 400, "", {}, stream)
            with self.assertRaises(live.APIError) as raised:
                client.call("POST", "/portfolio/events/orders", body={})
            self.assertEqual(raised.exception.status, 400)
            self.assertEqual(str(raised.exception), "Kalshi returned HTTP 400 for /portfolio/events/orders")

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
