#!/usr/bin/env python
"""Checks the two-sided Trend-join signals (TREND_SIDES = long | short | both).

    python check_trend_sides.py
    python check_trend_sides.py --only=by_hand,both,reasons,requests,groups     the quick parts

1. unchanged: with TREND_SIDES=long the code must do exactly what it did before there were two
   sides. The code of commit BASE is read from git into a temp folder and run next to the new code
   on thousands of random checks over many days: the same flags and plan for every quote, the same
   alert texts in both styles and both languages, the same records, results log and chart rows,
   the same reason when there is no signal.
2. mirror: the sell side must be the buy side upside down. Every random market is run twice: as it
   is with TREND_SIDES=long, and reflected (price -> C - price, highs and lows swapped) with
   TREND_SIDES=short. All prices are sixty-fourths, so the reflection is exact, and after every
   check the two records must match digit for digit. Many checks are put exactly on a level (the
   stop, the partial level, yesterday's level), so "at or beyond" and "beyond" are told apart.
3. by hand: one sell signal followed through its whole life with every number worked out here,
   one stopped at a loss, one that weakens, one that runs out of days, and the texts of the alerts.
4. both: the 200-day average picks the side each day; a signal is followed on its own side when
   the trend turns; one new signal per symbol per day whatever the side.
5. reasons: the first rule a quote fails, for each side, and the day-high / day-low tolerance.
6. requests: what the confirm button writes for the EA (side, lots, stop, target) and what the risk
   gate asks the terminal for, on a stand-in terminal; a sell is the mirror of a buy.
7. groups: sell-side alerts go to the owner only unless GROUP_SELL_ALERTS is on, buy alerts go where
   they always went, and the daily note for the groups speaks of the sides the groups are sent.

Nothing here reads MT5, Telegram, the network or the real data folder. Exit code 1 when anything differs.
"""
from __future__ import annotations

import os
import sys

# Fixed settings, put in place before the bot's config is imported (a value in .env does not replace
# one that is already set). Some of them are bound when the code is imported, so a second set runs
# in a process of its own.
SETTINGS = {
    "A": {"STOP_ATR_MULT": "1.0", "PARTIAL_R": "1.0", "TRAIL_ATR_MULT": "2.0", "TRAIL_NOTIFY_ATR": "0.5", "MAX_HOLD_DAYS": "10",
          "ADX_MIN": "20", "HOD_TOLERANCE_PCT": "0.25"},
    "B": {"STOP_ATR_MULT": "1.5", "PARTIAL_R": "0.5", "TRAIL_ATR_MULT": "3.0", "TRAIL_NOTIFY_ATR": "0.25", "MAX_HOLD_DAYS": "4",
          "ADX_MIN": "0", "HOD_TOLERANCE_PCT": "0"},
}
WHICH = "B" if "--settings-b" in sys.argv else "A"
SCALE = float(os.environ.get("TREND_CHECK_SCALE", "1"))            # < 1: fewer random markets, and no second settings pass
ONLY = next((a.split("=", 1)[1].split(",") for a in sys.argv[1:] if a.startswith("--only=")), [])     # e.g. --only=by_hand,both
os.environ.update(SETTINGS[WHICH])
os.environ.update({"LEVEL_NOTICE": "false",              # the owner's level notes came later: check_level_notice.py
                   "MAX_OPEN_SIGNALS": "1",              # one signal at a time, as at BASE; several at once: check_open_signals.py
                   "CONFIRM_MAX_AGE_MIN": "25", "CONFIRM_MAX_DRIFT_R": "0.4", "TREND_SIDES": "long", "ALERT_STYLE": "compact", "STALE_QUOTE_MIN": "30", "SPECIAL_DATA_SOURCE": "mt5",
                   "EA_BRIDGE_ENABLED": "false", "ATR_PERIOD": "14", "EA_RISK_PCT": "1.0", "EA_TP_R": "1.0"})

import importlib  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import random  # noqa: E402
import subprocess  # noqa: E402
import tarfile  # noqa: E402
import traceback  # noqa: E402
import tempfile  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from pathlib import Path  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

ROOT = Path(__file__).parent
BASE = "c6e791c460e2065581e0195cc15f692801d06426"       # the last commit with the buy side only
ET = ZoneInfo("America/New_York")
SYM = "XAUUSD"
C = 8192.0                                               # the mirror: price -> C - price
MODULES = ("config", "special", "special_watch", "decision_log", "filters", "mt5_source", "trade_fmt", "telegram_notify", "group_status")
problems: list[str] = []
checked = 0


def expect(label: str, got, want, tol: float = 1e-9) -> None:
    global checked
    checked += 1
    if isinstance(want, float) and isinstance(got, (int, float)) and not isinstance(got, bool):
        ok = math.isclose(float(got), want, rel_tol=tol, abs_tol=tol)
    else:
        ok = got == want
    if not ok and len(problems) < 60:
        problems.append(f"{label}: got {got!r}, expected {want!r}")


def tally(label: str, bad: list) -> None:
    """One check for a whole run of comparisons: the first few that differ are shown."""
    global checked
    checked += 1
    if bad:
        problems.append(f"{label}: {len(bad)} differ, e.g. {bad[0]}")


# The two copies of the code ---------------------------------------------------------------------
def load_new() -> dict:
    return {name: importlib.import_module(f"premarket_scanner.{name}") for name in MODULES}


def load_before(tmp: Path) -> dict | None:
    """The package as it was at BASE, importable as ``ps_before`` (None when git cannot give it)."""
    try:
        data = subprocess.run(["git", "archive", "--format=tar", BASE, "premarket_scanner"], cwd=ROOT, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(tmp, filter="data")
    (tmp / "premarket_scanner").rename(tmp / "ps_before")
    sys.path.insert(0, str(tmp))
    return {name: importlib.import_module(f"ps_before.{name}") for name in MODULES}


class World:
    """One copy of the code with its own data folder, fed quotes by hand."""

    def __init__(self, mods: dict, folder: Path, sides: str | None = None) -> None:
        self.m, self.folder, self.sides = mods, folder, sides
        folder.mkdir(parents=True, exist_ok=True)
        self.state_path = folder / "state.json"
        self.rows: dict = {}
        self.hold: str | None = None
        self.sent: list[tuple] = []                  # what a check with send=True handed to Telegram: (text, to whom)
        self.group_alerts = "new,exit,trail,weakened,held"

    def _wire(self) -> None:
        cfg = self.m["config"]
        cfg.DATA_DIR, cfg.OUTPUT_DIR = self.folder / "data", self.folder / "output"
        cfg.SPECIAL_DATA_SOURCE, cfg.EA_BRIDGE_ENABLED = "mt5", False
        cfg.GROUP_ALERTS = self.group_alerts
        tg = self.m["telegram_notify"]
        tg.extra_chat_ids = lambda: ["a group"]
        tg.send_message = lambda text, admin_only=False, extras_only=False, reply_markup=None: self.sent.append(
            (text, "owner" if admin_only else "groups" if extras_only else "everyone")) or True
        if self.sides is not None:
            cfg.TREND_SIDES = self.sides
        self.m["mt5_source"].fetch_rows = lambda symbols: {s: dict(self.rows[s]) for s in symbols if s in self.rows}
        self.m["special"]._fill_from_tradingview = lambda items: []
        self.m["special"]._fill_from_yahoo = lambda items, today: None
        self.m["filters"].check_new_signal = lambda symbol, now: self.hold

    def quote(self, row: dict | None, thai: bool = True):
        self._wire()
        self.rows = {SYM: row} if row else {}
        return self.m["special"].fetch_special([SYM], thai=thai)[0]

    def check(self, now: datetime, row: dict | None, hold: str | None = None, thai: bool = True, send: bool = False):
        self._wire()
        self.rows, self.hold = ({SYM: row} if row else {}), hold
        self.sent = []
        items = self.m["special"].fetch_special([SYM], thai=thai)
        msgs = self.m["special_watch"].run_watch(now=now, send=send, items=items, state_path=self.state_path, thai=thai)
        return items[0], msgs

    def state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except OSError:
            return {}

    def rec(self) -> dict | None:
        return self.state().get(SYM)

    def signals(self) -> int:
        try:
            return int(json.loads((self.folder / "signal_seq.json").read_text(encoding="utf-8"))["last"])
        except (OSError, ValueError, KeyError):
            return 0

    def results(self) -> list[dict]:
        path = self.folder / "signal_results.jsonl"
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


# Markets ------------------------------------------------------------------------------------------
class Market:
    """A random walk with the daily levels the scanner reads, one check at a time."""

    def __init__(self, rng: random.Random, exact: bool) -> None:
        self.rng, self.exact = rng, exact
        self.q = (lambda v: round(v * 64) / 64) if exact else (lambda v: round(v, 2))
        self.t = datetime(2026, 3, 2, 2, 0, tzinfo=ET)                 # a Monday
        self.atr = rng.choice([24.0, 32.0, 40.0, 37.5]) if exact else round(rng.uniform(20, 60), 2)
        self.price = self.q(4096.0 + rng.uniform(-60, 60))
        self.drift = rng.choice([1, 1, 1, -1, 0]) * self.atr * 0.12
        self.sma = self.q(self.price - rng.choice([1, 1, -1]) * rng.uniform(30, 400))
        self.y_close = self.q(self.price - rng.uniform(-10, 10))
        self.y_high = self.q(max(self.price, self.y_close) + rng.uniform(0, 25))
        self.y_low = self.q(min(self.price, self.y_close) - rng.uniform(0, 25))
        self.adx = round(rng.uniform(12, 45), 1)
        self.day = self.t.date()
        self.d_high = self.d_low = self.price

    def step(self, force: float | None = None) -> tuple[datetime, dict | None, str | None]:
        rng = self.rng
        self.t += timedelta(minutes=rng.choice([5, 5, 10, 30, 60, 240, 600, 900]))
        while self.t.weekday() >= 5:
            self.t += timedelta(hours=6)
        if self.t.date() != self.day:
            self.y_high, self.y_low, self.y_close = self.d_high, self.d_low, self.price
            self.day, self.d_high, self.d_low = self.t.date(), None, None
            if rng.random() < 0.15:
                self.adx = None if rng.random() < 0.2 else round(rng.uniform(12, 45), 1)
            if rng.random() < 0.06:
                self.sma = self.q(self.sma + rng.choice([-1, 1]) * rng.uniform(100, 600))
            if rng.random() < 0.30:
                self.drift = rng.choice([1, 1, -1, 0]) * self.atr * 0.12
        self.price = force if force is not None else self.q(max(200.0, self.price + self.drift + rng.gauss(0, self.atr * 0.15)))
        self.d_high = self.price if self.d_high is None else max(self.d_high, self.price)
        self.d_low = self.price if self.d_low is None else min(self.d_low, self.price)
        if force is None and rng.random() < 0.03:
            return self.t, None, None                                   # the terminal has no quote
        stale = force is None and rng.random() < 0.04
        row = {"price": self.price, "day_high": self.d_high, "day_low": self.d_low, "change_pct": None,
               "yesterday_high": self.y_high, "yesterday_low": self.y_low, "yesterday_close": self.y_close,
               "sma200": self.sma, "atr": self.atr if rng.random() > 0.02 or force is not None else None, "adx": self.adx,
               "currency": "USD", "digits": 2, "quote_time": self.t - timedelta(minutes=45 if stale else 0)}
        hold = "อยู่นอกช่วงเวลาที่รับสัญญาณ" if force is None and rng.random() < 0.04 else None
        return self.t, row, hold


def mirrored(row: dict | None) -> dict | None:
    if row is None:
        return None
    out = dict(row)
    out.update(price=C - row["price"], day_high=C - row["day_low"], day_low=C - row["day_high"],
               yesterday_high=C - row["yesterday_low"], yesterday_low=C - row["yesterday_high"],
               yesterday_close=C - row["yesterday_close"], sma200=C - row["sma200"])
    return out


FLAGS = ("above_yesterday_high", "at_high_of_day", "uptrend", "trend_strong", "signal")
PLAN = ("entry", "stop", "target", "atr", "risk_pct", "reward_pct", "breakout_level", "trail_atr_mult", "partial_r", "max_hold_days")


def plan_of(it) -> tuple | None:
    return None if it.plan is None else tuple(getattr(it.plan, k) for k in PLAN)


# 1. Unchanged -----------------------------------------------------------------------------------
def check_unchanged(new: dict, tmp: Path) -> str:
    before = load_before(tmp / "before")
    if before is None:
        global checked
        checked += 1
        problems.append(f"unchanged: git could not give the code of {BASE[:7]}; this part did not run")
        return "no git"
    rng = random.Random(20261201)
    bad = {k: [] for k in ("flags", "plan", "texts", "record", "results", "chart", "reason", "version", "sent")}
    quotes = signals = closed = handed = 0
    for n in range(max(14, int(140 * SCALE))):
        a = World(before, tmp / f"u{n}" / "before")
        b = World(new, tmp / f"u{n}" / "new", sides="long")
        style, thai = ("compact", "detailed")[n % 2], (n // 2) % 2 == 0
        market = Market(rng, exact=False)
        if n % 7 == 3:                      # a record written by the watcher of before the trailing exit
            old = {SYM: {"symbol": SYM, "name": "ทองคำสปอต", "entry": market.price, "stop": round(market.price - market.atr, 2),
                         "date": market.t.date().isoformat(), "triggered_at": market.t.isoformat(timespec="seconds"),
                         "status": "active", "last_price": market.price, "breakout_level": market.y_high, "currency": "USD"}}
            for w in (a, b):
                w.state_path.write_text(json.dumps(old), encoding="utf-8")
        force = None
        for _ in range(70):
            now, row, hold = market.step(force)
            for w in (a, b):
                w.m["config"].ALERT_STYLE = style
            ia, ma = a.check(now, row, hold, thai, send=n % 3 == 0)
            ib, mb = b.check(now, row, hold, thai, send=n % 3 == 0)
            quotes += 1
            handed += len(b.sent)
            if a.sent != b.sent:
                bad["sent"].append(f"market {n} at {now:%m-%d %H:%M}: {a.sent!r} / {b.sent!r}"[:500])
            where = f"market {n} at {now:%m-%d %H:%M}"
            if tuple(getattr(ia, k) for k in FLAGS) != tuple(getattr(ib, k) for k in FLAGS):
                bad["flags"].append(where)
            if plan_of(ia) != plan_of(ib):
                bad["plan"].append(where)
            if ma != mb:
                bad["texts"].append(f"{where}: {ma!r} / {mb!r}"[:400])
            ra, rb = a.state(), b.state()
            if set(ra) != set(rb) or any(any(rb[k].get(f) != v for f, v in ra[k].items()) or set(rb[k]) - set(ra[k]) - {"side"} for k in ra):
                bad["record"].append(where)
            if a.results() != b.results():
                bad["results"].append(where)
            if quotes % 5 == 0:
                ca = a.m["special_watch"].chart_rows(a.m["special_watch"].load_state(a.state_path), now, a.folder / "signal_results.jsonl")
                cb = b.m["special_watch"].chart_rows(b.m["special_watch"].load_state(b.state_path), now, b.folder / "signal_results.jsonl")
                if ca != cb:
                    bad["chart"].append(where)
            if a.m["decision_log"].rule_decision(ia) != b.m["decision_log"].rule_decision(ib):
                bad["reason"].append(f"{where}: {a.m['decision_log'].rule_decision(ia)} / {b.m['decision_log'].rule_decision(ib)}"[:400])
            if a.m["decision_log"].strategy_version() != b.m["decision_log"].strategy_version():
                bad["version"].append(where)
            # now and then put the next price exactly on a level of the record being followed
            force, rec = None, rb.get(SYM)
            if rec is not None and rec.get("status") in ("active", "weakened", "partial") and "highest" in rec and rng.random() < 0.4:
                force = round(rng.choice([rec["stop"], rec["partial_level"], rec["breakout_level"],
                                          rec["highest"] - rec["trail_atr_mult"] * rec["atr"]]), 2)
        signals += b.signals()
        closed += len(b.results())
        if a.signals() != b.signals():
            bad["record"].append(f"market {n}: {a.signals()} signals before, {b.signals()} now")
    for name, rows in bad.items():
        tally(f"unchanged, buy side only: {name}", rows)
    expect("unchanged: the markets did give signals to compare, most of them closed, and alerts were handed to Telegram",
           (signals >= 150 * SCALE, closed >= 100 * SCALE, handed >= 150 * SCALE), (True, True, True))
    # a quote nobody has put a side on reads as before
    cls = new["special"].SpecialItem
    new["config"].TREND_SIDES = "long"
    for kw in ({"uptrend": False, "yesterday_close": 3600.0, "sma200": 4366.0}, {"uptrend": True, "trend_strong": False, "adx": 12.0},
               {"uptrend": True, "trend_strong": True, "above_yesterday_high": False, "price": 4000.0, "yesterday_high": 4010.0},
               {"uptrend": True, "trend_strong": True, "above_yesterday_high": True, "at_high_of_day": False, "price": 4000.0, "day_high": 4020.0}):
        expect(f"unchanged: a quote built by hand ({sorted(kw)[0]})", new["decision_log"].rule_decision(cls(symbol=SYM, name="x", **kw)),
               before["decision_log"].rule_decision(before["special"].SpecialItem(symbol=SYM, name="x", **kw)))
    return f"{quotes} checks against the code of {BASE[:7]}, {signals} signals, {closed} closed"


# 2. Mirror --------------------------------------------------------------------------------------
PRICES = ("entry", "initial_stop", "stop", "last_notified_stop", "partial_level", "partial_price", "breakout_level",
          "yesterday_close", "sma200", "last_price", "exit_price")
SAME = ("symbol", "name", "currency", "date", "triggered_at", "partial_r", "partial_taken", "partial_at", "trail_atr_mult",
        "atr", "risk", "max_hold_days", "expires_on", "status", "updated_at", "closed_at", "result_r", "no")
CODES = {"downtrend": "uptrend", "no_breakout": "no_breakdown", "not_at_high": "not_at_low", "weak_trend": "weak_trend", "no_plan": "no_plan"}


def reflect(rec: dict) -> dict:
    """A buy record as the sell record it must correspond to."""
    out = {k: rec.get(k) for k in SAME}
    out.update({k: (None if rec.get(k) is None else C - rec[k]) for k in PRICES if k in rec})
    out["lowest"] = C - rec["highest"]
    out["side"] = "sell"
    return out


def check_mirror(new: dict, tmp: Path) -> str:
    cfg = new["config"]
    tolerance, cfg.HOD_TOLERANCE_PCT = cfg.HOD_TOLERANCE_PCT, 0.0          # a percentage of the level is not a mirror image
    rng = random.Random(77 if WHICH == "A" else 78)
    bad = {k: [] for k in ("record", "count", "signal", "plan", "reason", "badge", "results")}
    quotes = signals = ties = closed = 0
    try:
        for n in range(max(16, int(160 * SCALE))):
            up = World(new, tmp / f"m{n}" / "long", sides="long")
            down = World(new, tmp / f"m{n}" / "short", sides="short")
            market = Market(rng, exact=True)
            style, thai = ("compact", "detailed")[n % 2], (n // 2) % 2 == 0
            cfg.ALERT_STYLE = style
            force = None
            for _ in range(80):
                now, row, hold = market.step(force)
                ties += force is not None
                iu, mu = up.check(now, row, hold, thai)
                idn, md = down.check(now, mirrored(row), hold, thai)
                quotes += 1
                where = f"market {n} at {now:%m-%d %H:%M}"
                ru, rd = up.rec(), down.rec()
                if (ru is None) != (rd is None) or (ru is not None and "entry" in ru and
                                                    ({k: rd.get(k) for k in reflect(ru)} != reflect(ru) or "highest" in rd or "lowest" in ru)):
                    bad["record"].append(f"{where}: {ru} / {rd}"[:600])
                if len(mu) != len(md):
                    bad["count"].append(f"{where}: {mu} / {md}"[:500])
                if iu.signal != idn.signal or (iu.side, idn.side) != ("buy", "sell"):
                    bad["signal"].append(where)
                pu, pd_ = iu.plan, idn.plan
                if (pu is None) != (pd_ is None) or (pu is not None and (
                        (C - pu.entry, C - pu.stop, C - pu.target, C - pu.breakout_level, pu.atr, "sell") !=
                        (pd_.entry, pd_.stop, pd_.target, pd_.breakout_level, pd_.atr, pd_.side))):
                    bad["plan"].append(where)
                cfg.TREND_SIDES = "long"
                cu = new["decision_log"].rule_decision(iu)[0]
                cfg.TREND_SIDES = "short"
                cd = new["decision_log"].rule_decision(idn)[0]
                if CODES.get(cu) != cd:
                    bad["reason"].append(f"{where}: {cu} / {cd}")
                for x, y in zip(mu, md):
                    if ("🟢 BUY" in x) != ("🔴 SELL" in y) or "🔴 SELL" in x or "🟢 BUY" in y:
                        bad["badge"].append(f"{where}: {x!r} / {y!r}"[:400])
                # now and then put the next price exactly on a level of the record being followed
                force = None
                if ru is not None and ru.get("status") in ("active", "weakened", "partial") and rng.random() < 0.5:
                    level = rng.choice([ru["stop"], ru["partial_level"], ru["breakout_level"], ru["highest"] - ru["trail_atr_mult"] * ru["atr"]])
                    if 200.0 < level < C - 200.0:
                        force = level
            a, b = up.results(), down.results()
            closed += len(b)
            signals += down.signals()
            if up.signals() != down.signals():
                bad["count"].append(f"market {n}: {up.signals()} buy signals, {down.signals()} sell signals")
            if [(r["status"], r["result_r"], r["partial_taken"], r["closed_at"], r["no"]) for r in a] != \
                    [(r["status"], r["result_r"], r["partial_taken"], r["closed_at"], r["no"]) for r in b] or \
                    any(r["side"] != "buy" for r in a) or any(r["side"] != "sell" for r in b):
                bad["results"].append(f"market {n}")
    finally:
        cfg.HOD_TOLERANCE_PCT = tolerance
    for name, rows in bad.items():
        tally(f"mirror: {name}", rows)
    expect("mirror: enough sell signals, closed signals and prices put on a level", (signals >= 150 * SCALE, closed >= 100 * SCALE, ties >= 400 * SCALE), (True, True, True))
    return f"{quotes} mirrored checks, {signals} sell signals, {closed} closed, {ties} prices on a level"


# 3. By hand ---------------------------------------------------------------------------------------
T0 = datetime(2026, 3, 2, 10, 0, tzinfo=ET)            # a Monday, 10:00 New York = 22:00 Bangkok


def quote(price: float, at: datetime, **over) -> dict:
    """Gold in a downtrend: yesterday 4,010 to 4,060, closed 4,020, the 200-day average 4,300, ATR 40, ADX 30."""
    row = {"price": price, "day_high": 4030.0, "day_low": min(price, 4000.0), "change_pct": None, "yesterday_high": 4060.0,
           "yesterday_low": 4010.0, "yesterday_close": 4020.0, "sma200": 4300.0, "atr": 40.0, "adx": 30.0,
           "currency": "USD", "digits": 2, "quote_time": at}
    row.update(over)
    return row


def check_by_hand(new: dict, tmp: Path) -> str:
    cfg = new["config"]
    cfg.ALERT_STYLE = "compact"
    w = World(new, tmp / "winner", sides="short")
    at = lambda k: T0 + timedelta(minutes=5 * k)                       # noqa: E731
    # the price is under yesterday's low at the low of the day, in a downtrend with ADX 30: a sell at 4,000
    it, msgs = w.check(at(0), quote(4000.0, at(0)))
    rec = w.rec()
    expect("sell: the quote signals on the sell side", (it.side, it.signal, it.below_yesterday_low, it.at_low_of_day, it.downtrend), ("sell", True, True, True, True))
    expect("sell: entry, stop one ATR above, half off 1R below, risk, lowest", [rec["entry"], rec["initial_stop"], rec["stop"], rec["partial_level"], rec["risk"], rec["lowest"]],
           [4000.0, 4040.0, 4040.0, 3960.0, 40.0, 4000.0])
    expect("sell: side, status, level it broke, last day, no 'highest'", (rec["side"], rec["status"], rec["breakout_level"], rec["expires_on"], "highest" in rec),
           ("sell", "active", 4010.0, "2026-03-16", False))
    expect("sell: the alert", msgs, ["🔔 #1 XAUUSD 🔴 SELL | ทองคำสปอต\n➡️ เข้า 4,000.00\n🔻 TP1 3,960.00 (+1R ปิดครึ่ง)\n🔺 SL 4,040.00 (-1R)\n"
                                    "ที่เหลือเลื่อน SL ตามราคา | ปิดไม่เกิน 16/03\nข้อมูลอัตโนมัติ ไม่ใช่คำแนะนำการลงทุน"])
    # 3,990: the lowest is 3,990, two ATR above it is 4,070, so the stop stays at 4,040; nothing to say
    _, msgs = w.check(at(1), quote(3990.0, at(1)))
    expect("sell: a lower price that moves nothing", (msgs, w.rec()["stop"], w.rec()["lowest"], w.rec()["status"]), ([], 4040.0, 3990.0, "active"))
    # 3,960 is exactly the partial level: half is taken; the trail (3,960 + 80) is the old stop
    _, msgs = w.check(at(2), quote(3960.0, at(2)))
    expect("sell: half off exactly at the level", (msgs, w.rec()["status"], w.rec()["partial_taken"], w.rec()["partial_price"], w.rec()["stop"]),
           (["✅ #1 XAUUSD TP1 +1R | ปิดครึ่งที่ 3,960.00 ที่เหลือถือต่อ 🔺 SL 4,040.00"], "partial", True, 3960.0, 4040.0))
    # 3,940: the stop comes down to 4,020, half an ATR lower than the one last told: an alert, still 0.5R at risk
    _, msgs = w.check(at(3), quote(3940.0, at(3)))
    expect("sell: the stop is lowered and said so", (msgs, w.rec()["stop"]), (["🔽 #1 XAUUSD เลื่อน 🔺 SL → 4,020.00 (ความเสี่ยงเหลือ -0.50R)"], 4020.0))
    # 3,900: the stop is 3,980, below the entry: half an R locked in
    _, msgs = w.check(at(4), quote(3900.0, at(4)))
    expect("sell: the stop passes the entry", (msgs, w.rec()["stop"], w.rec()["lowest"]), (["🔽 #1 XAUUSD เลื่อน 🔺 SL → 3,980.00 (ล็อกกำไร +0.50R)"], 3980.0, 3900.0))
    # 3,950 moves nothing: a stop is never raised again
    _, msgs = w.check(at(5), quote(3950.0, at(5)))
    expect("sell: a bounce does not raise the stop", (msgs, w.rec()["stop"], w.rec()["lowest"]), ([], 3980.0, 3900.0))
    # back up to exactly 3,980: stopped there. Half made 1R, half made 20 of 40: 0.75R
    _, msgs = w.check(at(6), quote(3980.0, at(6)))
    rec = w.rec()
    expect("sell: stopped exactly on the stop, the result", (rec["status"], rec["exit_price"], rec["result_r"]), ("stopped", 3980.0, 0.75))
    expect("sell: the closing alert", msgs, ["✅ #1 XAUUSD 🔴 SELL WIN +0.75R\n⬅️ ออก 3,980.00 (SL เลื่อนตาม) | เข้า 4,000.00 | ถือ ไม่ถึงวัน\n"
                                            "📊 30 วันล่าสุด: 1 WIN 0 LOSS | รวม +0.8R"])
    expect("sell: the results log", [(r["side"], r["status"], r["result_r"], r["partial_taken"], r["no"]) for r in w.results()], [("sell", "stopped", 0.75, True, 1)])
    chart = new["special_watch"].chart_rows(new["special_watch"].load_state(w.state_path), at(7), w.folder / "signal_results.jsonl")
    expect("sell: the row for the chart", [(r["side"], r["entry"], r["sl_initial"], r["sl"], r["tp1"], r["tp1_hit"], r["result_r"]) for r in chart],
           [("SELL", "4000", "4040", "3980", "3960", 1, "0.75")])
    # the same day: one signal a day, whatever the side
    it, msgs = w.check(at(8), quote(3895.0, at(8), day_low=3895.0))
    expect("sell: no second signal on the day", (it.signal, msgs), (True, []))

    # stopped at a loss: straight up to the stop
    lose = World(new, tmp / "loser", sides="short")
    lose.check(at(0), quote(4000.0, at(0)))
    _, msgs = lose.check(at(1), quote(4041.0, at(1)))
    expect("sell: a loss of 1R", (lose.rec()["status"], lose.rec()["exit_price"], lose.rec()["result_r"]), ("stopped", 4040.0, -1.0))
    expect("sell: the loss alert", msgs[0].splitlines()[:2], ["❌ #1 XAUUSD 🔴 SELL LOSS -1.00R", "⬅️ ออก 4,040.00 (SL) | เข้า 4,000.00 | ถือ ไม่ถึงวัน"])

    # weakened: the price comes back above yesterday's low before the partial; said once
    weak = World(new, tmp / "weak", sides="short")
    weak.check(at(0), quote(4000.0, at(0)))
    _, msgs = weak.check(at(1), quote(4010.0, at(1)))
    expect("sell: exactly on yesterday's low is not yet back above it", (msgs, weak.rec()["status"]), ([], "active"))
    _, msgs = weak.check(at(2), quote(4015.0, at(2)))
    expect("sell: back above yesterday's low", (msgs, weak.rec()["status"]),
           (["⚠️ #1 XAUUSD ราคา 4,015.00 กลับขึ้นเหนือจุดที่หลุด 4,010.00 สัญญาณอ่อนลง | 🔺 SL ยัง 4,040.00"], "weakened"))
    _, msgs = weak.check(at(3), quote(4020.0, at(3)))
    expect("sell: said once", (msgs, weak.rec()["status"]), ([], "weakened"))

    # runs out of days: ten trading days after 2 March is 16 March; on the 17th the rest is closed at the market
    late = World(new, tmp / "late", sides="short")
    late.check(at(0), quote(4000.0, at(0)))
    on16, on17 = datetime(2026, 3, 16, 10, 0, tzinfo=ET), datetime(2026, 3, 17, 10, 0, tzinfo=ET)
    _, msgs = late.check(on16, quote(3990.0, on16))
    expect("sell: still followed on the last day", (msgs, late.rec()["status"]), ([], "active"))
    _, msgs = late.check(on17, quote(3990.0, on17))
    expect("sell: closed when the days are up, 10 of 40 made", (late.rec()["status"], late.rec()["exit_price"], late.rec()["result_r"]), ("expired", 3990.0, 0.25))
    expect("sell: the expiry alert", msgs[0].splitlines()[:2], ["✅ #1 XAUUSD 🔴 SELL WIN +0.25R", "⬅️ ออก 3,990.00 (ครบ 10 วันทำการ) | เข้า 4,000.00 | ถือ 14 วัน"])       # 15 days less the hour the clocks went forward on 8 March

    # the longer wording, Thai and English
    cfg.ALERT_STYLE = "detailed"
    long_th = World(new, tmp / "detailed_th", sides="short")
    _, msgs = long_th.check(at(0), quote(4000.0, at(0)))
    expect("sell, detailed: the alert", msgs, ["🔔 สัญญาณใหม่ 🔴 SELL: ทองคำสปอต (XAUUSD) 22:00 น. ไทย\n"
                                              "➡️ เข้า $4,000 | 🔺 ตัดขาดทุน $4,040 (+1.00%) | 🔻 T/P $3,960 (+1R ปิดครึ่ง)\n"
                                              "ที่เหลือเลื่อนตัดขาดทุนตามราคา (ห่าง 2 ATR ≈ $80.00) ถือไม่เกิน 10 วันทำการ (ถึง 16/03)\n"
                                              "เหตุผล: หลุดจุดต่ำสุดเมื่อวาน $4,010 ที่จุดต่ำสุดของวัน แนวโน้มระยะยาวขาลง\n"
                                              "ข้อมูลอัตโนมัติเพื่อประกอบการตัดสินใจ ไม่ใช่คำแนะนำการลงทุน"])
    long_th.check(at(1), quote(3960.0, at(1)))
    _, msgs = long_th.check(at(2), quote(3900.0, at(2)))
    expect("sell, detailed: the stop is lowered", msgs, ["🔽 ทองคำสปอต (XAUUSD) 🔺 ตัดขาดทุนเลื่อนลงเป็น $3,980 (ต่ำสุด $3,900) ล็อกกำไร +0.50R"])
    _, msgs = long_th.check(at(3), quote(3985.0, at(3)))
    expect("sell, detailed: stopped", msgs[0].startswith("⛔ ⬅️ ออกที่ตัดขาดทุน: ทองคำสปอต (XAUUSD) $3,985 ถึงจุดตัดขาดทุนที่เลื่อนตาม $3,980 ปิดไม้ที่เหลือ | ผลรวม +0.75R"), True)
    en = World(new, tmp / "detailed_en", sides="short")
    _, msgs = en.check(at(0), quote(4000.0, at(0)), thai=False)
    expect("sell, English: the alert names the short side and its reasons",
           ("Trend-join Short signal" in msgs[0], "above the lowest price" in msgs[0], "below yesterday's low $4,010, at the low of day" in msgs[0],
            "y-close $4,020 < SMA200 $4,300" in msgs[0], "🔺 stop $4,040 (+1.00%" in msgs[0]), (True, True, True, True, True))
    _, msgs = en.check(at(1), quote(4041.0, at(1)), thai=False)
    expect("sell, English: stopped reads '>= stop'", "$4,041 >= stop $4,040" in msgs[0], True)
    cfg.ALERT_STYLE = "compact"

    # held back by the time and news filter: said once with the sell badge, and no record
    held = World(new, tmp / "held", sides="short")
    _, msgs = held.check(at(0), quote(4000.0, at(0)), hold="อยู่นอกช่วงเวลา")
    expect("sell: a signal the filter holds back", (msgs, held.rec()), (["⏸ XAUUSD 🔴 SELL ยังไม่นับ: อยู่นอกช่วงเวลา"], None))
    return "a sell followed to its exit by hand: +0.75R, -1R, weakened, expired +0.25R"


# 4. Both sides ---------------------------------------------------------------------------------------
def check_both(new: dict, tmp: Path) -> str:
    cfg = new["config"]
    cfg.ALERT_STYLE = "compact"
    at = lambda k: T0 + timedelta(minutes=5 * k)                       # noqa: E731
    up = dict(yesterday_high=4060.0, yesterday_low=4010.0, yesterday_close=4050.0, sma200=3800.0, day_high=4070.0, day_low=4040.0)
    both = World(new, tmp / "both_up", sides="both")
    only = World(new, tmp / "long_up", sides="long")
    ib, mb = both.check(at(0), quote(4070.0, at(0), **up))
    io, mo = only.check(at(0), quote(4070.0, at(0), **up))
    drop = lambda r: {k: v for k, v in r.items() if k != "strategy_version"}        # noqa: E731
    expect("both, above the average: the buy side, and the same signal as buy-only", (ib.side, mb, drop(both.rec())), ("buy", mo, drop(only.rec())))
    expect("both: the record says which rules it came from", (both.rec()["strategy_version"].split(" v3")[0], only.rec()["strategy_version"].split(" v3")[0]),
           ("trend-join-both", "trend-join-long"))
    # the trend turns while the buy is followed: it is still a buy, and no sell is issued on top of it
    down = quote(4000.0, at(1))
    ib, mb = both.check(at(1), down)
    rec = both.rec()
    expect("both: the trend turns, the quote now reads as a sell setup", (ib.side, ib.signal), ("sell", True))
    expect("both: the buy being followed is stopped as a buy, at its own stop, and no sell is issued on top of it",
           (rec["side"], rec["status"], rec["exit_price"], rec["result_r"], len(mb), "🟢 BUY LOSS -1.00R" in mb[0]), ("buy", "stopped", 4030.0, -1.0, 1, True))
    _, mb = both.check(at(2), quote(3995.0, at(2), day_low=3995.0))
    expect("both: no sell on the day the buy was issued", (mb, both.rec()["side"]), ([], "buy"))
    nxt = T0 + timedelta(days=1)
    ib, mb = both.check(nxt, quote(3990.0, nxt, day_low=3990.0))
    expect("both: the next day the sell side signals", (both.rec()["side"], both.rec()["no"], both.rec()["entry"], both.rec()["stop"], "🔴 SELL" in mb[0]),
           ("sell", 2, 3990.0, 4030.0, True))

    sell_both = World(new, tmp / "both_down", sides="both")
    sell_only = World(new, tmp / "short_down", sides="short")
    _, m1 = sell_both.check(at(0), quote(4000.0, at(0)))
    _, m2 = sell_only.check(at(0), quote(4000.0, at(0)))
    expect("both, below the average: the same signal as sell-only", (m1, drop(sell_both.rec())), (m2, drop(sell_only.rec())))

    # one side only, on the wrong side of the average: nothing
    wrong = World(new, tmp / "long_down", sides="long")
    it, msgs = wrong.check(at(0), quote(4000.0, at(0)))
    expect("buy-only below the average: no signal, and the side read is the buy side", (it.side, it.signal, msgs, wrong.rec()), ("buy", False, [], None))
    wrong = World(new, tmp / "short_up", sides="short")
    it, msgs = wrong.check(at(0), quote(4070.0, at(0), **up))
    expect("sell-only above the average: no signal", (it.side, it.signal, msgs, wrong.rec()), ("sell", False, [], None))

    # no 200-day average: with both sides on there is no side to read
    none = World(new, tmp / "both_none", sides="both")
    it, msgs = none.check(at(0), quote(4000.0, at(0), sma200=None))
    expect("both, no average: no side, no signal", (it.side, it.signal, msgs, new["decision_log"].rule_decision(it)[0]), (None, False, [], "no_trend"))
    it = none.quote(quote(4000.0, at(0), sma200=4020.0))
    expect("both, yesterday's close exactly on the average: no side", (it.side, it.uptrend, it.downtrend, new["decision_log"].rule_decision(it)[0]), (None, False, False, "no_trend"))
    cfg.TREND_SIDES = "nonsense"
    expect("a setting that is not long, short or both reads as buy only", new["special"].allowed_sides(), ("buy",))
    return "the 200-day average picks the side; a signal keeps its own side when the trend turns"


# 5. Reasons -------------------------------------------------------------------------------------------
def check_reasons(new: dict, tmp: Path) -> str:
    at = T0
    w = World(new, tmp / "reasons", sides="short")
    why = lambda **over: new["decision_log"].rule_decision(w.quote(quote(over.pop("price", 4000.0), at, **over)))    # noqa: E731
    expect("sell: not below the average", why(yesterday_close=4350.0),
           ("uptrend", "ราคาปิดเมื่อวาน 4,350.00 ไม่ได้อยู่ใต้ SMA200 4,300.00 (+1.2%) ฝั่งขายเข้าเฉพาะขาลง"))
    expect("sell: no average", why(sma200=None), ("uptrend", "ยังไม่มีค่า SMA200 จึงยืนยันแนวโน้มขาลงไม่ได้"))
    expect("sell: a weak trend", why(adx=12.0), ("weak_trend", "ADX รายวัน 12.0 ต่ำกว่า 20 แนวโน้มยังไม่แรงพอ การหลุดในตลาดแกว่งตัวมักหลอก จึงไม่เข้า"))
    expect("sell: no ADX", why(adx=None)[0], "weak_trend")
    expect("sell: not below yesterday's low", why(price=4025.0), ("no_breakdown", "ราคา 4,025.00 ยังไม่หลุด Low เมื่อวาน 4,010.00 (ขาดอีก 15.0000)"))
    expect("sell: exactly on yesterday's low is not below it", why(price=4010.0)[0], "no_breakdown")
    expect("sell: off the low of the day", why(price=4005.0, day_low=3980.0), ("not_at_low", "หลุด Low เมื่อวานแล้ว แต่ราคา 4,005.00 เด้งจาก Low ของวัน 3,980.00"))
    expect("sell: no ATR", why(atr=None), ("no_plan", "ครบทุกเงื่อนไข แต่ไม่มีค่า ATR สำหรับคำนวณ S/L"))
    # the tolerance at the day's low is the buy side's, upside down: 0.25% above a low of 4,000 is 4,010
    cfg = new["config"]
    was, cfg.HOD_TOLERANCE_PCT = cfg.HOD_TOLERANCE_PCT, 0.25
    lows = [w.quote(quote(p, at, yesterday_low=4020.0, day_low=4000.0)).at_low_of_day for p in (4000.0, 4009.99, 4010.0, 4010.01)]
    expect("sell: within a quarter of a percent of the day's low", lows, [True, True, True, False])
    b = World(new, tmp / "reasons_buy", sides="long")
    highs = [b.quote(quote(p, at, day_high=4000.0)).at_high_of_day for p in (4000.0, 3990.01, 3990.0, 3989.99)]
    expect("buy: within a quarter of a percent of the day's high", highs, [True, True, True, False])
    cfg.HOD_TOLERANCE_PCT = 0.0
    lows = [w.quote(quote(p, at, yesterday_low=4020.0, day_low=4000.0)).at_low_of_day for p in (4000.0, 4000.01)]
    expect("sell: with no tolerance only the low itself", lows, [True, False])
    cfg.HOD_TOLERANCE_PCT = was
    cfg.TREND_SIDES = "short"
    bare = new["special"].SpecialItem(symbol=SYM, name="x", downtrend=True, trend_strong=True, below_yesterday_low=False, price=4025.0, yesterday_low=4010.0)
    expect("sell-only: a quote nobody put a side on is read by the sell rules", new["decision_log"].rule_decision(bare)[0], "no_breakdown")
    expect("... and its snapshot says so", new["decision_log"]._snapshot(bare)["side"], "sell")
    labels = new["decision_log"].LABELS_TH
    expect("every reason has a name for the tally", [c for c in ("uptrend", "no_breakdown", "not_at_low", "no_trend", "weak_trend", "no_plan") if c not in labels], [])
    expect("the rule set names its sides", [(s, new["decision_log"].strategy_version().split(" v3")[0]) for s in ("long", "short", "both")
                                             if not setattr(cfg, "TREND_SIDES", s)],
           [("long", "trend-join-long"), ("short", "trend-join-short"), ("both", "trend-join-both")])
    # the plan of a sell whose target would fall to zero or below is no plan
    cfg.TREND_SIDES = "short"
    expect("a sell plan needs a target above zero", new["special"].build_plan(30.0, 40.0, 35.0, "sell"), None)
    return "the first rule a quote fails, for the sell side"


# 6. Requests ------------------------------------------------------------------------------------------
class Obj:
    def __init__(self, **fields) -> None:
        self.__dict__.update(fields)


class Terminal:
    """Just enough of the MetaTrader5 module for the sizing and the risk gate. Gold: 1 lot = 100 ounces.
    Everything asked of it is written down; nothing in it can send an order."""
    ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1

    def __init__(self) -> None:
        self.balance = self.equity = 100_000.0
        self.margin_free = 90_000.0
        self.ask, self.bid, self.spread_points = 4000.3, 4000.0, 30
        self.asked: list[tuple] = []

    def __getattr__(self, name: str):
        raise AttributeError(f"the bot asked the terminal for {name}")

    def terminal_info(self):
        return Obj(connected=True, trade_allowed=True, commondata_path="")

    def account_info(self):
        return Obj(login=1, balance=self.balance, equity=self.equity, margin_free=self.margin_free, currency="USD")

    def symbol_select(self, symbol, on):
        return True

    def symbol_info(self, symbol):
        return Obj(spread=self.spread_points, point=0.01, trade_tick_size=0.01, trade_tick_value=1.0, volume_step=0.01, volume_min=0.01,
                   volume_max=50.0, digits=2, trade_stops_level=0)

    def symbol_info_tick(self, symbol):
        return Obj(ask=self.ask, bid=self.bid, time=0)

    def order_calc_margin(self, kind, symbol, lots, price):
        self.asked.append(("margin", kind, round(lots, 2), price))
        return lots * 100 * price / 100

    def order_calc_profit(self, kind, symbol, volume, opened, closed):
        self.asked.append(("profit", kind, opened, closed))
        return (1 if kind == self.ORDER_TYPE_BUY else -1) * (closed - opened) * 100 * volume

    def positions_get(self):
        return []


def check_requests(new: dict, tmp: Path) -> str:
    import csv

    cfg = new["config"]
    ea_bridge = importlib.import_module("premarket_scanner.ea_bridge")
    risk_gate = importlib.import_module("premarket_scanner.risk_gate")
    journal = importlib.import_module("premarket_scanner.trade_journal")
    commands = importlib.import_module("premarket_scanner.telegram_commands")
    notify = importlib.import_module("premarket_scanner.telegram_notify")
    watch, mt5_source = new["special_watch"], new["mt5_source"]
    term = Terminal()
    cfg.RISK_GATE_ENABLED, cfg.RISK_BUDGET_CHECK = True, True
    cfg.RISK_DAILY_LOSS_PCT, cfg.RISK_MAX_DRAWDOWN_PCT, cfg.RISK_MAX_SPREAD_PCT = 2.0, 8.0, 10.0
    cfg.RISK_MAX_OPEN, cfg.RISK_LOSS_STREAK, cfg.RISK_COOLDOWN_MIN, cfg.EA_REQUEST_MAX_AGE_MIN = 3, 3, 60, 15
    cfg.EA_RISK_PCT, cfg.EA_TP_R, cfg.EA_BRIDGE_ENABLED = 1.0, 1.0, True
    mt5_source.connect = lambda: True
    mt5_source._mt5 = lambda: term
    ea_bridge.heartbeat_age_seconds = lambda folder=None: 1.0
    journal.load = lambda login: {"login": 1, "deposits": 100_000.0, "trades": {}, "account": {"currency": "USD"}}
    told: list[str] = []
    notify.send_message = lambda text, **kw: told.append(text) or True

    def world(name: str, rec: dict) -> Path:
        folder = tmp / name
        cfg.DATA_DIR, cfg.OUTPUT_DIR, cfg.EA_FILES_DIR = folder / "data", folder / "output", str(folder / "ea")
        (folder / "data").mkdir(parents=True, exist_ok=True)
        (folder / "data" / "special_watch_state.json").write_text(json.dumps({SYM: rec}), encoding="utf-8")
        term.asked.clear()
        return folder

    def rows(folder: Path) -> list[dict]:
        path = folder / "ea" / "orders.csv"
        if not path.exists():
            return []
        with path.open(encoding="ascii", newline="") as fh:
            return list(csv.DictReader(fh))

    def record(side: str, entry: float, stop: float, first: float | None = None) -> dict:
        first = stop if first is None else first
        rec = {"symbol": SYM, "name": "ทองคำสปอต", "side": side, "date": "2026-03-02", "entry": entry,
               "triggered_at": (datetime.now(ET) - timedelta(minutes=5)).isoformat(timespec="seconds"),
               "initial_stop": first, "stop": stop, "last_notified_stop": first, "partial_level": entry - (first - entry), "partial_r": 1.0,
               "partial_taken": False, "trail_atr_mult": 2.0, "atr": 40.0, "risk": abs(entry - first), "risk_pct": 1.0, "breakout_level": entry,
               "max_hold_days": 10, "expires_on": "2026-03-16", "status": "active", "last_price": entry, "no": 7, "currency": "USD"}
        rec["lowest" if side == "sell" else "highest"] = entry
        return rec

    # a sell signal at 4,000 with its stop at 4,040: 1% of 100,000 is 1,000, a lot loses 4,000 there, so 0.25 lots
    f = world("sell", record("sell", 4000.0, 4040.0))
    text = commands.confirm_trade(SYM)
    got = rows(f)
    expect("confirm, sell: one request, a SELL with the stop above and the target below",
           [(r["symbol"], r["side"], r["lots"], float(r["sl"]), float(r["tp"]), float(r["entry_ref"]), r["comment"]) for r in got],
           [(SYM, "SELL", "0.25", 4040.0, 3960.0, 4000.0, "trendjoin 2026-03-02")])
    expect("confirm, sell: the loss at the stop is asked for as a sell, from the entry to the stop", [a for a in term.asked if a[0] == "profit"], [("profit", 1, 4000.0, 4040.0)])
    expect("confirm, sell: the margin is asked for as a sell at the bid", [a for a in term.asked if a[0] == "margin"], [("margin", 1, 0.25, 4000.0)])
    expect("confirm, sell: the reply", text.splitlines()[:3], ["📝 ส่งรายการสั่งขายให้ EA แล้ว: ทองคำสปอต (XAUUSD) 🔴 SELL 0.25 ล็อต",
                                                              "➡️ ราคาอ้างอิง 4000 | 🔺 S/L 4040 | 🔻 T/P 3960", "ความเสี่ยงประมาณ 1,000.00 USD (1.00% ของเงิน 100,000 USD)"])
    expect("confirm, sell: the open signals list names the side", commands.open_signals_th(), ["• Scanner C: #7 ทองคำสปอต (XAUUSD) 🔴 SELL ➡️ เข้า 4,000.00"])

    # the same signal upside down: a buy at 4,192 with its stop at 4,152, the market at its entry
    term.ask, term.bid = 4192.3, 4192.0
    f = world("buy", record("buy", C - 4000.0, C - 4040.0))
    text = commands.confirm_trade(SYM)
    expect("confirm, buy: the mirror request",
           [(r["side"], r["lots"], float(r["sl"]), float(r["tp"]), float(r["entry_ref"])) for r in rows(f)], [("BUY", "0.25", C - 4040.0, C - 3960.0, C - 4000.0)])
    expect("confirm, buy: asked as a buy, at the ask", [a for a in term.asked if a[0] in ("profit", "margin")], [("profit", 0, 4192.0, 4152.0), ("margin", 0, 0.25, 4192.3)])
    expect("confirm, buy: the reply says buy", text.splitlines()[0], "📝 ส่งรายการสั่งซื้อให้ EA แล้ว: ทองคำสปอต (XAUUSD) 🟢 BUY 0.25 ล็อต")

    # a record from before there were sides has none: it is a buy
    old = record("buy", 4192.0, 4152.0)
    del old["side"]
    f = world("no_side", old)
    commands.confirm_trade(SYM)
    expect("confirm: a record without a side is a buy", [r["side"] for r in rows(f)], ["BUY"])
    term.ask, term.bid = 4000.3, 4000.0

    # the trailing stop has crossed the entry: no size can be worked out from that, on either side
    for side, entry, stop, first in (("sell", 4000.0, 3990.0, 4040.0), ("buy", 4000.0, 4010.0, 3960.0), ("sell", 4000.0, 4000.0, 4040.0)):
        f = world(f"crossed_{side}_{stop:g}", record(side, entry, stop, first))
        text = commands.confirm_trade(SYM)
        expect(f"confirm, {side} with its stop at {stop:g}: refused, nothing written, nothing asked of the terminal",
               ("เลื่อน S/L ผ่านราคาเข้าไปแล้ว" in text, rows(f), term.asked), (True, [], []))

    # a stop that has trailed but not crossed: sized from the entry to that stop, target from the first risk
    f = world("trailed", record("sell", 4000.0, 4020.0, 4040.0))
    commands.confirm_trade(SYM)
    expect("confirm, sell with a lowered stop: lots from the 20 left to the stop, target 1R of the first 40",
           [(r["side"], r["lots"], float(r["sl"]), float(r["tp"])) for r in rows(f)], [("SELL", "0.5", 4020.0, 3960.0)])

    # no target when EA_TP_R is 0
    cfg.EA_TP_R = 0.0
    f = world("no_tp", record("sell", 4000.0, 4040.0))
    commands.confirm_trade(SYM)
    expect("confirm, sell with EA_TP_R = 0: no target", [(r["side"], r["tp"]) for r in rows(f)], [("SELL", "0")])
    cfg.EA_TP_R = 1.0

    # the time limit: a button works CONFIRM_MAX_AGE_MIN minutes after its signal (25 here, not the default 30)
    limit = cfg.CONFIRM_MAX_AGE_MIN * 60
    expect("time limit: the setting this check runs with", (cfg.CONFIRM_MAX_AGE_MIN, limit), (25, 1500))
    base = datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc)
    said = {}
    for secs, ok in ((limit - 60, True), (limit, True), (limit + 1, False), (3 * 3600 + 7 * 60, False)):
        rec = record("sell", 4000.0, 4040.0)
        rec["triggered_at"] = (base - timedelta(seconds=secs)).astimezone(ET).isoformat(timespec="seconds")
        f = world(f"age_{secs}", rec)
        said[secs] = commands.confirm_trade(SYM, now=base)
        if ok:
            expect(f"time limit: {secs} s after the signal the request is written", [(r["side"], r["lots"]) for r in rows(f)], [("SELL", "0.25")])
        else:
            expect(f"time limit: {secs} s after the signal it is refused, nothing written, nothing asked of the terminal",
                   ("เกินเวลาที่กดยืนยันได้ (25 นาที)" in said[secs], rows(f), term.asked), (True, [], []))
    expect("time limit: the refusal says how old the signal is", [said[limit + 1].split("เกินเวลา")[0], said[3 * 3600 + 7 * 60].split("เกินเวลา")[0]],
           ["⛔ ไม่ได้ส่งรายการ: สัญญาณ #7 ของ ทองคำสปอต (XAUUSD) เกิดมา 25 นาทีแล้ว ", "⛔ ไม่ได้ส่งรายการ: สัญญาณ #7 ของ ทองคำสปอต (XAUUSD) เกิดมา 3 ชม. 7 นาทีแล้ว "])
    rec = record("sell", 4000.0, 4040.0)
    rec["triggered_at"] = (base - timedelta(minutes=10)).astimezone(ET).replace(tzinfo=None).isoformat(timespec="seconds")
    f = world("age_naive", rec)
    commands.confirm_trade(SYM, now=base)
    expect("time limit: a time written without a zone is New York's, so ten minutes old", len(rows(f)), 1)
    for what, value in (("no time", None), ("an unreadable time", "yesterday")):
        rec = record("sell", 4000.0, 4040.0)
        rec["triggered_at"] = value
        f = world(f"age_{what}", rec)
        text = commands.confirm_trade(SYM, now=base)
        expect(f"time limit: a signal with {what} is refused", ("ไม่รู้เวลาที่สัญญาณ #7 ของ ทองคำสปอต (XAUUSD)เกิด" in text, rows(f), term.asked), (True, [], []))

    # the button belongs to one signal: the one of the day written in it
    notify.credentials = lambda: ("token", "1")
    press = lambda day, who="1": commands.handle_update(                                  # noqa: E731
        {"callback_query": {"id": "q", "data": f"trade:{SYM}:{day}", "from": {"id": who}, "message": {}}}, send=False)
    f = world("button_old", record("sell", 4000.0, 4040.0))
    out = press("2026-02-27")
    expect("button: one from an older signal's alert is refused, nothing written, nothing asked of the terminal",
           (out, rows(f), term.asked), (["⛔ ไม่ได้ส่งรายการ: ปุ่มนี้เป็นของสัญญาณ ทองคำสปอต (XAUUSD) วันที่ 2026-02-27 ซึ่งจบไปแล้ว "
                                         "สัญญาณที่เปิดอยู่ตอนนี้คือ #7 ใช้ปุ่มในข้อความของสัญญาณนั้นแทน"], [], []))
    f = world("button_own", record("sell", 4000.0, 4040.0))
    press("2026-03-02")
    expect("button: its own signal's button writes the request", [(r["side"], r["lots"], r["comment"]) for r in rows(f)], [("SELL", "0.25", "trendjoin 2026-03-02")])
    f = world("button_stranger", record("sell", 4000.0, 4040.0))
    expect("button: a press by somebody else does nothing", (press("2026-03-02", who="2"), rows(f)), ([], []))
    late = record("sell", 4000.0, 4040.0)
    late["triggered_at"] = (datetime.now(ET) - timedelta(minutes=26)).isoformat(timespec="seconds")
    f = world("button_late", late)
    out = press("2026-03-02")
    expect("button: its own signal, 26 minutes on: refused", (len(out), "เกิดมา 26 นาทีแล้ว เกินเวลาที่กดยืนยันได้ (25 นาที)" in out[0], rows(f)), (1, True, []))
    kb = commands.signal_keyboard(SYM, "2026-03-02")["inline_keyboard"][0]
    expect("button: the label says how long it works, the data names its signal", (kb[0]["text"], kb[0]["callback_data"], kb[1]["callback_data"]),
           ("✅ ยืนยันเข้าเทรด (ภายใน 25 นาที)", f"trade:{SYM}:2026-03-02", f"skip:{SYM}:2026-03-02"))
    expect("button: /help says how long it works", "กดได้ภายใน 25 นาทีหลังสัญญาณ" in commands.HELP_TH, True)
    expect("the dashboard's confirm button keeps the same time limit", importlib.import_module("premarket_scanner.dashboard").CONFIRM_MAX_AGE_S, limit)

    # the price limit: a fill at most CONFIRM_MAX_DRIFT_R (0.4 here, not the default 0.5) of the first risk from the entry,
    # either way; the price is the one an order would get: the bid for a sell, the ask for a buy
    expect("price limit: the setting this check runs with", cfg.CONFIRM_MAX_DRIFT_R, 0.4)
    cases = [("sell", 4016.0, 4016.3, True),       # the bid 0.4R above the entry (toward the stop); the ask beyond it does not count
             ("sell", 4016.01, 4016.31, False),
             ("sell", 3984.0, 3984.3, True),       # 0.4R toward the target
             ("sell", 3983.99, 3984.29, False),
             ("buy", 4207.7, 4208.0, True),        # the ask 0.4R above the buy's entry of 4,192; the bid inside does not count
             ("buy", 4207.71, 4208.01, False),
             ("buy", 4175.7, 4176.0, True),
             ("buy", 4175.69, 4175.99, False)]
    for side, bid, ask, ok in cases:
        term.bid, term.ask = bid, ask
        f = world(f"drift_{side}_{bid}", record("sell", 4000.0, 4040.0) if side == "sell" else record("buy", C - 4000.0, C - 4040.0))
        text = commands.confirm_trade(SYM)
        if ok:
            expect(f"price limit, {side} at bid {bid} / ask {ask}: within, the request is written", [r["side"] for r in rows(f)], [side.upper()])
        else:
            expect(f"price limit, {side} at bid {bid} / ask {ask}: too far, refused, nothing written, nothing sized",
                   ("ไป 16.01 เกินที่ยอมให้ 16.00 (0.4R)" in text, rows(f), term.asked), (True, [], []))
    term.bid, term.ask = 4016.01, 4016.31
    f = world("drift_text", record("sell", 4000.0, 4040.0))
    expect("price limit: the refusal", commands.confirm_trade(SYM).split(" ล็อตคำนวณ")[0],
           "⛔ ไม่ได้ส่งรายการ: สัญญาณ #7 ของ ทองคำสปอต (XAUUSD) ราคาตอนนี้ 4,016.01 ห่างจากจุดเข้า 4,000.00 ไป 16.01 เกินที่ยอมให้ 16.00 (0.4R)")
    term.bid, term.ask = 4012.0, 4012.3
    f = world("drift_trailed", record("sell", 4000.0, 4020.0, 4040.0))
    commands.confirm_trade(SYM)
    expect("price limit: measured in the first risk (40), not the trailed stop's 20: 12 away is within", [r["side"] for r in rows(f)], ["SELL"])
    term.bid, term.ask = 0.0, 0.0
    f = world("drift_no_price", record("sell", 4000.0, 4040.0))
    text = commands.confirm_trade(SYM)
    expect("price limit: no price, no request", ("อ่านราคาตอนนี้ของ ทองคำสปอต (XAUUSD) จาก MT5 ไม่ได้" in text, rows(f), term.asked), (True, [], []))
    term.bid, term.ask = 4000.0, 4000.3
    expect("price limit: /help says it", "ราคายังห่างจากจุดเข้าไม่เกิน 0.4R" in commands.HELP_TH, True)
    expect("price limit: the dashboard's confirm button keeps the same one", importlib.import_module("premarket_scanner.dashboard").CONFIRM_MAX_DRIFT_R, 0.4)

    # the gate still refuses a sell: margin, the day's budget, the spread, the stop switch
    f = world("margin", record("sell", 4000.0, 4040.0))
    term.margin_free = 500.0
    text = commands.confirm_trade(SYM)
    expect("gate, sell: margin short", ("มาร์จิ้นไม่พอ (ต้องใช้ 1,000.00 มีว่าง 500.00 USD)" in text, rows(f)), (True, []))
    term.margin_free = 90_000.0
    world("budget", record("sell", 4000.0, 4040.0))
    text = risk_gate.pretrade(SYM, 1.0, 40.0, risk_money=None, side="sell")           # 1 lot over 40 loses 4,000: 4% of the day
    expect("gate, sell: the loss is worked out from the bid up to the stop when the sizing gave none",
           ([a for a in term.asked if a[0] == "profit"], "4.00%" in (text or ""), "ไม้นี้เสี่ยง 4,000.00" in (text or "")), ([("profit", 1, 4000.0, 4040.0)], True, True))
    world("budget_buy", record("buy", 4192.0, 4152.0))
    text = risk_gate.pretrade(SYM, 1.0, 40.0, risk_money=None)
    expect("gate, buy (the side left out): worked out from the ask down to the stop, as before",
           ([a for a in term.asked if a[0] == "profit"], "4.00%" in (text or "")), ([("profit", 0, 4000.3, 3960.3)], True))
    world("spread", record("sell", 4000.0, 4040.0))
    term.spread_points = 500                                                          # 5.00 wide against a 40 stop: 12.5%
    expect("gate, sell: a spread too wide for the stop", "สเปรดกว้างผิดปกติ" in (risk_gate.pretrade(SYM, 0.25, 40.0, risk_money=1000.0, side="sell") or ""), True)
    term.spread_points = 30
    f = world("halted", record("sell", 4000.0, 4040.0))
    ea_bridge.set_halt(True, "check")
    text = commands.confirm_trade(SYM)
    expect("gate, sell: the stop switch", ("ระบบหยุดส่งคำสั่งใหม่อยู่" in text, rows(f)), (True, []))
    ea_bridge.set_halt(False, "check")
    expect("requests: nothing was sent to Telegram on the way", told, [])

    # the report line of a symbol, and what the journal and the dashboard are given
    it = World(new, tmp / "report", sides="short").quote(quote(4000.0, T0))
    expect("report: a sell that qualifies", notify._signal_text(it, None, True), "ผ่าน 🔴 SELL | ➡️ เข้า $4,000 | 🔺 ตัดขาดทุน $4,040 | 🔻 T/P $3,960")
    it = World(new, tmp / "report", sides="short").quote(quote(4025.0, T0, day_low=3990.0))
    expect("report: a sell that does not", notify._signal_text(it, None, True), "ยังไม่ผ่านฝั่งขาย (สูงกว่าจุดต่ำสุดเมื่อวาน $4,010, ไม่ใช่จุดต่ำสุดของวัน)")
    rec = record("sell", 4000.0, 4020.0, 4040.0)
    rec.update(status="weakened")
    expect("report: a sell being followed", notify._signal_text(it, rec, True).split(" | ตั้งแต่")[0],
           "🔴 SELL อ่อนลง (กลับขึ้นเหนือจุดต่ำสุดเมื่อวาน) | ➡️ เข้า $4,000 | 🔺 ตัดขาดทุน $4,020 | 🔻 T/P $3,960")
    cfg.TREND_SIDES = "long"
    it = World(new, tmp / "report", sides="long").quote(quote(4000.0, T0))
    expect("report: buy-only wording is the old one", notify._signal_text(it, None, True), "ยังไม่ผ่าน (ต่ำกว่าจุดสูงสุดเมื่อวาน $4,060, ไม่ใช่จุดสูงสุดของวัน, แนวโน้มระยะยาวขาลง)")
    rec.update(status="stopped", closed_at=T0.isoformat(timespec="seconds"), exit_price=4020.0, result_r=-0.5, yesterday_close=4020.0, sma200=4300.0, breakout_level=4010.0)
    row = journal._trend_join_row(rec, set())
    expect("journal: a sell signal's row", (row["side"], row["why_exit"], row["why_entry"]),
           ("sell", "ชน S/L ที่เลื่อนตาม", "หลุด Low เมื่อวาน 4,010.00 ที่จุดต่ำสุดของวัน และปิดเมื่อวาน 4,020.00 ใต้ SMA200 4,300.00"))
    buy = record("buy", 4192.0, 4152.0)
    buy.update(status="stopped", closed_at=T0.isoformat(timespec="seconds"), exit_price=4152.0, result_r=-1.0, yesterday_close=4180.0, sma200=3900.0, breakout_level=4185.0)
    row = journal._trend_join_row(buy, set())
    expect("journal: a buy signal's row is the old one", (row["side"], row["why_exit"], row["why_entry"]),
           ("buy", "ชน S/L", "ทะลุ High เมื่อวาน 4,185.00 ที่จุดสูงสุดของวัน และปิดเมื่อวาน 4,180.00 เหนือ SMA200 3,900.00"))

    # the EA's source: a SELL is checked, and it can never run on to the BUY order line
    ea = (ROOT / "mt5_ea" / "SignalBotBridge.mq5").read_text(encoding="utf-8")
    body = ea[ea.index("void HandleRequest"):]
    sell_block = body[body.index("// >>> ADD SELL ORDER CODE HERE <<<"):body.index("// >>> END SELL <<<")]
    expect("EA: unknown sides are turned down, the stop must be on the losing side, and the sell block ends before the BUY order line",
           ('if(side != "BUY" && !isSell)' in body, "isSell ? sl <= entryRef : sl >= entryRef" in body, "return;" in sell_block,
            body.index("// >>> END SELL <<<") < body.index("// >>> ADD ORDER CODE HERE <<<") < body.index("trade.Buy(")), (True, True, True, True))
    return "the confirm button and the risk gate on a stand-in terminal: a sell is the mirror of a buy"


# 7. Who is told ----------------------------------------------------------------------------------------
def check_groups(new: dict, tmp: Path) -> str:
    cfg, status = new["config"], new["group_status"]
    cfg.ALERT_STYLE = "compact"
    at = lambda k: T0 + timedelta(minutes=5 * k)                       # noqa: E731
    steps = [(4000.0, None), (3960.0, None), (3900.0, None), (3985.0, None)]          # new, half off, stop lowered, stopped
    for allowed, want in ((False, ["owner"]), (True, ["owner", "groups"])):
        cfg.GROUP_SELL_ALERTS = allowed
        w = World(new, tmp / f"sell_{allowed}", sides="short")
        told = []
        for k, (price, hold) in enumerate(steps):
            _, msgs = w.check(at(k), quote(price, at(k)), hold, send=True)
            told += [(m.split()[0], to) for m, to in w.sent]
            expect(f"a sell alert, groups {'allowed' if allowed else 'not allowed'}, step {k}: every alert goes to {' and '.join(want)}",
                   [to for _, to in w.sent], want * len(msgs))
        expect(f"... the alerts of a whole sell signal ({'with' if allowed else 'without'} the groups)", [x for x, to in told if to == "owner"], ["🔔", "✅", "🔽", "✅"])
        weak = World(new, tmp / f"weak_{allowed}", sides="short")
        weak.check(at(0), quote(4000.0, at(0)), send=True)
        weak.check(at(1), quote(4015.0, at(1)), send=True)
        expect(f"a sell that weakens, groups {'allowed' if allowed else 'not allowed'}", [(m.split()[0], to) for m, to in weak.sent], [("⚠️", to) for to in want])
        late, on17 = World(new, tmp / f"late_{allowed}", sides="short"), datetime(2026, 3, 17, 10, 0, tzinfo=ET)
        late.check(at(0), quote(4000.0, at(0)), send=True)
        late.check(on17, quote(3990.0, on17), send=True)
        expect(f"a sell that runs out of days, groups {'allowed' if allowed else 'not allowed'}", [(m.split()[0], to) for m, to in late.sent], [("✅", to) for to in want])
        held = World(new, tmp / f"held_{allowed}", sides="short")
        held.check(at(0), quote(4000.0, at(0)), "อยู่นอกช่วงเวลา", send=True)
        expect(f"a sell held back by the filter, groups {'allowed' if allowed else 'not allowed'}", [to for _, to in held.sent], want)
    # entry signals only for the groups (GROUP_ALERTS=new with the sell side allowed): one message there per signal, of either side
    cfg.GROUP_SELL_ALERTS = True
    only = World(new, tmp / "signals_only_sell", sides="both")
    only.group_alerts = "new"
    told = []
    for k, (price, hold) in enumerate(steps):
        only.check(at(k), quote(price, at(k)), hold, send=True)
        told += [(m.split()[0], to) for m, to in only.sent]
    expect("entry signals only: of a whole sell signal the groups get the entry and nothing after it",
           told, [("🔔", "owner"), ("🔔", "groups"), ("✅", "owner"), ("🔽", "owner"), ("✅", "owner")])
    cfg.GROUP_SELL_ALERTS = False
    up = dict(yesterday_high=4060.0, yesterday_low=4010.0, yesterday_close=4050.0, sma200=3800.0, day_high=4070.0, day_low=4040.0)
    only = World(new, tmp / "signals_only_buy", sides="both")
    only.group_alerts = "new"
    only.check(at(0), quote(4070.0, at(0), **up), send=True)
    told = [(m.split()[0], to) for m, to in only.sent]
    only.check(at(1), quote(4150.0, at(1), **dict(up, day_high=4150.0)), send=True)          # half off at +1R, and the stop raised by one ATR
    told += [(m.split()[0], to) for m, to in only.sent]
    expect("entry signals only: of a buy signal too", told, [("🔔", "owner"), ("🔔", "groups"), ("✅", "owner"), ("🔼", "owner")])
    for sides in ("long", "both"):
        b = World(new, tmp / f"buy_{sides}", sides=sides)
        b.check(at(0), quote(4070.0, at(0), **up), send=True)
        expect(f"a buy alert with TREND_SIDES={sides} still goes to the groups as well", [(m.split()[0], to) for m, to in b.sent], [("🔔", "owner"), ("🔔", "groups")])

    # the daily note for the groups speaks of the sides the groups are sent
    def note(sides: str, allowed: bool, **over) -> str:
        cfg.GROUP_SELL_ALERTS = allowed
        it = World(new, tmp / "note", sides=sides).quote(quote(over.pop("price", 4025.0), T0, **over))
        return status.build_message([it], [], T0, True)

    plain = note("long", False)
    expect("the group note, buy only", ("ยังไม่มีสัญญาณซื้อใหม่" in plain, "ต่ำกว่าเส้นเฉลี่ย 200 วัน 6.5% 🔻" in plain, "ฝั่งขาย" in plain, "สัญญาณขาย" in plain), (True, True, False, False))
    expect("the group note with both sides on but sells kept from the groups is the buy-only note", note("both", False), plain)
    both = note("both", True)
    expect("the group note once the groups get sells", ("ยังไม่มีสัญญาณใหม่" in both, "✅ รอราคาทำจุดต่ำสุดใหม่ (ฝั่งขาย)" in both,
                                                    "สัญญาณซื้อจะมาเมื่อ" in both, "สัญญาณขายจะมาเมื่อ" in both), (True, True, True, True))
    expect("the sides the groups are sent", [(s, a, status.group_sides()) for s, a in (("long", False), ("both", False), ("both", True), ("short", False), ("short", True))
                                             if not (setattr(cfg, "TREND_SIDES", s), setattr(cfg, "GROUP_SELL_ALERTS", a))[0]],
           [("long", False, ("buy",)), ("both", False, ("buy",)), ("both", True, ("buy", "sell")), ("short", False, ()), ("short", True, ("sell",))])
    # sell only, and the groups are not sent sells: there is nothing to tell them, so no note goes out
    cfg.TREND_SIDES, cfg.GROUP_SELL_ALERTS = "short", False
    quiet = World(new, tmp / "quiet", sides="short")
    quiet._wire()
    quiet.rows = {SYM: quote(4025.0, T0)}
    out = status.send_daily(T0, path=tmp / "quiet" / "group_status.json")
    expect("sell only with the groups left out: no daily note", (out, quiet.sent), (None, []))
    cfg.GROUP_SELL_ALERTS = False
    return "sell alerts stay with the owner unless GROUP_SELL_ALERTS is on; buy alerts go where they always went"


def main() -> int:
    new = load_new()
    real = (new["config"].DATA_DIR, new["config"].OUTPUT_DIR)
    counts, notes = [], []
    with tempfile.TemporaryDirectory() as tmp:
        parts = [check_unchanged, check_mirror, check_by_hand, check_both, check_reasons, check_requests, check_groups] if WHICH == "A" else [check_mirror]
        if ONLY:
            parts = [p for p in parts if p.__name__[6:] in ONLY]
        for part in parts:
            start = checked
            try:
                notes.append(part(new, Path(tmp) / part.__name__))
            except Exception as exc:  # noqa: BLE001 - a part that cannot go on is a finding, and the other parts still run
                where = traceback.extract_tb(exc.__traceback__)[-1]
                problems.append(f"{part.__name__[6:]}: stopped at line {where.lineno} of {Path(where.filename).name} with {type(exc).__name__}: {exc}")
                notes.append(f"{part.__name__[6:]} did not finish")
            assert new["config"].DATA_DIR != real[0], "the real data folder must not be touched"
            counts.append(f"{part.__name__[6:]} {checked - start}")
    label = f"trend sides (settings {WHICH}): {', '.join(counts)}"
    print(label)
    for n in notes:
        print(" *", n)
    status = 0
    if WHICH == "A" and not ONLY and SCALE >= 1:     # the settings that are fixed at import, another set
        other = subprocess.run([sys.executable, __file__, "--settings-b"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
        print(other.stdout.rstrip())
        if other.returncode != 0:
            status = 1
            if other.stderr.strip():
                print(other.stderr.strip()[-1500:])
    if problems:
        print(f"\n{len(problems)} PROBLEM(S)")
        for p in problems:
            print(" -", p[:1200])
        return 1
    if WHICH == "A" and status == 0:
        print(f"\nOK: {checked} checks" + (" (only the parts asked for)" if ONLY else " (a small run, one set of settings)" if SCALE < 1 else " here, and the second settings pass"))
    elif WHICH == "B":
        print(f"OK (settings B): {checked} checks")
    return status


if __name__ == "__main__":
    sys.exit(main())
