"""One process serves the dashboard and runs the paper worker."""
import base64
import csv
import hmac
import io
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from http.cookies import SimpleCookie, CookieError
from datetime import datetime, timezone
from decimal import Decimal

import engine
import live
import confidence
import forecast_test
from strategy import BLOCK, MIN_TRAIN

HTML = Path(__file__).with_name("dashboard.html").read_bytes()


LIVE_HTML = Path(__file__).with_name("live_dashboard.html").read_bytes()


def live_history(c):
    rows = c.execute("""SELECT l.*, o.result, o.settlement_value, p.actual AS paper_trade FROM live_orders l
                        LEFT JOIN observations o ON o.id = (SELECT obs.id FROM observations obs
                            WHERE obs.ticker=l.ticker
                            ORDER BY obs.result IS NOT NULL DESC, obs.id DESC LIMIT 1)
                        LEFT JOIN observations p ON p.account=l.account_id AND p.ticker=l.ticker
                        WHERE l.state IN ('partial','filled') AND CAST(l.filled AS REAL)>0
                        ORDER BY coalesce(l.first_fill_time,l.opened) DESC, l.client_id""")
    trades = []
    for row in rows:
        qty = Decimal(row["filled"])
        cost = row["principal"]
        fees = row["fees"]
        result = row["result"]
        yes_value = row["settlement_value"]
        if result in ("YES", "NO"):
            yes_value = int(result == "YES")
        pnl = None
        if yes_value is not None and cost is not None and fees is not None:
            unit = Decimal(str(yes_value))
            payout = qty * (unit if row["side"] == "YES" else 1-unit)
            pnl = float(payout - Decimal(cost + fees) / live.MICROS)
        paper = json.loads(row["paper_trade"]) if row["paper_trade"] else {}
        paper_forecast = paper.get("confidence") if paper.get("side") == row["side"] else None
        trades.append(dict(baseline=row["baseline_forecast"], paper_forecast=paper_forecast, ticker=row["ticker"], side=row["side"], qty=float(qty),
                           entry=float(Decimal(cost) / live.MICROS / qty) if cost is not None else None,
                           forecast=row["entry_forecast"], fill_time=row["first_fill_time"],
                           submitted=row["opened"], pnl=pnl, result=result, fees=fees))
    return trades


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if ts is not None else None


def trade(r):
    o = json.loads(r["actual"])
    return dict(account=r["account"],market=r["ticker"],opened_utc=utc(r["opened"]),side=o["side"],
                entry_rule=o.get("entry_rule","Earlier version"),
                entry_type="30-minute" if o.get("timed") else "Strategy",
                contracts=o["n"],price=o["price"],fee=o["fee"],risk=o["paid"],
                raw_probability=round(o.get("raw_confidence",o["confidence"]),4),probability=round(o["confidence"],4),result=r["result"] or "OPEN",pnl=r["pnl"])


def stats(rows):
    wins = sum(r["pnl"]>0 for r in rows)
    curve=peak=drawdown=0
    for r in rows:
        curve += r["pnl"]
        peak=max(peak,curve)
        drawdown=max(drawdown,peak-curve)
    return dict(count=len(rows),wins=wins,net=round(curve,2),drawdown=round(drawdown,2),
                rate=round(100*wins/len(rows),1) if rows else None,
                per_trade=round(curve/len(rows),2) if rows else None)


from zoneinfo import ZoneInfo

CENTRAL = ZoneInfo("America/Chicago")


def daily_trades(rows):
    days = {datetime.now(CENTRAL).date().isoformat(): []}
    for row in sorted(rows, key=lambda item: item["opened_utc"]):
        opened = datetime.fromisoformat(row["opened_utc"]).replace(tzinfo=timezone.utc).astimezone(CENTRAL)
        days.setdefault(opened.date().isoformat(), []).append(
            dict(row, local_time=opened.strftime("%I:%M %p %Z")))
    return days


def snapshot():
    with engine.db() as c:
        c.execute("BEGIN")
        a=engine.account(c)
        aid=a["id"]
        m=json.loads(a["model"])
        rows=[trade(r) for r in c.execute("SELECT * FROM observations WHERE account=? AND actual IS NOT NULL ORDER BY id",(aid,))]
        closed=[r for r in rows if r["result"]!="OPEN"]
        open_count, reserved=engine.open_risk(c,aid)
        positions=[r for r in rows if r["result"]=="OPEN"]
        progress=c.execute("SELECT COUNT(*) FROM observations WHERE account=? AND epoch=? AND json_extract(snap,'$.entry_rule')=? AND json_extract(snap,'$.family')='candles_v1' AND json_extract(snap,'$.x') IS NOT NULL AND result IN ('YES','NO')",
                           (aid,m["epoch"],engine.ENTRY_RULE)).fetchone()[0]
        ages=None if a["heartbeat"] is None else int(time.time()-a["heartbeat"])
        cached=c.execute("SELECT forecast FROM chart_cache WHERE id=1 AND end=?", (int(time.time()//300)*300,)).fetchone()
        curve = [500.0]
        settlements = c.execute("""SELECT pnl FROM observations WHERE account=? AND actual IS NOT NULL
                                   AND result IS NOT NULL ORDER BY settled,id""", (aid,)).fetchall()
        for settled in settlements:
            curve.append(round(curve[-1] + settled[0], 6))
        chart_results = c.execute("""SELECT pnl FROM observations WHERE account=? AND pnl IS NOT NULL
                                     AND json_extract(snap,'$.family')='candles_v1' ORDER BY settled,id""",(aid,)).fetchall()
        return dict(execution=live.execution.snapshot(c), entry_confidence=confidence.report(c,aid), session=a["session"], current_rule=stats([r for r in closed if r["entry_rule"]==engine.ENTRY_RULE]),forecast_test=forecast_test.summary(c,aid),chart_results=stats(chart_results), source=engine.price_source(),equity=curve,chart=json.loads(cached[0]) if cached else None,account=aid,cash=a["cash"],enabled=bool(a["enabled"]),status=a["reason"],age=ages,
                    btc=a["btc"],today=engine.daily(c,aid,time.time()),daily_limit=engine.DAILY,
                    cap=50,target=m["cap"],active=m["active_name"],seen=m["seen"],review=m["last_review"],
                    learning=(f"Forward test {m['epoch']} · {progress} of {BLOCK} markets"
                              if m["epoch"] else f"Initial training · {m['seen']} of {MIN_TRAIN} markets"),
                    positions=positions, open_count=open_count, max_positions=engine.MAX_POSITIONS,
                    reserved=reserved, all=stats(settlements),
                    recent=rows[-30:][::-1],daily_trades=daily_trades(rows),archives=a["session"]-1)


def control(action, expected):
    with engine.db(True) as c:
        a=engine.account(c)
        if a["id"]!=expected:
            return 409,"Account has changed. Refresh the dashboard."
        if action=="reset":
            if engine.pending(c, a["id"]):
                return 409,"Pause and wait for the tracked market to settle before resetting."
            engine.new_session(c)
            if live.execution.mode in ("live", "check") and not a["enabled"]:
                c.execute("UPDATE anytime_accounts SET enabled=0, reason='Paused' WHERE id=?",
                          (engine.account(c)["id"],))
        elif action in ("pause","resume"):
            c.execute("UPDATE anytime_accounts SET enabled=?,reason=? WHERE id=?",
                      (action=="resume","Waiting for next scan" if action=="resume" else "Paused",a["id"]))
        else:
            return 404,"Unknown control"
    return 200,"Saved"


SESSION_SECONDS = 12 * 60 * 60


def signature(password, expiry):
    return hmac.digest(password.encode(), ("anytime-session:" + expiry).encode(), "sha256").hex()


def login_page(error=False):
    message = "<p role=alert>That password didn’t match. Try again.</p>" if error else ""
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>Sign in · BTC Anytime</title>
    <style>*{{box-sizing:border-box}}body{{background:#101a21;color:#f3f0e8;font:17px/1.5 system-ui;
    margin:12vh auto;padding:20px;max-width:460px}}label,input,button{{display:block;width:100%}}
    input,button{{padding:12px;margin:6px 0 18px;font:inherit;border-radius:8px;border:1px solid #789}}
    button{{background:#a6efd0;color:#14281f;font-weight:650}}small{{color:#b4c4c8}}</style>
    <main><small>Bitcoin Anytime</small><h1>Sign in</h1>{message}
    <form method="post" action="/login"><label>Dashboard password
    <input type="password" name="password" autocomplete="current-password" required></label>
    <button type="submit">Open dashboard</button></form>
    <small>Use DASHBOARD_PASSWORD from your Anytime service’s Environment settings in Render.</small></main></html>""".encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def reply(self, code, data, kind="text/plain", extra=None):
        self.send_response(code)
        self.send_header("Content-Type",kind)
        self.send_header("Content-Length",str(len(data)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("X-Frame-Options","DENY")
        for key,val in (extra or {}).items():
            self.send_header(key,val)
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        token=os.getenv("DASHBOARD_PASSWORD")
        if not token:
            return True
        wanted=b"Basic "+base64.b64encode(("joao:"+token).encode())
        if hmac.compare_digest(self.headers.get("Authorization","").encode(),wanted):
            return True
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            expiry, mac = cookie["anytime_session"].value.split(".", 1)
            if (expiry.isascii() and expiry.isdigit() and len(expiry) <= 12 and int(expiry) > time.time()
                    and hmac.compare_digest(mac.encode(), signature(token, expiry).encode())):
                return True
        except (CookieError, KeyError, ValueError):
            pass
        if self.command == "GET" and urlsplit(self.path).path in ("/", "/login", "/live"):
            self.reply(200, login_page(), "text/html; charset=utf-8")
        else:
            self.reply(401, b"Open the dashboard to sign in.")
        return False

    def do_GET(self):
        path=urlsplit(self.path).path
        if path=="/health":
            return self.reply(200,b"ok")
        if not self.allowed():
            return
        if path in ("/", "/login"):
            return self.reply(200,HTML,"text/html; charset=utf-8")
        if path=="/live":
            return self.reply(200,LIVE_HTML,"text/html; charset=utf-8")
        if path=="/live-comparison.json":
            with engine.db() as c:
                summary = engine.chart_live.report(c,engine.account(c)["id"])
            return self.reply(200,json.dumps(summary,allow_nan=False).encode(),"application/json")
        if path=="/live-trades.json":
            with engine.db() as c:
                history = live_history(c)
            return self.reply(200,json.dumps(history,allow_nan=False).encode(),"application/json")
        if path=="/state":
            return self.reply(200,json.dumps(snapshot(),allow_nan=False).encode(),"application/json")
        if path=="/forecasts.csv":
            with engine.db() as c:
                payload = forecast_test.export(c,engine.account(c)["id"])
            return self.reply(200,payload,"text/csv",{"Content-Disposition":'attachment; filename="forecasts.csv"'})
        if path=="/trades.csv":
            with engine.db() as c:
                rows = [trade(r) for r in c.execute("""SELECT o.* FROM observations o
                        JOIN anytime_accounts a ON a.id=o.account
                        WHERE a.rule=? AND o.actual IS NOT NULL ORDER BY o.id""", (engine.ENTRY_RULE,))]
            out=io.StringIO()
            fields="account market opened_utc side entry_type contracts price fee risk raw_probability probability result pnl entry_rule".split()
            writer=csv.DictWriter(out,fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
            return self.reply(200,out.getvalue().encode(),"text/csv",{"Content-Disposition":'attachment; filename="anytime_trades.csv"'})
        self.reply(404,b"Not found")

    def do_POST(self):
        if self.path == "/login":
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    raise ValueError()
                fields = parse_qs(self.rfile.read(size).decode(), max_num_fields=4)
            except (ValueError, UnicodeError):
                return self.reply(400, b"Invalid form")
            password = os.getenv("DASHBOARD_PASSWORD", "")
            if not password or not hmac.compare_digest(fields.get("password", [""])[0].encode(), password.encode()):
                return self.reply(401, login_page(error=True), "text/html; charset=utf-8")
            expiry = str(int(time.time()) + SESSION_SECONDS)
            cookie = (f"anytime_session={expiry}.{signature(password, expiry)}; Path=/; "
                      f"Max-Age={SESSION_SECONDS}; HttpOnly; SameSite=Lax; Secure")
            return self.reply(303, b"", extra={"Location": "/", "Set-Cookie": cookie})
        if not self.allowed():
            return
        if self.path!="/control" or self.headers.get("X-Anytime-Control")!="1":
            return self.reply(403,b"Use dashboard controls")
        try:
            size=int(self.headers.get("Content-Length","0"))
            if not 0 < size <= 512:
                raise ValueError()
            body=json.loads(self.rfile.read(size))
            code,msg=control(body["action"],int(body["account"]))
        except (ValueError,TypeError,KeyError):
            return self.reply(400,b"Invalid request")
        self.reply(code,msg.encode())


def main():
    host=os.getenv("HOST","0.0.0.0" if os.getenv("RENDER") else "127.0.0.1")
    if host not in ("127.0.0.1","localhost","::1") and not os.getenv("DASHBOARD_PASSWORD"):
        raise SystemExit("Set DASHBOARD_PASSWORD to run on a public interface.")
    live.execution = live.Execution.from_env()
    if live.execution.mode == "live" and os.getenv("RENDER"):
        live.check_render_disk(engine.PATH)
    engine.init()
    server=ThreadingHTTPServer((host,int(os.getenv("PORT","8501"))),Handler)
    stop=threading.Event()
    threading.Thread(target=engine.worker,args=(stop,),daemon=True).start()
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()


if __name__=="__main__":
    main()
