#!/usr/bin/env python
"""Checks several Trend-join signals of one symbol followed at once (MAX_OPEN_SIGNALS).

    python check_open_signals.py
    OPEN_CHECK_SCALE=0.3 python check_open_signals.py      fewer random markets

1. one at a time is unchanged: with MAX_OPEN_SIGNALS=1 the watch must do exactly what the last commit
   did, with both sides on, on random markets: the same alerts, records and results at every check.
2. by hand: three sell signals on three days followed together, the fourth day refused at the cap with
   its reason, half off on the oldest, the newest stopped first, a new signal once one has closed,
   older closed signals gone the day after, every result in the log.
3. each signal on its own: on random trending markets every signal must live exactly as it would if it
   were the only one (stops, half off, exit, result), and the rules hold at every check: never more
   than the cap open, one new signal a day, a new one only while fewer than the cap were open, the
   newest under the symbol, older ones under SYMBOL#no, closed ones gone the day after.
4. the readers: the list of open signals, the account note "matches / against the bot signal", the
   report line, and the dashboard's signal panel, which show the newest.

Nothing here reads MT5, Telegram, the network or the real data folder. Exit code 1 when anything differs.
"""
from __future__ import annotations

import os
import sys

# Fixed settings before the bot's config is imported (a value in .env does not replace one already set).
os.environ.update({"MAX_OPEN_SIGNALS": "3", "LEVEL_NOTICE": "true", "TREND_SIDES": "both", "HOD_TOLERANCE_PCT": "0.25",
                   "ADX_MIN": "20", "STOP_ATR_MULT": "1.0", "PARTIAL_R": "1.0", "TRAIL_ATR_MULT": "2.0", "TRAIL_NOTIFY_ATR": "0.5",
                   "MAX_HOLD_DAYS": "10", "ALERT_STYLE": "compact", "STALE_QUOTE_MIN": "30", "SPECIAL_DATA_SOURCE": "mt5",
                   "EA_BRIDGE_ENABLED": "false", "ATR_PERIOD": "14", "GROUP_ALERTS": "new,exit,trail,weakened,held",
                   "GROUP_SELL_ALERTS": "true"})

import copy  # noqa: E402
import importlib  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import random  # noqa: E402
import subprocess  # noqa: E402
import tarfile  # noqa: E402
import tempfile  # noqa: E402
import traceback  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402
from pathlib import Path  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

ROOT = Path(os.environ.get("CHECK_GIT_ROOT") or Path(__file__).parent)     # where git gives HEAD (a copy run elsewhere sets it)
ET = ZoneInfo("America/New_York")
SYM = "XAUUSD"
SCALE = float(os.environ.get("OPEN_CHECK_SCALE", "1"))
MODULES = ("config", "special", "special_watch", "decision_log", "filters", "mt5_source", "trade_fmt", "telegram_notify", "group_status")
TRACKING = ("active", "weakened", "partial")
problems: list[str] = []
checked = 0


def expect(label: str, got, want) -> None:
    global checked
    checked += 1
    if got != want and len(problems) < 60:
        problems.append(f"{label}: got {got!r}, expected {want!r}")


def tally(label: str, bad: list) -> None:
    global checked
    checked += 1
    if bad:
        problems.append(f"{label}: {len(bad)} differ, e.g. {bad[0]}")


def q(v: float) -> float:
    return round(v * 64) / 64


# The code ---------------------------------------------------------------------------------------
def load_new() -> dict:
    return {name: importlib.import_module(f"premarket_scanner.{name}") for name in MODULES + ("level_notice",)}


def load_head(tmp: Path) -> dict | None:
    """The package as committed (HEAD), importable as ``ps_head``."""
    try:
        data = subprocess.run(["git", "archive", "--format=tar", "HEAD", "premarket_scanner"], cwd=ROOT, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(tmp, filter="data")
    (tmp / "premarket_scanner").rename(tmp / "ps_head")
    sys.path.insert(0, str(tmp))
    return {name: importlib.import_module(f"ps_head.{name}") for name in MODULES}


class World:
    """One copy of the code with its own data folder and its own cap, fed quotes by hand."""

    def __init__(self, mods: dict, folder: Path, cap: int) -> None:
        self.m, self.folder, self.cap = mods, folder, cap
        folder.mkdir(parents=True, exist_ok=True)
        self.state_path = folder / "state.json"
        self.rows: dict = {}
        self.hold: str | None = None
        self.sent: list[tuple[str, str]] = []
        self.decisions: list[tuple] = []

    def wire(self) -> None:
        cfg = self.m["config"]
        cfg.DATA_DIR, cfg.OUTPUT_DIR = self.folder / "data", self.folder / "output"
        cfg.SPECIAL_DATA_SOURCE, cfg.EA_BRIDGE_ENABLED, cfg.TREND_SIDES = "mt5", False, "both"
        cfg.GROUP_ALERTS = "new,exit,trail,weakened,held"
        cfg.MAX_OPEN_SIGNALS, cfg.LEVEL_NOTICE = self.cap, True        # unknown names to the code of HEAD: harmless there
        tg = self.m["telegram_notify"]
        tg.extra_chat_ids = lambda: ["a group"]
        tg.send_message = lambda text, admin_only=False, extras_only=False, reply_markup=None: self.sent.append(
            (text, "owner" if admin_only else "groups" if extras_only else "everyone")) or True
        self.m["mt5_source"].fetch_rows = lambda symbols: {s: dict(self.rows[s]) for s in symbols if s in self.rows}
        self.m["special"]._fill_from_tradingview = lambda items: []
        self.m["special"]._fill_from_yahoo = lambda items, today: None
        self.m["filters"].check_new_signal = lambda symbol, now: self.hold
        if "level_notice" in self.m:                                    # the watch's reasons, caught on their way to the notes
            self.m["level_notice"].check = lambda decisions, now, told, path, thai=True: (self.decisions.extend(decisions), [])[1]

    def check(self, now: datetime, row: dict | None, hold: str | None = None, thai: bool = True, send: bool = False):
        self.wire()
        self.rows, self.hold, self.sent, self.decisions = ({SYM: row} if row else {}), hold, [], []
        items = self.m["special"].fetch_special([SYM], thai=thai)
        msgs = self.m["special_watch"].run_watch(now=now, send=send, items=items, state_path=self.state_path, thai=thai)
        return items[0], msgs

    def state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except OSError:
            return {}

    def results(self) -> list[dict]:
        path = self.folder / "signal_results.jsonl"
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def seq(self) -> int:
        try:
            return int(json.loads((self.folder / "signal_seq.json").read_text(encoding="utf-8"))["last"])
        except (OSError, ValueError, KeyError):
            return 0

    def reasons(self) -> list[tuple[str, str]]:
        return [(code, reason) for _, code, reason in self.decisions]


def records(st: dict) -> dict[str, dict]:
    return {k: r for k, r in st.items() if not k.startswith("hold:") and isinstance(r, dict) and "entry" in r}


class Market:
    """A random walk with the daily levels the scanner reads; trending, so signals come on days in a row."""

    def __init__(self, rng: random.Random, trend: bool) -> None:
        self.rng = rng
        self.t = datetime(2026, 3, 2, 2, 0, tzinfo=ET)                 # a Monday
        self.atr = rng.choice([24.0, 32.0, 40.0])
        self.price = q(4096.0 + rng.uniform(-60, 60))
        self.sign = rng.choice([1, -1])
        self.sma = q(self.price - self.sign * rng.uniform(150, 450))
        self.y_close = q(self.price + rng.uniform(-10, 10))
        self.y_high = q(max(self.price, self.y_close) + rng.uniform(0, 20))
        self.y_low = q(min(self.price, self.y_close) - rng.uniform(0, 20))
        self.adx = rng.choice([25.0, 35.0, 15.0]) if not trend else rng.choice([25.0, 35.0])
        self.day, self.hi, self.lo = self.t.date(), self.price, self.price
        self.drift = self.sign * self.atr * (rng.choice([0.06, 0.1, 0.15]) if trend else rng.choice([0.0, 0.05]))

    def step(self) -> tuple[datetime, dict | None, str | None]:
        rng = self.rng
        self.t += timedelta(minutes=rng.choice([5, 5, 10, 30, 60, 240, 480, 900]))
        while self.t.weekday() >= 5:
            self.t += timedelta(hours=6)
        if self.t.date() != self.day:
            self.y_high, self.y_low, self.y_close = self.hi, self.lo, self.price
            self.day, self.hi, self.lo = self.t.date(), None, None
            if rng.random() < 0.15:                                    # a pullback, or the trend again
                self.drift = rng.choice([1, 1, -1]) * self.sign * self.atr * rng.choice([0.05, 0.1, 0.2])
            if rng.random() < 0.04:                                    # the trend turns: the other side may signal
                self.sign = -self.sign
                self.sma = q(self.price - self.sign * rng.uniform(50, 300))
        self.price = q(max(500.0, self.price + self.drift + rng.gauss(0, self.atr * 0.15)))
        self.hi = self.price if self.hi is None else max(self.hi, self.price)
        self.lo = self.price if self.lo is None else min(self.lo, self.price)
        if rng.random() < 0.02:
            return self.t, None, None                                   # no quote
        stale = rng.random() < 0.03
        row = {"price": self.price, "day_high": self.hi, "day_low": self.lo, "change_pct": None,
               "yesterday_high": self.y_high, "yesterday_low": self.y_low, "yesterday_close": self.y_close,
               "sma200": self.sma, "atr": self.atr, "adx": self.adx, "currency": "USD", "digits": 2,
               "quote_time": self.t - timedelta(minutes=45 if stale else 0)}
        return self.t, row, ("ตัวกรองทดสอบ" if rng.random() < 0.05 else None)


# 1. One at a time is unchanged ---------------------------------------------------------------------
def part_unchanged(new: dict, tmp: Path) -> str:
    head = load_head(tmp / "head")
    if head is None:
        global checked
        checked += 1
        problems.append("unchanged: git could not give the committed code; this part did not run")
        return "no git"
    rng = random.Random(20261202)
    bad = {k: [] for k in ("texts", "record", "results", "sent")}
    quotes = signals = 0
    for n in range(max(8, int(60 * SCALE))):
        a, b = World(head, tmp / f"u{n}" / "head", 1), World(new, tmp / f"u{n}" / "new", 1)
        market = Market(rng, trend=n % 2 == 0)
        thai = n % 3 != 2
        for _ in range(110):
            now, row, hold = market.step()
            ma = a.check(now, row, hold, thai, send=n % 4 == 0)[1]
            mb = b.check(now, row, hold, thai, send=n % 4 == 0)[1]
            quotes += 1
            where = f"market {n} at {now:%m-%d %H:%M}"
            if ma != mb:
                bad["texts"].append(f"{where}: {ma!r} / {mb!r}"[:400])
            if a.sent != b.sent:
                bad["sent"].append(where)
            if a.state() != b.state():
                bad["record"].append(where)
            if a.results() != b.results():
                bad["results"].append(where)
        signals += b.seq()
    for name, rows in bad.items():
        tally(f"one at a time, unchanged: {name}", rows)
    return f"{quotes} checks against HEAD, {signals} signals"


# 2. By hand ------------------------------------------------------------------------------------------
class Day:
    def __init__(self, y_low, y_high, y_close, day_low, day_high, atr=32.0, sma=4500.0, adx=30.0) -> None:
        self.y_low, self.y_high, self.y_close, self.atr, self.sma, self.adx = y_low, y_high, y_close, atr, sma, adx
        self.lo, self.hi = day_low, day_high

    def row(self, price: float, t: datetime) -> dict:
        self.lo, self.hi = min(self.lo, price), max(self.hi, price)
        return {"price": price, "day_high": self.hi, "day_low": self.lo, "change_pct": None, "yesterday_high": self.y_high,
                "yesterday_low": self.y_low, "yesterday_close": self.y_close, "sma200": self.sma, "atr": self.atr, "adx": self.adx,
                "currency": "USD", "digits": 2, "quote_time": t}


def part_by_hand(new: dict, tmp: Path) -> str:
    w = World(new, tmp / "hand", 3)
    sw = new["special_watch"]

    def at(day: int) -> datetime:
        return datetime(2026, 3, day, 10, 0, tzinfo=ET)

    def keys() -> dict:
        return {k: (r.get("no"), r.get("status")) for k, r in records(w.state()).items()}

    def tags(msgs: list[str]) -> list[str]:
        return [next((f"#{n}" for n in range(1, 10) if f"#{n} {SYM}" in m), "?") for m in msgs]

    # day 1: #1 sells at 3,999 (stop 4,031, half off at 3,967)
    _, msgs = w.check(at(3), Day(4000.0, 4100.0, 4050.0, 4005.0, 4060.0).row(3999.0, at(3)))
    expect("day 1: signal #1", (keys(), tags(msgs)), ({SYM: (1, "active")}, ["#1"]))
    # day 2: #2 while #1 is followed; #1 moves under XAUUSD#1
    _, msgs = w.check(at(4), Day(3990.0, 4040.0, 3995.0, 3995.0, 4010.0).row(3989.0, at(4)))
    expect("day 2: signal #2 while #1 is open", (keys(), tags(msgs)), ({SYM: (2, "active"), f"{SYM}#1": (1, "active")}, ["#2"]))
    # day 3: #3
    _, msgs = w.check(at(5), Day(3980.0, 4000.0, 3985.0, 3985.0, 3995.0).row(3979.0, at(5)))
    expect("day 3: signal #3", (keys(), tags(msgs)), ({SYM: (3, "active"), f"{SYM}#1": (1, "active"), f"{SYM}#2": (2, "active")}, ["#3"]))
    # day 4: a qualifying setup at the cap: refused with the three numbers; #1 takes half off at 3,966
    _, msgs = w.check(at(6), Day(3970.0, 3990.0, 3975.0, 3975.0, 3985.0).row(3966.0, at(6)))
    expect("day 4: at the cap, the reason", w.reasons(),
           [("tracking", "กำลังติดตามสัญญาณ 3 ไม้ (#1, #2, #3) ครบเพดาน 3 ไม้ จึงไม่ออกสัญญาณใหม่")])
    expect("day 4: no new signal, #1 half off", (w.seq(), tags(msgs), w.state()[f"{SYM}#1"]["status"]), (3, ["#1"], "partial"))
    expect("day 4: #1's stop trails to 4,030", w.state()[f"{SYM}#1"]["stop"], 4030.0)
    # day 5 (after the clocks change): a rally to 4,015 stops #3 (stop 4,011) and weakens #2; #1 holds its half
    _, msgs = w.check(at(9), Day(3960.0, 3980.0, 3970.0, 3965.0, 4020.0).row(4015.0, at(9)))
    expect("day 5: the newest stopped first, oldest first in the messages", tags(msgs), ["#2", "#3"])
    expect("day 5: statuses", keys(), {SYM: (3, "stopped"), f"{SYM}#1": (1, "partial"), f"{SYM}#2": (2, "weakened")})
    expect("day 5: still at the cap when the check began", [c for c, _ in w.reasons()], ["tracking"])
    # day 6: two open: a new signal #4 (ATR 48: stop 4,047); the closed #3 under the symbol gives way
    _, msgs = w.check(at(10), Day(4000.0, 4030.0, 4010.0, 4002.0, 4025.0, atr=48.0).row(3999.0, at(10)))
    expect("day 6: signal #4 once one has closed", (keys(), tags(msgs)),
           ({SYM: (4, "active"), f"{SYM}#1": (1, "partial"), f"{SYM}#2": (2, "weakened")}, ["#4"]))
    # day 7: 4,032 stops #1 (4,030) and #2 (4,021); #4 weakens
    _, msgs = w.check(at(11), Day(3990.0, 4010.0, 3995.0, 3995.0, 4035.0).row(4032.0, at(11)))
    expect("day 7: two stopped, one weakened", tags(msgs), ["#1", "#2", "#4"])
    expect("day 7: closed today, still in the state", keys(), {SYM: (4, "weakened"), f"{SYM}#1": (1, "stopped"), f"{SYM}#2": (2, "stopped")})
    later = datetime(2026, 3, 11, 11, 0, tzinfo=ET)
    w.check(later, Day(3990.0, 4010.0, 3995.0, 3995.0, 4035.0).row(4030.0, later))
    expect("day 7, an hour later: still there for the rest of the day", keys(),
           {SYM: (4, "weakened"), f"{SYM}#1": (1, "stopped"), f"{SYM}#2": (2, "stopped")})
    # day 8: the older closed ones are gone; every result is in the log
    w.check(at(12), Day(4000.0, 4040.0, 4020.0, 4015.0, 4030.0).row(4020.0, at(12)))
    expect("day 8: closed older signals gone the day after", keys(), {SYM: (4, "weakened")})
    got = [(r["no"], r["status"], round(r["result_r"], 6), r["side"]) for r in w.results()]
    # #1: half booked at +1R, the rest stopped at 4,030 (-31/32 R): 0.5 x 1 - 0.5 x 0.96875
    expect("the results log", got, [(3, "stopped", -1.0, "sell"), (1, "stopped", 0.015625, "sell"), (2, "stopped", -1.0, "sell")])
    expect("open_records, oldest first", [r["no"] for r in sw.open_records(w.state(), SYM)], [4])
    return "4 signals, cap reached on day 4"


# 3. Each signal on its own ---------------------------------------------------------------------------
def part_alone(new: dict, tmp: Path) -> str:
    rng = random.Random(77)
    bad = {k: [] for k in ("cap", "one a day", "only below the cap", "newest under the symbol", "older under #no",
                           "closed gone the day after", "followed", "alone")}
    births = compared = most = 0
    for n in range(max(8, int(50 * SCALE))):
        w = World(new, tmp / f"a{n}" / "three", 3)
        market = Market(rng, trend=True)
        quotes: list[tuple] = []
        born: dict[int, tuple[int, dict]] = {}          # signal no -> (index of the check that made it, the record then)
        days_with_new: set = set()
        for i in range(140):
            now, row, hold = market.step()
            quotes.append((now, row, hold))
            before = records(w.state())
            open_before = [r for r in before.values() if r.get("status") in TRACKING]
            seq_before = w.seq()
            w.check(now, row, hold)
            st, recs, where = w.state(), records(w.state()), f"market {n} at {now:%m-%d %H:%M}"
            open_now = [r for r in recs.values() if r.get("status") in TRACKING]
            most = max(most, len(open_now))
            if len(open_now) > 3:
                bad["cap"].append(where)
            if w.seq() > seq_before:
                rec = st[SYM]
                born[rec["no"]] = (i, copy.deepcopy(rec))
                if now.date() in days_with_new:
                    bad["one a day"].append(where)
                days_with_new.add(now.date())
                if len(open_before) >= 3:
                    bad["only below the cap"].append(where)
            if recs and max(recs.values(), key=lambda r: r["triggered_at"]) is not recs.get(SYM):
                bad["newest under the symbol"].append(where)
            for k, r in recs.items():
                if k != SYM and (k != f"{SYM}#{r.get('no')}" or r["triggered_at"] >= recs[SYM]["triggered_at"]):
                    bad["older under #no"].append(f"{where}: {k}")
                if k != SYM and r.get("status") not in TRACKING and str(r.get("closed_at"))[:10] != now.date().isoformat():
                    bad["closed gone the day after"].append(f"{where}: {k}")
            if row is not None and now - row["quote_time"] <= timedelta(minutes=30):
                # every signal open before a fresh quote was followed by it: updated now, or closed now and in the log
                stamp = now.isoformat(timespec="seconds")
                by_no = {r.get("no"): r for r in recs.values()}
                closed_now = {r["no"] for r in w.results() if r.get("closed_at") == stamp}
                for r in open_before:
                    after = by_no.get(r.get("no"))
                    if (after is None and r.get("no") not in closed_now) or (after is not None and after.get("updated_at") != stamp):
                        bad["followed"].append(f"{where}: #{r.get('no')}")
        births += len(born)
        final_results = {r["no"]: r for r in w.results()}
        final_open = {r["no"]: r for r in records(w.state()).values() if r.get("status") in TRACKING}
        # every signal again, alone: the same quotes from the check after it was made
        for no, (i0, rec0) in born.items():
            solo = World(new, tmp / f"a{n}" / f"solo{no}", 1)
            solo.state_path.write_text(json.dumps({SYM: rec0}), encoding="utf-8")
            (solo.folder / "signal_seq.json").write_text(json.dumps({"last": 100000}), encoding="utf-8")
            mine = None
            for now, row, hold in quotes[i0 + 1:]:
                solo.check(now, row, hold)
                done = [r for r in solo.results() if r["no"] == no]
                if done:
                    mine = ("closed", done[0])
                    break
            if mine is None:
                rec = records(solo.state()).get(SYM)
                mine = ("open", rec if rec and rec.get("no") == no else None)
            theirs = ("closed", final_results[no]) if no in final_results else ("open", final_open.get(no))
            compared += 1
            if mine != theirs:
                bad["alone"].append(f"market {n} signal #{no}: {str(theirs)[:160]} / alone {str(mine)[:160]}")
    for name, rows in bad.items():
        tally(f"each signal on its own: {name}", rows)
    expect("each signal on its own: the cap was reached in some markets", most, 3)
    return f"{births} signals, each followed again on its own ({compared}), up to {most} open at once"


# 4. The readers ----------------------------------------------------------------------------------------
def part_readers(new: dict, tmp: Path) -> str:
    folder = tmp / "readers"
    (folder / "data").mkdir(parents=True, exist_ok=True)
    cfg = new["config"]
    cfg.DATA_DIR, cfg.OUTPUT_DIR = folder / "data", folder / "output"
    sw = new["special_watch"]

    def rec(no: int, side: str, day: int, status: str = "active") -> dict:
        t = datetime(2026, 3, day, 10, 0, tzinfo=ET)
        return {"symbol": SYM, "name": "ทองคำสปอต", "side": side, "currency": "USD", "no": no, "date": t.date().isoformat(),
                "triggered_at": t.isoformat(timespec="seconds"), "entry": 4000.0 + no, "stop": 4032.0 + no, "initial_stop": 4032.0 + no,
                "risk": 32.0, "partial_level": 3968.0, "status": status, "lowest": 4000.0, "atr": 32.0, "trail_atr_mult": 2.0,
                "expires_on": "2026-03-20", "breakout_level": 4001.0, "last_notified_stop": 4032.0 + no, "highest": 4000.0}

    state = {SYM: rec(3, "sell", 5), f"{SYM}#1": rec(1, "buy", 3), f"{SYM}#2": rec(2, "sell", 4, status="stopped")}
    sw.save_state(state, cfg.DATA_DIR / "special_watch_state.json")
    expect("open_records: the open ones, oldest first", [r["no"] for r in sw.open_records(sw.load_state(), SYM)], [1, 3])

    from premarket_scanner import mt5_portfolio, telegram_commands
    lines = [ln for ln in telegram_commands.open_signals_th() if "Scanner C" in ln]
    expect("open signals list: one line each, the symbol not the key", [("#1 " in ln, "#3 " in ln, "(XAUUSD)" in ln, "#1)" in ln) for ln in lines],
           [(True, False, True, False), (False, True, True, False)])
    when = lambda day: datetime(2026, 3, day, 10, 0, tzinfo=ET).astimezone(ZoneInfo("Asia/Bangkok")).strftime("%d/%m %H:%M")  # noqa: E731
    expect("account note: a sell position goes with the newest sell", mt5_portfolio._signal_note(SYM, True, side="sell"),
           f" (ตรงกับสัญญาณบอทเมื่อ {when(5)} น. ไทย)")
    expect("account note: a buy position goes with the open buy", mt5_portfolio._signal_note(SYM, True, side="buy"),
           f" (ตรงกับสัญญาณบอทเมื่อ {when(3)} น. ไทย)")
    sw.save_state({SYM: rec(3, "sell", 5), f"{SYM}#1": rec(1, "sell", 3)}, cfg.DATA_DIR / "special_watch_state.json")
    expect("account note: a buy against two sells names the newest", mt5_portfolio._signal_note(SYM, True, side="buy"),
           f" (สวนทางกับสัญญาณบอทเมื่อ {when(5)} น. ไทย)")
    sw.save_state({SYM: rec(3, "sell", 5, status="stopped")}, cfg.DATA_DIR / "special_watch_state.json")
    expect("account note: nothing open, nothing said", mt5_portfolio._signal_note(SYM, True, side="buy"), "")

    # the report: the newest with its plan, then how many more are open
    tg, special = new["telegram_notify"], new["special"]
    sw.save_state({SYM: rec(3, "sell", 5), f"{SYM}#1": rec(1, "sell", 3), f"{SYM}#2": rec(2, "sell", 4)}, cfg.DATA_DIR / "special_watch_state.json")
    item = special.SpecialItem(symbol=SYM, name="ทองคำสปอต", price=3990.0, currency="USD", change_pct=-0.5)
    real_fetch = special.fetch_special
    special.fetch_special = lambda symbols=None, thai=True: [item]
    try:
        report = tg.section_c(True)
    finally:
        special.fetch_special = real_fetch
    line = next((ln for ln in report if SYM in ln), "")
    expect("report: the newest and the two older", (line.count("ยังถืออีก 2 ไม้ (#1, #2)"), "ถืออยู่" in line), (1, True))

    # the dashboard panel shows the newest open one, also when the newest record has closed
    from premarket_scanner import dashboard
    panel = dashboard.Dashboard._live_signal if hasattr(dashboard, "Dashboard") else None
    if panel is None:
        panel = next((getattr(c, "_live_signal") for c in vars(dashboard).values() if isinstance(c, type) and hasattr(c, "_live_signal")), None)
    if panel is None:
        problems.append("readers: the dashboard's _live_signal was not found")
        return "dashboard not found"
    fake = type("Fake", (), {"_ea_folder": lambda self: None})()
    sw.save_state({SYM: rec(3, "sell", 5, status="stopped"), f"{SYM}#1": rec(1, "sell", 3)}, cfg.DATA_DIR / "special_watch_state.json")
    expect("dashboard: the newest open one when the newest record has closed", (panel(fake, SYM, 3990.0) or {}).get("no"), 1)
    sw.save_state({SYM: rec(3, "sell", 5), f"{SYM}#1": rec(1, "sell", 3)}, cfg.DATA_DIR / "special_watch_state.json")
    expect("dashboard: the newest", (panel(fake, SYM, 3990.0) or {}).get("no"), 3)
    sw.save_state({SYM: rec(3, "sell", 5, status="stopped")}, cfg.DATA_DIR / "special_watch_state.json")
    expect("dashboard: nothing open", panel(fake, SYM, 3990.0), None)
    return "list, account note, report, dashboard"


def main() -> int:
    new = load_new()
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        for name, part in (("unchanged", part_unchanged), ("by_hand", part_by_hand), ("alone", part_alone), ("readers", part_readers)):
            before = checked
            try:
                note = part(new, tmp / name)
            except Exception:  # noqa: BLE001 - a part that breaks is a finding, the others still run
                problems.append(f"{name}: stopped with {traceback.format_exc(limit=4)}")
                note = "stopped"
            print(f"{name}: {checked - before} checks, {note}")
    print(f"\n{checked} checks, {len(problems)} problem(s)")
    for p in problems:
        print(" -", p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
