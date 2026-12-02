# Signal Bot

Two scanners that run on US market days and report to Telegram after every run:

1. **Scanner A, pre-market gappers** (08:30 to 14:00 ET, every 30 minutes): finds stocks
   gapping up on volume with a news catalyst. See "Pre-market Gap Scanner" below.
2. **Scanner B, Trend-join Long** (5 minutes after each Scanner A run, until 15:00 ET):
   takes the latest Scanner A list and triggers an entry signal when the setup is
   confirmed. See "Strategy scanner: Trend-join Long" below.

Both save a dated JSON file in `output/`; `scheduler.py` runs them and sends the combined
report to your Telegram bot (see "Telegram delivery").

# Pre-market Gap Scanner

Scans the US stock market every weekday morning before the 09:30 ET open and lists
stocks that are gapping up on volume, each with a one-sentence news catalyst.

Default criteria (change them in `.env`):

| Rule | Default |
| --- | --- |
| Gap vs previous close | more than +5 % |
| Share price | above $3 |
| Pre-market volume | more than 50,000 shares |

Every run prints a table (Ticker, Price, Gap %, Pre-market volume, Catalyst) and saves
`output/premarket_scan_YYYY-MM-DD.json`.

## Data sources

| Data | Source | Notes |
| --- | --- | --- |
| Ticker universe, pre-market price and % change | Yahoo Finance (screener + quote API via `yfinance`) | Every US-listed stock above the price floor with 3-month average volume above `UNIVERSE_MIN_AVG_VOLUME` (about 4,600 names). |
| Pre-market volume | Nasdaq.com extended-trading API | Yahoo's pre-market minute bars carry no volume, so the volume check uses Nasdaq's consolidated pre-market total. Only the stocks that already passed the gap and price checks are looked up. |
| News catalyst | Benzinga News API | Needs `BENZINGA_API_KEY` (https://www.benzinga.com/apis/). Without a key, or if the key is rejected, Yahoo Finance headlines are used and the report says so in `warnings`. |

## Setup (Windows)

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env
```

Edit `.env` and paste your Benzinga key into `BENZINGA_API_KEY=` (leave it empty to use
Yahoo headlines).

## Run once

```bash
.venv\Scripts\python scan.py
```

Options: `--no-news` skips catalyst lookups, `-v` prints debug logs, `--output-dir DIR`
changes where the JSON goes.

A scan takes roughly one to two minutes: about 20 screener pages from Yahoo, then one
Nasdaq request and one news request per candidate.

# Strategy scanner: Trend-join Long

`strategy_scan.py` reads today's `output/premarket_scan_<date>.json` and, after 10:00 ET,
checks every ticker in it against the setup:

| # | Rule | Check |
| --- | --- | --- |
| 1 | Price above yesterday's daily high | `price > yesterday_high` |
| 2 | Yesterday's close above the 200 SMA | `yesterday_close > sma200` (200-day SMA as of yesterday) |
| 3 | Price above today's pre-market high and at the high of day | `price > premarket_high` and `price >= high_of_day * (1 - HOD_TOLERANCE_PCT/100)` |

A ticker that passes all three during the regular session at or after
`STRATEGY_START_ET` triggers a **valid entry signal**. "At the high of day" means the stock
is breaking out right now: the price is within `HOD_TOLERANCE_PCT` (default 0.25 %) of
the day's high. Set it to 0 for a strict new high.

Run once (after 10:00 ET):

```bash
.venv\Scripts\python strategy_scan.py
```

`--ignore-time` evaluates outside the window (for testing), `--tickers QS,SAIQ` checks a
custom list, `--input FILE` reads another pre-market file.

## Where the strategy data comes from

| Data | Default source | Notes |
| --- | --- | --- |
| Yesterday's high and close, 200 SMA, pre-market high | **TradingView** screener API (`STRATEGY_DATA_SOURCE=tradingview`) | Same numbers as the TradingView screener and charts. Before the open TradingView's "current" daily bar is still yesterday's; the scanner handles that. |
| Live price and high of day | **Yahoo Finance** quote | Real-time. TradingView prices are delayed 15 minutes for anonymous requests, so they are not used for the live price unless `TRADINGVIEW_SESSIONID` (the `sessionid` cookie of a logged-in account with real-time US data) is set and TradingView reports streaming data. |
| Everything | Yahoo Finance (`STRATEGY_DATA_SOURCE=yahoo`) | Daily history for yesterday's bar and the 200 SMA, 1-minute bars for the pre-market high. Also the automatic fallback when TradingView fails. |

# TradingView integration

Three connections exist, each with different requirements:

| Connection | What it does | Needs |
| --- | --- | --- |
| Scanner B reference levels | Yesterday's high/close, 200 SMA, pre-market high for the stock setups come from TradingView's screener API | Nothing. Anonymous access. Prices are 15-minute delayed for US stocks, so the live stock price comes from Yahoo unless the cookie below is set. |
| Scanner C live data (`SPECIAL_DATA_SOURCE=tradingview`, default) | Real-time spot gold (`OANDA:XAUUSD`), currency pairs (`FX:EURUSD`, `FX_IDC:USDTHB`) and bitcoin (`BITSTAMP:BTCUSD`) with ATR, used by the watch mode alerts | Nothing. Forex, commodity and crypto quotes stream in real time without a login. |
| TradingView alerts -> Telegram (webhook) | Any alert you create on a TradingView chart (for example from `tradingview/trend_join_long.pine`) is forwarded to Telegram in Thai with price, stop and target | A **paid TradingView plan** (Essential or higher; webhook notifications are not on the free plan), the bot running, and a **public HTTPS URL** that reaches the bot (a tunnel, see below). |

Optional, stocks only: `TRADINGVIEW_SESSIONID`. If your TradingView account has real-time
US exchange data (a paid add-on), the bot can take the live stock price from TradingView
too. Log in at tradingview.com, press F12, open Application > Cookies >
https://www.tradingview.com, copy the value of `sessionid` into `.env`. It stops working
when you log out of that browser session. Never share it; it is a login.

## Webhook: TradingView alert -> Telegram

The scheduler runs a small web server on `TV_WEBHOOK_BIND:TV_WEBHOOK_PORT`
(127.0.0.1:8787). It only accepts calls that carry `TV_WEBHOOK_SECRET` (already generated
in your `.env`), either as `?key=SECRET` in the URL or as a `"secret"` field in the JSON.
Everything received is forwarded to Telegram and logged to
`output/tradingview_alerts_<date>.json`.

1. **Expose the port to the internet** (TradingView must reach it). With `cloudflared`
   installed (`winget install Cloudflare.cloudflared`) and `TUNNEL_ENABLED=true` the
   scheduler starts a Cloudflare quick tunnel itself, keeps it alive, writes the public
   address to `data/tunnel_url.txt` and **sends the complete webhook URL to Telegram**
   every time it changes (it changes on every restart; no account needed). The tunnel
   lives and dies with the scheduler: each `cloudflared` is tied to the scheduler
   process through a Windows job object, so stopping the task (even a hard kill) ends the
   tunnel too, and on start the scheduler kills any `cloudflared` an earlier run left
   behind (recognised by the bot's own config file or its port). Print the URL any time
   with:

   ```bash
   .venv\Scripts\python tunnel_url.py
   ```

   For a fixed URL create a free Cloudflare account and a named tunnel
   (`cloudflared tunnel login`, `cloudflared tunnel create signalbot`, route a hostname),
   or use ngrok (free account, one static domain); then set `TUNNEL_ENABLED=false` and run
   that tunnel yourself.

2. **Create the alert in TradingView.** Open a chart (1 or 5 minutes), add the
   `Trend-join Long` indicator from `tradingview/trend_join_long.pine`, click the alarm
   icon > Create alert. Condition: `Trend-join Long` > `Trend-join Long signal`. In the
   Notifications tab tick **Webhook URL** and paste

   ```
   https://<your-tunnel-host>/tv?key=<TV_WEBHOOK_SECRET from .env>
   ```

   The message box is pre-filled by the indicator with JSON (signal, ticker, exchange,
   price, stop, target, interval); leave it, or replace `CHANGE_ME` with the secret if you
   prefer not to put it in the URL. Set the expiration (alerts on most plans expire after a
   while; "open-ended" needs Premium). Create one alert per symbol you want watched.

3. **Test** without TradingView:

   ```bash
   .venv\Scripts\python tv_webhook_server.py --test
   ```

   posts a sample alert to the running bot; a Telegram message should arrive.

Any TradingView alert works, not only this indicator: a plain-text message is forwarded as
is, and a JSON message with `signal`, `ticker`, `exchange`, `price`, `stop`, `target`,
`interval` fields is formatted into the Thai layout.

# MetaTrader 5 (phase 1: your broker's prices, read-only)

With `SPECIAL_DATA_SOURCE=mt5` Scanner C takes live prices, today's and yesterday's
levels, the 200-day SMA and the ATR from the **MetaTrader 5 terminal running on this PC**
(logged in to your broker, demo or live), through the official `MetaTrader5` Python
package. Symbols are the broker's own names (`XAUUSD`, `EURUSD`, `BTCUSD`, sometimes with
a suffix such as `XAUUSD.m`). Nothing in this phase places orders.

Requirements: the MT5 desktop terminal installed and open on this Windows machine. Leave
`MT5_LOGIN` / `MT5_PASSWORD` / `MT5_SERVER` empty to attach to the account already logged
in; set `MT5_PATH` to `terminal64.exe` only if auto-detection fails. Check the connection
and find your broker's symbol names with:

```bash
.venv\Scripts\python mt5_probe.py
```

If MT5 is unreachable, or a symbol does not exist at the broker, the scanner falls back to
TradingView, then Yahoo, mapping the broker symbol to the equivalent
(`XAUUSD` -> `OANDA:XAUUSD` -> `GC=F`, `BTCUSD` -> `BITSTAMP:BTCUSD` -> `BTC-USD`).
The MetaQuotes-Demo server, for example, has spot gold and forex but no crypto CFDs, so
bitcoin keeps coming from TradingView there.

## Account report and position alerts (read-only)

With `PORTFOLIO_ENABLED=true` the owner's copy of every scheduled report ends with an
**[MT5 account]** section: balance, equity, floating P/L, each open position with its
S/L, T/P and profit (and whether it matches a bot signal), and the trades closed today.
Groups do not receive it unless `PORTFOLIO_TO_GROUP=true`. Every 5 minutes the bot also
compares the open positions with the previous check and sends, to the owner chat only,
a "📗" note when a position appears (warning if it has no stop-loss) and a "📕" note
when one disappears, with the close price, the reason (stop loss, take profit, manual)
and the realised profit. The bot never places, modifies or closes orders.

## Confirm-to-trade button and the EA bridge

The bot itself never sends orders. Instead, with `EA_BRIDGE_ENABLED=true`, the owner's
copy of every new Scanner C signal (for symbols quoted through MT5) carries two buttons:
**✅ ยืนยันเข้าเทรด (ภายใน 30 นาที)** and **❌ ข้าม**. Pressing confirm appends an order request
to `<MT5 Common data>\Files\signalbot\orders.csv` (`id, created_utc, symbol, side, lots,
sl, tp, entry_ref, comment`): BUY or SELL as the signal says, lot size computed so that the
distance to the stop risks `EA_RISK_PCT` of the balance (the broker's own loss calculation),
S/L = the signal's stop, T/P = `EA_TP_R` x the risk beyond the entry. A signal whose trailing
stop has already crossed its entry is refused: a size worked out from that distance would be
far too large. A button works only for its own signal (the button of an older alert is refused)
and only `CONFIRM_MAX_AGE_MIN` (30) minutes after it: later the price may be far from the planned
entry, and a lot sized from that entry would risk more than `EA_RISK_PCT`. A button also stops once
the price an order would get (the ask for a buy, the bid for a sell) is more than
`CONFIRM_MAX_DRIFT_R` (0.5) of the signal's first risk from its entry, either way. The dashboard's
confirm button keeps both limits.
The reply shows the request and whether the EA is alive (`heartbeat.txt`). Only the owner's Telegram user can press the buttons; the bot
persists the update offset so a restart never replays old presses.

Telegram commands (owner only): `/status` (account section), `/report` (today's full
report with the account section), `/orders` (pending requests, latest EA results, EA
heartbeat), `/test [SYMBOL]` (a minimum-lot dry-run request to check the pipeline),
`/card [M5|M15|H1|H4]` (the analysis card of the first watched symbol, M15 when no timeframe
is given; see "Analysis card" below), `/paper` (the paper runs of the rule files; see "Paper
mode for rule files"), `/help`, `/menu`. The owner's private chat also gets a persistent menu
keyboard under the message box (📊 พอร์ต MT5, 🔔 รายงานล่าสุด, 📋 รายการ EA, 🧪 ทดสอบ EA,
🧭 วิเคราะห์ทอง, 🧾 เทรดกระดาษ, ❓ ช่วยเหลือ) that sends the same commands with one tap; `/menu`
brings it back (send it once after an update that adds a button).

`mt5_ea/SignalBotBridge.mq5` is the Expert Advisor skeleton that completes the loop:
every `InpPollSeconds` it reads `orders.csv`, skips ids listed in `processed.txt`, checks
age, symbol, position limits (`InpMaxPositions` in all, `InpMaxPerSymbol` in one symbol, 1 by
default), lot step/min/max (and `InpMaxLots`), minimum stop distance
and AutoTrading, then writes `results.csv` (`id, processed_utc, status, ticket, price,
lots, message`) which the bot reports to Telegram within seconds. **The order-sending
line is deliberately left out**: look for `>>> ADD ORDER CODE HERE <<<` in
`HandleRequest()` and add it yourself (CTrade::Buy in the MQL5 reference). Until then,
and while `InpDryRun = true`, the EA only validates and reports `DRYRUN`.

A SELL request (written when `TREND_SIDES` is `short` or `both`, see "Both sides" below) is
validated the same way, upside down: the stop at least the broker's minimum distance above the
ask, the target below it. A request whose stop is on the wrong side of its entry is rejected,
BUY or SELL. The SELL order line is left out as well: look for
`>>> ADD SELL ORDER CODE HERE <<<` (CTrade::Sell in the MQL5 reference). Until you add it the
EA answers a sell request `DRYRUN` in dry-run mode and `REJECTED` otherwise, and the request can
never run on to the BUY line.

Install the EA: MetaEditor (IDE button in MT5) > File > Open the .mq5 > Compile (F7) >
drag it from Navigator > Expert Advisors onto any chart > tick "Allow Algo Trading" > press
the AutoTrading toolbar button. Keep `InpDryRun = true` until a `/test` request comes back
as `DRYRUN` in Telegram and you have reviewed the plan it prints.

## Live dashboard ("Gold Terminal") and trade journal

The scheduler also starts a local web page at **http://127.0.0.1:8790**, fed by the MT5
terminal about once a second, in the Gold Terminal Pro design (dark gold, five pages in a
sidebar). It reads the account and never sends anything to the broker. It only listens on this
PC (it shows account figures) and is not behind the tunnel.

- **Dashboard:** live price with a bull or bear banner that follows the 200-day trend, a
  scrolling ticker, world market sessions, KPI cards (total, today, week, month, win rate,
  profit factor, max drawdown), a candle chart from the broker's own bars with every entry and
  exit marked, the bot's signals, yesterday's high/low and the 200-day average, the analysis
  card (below), the balance curve, monthly results, open positions, recent trades and the
  execution status.
- **Accounts:** every MT5 login the dashboard has synced, each with its own journal in
  `data/journal_<login>.json`.
- **Bot (EA):** the strategies the bot runs with their settings and results, the live path
  from price to MT5 (feed, strategy, filters, Telegram confirm, EA heartbeat, Algo Trading),
  every signal with its reasons and outcome, and what the EA did with each request.
- **Journal:** every closed position with P/L per trade, win/loss split and CSV export, plus the
  entry and exit analysis: each trade is checked against the Trend-join rules as they stood at
  that moment, then against what price did during and after it (MFE, MAE, how much was kept).
  The results add up to what costs money, risky habits and what works. EA system tests are left
  out of the analysis. Below about 30 trades the statistics are only a hint.
- **Risk:** money at risk if every open position hits its S/L, margin in use, drawdown from the
  peak, the bot's safety rules, and the **stop button**.

The stop button (top right, and on the Risk page) stops the bot from writing any new order
request for the EA: Telegram's confirm button and `/test` are refused until you press it again.
Open positions are not closed, and trades you place by hand in MT5 are not affected. The state
is kept in `data/trading_halt.json`, so it survives a restart.

**Why there is (no) signal.** Every Scanner C check stores its verdict per symbol in
`data/signal_decisions_latest.json` (the reason, since when, and today's count per reason) and adds
a line to `data/signal_decisions.jsonl` whenever the reason changes: market closed, below the
200-day average, no breakout yet, off the day's high, held by the time/news filter, signal issued,
or already following one. The Bot page shows both. New signals also carry `strategy_version`,
the rule set and settings they were issued under.

**Risk gate.** `premarket_scanner/risk_gate.py` can only block requests, never create one. While
MT5 is open it measures the account every 3 seconds: when the loss of the day (closed plus
floating) reaches `RISK_DAILY_LOSS_PCT` (2%) or equity falls `RISK_MAX_DRAWDOWN_PCT` (8%) from
its highest value, it switches the stop on by itself and tells you on Telegram. The daily stop
fires once per Bangkok day: if you switch trading back on, it stays on until tomorrow. After a
drawdown stop, measuring restarts from the equity at the moment you switch back on. Before every
confirmed request it also refuses when MT5 is not connected to the broker, Algo Trading is off,
the EA's heartbeat is older than 60 s, the spread is wider than `RISK_MAX_SPREAD_PCT` of the stop
distance, or free margin is short. The switch is mirrored to `<MT5 Common>\Files\signalbot\halt.txt`
and the EA rejects every request while it reads `1`, so the stop also holds for anything else that
writes to `orders.csv`. After editing the EA, copy it to MT5's `MQL5\Experts` folder and compile.

Three more checks look at the request itself. They need no switch: each passes again by itself.

* **The day's budget** (`RISK_BUDGET_CHECK`). The daily stop above acts once the loss is there. This
  check acts before: it adds what is already lost today, what the open positions would still lose
  at their stops (a stop that locks in a profit still gives back the part above it; a request the
  EA has not answered yet counts as a position) and what this request loses at its own stop. If
  that sum is over `RISK_DAILY_LOSS_PCT`, the request is refused and the reply shows the four
  numbers. A position without a stop has no such number: its floating loss counts, the rest does
  not, and the reply says how many there are.
* **Open positions** (`RISK_MAX_OPEN`, 3). Refused while that many are open, yours included. The EA
  has the same limit (`InpMaxPositions`); the bot now says so before writing the request instead
  of the EA rejecting it afterwards.
* **A run of losses** (`RISK_LOSS_STREAK`, 3, and `RISK_COOLDOWN_MIN`, 60). After three losing trades
  in a row (EA system tests left out) new requests wait until an hour after the last of them
  closed. Telegram tells you once when the pause starts. The signal is still followed meanwhile.

All three count the whole account, because the money at risk is the same whoever opened the trade,
but they only hold back the bot's requests: a position you open by hand in MT5 is not blocked, and
nothing is ever closed. The Risk page shows the three readings next to the daily and drawdown
meters. `check_risk_gate.py` runs the gate on made-up accounts (a stand-in for MT5, a temporary
data folder, no Telegram) and compares every refusal with numbers worked out by hand.

**Analysis card.** `premarket_scanner/market_card.py` reads the finished bars of one timeframe (M5,
M15, H1 or H4) and says what they show: the trend (EMA 20 / 50 / 200 with ADX), volatility (ATR
against its own median), how many of five indicators point up or down (a side counts as clear from
3 of 5; a difference too small to matter counts for neither side), and two scenarios: "if a
bar closes above X, the next level is Y, and it is off below Z", and the mirror image downwards.
The levels are the 20-bar high and low, EMA 50 and 200, the two latest days' highs and lows and
round numbers; one nearer than a quarter of an ATR is passed over and two at the same place count
once. The card is on the dashboard's first page under the chart, with its own timeframe buttons,
and in Telegram as `/card`. The layout follows the card Vembit's chat assistant shows. Three things
were added because of what that card did on a weekend (flat bars from a closed market read as a
strong uptrend):

* it says how old its last price is, and with a quote older than `STALE_QUOTE_MIN` it says the
  market is closed before anything else;
* it never reads the bar still forming, and it reads nothing when half of the last 30 bars have
  no range at all (a feed that is not moving);
* it shows what the bot's own tested rule (Trend-join) says of the same symbol, whether the time
  and news filter is holding signals back, and the next high-impact US release.

It is a reading aid. It is not a signal, it predicts nothing and nothing in it can write an order
request: buying the break of a recent high is the kind of rule the rule lab found no edge in on
gold. `check_market_card.py` compares its indicators with the rule lab's, its readings with
made-up markets worked out by hand, and the dashboard's and Telegram's steps on a stand-in for MT5.

**From a phone or another PC.** Port 8790 never leaves this PC. With `DASHBOARD_REMOTE_ENABLED=true`
the dashboard also listens on port 8792, where every page and every API call needs a signed-in
session, and the scheduler opens a second Cloudflare quick tunnel to that port only. Set the
password with `python dashboard_password.py` (at least 10 characters; only a salted hash is kept
in `data/dashboard_auth.json`), restart the bot, and the link arrives in the owner chat. It changes
at every restart. Sessions last 12 hours and end when the bot restarts; five wrong passwords lock
the login for 15 minutes and you are told on Telegram. "ลืมรหัสผ่าน?" on the sign-in page sends an
8-digit code to the owner chat (good for 10 minutes, one use, five tries, one code every two
minutes); with it you set a new password in the browser, without a restart. Without a password the port and the tunnel
stay off. Anyone with the link and the password sees the account and can use the stop button, so
keep both to yourself.

Click a trade for its reasons and to write your own note. A new position's S/L is recorded from
the moment the dashboard sees it: MT5's history only keeps the S/L set in the opening order.
The previous plain layout is still at http://127.0.0.1:8790/classic. Animations stop when
Windows is set to reduce motion. The artwork in `premarket_scanner/static/` (bear, bot,
shield, strategy emblems) was generated for this page; the bull and gold bars come with the
design.

It follows whichever account is logged in to MT5. It never starts MT5 when `MT5_AUTOSTART=false`;
while MT5 is closed the journal stays readable and the live parts wait. Run it alone with
`python dashboard_server.py`; its log is `logs/dashboard.log`.

## Backtest of the Trend-join Long rules

`backtest_trend_join.py` replays the rules on hourly history: yesterday's close above the
200-day SMA, a bar closing above yesterday's high while at the high of the day, entry at
that close, stop 1 x ATR(14) below, target 2 x the risk, exit at stop/target or after 5
trading days, one trade per symbol per day, a flat 0.03 % round-trip cost.

```bash
.venv\Scripts\python backtest_trend_join.py                 # Yahoo hourly data, ~2 years
.venv\Scripts\python backtest_trend_join.py --source mt5    # your broker's data via MT5
.venv\Scripts\python backtest_trend_join.py --hold 3 --stop-atr 1.5 --target-r 2 --send
```

It prints a per-symbol table (trades, win rate, average R, total R, profit factor, max
drawdown in R, exit reasons), writes `output/backtest_trend_join_<source>_<date>.json`
and, with `--send`, posts a plain-Thai summary to Telegram. "R" is the initial risk per
trade (entry minus stop). Real spreads and slippage are not modelled beyond the flat cost.

### Version 2 rules and the comparison

`backtest_compare.py` runs the same history through five variants and reports them side
by side (`output/backtest_compare_<source>_<date>.json`, Thai summary with `--send`):

| Variant | What changes |
| --- | --- |
| v1 | the live rules above |
| v2-regime | only trade when the daily ADX(14) is at least 20, yesterday's ATR is no more than 2x its 100-day median, and the 200-day SMA rose over the last 20 days |
| v2-trail | no fixed target: a Chandelier trailing stop 3 x ATR below the highest high since entry (never lowered), half the position taken at +1R, hold up to 10 days |
| v2-time | entries only 07:00-20:00 UTC (London/New York), none on Friday from 15:00 UTC, none in the US payrolls window (first Friday, 12:00-14:00 UTC) or around FOMC decisions (17:30-20:00 UTC on meeting days) |
| v2-all | all of the above |

Each variant also reports why candidate days were skipped (ADX too low, volatility
extreme, outside the session, news blackout, ...). The news filter is an approximation
built from recurring events only; live mode can be extended with an economic calendar.

## Running it on TradingView charts

`tradingview/trend_join_long.pine` is a Pine Script v6 indicator with the same three rules.
Open a 1- or 5-minute chart with **extended trading hours enabled** (so pre-market bars
exist), paste the script into the Pine Editor, add it to the chart, and create an alert on
"Trend-join Long signal". It plots yesterday's high (orange) and the pre-market high (blue)
and marks signal bars with a green triangle. The script has not been compiled here; if
TradingView reports an error, the fix is usually a one-line change.

## Strategy output

`output/trend_join_<date>.json` is updated on every run of the day and keeps the signals
already triggered:

```json
{
  "strategy": "Trend-join Long",
  "date": "2026-10-22",
  "generated_at": "2026-10-22T10:05:01-04:00",
  "data_source": { "levels": "tradingview", "price": "yahoo" },
  "new_signals": ["ABCD"],
  "signals": [
    {
      "ticker": "ABCD", "first_triggered_at": "2026-10-22T10:05:01-04:00", "last_valid_at": "...",
      "entry_price": 7.95, "yesterday_high": 7.10, "yesterday_close": 6.90, "sma200": 5.42,
      "premarket_high": 7.80, "high_of_day": 7.96, "tv_symbol": "NASDAQ:ABCD",
      "gap_pct": 25.76, "premarket_volume": 1834210, "catalyst": "..."
    }
  ],
  "scanned": [ { "ticker": "...", "valid": false, "checks": { "...": true }, "reasons": ["..."], "snapshot": { "...": 0 } } ],
  "report_text": "Trend-join Long - Thu 2026-10-22 10:05 ET\n1 entry signal(s) today (1 new): ..."
}
```

`report_text` is a plain-text summary ready to send anywhere (Telegram, email); `scanned`
holds every ticker's values and which checks failed, so a miss is explainable.

# Telegram delivery

After every scheduled run the scheduler sends one report. The owner chat gets every
section (`REPORT_SECTIONS`, default `A,B,C`): Scanner A (pre-market gappers), Scanner B
(Trend-join Long hits) and Scanner C (the special watchlist: currency pairs, gold,
bitcoin), plus the MT5 account section when that is enabled. Groups and channels in
`TELEGRAM_EXTRA_CHAT_IDS` get **no periodic report** by default, only the entry alerts
(`GROUP_ALERTS=new`): a new Scanner B stock signal, a new Scanner C signal with its
entry, stop and T/P, and TradingView webhook alerts. Add `exit` (T/P reached, stop hit,
expiry), `trail`, `weakened` or `held` to `GROUP_ALERTS` to pass those follow-ups on too,
and set `GROUP_REPORT_SECTIONS` (for example `C` or `A,B,C`) to send groups a report.
A new stock signal looks like this (stock signals carry an entry only; the stop/T/P plan
belongs to Scanner C):

```
🔔 สัญญาณใหม่ 🟢 BUY: SPOT (Spotify Technology) หุ้นสหรัฐ 22:05 น. ไทย (11:05 ET)
➡️ เข้า $571.20
เหตุผล: ทะลุจุดสูงสุดเมื่อวาน $560.10 และจุดสูงสุดก่อนตลาดเปิด $565.00 ที่จุดสูงสุดของวัน แนวโน้มระยะยาวขาขึ้น
ข้อมูลอัตโนมัติเพื่อประกอบการตัดสินใจ ไม่ใช่คำแนะนำการลงทุน
```
The default language is **plain Thai** written for readers without a trading background
(`REPORT_LANGUAGE=th`). Sections A and B list signals only, one line per ticker; the news
headline under each ticker is off by default and comes back with `REPORT_NEWS=true`
(translated to Thai when `TRANSLATE_NEWS=true`, free public service, falls back to the
English headline). Example of the owner's copy:

```
[Scanner A: หุ้นที่พุ่งขึ้นก่อนตลาดเปิด]
22 ต.ค. 2026 19:30 น. ไทย (08:30 ET) | ตรวจ 4,569 ตัว เข้าเกณฑ์ 2 ตัว
(เกณฑ์: ขึ้น >5% จากปิดเมื่อวาน ราคา >$3 ซื้อขายก่อนเปิด >50,000 หุ้น)
1. SAIQ (WISeSat.Space) $6.21 ขึ้น 11.69% ซื้อขาย 293,070 หุ้น
2. QS (QuantumScape) $4.29 ขึ้น 7.79% ซื้อขาย 159,961 หุ้น

[Scanner B: หุ้นที่เข้าเงื่อนไขซื้อ Trend-join Long]
21:05 น. ไทย (10:05 ET) | ตรวจ 2 ตัวจากรายการ A
ผ่านเงื่อนไข 1 ตัว (ใหม่ 1):
1. QS (QuantumScape) 🟢 BUY ➡️ เข้า $4.52 ใหม่! (21:05 น. ไทย)
ยังไม่ผ่าน: SAIQ

[Scanner C: สินทรัพย์ที่สนใจเป็นพิเศษ]
ราคาล่าสุด 21:05 น. ไทย (เฝ้าสัญญาณทุก 5 นาที)
1. ทองคำ (OANDA:XAUUSD) $4,100 ลง 1.21% | แนวโน้ม: ขาลง | สัญญาณ: ยังไม่ผ่าน (ต่ำกว่าจุดสูงสุดเมื่อวาน $4,161)
2. ดอลลาร์/บาท (FX_IDC:USDTHB) 33.74 THB ขึ้น 0.40% | แนวโน้ม: ขาขึ้น | สัญญาณ: 🟢 BUY ถืออยู่ | ➡️ เข้า 33.71 THB | 🔻 ตัดขาดทุน 33.53 THB | 🔺 T/P 33.89 THB | ตั้งแต่ 22/10 17:08

ข้อมูลอัตโนมัติเพื่อประกอบการตัดสินใจ ไม่ใช่คำแนะนำการลงทุน
```

Every trade plan in the bot (Scanner B and C, the Scanner C alerts, the MT5 account
report and position alerts, EA order requests) uses the same marks, defined in
`premarket_scanner/trade_fmt.py`: 🟢 BUY / 🔴 SELL for the side, ➡️ the entry, ⬅️ an
exit that has happened, 🔻 the stop level and 🔺 the take-profit level (the two level
arrows flip for a SELL, whose stop sits above the entry).

Scanner C lists each symbol in `SPECIAL_WATCHLIST` (Yahoo symbols: `EURUSD=X` style
pairs, `GC=F` gold, `BTC-USD`) with the latest price, change versus the previous
daily close, the long-term trend (previous close versus the 200-day average) and whether
the Trend-join rules that apply to 24-hour markets hold (above yesterday's high and at the
day's high; there is no pre-market for these). It is fetched live when each message is
built. Set `SPECIAL_ENABLED=false` to drop the section.

Gold: Yahoo has no XAUUSD spot feed. `GC=F` is the global reference price (within a few
dollars of spot, same trading hours as spot brokers, quotes delayed about 10 minutes).
`PAXG-USD` is a token that tracks spot gold in real time around the clock, including
weekends; swap it in if that suits your broker better.

## Scanner C watch mode: entry alerts with a trade plan

`scheduler.py` also checks the Scanner C symbols every `SPECIAL_WATCH_INTERVAL_MIN`
(5) minutes, all day, every day (symbols whose quote is older than `STALE_QUOTE_MIN` are
skipped, which is how closed FX/gold sessions are ignored while bitcoin keeps running).
The moment a symbol newly passes the Trend-join rules it sends an alert like:

```
🔔 สัญญาณใหม่ 🟢 BUY: ทองคำ (OANDA:XAUUSD) 23:05 น. ไทย
➡️ เข้า $4,120 | 🔻 ตัดขาดทุน $4,080 (-0.97%) | 🔺 T/P $4,160 (+1R ปิดครึ่ง)
ที่เหลือเลื่อนตัดขาดทุนตามราคา (ห่าง 3 ATR ≈ $120) ถือไม่เกิน 10 วันทำการ (ถึง 05/11)
เหตุผล: ทะลุจุดสูงสุดเมื่อวาน $4,100 ที่จุดสูงสุดของวัน แนวโน้มระยะยาวขาขึ้น
ข้อมูลอัตโนมัติเพื่อประกอบการตัดสินใจ ไม่ใช่คำแนะนำการลงทุน
```

The follow-up alerts for that signal are one line each:

```
✅ ⬅️ ออกครึ่งที่ T/P: ทองคำ (OANDA:XAUUSD) $4,160 (+1R) ปิดครึ่งไม้ | 🔻 ตัดขาดทุนตอนนี้ $4,080 (เลื่อนตามราคา)
🔼 ทองคำ (OANDA:XAUUSD) 🔻 ตัดขาดทุนเลื่อนขึ้นเป็น $4,140 (สูงสุด $4,260) ล็อกกำไร +0.50R
⚠️ ทองคำ (OANDA:XAUUSD) $4,095 หลุดใต้จุดสูงสุดเมื่อวาน $4,100 สัญญาณ 22/10 23:05 น. ไทย อ่อนลง | 🔻 ตัดขาดทุนยัง $4,080
⛔ ⬅️ ออกที่ตัดขาดทุน: ทองคำ (OANDA:XAUUSD) $4,080 ถึงจุดตัดขาดทุน $4,080 ปิดไม้ที่เหลือ | ผลรวม -1.00R (สัญญาณ 22/10 23:05 น. ไทย)
⏱ ⬅️ ออกครบกำหนด: ทองคำ (OANDA:XAUUSD) ครบ 10 วันทำการ ปิดไม้ที่เหลือที่ $4,150 | ผลรวม +0.88R
```

The plan follows the exit that won the backtest comparison (v2-trail): initial stop =
entry minus `STOP_ATR_MULT` x the 14-day ATR; half the position is taken at
`PARTIAL_R` R ("✅" alert); the rest trails a stop `TRAIL_ATR_MULT` x ATR below the
highest price since entry, which only ever rises ("🔼" alert each time it climbs by
`TRAIL_NOTIFY_ATR` x ATR); the signal closes when the price reaches the current stop
("⛔", with the combined result in R), after `MAX_HOLD_DAYS` trading days ("⏱"), and an
early "⚠️" warns once if the price falls back below yesterday's high before the partial.
Signals are followed across days; one new signal per symbol per US trading day and none
while `MAX_OPEN_SIGNALS` of that symbol (1 by default) are still open. State:
`data/special_watch_state.json`; records touched today: `output/special_signals_<date>.json`.
GBP/USD is no longer in the default list because it lost money under every rule variant tested.

### Several signals at once (`MAX_OPEN_SIGNALS`)

With `MAX_OPEN_SIGNALS=3` a new signal may start while up to two earlier ones of the same symbol
are still followed; there is still at most one new signal a day. On 10 years of gold this doubled
the trades (43 a year instead of 20) at the same average, +0.29R, and the 215 trades it added were
positive before 2022 (+0.21R) and after (+0.34R); the deepest run of losses grew from -15R to -28R,
because several open trades lose together (`backtest_frequency.py`, "Research scripts" below).

* Every open signal is followed at every check, oldest first, each exactly as it would be alone
  (its own trail, half off, stop and time limit; every alert carries its number). A signal open at
  the start of a check counts against the cap until the next check, as in the backtest.
* At the cap the reason reads "กำลังติดตามสัญญาณ 3 ไม้ (#4, #5, #6) ครบเพดาน 3 ไม้".
* The newest record sits under the symbol in the state file, older ones still followed under
  `XAUUSD#<no>`; a closed older one stays for the rest of the day it closed, then leaves (its result
  is in `signal_results.jsonl`). The confirm buttons, the dashboard's signal panel and the account
  note ("matches / against the bot signal") use the newest open signal; the report adds
  "ยังถืออีก N ไม้".
* The risk gate is unchanged: at most `RISK_MAX_OPEN` positions and requests, and the day's budget
  (loss today + the open stops + this stop <= `RISK_DAILY_LOSS_PCT`). At 1% a trade (`EA_RISK_PCT`)
  and a 2% budget, a third trade passes only once the stops of the first two have moved toward
  their entries.
* The EA allows one position per symbol unless its input `InpMaxPerSymbol` is raised (since 1.11;
  it does not matter while `InpDryRun = true`, which opens nothing).
* `check_open_signals.py` checks it: one at a time against the committed code on random markets,
  four signals followed by hand, every signal of random trending markets followed again on its own,
  and the readers above.

### Level notes to the owner (`LEVEL_NOTICE`)

A cross of yesterday's high or low is only one of the rules, so the price can break yesterday's
low with no signal: on 2026-12-01 gold made the day's low at 09:00 Bangkok, came back up, and
broke yesterday's low again in the evening 0.5% above that low. With `LEVEL_NOTICE=true` (the
default) the owner gets a note when the price crosses either level, saying why it is not a
signal and what is still missing:

```
👀 XAUUSD หลุด Low เมื่อวาน 3,608.48 · ตอนนี้ 3,605.61
ยังไม่ใช่สัญญาณขาย: ราคาเด้งขึ้นมาจาก Low ของวัน 3,587.26 เกิน 0.25%
ต้องลงถึง 3,596.23 หรือต่ำกว่าจึงจะเป็นสัญญาณ
แจ้งเฉพาะคุณ ไม่ส่งเข้ากลุ่ม
```

* The owner's chat only, never the groups, whatever `GROUP_ALERTS` and `GROUP_SELL_ALERTS` say.
  It starts with 👀, not the 🔔 of a signal.
* Both levels on any day: a break of yesterday's high on a sell-side day gets a note that says the
  bot reads the sell side today. The reason comes in this order: the side, what the watch said (a
  signal being followed, today's signal already out, the time/news filter), then the first rule
  that fails. Under "not at the day's low/high" come the price a signal needs and the filter, if it
  would hold one now.
* Once per cross: after a note a level is armed again only when the price has been back on the
  other side by `LEVEL_NOTICE_REARM_ATR` (0.25) x the daily ATR, so a price hovering on the level is
  told once. A new trading day (17:00 New York, 05:00 Bangkok in winter) or a level more than 0.1
  ATR from the one told starts afresh. Notes come whenever the quote is fresh, not only in the
  signal hours.
* No note when the same check has just sent the signal itself or the day's first ⏸.
* State: `data/level_notices.json` (`premarket_scanner/level_notice.py`). `check_level_notice.py`
  replays that evening, checks each text and the silent cases, the trading day, and thousands of
  random checks against a model of the rules above.

### Both sides (`TREND_SIDES`)

The rules above only buy. `TREND_SIDES=short` or `both` switches on the same rules upside down:

| | Buy (`long`) | Sell (`short`) |
| --- | --- | --- |
| Trend | yesterday's close above the 200-day average | yesterday's close below it |
| Strength | daily ADX at or above `ADX_MIN` | the same |
| Entry | price above yesterday's high, at the high of the day | price below yesterday's low, at the low of the day |
| Stop | `STOP_ATR_MULT` x ATR below the entry | the same distance above it |
| Half off | `PARTIAL_R` R above the entry | the same distance below it |
| Trail | `TRAIL_ATR_MULT` x ATR below the highest price, only raised | the same above the lowest price, only lowered |
| Weakened | price back below yesterday's high before the partial | price back above yesterday's low |

With `both` the 200-day average picks the one side that may signal each day. A signal is followed
on its own side when the trend turns, and there is still one new signal per symbol per day and
none while `MAX_OPEN_SIGNALS` are followed. The time and news filter applies to both sides. Everything downstream
takes the side from the signal: the alerts (🔴 SELL, the stop above the entry), the confirm
button and the request for the EA, the risk gate (a sell is priced at the bid and its margin is
asked for as a sell), the dashboard (conditions, a Sell Stop as the pending-order plan, the
"why no signal" log), the journal and the chart indicator. `/test` stays a minimum-lot BUY.
Sell-side alerts go to the owner only: the groups in `TELEGRAM_EXTRA_CHAT_IDS` keep getting the buy
side, and their daily status note keeps speaking of the buy side, until `GROUP_SELL_ALERTS=true`.

To send the groups entry signals and nothing else (no exits, no stop moves, no account or EA
messages, no daily note): `GROUP_ALERTS=new`, `GROUP_SELL_ALERTS=true` when the sell side is on,
`GROUP_STATUS_ENABLED=false`, `PORTFOLIO_TO_GROUP=false`, `EA_RESULTS_TO_GROUP=false`,
`DAYTRADE_TO_GROUP=false`, and `GROUP_REPORT_SECTIONS` left empty.

The default is `long`, and the reason is the evidence. `backtest_gold_short.py` ran 120 sell rule
sets on ten years of hourly gold, ranked them on the entries before 2022 and tested them on the
rest: 3 were positive in the first part, 1 in both parts, none by +0.10R in both. The mirror that
`TREND_SIDES` switches on (200-day average, ADX >= 20, break of yesterday's low, 2 ATR trail)
made 51 trades in ten years, 51% winners, -0.08R a trade: 29 trades at -0.20R before 2022 and 22
at +0.08R since (by year: 2018 +1.7R, 2020 -1.0R, 2021 -6.5R, 2022 +1.4R, 2023 -1.0R, 2026
+1.4R). After 2022, 85% of all the sell rule sets were positive against 17% before: on this side
too the period decides more than the rule. So a sell signal is a rule that can be followed and
measured on a demo account, not one the backtest speaks for.

`check_trend_sides.py` checks the two sides: with `TREND_SIDES=long` the code must do exactly
what it did before there were two sides (the last buy-only commit is run next to the new code on
about ten thousand random checks: the same alerts, records and reasons); the sell side must be
the buy side upside down (every random market is run as it is and reflected, with all prices in
sixty-fourths so that the reflection is exact, and many prices put exactly on a level); one sell
is followed to its exit by hand; and the confirm button and the risk gate run on a stand-in
terminal. After editing an EA file, copy it to MT5's `MQL5\Experts` (the indicator to
`MQL5\Indicators`) and compile it there.

Time and news filter (gold only by default, `TIME_FILTER_SYMBOLS`): a new gold signal is
only accepted between `SESSION_UTC_START` and `SESSION_UTC_END` (07:00-20:00 UTC, the
London/New York sessions), never on Friday from `FRIDAY_CUTOFF_UTC` (15:00 UTC), and never
within `NEWS_BLACKOUT_MIN` (30) minutes of a high-impact US release. Releases come from
ForexFactory's weekly calendar (`NEWS_CALENDAR_ENABLED`) plus the fixed payrolls/FOMC rule
used in the backtest. A setup that qualifies while held back produces one "⏸" note per
day and is picked up as soon as the window reopens if it still qualifies. The backtest
showed this layer helping gold (+0.43R to +0.55R per trade) and hurting the currency
pairs, which is why it is not applied to them.

`SESSION_UTC_START=0` and `SESSION_UTC_END=24` accept a new signal at any hour (the Friday cutoff
and the news blackouts stay). With today's rules (both sides, ADX >= 20, the 2 ATR trail) the
window decides little on 10 years of gold: one signal at a time, 191 trades instead of 182 and
+0.27R a trade instead of +0.29R; up to 3 open, 430 instead of 397 at +0.29R both ways. Entries
between 20:00 and 07:00 UTC (03:00-14:00 Bangkok) averaged about 0R before 2022 and +0.35R to
+0.40R since.

Manual checks:

```bash
.venv\Scripts\python special_watch_once.py --status
```

shows every symbol's current values, whether it is signalling, and the plan it would get;
`special_watch_once.py --no-send` runs one check and prints any alerts instead of sending.

With `REPORT_LANGUAGE=en` the message uses the compact English layout below:

```
[Scanner A: Pre-market Gappers]
2026-10-22 08:30 ET | 2 match(es) from 4,569 scanned | gap>5.0% price>$3.0 pre-mkt vol>50,000
1. SAIQ  $6.21  +11.69%  pre-mkt vol 293,070
2. QS  $4.29  +7.79%  pre-mkt vol 159,961

[Scanner B: Trend-join Long Hits]
2026-10-22 10:05 ET | 1 hit(s) from 2 checked | 1 new
1. QS  🟢 BUY ➡️ entry $4.52  NEW  (triggered 10:05 ET)
   above Y-high $4.08, PM high $4.38, HOD $4.52 | Y-close $3.98 > SMA200 $6.89
   gap +7.79% | pre-mkt vol 159,961
```

(`REPORT_NEWS=true` adds the headline under each ticker in both layouts.)

Section A is always the latest Scanner A list of the day and section B the setups
triggered so far today, so every message is complete on its own. Scanner A runs after the
09:30 open are tagged "(regular session)" because they measure today's move against the
previous close rather than a pre-market print.

One-time setup:

1. In Telegram, talk to **@BotFather**, send `/newbot`, follow the prompts and copy the
   token. Put it in `.env` as `TELEGRAM_BOT_TOKEN=...` (never paste it anywhere else).
2. Open a chat with your new bot and press **Start**.
3. Run the checker. It verifies the token, finds your chat id from that Start message,
   stores it in `.env`, and sends a test message in the report layout:

```bash
.venv\Scripts\python telegram_setup.py --save
```

The scheduler re-reads the Telegram settings before every send, so no restart is needed
after step 3. Until the bot is configured the scans still run and save their JSON files;
the log says the report was not sent.

### Sharing the reports with friends (group or channel)

Friends cannot join your private chat with the bot. Create a Telegram **group** (members
can talk) or **channel** (one-way broadcast), add **@your_bot** to it (for a channel make
it an administrator with "Post messages"), send any message there once, then run:

```bash
.venv\Scripts\python telegram_setup.py --add-chat
```

It finds the newest group/channel the bot was added to, stores its id in
`TELEGRAM_EXTRA_CHAT_IDS`, and posts a test message there. Extra chats get the entry
signals only (see `GROUP_ALERTS` and `GROUP_REPORT_SECTIONS` above); the full reports,
follow-up alerts and system messages (the webhook URL with its secret, failure notes,
the MT5 account) stay in your private chat. Invite friends with the
group's/channel's invite link (Telegram: group info > Add members / Invite link). Repeat
`--add-chat` for more chats, or edit the comma-separated list in `.env`.

## Paper day-trade test (USDJPY)

A forward test of one intraday rule, on paper only: no order reaches MT5 and nothing goes
to the groups; entry and exit alerts go to your private chat. Turn it on with
`DAYTRADE_ENABLED=true` (`DAYTRADE_SYMBOLS`, default `USDJPY`; needs the MT5 data source).

Why this rule and this pair: three standard forex day-trade designs were backtested on 10
major pairs over about four years of MT5 15-minute bars with real-account costs (Asian-range
breakout at the London open, a daily-trend filter plus a break of yesterday's high/low, and
the same break without the filter). All three lost money across the pairs; the only clear
positive was USDJPY with the previous-day high/low breakout (727 trades, +0.046R per trade
after costs, worst drawdown -14R), small enough to be chance. The paper test checks whether
it holds on new data before any money goes on it.

Rules (`premarket_scanner/daytrade.py`):

* the trading day is the FX day (starts 17:00 New York); the signal window runs from 07:00
  London to 12:00 New York
* the first completed 15-minute bar that closes above yesterday's high buys, below
  yesterday's low sells; one trade per day
* entry at that close, stop 0.5 x daily ATR(14), T/P 1R; exit at the stop or the T/P
  (checked on 5-minute bars, the stop first if one bar touches both), otherwise at
  16:00 New York, never overnight
* the result is booked in R after a round-trip cost of 1.2 pips

```
🧪 เดย์เทรดทดสอบ (กระดาษ ไม่ส่งคำสั่งจริง) | USDJPY
🔴 SELL ➡️ เข้า 157.339
🔻 TP 156.866 (+1R)
🔺 SL 157.812 (-1R)
สัญญาณ 13:15 น. ไทย | ปิดไม่เกิน 03:00 น. ไทย (ไม่ถือข้ามคืน)
เหตุผล: แท่ง 15 นาทีปิดใต้จุดต่ำสุดเมื่อวาน 157.838

🧪 ✅ เดย์เทรดทดสอบ USDJPY 🔴 SELL WIN +0.97R
⬅️ ออก 156.866 (ถึง TP) | เข้า 157.339 | หักต้นทุนแล้ว
📊 ทดสอบมาแล้ว 1 ไม้: 1 WIN 0 LOSS | รวม +0.97R
```

The scheduler checks every 5 minutes at one minute past (xx:01, xx:06, ...) on weekdays.
If the bot was off when a signal or an exit happened it catches up on the next check and
says how late it noticed. Open trade: `data/daytrade_state.json`; every closed paper trade:
`data/daytrade_paper.jsonl`. Replaying the module over the last 30 FX days gave the same
side, exit and result as the backtest on every day.

## Paper mode for rule files

A backtest and a parameter sweep both look at bars that already exist. Paper mode follows a rule
file forward: it starts counting at the bar that is forming when the run is first seen and adds
every bar that closes after it. Nothing is sent to MT5. It is the step Vembit's bot builder puts
between a backtest and going live.

```
PAPER_RULES=rules/ema9_21_rsi.txt@M15, rules/vembit/macd_rsi.txt@H1, rules/pjwins_as_vembit_wrote.txt@M15
```

Each entry is a rule file of the rule lab and a timeframe (`M5 M15 M30 H1 H4`; a third part
`@SYMBOL` when it is not the first watched symbol). The three defaults are rules as they were
published: Vembit's default custom rule, its MACD + RSI strategy and the Instagram rule set as
Vembit's own AI wrote it down. None is a setting picked by a sweep; picking by the past is what
the sweeps showed not to help.

How a run is kept. Every five minutes (xx:02, xx:07, ...) `premarket_scanner/paper.py` asks MT5
for the bars from a fixed bar well before the run began and lets the rule lab's engine replay the
strategy over those that have closed. What the engine returns is the record. So backtest, sweep
and paper share one engine and one set of assumptions: a rule is read when a bar closes, the
entry is at the next bar's open, `PAPER_COST` (0.30) comes off every round trip, a bar that
touches stop and target counts as the stop.

* The start is the bar the clock is in when the run is first seen, even when the terminal's newest
  bar is an older one (a closed market, or a terminal that has just been opened and still shows
  the bars it had when it was closed). A run never counts a bar from before it began.
* Nothing is lost while MT5 or the bot is off. The bars of that time are replayed when both are
  back.
* A trade shows up after the bar it happened on has closed, so up to one bar late. The newest
  bar is read 20 seconds after its end at the earliest, or once a newer bar exists.
* The cost is fixed when a run starts. Editing a rule file ends its run (kept, with its trades,
  under "ended") and starts a new one from that moment; a new comment, note or name does not.
* If a later pass disagrees with what was recorded (the broker changed its history), the record
  follows the bars and the run counts the revision.
* A run with fewer than 30 closed trades says that its result cannot be read yet.

Where to see it: the Bot page of the dashboard ("🧾 เทรดกระดาษ"), `/paper` or the menu button in
Telegram, and `python paper_once.py --status` in a terminal (`python paper_once.py` does one
pass by hand). `PAPER_NOTIFY=true` sends the owner a note at every paper open and close; it is off
by default, because a 15-minute rule trades several times a day. The record is
`data/paper_rules.json`; `data/paper_events.jsonl` keeps what each pass found, in the order it
was found.

`check_paper.py` runs paper mode on a stand-in for the terminal: a market made by hand fed one
bar at a time, then weeks of gold bars walked through in uneven steps, where the record must be
the rule lab's own trade list at every point and may never change afterwards, with MT5 closed
for a stretch and a newest bar full of wild numbers on every pass. It also checks that the module
asks the terminal for bars and symbol facts only and writes nothing but its two files.

`check_paper_mt5.py` asks whether the real terminal behaves the way that stand-in does. Run it by
hand while MT5 is open and the market is ticking; it reads bars, symbol facts and the last tick,
writes into a temp folder and never starts MT5. It compares the broker's clock as paper mode works
it out with the terminal's own last tick, checks that the newest bar is the forming one and that a
range request starts at the bar asked for, then lets `paper.tick` itself run on the real terminal
with the start of each run moved back by hand (960 M15 bars, 700 H1 bars) and a clock stepped
forward: the record may only grow, and at the end it must be the rule lab's run on bars fetched by
another call, trade for trade. Last, it compares the bot's own record with the bars. On 2026-12-01
(MetaQuotes-Demo) all of it held: the clock within a second of the last tick, 30, 24 and 8 trades
equal to the lab's, and only bar and symbol requests made.

# Scheduling

The schedule is defined in **US Eastern time** so it stays correct across US
daylight-saving changes regardless of this PC's time zone. `scheduler.py` runs, on
weekdays:

| Job | When (ET) | Settings |
| --- | --- | --- |
| Scanner A, pre-market | 08:30, 09:00, ... 14:00 (every 30 min) | `SCAN_TIME_ET`, `SCAN_END_ET`, `SCAN_INTERVAL_MIN` |
| Scanner B, Trend-join Long | 08:35, 09:05, ... 14:35 (5 min after each Scanner A run, until 15:00) | `STRATEGY_OFFSET_MIN`, `STRATEGY_END_ET` |
| Telegram report | after every run above | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` |
| Paper day-trade test | every 5 min at xx:01, weekdays (alerts only on an entry or exit) | `DAYTRADE_ENABLED`, `DAYTRADE_SYMBOLS` |
| Paper mode for rule files | every 5 min at xx:02, every day (silent unless `PAPER_NOTIFY`) | `PAPER_ENABLED`, `PAPER_RULES` |

Scanner B signals only count as valid in the regular session at or after
`STRATEGY_START_ET` (10:00); earlier runs report "No valid setups yet".
In Bangkok 08:30 ET is 19:30 while the US is on daylight time (March to early November)
and 20:30 the rest of the year, so the day's runs span roughly 19:30 to 02:35 local.

Foreground:

```bash
.venv\Scripts\python scheduler.py
```

`--run-now` runs Scanner A and then Scanner B immediately and then keeps the schedule;
`--print-schedule` lists every run time. Logs go to `logs/scheduler.log`.

Background, surviving reboots (registers a Windows Task Scheduler job that starts
`scheduler.py` hidden at every logon):

```bash
powershell -ExecutionPolicy Bypass -File .\register_task.ps1
```

Remove it with `Unregister-ScheduledTask -TaskName "PremarketScanner" -Confirm:$false`.

## Output

`output/premarket_scan_2026-10-22.json`:

```json
{
  "date": "2026-10-22",
  "generated_at": "2026-10-22T08:30:02-04:00",
  "market_state": "PRE",
  "criteria": { "min_gap_pct": 5.0, "min_price": 3.0, "min_premarket_volume": 50000, "universe_source": "yahoo", "universe_min_avg_volume": 50000 },
  "universe_size": 4592,
  "gap_candidates": 37,
  "count": 12,
  "warnings": [],
  "results": [
    {
      "ticker": "ABCD",
      "name": "Abcd Therapeutics, Inc.",
      "price": 7.42,
      "previous_close": 5.9,
      "gap_pct": 25.76,
      "session": "premarket",
      "market_state": "PRE",
      "quote_time": "2026-10-22T08:29:41-04:00",
      "exchange": "NasdaqGM",
      "premarket_volume": 1834210,
      "volume_source": "nasdaq",
      "catalyst": "Abcd Therapeutics announced positive Phase 3 results for its lead candidate.",
      "catalyst_source": "benzinga",
      "catalyst_url": "https://www.benzinga.com/...",
      "catalyst_time": "2026-10-22T07:02:11-04:00"
    }
  ]
}
```

Results are sorted by gap size, largest first. Running the scan twice on the same day
overwrites that day's file.

## Configuration (`.env`)

| Variable | Default | Meaning |
| --- | --- | --- |
| `BENZINGA_API_KEY` | empty | Benzinga News API token. Empty = Yahoo headlines. |
| `MIN_GAP_PCT` | `5` | Minimum gap up, percent. |
| `MIN_PRICE` | `3` | Minimum pre-market price, USD. |
| `MIN_PREMARKET_VOLUME` | `50000` | Minimum pre-market shares traded. |
| `UNIVERSE_SOURCE` | `yahoo` | `yahoo` = full US market from the screener, `file` = tickers in `WATCHLIST_FILE`. |
| `UNIVERSE_MIN_AVG_VOLUME` | `50000` | 3-month average daily volume floor for the Yahoo universe. |
| `MAX_UNIVERSE` | `8000` | Safety cap on tickers scanned. |
| `WATCHLIST_FILE` | `watchlist.txt` | One ticker per line, used with `UNIVERSE_SOURCE=file`. |
| `SCAN_TIME_ET` | `08:30` | First Scanner A run, US Eastern, weekdays. |
| `SCAN_END_ET` | `14:00` | Last Scanner A run. |
| `SCAN_INTERVAL_MIN` | `30` | Minutes between Scanner A runs (Scanner B follows the same cadence). |
| `STRATEGY_OFFSET_MIN` | `5` | Scanner B runs this many minutes after each Scanner A run. |
| `STRATEGY_END_ET` | `15:00` | Last Scanner B run. |
| `STRATEGY_START_ET` | `10:00` | Earliest time a Scanner B signal counts as valid. |
| `OUTPUT_DIR` | `output` | Folder for the JSON files. |
| `NEWS_LOOKBACK_HOURS` | `48` | Only headlines newer than this count as a catalyst. |
| `STRATEGY_DATA_SOURCE` | `tradingview` | `tradingview` = reference levels from TradingView, live price from Yahoo; `yahoo` = everything from Yahoo. |
| `TRADINGVIEW_SESSIONID` | empty | TradingView `sessionid` cookie; with real-time entitlement the live price comes from TradingView too. |
| `HOD_TOLERANCE_PCT` | `0.25` | How close to the high of day counts as "at the high". |
| `TELEGRAM_BOT_TOKEN` | empty | Bot token from @BotFather. |
| `TELEGRAM_CHAT_ID` | empty | Chat that receives the reports; `telegram_setup.py --save` fills it in. |
| `REPORT_LANGUAGE` | `th` | `th` plain Thai, `en` compact English. |
| `REPORT_SECTIONS` | `A,B,C` | Sections in the owner chat's report: `A` pre-market gappers, `B` Trend-join hits, `C` special watchlist. |
| `GROUP_REPORT_SECTIONS` | empty | Report sections sent to the groups/channels in `TELEGRAM_EXTRA_CHAT_IDS`; empty = no report, alerts only. |
| `GROUP_ALERTS` | `new` | Alerts the groups get: `new` entry signals, `exit` T/P/stop/expiry, `trail` stop moved, `weakened`, `held`. The owner gets all. |
| `REPORT_NEWS` | `false` | Show the news headline under each ticker in sections A and B. Off keeps the message to signals only. |
| `TRANSLATE_NEWS` | `true` | Translate English headlines to Thai when they are shown (cached in `data/translations_th.json`). |
| `SPECIAL_ENABLED` | `true` | Include Scanner C in every message. |
| `SPECIAL_DATA_SOURCE` | `tradingview` | `tradingview` (real-time, symbols like `OANDA:XAUUSD`), `mt5` (your broker via MetaTrader 5, symbols like `XAUUSD`) or `yahoo` (symbols like `GC=F`). |
| `MT5_PATH` / `MT5_LOGIN` / `MT5_PASSWORD` / `MT5_SERVER` | empty | Optional MetaTrader 5 connection details; empty attaches to the terminal already logged in. |
| `MT5_AUTOSTART` | `true` | `false` = the bot never starts MT5 itself. While MT5 is closed, Scanner C uses TradingView prices, and the position alerts, confirm button and day-trade test wait. The bot attaches again within one cycle after you open MT5. |
| `MT5_SERVER_TZ` | `Europe/Athens` | Time zone of the broker's clock, used by the dashboard to convert MT5 times. |
| `DASHBOARD_ENABLED` / `DASHBOARD_PORT` | `true` / `8790` | Local live dashboard started by the scheduler. |
| `PORTFOLIO_ENABLED` | `true` | Account section in the owner's report and open/close position alerts. |
| `PORTFOLIO_TO_GROUP` | `false` | Also send the account section and position alerts to the groups. |
| `EA_BRIDGE_ENABLED` | `true` | Confirm button on MT5-quoted signals; order requests written for the EA. |
| `EA_FILES_DIR` | empty | Override the request/result folder (default `<MT5 Common>\Files\signalbot`). |
| `SCALP_COACH_ENABLED`, `SCALP_MAX_HOLD_MIN`, `SCALP_NO_SL_GRACE_S` | `true`, `10`, `60` | Scalping assistant (`premarket_scanner/scalp_coach.py`): the journal page reviews the trades you opened yourself (win rate against the break-even rate of your own win/loss sizes, results by holding time, session and hour), and an open position without a stop or held past the limit is flagged on the dashboard and once on Telegram. It never places, changes or closes an order. |
| `GO_LIVE_MIN_TRADES`, `GO_LIVE_MIN_WEEKS`, `GO_LIVE_MIN_AVG_R`, `GO_LIVE_MIN_PF`, `GO_LIVE_MAX_DD_R`, `GO_LIVE_MAX_LOSS_STREAK`, `GO_LIVE_MIN_EA_TRADES` | `30`, `8`, `0.10`, `1.2`, `10`, `8`, `10` | Demo-to-real checklist on the dashboard's risk page: closed Trend-join signals, weeks running, average R, profit factor, deepest drawdown in R, longest losing run, EA-filled signals. It only reports (`premarket_scanner/readiness.py`). |
| `EA_RISK_PCT` | `1.0` | Percent of balance risked to the stop when sizing a request. |
| `RISK_GATE_ENABLED`, `RISK_DAILY_LOSS_PCT`, `RISK_MAX_DRAWDOWN_PCT`, `RISK_MAX_SPREAD_PCT` | `true`, `2`, `8`, `10` | Risk gate: the loss of the day and the fall from the highest equity (both in percent) at which the stop switches on by itself, and the spread, in percent of the stop distance, above which a request is refused. 0 turns a limit off. |
| `RISK_BUDGET_CHECK`, `RISK_MAX_OPEN`, `RISK_LOSS_STREAK`, `RISK_COOLDOWN_MIN` | `true`, `3`, `3`, `60` | Risk gate, per request: refuse it when its stop plus the open positions' stops would take the day past `RISK_DAILY_LOSS_PCT`; refuse it while this many positions are open; after this many losses in a row, wait this many minutes from the last one. 0 turns a number off. |
| `EA_TP_R` | `1.0` | Take-profit written to the request, in R (0 = none; the bot still trails). |
| `EA_REQUEST_MAX_AGE_MIN` | `15` | Informational; the EA's `InpMaxAgeMinutes` enforces it. |
| `CONFIRM_MAX_AGE_MIN` | `30` | The confirm buttons (Telegram and the dashboard) work this many minutes after their signal, at least 1. A button also works only for its own signal. |
| `CONFIRM_MAX_DRIFT_R` | `0.5` | ... and only while the price an order would get (ask for a buy, bid for a sell) is within this many R of the signal's first risk from its entry. Above 0. |
| `TELEGRAM_COMMANDS_ENABLED` | `true` | Long-poll Telegram for button presses and /commands. |
| `SPECIAL_WATCHLIST` | `FX:EURUSD,FX:GBPUSD,FX:USDJPY,FX_IDC:USDTHB,OANDA:XAUUSD,BITSTAMP:BTCUSD` | Symbols for Scanner C, in the style of the chosen source. |
| `TV_WEBHOOK_ENABLED` | `true` | Start the TradingView webhook receiver with the scheduler. |
| `TV_WEBHOOK_BIND` / `TV_WEBHOOK_PORT` | `127.0.0.1` / `8787` | Where the receiver listens (expose it with a tunnel). |
| `TV_WEBHOOK_SECRET` | generated | Shared secret TradingView must send (`?key=` or JSON `secret`). |
| `TUNNEL_ENABLED` | `true` | Scheduler starts a Cloudflare quick tunnel to the webhook port. |
| `CLOUDFLARED_PATH` | empty | Path to `cloudflared.exe` if auto-detection fails. |
| `TUNNEL_NOTIFY` | `true` | Send the new webhook URL to Telegram when the tunnel address changes. |
| `SPECIAL_WATCH_ENABLED` | `true` | Watch mode: entry alerts every few minutes, all day. |
| `SPECIAL_WATCH_INTERVAL_MIN` | `5` | Minutes between watch checks. |
| `ATR_PERIOD` | `14` | Days in the average true range used for the stop. |
| `STOP_ATR_MULT` | `1.0` | Initial stop = entry - this x ATR. |
| `PARTIAL_R` | `1.0` | Take half the position at this many R. |
| `TRAIL_ATR_MULT` | `2.0` | Trailing stop distance below the highest price, in ATR. |
| `TREND_SIDES` | `long` | Which side may signal: `long` (buy in an uptrend), `short` (sell in a downtrend, the same rules upside down) or `both` (the 200-day average picks the side). See "Both sides": on ten years of gold the sell side averaged -0.08R a trade. |
| `GROUP_SELL_ALERTS` | `false` | `true` = sell-side alerts also reach the groups (the kinds in `GROUP_ALERTS`). Off, a sell signal and its follow-ups go to the owner only. |
| `MAX_OPEN_SIGNALS` | `1` | How many Trend-join signals of one symbol may be followed at once; above 1 a new signal may start while earlier ones are open (still one a day). See "Several signals at once". |
| `LEVEL_NOTICE`, `LEVEL_NOTICE_REARM_ATR` | `true`, `0.25` | A note to the owner only (👀) when the price crosses yesterday's high or low without a signal: why, and what is still missing (`premarket_scanner/level_notice.py`). A level is told again after the price has been back on the other side by this many daily ATRs, or on a new trading day. |
| `ADX_MIN` | `20` | A new signal needs yesterday's daily ADX(14) at or above this (0 = off). With the 2 ATR trail it won 64% against 52% on 10 years of gold (`backtest_gold.py --source mt5 --days 3650`). |
| `MAX_HOLD_DAYS` | `10` | Close what is left after this many trading days. |
| `TRAIL_NOTIFY_ATR` | `0.5` | Alert when the trailing stop rises by this many ATR. |
| `TARGET_R_MULT` | `2.0` | Fixed target used only by the v1 backtest. |
| `TIME_FILTER_SYMBOLS` | `XAUUSD,GOLD,GC=F` | Symbols the session/news filter applies to. |
| `SESSION_UTC_START` / `SESSION_UTC_END` | `7` / `20` | Hours (UTC) during which new filtered signals are accepted. |
| `FRIDAY_CUTOFF_UTC` | `15` | No new filtered signals on Friday from this hour (UTC). |
| `NEWS_BLACKOUT_MIN` | `30` | Minutes before/after a high-impact US release with no new filtered signals. |
| `NEWS_CALENDAR_ENABLED` | `true` | Read this week's high-impact events from ForexFactory. |
| `STALE_QUOTE_MIN` | `30` | Skip symbols whose quote is older than this (market closed). |
| `DAYTRADE_ENABLED` | `false` | Paper day-trade test: previous-day high/low breakout on 15-minute bars, owner chat only, no orders. |
| `DAYTRADE_SYMBOLS` | `USDJPY` | Pairs for the paper day-trade test (MT5 symbol names). |
| `PAPER_ENABLED` | `true` | Paper mode for rule files: the rule lab's engine on the bars that close from now on, no orders. |
| `PAPER_RULES` | three rule files, see above | The runs, comma separated: `rule file@timeframe` (`M5 M15 M30 H1 H4`), optionally `@SYMBOL`. |
| `PAPER_COST`, `PAPER_NOTIFY` | `0.30`, `false` | Price difference taken off every paper round trip (fixed when a run starts), and whether the owner gets a Telegram note at every paper open and close. |

## How a scan works

1. `universe.py` pages through the Yahoo Finance screener (250 rows per page) and keeps
   every US equity above the price and average-volume floors. Each row already carries
   the pre-market price, change and previous close.
2. `yahoo.py` keeps only quotes whose latest pre-market trade is from today and applies
   the gap and price rules. If the scan runs after 09:30 ET, today's regular-session
   change is used instead and the row is tagged `"session": "regular"`.
3. `volume.py` asks Nasdaq for each candidate's pre-market volume and drops anything at
   or below the floor. If Nasdaq is unreachable for every candidate, the volume rule is
   skipped and a warning is written rather than returning an empty report.
4. `news.py` fetches Benzinga stories tagged with the ticker from the last
   `NEWS_LOOKBACK_HOURS` and keeps the best one: a "Why Is It Moving" brief first, then a
   headline naming the company, then a story tagged with that ticker alone, then the
   newest. The teaser (or headline) is cut to one sentence. The Yahoo fallback ranks the
   same way using Yahoo's `relatedTickers` tags.
5. `report.py` prints the table and writes the JSON file.

## Limitations

* Pre-market data exists only between 04:00 and 09:30 ET on trading days. On weekends,
  market holidays, or before 04:00 ET the report is empty and `warnings` explains why.
* Yahoo and Nasdaq endpoints are public but unofficial; if either changes, the matching
  module is the only place to update.
* Nasdaq's pre-market volume is the consolidated total for the session, which can differ
  slightly from what a broker shows.

## Layout

```
scan.py                 run one pre-market scan (Scanner A)
strategy_scan.py        run one Trend-join Long check (Scanner B)
scheduler.py            daily runner (weekdays; both scanners + Telegram report after each run)
telegram_setup.py       one-time Telegram bot check: verifies token, stores chat id, sends a test
register_task.ps1       optional Windows Task Scheduler registration
tradingview/
  trend_join_long.pine  Pine Script v6 indicator with the same rules
premarket_scanner/
  config.py             settings from .env
  universe.py           ticker universe (Yahoo screener or watchlist)
  yahoo.py              quotes and gap calculation
  volume.py             Nasdaq pre-market volume
  news.py               Benzinga / Yahoo catalysts
  scanner.py            pre-market pipeline
  report.py             console table + JSON file
  models.py             Candidate / ScanResult
  tradingview.py        TradingView screener API client
  strategy.py           Trend-join Long data, rules, signals, report text
  telegram_notify.py    Telegram Bot API client + Thai/English report formats (sections A, B, C)
  special.py            Scanner C data: currency pairs, gold, bitcoin, ATR trade plan
  special_watch.py      Scanner C watch mode: new-signal / stop / target / weakened alerts
  level_notice.py       owner-only notes when the price crosses yesterday's high or low without a signal
  tv_webhook.py         TradingView webhook receiver (alert -> Telegram + log)
  translate.py          English -> Thai headline translation with disk cache
special_watch_once.py   one manual Scanner C check (--status / --no-send)
tv_webhook_server.py    run the webhook receiver alone, or --test to post a sample alert
dashboard_server.py     run the live dashboard alone (the scheduler also starts it)
tunnel_url.py           print (or --send to Telegram) the current TradingView webhook URL
mt5_probe.py            check the MetaTrader 5 connection and list broker symbols
backtest_trend_join.py  replay the Trend-join Long rules on hourly history (Yahoo or MT5)
premarket_scanner/tunnel.py       Cloudflare quick tunnel supervisor used by the scheduler
premarket_scanner/mt5_source.py   MetaTrader 5 prices, levels and hourly history (read-only)
premarket_scanner/trade_journal.py   closed-trade journal, entry/exit analysis and statistics
premarket_scanner/dashboard.py    live dashboard server; dashboard.html is the page (static/ holds its design and art)
premarket_scanner/mt5_portfolio.py account snapshot + position opened/closed alerts (read-only)
premarket_scanner/ea_bridge.py    order request / result files for the EA, risk-based lot sizing
premarket_scanner/telegram_commands.py  owner-only buttons and /commands (long polling)
premarket_scanner/market_card.py  analysis card: trend, volatility, indicator count and two scenarios (reads, never orders)
check_market_card.py              checks the analysis card (indicators, made-up markets, dashboard and Telegram steps)
premarket_scanner/paper.py        paper mode: rule files followed forward on closed bars by the rule lab's engine (no orders)
paper_once.py                     one paper pass by hand, or --status for the saved record
check_paper.py                    checks paper mode on a stand-in terminal against the rule lab, bar by bar
check_paper_mt5.py                the same question put to the real terminal (MT5 open; reads bars only)
check_trend_sides.py              checks TREND_SIDES: buy-only unchanged against the last buy-only commit, the sell side as its mirror
check_level_notice.py             checks the owner's level notes: the evening of 2026-12-01, each text, random markets against a model
check_open_signals.py             checks MAX_OPEN_SIGNALS: one at a time unchanged, several followed each as if alone, the readers
mt5_ea/SignalBotBridge.mq5        Expert Advisor skeleton that reads requests and writes results (no order line)
premarket_scanner/filters.py      session / Friday / news filters shared by live watch and backtest
premarket_scanner/backtest.py     backtest engine and reports
output/                 daily JSON files (premarket_scan_<date>.json, trend_join_<date>.json)
```

## Research scripts

Each compares a change with the live Trend-join rules on hourly history and writes JSON to `output/`.
None of them changes what the bot does.

| Script | Question | Result (November 2026) |
|---|---|---|
| `backtest_squeeze.py` | Enter only after an NR7 / Inside Day, or only with room below resistance? | No reliable gain; not adopted. |
| `backtest_pullback.py` | Buy the pullback to the daily EMA20 instead of the breakout? | MT5 and Yahoo disagree; not adopted. |
| `backtest_gold.py` | Gold only: what raises the win rate, and does the short side pay? | See the table it prints; `--source mt5 --days 3650` uses about 10 years. |
| `backtest_gold_short.py` | Gold: can any short rule (3 regimes x slope x ADX x 2 entries x 5 exits = 120 sets) earn its place? Rules are ranked before 2022 and tested after. | None: 3 of 120 were positive before 2022, 1 stayed positive after, best +0.05R per trade. Shorts stay off. |
| `backtest_frequency.py` | Gold: what makes the Trend-join signals come more often, and what it costs. 17 variants on top of the live settings (both sides), 10 years of MT5 hourly bars, with trades a year, the share of months with a trade, the longest wait, R before and after 2022 and positive years. The engine's `overlap`, `max_per_day` and `max_open` options were added for it. | December 2026. Live: 182 trades in 9.2 years (20 a year, a trade in 84% of months, longest wait 108 days), 60% wins, +0.29R (buys +0.43R, sells -0.07R). Faster exits, shorter holds and 4-hour bars give more trades and a lower average (4-hour: +0.03R, negative before 2022). The day-high rule and the one-a-day limit hold back almost nothing. Two changes add trades of about the same quality: up to 3 gold trades open at once (43 a year, +0.29R; the 215 added trades +0.21R before 2022 and +0.34R after, deepest drawdown -27.9R against -15.1R) and no ADX filter (29 a year, a trade in 99% of months, +0.25R; the added trades +0.06R before 2022 and +0.30R after). |
| `backtest_gold_scalp.py` | Gold scalping on M5, both sides: EMA pullback, opening-range breakout, momentum bar, band fade (50 rule sets, cost 0.30 per round trip, ranked before 2026-03 and tested after). | None: 3 of 50 positive in the first part, 1 in both, best +0.04R / +0.02R per trade. |
| `backtest_vembit_ema.py` | The EMA 20/50 rules written for Vembit AI Desk on gold M15, both sides: close on the right side of EMA50 plus a close crossing EMA20, out on a close back across EMA20, stop 0.30% / target 0.60%, cost 0.30 dollars per ounce per round trip (4.2 years, 7,834 trades). `--side long` and `--weekend-flat` are the two variants tried. `check_vembit_ema.py` re-checks a saved trade list against the saved bars without sharing any code. | No edge: 23% wins, -0.03R per trade after costs (+0.01R before), both sides negative. Long only: -0.015R per trade, about zero at a 0.20 cost. Flat before the weekend: -202R in total instead of -212R, worst trade -3.3R instead of -6.2R. 82% of trades end at the EMA20 exit, so the stop and target sizes decide little. |
| `backtest_vembit_scalp.py` | A trend-pullback scalp rule set for Vembit AI Desk taken from an Instagram clip that promotes it: EMA 200 and EMA 9/21 trend, ADX and DI, session VWAP, RSI(7) crossing 40 / 60, an ATR filter; out at an EMA 21 cross, RSI 80 / 20 or ADX under 16; stop 0.15%, target 0.25%. Both sides on gold M1 (3.5 months), M5 (17 months) and M15 (4.2 years), same engine and cost unit as the row above. `check_vembit_scalp.py` re-checks a saved trade list without sharing any code. | No edge: per trade after a 0.30 cost M1 +0.01R (252 trades, give or take 0.09R), M5 -0.01R (567 trades), M15 -0.19R (548 trades, negative before costs too). Single months on M1 run from -0.11R to +0.06R per trade, so a 30-day test says little. |
| `rule_lab.py` | Any strategy written in the rule language of Vembit's bot builder (`ema(9) crosses_above ema(21) and rsi(14) > 50`), replayed on MT5 bars of any timeframe from M1 to D1. Rule files live in `rules/`; one file prints a full report, several print one line each. See "Rule lab" below. `check_rule_lab.py` checks it four ways, the last against 20 backtests run in Vembit's own builder. | On gold after a 0.30 cost. The Instagram rule set as Vembit's AI rewrote it (three entry filters dropped, stop 0.3%, target 0.5%): M15 over 4.2 years, 705 trades, 25.5% wins, -0.075R per trade, negative before costs too; Vembit's own desk test of those rules gave +1.35% over 30 days and -7.18% over 90. Twelve of Vembit's 31 ready strategies can be written in the language: the four mean-reversion ones (60 to 67% wins) lost on H1 over 17 years and on M15 over 4.2; the trend-following ones summed to between +20% and +135% of the price on H1, against +117% for holding gold, and to between -82% and +84% on M15, against +75%. |
| `rule_sweep.py` | Does choosing a rule's settings on the first 70% of the bars help on the 30% after it? One rule file with `{names}` and `sweep` lines, every combination replayed by the lab's engine. See "Parameter sweep" below. `check_rule_sweep.py` checks it five ways. | On four rule families on gold: mostly not. EMA cross on M15 and MACD + RSI on H1: the picks stayed positive, but the average setting did better (rank correlation -0.48 and -0.02). EMA cross on M5: the picks kept their lead (+0.55), over 17 months that all lie in one stretch of the market. Bollinger reversion lost at all 24 settings in both parts on M5 and M15; the Instagram rule set had no positive setting to pick. Trend rules won at nearly every setting since 2025 and lost at most of them before. |

### Rule lab

`rule_lab.py` replays a strategy written as text. The language is the one Vembit's bot builder and AI Desk
accept, so a rule can be moved between the two and tested here on years of bars instead of 30 or 90 days.

```bash
.venv\Scripts\python rule_lab.py rules\ema9_21_rsi.txt                      # gold M15 from MT5, full report
.venv\Scripts\python rule_lab.py rules\ema9_21_rsi.txt --timeframe H1       # M1 M5 M15 M30 H1 H4 D1
.venv\Scripts\python rule_lab.py "rules\vembit\*.txt" --timeframe H1        # several files, one line each
.venv\Scripts\python rule_lab.py --long "close crosses_above ema(50) and rsi(14) > 50" --sl 0.3 --tp 0.6
.venv\Scripts\python rule_lab.py rules\x.txt --bars-csv output\bars_vol_XAUUSD_M15.csv   # saved bars, MT5 closed
.venv\Scripts\python check_rule_lab.py
```

A rule file is `key: value` lines: `long`, `short`, `exit long`, `exit short` (Vembit's own labels such as
"go long when" work too), `opposite`, `stop loss` and `take profit` in percent of the entry price, `stop atr`,
`take profit atr`, `take profit r`, `max bars`, `exit hour`, `side`. A rule is conditions joined with `and`,
groups joined with `or`; a condition compares two values (`>`, `<`, `>=`, `<=`, `crosses_above`,
`crosses_below`) or is a candle pattern. Values: `close open high low ema(n) sma(n) rsi(n) atr(n) adx(n)
plus_di(n) minus_di(n) macd(f,s,sig) macd_signal(..) macd_hist(..) bb_upper(n,k) bb_mid(n,k) bb_lower(n,k)
stoch_k(k,smooth,d) stoch_d(..) vwap(n) donchian_high(n) donchian_low(n) session_high(a,b) session_low(a,b)
prev_day_high prev_day_low hour weekday`, any of them `[k]` bars back. `rule_lang.py` says how each is worked out.

The report: results after costs for all trades, each side and before costs, the average per trade with twice its
standard error, results by exit, by year, on the first 70% and the last 30% of the bars, at five cost levels, and
one sentence on what the numbers can carry. `rules/vembit/` holds Vembit's ready strategies that the language can
express, with Vembit's default settings.

What the comparison with Vembit's own backtests settled (its help note does not say): a rule is read on a bar's
close and filled at the next open; the opposite signal turns a trade around at one price, but a side that is
being closed is not opened again on that bar; `session_high(a,b)` has a value only after its window is over; an
inside bar must be strictly inside; a percent stop is measured from the fill, an ATR stop and an ATR or R target
from the close that gave the signal (`--levels-from signal` does the same here; the default measures from the
fill); the daily close hour closes a trade at the next bar's open. Vembit's rule boxes take at most six
conditions per rule and offer `vwap` for crypto only; the lab takes more and says so in the report.
Not replayed anywhere: the desk's "AI double-check" and "News veto". Vembit's own test page says the same.

### Parameter sweep

`rule_sweep.py` tries one rule with several settings. It ranks them on the first 70% of the bars and shows what
every one of them did on the 30% after it. Vembit's optimizer does this with up to nine settings and shows the
best five; here the second part is shown for all, because that is what tells whether picking helped.

```bash
.venv\Scripts\python rule_sweep.py rules\sweeps\ema_cross.txt                       # gold M15 from MT5
.venv\Scripts\python rule_sweep.py rules\sweeps\macd_rsi.txt --timeframe H1 --bars-csv output\bars_vol_XAUUSD_H1.csv
.venv\Scripts\python rule_sweep.py rules\ema9_21_rsi.txt --set "stop loss=1,2,3" --set "take profit=0,2,4"
.venv\Scripts\python rule_sweep.py rules\sweeps\ema_cross.txt --side short         # one side alone
.venv\Scripts\python check_rule_sweep.py
```

A sweep file is a rule file with `{names}` where a number is to be tried and one `sweep` line per name:
`sweep fast: 5, 9, 13` (every value with every value of the other lines), `sweep up, down: 50/50, 55/45`
(names that move together), `where: fast < slow` (combinations to leave out). A name that is not in the rules
is taken as a setting of the file (`sweep take profit: 0, 2, 4`), and `--set` adds or replaces a line from the
command line, so any rule file can be swept as it is. The other options are the lab's.

How to read the report:

* Every setting is replayed once over all the bars and its trades are divided by the time they were opened.
  The ranking uses the first part only, by SUM % (every trade's result in percent of the price, added up,
  after costs). A setting with fewer than 30 trades there is not ranked.
* For each pick the table gives the second part with twice the standard error of its average trade, and a
  word: `รอด` (still positive), `รอด*` (positive and the band clear of zero), `ไม่รอด`, `เทรดน้อย`.
* `NEAR %` is the average first-part result of the settings one step away. A pick far above its neighbours
  is a peak in the noise.
* Below the table: how many of all settings were positive in each part, the average second part of the picks
  against the average of all, and the rank correlation between the two parts (+1: what was better before was
  better after; 0: unrelated; negative: the reverse). Picks that do no better than the average setting mean
  that picking did not help, whatever the best pick did.
* When most settings win in one part and lose in the other, the report says so: the period decided, not the
  setting.

The more settings are tried, the better the best looks by luck, and every further sweep judged on the same
last 30% wears that part out as a test. Results go to `output/rule_sweep_<name>_<timeframe>_<date>.json`, with
one row per setting in the `.csv` and the first pick as a rule file (`_top1.txt`) for `rule_lab.py`.
`check_rule_sweep.py` works a small market out by hand and compares every combination with the lab's own run
of it, trade for trade. The checks were themselves tried by breaking the sweep one place at a time.

What the four sweeps in `rules/sweeps/` gave on gold after a 0.30 cost (November 2026):

| Sweep | Bars | Positive before the split | Positive after | What it shows |
|---|---|---|---|---|
| `ema_cross` (EMA cross with RSI, 45 settings) | M15, 4.2 years, split 2025-08 | 18 of 45 | 44 of 45, average +33% of the price against +9% for holding | Rank correlation -0.48: the best before were among the worst after. Short side alone: 0 of 45 before, 39 after. |
| `ema_cross` | M5, 1.4 years, split 2026-06 | 40 of 45 | 42 of 45, average +10% while gold fell 12% | All of it lies inside the later period of the row above. Long side alone: 45 before, 15 after. Short side alone: 10 before, 45 after. |
| `macd_rsi` (MACD cross with an RSI band, 48 settings) | H1, 17 years, split 2021-10 | 42 of 48 | 48 of 48, average +56% against +71% (not compounded) for holding | The default 12/26 with cap 70 was first before and below the average after; rank correlation -0.02. |
| `macd_rsi` | M15, 4.2 years | 0 of 48 | 48 of 48, average +30% | The two parts point opposite ways at every setting. |
| `band_revert` (Bollinger reversion, 24 settings) | M5 and M15 | 0 of 24 | 0 of 24 | Up to 66% wins and a loss at every setting, in both parts, on both timeframes. |
| `pjwins` (the Instagram rule set, 36 settings) | M5 and M15 | 0 of 24 and 0 of 32 ranked | 11 of 24 (average -0.3%) and 3 of 32 | Nothing to pick. |

On these families the setting decides little; the family and the period decide. Vembit's default 9/21 cross
on M15 lost in every half-year from 2022-H2 to 2024-H2 and gained in every one since; its short side lost
seven half-years running and gained only in 2026, while gold fell from 5,598 (2026-01-29) to 3,653. A result
that appears at every setting at once, in one stretch of the market, is that stretch.
