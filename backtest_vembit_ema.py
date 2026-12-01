#!/usr/bin/env python
"""The EMA 20/50 rules written for Vembit AI Desk, replayed on gold 15-minute bars from MT5.

    python backtest_vembit_ema.py                     # XAUUSD M15, the terminal's 100,000 bars (about 4 years)
    python backtest_vembit_ema.py --side long         # the long rules alone, simulated from scratch
    python backtest_vembit_ema.py --weekend-flat      # nothing new in the week's last hour, flat before it closes
    python backtest_vembit_ema.py --cost 0.20 --bars-csv output/bars_XAUUSD_M15.csv

Rules, read only from finished 15-minute bars (EMAs on closes):

* long:  close above EMA50 and the close crosses above EMA20
         (previous close at or below its EMA20, this close above its EMA20)
* short: the mirror image
* a long is closed when a bar closes below EMA20, a short when a bar closes above it. The opposite
  signal can only appear on such a bar, so "close on the opposite signal" is the same event and the
  trade turns around there.
* stop 0.30% and target 0.60% of the entry price; one position at a time

Fills: an order decided on a bar's close is filled at the next bar's open (``--fill close`` fills at
that close instead, which is what a simple backtester usually does). Stop and target are watched
inside every later bar: a bar that touches both counts as a stop, a gap through the stop is filled
at the open, a gap through the target only gets the target. A trade still open at the end of the
data is left out.

Cost: ``--cost`` is a price difference in dollars per ounce, taken once per round trip, the same
unit as the XAUUSD quote and its spread (0.30 = 30 points; 30 dollars on a 1.00 lot of 100 ounces,
0.30 dollars on 0.01 lot). It is not a fee per order. R is the result in units of the stop distance.

``--weekend-flat`` reads the trading week off the bars: a week ends at the last bar before a closure
of 40 hours or more, whatever the clock says (a holiday Friday or an early close moves it). No trade
is opened once fewer than ``--no-entry-min`` minutes of the week are left, and an open one is closed
``--flat-min`` minutes before the week closes.

Results: output/backtest_vembit_ema[_long|_short][_weekend]_<date>.json and the trade list next to it
as .csv; the bars pulled from MT5 are saved as output/bars_<symbol>_<timeframe>.csv so that a result
can be checked against them (check_vembit_ema.py).
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from premarket_scanner import backtest, config

WARMUP = 300                      # bars skipped so that EMA50 has settled
COSTS = (0.0, 0.10, 0.20, 0.30, 0.50)
BAR_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60}
WEEK_END_GAP_MIN = 40 * 60        # a closure this long ends the trading week


def prepare(bars: pd.DataFrame, bar_min: int = 15) -> dict:
    o, h, l, c = (bars[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    t = bars.index.to_numpy()
    close = pd.Series(c)
    # minutes between each bar's close and the close of its trading week; unknown (inf) in the
    # last, unfinished week
    step = np.diff(t) / np.timedelta64(1, "m")
    week_last = np.flatnonzero(step >= WEEK_END_GAP_MIN)
    left = np.full(len(t), np.inf)
    which = np.searchsorted(week_last, np.arange(len(t)))
    known = which < len(week_last)
    left[known] = (t[week_last[which[known]]] - t[known]) / np.timedelta64(1, "m")
    return {"o": o, "h": h, "l": l, "c": c, "t": t, "n": len(c), "bar_min": bar_min,
            "e20": close.ewm(span=20, adjust=False).mean().to_numpy(),
            "e50": close.ewm(span=50, adjust=False).mean().to_numpy(),
            "left": left, "week_last": week_last}


def signals(d: dict) -> np.ndarray:
    """+1 / -1 on the bar whose close gives a long / short signal, 0 elsewhere."""
    c, e20, e50 = d["c"], d["e20"], d["e50"]
    was_at_or_below = np.r_[False, c[:-1] <= e20[:-1]]
    was_at_or_above = np.r_[False, c[:-1] >= e20[:-1]]
    long = (c > e50) & was_at_or_below & (c > e20)
    short = (c < e50) & was_at_or_above & (c < e20)
    return long.astype(int) - short.astype(int)


def ema_rules(d: dict) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The three arrays ``simulate`` runs on, one value per bar: the entry decided on that bar's
    close (+1 long, -1 short, 0 none) and why a long / a short is closed on that close ("" = it stays)."""
    c, e20 = d["c"], d["e20"]
    return signals(d), np.where(c < e20, "ema", ""), np.where(c > e20, "ema", "")


def simulate(d: dict, sl_pct: float, tp_pct: float, cost: float, fill: str = "next_open",
             symbol: str = "XAUUSD", warmup: int = WARMUP, side: str = "both", weekend_flat: bool = False,
             no_entry_min: float = 60.0, flat_min: float = 15.0,
             rules: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None) -> tuple[list[backtest.Trade], dict]:
    """Walk the bars once. Returns the trades and two counts: bars that touched both stop and
    target, and signals turned down by the weekend rule.

    ``rules`` swaps in another rule set in the shape ``ema_rules`` returns (backtest_vembit_scalp.py
    does); ``tp_pct`` 0 means no target. Trade times are bar opening times on the broker's clock;
    with ``fill="close"`` the fill itself happens at the end of that bar.
    """
    o, h, l, c, t, n = d["o"], d["h"], d["l"], d["c"], d["t"], d["n"]
    left, bar_min = d["left"], d["bar_min"]
    sig, leave_long, leave_short = rules if rules is not None else ema_rules(d)
    if side != "both":
        sig = np.where(sig == (1 if side == "long" else -1), sig, 0)
    trades: list[backtest.Trade] = []
    info = {"both_touched": 0, "blocked_entries": 0}
    pos, entry, stop, entry_i = 0, 0.0, 0.0, -1
    target: float | None = None
    queued_exit, queued_entry = "", 0

    def open_trade(i: int, price: float, direction: int) -> None:
        nonlocal pos, entry, stop, target, entry_i
        pos, entry, entry_i = direction, price, i
        stop = price * (1.0 - direction * sl_pct / 100.0)
        target = price * (1.0 + direction * tp_pct / 100.0) if tp_pct > 0 else None

    def close_trade(i: int, price: float, reason: str) -> None:
        nonlocal pos
        risk = entry * sl_pct / 100.0
        net = pos * (price - entry) - cost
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
                open_trade(i, o[i], queued_entry)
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

        # bar i has closed: the exit rules first, then a new entry if nothing is held any more
        leaving = (leave_long[i] if pos > 0 else leave_short[i]) if pos else ""
        if leaving and fill == "close":
            close_trade(i, c[i], leaving)
            leaving = ""
        if pos and weekend_flat and fill == "close" and left[i] <= flat_min:
            close_trade(i, c[i], "weekend")
        if (not pos or leaving) and sig[i] and i < n - 1:
            if weekend_flat and left[i] < no_entry_min:
                info["blocked_entries"] += 1
            elif fill == "close":
                open_trade(i, c[i], int(sig[i]))
            else:
                queued_entry = int(sig[i])
        queued_exit = leaving
    return trades, info


def summarise(trades: list[backtest.Trade]) -> dict:
    m = backtest.compute_metrics(trades)
    if not m.get("trades"):
        return m
    # measured from the starting balance too: compute_metrics takes the first trade's result as
    # the first peak, which hides a drawdown that begins with the very first trade
    cum = np.cumsum([x.r_multiple for x in trades])
    m["max_drawdown_r"] = float((cum - np.maximum(np.maximum.accumulate(cum), 0.0)).min())
    win, loss = m["avg_win_r"], -m["avg_loss_r"]
    m["breakeven_win_pct"] = 100.0 * loss / (win + loss) if win + loss > 0 else None
    worst = min(trades, key=lambda x: x.r_multiple)
    m["worst_r"], m["worst_pct"] = worst.r_multiple, worst.pct_return
    m["worst_trade"] = {"side": worst.side, "entry_time": worst.entry_time, "exit_time": worst.exit_time,
                        "exit_reason": worst.exit_reason, "entry": worst.entry, "exit_price": worst.exit_price}
    return m


def grouped(trades: list[backtest.Trade], key) -> dict[str, dict]:
    groups: dict[str, list[backtest.Trade]] = {}
    for tr in trades:
        groups.setdefault(key(tr), []).append(tr)
    return {k: summarise(v) for k, v in sorted(groups.items())}


def line(name: str, m: dict) -> str:
    if not m.get("trades"):
        return f"{name:<16}{'-':>7}"
    pf = "inf" if m["profit_factor"] == float("inf") else f"{m['profit_factor']:.2f}"
    return (f"{name:<16}{m['trades']:>7}{m['win_rate_pct']:>7.1f}{m['avg_r']:>8.3f}{m['avg_win_r']:>7.2f}"
            f"{m['avg_loss_r']:>7.2f}{m['total_r']:>9.1f}{pf:>6}{m['max_drawdown_r']:>8.1f}"
            f"{m['avg_pct']:>8.3f}{m['total_pct']:>8.1f}{m['avg_bars_held']:>7.1f}{m['worst_r']:>8.2f}")


HEAD = (f"{'':<16}{'N':>7}{'WIN%':>7}{'AVG R':>8}{'W R':>7}{'L R':>7}{'TOTAL R':>9}{'PF':>6}{'MAXDD':>8}"
        f"{'AVG %':>8}{'SUM %':>8}{'BARS':>7}{'WORST':>8}")


def load_bars(args: argparse.Namespace) -> pd.DataFrame:
    if args.bars_csv:
        return pd.read_csv(args.bars_csv, index_col=0, parse_dates=True)
    bars = backtest.load_mt5_bars(args.symbol, args.timeframe)
    if len(bars):
        args.output_dir.mkdir(parents=True, exist_ok=True)
        bars.to_csv(args.output_dir / f"bars_{args.symbol}_{args.timeframe}.csv", index_label="time")
    return bars


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The Vembit EMA 20/50 rules on gold M15 bars from MT5")
    parser.add_argument("--symbol", default="XAUUSD")
    parser.add_argument("--timeframe", choices=list(BAR_MINUTES), default="M15")
    parser.add_argument("--sl", type=float, default=0.30, help="stop loss in percent of the entry price")
    parser.add_argument("--tp", type=float, default=0.60, help="take profit in percent of the entry price")
    parser.add_argument("--cost", type=float, default=0.30,
                        help="price difference in dollars per ounce, once per round trip (spread plus any commission)")
    parser.add_argument("--fill", choices=["next_open", "close"], default="next_open")
    parser.add_argument("--side", choices=["both", "long", "short"], default="both")
    parser.add_argument("--weekend-flat", action="store_true",
                        help="open nothing late in the trading week and be flat before it closes")
    parser.add_argument("--no-entry-min", type=float, default=60.0, help="with --weekend-flat: minutes of the week that must be left to open a trade")
    parser.add_argument("--flat-min", type=float, default=15.0, help="with --weekend-flat: minutes before the week's close at which a trade is closed")
    parser.add_argument("--bars-csv", type=Path, help="read the bars from this file (as saved by an earlier run) instead of MT5")
    parser.add_argument("--output-dir", type=Path, default=config.OUTPUT_DIR)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)

    bars = load_bars(args)
    if not len(bars):
        print(f"{args.symbol}: no {args.timeframe} data from MT5 (is the terminal open?)")
        return 1
    bar_min = BAR_MINUTES[args.timeframe]
    d = prepare(bars, bar_min)
    first, last = bars.index[WARMUP], bars.index[-1]
    years = (last - first).days / 365.25
    days = len(set(bars.index[WARMUP:].date))
    mid_price = float(np.median(d["c"][WARMUP:]))
    variant = {"side": args.side, "weekend_flat": args.weekend_flat, "no_entry_min": args.no_entry_min, "flat_min": args.flat_min}
    print(f"{args.symbol} {args.timeframe}: {d['n']} bars, tested {first:%Y-%m-%d} to {last:%Y-%m-%d} ({years:.1f} ปี, {days} วัน)"
          f" | ราคา {d['c'][WARMUP]:.0f} -> {d['c'][-1]:.0f}")
    print(f"SL {args.sl:g}% / TP {args.tp:g}% ของราคาเข้า | 1R ที่ราคากลาง {mid_price:.0f} = {mid_price * args.sl / 100:.2f}$"
          f" | ต้นทุน {args.cost:.2f}$ ต่อออนซ์ต่อรอบ = {args.cost / (mid_price * args.sl / 100):.3f}R | fill: {args.fill}"
          f" | ฝั่ง: {args.side}")
    closes = Counter(f"{pd.Timestamp(x) + pd.Timedelta(minutes=bar_min):%a %H:%M}" for x in d["t"][d["week_last"]])
    if args.weekend_flat:
        print(f"กฎสุดสัปดาห์: ไม่เปิดไม้ใหม่เมื่อเหลือเวลาน้อยกว่า {args.no_entry_min:g} นาที และปิดสถานะ {args.flat_min:g} นาทีก่อนตลาดปิดสัปดาห์"
              f" | พบการปิดสัปดาห์ {len(d['week_last'])} ครั้งในข้อมูล เวลาปิดตามนาฬิกาโบรก: "
              + ", ".join(f"{k} x{v}" for k, v in closes.most_common(4)))

    def run(cost: float = args.cost, fill: str = args.fill) -> tuple[list[backtest.Trade], dict]:
        return simulate(d, args.sl, args.tp, cost, fill, args.symbol, side=args.side, weekend_flat=args.weekend_flat,
                        no_entry_min=args.no_entry_min, flat_min=args.flat_min)

    trades, info = run()
    if not trades:
        print("no trades")
        return 1
    report = {"all": summarise(trades),
              "long": summarise([x for x in trades if x.side == "long"]),
              "short": summarise([x for x in trades if x.side == "short"]),
              "gross_all": summarise(run(cost=0.0)[0])}
    print(f"\nผลหลังหักต้นทุน {args.cost:.2f}$ ({len(trades) / days:.1f} เทรด/วัน)\n{HEAD}")
    print(line("ทั้งหมด", report["all"]))
    print(line("ฝั่งซื้อ (long)", report["long"]))
    print(line("ฝั่งขาย (short)", report["short"]))
    print(line("ไม่หักต้นทุน", report["gross_all"]))
    w = report["all"]["worst_trade"]
    print(f"ไม้ที่ขาดทุนหนักสุด: {w['side']} เข้า {w['entry_time'][:16]} ที่ {w['entry']:.2f} ออก {w['exit_time'][:16]} ที่ {w['exit_price']:.2f}"
          f" ({w['exit_reason']}) = {report['all']['worst_r']:.2f}R / {report['all']['worst_pct']:.2f}% ของราคา")

    report["by_exit"] = grouped(trades, lambda x: x.exit_reason)
    print(f"\nแยกตามวิธีออก (stop = SL, target = TP, ema = แท่งปิดข้าม EMA20, weekend = ปิดก่อนตลาดปิดสัปดาห์)\n{HEAD}")
    for k, m in report["by_exit"].items():
        print(line(k, m))

    report["by_year"] = grouped(trades, lambda x: x.entry_time[:4])
    print(f"\nแยกรายปี\n{HEAD}")
    for k, m in report["by_year"].items():
        print(line(k, m))

    half = len(trades) // 2
    report["halves"] = {"first": summarise(trades[:half]), "second": summarise(trades[half:])}
    print(f"\nครึ่งแรก / ครึ่งหลังของเทรด\n{HEAD}")
    print(line("ครึ่งแรก", report["halves"]["first"]))
    print(line("ครึ่งหลัง", report["halves"]["second"]))

    report["by_cost"] = {f"{k:.2f}": summarise(run(cost=k)[0]) for k in COSTS}
    print("\nความไวต่อต้นทุน (AVG R ต่อเทรด): " + " · ".join(f"{k}$: {m['avg_r']:+.3f}" for k, m in report["by_cost"].items()))
    report["by_fill"] = {k: summarise(run(fill=k)[0]) for k in ("next_open", "close")}
    print("รูปแบบการเข้าออเดอร์ (AVG R ต่อเทรด): " + " · ".join(f"{k}: {m['avg_r']:+.3f} ({m['trades']} เทรด)" for k, m in report["by_fill"].items()))
    a = report["all"]
    print(f"วินเรทที่ต้องได้เพื่อเท่าทุน (จากขนาดกำไร/ขาดทุนเฉลี่ยจริง): {a['breakeven_win_pct']:.1f}% | ได้จริง {a['win_rate_pct']:.1f}%"
          f" | แท่งที่แตะทั้ง SL และ TP (นับเป็น SL): {info['both_touched']}"
          + (f" | สัญญาณที่กฎสุดสัปดาห์ไม่ให้เข้า: {info['blocked_entries']}" if args.weekend_flat else ""))

    now = datetime.now(ZoneInfo(config.MARKET_TZ))
    args.output_dir.mkdir(parents=True, exist_ok=True)
    suffix = ("" if args.side == "both" else f"_{args.side}") + ("_weekend" if args.weekend_flat else "")
    out = args.output_dir / f"backtest_vembit_ema{suffix}_{now.date().isoformat()}.json"
    out.write_text(json.dumps({"generated_at": now.isoformat(timespec="seconds"), "symbol": args.symbol,
                               "timeframe": args.timeframe, "bars": d["n"], "first_bar": str(first), "last_bar": str(last),
                               "years": years, "days": days, "sl_pct": args.sl, "tp_pct": args.tp, "cost": args.cost,
                               "fill": args.fill, **variant, **info, "week_ends": len(d["week_last"]),
                               "week_close_times": dict(closes.most_common()), **report},
                              indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    with out.with_suffix(".csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(asdict(trades[0])))
        writer.writeheader()
        writer.writerows(asdict(x) for x in trades)
    print(f"\nSaved: {out} (+ .csv)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
