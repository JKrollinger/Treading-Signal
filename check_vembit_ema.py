#!/usr/bin/env python
"""Re-check a trade list written by backtest_vembit_ema.py against the bars it was made from.

    python check_vembit_ema.py output/backtest_vembit_ema_2026-11-27.csv
    python check_vembit_ema.py output/backtest_vembit_ema_weekend_2026-11-27.csv --bars output/bars_XAUUSD_M15.csv

Nothing is imported from the backtest, and neither pandas nor numpy is used: the EMAs, the signals,
the close of each trading week and the first exit of every trade are worked out again here in plain
loops from the bar file. The settings (stop, target, cost, side, weekend rule) are read from the
.json next to the trade list.

Per trade: a signal of that direction on the bar before the fill, the fill at that next bar's open,
stop and target at the stated distance, the exit on the first bar that allowed one and for the
stated reason and price, R and percent that follow from those prices, no overlap with the trade
before. Then the other way round: every signal that came while nothing was held, and that the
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

WARMUP = 300
WEEK_END_GAP = timedelta(hours=40)
BAR_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60}


def ema(values: list[float], n: int) -> list[float]:
    a, out = 2.0 / (n + 1), [values[0]]
    for x in values[1:]:
        out.append(a * x + (1.0 - a) * out[-1])
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Independent check of a backtest_vembit_ema.py trade list")
    parser.add_argument("trades", type=Path, help="the .csv trade list (its .json must sit next to it)")
    parser.add_argument("--bars", type=Path, help="bar file; default: bars_<symbol>_<timeframe>.csv in the same folder")
    args = parser.parse_args(argv)
    cfg = json.loads(args.trades.with_suffix(".json").read_text(encoding="utf-8"))
    if cfg["fill"] != "next_open":
        print("only next_open fills can be checked")
        return 2
    bars_path = args.bars or args.trades.parent / f"bars_{cfg['symbol']}_{cfg['timeframe']}.csv"

    t, o, h, l, c = [], [], [], [], []
    with bars_path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            t.append(datetime.fromisoformat(row["time"]))
            o.append(float(row["open"]))
            h.append(float(row["high"]))
            l.append(float(row["low"]))
            c.append(float(row["close"]))
    n = len(t)
    index = {x: i for i, x in enumerate(t)}
    bar = timedelta(minutes=BAR_MINUTES[cfg["timeframe"]])
    e20, e50 = ema(c, 20), ema(c, 50)
    sl, tp, cost = cfg["sl_pct"] / 100.0, cfg["tp_pct"] / 100.0, cfg["cost"]
    sides = {"both": (1, -1), "long": (1,), "short": (-1,)}[cfg["side"]]
    weekend = bool(cfg["weekend_flat"])
    no_entry, flat = timedelta(minutes=cfg["no_entry_min"]), timedelta(minutes=cfg["flat_min"])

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

    def signal(i: int) -> int:
        if i < 1:
            return 0
        if c[i] > e50[i] and c[i] > e20[i] and c[i - 1] <= e20[i - 1]:
            return 1
        if c[i] < e50[i] and c[i] < e20[i] and c[i - 1] >= e20[i - 1]:
            return -1
        return 0

    def too_late(i: int) -> bool:
        """The weekend rule turns down an order decided on bar i's close (filled at bar i+1's open)."""
        if not weekend:
            return False
        if week_close[i] is not None and week_close[i] - (t[i] + bar) < no_entry:
            return True
        return week_close[i + 1] is not None and week_close[i + 1] - t[i + 1] < no_entry

    def first_exit(k: int, s: int, entry: float):
        stop, target = entry * (1.0 - s * sl), entry * (1.0 + s * tp)
        for m in range(k, n):
            if m > k and s * (c[m - 1] - e20[m - 1]) < 0:
                return m, "ema", o[m]                   # decided on the close before, done at this open
            if weekend and week_close[m] is not None and week_close[m] - t[m] <= flat:
                return m, "weekend", o[m]
            if m > k and s * (o[m] - stop) <= 0:
                return m, "stop", o[m]                  # opened beyond the stop
            adverse, favourable = (l[m], h[m]) if s > 0 else (h[m], l[m])
            if s * (adverse - stop) <= 0:
                return m, "stop", stop
            if s * (favourable - target) >= 0:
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
        if k - 1 < WARMUP or signal(k - 1) != s:
            bad("no signal on the bar before the fill", row)
        if too_late(k - 1):
            bad("opened too late in the week", row)
        if abs(entry - o[k]) > 1e-9:
            bad("fill is not the next bar's open", row)
        if abs(float(row["stop"]) - entry * (1.0 - s * sl)) > 1e-6 or abs(float(row["target"]) - entry * (1.0 + s * tp)) > 1e-6:
            bad("stop or target level", row)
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
        for i in range(k, j - 1 if row["exit_reason"] == "ema" else j):
            held[i] = 1
        rs.append(r)

    # the other direction: a signal while nothing was held must be a trade (the last one may still be open)
    missed, open_at_end = [], False
    for i in range(WARMUP, n - 1):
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
    losses = [x for x in rs if x <= 0]
    total = sum(rs)
    run_sum, peak, dd = 0.0, 0.0, 0.0
    for x in rs:
        run_sum += x
        peak = max(peak, run_sum)
        dd = min(dd, run_sum - peak)
    stated = cfg["all"]
    for name, mine, theirs in (("trades", len(rs), stated["trades"]), ("win rate", len(wins) / len(rs) * 100.0, stated["win_rate_pct"]),
                               ("average R", total / len(rs), stated["avg_r"]), ("total R", total, stated["total_r"]),
                               ("max drawdown", dd, stated["max_drawdown_r"]), ("worst trade", min(rs), stated["worst_r"])):
        if abs(mine - theirs) > 1e-6:
            problems[f"summary: {name}"] += 1
            examples[f"summary: {name}"] = f"recomputed {mine} vs stated {theirs}"

    print(f"{args.trades.name}: {len(trades)} trades against {n} bars ({t[0]} .. {t[-1]})")
    print(f"settings: SL {cfg['sl_pct']}% TP {cfg['tp_pct']}% cost {cost} side {cfg['side']} weekend rule {weekend}"
          + (f" (no entry under {cfg['no_entry_min']:g} min, flat {cfg['flat_min']:g} min before the close)" if weekend else ""))
    print(f"recomputed: win {len(wins) / len(rs) * 100:.1f}%  avg R {total / len(rs):+.4f}  total R {total:+.1f}  "
          f"PF {sum(wins) / -sum(losses):.2f}  max drawdown {dd:.1f}R  worst trade {min(rs):.2f}R")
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
