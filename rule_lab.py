#!/usr/bin/env python
"""Rule lab: write a strategy in the rule language of Vembit's bot builder and replay it on
MT5 bars of our own, over years instead of 30 or 90 days.

    python rule_lab.py rules/ema9_21_rsi.txt                     # XAUUSD M15, the terminal's bars (about 4 years)
    python rule_lab.py rules/ema9_21_rsi.txt --timeframe H1      # M1 M5 M15 M30 H1 H4 D1
    python rule_lab.py rules/*.txt --timeframe M15               # several files: one line each, side by side
    python rule_lab.py --long "close crosses_above ema(50) and rsi(14) > 50" --sl 0.3 --tp 0.6
    python rule_lab.py rules/x.txt --bars-csv output/bars_vol_XAUUSD_M15.csv     # saved bars, no MT5

A rule file is plain text, one "key: value" per line (# starts a comment). The keys are the labels
of Vembit's own form or their short names:

    name: EMA 9/21 with RSI
    long: ema(9) crosses_above ema(21) and rsi(14) > 50      (also: go long when)
    short: ema(9) crosses_below ema(21) and rsi(14) < 50     (also: go short when)
    exit long:                                               (also: close a long when)
    exit short:                                              (also: close a short when)
    opposite: on            close a long when the short entry rule is true, and the reverse
    stop loss: 0.3          percent of the entry price, required
    take profit: 0.6        percent; 0 = none. Used only when no ATR or R target is set
    stop atr: 0             stop this many ATRs from the entry, never farther than the stop loss
    take profit atr: 0      target this many ATRs from the entry
    take profit r: 0        target at this many times the stop distance
    max bars: 0             close a trade after this many bars
    exit hour: -1           daily close: the last bar before this UTC hour takes no new signal, and a
                            trade still open on its close is closed at the next open
    atr period: 14
    side: both              both / long / short

rule_lang.py holds the grammar of the rules themselves and how every value is worked out.

How a strategy is traded here, which is what Vembit's builder describes for its own bots and what
its backtests do: a rule is read on a bar's close and acted on at the next bar's open
(``--fill close`` acts on that close instead). One position at a time. When both entry rules are
true on the same bar nothing is opened. A trade that is being closed on a bar can be turned around
there, but its own side is not opened again until the next bar. Stop and target are watched inside
every later bar: a bar that touches both counts as a stop, a gap through the stop is filled at the
open. A trade still open at the end of the data is left out (Vembit closes it on the last bar and
counts it). Not replayed: Vembit's "AI double-check" and "News veto", which skip or halve trades
as the desk sees fit.

Cost: ``--cost`` is a price difference in the quote's own unit, once per round trip (0.30 dollars
per ounce on gold, the unit of the other gold tests here; Vembit states a 0.20 spread on gold).
``--fee-pct`` adds a fee in percent of the price on each side (Vembit: 0.02 on crypto).
R is a trade's result in units of its own stop distance.

``--levels-from signal`` measures the ATR stop and the ATR / R targets from the close that gave the
signal, as Vembit's backtest does, instead of from the fill. With it, and with Vembit's candles,
the lab returns Vembit's own trade lists (check_rule_lab.py, part 4). The default stays the fill:
that is where a broker order's stop is measured from, and over a weekend the two are far apart.

Besides the tables of the other gold tests, the report splits the tested bars 70 / 30 in time, as
Vembit's optimizer does: the same rules on the first part and on the part that comes after it.

Results: output/rule_lab_<name>_<timeframe>[_long|_short][_weekend]_<date>.json with the trade list
next to it as .csv; bars pulled from MT5 are saved as output/bars_vol_<symbol>_<timeframe>.csv.

rule_sweep.py tries one rule with several settings on these same bars: it picks on the first 70% and
shows what the picks did on the 30% after it.
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import logging
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import backtest_vembit_ema as engine
import rule_lang
from premarket_scanner import backtest, config

BAR_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}
MIN_WARMUP = 300
SPLIT = 0.70                      # share of the tested bars in the first part of the 70 / 30 table
RULE_KEYS = ("long", "short", "exit_long", "exit_short")

KEYS = {
    "name": "name", "note": "note", "notes": "note", "source": "note",
    "long": "long", "long_entry": "long", "go_long": "long", "go_long_when": "long", "buy": "long", "buy_when": "long",
    "short": "short", "short_entry": "short", "go_short": "short", "go_short_when": "short", "sell": "short", "sell_when": "short",
    "exit_long": "exit_long", "close_long": "exit_long", "close_long_when": "exit_long", "close_a_long_when": "exit_long",
    "exit_short": "exit_short", "close_short": "exit_short", "close_short_when": "exit_short", "close_a_short_when": "exit_short",
    "opposite": "opposite", "opposite_close": "opposite", "exit_on_opposite_signal": "opposite",
    "close_on_opposite_signal": "opposite", "close_on_the_opposite_signal": "opposite",
    "sl": "sl_pct", "sl_pct": "sl_pct", "stop_loss": "sl_pct", "stop_loss_pct": "sl_pct",
    "tp": "tp_pct", "tp_pct": "tp_pct", "take_profit": "tp_pct", "take_profit_pct": "tp_pct",
    "sl_atr": "sl_atr", "stop_atr": "sl_atr", "stop_atrs": "sl_atr",
    "tp_atr": "tp_atr", "take_profit_atr": "tp_atr", "take_profit_atrs": "tp_atr",
    "tp_r": "tp_r", "take_profit_r": "tp_r", "take_profit_r_multiple": "tp_r",
    "max_bars": "max_bars", "max_bars_in_trade": "max_bars",
    "exit_hour": "exit_hour", "daily_close": "exit_hour", "daily_close_at": "exit_hour",
    "atr_period": "atr_period", "side": "side", "trade": "side", "direction": "side",
}
ON, OFF = ("on", "true", "yes", "1", "เปิด"), ("off", "false", "no", "0", "ปิด")


@dataclass
class Strategy:
    name: str = "rule"
    note: str = ""
    long: str = ""
    short: str = ""
    exit_long: str = ""
    exit_short: str = ""
    opposite: bool = True
    sl_pct: float = 3.0
    tp_pct: float = 0.0
    sl_atr: float = 0.0
    tp_atr: float = 0.0
    tp_r: float = 0.0
    max_bars: int = 0
    exit_hour: int = -1
    atr_period: int = 14
    side: str = "both"

    def set(self, key: str, raw: str, where: str = "") -> None:
        """One setting from its text, checked."""
        kind = {f.name: f.type for f in fields(self)}[key]
        text = raw.strip()
        try:
            if key in ("name", "note") or key in RULE_KEYS:
                value = text
            elif key == "opposite":
                if text.lower() not in ON + OFF:
                    raise ValueError("ต้องเป็น on หรือ off")
                value = text.lower() in ON
            elif key == "side":
                value = text.lower().replace("only", "").strip()
                if value not in ("both", "long", "short"):
                    raise ValueError("ต้องเป็น both, long หรือ short")
            else:
                number = re.match(r"\s*(-?\d+(?:\.\d+)?)", text)
                if not number:
                    raise ValueError("ต้องเป็นตัวเลข")
                value = int(float(number.group(1))) if kind == "int" else float(number.group(1))
        except ValueError as exc:
            raise rule_lang.RuleError(f"{where}{key}: \"{text}\" {exc}") from None
        setattr(self, key, value)

    def rules(self) -> dict[str, rule_lang.Rule]:
        return {k: rule_lang.parse(getattr(self, k)) for k in RULE_KEYS}

    def check(self) -> dict[str, rule_lang.Rule]:
        rules = self.rules()
        if not rules["long"] and not rules["short"]:
            raise rule_lang.RuleError(f"{self.name}: ต้องมีกฎเข้าอย่างน้อยหนึ่งฝั่ง (long หรือ short)")
        if self.sl_pct <= 0:
            raise rule_lang.RuleError(f"{self.name}: stop loss ต้องมากกว่า 0 (เป็นเปอร์เซ็นต์ของราคาเข้า)")
        for key, low, high in (("exit_hour", -1, 23), ("atr_period", 2, 1000)):
            if not low <= getattr(self, key) <= high:
                raise rule_lang.RuleError(f"{self.name}: {key} ต้องอยู่ระหว่าง {low} ถึง {high}")
        for key in ("tp_pct", "sl_atr", "tp_atr", "tp_r", "max_bars"):
            if getattr(self, key) < 0:
                raise rule_lang.RuleError(f"{self.name}: {key} ต้องไม่ติดลบ")
        return rules


def setting_key(label: str) -> str | None:
    """The Strategy field a label of a rule file stands for ("Stop loss %" -> sl_pct), or None."""
    return KEYS.get(re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_"))


def parse_strategy(text: str, name: str, source: str | None = None) -> Strategy:
    """A strategy from the text of a rule file; ``source`` is what error messages call that text.
    A key written twice keeps its last value."""
    s, source = Strategy(name=name), source or name
    for no, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if ":" not in line:
            raise rule_lang.RuleError(f"{source} บรรทัด {no}: ต้องเขียนเป็น \"ชื่อ: ค่า\" แต่พบ \"{line}\"")
        label, raw = line.split(":", 1)
        key = setting_key(label)
        if key is None:
            raise rule_lang.RuleError(f"{source} บรรทัด {no}: ไม่รู้จักหัวข้อ \"{label.strip()}\"")
        s.set(key, raw, f"{source} บรรทัด {no}: ")
    return s


def read_strategy(path: Path) -> Strategy:
    return parse_strategy(path.read_text(encoding="utf-8-sig"), path.stem, path.name)


@dataclass
class Plan:
    """A strategy turned into one value per bar."""
    long: np.ndarray          # the long entry rule is true on this bar's close
    short: np.ndarray
    sig: np.ndarray           # +1 / -1 where one side alone signals and that side is traded, else 0
    exit_long: np.ndarray
    exit_short: np.ndarray
    atr: np.ndarray
    flat: np.ndarray          # the last bar before the daily close hour


def build_plan(f: rule_lang.Frame, s: Strategy, rules: dict[str, rule_lang.Rule] | None = None) -> Plan:
    rules = rules or s.check()
    long, short = f.rule(rules["long"]), f.rule(rules["short"])
    sig = long.astype(int) - short.astype(int)
    if s.side != "both":
        sig = np.where(sig == (1 if s.side == "long" else -1), sig, 0)
    flat = np.zeros(f.n, bool)
    if s.exit_hour >= 0:
        day = (f.utc - np.timedelta64(s.exit_hour, "h")).astype("datetime64[D]")
        flat[:-1] = day[1:] > day[:-1]
    return Plan(long, short, sig, f.rule(rules["exit_long"]), f.rule(rules["exit_short"]), f.atr(s.atr_period), flat)


def simulate(d: dict, plan: Plan, s: Strategy, cost: float, fill: str = "next_open", symbol: str = "XAUUSD",
             warmup: int = MIN_WARMUP, fee_pct: float = 0.0, weekend_flat: bool = False,
             no_entry_min: float = 60.0, flat_min: float = 15.0, from_signal: bool = False,
             end: dict | None = None) -> tuple[list[backtest.Trade], dict]:
    """Walk the bars once (``d`` = backtest_vembit_ema.prepare). The order of events inside a bar is
    that engine's, so the rules of backtest_vembit_ema.py and backtest_vembit_scalp.py written in
    the rule language give their trade lists again.

    Exit reasons: stop, target, rule (an exit rule), opposite (the other side's entry rule), time
    (max bars), daily_close, weekend.

    ``from_signal`` measures the ATR stop and the ATR / R targets from the close that gave the
    signal instead of from the fill, which is what Vembit's own backtest does (its percent stop and
    target are measured from the fill, like ours). The two differ by the gap between that close and
    the next open: nothing on most bars, a lot over a weekend.

    ``end`` (a dict to fill) receives what is left when the bars run out: ``position``, the trade
    still open (it is not in the list of trades), with ``closing`` naming the exit already decided
    for the next bar's open; and ``pending``, +1 or -1 when the last bar's close gave an entry that
    the next bar's open would fill. Paper mode reads these; a backtest has no use for them.
    """
    o, h, l, c, t, n = d["o"], d["h"], d["l"], d["c"], d["t"], d["n"]
    left, bar_min = d["left"], d["bar_min"]
    sig, atr, flat = plan.sig, plan.atr, plan.flat
    trades: list[backtest.Trade] = []
    info = {"both_touched": 0, "blocked_entries": 0}
    pos, entry, stop, risk, entry_i = 0, 0.0, 0.0, 0.0, -1
    target: float | None = None
    queued_exit, queued_entry = "", 0
    held, going = 0, False

    def open_trade(i: int, price: float, direction: int, decided: int) -> None:
        nonlocal pos, entry, stop, risk, target, entry_i
        pos, entry, entry_i = direction, price, i
        risk = price * s.sl_pct / 100.0
        stop = price * (1.0 - direction * s.sl_pct / 100.0)
        a = float(atr[decided])                          # the ATR known when the trade was decided
        origin = float(c[decided]) if from_signal else price
        reach = risk                                     # the stop distance an R target is a multiple of
        if s.sl_atr > 0 and np.isfinite(a):
            level = origin - direction * s.sl_atr * a
            gap = s.sl_atr * a if origin == price else direction * (price - level)
            if 0 < gap < risk:                           # the stop loss % stays when it is the nearer one
                stop, risk, reach = level, gap, s.sl_atr * a
        own = [x for x in (s.tp_atr * a if s.tp_atr > 0 and np.isfinite(a) else 0.0, s.tp_r * reach) if x > 0]
        target = price * (1.0 + direction * s.tp_pct / 100.0) if s.tp_pct > 0 and not own else None
        if own and direction * (origin + direction * min(own) - price) > 0:
            target = origin + direction * min(own)

    def close_trade(i: int, price: float, reason: str) -> None:
        nonlocal pos
        net = pos * (price - entry) - cost - fee_pct / 100.0 * (entry + price)
        trades.append(backtest.Trade(
            symbol=symbol, day=str(t[entry_i])[:10], entry_time=str(t[entry_i]), entry=entry, stop=stop,
            target=target, exit_time=str(t[i]), exit_price=price, exit_reason=str(reason), r_multiple=net / risk,
            pct_return=net / entry * 100.0, bars_held=max(i - entry_i, 1), side="long" if pos > 0 else "short"))
        pos = 0

    for i in range(max(warmup, 1), n):
        fresh = False                                   # opened at this bar's open: no gap to check
        if queued_exit:
            close_trade(i, o[i], queued_exit)
        if queued_entry and not pos:
            if weekend_flat and left[i] + bar_min < no_entry_min:
                info["blocked_entries"] += 1            # bars were missing: the fill would come too late
            else:
                open_trade(i, o[i], queued_entry, i - 1)
                fresh = True
        queued_exit, queued_entry = "", 0
        if pos and weekend_flat and fill == "next_open" and left[i] + bar_min <= flat_min:
            close_trade(i, o[i], "weekend")             # the week closes within flat_min of this open

        if pos:                                         # stop and target inside bar i
            if not fresh and pos * (o[i] - stop) <= 0:
                close_trade(i, o[i], "stop")            # gapped through the stop
            else:
                adverse, favourable = (l[i], h[i]) if pos > 0 else (h[i], l[i])
                hit_stop = pos * (adverse - stop) <= 0
                hit_target = target is not None and pos * (favourable - target) >= 0
                info["both_touched"] += int(hit_stop and hit_target)
                if hit_stop:
                    close_trade(i, stop, "stop")
                elif hit_target:
                    close_trade(i, target, "target")

        # bar i has closed: the exits first, then a new entry. A trade that is being closed here can
        # be turned around, but its own side is not opened again on the same bar
        held, leaving = pos, ""
        if pos:
            if (plan.exit_long if pos > 0 else plan.exit_short)[i]:
                leaving = "rule"
            elif s.opposite and (plan.short if pos > 0 else plan.long)[i]:
                leaving = "opposite"
            elif s.max_bars > 0 and i - entry_i + 1 >= s.max_bars:
                leaving = "time"
            elif flat[i]:
                leaving = "daily_close"
        going = bool(leaving)
        if leaving and fill == "close":
            close_trade(i, c[i], leaving)
            leaving = ""
        if pos and weekend_flat and fill == "close" and left[i] <= flat_min:
            close_trade(i, c[i], "weekend")
        if sig[i] and i < n - 1 and not flat[i] and (not held or (going and sig[i] != held)):
            if weekend_flat and left[i] < no_entry_min:
                info["blocked_entries"] += 1
            elif fill == "close":
                open_trade(i, c[i], int(sig[i]), i)
            else:
                queued_entry = int(sig[i])
        queued_exit = leaving
    if end is not None:
        last = n - 1
        ran = last >= max(warmup, 1)
        end["position"] = ({"side": "long" if pos > 0 else "short", "entry_time": str(t[entry_i]), "entry": entry, "stop": stop,
                            "target": target, "risk": risk, "bars_held": last - entry_i + 1, "closing": queued_exit} if pos else None)
        # the entry test of the loop, for the bar the loop could not act on: there was no next bar to fill at
        end["pending"] = (int(sig[last]) if ran and fill == "next_open" and sig[last] and not flat[last]
                          and (not held or (going and sig[last] != held))
                          and not (weekend_flat and left[last] < no_entry_min) else 0)
    return trades, info


# Reporting --------------------------------------------------------------------------
def summarise(trades: list[backtest.Trade]) -> dict:
    m = engine.summarise(trades)
    if m.get("trades", 0) > 1:
        m["avg_r_se"] = float(np.std([x.r_multiple for x in trades], ddof=1) / np.sqrt(len(trades)))
        m["avg_pct_se"] = float(np.std([x.pct_return for x in trades], ddof=1) / np.sqrt(len(trades)))
    if m.get("trades"):
        run = longest = 0
        for x in trades:
            run = run + 1 if x.r_multiple <= 0 else 0
            longest = max(longest, run)
        m["longest_losing_streak"] = longest
    return m


def period(years: float):
    if years >= 2:
        return "รายปี", lambda x: x.entry_time[:4]
    if years >= 0.75:
        return "รายไตรมาส", lambda x: f"{x.entry_time[:4]}-Q{(int(x.entry_time[5:7]) + 2) // 3}"
    return "รายเดือน", lambda x: x.entry_time[:7]


def reading(m: dict, first: dict, last: dict) -> str:
    """One plain sentence on what the numbers can and cannot carry."""
    if not m.get("trades"):
        return "ไม่มีเทรด"
    avg, band = m["avg_r"], 2 * m.get("avg_r_se", float("inf"))
    if m["trades"] < 30:
        return f"มีแค่ {m['trades']} เทรด น้อยเกินกว่าจะสรุปอะไรได้"
    if avg - band > 0:
        text = "ค่าเฉลี่ยต่อเทรดเป็นบวกและช่วงคลาดเคลื่อนไม่คร่อมศูนย์"
    elif avg + band < 0:
        text = "ค่าเฉลี่ยต่อเทรดติดลบและช่วงคลาดเคลื่อนไม่คร่อมศูนย์"
    else:
        text = "ช่วงคลาดเคลื่อนคร่อมศูนย์ จึงยังแยกไม่ได้ว่าต่างจากศูนย์"
    if first.get("trades") and last.get("trades"):
        same = (first["avg_r"] > 0) == (last["avg_r"] > 0)
        text += " · ข้อมูล 70% แรกกับ 30% หลัง" + ("ไปทางเดียวกัน" if same else "ให้ผลคนละทาง")
    return text


def warmup_bars(s: Strategy, rules: dict[str, rule_lang.Rule]) -> int:
    """Bars a strategy needs before its indicators can be trusted: the longest any of its rules asks for, at least 300."""
    return max([MIN_WARMUP] + [r.lookback() for r in rules.values()] + [10 * s.atr_period if s.sl_atr or s.tp_atr else 0])


@dataclass
class Result:
    strategy: Strategy
    rules: dict[str, rule_lang.Rule]
    trades: list[backtest.Trade]
    info: dict
    report: dict
    warmup: int


class Lab:
    """One set of bars, any number of strategies."""

    def __init__(self, bars: pd.DataFrame, bar_min: int, args: argparse.Namespace):
        self.bars, self.bar_min, self.args = bars, bar_min, args
        self.d = engine.prepare(bars, bar_min)
        self.f = rule_lang.Frame(bars, args.tz)
        self.n = self.d["n"]

    def warmup(self, s: Strategy, rules: dict[str, rule_lang.Rule]) -> int:
        if self.args.warmup is not None:
            return self.args.warmup
        return warmup_bars(s, rules)

    def window(self, warmup: int) -> dict:
        first, last = self.bars.index[warmup], self.bars.index[-1]
        cut = warmup + int(SPLIT * (self.n - warmup))
        return {"first": first, "last": last, "years": (last - first).days / 365.25,
                "days": len(set(self.bars.index[warmup:].date)), "cut": str(self.d["t"][cut]),
                "cut_date": f"{self.bars.index[cut]:%Y-%m-%d}", "bars_tested": self.n - warmup}

    def run(self, s: Strategy) -> Result:
        a = self.args
        rules = s.check()
        if a.side:
            s.side = a.side
        warmup = self.warmup(s, rules)
        if warmup >= self.n - 2:
            raise rule_lang.RuleError(f"{s.name}: แท่งราคามี {self.n} แท่ง ไม่พอสำหรับกฎนี้ (ต้องเผื่อ {warmup} แท่งแรกให้ค่าอินดิเคเตอร์นิ่ง)")
        plan = build_plan(self.f, s, rules)

        def go(cost: float = a.cost, fill: str = a.fill) -> tuple[list[backtest.Trade], dict]:
            return simulate(self.d, plan, s, cost, fill, a.symbol, warmup, a.fee_pct, a.weekend_flat,
                            a.no_entry_min, a.flat_min, a.levels_from == "signal")

        trades, info = go()
        w = self.window(warmup)
        tested = slice(warmup, None)
        info.update({"long_signals": int(plan.long[tested].sum()), "short_signals": int(plan.short[tested].sum()),
                     "both_true_bars": int((plan.long & plan.short)[tested].sum())})
        report: dict = {"all": summarise(trades)}
        if trades:
            report.update({
                "long": summarise([x for x in trades if x.side == "long"]),
                "short": summarise([x for x in trades if x.side == "short"]),
                "gross_all": summarise(go(cost=0.0)[0]),
                "by_exit": engine.grouped(trades, lambda x: x.exit_reason),
                "by_period": engine.grouped(trades, period(w["years"])[1]),
                "split": {"first": summarise([x for x in trades if x.entry_time < w["cut"]]),
                          "last": summarise([x for x in trades if x.entry_time >= w["cut"]])},
                "by_cost": {f"{k:.2f}": summarise(go(cost=k)[0]) for k in engine.COSTS},
                "by_fill": {k: summarise(go(fill=k)[0]) for k in ("next_open", "close")},
                "time_in_market_pct": 100.0 * sum(x.bars_held for x in trades) / w["bars_tested"],
            })
            report["reading"] = reading(report["all"], report["split"]["first"], report["split"]["last"])
        return Result(s, rules, trades, info, report, warmup)


def describe(s: Strategy, rules: dict[str, rule_lang.Rule]) -> list[str]:
    labels = {"long": "เข้าซื้อ (long) ", "short": "เข้าขาย (short)", "exit_long": "ปิดไม้ซื้อ      ", "exit_short": "ปิดไม้ขาย      "}
    out = [f"  {labels[k]}: {rules[k] if rules[k] else '(ไม่มีกฎ)'}" for k in RULE_KEYS]
    stop = f"SL {s.sl_pct:g}% ของราคาเข้า" + (f" หรือ {s.sl_atr:g} ATR({s.atr_period}) ถ้าใกล้กว่า" if s.sl_atr else "")
    own = [f"{s.tp_atr:g} ATR({s.atr_period})" if s.tp_atr else "", f"{s.tp_r:g}R" if s.tp_r else ""]
    own = [x for x in own if x]
    target = "TP " + (" หรือ ".join(own) + " (อันที่ใกล้กว่า)" if own else f"{s.tp_pct:g}%" if s.tp_pct else "ไม่ตั้ง")
    extra = [f"ถือไม่เกิน {s.max_bars} แท่ง" if s.max_bars else "", f"ปิดก่อน {s.exit_hour:02d}:00 UTC ทุกวัน" if s.exit_hour >= 0 else ""]
    out.append("  " + " | ".join([stop, target, f"สัญญาณฝั่งตรงข้ามปิดไม้: {'เปิด' if s.opposite else 'ปิด'}", f"ฝั่ง: {s.side}"]
                                 + [x for x in extra if x]))
    over = [k for k in RULE_KEYS if len(rules[k].conditions) > rule_lang.MAX_CONDITIONS]
    if over:
        out.append(f"  หมายเหตุ: กฎ {', '.join(over)} มีเกิน {rule_lang.MAX_CONDITIONS} เงื่อนไข ซึ่งฟอร์มของ Vembit ไม่รับ")
    for note in dict.fromkeys(n for r in rules.values() for n in r.notes()):
        out.append(f"  หมายเหตุ: {note}")
    return out


def print_full(lab: Lab, r: Result) -> None:
    a, s, rep = lab.args, r.strategy, r.report
    w = lab.window(r.warmup)
    c = lab.d["c"]
    mid = float(np.median(c[r.warmup:]))
    print(f"{a.symbol} {a.timeframe}: {lab.n} แท่ง ทดสอบ {w['first']:%Y-%m-%d} ถึง {w['last']:%Y-%m-%d} ({w['years']:.2f} ปี, {w['days']} วัน)"
          f" | ราคา {c[r.warmup]:.0f} -> {c[-1]:.0f}")
    print(f"กลยุทธ์: {s.name}" + (f" ({s.note})" if s.note else ""))
    print("\n".join(describe(s, r.rules)))
    one_r = mid * s.sl_pct / 100.0
    print(f"1R ที่ราคากลาง {mid:.0f} ไม่เกิน {one_r:.2f} | ต้นทุน {a.cost:.2f} ต่อรอบ"
          + (f" + ค่าธรรมเนียม {a.fee_pct:g}% ต่อฝั่ง" if a.fee_pct else "") + f" | fill: {a.fill}"
          + f" | สัญญาณต่อวัน: long {r.info['long_signals'] / w['days']:.2f} · short {r.info['short_signals'] / w['days']:.2f}"
          + (f" | แท่งที่สองฝั่งเป็นจริงพร้อมกัน (ไม่เข้า): {r.info['both_true_bars']}" if r.info["both_true_bars"] else ""))
    if not r.trades:
        print("\nไม่มีเทรดในช่วงที่ทดสอบ")
        return
    head, line, m = engine.HEAD, engine.line, rep["all"]
    print(f"\nผลหลังหักต้นทุน ({len(r.trades) / w['days']:.2f} เทรด/วัน, ถือเฉลี่ย {m['avg_bars_held']:.1f} แท่ง,"
          f" อยู่ในตลาด {rep['time_in_market_pct']:.0f}% ของเวลา)\n{head}")
    print(line("ทั้งหมด", m))
    print(line("ฝั่งซื้อ (long)", rep["long"]))
    print(line("ฝั่งขาย (short)", rep["short"]))
    print(line("ไม่หักต้นทุน", rep["gross_all"]))
    if "avg_r_se" in m:
        print(f"ค่าเฉลี่ยต่อเทรด {m['avg_r']:+.3f}R บวกลบ {2 * m['avg_r_se']:.3f}R (สองเท่าของค่าคลาดเคลื่อนมาตรฐาน จาก {m['trades']} เทรด)")
    worst = m["worst_trade"]
    print(f"ไม้ที่ขาดทุนหนักสุด: {worst['side']} เข้า {worst['entry_time'][:16]} ที่ {worst['entry']:.2f} ออก {worst['exit_time'][:16]}"
          f" ที่ {worst['exit_price']:.2f} ({worst['exit_reason']}) = {m['worst_r']:.2f}R / {m['worst_pct']:.2f}% ของราคา")

    print(f"\nแยกตามวิธีออก (stop = SL, target = TP, rule = กฎปิดไม้, opposite = สัญญาณฝั่งตรงข้าม, time = ครบจำนวนแท่ง,"
          f" daily_close = ปิดประจำวัน, weekend = ปิดก่อนตลาดปิดสัปดาห์)\n{head}")
    for name, row in rep["by_exit"].items():
        print(line(name, row))
    print(f"\nแยก{period(w['years'])[0]}\n{head}")
    for name, row in rep["by_period"].items():
        print(line(name, row))
    print(f"\nแบ่งข้อมูลตามเวลา 70 / 30 (ตัดที่ {w['cut_date']})\n{head}")
    print(line("70% แรก", rep["split"]["first"]))
    print(line("30% หลัง", rep["split"]["last"]))
    print("\nความไวต่อต้นทุน (AVG R ต่อเทรด): " + " · ".join(f"{k}: {v['avg_r']:+.3f}" for k, v in rep["by_cost"].items()))
    print("รูปแบบการเข้าออเดอร์ (AVG R ต่อเทรด): " + " · ".join(f"{k}: {v['avg_r']:+.3f} ({v['trades']} เทรด)" for k, v in rep["by_fill"].items()))
    even = "-" if m["breakeven_win_pct"] is None else f"{m['breakeven_win_pct']:.1f}%"
    print(f"วินเรทที่ต้องได้เพื่อเท่าทุน: {even} | ได้จริง {m['win_rate_pct']:.1f}%"
          f" | แพ้ติดกันนานสุด {m['longest_losing_streak']} ไม้"
          f" | แท่งที่แตะทั้ง SL และ TP (นับเป็น SL): {r.info['both_touched']}"
          + (f" | สัญญาณที่ไม่ได้เข้าเพราะใกล้ปิดสัปดาห์: {r.info['blocked_entries']}" if r.info["blocked_entries"] else ""))
    print(f"อ่านผล: {rep['reading']}")


# several strategies side by side. Their stops differ, so the unit is percent of the price, not R
TABLE_HEAD = (f"{'กลยุทธ์':<26}{'N':>6}{'WIN%':>7}{'PF':>6}{'AVG %':>9}{'+-2SE':>8}{'SUM %':>9}{'GROSS %':>9}"
              f"{'70%แรก':>9}{'30%หลัง':>9}{'ในตลาด%':>8}")
TABLE_NOTE = ("AVG % = ผลเฉลี่ยต่อเทรดเป็นเปอร์เซ็นต์ของราคา หลังหักต้นทุน · +-2SE = ช่วงคลาดเคลื่อนของค่าเฉลี่ยนั้น · "
              "SUM % = ผลรวมทุกเทรด (ไม่ทบต้น ไม่ใช้เลเวอเรจ เทียบกับตัวเลข \"แบบไม่ทบต้น\" ของการถือเฉย ๆ) · "
              "GROSS % = ผลรวมก่อนหักต้นทุน · สองช่องถัดไป = SUM % ของข้อมูล 70% แรกและ 30% หลัง")


def table_line(r: Result) -> str:
    rep, name = r.report, r.strategy.name[:25]
    m = rep["all"]
    if not m.get("trades"):
        return f"{name:<26}{0:>6}"
    pf = "inf" if m["profit_factor"] == float("inf") else f"{m['profit_factor']:.2f}"
    part = lambda x: f"{x['total_pct']:>9.1f}" if x.get("trades") else f"{'-':>9}"       # noqa: E731
    return (f"{name:<26}{m['trades']:>6}{m['win_rate_pct']:>7.1f}{pf:>6}{m['avg_pct']:>9.4f}{2 * m.get('avg_pct_se', 0):>8.4f}"
            f"{m['total_pct']:>9.1f}{rep['gross_all']['total_pct']:>9.1f}{part(rep['split']['first'])}{part(rep['split']['last'])}"
            f"{rep['time_in_market_pct']:>8.0f}")


def save(lab: Lab, r: Result) -> Path:
    a, s = lab.args, r.strategy
    w = lab.window(r.warmup)
    now = datetime.now(ZoneInfo(config.MARKET_TZ))
    a.output_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9]+", "_", s.name).strip("_") or "rule"
    suffix = ("" if s.side == "both" else f"_{s.side}") + ("_weekend" if a.weekend_flat else "")
    out = a.output_dir / f"rule_lab_{slug}_{a.timeframe}{suffix}_{now.date().isoformat()}.json"
    doc = {"generated_at": now.isoformat(timespec="seconds"), "symbol": a.symbol, "timeframe": a.timeframe,
           "bars": lab.n, "warmup": r.warmup, "first_bar": str(w["first"]), "last_bar": str(w["last"]),
           "years": w["years"], "days": w["days"], "split_at": w["cut"], "bars_tz": a.tz,
           "strategy": asdict(s), "rules_as_read": {k: str(v) for k, v in r.rules.items()},
           "notes": list(dict.fromkeys(n for rule in r.rules.values() for n in rule.notes())),
           "cost": a.cost, "fee_pct": a.fee_pct, "fill": a.fill, "levels_from": a.levels_from, "weekend_flat": a.weekend_flat,
           "no_entry_min": a.no_entry_min, "flat_min": a.flat_min, **r.info, **r.report}
    out.write_text(json.dumps(doc, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    if r.trades:
        with out.with_suffix(".csv").open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(asdict(r.trades[0])))
            writer.writeheader()
            writer.writerows(asdict(x) for x in r.trades)
    return out


def load_bars(args: argparse.Namespace) -> pd.DataFrame:
    if args.bars_csv:
        return pd.read_csv(args.bars_csv, index_col=0, parse_dates=True)
    bars = backtest.load_mt5_bars(args.symbol, args.timeframe, volume=True)
    if len(bars):
        args.output_dir.mkdir(parents=True, exist_ok=True)
        bars.to_csv(args.output_dir / f"bars_vol_{args.symbol}_{args.timeframe}.csv", index_label="time")
    return bars


def strategies(args: argparse.Namespace) -> list[Strategy]:
    paths = [Path(p) for pattern in args.rules for p in (sorted(glob.glob(pattern)) or [pattern])]
    out = []
    for path in paths:
        if not path.exists():
            raise rule_lang.RuleError(f"ไม่พบไฟล์กฎ {path}")
        out.append(read_strategy(path))
    if not out:
        out.append(Strategy(name=args.name or "inline"))
    overrides = {"long": args.long, "short": args.short, "exit_long": args.exit_long, "exit_short": args.exit_short,
                 "sl_pct": args.sl, "tp_pct": args.tp, "sl_atr": args.sl_atr, "tp_atr": args.tp_atr, "tp_r": args.tp_r,
                 "max_bars": args.max_bars, "exit_hour": args.exit_hour, "atr_period": args.atr_period}
    for s in out:
        for key, value in overrides.items():
            if value is not None:
                s.set(key, str(value))
        if args.no_opposite:
            s.opposite = False
        if args.name and len(out) == 1:
            s.name = args.name
    return out


def market_options(parser: argparse.ArgumentParser) -> None:
    """The options that say which bars are replayed and how a trade is filled and charged (rule_sweep.py takes the same)."""
    parser.add_argument("--symbol", default="XAUUSD")
    parser.add_argument("--timeframe", choices=list(BAR_MINUTES), default="M15")
    parser.add_argument("--bars-csv", type=Path, help="read the bars from this file instead of MT5")
    parser.add_argument("--tz", default=config.MT5_SERVER_TZ, help="time zone of the bars' clock (UTC for exchange data)")
    parser.add_argument("--cost", type=float, default=0.30, help="price difference per round trip, in the quote's unit")
    parser.add_argument("--fee-pct", type=float, default=0.0, help="fee in percent of the price, on each side")
    parser.add_argument("--fill", choices=["next_open", "close"], default="next_open")
    parser.add_argument("--levels-from", choices=["fill", "signal"], default="fill",
                        help="where ATR stops and ATR / R targets are measured from: the fill (default) or, as in Vembit's own backtest, the close that gave the signal")
    parser.add_argument("--side", choices=["both", "long", "short"], help="trade one side only (overrides the file)")
    parser.add_argument("--weekend-flat", action="store_true", help="open nothing late in the trading week and be flat before it closes")
    parser.add_argument("--no-entry-min", type=float, default=60.0)
    parser.add_argument("--flat-min", type=float, default=15.0)
    parser.add_argument("--warmup", type=int, help="bars skipped at the start (default: what the rules' indicators need, at least 300)")
    parser.add_argument("--output-dir", type=Path, default=config.OUTPUT_DIR)


def plain_streams() -> None:
    """A report piped into a file on a Thai code page must not stop on "·"."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and (stream.encoding or "").lower().replace("-", "") != "utf8":
            stream.reconfigure(errors="replace")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay a strategy written in Vembit's rule language on MT5 bars")
    parser.add_argument("rules", nargs="*", help="rule files (key: value lines); several give a side-by-side table")
    market_options(parser)
    parser.add_argument("--name")
    for flag, kind in (("long", str), ("short", str), ("exit-long", str), ("exit-short", str), ("sl", float), ("tp", float),
                       ("sl-atr", float), ("tp-atr", float), ("tp-r", float), ("max-bars", int), ("exit-hour", int),
                       ("atr-period", int)):
        parser.add_argument(f"--{flag}", type=kind, help="overrides the rule file")
    parser.add_argument("--no-opposite", action="store_true", help="the other side's entry rule does not close a trade")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    plain_streams()

    try:
        todo = strategies(args)
        for s in todo:
            s.check()
    except rule_lang.RuleError as exc:
        print(f"กฎมีปัญหา: {exc}")
        return 2
    bars = load_bars(args)
    if not len(bars):
        print(f"{args.symbol}: ไม่ได้แท่ง {args.timeframe} จาก MT5 (เปิดโปรแกรม MT5 อยู่หรือไม่) หรือใช้ --bars-csv กับไฟล์ที่บันทึกไว้")
        return 1
    lab = Lab(bars, BAR_MINUTES[args.timeframe], args)
    try:
        results = [lab.run(s) for s in todo]
    except rule_lang.RuleError as exc:
        print(f"กฎมีปัญหา: {exc}")
        return 2

    if len(results) == 1:
        print_full(lab, results[0])
    else:
        warm = max(r.warmup for r in results)
        w, c = lab.window(warm), lab.d["c"]
        cut = warm + int(SPLIT * (lab.n - warm))
        print(f"{args.symbol} {args.timeframe}: {lab.n} แท่ง ทดสอบ {w['first']:%Y-%m-%d} ถึง {w['last']:%Y-%m-%d} ({w['years']:.1f} ปี)"
              f" | ต้นทุน {args.cost:.2f} ต่อรอบ | fill: {args.fill}")
        hold = lambda a, b: f"{(c[b] / c[a] - 1) * 100:+.1f}% (แบบไม่ทบต้น {np.log(c[b] / c[a]) * 100:+.1f})"        # noqa: E731
        print(f"ถือเฉย ๆ ตลอดช่วง (buy & hold): {hold(warm, -1)} | 70% แรก {hold(warm, cut)} | 30% หลัง {hold(cut, -1)}"
              f" (ตัดที่ {w['cut_date']})\n{TABLE_HEAD}")
        for r in results:
            print(table_line(r))
        print(TABLE_NOTE)
    saved = [save(lab, r) for r in results]
    print(f"\nSaved: {saved[0]} (+ .csv)" if len(saved) == 1 else f"\nSaved {len(saved)} results in {args.output_dir} (rule_lab_*.json + .csv)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
