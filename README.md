# Bitcoin Anytime

Anytime runs a single $500 paper account on Kalshi’s 15-minute Bitcoin markets (KXBTC15M). It evaluates a candidate forecast against its own current model on new markets.

## Start on Render

1. On iPhone, tap the ZIP in Files to extract it. Create a new GitHub repository, upload the extracted files, and commit them. Place `render.yaml`, `app.py`, `engine.py`, `strategy.py`, `forecast_test.py`, and `dashboard.html` at the repository root.
2. In Render choose **New → Blueprint**, select that new repository, and review the service before creating it. The included configuration requests one **paid Starter web service** and a **1 GB persistent disk**.
3. In the new service’s **Environment** settings, copy the generated `DASHBOARD_PASSWORD`. Open the service URL in Safari and enter it. You can use **Share → Add to Home Screen** for quick access. Once deployed, the service runs with the phone closed.
4. Look for **Worker online**. The status line shows why an entry is waiting.

## Entry rules

Anytime can enter once per market from open until just before close, including the final minute. Every whole-cent ask from 1¢ through 99¢ is eligible when quoted depth, spread (up to 10¢), chart direction, available risk budget and adjusted forecast qualify. The required forecast advantage is the smaller of 12 percentage points and half the distance between the ask and $1. A 50¢ ask requires 62%, a 90¢ ask requires 95%, and a 99¢ ask requires 99.5%. These margins are experimental. Paper results assume the displayed ask, zero fees and no slippage. The worker polls periodically and can miss short-lived quotes.

The default signal uses three hours of completed five-minute Coinbase BTC-USD candles and a fresh Coinbase spot price. Kalshi supplies the market, strike, quote, and final settlement. Coinbase spot is a proxy for the settlement index. If you have licensed CF Benchmarks access, the existing optional `CFB_USERNAME` and `CFB_API_KEY` settings select BRTI for spot. The application only reads market data. It has no Kalshi order-placement route.

## Model selection and sizing

After 30 training observations, the bot freezes a candidate model. It scores the candidate and its current model on the same next 40 eligible settled forecasts, simulating each model’s orders at a $20 target. The candidate must improve the Brier score by at least 0.005, take at least 12 trades, earn positive P/L that exceeds the current model’s P/L, and stay profitable after removing its biggest win.

When promoted, the candidate becomes the active model and the sizing target increases by $10, up to $50. An unsuccessful review returns the target to $20. Whole-contract rounding can take a $20 entry slightly above its target. The bot also checks cash, book depth, a maximum of five open positions, and a default $250 daily loss allowance (UTC) including open risk. Set `DAILY_LOSS_LIMIT` on Render to choose a different allowance.

## Dashboard and history

The dashboard shows Anytime’s available cash, open positions, equity, realized P/L, win rate, average profit per settled trade, and largest peak-to-trough decline in settled P/L.

**Daily trades** groups Anytime entries by New Orleans date and displays their settled P/L and any open positions. The separate forecast-accuracy panel samples the first valid forecast with 4:30–5:00 remaining for up to 100 markets per session. That measurement does not trigger entries.

**Pause entries** keeps settlement running. **Archive and reset** starts a fresh $500 account and restarts learning. Previous Anytime trades remain available in the trade CSV. Pending markets for the current account must settle before resetting.

## Run locally

Use Python 3.11 or later with system timezone data. Run this command from the extracted directory.

```sh
python app.py
```

Open [the local dashboard](http://127.0.0.1:8501). Keep the process running. By default the app binds to localhost and stores the ledger in `anytime.sqlite3`. The Render Blueprint sets `ANYTIME_DB_PATH` to `/var/data/anytime.sqlite3`. Run the verification suite with the following command.

```sh
python -m unittest -v
```

[Kalshi public market data](https://docs.kalshi.com/getting_started/quick_start_market_data) · [Coinbase candles](https://docs.cdp.coinbase.com/api-reference/exchange-api/rest-api/products/get-product-candles) · [Render persistent disks](https://render.com/docs/disks)

## Confidence at entry

Each paper account tests its own forecasts starting with new eligible entries after this update. It records one otherwise eligible opportunity per market before the outcome is known and tracks the actual entry separately if a later quote qualifies. A fresh calibration begins with the raw forecast.

After 30 settled opportunities, the bot fits a factor between zero and one using its own recent results. For a favored side, the adjusted forecast is 50% plus that factor times the original distance above 50%. A factor of 0.75 takes an 80% forecast to 72.5%. The candidate is frozen for the next 40 eligible outcomes. It takes effect only if Brier score improves by at least 0.005, at least 12 hypothetical entries qualify, and the adjusted entries show positive simulated P/L at least as high as the incumbent on the same first quotes, normalized to $20 risk each. Skipped entries count as zero in that comparison. A new round then begins. A rejected candidate cannot change the active adjustment.

Entry checks use the validated probability and the bot's existing price, edge, timing and risk rules. The dashboard groups settled trades by the confidence used when the trade opened. Raw average, used average and win rate refer to the same trades. This entry calibration is separate from any chart-model training or timed forecast-accuracy panel. Older fills retain their original forecasts.
