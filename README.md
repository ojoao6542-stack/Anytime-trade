# Bitcoin Anytime for Kalshi

This version can automatically place real-money limit orders on the primary Kalshi account for the KXBTC15M strategy. It starts in **paper** mode. Your existing Anytime database, model and paper dashboard are compatible. Only new qualifying paper entries observed while live execution is enabled can trigger a real order.

## Update your existing Render service

1. Extract this ZIP. Upload the files at the root of the GitHub repository connected to your **Anytime** service. Include the new `live.py` and `requirements.txt` alongside `app.py`. Keep your private key out of the repository.
2. In that Render service's **Settings**, set **Build Command** to `python -m pip install -r requirements.txt` and **Start Command** to `python app.py`. Keep your existing `DASHBOARD_PASSWORD`.
3. In **Disks**, confirm that the existing persistent disk is attached. Keep `ANYTIME_DB_PATH` pointing at the existing Anytime database on that disk. The included Blueprint uses `/var/data/anytime.sqlite3` on a disk mounted at `/var/data`. Use one Anytime instance and one ledger for this account. A second deployment with a different database would track its own daily spending.
4. In **Environment → Secret Files**, add a secret file named `kalshi.key`. Paste the entire downloaded production PEM key, including its BEGIN and END lines, preserving line breaks. You can also use an existing secret file on this service by setting its actual path below.
5. Add these **Environment Variables** to the same service. Render's **Key** box is on the left. **Value** is on the right.

| Key | Value |
| --- | --- |
| `KALSHI_MODE` | `check` |
| `KALSHI_API_KEY_ID` | The ID from the same production Kalshi key pair |
| `KALSHI_PRIVATE_KEY_PATH` | `/etc/secrets/kalshi.key` |
| `DASHBOARD_PASSWORD` | Keep the existing dashboard password |

6. Save, deploy the new commit, and open your dashboard. **Production balance verified** with the expected balance confirms access to the primary account. In `check` mode, the strategy still paper trades, and private Kalshi calls only read balances or reconcile earlier orders.
7. When you want to activate automatic orders, set the following variables and deploy. The first new qualifying entry can submit immediately if the dashboard shows entries enabled. If entries are paused, the dashboard's **Resume real and paper entries** button enables them.

| Key | Value |
| --- | --- |
| `LIVE_MAX_ORDER_USD` | Your maximum contract purchase amount per order, in dollars |
| `LIVE_MAX_DAILY_SPEND_USD` | Your maximum total contract purchase amount per UTC day, in dollars |
| `KALSHI_MODE` | `live` |
| `LIVE_PRICE_FLEX_CENTS` | Optional. Defaults to 2. Accepts whole cents from 0 to 99. |

Enter amounts as positive numbers in dollars and cents without a dollar sign. You choose both limits. They apply to **contract cost before fees**. Kalshi's actual fees appear separately and add to your total cash outlay. The strategy's entry threshold uses the quoted price before fees. Daily spend counts purchases and pending reservations. Wins do not replenish it. The older `DAILY_LOSS_LIMIT` setting applies to the paper strategy and is separate from the live spending caps.

For Kalshi credentials, open your production account's **Account & security → API Keys**. The bot uses `read` for its portfolio calls and `write::trade` for orders. A balance check verifies read access to the balance. A key restricted to balance reads cannot trade. Store the private key only in the service's secret file. [Kalshi API keys](https://docs.kalshi.com/getting_started/api_keys) · [Render secret files](https://render.com/docs/configure-environment-variables) · [Render persistent disks](https://render.com/docs/disks)

## Real orders and fills

The live worker acts on the existing strategy's calibrated entry. The paper strategy must qualify at its existing size, then live sizing takes the smallest amount allowed by that signal, available Kalshi balance, and your live caps. The live order can be smaller than the paper strategy's $20 minimum. It buys whole contracts with an immediate-or-cancel order. The buy limit can be up to 2¢ above the current ask by default, provided the calibrated forecast still meets the required edge at that price. The first signal ask also sets a ceiling for the entire market. With a first NO ask of 33¢ and the default flexibility, 35¢ is the highest possible buy limit across all attempts. A 46% forecast lowers that limit to 34¢ to retain the 12-point edge. The order can fill at a lower available price. The bot sizes the order using the maximum price it could pay. The worker skips stale signals, insufficient budgets, and markets already showing a position or resting order on the primary account. Another bot trading the same account at the same instant can still affect its net position.

**Pause real and paper entries** stops new submissions. A request already sent can still fill. **Check** mode keeps reading confirmations for outstanding attempts. **Paper** mode makes no private API calls. The dashboard's recent Kalshi orders show full, partial, unfilled, rejected, skipped and unconfirmed attempts. Each row shows its attempt number, the observed signal ask, and the highest price the bot could pay in the Buy limit column. Actual contract cost and fees come from matched exchange fills. The paper performance charts and P/L are simulated.

Each attempted order has a client ID recorded before sending. If a response is lost, the worker searches Kalshi's order history and reads the fills. A confirmed zero-fill order can trigger another attempt on the same side, up to three attempts total per market. The worker checks fresh quotes, depth, forecast, available balance, and spending limits at least 10 seconds after the previous attempt started. It stops after any partial or full fill. Pending confirmations, rejections and skipped attempts block further submissions for that market. A restart preserves the attempt count and the original price ceiling. Orders recorded by older versions retain their status and are ineligible for retries. Each market still contributes at most one paper entry to the ledger and to calibration. An ambiguous attempt reserves its maximum principal for its original UTC submission day until confirmed. A missing exchange record remains marked **unconfirmed**. Its reference can be checked against Kalshi order history. Archive and reset applies to paper cash and learning. The live order journal and current day's spending persist.

For a fresh installation, the included Render Blueprint provisions a paid Starter service with a 1 GB persistent disk in paper mode. For an upgrade, change the existing service using the steps above to keep its disk and history.

## Entry rules

Anytime can enter once per market from open until just before close, including the final minute. Every whole-cent ask from 1¢ through 99¢ is eligible when quoted depth, spread (up to 10¢), chart direction, available risk budget and adjusted forecast qualify. The required forecast advantage is the smaller of 12 percentage points and half the distance between the ask and $1. A 50¢ ask requires 62%, a 90¢ ask requires 95%, and a 99¢ ask requires 99.5%. These margins are experimental. Paper results assume the displayed ask, zero fees and no slippage. The worker polls periodically and can miss short-lived quotes.

The default signal uses three hours of completed five-minute Coinbase BTC-USD candles and a fresh Coinbase spot price. Kalshi supplies the market, strike, quote, and final settlement. Coinbase spot is a proxy for the settlement index. If you have licensed CF Benchmarks access, the existing optional `CFB_USERNAME` and `CFB_API_KEY` settings select BRTI for spot. In paper mode the application uses only public Kalshi market data.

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
python -m pip install -r requirements.txt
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
