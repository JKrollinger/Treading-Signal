#!/usr/bin/env python
"""Checks rule_lab.py and rule_lang.py four ways, none of which reuses their arithmetic.

    python check_rule_lab.py

1. Every value of the rule language on a made-up price series, against a plain Python loop
   written here for that value alone.
2. The trade walk on bars a few lines long whose outcome can be worked out by hand: entry at the
   next open, stop, target, a bar touching both, a gap through the stop, an exit rule, the
   opposite signal, both entry rules true together, the ATR stop, the R and ATR targets, the bar
   limit, the daily close, one side only, fills at the close, cost and fee.
3. When the saved gold bars are in output/, the two rule sets that were first written as their
   own scripts (backtest_vembit_ema.py, backtest_vembit_scalp.py): the same rules in the rule
   language must give those scripts' trade lists again, row for row.
4. When output/vembit_check/ is there: rule sets that were run in Vembit's own bot builder, on
   Vembit's own candles. The lab must return the trades Vembit's backtest returned (all but the
   one Vembit closes at the end of the data): as many, on the same bars, at the same prices.

Exit code 1 when anything differs.
"""
from __future__ import annotations

import argparse
import csv
import math
import random
import statistics
import sys
import tempfile
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

import rule_lab
import rule_lang

ROOT = Path(__file__).parent
problems: list[str] = []
checked = 0


def expect(label: str, got, want, tol: float = 1e-9) -> None:
    global checked
    checked += 1
    if isinstance(want, float) and isinstance(got, (float, np.floating)):
        ok = math.isclose(float(got), want, rel_tol=tol, abs_tol=tol)
    else:
        ok = got == want
    if not ok:
        problems.append(f"{label}: got {got!r}, expected {want!r}")


def same_series(label: str, got: np.ndarray, want: list) -> None:
    """A lab series against the loop's list (None = no value yet)."""
    global checked
    checked += 1
    for i, w in enumerate(want):
        g = got[i]
        if w is None or (isinstance(w, float) and math.isnan(w)):
            bad = not (isinstance(g, (float, np.floating)) and math.isnan(g))
        elif isinstance(w, bool):
            bad = bool(g) != w
        else:
            bad = not math.isclose(float(g), float(w), rel_tol=1e-9, abs_tol=1e-9)
        if bad:
            problems.append(f"{label}: bar {i} got {g!r}, expected {w!r}")
            return


# 1. Values ---------------------------------------------------------------------------
def made_up_bars(n: int = 700) -> tuple[pd.DataFrame, list[datetime]]:
    """15-minute bars with a daily hour off and no weekends, like broker gold; the clock is UTC."""
    rnd, rows, times = random.Random(11), [], []
    when, price = datetime(2026, 1, 5), 100.0
    while len(rows) < n:
        if when.weekday() < 5 and when.hour != 22:
            o = price + rnd.uniform(-0.2, 0.2)
            c = o + rnd.uniform(-1.0, 1.0)
            h, l = max(o, c) + rnd.uniform(0, 0.6), min(o, c) - rnd.uniform(0, 0.6)
            rows.append((o, h, l, c, float(rnd.randint(50, 500))))
            times.append(when)
            price = c
        when += timedelta(minutes=15)
    return pd.DataFrame(rows, columns=["open", "high", "low", "close", "tick_volume"], index=pd.DatetimeIndex(times)), times


def ema(x, n):
    a, out = 2.0 / (n + 1), [x[0]]
    for v in x[1:]:
        out.append(a * v + (1 - a) * out[-1])
    return out


def rma(x, n):
    out = [x[0]]
    for v in x[1:]:
        out.append((v + (n - 1) * out[-1]) / n)
    return out


def sma(x, n):
    return [None if i < n - 1 or any(v is None for v in x[i - n + 1:i + 1]) else sum(x[i - n + 1:i + 1]) / n for i in range(len(x))]


def check_values() -> None:
    bars, times = made_up_bars()
    o, h, l, c, v = (list(bars[k]) for k in ("open", "high", "low", "close", "tick_volume"))
    n = len(c)
    f = rule_lang.Frame(bars, "UTC")

    def val(text: str) -> np.ndarray:
        return f.series(rule_lang.parse(f"{text} > 0").conditions[0].left)

    same_series("ema(9)", val("ema(9)"), ema(c, 9))
    same_series("sma(20)", val("sma(20)"), sma(c, 20))
    change = [0.0] + [c[i] - c[i - 1] for i in range(1, n)]
    gain, loss = rma([max(x, 0.0) for x in change], 7), rma([max(-x, 0.0) for x in change], 7)
    same_series("rsi(7)", val("rsi(7)"), [100 * g / (g + q) if g + q > 0 else 50.0 for g, q in zip(gain, loss)])
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, n)]
    same_series("atr(14)", val("atr(14)"), rma(tr, 14))
    up = [0.0] + [h[i] - h[i - 1] for i in range(1, n)]
    down = [0.0] + [l[i - 1] - l[i] for i in range(1, n)]
    tr_n = rma(tr, 14)
    pdi = [100 * a / b for a, b in zip(rma([u if u > d and u > 0 else 0.0 for u, d in zip(up, down)], 14), tr_n)]
    mdi = [100 * a / b for a, b in zip(rma([d if d > u and d > 0 else 0.0 for u, d in zip(up, down)], 14), tr_n)]
    same_series("plus_di(14)", val("plus_di(14)"), pdi)
    same_series("minus_di(14)", val("minus_di(14)"), mdi)
    same_series("adx(14)", val("adx(14)"), rma([100 * abs(p - m) / (p + m) if p + m > 0 else 0.0 for p, m in zip(pdi, mdi)], 14))
    line = [a - b for a, b in zip(ema(c, 12), ema(c, 26))]
    signal = ema(line, 9)
    same_series("macd", val("macd(12,26,9)"), line)
    same_series("macd_signal", val("macd_signal(12,26,9)"), signal)
    same_series("macd_hist", val("macd_hist(12,26,9)"), [a - b for a, b in zip(line, signal)])
    mid = sma(c, 20)
    sd = [None if i < 19 else statistics.pstdev(c[i - 19:i + 1]) for i in range(n)]
    same_series("bb_upper", val("bb_upper(20,2.5)"), [None if m is None else m + 2.5 * s for m, s in zip(mid, sd)])
    same_series("bb_mid", val("bb_mid(20,2.5)"), mid)
    same_series("bb_lower", val("bb_lower(20,2.5)"), [None if m is None else m - 2.5 * s for m, s in zip(mid, sd)])
    raw = [None if i < 13 else 100 * (c[i] - min(l[i - 13:i + 1])) / (max(h[i - 13:i + 1]) - min(l[i - 13:i + 1])) for i in range(n)]
    k_line = sma(raw, 3)
    same_series("stoch_k", val("stoch_k(14,3,5)"), k_line)
    same_series("stoch_d", val("stoch_d(14,3,5)"), sma(k_line, 5))
    paid = [(h[i] + l[i] + c[i]) / 3 * v[i] for i in range(n)]
    same_series("vwap(10)", val("vwap(10)"), [None if i < 9 else sum(paid[i - 9:i + 1]) / sum(v[i - 9:i + 1]) for i in range(n)])
    same_series("donchian_high(20)", val("donchian_high(20)"), [None if i < 20 else max(h[i - 20:i]) for i in range(n)])
    same_series("donchian_low(5)", val("donchian_low(5)"), [None if i < 5 else min(l[i - 5:i]) for i in range(n)])
    same_series("close[3]", val("close[3]"), [None] * 3 + c[:-3])
    same_series("ema(9)[1]", val("ema(9)[1]"), [None] + ema(c, 9)[:-1])
    same_series("hour", val("hour"), [float(t.hour) for t in times])
    same_series("weekday", val("weekday"), [float(t.isoweekday()) for t in times])

    for start, end in ((0, 6), (7, 10), (20, 2), (0, 24)):
        hours = (end - start) % 24 or 24
        best_h, best_l, want_h, want_l = {}, {}, [], []
        for i, t in enumerate(times):
            moved = t - timedelta(hours=start)
            key = moved.date()
            if (moved - datetime.combine(key, datetime.min.time())) < timedelta(hours=hours):
                best_h[key] = max(best_h.get(key, -math.inf), h[i])
                best_l[key] = min(best_l.get(key, math.inf), l[i])
                want_h.append(None)                     # no value while the window is still running
                want_l.append(None)
            else:
                want_h.append(best_h.get(key))
                want_l.append(best_l.get(key))
        same_series(f"session_high({start},{end})", val(f"session_high({start},{end})"), want_h)
        same_series(f"session_low({start},{end})", val(f"session_low({start},{end})"), want_l)

    day_high, day_low = {}, {}
    for i, t in enumerate(times):
        day_high[t.date()] = max(day_high.get(t.date(), -math.inf), h[i])
        day_low[t.date()] = min(day_low.get(t.date(), math.inf), l[i])
    days = sorted(day_high)
    before = {d: (days[k - 1] if k else None) for k, d in enumerate(days)}
    same_series("prev_day_high", val("prev_day_high"), [day_high.get(before[t.date()]) for t in times])
    same_series("prev_day_low", val("prev_day_low"), [day_low.get(before[t.date()]) for t in times])

    def rule(text: str) -> np.ndarray:
        return f.rule(rule_lang.parse(text))

    e9, e21, r7 = ema(c, 9), ema(c, 21), [100 * g / (g + q) if g + q > 0 else 50.0 for g, q in zip(gain, loss)]
    same_series("crosses_above", rule("ema(9) crosses_above ema(21)"),
                [False] + [e9[i] > e21[i] and e9[i - 1] <= e21[i - 1] for i in range(1, n)])
    same_series("crosses_below a number", rule("rsi(7) crosses below 60"),
                [False] + [r7[i] < 60 and r7[i - 1] >= 60 for i in range(1, n)])
    same_series("and / or", rule("close > ema(21) and rsi(7) >= 55 or close <= ema(21) and rsi(7) < 30"),
                [(c[i] > e21[i] and r7[i] >= 55) or (c[i] <= e21[i] and r7[i] < 30) for i in range(n)])
    same_series("bullish_engulfing", rule("bullish_engulfing"),
                [False] + [c[i] > o[i] and c[i - 1] < o[i - 1] and c[i] >= o[i - 1] and o[i] <= c[i - 1] for i in range(1, n)])
    same_series("bearish_engulfing", rule("bearish_engulfing"),
                [False] + [c[i] < o[i] and c[i - 1] > o[i - 1] and c[i] <= o[i - 1] and o[i] >= c[i - 1] for i in range(1, n)])
    inside = [False, False] + [h[i - 1] < h[i - 2] and l[i - 1] > l[i - 2] for i in range(2, n)]
    same_series("inside_bar_breakout_up", rule("inside_bar_breakout_up"), [inside[i] and c[i] > h[i - 2] for i in range(n)])
    same_series("inside_bar_breakout_down", rule("inside_bar_breakout_down"), [inside[i] and c[i] < l[i - 2] for i in range(n)])
    same_series("empty rule", rule(""), [False] * n)

    # the broker's clock: 10:00 in Athens is 08:00 UTC in winter and 07:00 UTC in summer
    two = pd.DataFrame({"open": [1.0, 1.0], "high": [1.0, 1.0], "low": [1.0, 1.0], "close": [1.0, 1.0]},
                       index=pd.DatetimeIndex(["2026-01-05 10:00", "2026-07-06 10:00"]))
    same_series("hour from a broker clock", rule_lang.Frame(two, "Europe/Athens").series(rule_lang.parse("hour > 0").conditions[0].left), [8.0, 7.0])

    for bad in ("ema(9) crosses ema(21)", "foo > 3", "rsi > 50", "close > ema(20) rsi(14) > 50", "bullish_engulfing > 3", "close >"):
        try:
            rule_lang.parse(bad)
            problems.append(f"no error for the unreadable rule: {bad}")
        except rule_lang.RuleError:
            pass


# 2. The trade walk ---------------------------------------------------------------------
def walk(rows: list[tuple], start: str = "2026-01-05 00:00", cost: float = 0.0, fee_pct: float = 0.0, fill: str = "next_open",
         side: str | None = None, levels_from: str = "fill", **settings) -> list:
    """Trades of a strategy on hand-written (open, high, low, close) rows of 15-minute bars. Bar 0 is the warm-up."""
    bars = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=pd.date_range(start, periods=len(rows), freq="15min"))
    args = argparse.Namespace(tz="UTC", warmup=1, cost=cost, fee_pct=fee_pct, fill=fill, side=side, weekend_flat=False,
                              no_entry_min=60.0, flat_min=15.0, symbol="TEST", timeframe="M15", levels_from=levels_from)
    s = rule_lab.Strategy(name="case", long="close > 100", sl_pct=1.0, tp_pct=2.0)
    for key, value in settings.items():
        setattr(s, key, value)
    return rule_lab.Lab(bars, 15, args).run(s).trades


def check_walk() -> None:
    quiet, signal, entry = (99.0, 99.5, 98.5, 99.0), (99.0, 101.2, 98.9, 101.0), 101.2
    end = [(100.0, 100.2, 99.4, 99.5)] * 3                      # closes back under 100: nothing new opens
    # entry at the next bar's open, then the target (2% above 101.2)
    tr = walk([quiet, signal, (entry, 101.6, 101.0, 101.5), (101.5, 103.5, 101.3, 103.0)] + end)
    expect("target: entry time", tr[0].entry_time[:16], "2026-01-05T00:30")
    expect("target: entry", tr[0].entry, entry)
    expect("target: reason", tr[0].exit_reason, "target")
    expect("target: price", tr[0].exit_price, entry * 1.02)
    expect("target: R", tr[0].r_multiple, 2.0)
    expect("target: bars held", tr[0].bars_held, 1)
    # the stop (1% below)
    tr = walk([quiet, signal, (entry, 101.6, 101.0, 101.5), (101.5, 101.6, 100.0, 100.1)] + end)
    expect("stop: reason", tr[0].exit_reason, "stop")
    expect("stop: price", tr[0].exit_price, entry * 0.99)
    expect("stop: R", tr[0].r_multiple, -1.0)
    # one bar touches both: counted as the stop
    tr = walk([quiet, signal, (entry, 101.6, 101.0, 101.5), (101.5, 103.5, 100.0, 100.1)] + end)
    expect("both touched: reason", tr[0].exit_reason, "stop")
    # a gap through the stop is filled at the open
    tr = walk([quiet, signal, (entry, 101.6, 101.0, 101.5), (99.0, 99.8, 98.8, 99.2)] + end)
    expect("gap: price", tr[0].exit_price, 99.0)
    expect("gap: R", tr[0].r_multiple, (99.0 - entry) / (entry * 0.01))
    # the stop or target can be reached inside the entry bar itself
    tr = walk([quiet, signal, (entry, 103.4, 101.0, 103.0)] + end)
    expect("entry bar target: bars held", (tr[0].exit_reason, tr[0].bars_held, tr[0].exit_time[:16]), ("target", 1, "2026-01-05T00:30"))
    # an exit rule: read on the close, acted on at the next open
    tr = walk([quiet, signal, (entry, 101.6, 101.0, 101.5), (101.5, 101.6, 100.3, 100.4), (100.45, 100.5, 99.4, 99.5)] + end,
              exit_long="close < 100.5")
    expect("exit rule: reason and price", (tr[0].exit_reason, tr[0].exit_price, tr[0].bars_held), ("rule", 100.45, 2))
    # ... and the side that is being closed is not opened again on that bar, although its entry rule
    # is still true there (close 100.4 > 100): the next long waits for the following close
    again = [quiet, signal, (entry, 101.6, 101.0, 101.5), (101.5, 101.6, 100.3, 100.4), (100.45, 100.9, 100.4, 100.8),
             (100.7, 104.0, 100.6, 103.5)] + end
    # (that second long reaches its target inside its first bar, so a third one follows at 01:30)
    tr = walk(again, exit_long="close < 100.5")
    expect("no second entry on the exit bar", ([x.entry_time[11:16] for x in tr], tr[1].entry), (["00:30", "01:15", "01:30"], 100.7))
    # the opposite signal closes the long and opens the short at the same open
    rows = [quiet, signal, (entry, 101.6, 101.0, 101.5), (101.5, 101.6, 99.4, 99.5), (99.4, 99.6, 97.3, 97.4), (97.4, 97.5, 97.0, 97.2)]
    tr = walk(rows, short="close < 100", sl_pct=5.0, tp_pct=2.0)
    expect("opposite: first trade", (tr[0].side, tr[0].exit_reason, tr[0].exit_price), ("long", "opposite", 99.4))
    expect("opposite: the short it turns into", (tr[1].side, tr[1].entry, tr[1].exit_reason, tr[1].exit_price), ("short", 99.4, "target", 99.4 * 0.98))
    tr = walk(rows, short="close < 100", sl_pct=5.0, tp_pct=2.0, opposite=False)
    expect("opposite off: the long stays until the end of the data", len(tr), 0)
    # both entry rules true on the same close: nothing; the next close is long only
    tr = walk([quiet, signal, (101.0, 101.1, 100.1, 100.2), (100.3, 103.0, 100.2, 102.5)] + end, short="close > 100.5")
    expect("both true: entry waits", (len(tr), tr[0].entry, tr[0].entry_time[:16]), (1, 100.3, "2026-01-05T00:45"))
    # one side only
    tr = walk([quiet, (99.0, 99.2, 98.0, 98.5), (98.4, 98.6, 96.0, 96.2)] + [(100.0, 100.2, 99.9, 100.0)] * 3, short="close < 99", side="long")
    expect("long only: no short", len(tr), 0)
    tr = walk([quiet, (99.0, 99.2, 98.0, 98.5), (98.4, 98.6, 96.0, 96.2)] + [(100.0, 100.2, 99.9, 100.0)] * 3, short="close < 99", side="short")
    expect("short only: the short", (tr[0].side, tr[0].entry, tr[0].exit_reason, tr[0].exit_price), ("short", 98.4, "target", 98.4 * 0.98))
    # fills at the close of the bar that gave the signal
    tr = walk([quiet, signal, (101.2, 103.5, 101.0, 103.0)] + end, fill="close")
    expect("fill at close", (tr[0].entry, tr[0].entry_time[:16], tr[0].exit_price), (101.0, "2026-01-05T00:15", 101.0 * 1.02))
    # cost and fee come off the result
    tr = walk([quiet, signal, (entry, 101.6, 101.0, 101.5), (101.5, 103.5, 101.3, 103.0)] + end, cost=0.253)
    expect("cost: R", tr[0].r_multiple, 2.0 - 0.253 / (entry * 0.01))
    tr = walk([quiet, signal, (entry, 101.6, 101.0, 101.5), (101.5, 103.5, 101.3, 103.0)] + end, fee_pct=0.02)
    expect("fee: R", tr[0].r_multiple, (entry * 0.02 - 0.0002 * (entry + entry * 1.02)) / (entry * 0.01))

    # bars one point tall with closes that never gap: the true range is 1 on every bar, so ATR = 1
    flat = [(100.0, 100.5, 99.5, 100.0)] * 3
    ride = [(100.0, 100.9, 99.9, 100.8), (100.8, 101.3, 100.3, 100.9), (100.9, 101.6, 100.6, 101.5), (101.5, 102.1, 101.1, 102.0),
            (102.0, 102.9, 101.9, 102.8), (102.8, 103.5, 102.5, 103.4)]
    done = [(99.5, 100.0, 99.0, 99.5)] * 3
    tr = walk(flat + ride + done, sl_pct=5.0, tp_pct=0.0, sl_atr=1.0, tp_r=2.0, atr_period=2)
    expect("ATR stop and R target", (tr[0].entry, tr[0].stop, tr[0].target, tr[0].exit_reason, tr[0].r_multiple), (100.8, 99.8, 102.8, "target", 2.0))
    tr = walk(flat + ride + done, sl_pct=5.0, tp_pct=0.0, sl_atr=1.0, tp_r=2.0, tp_atr=1.5, atr_period=2)
    expect("the nearer of two targets", (tr[0].target, tr[0].exit_reason, tr[0].r_multiple), (102.3, "target", 1.5))
    tr = walk(flat + ride + done, sl_pct=0.5, tp_pct=1.0, sl_atr=1.0, atr_period=2)
    expect("the stop loss % caps the ATR stop", (tr[0].stop, tr[0].target), (100.8 * 0.995, 100.8 * 1.01))
    # the entry bar opens 0.2 above the close that gave the signal (100.8). Measured from the fill the
    # stop is 1 ATR under 101.0; measured from that close it is 1 ATR under 100.8, which makes the
    # risk 1.2 and the 2R target (2 ATR above the close) worth 1.5 of it
    jump = flat + [ride[0], (101.0, 101.5, 100.5, 101.1), (101.1, 101.8, 100.8, 101.7), (101.7, 102.4, 101.4, 102.3),
                   (102.3, 103.1, 102.1, 103.0)] + done
    tr = walk(jump, sl_pct=5.0, tp_pct=0.0, sl_atr=1.0, tp_r=2.0, atr_period=2)
    expect("ATR levels from the fill", (tr[0].entry, tr[0].stop, tr[0].target, tr[0].r_multiple), (101.0, 100.0, 103.0, 2.0))
    tr = walk(jump, sl_pct=5.0, tp_pct=0.0, sl_atr=1.0, tp_r=2.0, atr_period=2, levels_from="signal")
    expect("ATR levels from the signal close", (tr[0].entry, round(tr[0].stop, 9), round(tr[0].target, 9), round(tr[0].r_multiple, 9)),
           (101.0, 99.8, 102.8, 1.5))
    tr = walk(flat + ride + done, sl_pct=5.0, tp_pct=0.0, max_bars=2)
    expect("max bars", (tr[0].exit_reason, tr[0].bars_held, tr[0].exit_price), ("time", 2, 101.5))
    # daily close at 01:00 UTC: the bar that opens 00:45 is the last one before it
    day = [quiet, signal, (entry, 101.6, 101.0, 101.5), (101.5, 101.9, 101.3, 101.8), (101.7, 102.0, 101.6, 101.9)] + end
    # decided on that bar's close and filled at the next open (01:00, at 101.7). The close of the
    # 00:45 bar still says "long", but nothing opens on it: the 01:00 bar signals again and the next
    # trade starts at 01:15, to be closed by the exit rule one bar later
    tr = walk(day, sl_pct=5.0, tp_pct=0.0, exit_hour=1, exit_long="close < 100")
    expect("daily close", (tr[0].exit_reason, tr[0].exit_time[:16], tr[0].exit_price, len(tr)), ("daily_close", "2026-01-05T01:00", 101.7, 2))
    expect("daily close: the next trade", (tr[1].entry_time[:16], tr[1].entry, tr[1].exit_reason, tr[1].exit_time[:16]),
           ("2026-01-05T01:15", 100.0, "rule", "2026-01-05T01:30"))
    tr = walk(day, sl_pct=5.0, tp_pct=0.0, exit_hour=1, exit_long="close < 100", fill="close")
    expect("daily close with fills at the close", (tr[0].entry, tr[0].exit_reason, tr[0].exit_time[:16], tr[0].exit_price),
           (101.0, "daily_close", "2026-01-05T00:45", 101.8))
    # a signal on the bar before the day's last one is still filled at that last bar's open (00:45)
    # and closed one bar later; the 01:00 bar signals again and that trade reaches its target at once
    late = [quiet, (99.0, 99.5, 98.5, 99.2), signal, (entry, 101.6, 101.0, 101.5), (101.5, 101.9, 101.3, 101.8), (101.8, 104.0, 101.6, 103.9)] + end
    tr = walk(late, sl_pct=5.0, tp_pct=2.0, exit_hour=1)
    expect("an entry decided earlier fills on the day's last bar", (tr[0].entry_time[11:16], tr[0].entry, tr[0].exit_reason, tr[0].exit_time[11:16], tr[0].exit_price),
           ("00:45", 101.2, "daily_close", "01:00", 101.5))
    expect("... and the day's next trade", (tr[1].entry_time[11:16], tr[1].entry, tr[1].exit_reason), ("01:15", 101.8, "target"))


# 3. The two rule sets that exist as scripts of their own ----------------------------------
def check_scripts() -> str:
    bars_ema, saved = ROOT / "output/bars_XAUUSD_M15.csv", sorted((ROOT / "output").glob("backtest_vembit_ema_20*.csv"))
    if not bars_ema.exists() or not (ROOT / "output/bars_vol_XAUUSD_M15.csv").exists():
        return "skipped (no saved gold bars in output/)"
    import backtest_vembit_ema as engine
    import backtest_vembit_scalp as scalp

    names = {"ema": "rule", "ema21": "rule", "rsi": "rule", "adx": "rule"}
    done = []

    def compare(label: str, there: list, rule_file: str, extra: list[str]) -> None:
        global checked
        checked += 1
        with tempfile.TemporaryDirectory() as tmp:
            code = rule_lab.main([str(ROOT / "rules" / rule_file), "--output-dir", tmp] + extra)
            made = sorted(Path(tmp).glob("rule_lab_*.csv"))
            with made[0].open(encoding="utf-8") as fh:
                here = list(csv.DictReader(fh))
        old = [{k: "" if v is None else str(v) for k, v in asdict(x).items()} for x in there]
        for row in old:
            row["exit_reason"] = names.get(row["exit_reason"], row["exit_reason"])
        if code != 0 or old != here:
            problems.append(f"{label}: {len(old)} trades from the script, {len(here)} from the lab, or their rows differ")
        done.append(f"{label} {len(old)}")

    d = engine.prepare(pd.read_csv(bars_ema, index_col=0, parse_dates=True), 15)
    for side, weekend in (("both", False), ("long", False), ("both", True)):
        there, _ = engine.simulate(d, 0.30, 0.60, 0.30, side=side, weekend_flat=weekend)
        compare(f"EMA 20/50 {side}{' weekend' if weekend else ''}", there, "vembit_ema2050.txt",
                ["--bars-csv", str(bars_ema), "--warmup", "300", "--side", side] + (["--weekend-flat"] if weekend else []))
    if saved:
        with saved[-1].open(encoding="utf-8") as fh:
            expect("EMA 20/50: the engine still gives the saved trade list", len(list(csv.DictReader(fh))), len(engine.simulate(d, 0.30, 0.60, 0.30)[0]))
    for tf in ("M15", "M5", "M1"):
        path = ROOT / f"output/bars_vol_XAUUSD_{tf}.csv"
        if not path.exists():
            continue
        d = scalp.prepare(pd.read_csv(path, index_col=0, parse_dates=True), engine.BAR_MINUTES[tf])
        there, _ = engine.simulate(d, 0.15, 0.25, 0.30, warmup=1000,
                                   rules=scalp.rules(d, use_vwap=False, skip_first_hour=False, use_atr=False))
        compare(f"scalp rules without VWAP, ATR share and first hour, {tf}", there, "pjwins_reduced.txt",
                ["--bars-csv", str(path), "--timeframe", tf, "--warmup", "1000"])
    return "; ".join(done)


# 4. Vembit's own backtests ----------------------------------------------------------------
def check_vembit() -> str:
    """output/vembit_check/ holds Vembit's public hourly BTC candles and, for a set of rules run in
    its bot builder on 2026-11-28, a fingerprint of the trade list its backtest returned. The lab
    must trade those rules on those candles the same way."""
    import json

    folder = ROOT / "output" / "vembit_check"
    if not (folder / "backtests.json").exists():
        return "skipped (no output/vembit_check/)"
    global checked
    doc = json.loads((folder / "backtests.json").read_text(encoding="utf-8"))
    flags = {"long": "--long", "short": "--short", "exitLong": "--exit-long", "exitShort": "--exit-short", "slAtr": "--sl-atr",
             "tpAtr": "--tp-atr", "tpR": "--tp-r", "maxBars": "--max-bars", "exitHour": "--exit-hour"}
    names = {"opposite": "signal", "rule": "signal", "time": "signal", "daily_close": "signal", "stop": "sl", "target": "tp"}
    epoch = lambda text: int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())            # noqa: E731
    trades = 0
    for name, case in doc["backtests"].items():
        checked += 1
        risk = doc["defaults"]["risk"] | case["risk"]
        args = ["--name", name, "--bars-csv", str(folder / "btc_1h.csv"), "--tz", "UTC", "--timeframe", "H1", "--symbol", doc["market"],
                "--cost", "0", "--warmup", str(doc["warmup"]), "--levels-from", "signal", "--sl", str(risk["slPct"]), "--tp", str(risk["tpPct"])]
        args += [] if risk["side"] == "both" else ["--side", risk["side"]]
        for key, value in case["params"].items():
            if key == "opposite":
                args += [] if value else ["--no-opposite"]
            elif value != "":
                args += [flags[key], str(value)]
        with tempfile.TemporaryDirectory() as tmp:
            code = rule_lab.main(args + ["--output-dir", tmp])
            made = sorted(Path(tmp).glob("rule_lab_*.csv"))
            rows = []
            if made:
                with made[0].open(encoding="utf-8") as fh:
                    rows = list(csv.DictReader(fh))
        want = case["vembit"]
        count = lambda key: {k: sum(key(r) == k for r in rows) for k in sorted({key(r) for r in rows})}        # noqa: E731
        got = {"n": len(rows), "sides": count(lambda r: r["side"]), "reasons": count(lambda r: names[r["exit_reason"]]),
               "sumOpen": sum(epoch(r["entry_time"]) for r in rows), "sumClose": sum(epoch(r["exit_time"]) for r in rows)}
        near = 0.006 * max(want["n"], 1) + 0.011          # Vembit rounds each price it reports
        same = (code == 0 and all(got[k] == (dict(sorted(want[k].items())) if isinstance(want[k], dict) else want[k]) for k in got)
                and abs(sum(float(r["entry"]) for r in rows) - want["sumEntry"]) <= near
                and abs(sum(float(r["exit_price"]) for r in rows) - want["sumExit"]) <= near)
        if not same:
            problems.append(f"Vembit backtest \"{name}\": its {want['n']} trades and the lab's {got['n']} are not the same list")
        trades += want["n"]
    return f"{len(doc['backtests'])} rule sets, {trades} trades"


def main() -> int:
    import contextlib
    import io

    check_values()
    values = checked
    check_walk()
    walks = checked - values
    with contextlib.redirect_stdout(io.StringIO()):
        scripts = check_scripts()
        vembit = check_vembit()
    print(f"values of the rule language against plain loops: {values} checks")
    print(f"the trade walk on hand-made bars: {walks} checks")
    print(f"the same rules as the two scripts: {scripts}")
    print(f"the same trades as Vembit's own backtests: {vembit}")
    if problems:
        print(f"\n{len(problems)} PROBLEM(S)")
        for p in problems[:40]:
            print(" -", p)
        return 1
    print("\nOK: every value, every hand-made case, both scripts' trade lists and Vembit's backtests agree")
    return 0


if __name__ == "__main__":
    sys.exit(main())
