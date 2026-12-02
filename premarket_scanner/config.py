"""Scanner settings.

Everything is read from environment variables (a ``.env`` file in the project
root is loaded automatically). See ``.env.example`` for the full list.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").split("#")[0].strip()
    return float(raw) if raw else default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").split("#")[0].strip()
    return int(float(raw)) if raw else default


def _env_str(name: str, default: str) -> str:
    raw = os.getenv(name, "").split("#")[0].strip()
    return raw or default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").split("#")[0].strip().lower()
    return raw in ("1", "true", "yes", "on") if raw else default


# Scan criteria -----------------------------------------------------------------
MIN_GAP_PCT: float = _env_float("MIN_GAP_PCT", 5.0)
MIN_PRICE: float = _env_float("MIN_PRICE", 3.0)
MIN_PREMARKET_VOLUME: int = _env_int("MIN_PREMARKET_VOLUME", 50_000)

# Universe ----------------------------------------------------------------------
UNIVERSE_SOURCE: str = _env_str("UNIVERSE_SOURCE", "yahoo").lower()  # "yahoo" | "file"
UNIVERSE_MIN_AVG_VOLUME: int = _env_int("UNIVERSE_MIN_AVG_VOLUME", 50_000)
MAX_UNIVERSE: int = _env_int("MAX_UNIVERSE", 8_000)
WATCHLIST_FILE: Path = PROJECT_ROOT / _env_str("WATCHLIST_FILE", "watchlist.txt")

# Schedule (all times HH:MM, US Eastern, weekdays) ---------------------------------
MARKET_TZ = "America/New_York"
SCAN_TIME_ET: str = _env_str("SCAN_TIME_ET", "08:30")        # first pre-market scan
SCAN_END_ET: str = _env_str("SCAN_END_ET", "14:00")          # last pre-market scan
SCAN_INTERVAL_MIN: int = _env_int("SCAN_INTERVAL_MIN", 30)   # minutes between scans
STRATEGY_OFFSET_MIN: int = _env_int("STRATEGY_OFFSET_MIN", 5)  # strategy runs this long after each scan
STRATEGY_END_ET: str = _env_str("STRATEGY_END_ET", "15:00")  # last strategy run
PREMARKET_OPEN = "04:00"
REGULAR_OPEN = "09:30"

# Strategy scanner (Trend-join Long) ---------------------------------------------
STRATEGY_DATA_SOURCE: str = _env_str("STRATEGY_DATA_SOURCE", "tradingview").lower()  # "tradingview" | "yahoo"
TRADINGVIEW_SESSIONID: str = _env_str("TRADINGVIEW_SESSIONID", "")
STRATEGY_START_ET: str = _env_str("STRATEGY_START_ET", "10:00")  # earliest time a signal is valid
HOD_TOLERANCE_PCT: float = _env_float("HOD_TOLERANCE_PCT", 0.25)

# Telegram ----------------------------------------------------------------------
TELEGRAM_BOT_TOKEN: str = _env_str("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID: str = _env_str("TELEGRAM_CHAT_ID", "")              # owner: gets everything
TELEGRAM_EXTRA_CHAT_IDS: str = _env_str("TELEGRAM_EXTRA_CHAT_IDS", "")  # groups/channels: reports + signals only
REPORT_LANGUAGE: str = _env_str("REPORT_LANGUAGE", "th").lower()   # "th" plain Thai | "en"
TRANSLATE_NEWS: bool = _env_bool("TRANSLATE_NEWS", True)           # translate headlines to Thai
REPORT_NEWS: bool = _env_bool("REPORT_NEWS", False)                # news headline under each ticker in sections A/B
# Which sections the report carries: A = pre-market gappers, B = Trend-join hits, C = special watchlist
REPORT_SECTIONS: str = _env_str("REPORT_SECTIONS", "A,B,C")             # owner chat
GROUP_REPORT_SECTIONS: str = _env_str("GROUP_REPORT_SECTIONS", "")      # groups/channels: no periodic report
# Alerts the groups/channels get (the owner gets all of them):
#   new = entry signals (Scanner B stocks, Scanner C, TradingView)   exit = T/P reached, stop hit, expiry
#   trail = trailing stop moved   weakened = back below the breakout   held = signal held by the time filter
GROUP_ALERTS: str = _env_str("GROUP_ALERTS", "new,exit")
# Weekday status note for the groups when no entry signal reached them in the last 24 hours
# (each watchlist symbol vs its 200-day average), so a quiet group knows the bot still watches
GROUP_STATUS_ENABLED: bool = _env_bool("GROUP_STATUS_ENABLED", True)
GROUP_STATUS_TIME_BKK: str = _env_str("GROUP_STATUS_TIME_BKK", "08:00")   # HH:MM Bangkok time, Mon-Fri
# Scanner C alert look: compact = short signal-channel style (#no, entry, TP1, SL, WIN/LOSS
# with a 30-day tally); detailed = the longer explanatory messages
ALERT_STYLE: str = _env_str("ALERT_STYLE", "compact").lower()

# Scanner C: special watchlist (currency pairs, gold, bitcoin) ---------------------
SPECIAL_ENABLED: bool = _env_bool("SPECIAL_ENABLED", True)
# Scanner A (pre-market gappers) and B (Trend-join on those stocks): false = no US-stock jobs,
# no stock alerts, and sections A/B left out of every report
STOCKS_ENABLED: bool = _env_bool("STOCKS_ENABLED", True)
# tradingview = real-time quotes from TradingView (symbols like OANDA:XAUUSD, FX:EURUSD, BITSTAMP:BTCUSD)
# yahoo       = Yahoo Finance (symbols like EURUSD=X, GC=F, BTC-USD)
# mt5         = your broker's prices through the MetaTrader 5 terminal running on this PC
#               (broker symbol names such as XAUUSD, EURUSD, BTCUSD)
SPECIAL_DATA_SOURCE: str = _env_str("SPECIAL_DATA_SOURCE", "tradingview").lower()
_DEFAULT_WATCHLIST = {   # GBPUSD dropped: it lost money under every rule variant in the backtests
    "tradingview": "OANDA:XAUUSD,FX:EURUSD,FX:USDJPY,FX_IDC:USDTHB,BITSTAMP:BTCUSD",
    "yahoo": "GC=F,EURUSD=X,USDJPY=X,USDTHB=X,BTC-USD",
    "mt5": "XAUUSD,EURUSD,USDJPY,USDTHB,BTCUSD",
}

# MetaTrader 5 (optional; leave login fields empty to attach to the already logged-in terminal)
MT5_PATH: str = _env_str("MT5_PATH", "")            # full path to terminal64.exe, empty = auto
MT5_LOGIN: int = _env_int("MT5_LOGIN", 0)
MT5_PASSWORD: str = _env_str("MT5_PASSWORD", "")
MT5_SERVER: str = _env_str("MT5_SERVER", "")
MT5_TIMEOUT_MS: int = _env_int("MT5_TIMEOUT_MS", 10_000)
MT5_SERVER_TZ: str = _env_str("MT5_SERVER_TZ", "Europe/Athens")   # the broker's clock (MetaQuotes-Demo: EET with European DST)
MT5_AUTOSTART: bool = _env_bool("MT5_AUTOSTART", True)   # false = never start the terminal, only use one you opened
# Read-only portfolio report (your MT5 account: open positions, floating P/L, closes)
PORTFOLIO_ENABLED: bool = _env_bool("PORTFOLIO_ENABLED", True)
PORTFOLIO_TO_GROUP: bool = _env_bool("PORTFOLIO_TO_GROUP", False)   # false = owner chat only

# Live dashboard: local web page with the MT5 account, charts and the trade journal (read-only)
DASHBOARD_ENABLED: bool = _env_bool("DASHBOARD_ENABLED", True)
DASHBOARD_BIND: str = _env_str("DASHBOARD_BIND", "127.0.0.1")   # local only: it shows the account
DASHBOARD_PORT: int = _env_int("DASHBOARD_PORT", 8790)
# Opening the dashboard from outside: a second port that always asks for the password, behind its own tunnel
DASHBOARD_REMOTE_ENABLED: bool = _env_bool("DASHBOARD_REMOTE_ENABLED", False)
DASHBOARD_REMOTE_PORT: int = _env_int("DASHBOARD_REMOTE_PORT", 8792)

# EA bridge: Telegram "confirm" button -> order request file -> your Expert Advisor in MT5
EA_BRIDGE_ENABLED: bool = _env_bool("EA_BRIDGE_ENABLED", True)
EA_FILES_DIR: str = _env_str("EA_FILES_DIR", "")              # empty = <MT5 Common>\Files\signalbot
EA_RISK_PCT: float = _env_float("EA_RISK_PCT", 1.0)            # % of balance risked per trade (lot sizing)
EA_TP_R: float = _env_float("EA_TP_R", 1.0)                    # take-profit written to the request, in R (0 = none)
EA_REQUEST_MAX_AGE_MIN: int = _env_int("EA_REQUEST_MAX_AGE_MIN", 15)
# The confirm buttons (Telegram and the dashboard) work this many minutes after their signal. Later the price may be
# far from the planned entry, and a lot sized from that entry risks more than EA_RISK_PCT. At least 1.
CONFIRM_MAX_AGE_MIN: int = max(1, _env_int("CONFIRM_MAX_AGE_MIN", 30))
# ... and only while the price an order would get (the ask for a buy, the bid for a sell) is within this many R of the
# signal's first risk from its entry, either way: further off, a lot sized from the entry no longer matches EA_RISK_PCT.
CONFIRM_MAX_DRIFT_R: float = _env_float("CONFIRM_MAX_DRIFT_R", 0.5)
if CONFIRM_MAX_DRIFT_R <= 0:
    CONFIRM_MAX_DRIFT_R = 0.5
EA_RESULTS_TO_GROUP: bool = _env_bool("EA_RESULTS_TO_GROUP", False)   # EA outcomes of confirmed signals (never the 🧪 tests)
# Risk gate: can only block order requests. A breach switches the dashboard's stop on by itself.
RISK_GATE_ENABLED: bool = _env_bool("RISK_GATE_ENABLED", True)
RISK_DAILY_LOSS_PCT: float = _env_float("RISK_DAILY_LOSS_PCT", 2.0)       # loss of the day (closed + floating), 0 = off
RISK_MAX_DRAWDOWN_PCT: float = _env_float("RISK_MAX_DRAWDOWN_PCT", 8.0)   # from the equity high-water mark, 0 = off
RISK_MAX_SPREAD_PCT: float = _env_float("RISK_MAX_SPREAD_PCT", 10.0)      # spread as % of the stop distance, 0 = off
RISK_BUDGET_CHECK: bool = _env_bool("RISK_BUDGET_CHECK", True)            # refuse a request whose stop, with the open positions' stops, would take the day past RISK_DAILY_LOSS_PCT
RISK_MAX_OPEN: int = _env_int("RISK_MAX_OPEN", 3)                         # open positions (the owner's included) at which requests are refused, 0 = off; the EA's InpMaxPositions is the same number
RISK_LOSS_STREAK: int = _env_int("RISK_LOSS_STREAK", 3)                   # losses in a row that pause new requests, 0 = off
RISK_COOLDOWN_MIN: int = _env_int("RISK_COOLDOWN_MIN", 60)                # minutes the pause lasts after the last of them closed
# Scalping assistant (premarket_scanner/scalp_coach.py): reads the owner's trades, reminds, never trades
SCALP_COACH_ENABLED: bool = _env_bool("SCALP_COACH_ENABLED", True)
SCALP_MAX_HOLD_MIN: int = _env_int("SCALP_MAX_HOLD_MIN", 10)         # a scalp held longer than this broke the plan
SCALP_NO_SL_GRACE_S: int = _env_int("SCALP_NO_SL_GRACE_S", 60)       # seconds a new position may go without a stop
# Demo-to-real checklist on the dashboard (premarket_scanner/readiness.py). It only reports.
GO_LIVE_MIN_TRADES: int = _env_int("GO_LIVE_MIN_TRADES", 30)          # closed Trend-join signals
GO_LIVE_MIN_WEEKS: int = _env_int("GO_LIVE_MIN_WEEKS", 8)             # since the first signal
GO_LIVE_MIN_AVG_R: float = _env_float("GO_LIVE_MIN_AVG_R", 0.10)      # average result per signal
GO_LIVE_MIN_PF: float = _env_float("GO_LIVE_MIN_PF", 1.2)             # profit factor
GO_LIVE_MAX_DD_R: float = _env_float("GO_LIVE_MAX_DD_R", 10.0)        # deepest run of losses, in R
GO_LIVE_MAX_LOSS_STREAK: int = _env_int("GO_LIVE_MAX_LOSS_STREAK", 8)
GO_LIVE_MIN_EA_TRADES: int = _env_int("GO_LIVE_MIN_EA_TRADES", 10)    # confirmed signals the EA filled
TELEGRAM_COMMANDS_ENABLED: bool = _env_bool("TELEGRAM_COMMANDS_ENABLED", True)   # buttons + /status /orders
SPECIAL_WATCHLIST: list[str] = [
    s.strip().upper()
    for s in _env_str("SPECIAL_WATCHLIST", _DEFAULT_WATCHLIST.get(SPECIAL_DATA_SOURCE, "")).split(",")
    if s.strip()
]

# TradingView webhook receiver (TradingView alert -> this bot -> Telegram) ---------
TV_WEBHOOK_ENABLED: bool = _env_bool("TV_WEBHOOK_ENABLED", True)
TV_WEBHOOK_BIND: str = _env_str("TV_WEBHOOK_BIND", "127.0.0.1")   # local only; expose via a tunnel
TV_WEBHOOK_PORT: int = _env_int("TV_WEBHOOK_PORT", 8787)
TV_WEBHOOK_SECRET: str = _env_str("TV_WEBHOOK_SECRET", "")        # required in the URL (?key=) or JSON "secret"
# Cloudflare quick tunnel started by the scheduler so TradingView can reach the webhook
TUNNEL_ENABLED: bool = _env_bool("TUNNEL_ENABLED", True)
CLOUDFLARED_PATH: str = _env_str("CLOUDFLARED_PATH", "")          # empty = auto-detect
TUNNEL_NOTIFY: bool = _env_bool("TUNNEL_NOTIFY", True)            # Telegram message when the URL changes
# Watch mode: check every few minutes, alert immediately on a new entry signal
SPECIAL_WATCH_ENABLED: bool = _env_bool("SPECIAL_WATCH_ENABLED", True)
SPECIAL_WATCH_INTERVAL_MIN: int = _env_int("SPECIAL_WATCH_INTERVAL_MIN", 5)
ATR_PERIOD: int = _env_int("ATR_PERIOD", 14)              # days used for the average daily range
STOP_ATR_MULT: float = _env_float("STOP_ATR_MULT", 1.0)   # initial stop = entry - this x ATR
TARGET_R_MULT: float = _env_float("TARGET_R_MULT", 2.0)   # fixed target used by the v1 backtest only
# Live exit (v2-trail): half off at PARTIAL_R, the rest trails TRAIL_ATR_MULT x ATR below the
# highest price since entry (the stop only ever rises), closed after MAX_HOLD_DAYS trading days
PARTIAL_R: float = _env_float("PARTIAL_R", 1.0)
TRAIL_ATR_MULT: float = _env_float("TRAIL_ATR_MULT", 2.0)
# Trend strength: a new signal needs yesterday's daily ADX(14) at or above this (0 = off). On 10 years
# of gold, 2 ATR trail + ADX >= 20 won 64% against 52% with a better average result (backtest_gold.py)
ADX_MIN: float = _env_float("ADX_MIN", 20.0)
# Which side the Trend-join rules may signal: long = buy in an uptrend only (the default); short = the
# mirror, sell in a downtrend only (below yesterday's low at the low of the day); both = the 200-day average
# picks the side each day. On 10 years of gold the mirror short averaged -0.08R a trade and was positive in
# few years (backtest_gold_short.py), so it stays off until it is asked for.
TREND_SIDES: str = _env_str("TREND_SIDES", "long").lower()
if TREND_SIDES not in ("long", "short", "both"):
    TREND_SIDES = "long"
# Sell-side alerts of Scanner C go to the owner only; true = the groups in TELEGRAM_EXTRA_CHAT_IDS get them too
# (the kinds in GROUP_ALERTS). Switching the sell side on is one decision, telling other people another.
GROUP_SELL_ALERTS: bool = _env_bool("GROUP_SELL_ALERTS", False)
# A note to the owner (never the groups) when the price crosses yesterday's high or low, with why it is not a
# signal and what is still missing (level_notice.py). A level is told once, then again only after the price has
# been back on the other side of it by LEVEL_NOTICE_REARM_ATR x the daily ATR, or on a new trading day.
LEVEL_NOTICE: bool = _env_bool("LEVEL_NOTICE", True)
LEVEL_NOTICE_REARM_ATR: float = _env_float("LEVEL_NOTICE_REARM_ATR", 0.25)
if LEVEL_NOTICE_REARM_ATR < 0:
    LEVEL_NOTICE_REARM_ATR = 0.25
# How many Trend-join signals of one symbol may be followed at once. 1 = no new signal while one is followed (the
# rule until 2026-12); more = a new signal may start while earlier ones are still open, still one a day. On 10 years
# of gold, up to 3 at once doubled the trades at the same average and deepened the drawdown (backtest_frequency.py).
MAX_OPEN_SIGNALS: int = max(1, _env_int("MAX_OPEN_SIGNALS", 1))
MAX_HOLD_DAYS: int = _env_int("MAX_HOLD_DAYS", 10)
TRAIL_NOTIFY_ATR: float = _env_float("TRAIL_NOTIFY_ATR", 0.5)   # alert when the stop rises this many ATR
STALE_QUOTE_MIN: int = _env_int("STALE_QUOTE_MIN", 30)    # ignore quotes older than this (market closed)
# Time / news filter for new signals (backtest: helps gold, hurts the currency pairs)
TIME_FILTER_SYMBOLS: list[str] = [
    s.strip().upper() for s in _env_str("TIME_FILTER_SYMBOLS", "XAUUSD,GOLD,GC=F").split(",") if s.strip()
]
SESSION_UTC_START: int = _env_int("SESSION_UTC_START", 7)    # London open
SESSION_UTC_END: int = _env_int("SESSION_UTC_END", 20)       # late New York
FRIDAY_CUTOFF_UTC: int = _env_int("FRIDAY_CUTOFF_UTC", 15)   # no new signals on Friday from this hour
NEWS_BLACKOUT_MIN: int = _env_int("NEWS_BLACKOUT_MIN", 30)   # minutes before/after a high-impact release
NEWS_CALENDAR_ENABLED: bool = _env_bool("NEWS_CALENDAR_ENABLED", True)   # ForexFactory weekly calendar

# Paper day-trade test (owner chat; groups only with DAYTRADE_TO_GROUP; nothing is sent to MT5) --
# Previous-day high/low breakout on 15-minute bars, flat by 16:00 New York; needs MT5.
DAYTRADE_ENABLED: bool = _env_bool("DAYTRADE_ENABLED", False)
DAYTRADE_SYMBOLS: list[str] = [
    s.strip().upper() for s in _env_str("DAYTRADE_SYMBOLS", "USDJPY").split(",") if s.strip()
]
DAYTRADE_TO_GROUP: bool = _env_bool("DAYTRADE_TO_GROUP", False)   # false = owner chat only

# Paper mode for rule files (premarket_scanner/paper.py; nothing is sent to MT5) ----
# Each entry is "rule file@timeframe" (M5 M15 M30 H1 H4), optionally "@symbol". The rule lab's engine
# follows it forward on the bars that close from the day it is first seen. The three defaults are rules
# as published, not settings picked by a sweep.
PAPER_ENABLED: bool = _env_bool("PAPER_ENABLED", True)
PAPER_RULES: list[str] = [
    s.strip() for s in _env_str(
        "PAPER_RULES", "rules/ema9_21_rsi.txt@M15, rules/vembit/macd_rsi.txt@H1, rules/pjwins_as_vembit_wrote.txt@M15").split(",")
    if s.strip()
]
PAPER_COST: float = _env_float("PAPER_COST", 0.30)             # price difference per round trip, the rule lab's unit
PAPER_NOTIFY: bool = _env_bool("PAPER_NOTIFY", False)          # true = a Telegram note (owner only) at every paper open and close

# News --------------------------------------------------------------------------
BENZINGA_API_KEY: str = _env_str("BENZINGA_API_KEY", "")
NEWS_LOOKBACK_HOURS: int = _env_int("NEWS_LOOKBACK_HOURS", 48)

# Paths -------------------------------------------------------------------------
OUTPUT_DIR: Path = PROJECT_ROOT / _env_str("OUTPUT_DIR", "output")
DATA_DIR: Path = PROJECT_ROOT / "data"

# Networking --------------------------------------------------------------------
HTTP_TIMEOUT = 30
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
