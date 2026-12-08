"""Production execution for fresh Anytime signals; the paper ledger stays independent."""
import base64
import json
import os
import re
import time
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

API_ROOT = "https://external-api.kalshi.com"
API_PATH = "/trade-api/v2"
MICROS = 1_000_000
FRESH_SECONDS = 12
RETRY_INTERVAL = 10
DEFAULT_FLEX_CENTS = 0
# Standard KXBTC15M taker fee estimate, applied only when sizing against cash.
BTC_TAKER_RATE = Decimal("0.07")


def number(value):
    try:
        n = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid numeric value") from exc
    if not n.is_finite() or n < 0:
        raise ValueError("Invalid numeric value")
    return n


def micros(value):
    n = number(value) * MICROS
    if n != n.to_integral_value() or n > 2**63 - 1:
        raise ValueError("Unsupported dollar amount")
    return int(n)


def limit_setting(name):
    try:
        value = micros(os.environ[name])
        if value < 10_000 or value % 10_000:
            raise ValueError()
        return value
    except (KeyError, ValueError, ArithmeticError):
        raise ValueError(f"Set {name} to a positive dollar amount in whole cents.") from None


class APIError(Exception):
    def __init__(self, status, operation, reason=""):
        self.status = status
        summary = f"Kalshi returned HTTP {status} for {operation}"
        super().__init__(f"{reason} (HTTP {status})" if reason else summary)


def rejection_reason(response):
    # The exchange wraps most errors in "error". Request parsing errors use the root.
    try:
        payload = json.loads(response.read(8192))
    except (ValueError, OSError, HTTPException, RecursionError):
        return ""
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if not isinstance(error, dict):
        error = {}
    parts = []
    for field in ("code", "message", "details"):
        value = error.get(field) or payload.get(field)
        if isinstance(value, str):
            value = " ".join(value.split())[:300]
            if value and value not in parts:
                parts.append(value)
    return " · ".join(parts)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Kalshi:
    def __init__(self, key_id, key):
        self.key_id = key_id
        self.key = key
        self.opener = build_opener(NoRedirect())

    @classmethod
    def from_env(cls):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
        key_id = os.getenv("KALSHI_API_KEY_ID", "").strip()
        if not key_id:
            raise ValueError("Set KALSHI_API_KEY_ID to your production API key ID.")
        path = os.getenv("KALSHI_PRIVATE_KEY_PATH", "/etc/secrets/kalshi.key").strip()
        if not path or "PRIVATE KEY" in path or "\n" in path:
            raise ValueError("Enter the secret file path in KALSHI_PRIVATE_KEY_PATH, for example /etc/secrets/kalshi.key.")
        try:
            raw = Path(path).read_bytes().strip()
        except FileNotFoundError:
            raise ValueError("Secret file missing. Match the filename under this service’s Secret Files to KALSHI_PRIVATE_KEY_PATH, then redeploy.") from None
        except IsADirectoryError:
            raise ValueError("The private key path points to a folder. Include the filename at the end of the path.") from None
        except OSError:
            raise ValueError("The service cannot read the configured secret file. Check the path and file access.") from None
        if not raw:
            raise ValueError("Secret file is empty. Paste the downloaded private key into the secret file and redeploy.")
        raw = raw.replace(b"\\r\\n", b"\n").replace(b"\\n", b"\n").replace(b"\r\n", b"\n")
        blocks = list(re.finditer(rb"-----BEGIN ((?:[A-Z0-9]+ )*PRIVATE KEY)-----", raw))
        if len(blocks) != 1:
            raise ValueError("Secret file found. Its contents must contain exactly one BEGIN PRIVATE KEY or BEGIN RSA PRIVATE KEY block.")
        marker = blocks[0]
        end = b"-----END " + marker[1] + b"-----"
        stop = raw.find(end, marker.end())
        if stop < 0:
            raise ValueError("Secret file found. The matching END line is missing. Copy the complete private key.")
        try:
            key = serialization.load_pem_private_key(raw[marker.start():stop + len(end)], password=None)
        except TypeError:
            raise ValueError("The private key is password-protected. This bot requires an unencrypted Kalshi private key.") from None
        except ValueError:
            raise ValueError("Secret file found, but the PEM data could not be decoded. Copy the original downloaded key again, including every line.") from None
        if not isinstance(key, (rsa.RSAPrivateKey, ed25519.Ed25519PrivateKey)):
            raise ValueError("The Kalshi private key must use RSA or Ed25519.")
        return cls(key_id, key)

    def call(self, method, path, *, query=None, body=None):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ed25519, padding
        ts = str(int(time.time() * 1000))
        message = (ts + method + API_PATH + path).encode()
        if isinstance(self.key, ed25519.Ed25519PrivateKey):
            signature = self.key.sign(message)
        else:
            sha = hashes.SHA256()
            pss = padding.PSS(mgf=padding.MGF1(sha), salt_length=sha.digest_size)
            signature = self.key.sign(message, pss, sha)
        url = API_ROOT + API_PATH + path
        if query:
            url += "?" + urlencode(query)
        request = Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                          headers={"KALSHI-ACCESS-KEY": self.key_id,
                                   "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode(),
                                   "KALSHI-ACCESS-TIMESTAMP": ts, "Content-Type": "application/json",
                                   "Accept": "application/json", "User-Agent": "BTC-Anytime/1"})
        try:
            with self.opener.open(request, timeout=5) as response:
                data = json.load(response)
                if not isinstance(data, dict):
                    raise ValueError("Unexpected Kalshi response")
                return data
        except HTTPError as exc:
            try:
                reason = rejection_reason(exc)
            finally:
                exc.close()
            raise APIError(exc.code, path, reason) from None

    def pages(self, path, field, **filters):
        query = dict(subaccount=0, limit=100, **filters)
        seen = set()
        while True:
            data = self.call("GET", path, query=query)
            if not isinstance(data[field], list):
                raise ValueError("Invalid page of Kalshi records")
            yield from data[field]
            cursor = data.get("cursor") if field == "market_positions" else data["cursor"]
            if not cursor:
                break
            if cursor in seen:
                raise ValueError("Repeated Kalshi pagination cursor")
            query["cursor"] = cursor
            seen.add(cursor)


READ_ERRORS = (APIError, OSError, HTTPException, KeyError, ValueError, TypeError, ArithmeticError)


def issue(exc):
    return str(exc) if isinstance(exc, APIError) else "Could not verify Kalshi data (" + type(exc).__name__ + ")"


def check_render_disk(db_path):
    # Render persistent disks are mounted volumes. Walk ancestors to support custom mount paths.
    parent = Path(db_path).resolve().parent
    ancestors = {parent, *parent.parents} - {Path("/")}
    if any(os.path.ismount(p) for p in ancestors):
        return
    # Linux bind mounts can share their parent filesystem's device number.
    mounts = Path("/proc/self/mountinfo")
    if mounts.is_file():
        for line in mounts.read_text().splitlines():
            if Path(line.split()[4].replace(r"\040", " ")) in ancestors:
                return
    raise ValueError("Live mode requires ANYTIME_DB_PATH on your Render persistent disk, "
                     "for example /var/data/anytime.sqlite3 on a disk mounted at /var/data.")


def init(c):
    columns = {r[1] for r in c.execute("PRAGMA table_info(live_orders)")}
    migrate = bool(columns) and "attempt" not in columns
    if migrate:
        c.execute("ALTER TABLE live_orders RENAME TO live_orders_legacy")
    c.execute("""CREATE TABLE IF NOT EXISTS live_orders (
        ticker TEXT NOT NULL, attempt INTEGER NOT NULL, account_id INTEGER, signal_price TEXT NOT NULL,
        client_id TEXT NOT NULL UNIQUE, opened REAL NOT NULL,
        side TEXT NOT NULL, price TEXT NOT NULL, requested INTEGER NOT NULL DEFAULT 0,
        reserved INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL, details TEXT NOT NULL DEFAULT '',
        exchange_id TEXT, filled TEXT, principal INTEGER, fees INTEGER, checked REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(ticker,attempt))""")
    if migrate:
        fields = ("ticker,client_id,opened,side,price,requested,reserved,state,details,"
                  "exchange_id,filled,principal,fees,checked")
        # Old journal entries have no session identity. Keep their history and reservations.
        c.execute(f"""INSERT INTO live_orders ({fields},attempt,signal_price)
                      SELECT {fields},1,price FROM live_orders_legacy""")
        c.execute("DROP TABLE live_orders_legacy")
    columns = {row[1] for row in c.execute("PRAGMA table_info(live_orders)")}
    for name in ("entry_forecast", "first_fill_time", "baseline_forecast"):
        if name not in columns:
            c.execute(f"ALTER TABLE live_orders ADD COLUMN {name} REAL")
    c.execute("CREATE INDEX IF NOT EXISTS live_orders_by_time ON live_orders(opened)")


def day_used(c, now):
    start = now - now % 86400
    return c.execute("""SELECT COALESCE(SUM(COALESCE(principal,reserved)),0) FROM live_orders
                        WHERE opened>=? AND opened<?""", (start, start + 86400)).fetchone()[0]


def order_body(ticker, side, price, count, client_id):
    yes_price = price if side == "YES" else 1 - price
    return dict(ticker=ticker, side="bid" if side == "YES" else "ask", price=f"{yes_price:.4f}",
                count=f"{count}.00", time_in_force="immediate_or_cancel", subaccount=0,
                self_trade_prevention_type="taker_at_cross", client_order_id=client_id)


def next_attempt(c, ticker, account, side, sampled, *, independent=False):
    last = c.execute("""SELECT attempt,state,opened,account_id,side FROM live_orders
                        WHERE ticker=? ORDER BY attempt DESC LIMIT 1""", (ticker,)).fetchone()
    if last is None:
        return 1
    if last["account_id"] != account or (not independent and last["side"] != side) or last["state"] not in ("unfilled", "quote_missed", "rate_limited"):
        return None
    if last["state"] == "unfilled" and not c.execute(
            "SELECT 1 FROM live_orders WHERE ticker=? AND attempt<? AND requested>0 LIMIT 1",
            (ticker, last["attempt"])).fetchone():
        return last["attempt"] + 1
    delay = RETRY_INTERVAL
    if last["state"] == "rate_limited":
        # Look back only far enough to reach the one-minute backoff.
        previous = c.execute("""SELECT state FROM live_orders WHERE ticker=? AND attempt<?
                                ORDER BY attempt DESC LIMIT 3""", (ticker, last["attempt"]))
        for row in previous:
            if row["state"] != "rate_limited":
                break
            delay = min(60, delay * 2)
    if sampled >= last["opened"] + delay:
        return last["attempt"] + 1
    return None


def orderbook_ask(data, side):
    levels = data["orderbook_fp"]["no_dollars" if side == "YES" else "yes_dollars"]
    if not levels:
        raise ValueError("Empty order book on the requested side")
    bid, quantity = map(number, levels[-1])
    if not 0 < bid < 1 or bid != bid.quantize(Decimal(".0001")) or quantity <= 0:
        raise ValueError("Invalid order book level")
    return 1 - bid, int(quantity)


def orderbook_quotes(data):
    return {side: orderbook_ask(data, side) for side in ("YES", "NO")}


def cash_contracts(cash, price):
    # Round available cash down to cents so a fee rounded up cannot exceed it.
    cash_dollars = Decimal(cash // 10_000) / 100
    unit_cost = price + BTC_TAKER_RATE * price * (1 - price)
    return int(cash_dollars // unit_cost)


def buy_limit(ask, flex_cents, affordable, cash):
    # The caller has already checked that the quoted ask is affordable.
    ceiling = min(ask + Decimal(flex_cents) / 100, affordable)
    if ask > ceiling:
        return None
    # Whole-cent prices are valid across the supported tick schedules. A valid
    # displayed fractional-cent ask can also be used as quoted.
    for cents in range(min(99, int(ceiling * 100)), int(ask * 100), -1):
        price = Decimal(cents) / 100
        if cash_contracts(cash, price) >= 1:
            return price
    return ask


class Execution:
    def __init__(self, mode="paper", api=None, per_order=0, per_day=0, flex_cents=DEFAULT_FLEX_CENTS, independent=True):
        self.mode, self.api = mode, api
        self.per_order, self.per_day = per_order, per_day
        self.independent = independent
        self.flex_cents = flex_cents
        self.balance = None
        self.balance_index = None
        self.balance_at = None
        self.connection = "Waiting for the first balance check"
        self.next_check = 0

    @classmethod
    def from_env(cls):
        mode = os.getenv("KALSHI_MODE", "paper").strip().lower()
        if mode == "paper":
            return cls()
        if mode not in ("check", "live"):
            raise ValueError("KALSHI_MODE must be paper, check or live.")
        if not os.getenv("DASHBOARD_PASSWORD"):
            raise ValueError("Set DASHBOARD_PASSWORD for access to your Kalshi account dashboard.")
        per_order = limit_setting("LIVE_MAX_ORDER_USD") if mode == "live" else 0
        per_day = limit_setting("LIVE_MAX_DAILY_SPEND_USD") if mode == "live" else 0
        flex = DEFAULT_FLEX_CENTS
        if mode == "live":
            setting = os.getenv("LIVE_PRICE_FLEX_CENTS", str(DEFAULT_FLEX_CENTS)).strip()
            if not re.fullmatch(r"[0-9]{1,2}", setting):
                raise ValueError("Set LIVE_PRICE_FLEX_CENTS to a whole number from 0 to 99.")
            flex = int(setting)
        try:
            api = Kalshi.from_env()
        except ValueError as exc:
            if mode == "live":
                raise
            check = cls("check")
            check.connection = str(exc)
            return check
        return cls(mode, api, per_order, per_day, flex)

    def read_balance(self, ticker=None):
        self.next_check = time.time() + 60
        if ticker is None:
            path, field, expected = "/series/KXBTC15M", "series", "KXBTC15M"
        else:
            path, field, expected = "/markets/" + quote(ticker, safe=""), "market", ticker
        try:
            metadata = self.api.call("GET", path)[field]
            index = metadata["exchange_index"]
            if metadata["ticker"] != expected or type(index) is not int or index < 0:
                raise ValueError("Invalid exchange assignment")
            data = self.api.call("GET", "/portfolio/balance", query={"subaccount": 0, "exchange_index": index})
            cash = micros(data["balance_dollars"]) if "balance_dollars" in data else micros(number(data["balance"]) / 100)
        except READ_ERRORS as exc:
            self.balance = self.balance_index = self.balance_at = None
            self.connection = "BTC exchange cash unavailable. " + issue(exc)
            raise
        self.balance = cash
        self.balance_index = index
        self.balance_at = time.time()
        self.connection = "Production balance verified"
        return cash

    def on_signal(self, db, account, ticker, close, sampled, order):
        if self.mode != "live":
            return
        if not ticker.startswith("KXBTC15M-") or order["side"] not in ("YES", "NO"):
            return
        attempt = order.get("live_attempt", 1)
        with db() as c:
            if attempt != next_attempt(c, ticker, account, order["side"], sampled, independent=self.independent):
                return
            first_order = not c.execute(
                "SELECT 1 FROM live_orders WHERE ticker=? AND requested>0 LIMIT 1", (ticker,)).fetchone()
            if attempt > 1 and not self.independent:
                # Older workers send a recalculated quote on retries. Read the committed paper fill.
                paper = c.execute("""SELECT actual FROM observations
                                     WHERE account=? AND ticker=? AND actual IS NOT NULL AND result IS NULL""",
                                  (account, ticker)).fetchone()
                if paper is None:
                    return
                original = json.loads(paper["actual"])
                if original["side"] != order["side"]:
                    return
                order = original
        forecast = order.get("confidence")
        if self.independent and (forecast is None or not Decimal(".60") <= number(forecast) <= 1):
            return
        signal_ask = number(order["price"])
        if not 0 < signal_ask < 1 or signal_ask != signal_ask.quantize(Decimal(".0001")):
            return
        identity = "kalshi:btc-anytime:primary:" + ticker
        if attempt > 1:
            identity += f":attempt:{attempt}"
        client_id = str(uuid.uuid5(uuid.NAMESPACE_URL, identity))
        reason = ""
        cash = 0
        limited = None
        try:
            cash = self.read_balance(ticker)
            if next(self.api.pages("/portfolio/positions", "market_positions", ticker=ticker,
                                   count_filter="position"), None) is not None:
                reason = "An existing Kalshi position uses this market."
            elif next(self.api.pages("/portfolio/orders", "orders", ticker=ticker, status="resting"), None) is not None:
                reason = "A resting Kalshi order uses this market."
        except READ_ERRORS as exc:
            if isinstance(exc, APIError) and exc.status == 429:
                limited = issue(exc)
            else:
                reason = issue(exc)
        book_ask = None
        depth = 0
        quote_issue = ""
        if not reason and not limited:
            try:
                path = "/markets/" + quote(ticker, safe="") + "/orderbook"
                book = self.api.call("GET", path, query={"depth": 1})
                book_ask, depth = orderbook_ask(book, order["side"])
                if depth < 1:
                    quote_issue = "Less than one contract available at the live ask."
            except READ_ERRORS as exc:
                if isinstance(exc, APIError) and exc.status == 429:
                    limited = issue(exc)
                else:
                    quote_issue = "Live order book unavailable. " + issue(exc)
        with db(True) as c:
            if attempt != next_attempt(c, ticker, account, order["side"], sampled, independent=self.independent):
                return
            now = time.time()
            row = c.execute("""SELECT a.enabled FROM anytime_accounts a WHERE a.id=? AND NOT EXISTS
                               (SELECT 1 FROM anytime_accounts b WHERE b.rule=a.rule AND b.session>a.session)""",
                            (account,)).fetchone()
            if row is None or not row["enabled"]:
                reason = "Entries paused or paper session changed."
            if now >= close or not 0 <= now - sampled <= FRESH_SECONDS:
                reason = "Signal expired before submission."
            budget = min(self.per_order, self.per_day - day_used(c, now), cash, order["n"] * micros(signal_ask))
            count = 0
            price = None
            if not reason and not quote_issue and not limited:
                target = min(signal_ask, book_ask) if first_order and not self.independent else book_ask
                if cash_contracts(cash, target) == 0:
                    reason = (f"BTC exchange cash ${Decimal(cash) / MICROS:.2f} cannot cover "
                              f"one contract at ${target:.4f} plus estimated fees.")
                elif budget < micros(target):
                    reason = "Remaining order or daily budget cannot cover one contract."
                else:
                    ceiling = Decimal(budget) / MICROS
                    if self.independent:
                        ceiling = min(ceiling, number(forecast)-Decimal(".00000001"))
                    elif first_order:
                        ceiling = min(ceiling, signal_ask)
                    price = buy_limit(target, self.flex_cents if first_order else 0, ceiling, cash)
                    if price is None:
                        quote_issue = "Latest ask exceeds the independent forecast or available budget."
                    else:
                        count = min(order["n"], depth, budget // micros(price), cash_contracts(cash, price))
            state = "unconfirmed"
            if reason:
                state = "skipped"
            elif limited:
                state = "rate_limited"
                reason = limited + ". No order sent. Will recheck the market while the market is open."
            elif quote_issue:
                state = "quote_missed"
            # Commit before sending. Only the winning worker may transmit this attempt,
            # even if the response is lost or the process dies immediately afterward.
            inserted = c.execute("""INSERT OR IGNORE INTO live_orders
                (ticker,attempt,account_id,signal_price,client_id,opened,side,price,requested,reserved,state,details,entry_forecast,baseline_forecast)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ticker, attempt, account, str(signal_ask), client_id, now, order["side"], str(price or book_ask or signal_ask),
                 count, count * micros(price) if count else 0, state, reason or quote_issue, float(forecast) if forecast is not None else None, order.get("baseline")))
            if not count or inserted.rowcount != 1:
                return
        # SQLite can block on commit. Recheck freshness immediately before transmission.
        if time.time() >= min(close, sampled + FRESH_SECONDS):
            with db(True) as c:
                c.execute("""UPDATE live_orders SET state='skipped',reserved=0,requested=0,
                             details='Signal expired before submission.' WHERE client_id=? AND state='unconfirmed'""", (client_id,))
            return
        body = order_body(ticker, order["side"], price, count, client_id)
        state, detail, exchange_id = "unconfirmed", "Checking exchange order history.", None
        try:
            reply = self.api.call("POST", "/portfolio/events/orders", body=body)
            exchange_id = reply["order_id"]
            if not isinstance(exchange_id, str) or not exchange_id or reply.get("client_order_id", client_id) != client_id:
                exchange_id = None
                raise ValueError("Invalid order acknowledgement")
            state, detail = "confirming", "Accepted. Checking actual fills."
        except READ_ERRORS as exc:
            detail = issue(exc)
            if isinstance(exc, APIError) and exc.status in (400, 401, 403, 404, 410, 422):
                state = "rejected"
        with db(True) as c:
            c.execute("""UPDATE live_orders SET state=?,details=?,exchange_id=?,
                         reserved=CASE WHEN ?='rejected' THEN 0 ELSE reserved END
                         WHERE client_id=? AND state='unconfirmed'""", (state, detail, exchange_id, state, client_id))

        if first_order and not self.independent and state == "confirming":
            with db() as c:
                row = c.execute("SELECT * FROM live_orders WHERE client_id=?", (client_id,)).fetchone()
            try:
                result = self.reconcile(db, row)
            except READ_ERRORS:
                return  # Normal polling will reconcile this attempt before any retry.
            now = time.time()
            if result == "unfilled" and now < close:
                self.on_signal(db, account, ticker, close, now, dict(order, live_attempt=attempt + 1))

    def reconcile(self, db, row):
        if row["exchange_id"]:
            path = "/portfolio/orders/" + quote(row["exchange_id"], safe="")
            order = self.api.call("GET", path)["order"]
        else:
            orders = self.api.pages("/portfolio/orders", "orders", ticker=row["ticker"])
            order = next((o for o in orders if o["client_order_id"] == row["client_id"]), None)
            if order is None:
                return
        if order["client_order_id"] != row["client_id"] or order["ticker"] != row["ticker"]:
            raise ValueError("Order identity mismatch")
        if row["exchange_id"] and row["exchange_id"] != order["order_id"]:
            raise ValueError("Exchange order mismatch")
        if order["status"] not in ("executed", "canceled"):
            return
        expected = number(order["fill_count_fp"])
        if expected > row["requested"]:
            raise ValueError("Unexpected filled quantity")
        n = principal = fees = Decimal(0)
        seen = set()
        fill_times = []
        if expected:
            for f in self.api.pages("/portfolio/fills", "fills", order_id=order["order_id"]):
                if f["order_id"] != order["order_id"] or f["ticker"] != row["ticker"] or f["outcome_side"].upper() != row["side"]:
                    raise ValueError("Fill identity mismatch")
                if f["fill_id"] in seen:
                    continue
                seen.add(f["fill_id"])
                units = number(f["count_fp"])
                price = number(f[row["side"].lower() + "_price_dollars"])
                if price > number(row["price"]):
                    raise ValueError("Fill price above limit")
                try:
                    stamp = datetime.fromisoformat(f["created_time"].replace("Z", "+00:00"))
                    if stamp.tzinfo is not None:
                        fill_times.append(stamp.timestamp())
                except (KeyError, ValueError, TypeError, AttributeError, OverflowError, OSError):
                    pass
                n += units
                principal += units * price
                fees += number(f["fee_cost"])
        if n != expected:
            return  # Fill records may lag the order response.
        state = "filled" if n == row["requested"] else "partial" if n else "unfilled"
        with db(True) as c:
            c.execute("""UPDATE live_orders SET state=?,details='',exchange_id=?,filled=?,principal=?,fees=?,first_fill_time=?
                         WHERE client_id=? AND state IN ('unconfirmed','confirming')""",
                      (state, order["order_id"], str(n), micros(principal), micros(fees),
                       min(fill_times) if fill_times and len(fill_times) == len(seen) else None, row["client_id"]))

        return state

    def refresh_display_balance(self):
        if self.api is not None and time.time() >= self.next_check:
            try:
                self.read_balance()
            except READ_ERRORS:
                pass  # read_balance sets the dashboard status for failures on either path.

    def poll(self, db, *, refresh_balance=True):
        if self.api is None:
            return
        if refresh_balance:
            self.refresh_display_balance()
        now = time.time()
        with db() as c:
            rows = c.execute("""SELECT * FROM live_orders WHERE state IN ('unconfirmed','confirming')
                                AND checked<=? ORDER BY checked, opened DESC LIMIT 3""", (now - 20,)).fetchall()
        for row in rows:
            detail = ""
            try:
                self.reconcile(db, row)
            except READ_ERRORS as exc:
                detail = issue(exc)
            with db(True) as c:
                c.execute("""UPDATE live_orders SET checked=?,details=CASE WHEN ?='' THEN details ELSE ? END
                             WHERE client_id=? AND state IN ('unconfirmed','confirming')""",
                          (now, detail, detail, row["client_id"]))

    def snapshot(self, c):
        rows = c.execute("""SELECT ticker, attempt, signal_price, side, opened, state, details, price, requested, filled,
                                   principal, fees, exchange_id, client_id FROM live_orders ORDER BY opened DESC LIMIT 50""")
        return dict(mode=self.mode, connection=self.connection, balance=self.balance, balance_at=self.balance_at,
                    balance_index=self.balance_index,
                    per_order=self.per_order, per_day=self.per_day, used=day_used(c, time.time()),
                    independent=self.independent, max_attempts=None, flex_cents=self.flex_cents,
                    orders=[dict(r) for r in rows])


execution = Execution()
