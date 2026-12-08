"""Forward-only BTC forecasts. Completed minute bars and timestamped spot observations."""
import math
import statistics
from threading import Thread
import time
import logging
from datetime import datetime, timezone
from urllib.parse import urlencode

from strategy import clamp, chart_signal, probability

MIN_PROBABILITY = .60
SOURCE_NOTE = "Final-minute average estimated from sampled spot quotes."


class Feed:
    def __init__(self):
        self.latest = None
        self.ticks = []
        self.source = None

    def poll(self, stop, get, url):
        while not stop.is_set():
            end = int(time.time() // 60) * 60
            try:
                if self.latest is None or self.latest[0] != end:
                    as_utc = lambda ts: datetime.fromtimestamp(ts, timezone.utc).isoformat()
                    data = get(url + "?" + urlencode(dict(granularity=60, start=as_utc(end-1800), end=as_utc(end))))
                    by_time = {int(row[0]): float(row[4]) for row in data if int(row[0]) < end}
                    closes = [by_time[t] for t in range(end-1800, end, 60)]
                    if all(math.isfinite(p) and p > 0 for p in closes):
                        self.latest = end, closes
            except Exception as exc:
                logging.warning("Minute chart unavailable: %s", type(exc).__name__)
            stop.wait(5 if self.latest is None or self.latest[0] != end else max(1,end+60-time.time()))

    def start(self, stop, get, url):
        Thread(target=self.poll, args=(stop,get,url), name="minute-chart", daemon=True).start()

    def tick(self, ts, price, source, now):
        if self.source != source:
            self.ticks.clear()
            self.source = source
        self.ticks = [(t,p) for t,p in self.ticks if t >= now-90]
        if price and now-45 <= ts <= now and (not self.ticks or ts > self.ticks[-1][0]):
            self.ticks.append((ts,price))

    def closing_target(self, strike, close, now):
        start = close-60
        if now <= start:
            return strike
        before = [(t,p) for t,p in self.ticks if t <= start]
        if not before or start-before[-1][0] > 15:
            return None
        last, price = start, before[-1][1]
        area = 0.
        for t,p in self.ticks:
            if start < t <= now:
                if t-last > 15:
                    return None
                area += (t-last)*price
                last,price = t,p
        if now-last > 15:
            return None
        return (60*strike-area-(now-last)*price)/(close-now)


feed = Feed()


def init(c):
    c.execute("""CREATE TABLE IF NOT EXISTS live_forecast_pairs(
        account INTEGER, ticker TEXT, phase TEXT, sampled REAL, raw REAL, candidate REAL,
        baseline REAL, yes_ask REAL, no_ask REAL, source TEXT, PRIMARY KEY(account,ticker,phase))""")
    c.execute("CREATE INDEX IF NOT EXISTS live_forecast_training ON live_forecast_pairs(account,phase,raw)")


def predict(c, account, market, close, now, spot, chart, weights, quotes):
    remaining = close-now
    bars = feed.latest
    if not (0 < remaining <= 900 and spot and chart and quotes and bars and
            chart["end"] == int(now//300)*300 and bars[0] == int(now//60)*60):
        return None
    strike = float(market["floor_strike"])
    if not math.isfinite(strike) or strike <= 0:
        return None
    base = chart_signal(chart,spot,strike,remaining)
    if not base:
        return None
    baseline = probability(base[0],weights,base[1])
    closes = bars[1]
    returns = [math.log(b/a) for a,b in zip(closes,closes[1:])]
    sigma = max(statistics.stdev(returns), chart["rms"]/math.sqrt(5)*.5, .000001)
    # Reduce the projected trend when completed closes keep crossing the target.
    persistence = abs(sum(1 if p>strike else -1 if p<strike else 0 for p in closes[-5:]))/5
    drift = clamp(.5*statistics.mean(returns[-5:]) + .5*chart["drift"]/5, -sigma/2, sigma/2)*persistence
    target = feed.closing_target(strike,close,now)
    if target is None:
        return None
    # Time-averaged Brownian variance in minutes: T-L+L/3, with L=min(T,1).
    window = min(remaining,60)
    trend_time = (remaining-window/2)/60
    variance_time = (remaining-2*window/3)/60
    z = (math.log(spot/max(target,.000001))+drift*trend_time)/(sigma*math.sqrt(variance_time))
    raw = clamp((1+math.erf(z/math.sqrt(2)))/2,.001,.999)
    phase = "Final minute" if remaining<=60 else "Last five" if remaining<=300 else "Middle five" if remaining<=600 else "Opening five"
    band = int(raw*10)
    # One previously settled observation per market and phase, binned by raw YES probability.
    n,wins = c.execute("""SELECT count(*),sum(o.result='YES') FROM live_forecast_pairs f
        JOIN observations o ON o.account=f.account AND o.ticker=f.ticker
        WHERE f.account=? AND f.phase=? AND f.raw>=? AND f.raw<? AND o.settled<=?
        AND o.result IN ('YES','NO') AND f.source=?""",(account,phase,band/10,(band+1)/10,now,feed.source)).fetchone()
    candidate = (20*raw+(wins or 0))/(20+n)
    c.execute("""INSERT OR IGNORE INTO live_forecast_pairs VALUES(?,?,?,?,?,?,?,?,?,?)""",
              (account,market["ticker"],phase,now,raw,candidate,baseline,quotes["YES"][0],quotes["NO"][0],feed.source))
    return baseline,candidate


def report(c, account):
    rows = c.execute("""SELECT f.*,o.result FROM live_forecast_pairs f JOIN observations o
        ON f.account=o.account AND f.ticker=o.ticker WHERE f.account=?
        AND o.result IN ('YES','NO') ORDER BY f.sampled""",(account,))
    groups = {}
    for row in rows:
        phase = groups.setdefault(row["phase"],{"n":0,"baseline":[0.,0.],"candidate":[0.,0.]})
        phase["n"] += 1
        yes = int(row["result"]=="YES")
        for name in ("baseline","candidate"):
            p = row[name]
            phase[name][0] += (p-yes)**2
            side = "YES" if p>=.5 else "NO"
            prob = max(p,1-p)
            ask = row["yes_ask"] if side=="YES" else row["no_ask"]
            if prob>=MIN_PROBABILITY and prob>ask:
                fee = math.ceil(.07*ask*(1-ask)*100)/100
                phase[name][1] += int(row["result"]==side)-ask-fee
    return groups
