#!/usr/bin/env python
"""Re-check a trade list written by backtest_vembit_scalp.py against the bars it was made from.

    python check_vembit_scalp.py output/backtest_vembit_scalp_M1_2026-11-27.csv
    python check_vembit_scalp.py output/backtest_vembit_scalp_M15_2026-11-27.csv --bars output/bars_vol_XAUUSD_M15.csv

Nothing is imported from the backtest, and neither pandas nor numpy is used: the EMAs, ADX with its
two DI lines, ATR, RSI, the session VWAP, the signals, the close of each trading week and the first
exit of every trade are worked out again here in plain loops from the bar file. The periods,
thresholds and settings (stop, target, cost, side, weekend rule) are read from the .json next to
the trade list.

Per trade: the entry rule of that side true on the bar before the fill, the fill at that next
bar's open, stop and target at the stated distance, the exit on the first bar that allowed one and
for the stated reason and price, R and percent that follow from those prices, no overlap with the
trade before. Then the other way round: every signal that came while nothing was held, and that the
weekend rule allowed, must have become a trade. Exit code 1 when anything is off.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

WEEK_END_GAP = timedelta(hours=40)
BAR_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60}
RULE_EXITS = ("ema21", "rsi", "adx", "opposite")     # decided on a bar's close, done at the next open


def smooth(values: list[float], a: float) -> list[float]:
    """Exponential average with weight ``a`` on the newest value, started at the first value."""
    out = [values[0]]
    for x in values[1:]:
        out.append(a * x + (1.0 - a) * out[-1])
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Independent check of a backtest_vembit_scalp.py trade list")
    parser.add_argument("trades", type=Path, help="the .csv trade list (its .json must sit next to it)")
    parser.add_argument("--bars", type=Path, help="bar file; default: bars_vol_<symbol>_<timeframe>.csv in the same folder")
    args = parser.parse_args(argv)
    cfg = json.loads(args.trades.with_suffix(".json").read_text(encoding="utf-8"))
    if cfg["fill"] != "next_open":
        print("only next_open fills can be checked")
        return 2
    p, warmup = cfg["params"], cfg["warmup"]
    bars_path = args.bars or args.trades.parent / f"bars_vol_{cfg['symbol']}_{cfg['timeframe']}.csv"

    t, o, h, l, c, v = [], [], [], [], [], []
    with bars_path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            t.append(datetime.fromisoformat(row["time"]))
            o.append(float(row["open"]))
            h.append(float(row["high"]))
            l.append(float(row["low"]))
            c.append(float(row["close"]))
            v.append(float(row["tick_volume"]))
    n = len(t)
    index = {x: i for i, x in enumerate(t)}
    bar = timedelta(minutes=BAR_MINUTES[cfg["timeframe"]])
    sl, tp, cost = cfg["sl_pct"] / 100.0, cfg["tp_pct"] / 100.0, cfg["cost"]
    sides = {"both": (1, -1), "long": (1,), "short": (-1,)}[cfg["side"]]
    weekend = bool(cfg["weekend_flat"])
    no_entry, flat = timedelta(minutes=cfg["no_entry_min"]), timedelta(minutes=cfg["flat_min"])

    # indicators
    fast, slow, trend = (smooth(c, 2.0 / (p[k] + 1)) for k in ("ema_fast", "ema_slow", "ema_trend"))
    true_range, plus, minus, gains, losses = [h[0] - l[0]], [0.0], [0.0], [0.0], [0.0]
    for i in range(1, n):
        true_range.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
        up, down = h[i] - h[i - 1], l[i - 1] - l[i]
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
        gains.append(max(c[i] - c[i - 1], 0.0))
        losses.append(max(c[i - 1] - c[i], 0.0))
    a = 1.0 / p["adx_n"]
    range_n, plus_n, minus_n = smooth(true_range, a), smooth(plus, a), smooth(minus, a)
    pdi = [100.0 * x / r if r > 0 else 0.0 for x, r in zip(plus_n, range_n)]
    mdi = [100.0 * x / r if r > 0 else 0.0 for x, r in zip(minus_n, range_n)]
    adx = smooth([100.0 * abs(x - y) / (x + y) if x + y > 0 else 0.0 for x, y in zip(pdi, mdi)], a)
    atr = smooth(true_range, 1.0 / p["atr_n"])
    gain_n, loss_n = smooth(gains, 1.0 / p["rsi_n"]), smooth(losses, 1.0 / p["rsi_n"])
    rsi = [100.0 * x / (x + y) if x + y > 0 else 50.0 for x, y in zip(gain_n, loss_n)]

    # sessions: the volume-weighted price and the minutes since the session opened
    break_len = bar + timedelta(minutes=p["session_gap_min"])
    first_hour = timedelta(minutes=p["first_min"])
    since_open, vwap, sessions = [], [], 0
    for i in range(n):
        if i == 0 or t[i] - t[i - 1] >= break_len:
            opened, paid, ticks = t[i], 0.0, 0.0
            sessions += 1
        paid += (h[i] + l[i] + c[i]) / 3.0 * v[i]
        ticks += v[i]
        since_open.append(t[i] - opened)
        vwap.append(paid / ticks)

    # when each bar's trading week closes (None in the unfinished last week), and how many week
    # ends lie before each bar
    week_close: list[datetime | None] = [None] * n
    ends_before = [0] * (n + 1)
    current = None
    for i in range(n - 1, -1, -1):
        if i < n - 1 and t[i + 1] - t[i] >= WEEK_END_GAP:
            current = t[i] + bar
        week_close[i] = current
    for i in range(n):
        ends_before[i + 1] = ends_before[i] + (1 if i < n - 1 and t[i + 1] - t[i] >= WEEK_END_GAP else 0)

    def entry_rule(i: int, s: int) -> bool:
        """The entry rule of side s, read on bar i's close."""
        if i < 1 or t[i].weekday() >= 5 or since_open[i] < first_hour:
            return False
        if not (atr[i] / c[i] * 100.0 > p["atr_min_pct"] and adx[i] > p["adx_entry"]):
            return False
        if s > 0:
            return (c[i] > trend[i] and fast[i] > slow[i] and pdi[i] > mdi[i] and c[i] > vwap[i]
                    and rsi[i - 1] <= p["rsi_long"] < rsi[i])
        return (c[i] < trend[i] and fast[i] < slow[i] and mdi[i] > pdi[i] and c[i] < vwap[i]
                and rsi[i - 1] >= p["rsi_short"] > rsi[i])

    def signal(i: int) -> int:
        return 1 if entry_rule(i, 1) else -1 if entry_rule(i, -1) else 0

    def leave(i: int, s: int) -> str:
        """Why a trade of side s is closed on bar i's close ("" = it stays)."""
        if s > 0:
            if c[i - 1] >= slow[i - 1] and c[i] < slow[i]:
                return "ema21"
            if rsi[i] > p["rsi_long_exit"]:
                return "rsi"
        else:
            if c[i - 1] <= slow[i - 1] and c[i] > slow[i]:
                return "ema21"
            if rsi[i] < p["rsi_short_exit"]:
                return "rsi"
        if adx[i] < p["adx_exit"]:
            return "adx"
        return "opposite" if entry_rule(i, -s) else ""

    def too_late(i: int) -> bool:
        """The weekend rule turns down an order decided on bar i's close (filled at bar i+1's open)."""
        if not weekend:
            return False
        if week_close[i] is not None and week_close[i] - (t[i] + bar) < no_entry:
            return True
        return week_close[i + 1] is not None and week_close[i + 1] - t[i + 1] < no_entry

    def first_exit(k: int, s: int, entry: float):
        stop, target = entry * (1.0 - s * sl), entry * (1.0 + s * tp) if tp > 0 else None
        for m in range(k, n):
            if m > k and leave(m - 1, s):
                return m, leave(m - 1, s), o[m]         # decided on the close before, done at this open
            if weekend and week_close[m] is not None and week_close[m] - t[m] <= flat:
                return m, "weekend", o[m]
            if m > k and s * (o[m] - stop) <= 0:
                return m, "stop", o[m]                  # opened beyond the stop
            adverse, favourable = (l[m], h[m]) if s > 0 else (h[m], l[m])
            if s * (adverse - stop) <= 0:
                return m, "stop", stop
            if target is not None and s * (favourable - target) >= 0:
                return m, "target", target
        return None

    problems: Counter = Counter()
    examples: dict[str, str] = {}

    def bad(kind: str, row: dict) -> None:
        problems[kind] += 1
        examples.setdefault(kind, f"{row['side']} {row['entry_time'][:16]} -> {row['exit_time'][:16]} ({row['exit_reason']})")

    with args.trades.open(newline="", encoding="utf-8") as fh:
        trades = list(csv.DictReader(fh))
    held = bytearray(n)                 # 1 = a position sits through this bar's close and is not on its way out
    used: set[int] = set()              # signal bars that became a trade
    rs: list[float] = []
    over_weekend: list[float] = []
    prev_exit = -1
    for row in trades:
        s = 1 if row["side"] == "long" else -1
        k, j = index[datetime.fromisoformat(row["entry_time"][:19])], index[datetime.fromisoformat(row["exit_time"][:19])]
        entry, exit_price, r = float(row["entry"]), float(row["exit_price"]), float(row["r_multiple"])
        if s not in sides:
            bad("wrong side for this run", row)
        if k - 1 < warmup or signal(k - 1) != s:
            bad("no signal on the bar before the fill", row)
        if too_late(k - 1):
            bad("opened too late in the week", row)
        if abs(entry - o[k]) > 1e-9:
            bad("fill is not the next bar's open", row)
        if abs(float(row["stop"]) - entry * (1.0 - s * sl)) > 1e-6:
            bad("stop level", row)
        if (row["target"] != "") != (tp > 0) or (tp > 0 and abs(float(row["target"]) - entry * (1.0 + s * tp)) > 1e-6):
            bad("target level", row)
        expected = first_exit(k, s, entry)
        if expected is None or expected[0] != j or expected[1] != row["exit_reason"] or abs(expected[2] - exit_price) > 1e-9:
            bad("exit bar, reason or price", row)
        net = s * (exit_price - entry) - cost
        if abs(r - net / (entry * sl)) > 1e-9 or abs(float(row["pct_return"]) - net / entry * 100.0) > 1e-9:
            bad("R or percent", row)
        if k < prev_exit:
            bad("overlaps the trade before", row)
        if ends_before[j] - ends_before[k] > 0:
            over_weekend.append(r)
            if weekend:
                bad("held over a week end", row)
        prev_exit = j
        used.add(k - 1)
        for i in range(k, j - 1 if row["exit_reason"] in RULE_EXITS else j):
            held[i] = 1
        rs.append(r)

    # the other direction: a signal while nothing was held must be a trade (the last one may still be open)
    missed, open_at_end = [], False
    for i in range(warmup, n - 1):
        sg = signal(i)
        if sg == 0 or sg not in sides or held[i] or i in used or too_late(i):
            continue
        if first_exit(i + 1, sg, o[i + 1]) is None:
            open_at_end = True                          # this trade never closes inside the data: left out, as documented
            break
        missed.append(str(t[i]))
    if missed:
        problems["signal while flat that did not become a trade"] = len(missed)
        examples["signal while flat that did not become a trade"] = missed[0]

    wins = [x for x in rs if x > 0]
    losses_r = [x for x in rs if x <= 0]
    total = sum(rs)
    run_sum, peak, dd = 0.0, 0.0, 0.0
    for x in rs:
        run_sum += x
        peak = max(peak, run_sum)
        dd = min(dd, run_sum - peak)
    stated = cfg["all"]
    for name, mine, theirs in (("trades", len(rs), stated["trades"]), ("win rate", len(wins) / len(rs) * 100.0, stated["win_rate_pct"]),
                               ("average R", total / len(rs), stated["avg_r"]), ("total R", total, stated["total_r"]),
                               ("max drawdown", dd, stated["max_drawdown_r"]), ("worst trade", min(rs), stated["worst_r"]),
                               ("sessions", sessions, cfg["sessions"])):
        if abs(mine - theirs) > 1e-6:
            problems[f"summary: {name}"] += 1
            examples[f"summary: {name}"] = f"recomputed {mine} vs stated {theirs}"

    signals = Counter(signal(i) for i in range(warmup, n - 1))
    print(f"{args.trades.name}: {len(trades)} trades against {n} bars ({t[0]} .. {t[-1]}), {sessions} sessions")
    print(f"settings: SL {cfg['sl_pct']}% TP {cfg['tp_pct']}% cost {cost} side {cfg['side']} weekend rule {weekend}"
          + (f" (no entry under {cfg['no_entry_min']:g} min, flat {cfg['flat_min']:g} min before the close)" if weekend else ""))
    print(f"signals found again: {signals[1]} long, {signals[-1]} short | exits: " + ", ".join(f"{k} {x}" for k, x in sorted(Counter(r["exit_reason"] for r in trades).items())))
    print(f"recomputed: win {len(wins) / len(rs) * 100:.1f}%  avg R {total / len(rs):+.4f}  total R {total:+.1f}  "
          f"PF {sum(wins) / -sum(losses_r):.2f}  max drawdown {dd:.1f}R  worst trade {min(rs):.2f}R")
    print(f"trades held over a week end: {len(over_weekend)}" + (f" (sum {sum(over_weekend):+.1f}R, worst {min(over_weekend):.2f}R)" if over_weekend else ""))
    print(f"a trade still open at the end of the data: {'yes, left out' if open_at_end else 'no'}")
    if problems:
        print("PROBLEMS:")
        for kind, count in problems.items():
            print(f"  {count} x {kind}   e.g. {examples[kind]}")
        return 1
    print("OK: every trade follows the rules, no signal was skipped, and the summary matches")
    return 0


if __name__ == "__main__":
    sys.exit(main())
