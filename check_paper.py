#!/usr/bin/env python
"""Checks paper mode (premarket_scanner/paper.py) on a stand-in for the MT5 terminal.

    python check_paper.py

1. A market made by hand, fed one bar at a time: after every bar the record must say what a person
   following the rule on paper would know at that moment (nothing, a signal waiting for the next
   open, a trade open with its stop, an exit already decided, a trade closed with its result).
2. Gold bars (the saved ones, or made-up bars when there are none): the clock is moved in uneven
   steps through weeks of bars for the three rule files the bot starts with. On the way and at the
   end the record must be the rule lab's own run on the bars that had closed, trade for trade, from
   a lab that shares nothing with paper mode. A record must never change afterwards; MT5 closed
   for a stretch and a newest bar full of wild numbers must change nothing; a replay that starts
   thousands of bars earlier must give the same trades.
3. Bar by bar on the same gold bars: every signal announced as waiting is filled at the next open,
   every entry was announced, every exit announced as decided happens at the next open.
4. The edges: the newest bar inside its grace period, a quiet market, mistakes in PAPER_RULES, a
   rule file edited, renamed, gone and back, a run taken off the list, history that no longer
   reaches the anchor, bars of the past that change, two files with one name, the cost setting.
5. That nothing here can send an order: the module's text, the calls made to the terminal, the
   files written.
6. The texts for Telegram and what the dashboard is given.

Nothing here reads MT5, Telegram or the real data folder. Exit code 1 when anything differs.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

import rule_lab
from premarket_scanner import config, mt5_source, paper
from premarket_scanner import telegram_notify as tg

ROOT = Path(__file__).parent
KIND = [("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("tick_volume", "i8")]
EPOCH = pd.Timestamp("1970-01-01")
problems: list[str] = []
checked = 0


def expect(label: str, got, want, tol: float = 1e-9) -> None:
    global checked
    checked += 1
    if isinstance(want, float) and isinstance(got, (int, float)) and not isinstance(got, bool):
        ok = math.isclose(float(got), want, rel_tol=tol, abs_tol=tol)
    elif isinstance(want, (list, tuple)) and isinstance(got, (list, tuple)) and len(got) == len(want) and want \
            and all(isinstance(w, float) for w in want):
        ok = all(isinstance(g, (int, float)) and math.isclose(float(g), w, rel_tol=tol, abs_tol=tol) for g, w in zip(got, want))
    else:
        ok = got == want
    if not ok:
        problems.append(f"{label}: got {got!r}, expected {want!r}")


# The stand-in terminal -----------------------------------------------------------------
class Terminal:
    """Bars as MT5 hands them out: stamped with the broker's clock, the newest one still forming. A forming
    bar here carries wild numbers, so anything that reads it shows up at once."""
    ALLOWED = {"symbol_select", "copy_rates_from_pos", "copy_rates_range", "symbol_info"}

    def __init__(self) -> None:
        self.series: dict[tuple[str, str], np.ndarray] = {}
        self.now = 0                                   # the broker's clock, as a bar stamp
        self.delay = 0                                 # seconds before a new bar shows up (no tick yet)
        self.oldest: dict[tuple[str, str], int] = {}   # history before this stamp is gone
        self.exclusive = False                         # a range request leaves out the bar it was asked to start at
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        if name.startswith("TIMEFRAME_"):
            return name[10:]
        self.calls.append(name)
        raise AttributeError(f"paper mode asked the terminal for {name}")

    def _rows(self, symbol: str, tf: str) -> np.ndarray:
        rows = self.series.get((symbol, tf))
        if rows is None:
            return np.zeros(0, dtype=KIND)
        rows = rows[(rows["time"] + self.delay <= self.now) & (rows["time"] >= self.oldest.get((symbol, tf), 0))].copy()
        if len(rows) and self.now < rows["time"][-1] + paper.TIMEFRAMES[tf] * 60:       # still forming
            o = rows["open"][-1]
            rows[-1] = (rows["time"][-1], o, o + 500.0, o - 500.0, o + 123.45, 1)
        return rows

    def symbol_select(self, symbol, on):
        self.calls.append("symbol_select")
        return True

    def symbol_info(self, symbol):
        self.calls.append("symbol_info")
        return argparse.Namespace(digits=2)

    def copy_rates_from_pos(self, symbol, tf, start, count):
        self.calls.append("copy_rates_from_pos")
        rows = self._rows(symbol, tf)
        return rows[-count:] if len(rows) and start == 0 else None

    def copy_rates_range(self, symbol, tf, date_from, date_to):
        self.calls.append("copy_rates_range")
        rows = self._rows(symbol, tf)
        rows = rows[(rows["time"] >= int(date_from.timestamp()) + int(self.exclusive)) & (rows["time"] <= int(date_to.timestamp()))]
        return rows if len(rows) else None


class World:
    """A terminal, a clock, an empty data folder and a list of what would have gone to Telegram."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.terminal, self.connected, self.sent = folder, Terminal(), True, []
        config.DATA_DIR = folder / "data"
        config.EA_FILES_DIR = str(folder / "ea")
        config.PAPER_ENABLED, config.PAPER_NOTIFY, config.PAPER_COST, config.PAPER_RULES = True, True, 0.30, []
        config.SPECIAL_WATCHLIST = ["XAUUSD"]
        mt5_source.connect = lambda: self.connected
        mt5_source._mt5 = lambda: self.terminal
        tg.send_message = lambda text, **kw: self.sent.append((text, kw)) or True

    def tick(self, stamp: int) -> list[str]:
        """One pass with the broker's clock at ``stamp``."""
        self.terminal.now = stamp
        return paper.tick(now=mt5_source.server_to_utc(stamp))

    def run(self, name: str) -> dict:
        state = paper.load()
        return next(r for r in state["runs"].values() if r["name"] == name)


def stamps(index: pd.DatetimeIndex) -> np.ndarray:
    return ((index - EPOCH) // pd.Timedelta("1s")).to_numpy("int64")


def as_rates(bars: pd.DataFrame) -> np.ndarray:
    out = np.zeros(len(bars), dtype=KIND)
    out["time"] = stamps(bars.index)
    for k in ("open", "high", "low", "close"):
        out[k] = bars[k].to_numpy(float)
    out["tick_volume"] = 1
    return out


def utc_of(stamp: int) -> str:
    """A bar stamp as real UTC, worked out with pandas (paper mode uses the datetime module)."""
    wall = pd.Timestamp(int(stamp), unit="s")
    return wall.tz_localize(config.MT5_SERVER_TZ).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%S+00:00")


def lab_trades(rates: np.ndarray, start: int, anchor: int, upto: int, tf: str, path: Path, cost: float) -> list[dict]:
    """The rule lab's own run on the bars from ``anchor`` to the last one opened before ``upto``, counting from ``start``."""
    rows = rates[(rates["time"] >= anchor) & (rates["time"] < upto)]
    bars = pd.DataFrame({k: rows[k] for k in ("open", "high", "low", "close")}, index=pd.to_datetime(rows["time"], unit="s"))
    args = argparse.Namespace(tz=config.MT5_SERVER_TZ, warmup=int(np.searchsorted(rows["time"], start)), cost=cost, fee_pct=0.0, fill="next_open",
                              side=None, weekend_flat=False, no_entry_min=60.0, flat_min=15.0, symbol="XAUUSD", timeframe=tf, levels_from="fill")
    if args.warmup >= len(rows) - 2:
        return []
    res = rule_lab.Lab(bars, paper.TIMEFRAMES[tf], args).run(rule_lab.read_strategy(path))
    wall = lambda text: utc_of(int((pd.Timestamp(text) - EPOCH) // pd.Timedelta("1s")))                 # noqa: E731
    return [{"side": t.side, "entry_time": wall(t.entry_time), "entry": t.entry, "stop": t.stop, "target": t.target, "exit_time": wall(t.exit_time),
             "exit": t.exit_price, "reason": t.exit_reason, "r": t.r_multiple, "pct": t.pct_return, "bars": t.bars_held} for t in res.trades]


# 1. A market made by hand -------------------------------------------------------------
# 400 quiet bars, then 30 closes; every bar opens at the close before it. The close crosses above 100.5 on
# bars 4, 12, 19 and 24 of the 30.
CLOSES = [100, 100, 100, 100, 101, 102, 103, 100, 100, 100, 100, 100, 101, 100.8, 100.6, 100, 100, 100, 100, 101,
          102, 103, 104, 100, 101, 100, 99, 100, 100, 100]
QUIET, STEP = 400, 900
TOY = "name: toy\nlong: close crosses_above 100.5\nopposite: off\nstop loss: 50\nmax bars: 2\n"
TOY_STOP = "name: toy_stop\nlong: close crosses_above 100.5\nopposite: off\nstop loss: 1\n"


def toy_rates(closes: list[float] = CLOSES) -> np.ndarray:
    rows, before = [], 100.0
    for c in [100.0] * QUIET + list(closes):
        rows.append((before, max(before, c) + 0.1, min(before, c) - 0.1, c))
        before = c
    return as_rates(pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=pd.date_range("2026-03-02 00:00", periods=len(rows), freq="15min")))


def after(rates: np.ndarray, r: int) -> int:
    """Two minutes into the bar that follows bar ``r`` of the 30: bar ``r`` has just closed."""
    return int(rates["time"][QUIET + r]) + STEP + 120


def toy_world(folder: Path, cost: float = 0.0) -> tuple[World, np.ndarray]:
    folder.mkdir(parents=True, exist_ok=True)
    w = World(folder)
    rates = toy_rates()
    w.terminal.series[("XAUUSD", "M15")] = rates
    (folder / "toy.txt").write_text(TOY, encoding="utf-8")
    (folder / "toy_stop.txt").write_text(TOY_STOP, encoding="utf-8")
    config.PAPER_RULES, config.PAPER_COST = [f"{folder / 'toy.txt'}@M15", f"{folder / 'toy_stop.txt'}@m15@xauusd"], cost
    return w, rates


def check_by_hand(folder: Path) -> None:
    w, rates = toy_world(folder)
    at = lambda r: utc_of(int(rates["time"][QUIET + r]))               # noqa: E731
    pct = lambda gain: gain / 101.0 * 100.0                            # noqa: E731
    first = w.tick(int(rates["time"][QUIET]) + 120)                    # the first of the 30 bars is forming
    run = w.run("toy")
    expect("started: counting from the bar that is forming", (run["start_utc"], run["bars"], run["trades"], run["open"], run["pending"], first),
           (at(0), 0, [], None, 0, []))
    expect("started: the replay begins well before, with room to spare", (run["need"], (run["start"] - run["anchor"]) // STEP), (300, 300 + paper.MARGIN + 1))
    seen: dict[int, dict] = {}
    notes: dict[int, list[str]] = {}
    for r in range(30):
        notes[r] = w.tick(after(rates, r))
        seen[r] = w.run("toy")
    shape = lambda r: (len(seen[r]["trades"]), (seen[r]["open"] or {}).get("entry_time"), (seen[r]["open"] or {}).get("closing"), seen[r]["pending"])       # noqa: E731
    expect("bars 0 to 3: nothing", [shape(r) for r in range(4)], [(0, None, None, 0)] * 4)
    expect("bar 4 closes above 100.5: a buy waits for the next open", shape(4), (0, None, None, 1))
    expect("bar 5: bought at its open", shape(5), (0, at(5), "", 0))
    pos = seen[5]["open"]
    expect("... at 101 with the stop 50% below, no target, one bar held", (pos["side"], pos["entry"], pos["stop"], pos["target"], pos["bars"]), ("long", 101.0, 50.5, None, 1))
    expect("... worth +0.99% at that bar's close of 102", pos["now_pct"], pct(1.0))
    expect("bar 6: two bars held, the exit is decided for the next open", shape(6), (0, at(5), "time", 0))
    expect("... worth +1.98% at 103, 0.0396R", [seen[6]["open"]["now_pct"], seen[6]["open"]["now_r"]], [pct(2.0), 2.0 / 50.5])
    expect("bar 7: sold at its open", shape(7), (1, None, None, 0))
    t = seen[7]["trades"][0]
    expect("... the first trade", (t["side"], t["entry_time"], t["entry"], t["stop"], t["target"], t["exit_time"], t["exit"], t["reason"], t["bars"]),
           ("long", at(5), 101.0, 50.5, None, at(7), 103.0, "time", 2))
    expect("... its result", [t["pct"], t["r"]], [pct(2.0), 2.0 / 50.5])
    expect("the second trade, a loss", [shape(12), shape(13), shape(14), shape(15)], [(1, None, None, 1), (1, at(13), "", 0), (1, at(13), "time", 0), (2, None, None, 0)])
    expect("... worth -0.40% before it is sold at 100.6", [seen[14]["open"]["now_pct"], seen[15]["trades"][1]["exit"], seen[15]["trades"][1]["pct"]], [pct(-0.4), 100.6, pct(-0.4)])
    expect("the third and fourth", [shape(19), shape(20), shape(22), shape(24), shape(25), shape(27), shape(29)],
           [(2, None, None, 1), (2, at(20), "", 0), (3, None, None, 0), (3, None, None, 1), (3, at(25), "", 0), (4, None, None, 0), (4, None, None, 0)])
    done = seen[29]
    expect("four trades: +2, -0.4, +2, -2 on 101", [x["pct"] for x in done["trades"]], [pct(2.0), pct(-0.4), pct(2.0), pct(-2.0)])
    expect("the summary", [float(done["stats"]["trades"]), done["stats"]["win_rate_pct"], done["stats"]["total_pct"], done["stats"]["total_r"]], [4.0, 50.0, pct(1.6), 1.6 / 50.5])
    expect("read up to the last closed bar", (done["bars"], done["last_bar"], done["price"]), (30, utc_of(int(rates["time"][QUIET + 29]) + STEP), 100.0))
    # the notes, in the order things became known; a pass with nothing new says nothing
    kind = lambda m: "opened" if m.splitlines()[1].startswith("เปิดไม้ซื้อ") else "closed" if m.splitlines()[1].startswith("ปิดไม้ซื้อ") else m       # noqa: E731
    mine = {r: [kind(m) for m in notes[r] if "· toy ·" in m] for r in range(30)}
    expect("a note when a trade is opened and when it is closed, once", {r: v for r, v in mine.items() if v},
           {5: ["opened"], 7: ["closed"], 13: ["opened"], 15: ["closed"], 20: ["opened"], 22: ["closed"], 25: ["opened"], 27: ["closed"]})
    expect("the same moment again: nothing new, the record as it was", (w.tick(after(rates, 29)), w.run("toy")["trades"] == done["trades"]), ([], True))
    expect("notes went to the owner only", (len(w.sent) > 0, all(kw == {"admin_only": True} for _, kw in w.sent)), (True, True))
    config.PAPER_NOTIFY = False
    quiet = World(folder / "quiet")
    quiet.terminal.series[("XAUUSD", "M15")] = rates
    config.PAPER_RULES, config.PAPER_COST, config.PAPER_NOTIFY = [f"{folder / 'toy.txt'}@M15"], 0.0, False
    quiet.tick(int(rates["time"][QUIET]) + 120)
    told = quiet.tick(after(rates, 29))
    expect("without PAPER_NOTIFY the notes are made and not sent", (len(told), quiet.sent), (4, []))
    expect("one pass over all 30 bars gives the record of 30 passes", quiet.run("toy")["trades"], done["trades"])

    # the second file: a 1% stop instead of a time limit. Bars 7, 15 and 23 fall through 99.99; the last trade is stopped on its own entry bar
    stop = World(folder / "stop")
    stop.terminal.series[("XAUUSD", "M15")] = rates
    config.PAPER_RULES, config.PAPER_COST, config.PAPER_NOTIFY = [f"{folder / 'toy_stop.txt'}@m15@xauusd"], 0.0, False
    stop.tick(int(rates["time"][QUIET]) + 120)
    stop.tick(after(rates, 29))
    got = stop.run("toy_stop")
    expect("stopped trades", [(x["entry_time"], x["exit_time"], x["exit"], x["reason"]) for x in got["trades"]],
           [(at(5), at(7), 99.99, "stop"), (at(13), at(15), 99.99, "stop"), (at(20), at(23), 99.99, "stop"), (at(25), at(25), 99.99, "stop")])
    expect("... each one R lost", [x["r"] for x in got["trades"]] + [got["trades"][0]["pct"]], [-1.0, -1.0, -1.0, -1.0, -1.0], tol=1e-9)
    expect("the key and the symbol as written in the list", (got["key"], got["symbol"], got["timeframe"]), ("toy_stop@M15@XAUUSD", "XAUUSD", "M15"))

    # both sides. Closes 100, 101, 101, 99, 98, 98.5, 101, 102, 102, 100.2, 101, 101, 101: bought after bar 1, turned short at
    # bar 4's open (99), turned long again at bar 7's open (101); bar 10 crosses above 100.5 once more while the long is held
    both = World(folder / "both")
    turns = toy_rates([100, 101, 101, 99, 98, 98.5, 101, 102, 102, 100.2, 101, 101, 101])
    both.terminal.series[("XAUUSD", "M15")] = turns
    (folder / "toy_both.txt").write_text("name: toy_both\nlong: close crosses_above 100.5\nshort: close crosses_below 99.5\nopposite: on\nstop loss: 50\n", encoding="utf-8")
    config.PAPER_RULES, config.PAPER_COST, config.PAPER_NOTIFY = [f"{folder / 'toy_both.txt'}@M15"], 0.0, False
    tat = lambda r: utc_of(int(turns["time"][QUIET + r]))              # noqa: E731
    both.tick(int(turns["time"][QUIET]) + 120)
    step = {}
    for r in range(13):
        both.tick(after(turns, r))
        step[r] = both.run("toy_both")
    look = lambda r: (len(step[r]["trades"]), (step[r]["open"] or {}).get("side"), (step[r]["open"] or {}).get("entry_time"),          # noqa: E731
                      (step[r]["open"] or {}).get("closing"), step[r]["pending"])
    expect("long after bar 1", [look(1), look(2)], [(0, None, None, None, 1), (0, "long", tat(2), "", 0)])
    expect("bar 3 closes under 99.5: the long will be closed and a short opened at the next open", look(3), (0, "long", tat(2), "opposite", -1))
    expect("bar 4: both at 99", look(4), (1, "short", tat(4), "", 0))
    first = step[4]["trades"][0]
    expect("... the long lost 2 on 101", (first["side"], first["exit_time"], first["exit"], first["reason"], round(first["pct"], 9)), ("long", tat(4), 99.0, "opposite", round(-2 / 101 * 100, 9)))
    short = step[4]["open"]
    expect("... the short: stop 50% above, in profit when the price falls", [short["entry"], short["stop"], short["now_pct"], short["now_r"]], [99.0, 148.5, 1 / 99 * 100, 1 / 49.5])
    expect("... half of that a bar later at 98.5", step[5]["open"]["now_pct"], 0.5 / 99 * 100)
    expect("bar 6 closes over 100.5: turned again at bar 7's open", [look(6), look(7)], [(1, "short", tat(4), "opposite", 1), (2, "long", tat(7), "", 0)])
    second = step[7]["trades"][1]
    expect("... the short lost 2 on 99", (second["side"], second["exit"], round(second["pct"], 9), round(second["r"], 9)), ("short", 101.0, round(-2 / 99 * 100, 9), round(-2 / 49.5, 9)))
    expect("bar 10 crosses above 100.5 again while the long is held: nothing waits, nothing changes", [look(9), look(10), look(12)],
           [(2, "long", tat(7), "", 0)] * 3)

    # a rule that reads the clock. The rule language counts hours in UTC and the broker's clock is two hours ahead in
    # March: bar 4 opens at 05:00 on the broker's clock, which is 03:00 UTC, so "hour >= 5" leaves the first signal out
    hours = World(folder / "hours")
    hours.terminal.series[("XAUUSD", "M15")] = rates
    (folder / "toy_hour.txt").write_text(TOY.replace("name: toy", "name: toy_hour").replace("100.5", "100.5 and hour >= 5"), encoding="utf-8")
    config.PAPER_RULES, config.PAPER_COST, config.PAPER_NOTIFY = [f"{folder / 'toy_hour.txt'}@M15"], 0.0, False
    hours.tick(int(rates["time"][QUIET]) + 120)
    hours.tick(after(rates, 29))
    expect("the broker's clock of the four signal bars", [pd.Timestamp(int(rates["time"][QUIET + r]), unit="s").strftime("%H:%M") for r in (4, 12, 19, 24)],
           ["05:00", "07:00", "08:45", "10:00"])
    expect("hours are UTC hours: the signal at 03:00 UTC is not taken", [x["entry_time"] for x in hours.run("toy_hour")["trades"]], [at(13), at(20), at(25)])


# 2. Gold bars against the lab -----------------------------------------------------------
RULES = {"ema9_21_rsi": ("rules/ema9_21_rsi.txt", "M15"), "pjwins_as_vembit_wrote": ("rules/pjwins_as_vembit_wrote.txt", "M15"),
         "macd_rsi": ("rules/vembit/macd_rsi.txt", "H1")}


def gold() -> tuple[dict[str, np.ndarray], str]:
    """About 14 weeks of M15 bars and the hourly bars of the same weeks, with earlier history for both."""
    files = {tf: ROOT / "output" / f"bars_vol_XAUUSD_{tf}.csv" for tf in ("M15", "H1")}
    if all(p.exists() for p in files.values()):
        m15 = pd.read_csv(files["M15"], index_col=0, parse_dates=True).tail(16000)
        h1 = pd.read_csv(files["H1"], index_col=0, parse_dates=True)
        return {"M15": as_rates(m15), "H1": as_rates(h1[h1.index >= m15.index[0] - pd.Timedelta(days=120)])}, "saved gold bars"
    rnd, price, rows = random.Random(7), 2000.0, []
    index = [t for t in pd.date_range("2026-01-05", periods=40000, freq="15min") if t.dayofweek < 5][:16000]
    for _ in index:
        o = price
        price += rnd.gauss(0, 1.5)
        rows.append((o, max(o, price) + abs(rnd.gauss(0, 0.5)), min(o, price) - abs(rnd.gauss(0, 0.5)), price))
    m15 = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=pd.DatetimeIndex(index))
    hours = m15.resample("60min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    return {"M15": as_rates(m15), "H1": as_rates(hours)}, "made-up bars"


def check_against_lab(folder: Path) -> str:
    rates, source = gold()
    w = World(folder)
    for tf, rows in rates.items():
        w.terminal.series[("XAUUSD", tf)] = rows
    config.PAPER_RULES, config.PAPER_NOTIFY = [f"{path}@{tf}" for path, tf in RULES.values()], False
    m15 = rates["M15"]
    born = 9000                                                      # the M15 bar forming when the runs are first seen
    rnd = random.Random(3)
    w.tick(int(m15["time"][born]) + 400)
    begun = {name: w.run(name) for name in RULES}
    expect("three runs started", sorted(begun), sorted(RULES))
    for name, (path, tf) in RULES.items():
        r, rows = begun[name], rates[tf]
        forming = int(rows["time"][np.searchsorted(rows["time"], int(m15["time"][born]) + 400, side="right") - 1])
        expect(f"{name}: counts from the bar forming at that moment", (r["start"], r["timeframe"], r["cost"]), (forming, tf, 0.30))
        expect(f"{name}: warm-up before the start as the lab asks, and a margin",
               (r["need"], int(np.searchsorted(rows["time"], r["start"]) - np.searchsorted(rows["time"], r["anchor"]))),
               (rule_lab.warmup_bars(rule_lab.read_strategy(ROOT / path), rule_lab.read_strategy(ROOT / path).check()), r["need"] + paper.MARGIN + 1))

    i, passes, recorded, compared = born, 0, {name: [] for name in RULES}, 0
    opened: dict[tuple[str, str], dict] = {}
    while i < len(m15) - 1:
        i = min(i + rnd.randint(1, 60), len(m15) - 1)
        stamp = int(m15["time"][i]) + rnd.choice([1, 21, 120, 400, 880])            # somewhere inside bar i
        if 100 <= passes < 130:                                                     # MT5 closed for thirty passes
            w.connected = False
        else:
            w.connected = True
        w.tick(stamp)
        passes += 1
        for name, (path, tf) in RULES.items():
            run = w.run(name)
            was = recorded[name]
            if run["trades"][:len(was)] != was or run["revised"] or run["problem"]:
                problems.append(f"{name}: pass {passes} changed what was recorded before (revised {run['revised']}, problem {run['problem']})")
                return source
            recorded[name] = run["trades"]
            if run["open"]:
                opened[(name, run["open"]["entry_time"])] = run["open"]
            if passes % 40 == 0 and w.connected:
                want = lab_trades(rates[tf], run["start"], run["anchor"], w.terminal.now - paper.TIMEFRAMES[tf] * 60 - paper.GRACE_S + 1,
                                  tf, ROOT / path, 0.30)
                expect(f"{name}: pass {passes} is the lab's run on the bars closed by then", run["trades"], want)
                compared += 1
    global checked
    checked += 1                                                                    # no pass changed an earlier record
    during = w.run("ema9_21_rsi")
    expect("MT5 closed for thirty passes: the bars of that time were replayed afterwards", (passes > 200, during["problem"], during["revised"]), (True, None, 0))
    total = 0
    for name, (path, tf) in RULES.items():
        run, rows = w.run(name), rates[tf]
        want = lab_trades(rows, run["start"], run["anchor"], w.terminal.now - paper.TIMEFRAMES[tf] * 60 - paper.GRACE_S + 1, tf, ROOT / path, 0.30)
        expect(f"{name}: at the end, the lab's own trades", (run["trades"] == want, len(want) > 0), (True, True))
        far = lab_trades(rows, run["start"], int(rows["time"][0]), w.terminal.now - paper.TIMEFRAMES[tf] * 60 - paper.GRACE_S + 1, tf, ROOT / path, 0.30)
        same = [(a["entry_time"], a["exit_time"], a["side"], a["entry"], a["exit"], a["reason"]) for a in far] == \
               [(a["entry_time"], a["exit_time"], a["side"], a["entry"], a["exit"], a["reason"]) for a in want]
        expect(f"{name}: a replay from the first bar there is gives the same trades", same, True)
        shown = [(t, opened[(name, t["entry_time"])]) for t in run["trades"] if (name, t["entry_time"]) in opened]
        expect(f"{name}: a trade shown as open was later recorded with the same entry and stop",
               (len(shown) > 0, all(t["entry"] == o["entry"] and t["stop"] == o["stop"] and t["side"] == o["side"] and t["target"] == o["target"] for t, o in shown)), (True, True))
        stats = run["stats"]
        expect(f"{name}: the summary is the trades added up", [float(stats["trades"]), stats["total_pct"], stats["total_r"]],
               [float(len(want)), math.fsum(t["pct"] for t in want), math.fsum(t["r"] for t in want)])
        total += len(want)
    return f"{source}, {passes} passes, {total} trades, {compared} comparisons on the way"


# 3. Bar by bar -------------------------------------------------------------------------
def check_bar_by_bar(folder: Path) -> None:
    rates, _ = gold()
    m15 = rates["M15"]
    w = World(folder)
    w.terminal.series[("XAUUSD", "M15")] = m15
    config.PAPER_RULES, config.PAPER_NOTIFY = ["rules/ema9_21_rsi.txt@M15", "rules/pjwins_as_vembit_wrote.txt@M15"], False
    born, bars = 9000, 1500
    w.tick(int(m15["time"][born]) + 60)
    valued: list[tuple[str, bool]] = []
    waiting: dict[str, dict[int, int]] = {"ema9_21_rsi": {}, "pjwins_as_vembit_wrote": {}}       # next bar's stamp -> side announced
    closing: dict[str, dict[int, tuple]] = {"ema9_21_rsi": {}, "pjwins_as_vembit_wrote": {}}     # next bar's stamp -> (entry, reason)
    for i in range(born, born + bars):
        w.tick(int(m15["time"][i + 1]) + 60)                                                     # bar i has closed, bar i + 1 is forming
        for name in waiting:
            run = w.run(name)
            held = run["open"]
            if held:                                                                             # worth what closing at bar i's close would give
                gain = (float(m15["close"][i]) - held["entry"]) * (1 if held["side"] == "long" else -1) - 0.30
                valued.append((held["side"], math.isclose(held["now_pct"], gain / held["entry"] * 100, abs_tol=1e-9)
                               and math.isclose(held["now_r"], gain / abs(held["entry"] - held["stop"]), abs_tol=1e-9)))
            if run["pending"]:
                waiting[name][int(m15["time"][i + 1])] = run["pending"]
            if run["open"] and run["open"]["closing"]:
                closing[name][int(m15["time"][i + 1])] = (run["open"]["entry_time"], run["open"]["closing"])
    expect("an open trade's value, long or short, is the last close against its entry less the cost",
           (sum(1 for s, _ in valued if s == "long") > 50, sum(1 for s, _ in valued if s == "short") > 50, all(ok for _, ok in valued)), (True, True, True))
    for name in waiting:
        run = w.run(name)
        entries = {t["entry_time"]: (1 if t["side"] == "long" else -1) for t in run["trades"] + ([run["open"]] if run["open"] else [])}
        last = utc_of(int(m15["time"][born + bars]))                                             # an entry on the bar still forming is not there yet
        said = {utc_of(k): v for k, v in waiting[name].items() if utc_of(k) != last}
        expect(f"{name}: every signal said to be waiting was filled at the next open, on that side", (len(said) > 5, {k: entries.get(k) for k in said}), (True, said))
        expect(f"{name}: every entry had been announced the bar before", sorted(entries), sorted(said))
        exits = {t["exit_time"]: (t["entry_time"], t["reason"]) for t in run["trades"] if t["reason"] not in ("stop", "target")}
        told = {utc_of(k): v for k, v in closing[name].items() if utc_of(k) != last}
        expect(f"{name}: every exit said to be decided happened at the next open, for that reason", (len(told) >= 3, told), (True, exits))


# 4. The edges ----------------------------------------------------------------------------
def check_edges(folder: Path) -> None:
    # the newest bar: closed once a newer one exists, or 20 seconds after its end when the market is quiet
    rows = toy_rates()[:5]
    end = int(rows["time"][-1]) + STEP
    expect("grace: 19 seconds after its end the newest bar is not read yet", paper.closed_count(rows, STEP, end + 19), 4)
    expect("grace: at 20 seconds it is", paper.closed_count(rows, STEP, end + 20), 5)
    expect("grace: while it forms", paper.closed_count(rows, STEP, end - 1), 4)
    expect("grace: no rows", (paper.closed_count(rows[:0], STEP, end), paper.closed_count(None, STEP, end)), (0, 0))

    w, rates = toy_world(folder / "grace")
    config.PAPER_RULES = [f"{folder / 'grace' / 'toy.txt'}@M15"]
    w.tick(int(rates["time"][QUIET]) + 120)
    w.terminal.delay = 30                                             # the next bar's first tick comes 30 seconds late
    w.tick(int(rates["time"][QUIET + 4]) + STEP + 5)
    expect("a bar that ended 5 seconds ago, with no newer bar yet, is not read", (w.run("toy")["bars"], w.run("toy")["pending"]), (4, 0))
    w.tick(int(rates["time"][QUIET + 4]) + STEP + 25)
    expect("... 25 seconds after its end it is", (w.run("toy")["bars"], w.run("toy")["pending"]), (5, 1))
    w.terminal.delay = 0

    # a closed market: the run is first seen an hour after the last bar closed. It counts from the slot the clock is in,
    # so the first bar read is the first one of the reopened market
    q, rates = toy_world(folder / "quiet")
    config.PAPER_RULES = [f"{folder / 'quiet' / 'toy.txt'}@M15"]
    late = rates.copy()
    late["time"][QUIET + 4:] += 7200                                  # the market reopens two hours after bar 3 ended
    q.terminal.series[("XAUUSD", "M15")] = late
    seen = int(late["time"][QUIET + 3]) + STEP + 3600                 # an hour into the closed stretch
    q.tick(seen + 130)
    expect("first seen in a closed market: counts from the slot the clock is in, with no bar yet",
           (q.run("toy")["start"], q.run("toy")["bars"], q.run("toy")["problem"]), (seen, 0, None))
    q.tick(int(late["time"][QUIET + 29]) + STEP + 120)
    expect("... and then the same four trades", [round(t["pct"], 9) for t in q.run("toy")["trades"]], [round(g / 101 * 100, 9) for g in (2.0, -0.4, 2.0, -2.0)])

    # a terminal that has just been opened and still shows the bars it had when it was closed: the count starts now all the same
    s, rates = toy_world(folder / "stale")
    config.PAPER_RULES = [f"{folder / 'stale' / 'toy.txt'}@M15"]
    s.terminal.delay = 5 * STEP                                       # during bar 8 it shows nothing after bar 3
    s.tick(int(rates["time"][QUIET + 8]) + 120)
    run = s.run("toy")
    expect("a terminal that has not caught up: the run counts from the bar the clock is in, not from where the terminal stopped",
           (run["start"], run["bars"], run["trades"], run["problem"]), (int(rates["time"][QUIET + 8]), 0, [], None))
    s.terminal.delay = 0
    s.tick(after(rates, 29))
    run = s.run("toy")
    expect("... caught up: the signal of bar 4, from before the run began, is not in the record",
           ([t["exit"] for t in run["trades"]], run["bars"], run["revised"]), ([100.6, 103.0, 99.0], 22, 0))
    expect("... and no trade starts before the run was first seen", all(t["entry_time"] >= run["start_utc"] for t in run["trades"]), True)

    # this PC's clock a little behind the broker's: the terminal already forms a bar the clock has not reached
    b, rates = toy_world(folder / "behind")
    config.PAPER_RULES = [f"{folder / 'behind' / 'toy.txt'}@M15"]
    b.terminal.now = int(rates["time"][QUIET + 8]) + 20
    paper.tick(now=mt5_source.server_to_utc(int(rates["time"][QUIET + 8]) - 10))
    expect("a clock thirty seconds behind the terminal: the run counts from the bar the terminal is forming",
           (b.run("toy")["start"], b.run("toy")["bars"]), (int(rates["time"][QUIET + 8]), 0))

    # MT5 closed when the bot starts: nothing begins, nothing is lost
    c, rates = toy_world(folder / "closed")
    config.PAPER_RULES = [f"{folder / 'closed' / 'toy.txt'}@M15"]
    c.connected = False
    c.tick(int(rates["time"][QUIET]) + 120)
    state = paper.load()
    expect("MT5 closed: no run yet, said as waiting", (state["runs"], state["connected"], "รอ MT5 เปิดเพื่อเริ่ม" in paper.status_text()), ({}, False, True))
    c.connected = True
    c.tick(int(rates["time"][QUIET + 10]) + 120)
    expect("MT5 opened later: the count starts then, not earlier", (c.run("toy")["start"], c.run("toy")["trades"]), (int(rates["time"][QUIET + 10]), []))
    c.connected = False
    before = c.run("toy")
    c.tick(after(rates, 20))
    expect("MT5 closed again: the record stays, and says so", (c.run("toy") == before, paper.load()["connected"], "MT5 ปิดอยู่" in paper.status_text()), (True, False, True))
    c.connected = True
    c.tick(after(rates, 29))
    expect("... back: the bars of the gap are replayed (entries on bars 13, 20 and 25)", [t["entry"] for t in c.run("toy")["trades"]], [101.0, 101.0, 101.0])

    # the list in PAPER_RULES
    e, rates = toy_world(folder / "list")
    base = folder / "list"
    (base / "broken.txt").write_text("name: broken\nlong: close crosses_above\nstop loss: 1\n", encoding="utf-8")
    (base / "twin.txt").write_text(TOY.replace("max bars: 2", "max bars: 3"), encoding="utf-8")
    config.PAPER_RULES = [f"{base / 'toy.txt'}@M15", "rules/ema9_21_rsi.txt", f"{base / 'toy.txt'}@M1", f"{base / 'nowhere.txt'}@M15",
                          f"{base / 'broken.txt'}@M15", f"{base / 'twin.txt'}@M15", f"{base / 'toy.txt'}@H1"]
    e.tick(int(rates["time"][QUIET]) + 120)
    state = paper.load()
    errors = "\n".join(state["errors"])
    expect("a list with mistakes: the good entry runs", sorted(state["runs"]), ["toy@M15@XAUUSD"])
    for part in ("ต้องเขียนเป็น ไฟล์กฎ@กรอบเวลา", "กรอบเวลา M1 ใช้กับโหมดกระดาษไม่ได้", "ไม่พบไฟล์กฎ nowhere.txt", "broken.txt", "มีอีกรายการชื่อ toy", "ไม่พอสำหรับกฎนี้"):
        expect(f"... and the list says: {part}", part in errors, True)
    expect("... six mistakes, each once", len(state["errors"]), 6)

    # a rule file edited, renamed, gone and back; a run taken off the list
    config.PAPER_RULES = [f"{base / 'toy.txt'}@M15"]
    e.tick(after(rates, 10))
    one = e.run("toy")
    expect("before the edit: one trade", (len(one["trades"]), one["fingerprint"] == paper.fingerprint(*_read(base / "toy.txt"), "M15", "XAUUSD")), (1, True))
    (base / "toy.txt").write_text("# a new comment\n" + TOY.replace("name: toy", "name: toy\nnote: said differently") .replace("crosses_above", "crosses_up"), encoding="utf-8")
    e.tick(after(rates, 11))
    expect("a comment, a note and another word for the same rule: the run goes on", (e.run("toy")["fingerprint"], len(paper.load()["ended"])), (one["fingerprint"], 0))
    (base / "toy.txt").unlink()
    e.tick(after(rates, 16))
    state = paper.load()
    expect("the file gone: nothing ends, the record stays as it was, the list says why",
           (sorted(state["runs"]), len(state["runs"]["toy@M15@XAUUSD"]["trades"]), any("ไม่พบไฟล์กฎ toy.txt" in x for x in state["errors"])), (["toy@M15@XAUUSD"], 1, True))
    (base / "toy.txt").write_text(TOY, encoding="utf-8")
    e.tick(after(rates, 16))
    expect("the file back: it goes on from the same start", (len(e.run("toy")["trades"]), e.run("toy")["start"], paper.load()["errors"]), (2, one["start"], []))
    (base / "toy.txt").write_text(TOY.replace("max bars: 2", "max bars: 3"), encoding="utf-8")
    e.tick(after(rates, 17))
    state = paper.load()
    new = state["runs"]["toy@M15@XAUUSD"]
    expect("the rule changed: the old run is kept as ended with its trades, a new one counts from now",
           (len(state["ended"]), state["ended"][0]["ended_why"], len(state["ended"][0]["trades"]), new["trades"], new["start"], new["settings"]["max_bars"]),
           (1, "กฎในไฟล์ถูกแก้ จึงเริ่มนับใหม่", 2, [], int(rates["time"][QUIET + 18]), 3))
    config.PAPER_RULES = []
    e.tick(after(rates, 18))
    state = paper.load()
    expect("taken off the list: ended, and said so", (state["runs"], [x["ended_why"] for x in state["ended"]]), ({}, ["ถอดออกจาก PAPER_RULES", "กฎในไฟล์ถูกแก้ จึงเริ่มนับใหม่"]))
    expect("an empty list says how to fill it", "PAPER_RULES ใน .env" in paper.status_text(), True)

    # a terminal whose range request leaves out the bar it is asked to start at: the run settles on what comes back
    x, rates = toy_world(folder / "exclusive")
    config.PAPER_RULES = [f"{folder / 'exclusive' / 'toy.txt'}@M15"]
    x.terminal.exclusive = True
    x.tick(int(rates["time"][QUIET]) + 120)
    x.tick(after(rates, 29))
    run = x.run("toy")
    expect("a range request that leaves out the moment asked for still returns the bar the replay starts at",
           ((run["start"] - run["anchor"]) // STEP, run["problem"], run["reanchored"], run["short_history"], [t["exit"] for t in run["trades"]]),
           (300 + paper.MARGIN + 1, None, 0, 0, [103.0, 100.6, 103.0, 99.0]))

    # history that no longer reaches the bar the replay starts at
    h, rates = toy_world(folder / "history")
    config.PAPER_RULES = [f"{folder / 'history' / 'toy.txt'}@M15"]
    h.tick(int(rates["time"][QUIET]) + 120)
    h.tick(after(rates, 16))
    kept = h.run("toy")
    h.terminal.oldest[("XAUUSD", "M15")] = int(rates["time"][70])                 # 330 bars before the start are left: enough for the rule
    for k in (1, 2):
        h.tick(after(rates, 16 + k))
        run = h.run("toy")
        expect(f"short history, pass {k}: waits, the record untouched", (run["trades"] == kept["trades"], run["anchor"], "ยังมาไม่ครบ" in (run["problem"] or ""), run["reanchored"]),
               (True, kept["anchor"], True, 0))
    h.tick(after(rates, 29))
    run = h.run("toy")
    expect("short history, third pass: the replay starts at the oldest bar there is, the same trades come out",
           (run["anchor"], run["reanchored"], run["problem"], run["revised"], [t["exit"] for t in run["trades"]]), (int(rates["time"][70]), 1, None, 0, [103.0, 100.6, 103.0, 99.0]))
    h.terminal.oldest[("XAUUSD", "M15")] = int(rates["time"][200])                # only 200 bars before the start: too few
    for _ in range(3):
        h.tick(after(rates, 29))
    run = h.run("toy")
    expect("too little history left: the run stops reading and says so", ("สั้นกว่าที่กฎต้องใช้" in (run["problem"] or ""), len(run["trades"]), run["anchor"]), (True, 4, int(rates["time"][70])))
    expect("... in the status too", "⚠ ประวัติแท่ง M15" in paper.status_text(), True)

    # bars of the past that are no longer what they were: the record follows the bars and counts it
    p, rates = toy_world(folder / "past")
    config.PAPER_RULES, config.PAPER_NOTIFY = [f"{folder / 'past' / 'toy.txt'}@M15"], True
    p.tick(int(rates["time"][QUIET]) + 120)
    p.tick(after(rates, 16))
    changed = list(CLOSES)
    changed[6] = 103.5                                                            # the first trade is now sold at 103.5
    p.terminal.series[("XAUUSD", "M15")] = toy_rates(changed)
    notes = p.tick(after(rates, 29))
    run = p.run("toy")
    expect("the past changed: the record is the new bars' record", ([t["exit"] for t in run["trades"]], run["revised"]), ([103.5, 100.6, 103.0, 99.0], 1))
    expect("... and one note says from which trade", [n.splitlines()[1] for n in notes], ["บันทึกถูกคำนวณใหม่ตั้งแต่ไม้ที่ 1 เพราะแท่งราคาย้อนหลังจากโบรกเกอร์เปลี่ยน"])
    expect("... the status keeps the count", "บันทึกถูกคำนวณใหม่ 1 ครั้ง" in paper.status_text(), True)
    config.PAPER_NOTIFY = False

    # the cost: taken when the run starts, and kept
    k, rates = toy_world(folder / "cost", cost=0.30)
    config.PAPER_RULES = [f"{folder / 'cost' / 'toy.txt'}@M15"]
    k.tick(int(rates["time"][QUIET]) + 120)
    config.PAPER_COST = 0.50
    k.tick(after(rates, 6))
    held = k.run("toy")["open"]
    expect("an open trade is valued as if it were closed now, cost included", [held["now_pct"], held["now_r"]], [(2.0 - 0.30) / 101 * 100, 1.7 / 50.5])
    k.tick(after(rates, 29))
    run = k.run("toy")
    expect("cost 0.30 off every trade, whatever the setting says later", [run["cost"]] + [t["pct"] for t in run["trades"]],
           [0.30] + [(g - 0.30) / 101 * 100 for g in (2.0, -0.4, 2.0, -2.0)])
    expect("... and in R", run["trades"][0]["r"], 1.7 / 50.5)


def _read(path: Path):
    s = rule_lab.read_strategy(path)
    return s.check(), s


# 5. No way to an order -------------------------------------------------------------------
def check_no_orders(folder: Path) -> None:
    text = (ROOT / "premarket_scanner" / "paper.py").read_text(encoding="utf-8")
    code = "\n".join(line.split("#", 1)[0] for line in text.split('"""', 2)[2].splitlines())
    for word in ("ea_bridge", "order_send", "order_check", "orders.csv", "write_order", "confirm_trade", "positions_get", "requests"):
        expect(f"the module does not mention {word}", word in code, False)
    w, rates = toy_world(folder)
    w.tick(int(rates["time"][QUIET]) + 120)
    for r in range(30):
        w.tick(after(rates, r))
    expect("the terminal was asked for bars and symbol facts only", sorted(set(w.terminal.calls)), sorted(Terminal.ALLOWED))
    written = sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())
    expect("files written: the record and its log, nothing for the EA", written, ["data/paper_events.jsonl", "data/paper_rules.json", "toy.txt", "toy_stop.txt"])
    kinds = [json.loads(line)["kind"] for line in (folder / "data" / "paper_events.jsonl").read_text(encoding="utf-8").splitlines()]
    # eight trades; the last one of toy_stop is stopped on the bar it was bought on, so no pass ever saw it open
    expect("the log: two runs started, every close once, every trade seen open once", (kinds.count("started"), kinds.count("opened"), kinds.count("closed")), (2, 7, 8))


# 6. Texts ----------------------------------------------------------------------------------
def check_texts(folder: Path) -> None:
    w, rates = toy_world(folder)
    config.PAPER_RULES = [f"{folder / 'toy.txt'}@M15"]
    config.PAPER_ENABLED = False
    expect("switched off: said so", "โหมดกระดาษปิดอยู่ (PAPER_ENABLED=false)" in paper.status_text(), True)
    config.PAPER_ENABLED = True
    w.tick(int(rates["time"][QUIET]) + 120)
    text = paper.status_text()
    thai = lambda stamp: pd.Timestamp(int(stamp), unit="s").tz_localize(config.MT5_SERVER_TZ).tz_convert("Asia/Bangkok").strftime("%d/%m %H:%M")     # noqa: E731
    bar = lambda r: thai(rates["time"][QUIET + r])                                                                                               # noqa: E731
    for part in ("🧾 เทรดกระดาษ: เดินกฎกับราคาจริง ไม่ส่งคำสั่ง", f"• toy · XAUUSD M15 · เริ่ม {bar(0)} น.", "ยังไม่มีไม้ที่ปิด", "ยังไม่มีแท่งที่ปิดหลังเริ่ม", "ไม่ใช่คำแนะนำการลงทุน"):
        expect(f"just started: {part[:40]}", part in text, True)
    w.tick(after(rates, 4))
    expect("a signal waiting", "แท่งล่าสุดให้สัญญาณซื้อ: จะเปิดที่ราคาเปิดแท่งถัดไป" in paper.status_text(), True)
    opened = w.tick(after(rates, 6))
    text = paper.status_text()
    expect("an open trade with its exit decided", f"เปิดอยู่: ซื้อ 101.00 ({bar(5)}) SL 50.50 · ถ้าปิดที่แท่งล่าสุด +1.98% · จะปิดที่ราคาเปิดแท่งถัดไป (ครบจำนวนแท่ง)" in text, True)
    expect("the times are Bangkok's: five hours ahead of the broker's winter clock", (bar(5), pd.Timestamp(int(rates["time"][QUIET + 5]), unit="s").strftime("%d/%m %H:%M")), ("06/03 10:15", "06/03 05:15"))
    expect("the note at the open", opened, [f"🧾 กระดาษ · toy · XAUUSD M15\nเปิดไม้ซื้อ (สมมุติ) ที่ 101.00 เมื่อ {bar(5)} น.\nSL 50.50 · ไม่ตั้ง TP · ไม่มีคำสั่งส่งไป MT5"])
    closed = w.tick(after(rates, 7))
    expect("the note at the close", closed, [f"🧾 กระดาษ · toy · XAUUSD M15\nปิดไม้ซื้อ (สมมุติ) ที่ 103.00 เมื่อ {bar(7)} น. (ครบจำนวนแท่ง) เข้า 101.00\n"
                                              "ผล +1.98% ของราคา = +0.04R หลังหักต้นทุน 0\nรวม 1 ไม้ +1.98% (+0.04R)"])
    w.tick(after(rates, 29))
    text = paper.status_text()
    for part in ("ปิดแล้ว 4 ไม้ ชนะ 50% · รวม +1.58% ของราคา (+0.03R) · เฉลี่ยต่อไม้ +0.396% ±", f"อ่านถึงแท่งที่ปิด {thai(rates['time'][QUIET + 29] + STEP)} น. (30 แท่ง) · ต้นทุนสมมุติ 0 ต่อรอบ",
                 "ยังไม่ถึง 30 ไม้ ผลยังบอกอะไรไม่ได้"):
        expect(f"four trades: {part[:40]}", part in text, True)
    snap = paper.snapshot()
    expect("the dashboard is given JSON a browser reads", json.loads(json.dumps(snap, allow_nan=False, ensure_ascii=False)), snap)
    run = snap["runs"][0]
    expect("... the run, newest trade first, and the warning that four trades are few",
           (snap["enabled"], run["name"], run["stats"]["trades"], [t["exit"] for t in run["recent"]], run["too_few"], snap["min_trades"], snap["waiting"], snap["errors"]),
           (True, "toy", 4, [99.0, 103.0, 100.6, 103.0], True, 30, [], []))
    expect("... the rules as the lab read them", (run["rules"]["long"], run["settings"]["max_bars"], run["settings"]["sl_pct"]), ("close crosses_above 100.5", 2, 50.0))


def main() -> int:
    real = (config.DATA_DIR, config.EA_FILES_DIR)
    counts, note = [], ""
    with tempfile.TemporaryDirectory() as tmp:
        for part in (check_by_hand, check_against_lab, check_bar_by_bar, check_edges, check_no_orders, check_texts):
            folder = Path(tmp) / part.__name__
            folder.mkdir()
            before = checked
            note = part(folder) or note
            assert config.DATA_DIR != real[0] and paper.state_file().parent != real[0], "the real data folder must not be touched"
            counts.append(f"{part.__name__[6:]} {checked - before}")
    print(f"paper mode: {', '.join(counts)} ({note})")
    if problems:
        print(f"\n{len(problems)} PROBLEM(S)")
        for p in problems:
            print(" -", p[:1200])
        return 1
    print(f"\nOK: {checked} checks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
