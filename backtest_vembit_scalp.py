#!/usr/bin/env python
"""A trend-pullback scalp rule set written for Vembit AI Desk, replayed on gold bars from MT5.

    python backtest_vembit_scalp.py                      # XAUUSD M1, the terminal's 100,000 bars (about 3.5 months)
    python backtest_vembit_scalp.py --timeframe M15      # about 4 years (M5: about 17 months)
    python backtest_vembit_scalp.py --cost 0.20 --bars-csv output/bars_vol_XAUUSD_M1.csv

The rules come from an Instagram clip (2026-11-26) that promotes the desk: an AI chat is asked for
"trend-following scalping on the 1-minute chart" and its 600-character answer is pasted into
Vembit. Read off the video frame:

    GO LONG WHEN      Close > EMA 200 and EMA 9 > EMA 21 and ADX > 20 and +DI > -DI and Close > VWAP
                      and RSI(7) crosses up 40 and ATR/Close > 0.05% and Mon-Fri, not 1st hour
    GO SHORT WHEN     Close < EMA 200 and EMA 9 < EMA 21 and ADX > 20 and -DI > +DI and Close < VWAP
                      and RSI(7) crosses down 60 and ATR/Close > 0.05% and Mon-Fri, not 1st hour
    CLOSE LONG WHEN   Close crosses down EMA 21 or RSI(7) > 80 or ADX < 16
    CLOSE SHORT WHEN  Close crosses up EMA 21 or RSI(7) < 20 or ADX < 16
    SETTINGS          Both | SL 0.3% crypto, 0.15% XAU/GBPJPY | TP 0.5%/0.25% | Opposite close ON |
                      AI ON | News veto ON | Test 30d

What that text leaves open is filled in as follows; how Vembit itself reads it is not documented:

* ADX, +DI, -DI and ATR over 14 bars and RSI over 7, all with Wilder's smoothing; EMAs of closes
* VWAP starts again with every trading session and weights each bar's typical price (H+L+C)/3 by
  MT5's tick count, the only volume a gold CFD has
* a session starts at the first bar after 45 minutes or more without bars (the daily break, the
  weekend); "not 1st hour" turns down signals on bars that open in a session's first 60 minutes.
  The broker's clock has bars from Monday to Friday only, so "Mon-Fri" removes nothing
* "crosses up": at or below the level one bar earlier, above it now (down: the mirror image).
  The exit at EMA 21 is that one bar, not every close on the wrong side of the line
* gold: stop 0.15% and target 0.25% of the entry price. "Opposite close ON": the entry signal of
  the other side closes the trade and opens that side
* "AI ON" and "News veto ON" let the desk skip trades as it sees fit; that part cannot be replayed

The bars are walked by the engine of backtest_vembit_ema.py, so fills (next bar's open), the stop
and target inside a bar, ``--cost`` (dollars per ounce per round trip), R and ``--weekend-flat``
mean the same here. The last lines of the report switch off, one at a time, the parts whose
reading is least certain.

Results: output/backtest_vembit_scalp_<timeframe>[_long|_short][_weekend]_<date>.json with the trade
list next to it as .csv, and the bars with their tick counts as output/bars_vol_<symbol>_<timeframe>.csv
(check_vembit_scalp.py re-checks a trade list against them).
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import backtest_vembit_ema as engine
from premarket_scanner import backtest, config

WARMUP = 1000                     # bars skipped so that EMA200 has settled
PARAMS = {"ema_fast": 9, "ema_slow": 21, "ema_trend": 200, "adx_n": 14, "atr_n": 14, "rsi_n": 7,
          "adx_entry": 20.0, "adx_exit": 16.0, "rsi_long": 40.0, "rsi_short": 60.0,
          "rsi_long_exit": 80.0, "rsi_short_exit": 20.0, "atr_min_pct": 0.05,
          "session_gap_min": 45, "first_min": 60}
# the parts of the rules whose reading is least certain, each switched off in turn
VARIANTS = {"no_vwap": ("ไม่มีเงื่อนไข VWAP", {"use_vwap": False}),
            "no_first_hour_rule": ("ไม่เว้นชั่วโมงแรก", {"skip_first_hour": False}),
            "no_atr_filter": ("ไม่กรอง ATR", {"use_atr": False}),
            "ema21_exit_by_side": ("ออกเมื่อปิดผิดฝั่ง EMA21", {"cross_exit": False})}


def wilder(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x).ewm(alpha=1.0 / n, adjust=False).mean().to_numpy()


def prepare(bars: pd.DataFrame, bar_min: int) -> dict:
    p = PARAMS
    d = engine.prepare(bars, bar_min)
    h, l, c, t = d["h"], d["l"], d["c"], d["t"]
    close = pd.Series(c)
    for key in ("ema_fast", "ema_slow", "ema_trend"):
        d[key] = close.ewm(span=p[key], adjust=False).mean().to_numpy()
    before = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(np.abs(h - before), np.abs(l - before)))
    up, down = np.r_[0.0, np.diff(h)], np.r_[0.0, -np.diff(l)]
    with np.errstate(divide="ignore", invalid="ignore"):
        tr_n = wilder(tr, p["adx_n"])
        d["pdi"] = 100.0 * wilder(np.where((up > down) & (up > 0), up, 0.0), p["adx_n"]) / tr_n
        d["mdi"] = 100.0 * wilder(np.where((down > up) & (down > 0), down, 0.0), p["adx_n"]) / tr_n
        dx = 100.0 * np.abs(d["pdi"] - d["mdi"]) / (d["pdi"] + d["mdi"])
        d["adx"] = wilder(np.nan_to_num(dx), p["adx_n"])
        d["atr"] = wilder(tr, p["atr_n"])
        change = np.r_[0.0, np.diff(c)]
        gain, loss = wilder(np.maximum(change, 0.0), p["rsi_n"]), wilder(np.maximum(-change, 0.0), p["rsi_n"])
        d["rsi"] = np.where(gain + loss > 0, 100.0 * gain / (gain + loss), 50.0)
    # trading sessions: VWAP starts again, and the first hour is counted, from each session's first bar
    opens = np.r_[True, np.diff(t) / np.timedelta64(1, "m") >= bar_min + p["session_gap_min"]]
    session = np.cumsum(opens) - 1
    d["since_open"] = (t - t[opens][session]) / np.timedelta64(1, "m")
    vol = bars["tick_volume"].to_numpy(float)
    paid = pd.Series((h + l + c) / 3.0 * vol)
    d["vwap"] = (paid.groupby(session).cumsum() / pd.Series(vol).groupby(session).cumsum()).to_numpy()
    d["weekday"] = bars.index.dayofweek.to_numpy()
    d["sessions"] = int(session[-1]) + 1
    return d


def conditions(d: dict, use_vwap: bool = True, skip_first_hour: bool = True, use_atr: bool = True) -> dict[str, np.ndarray]:
    """Every part of the entry rules as its own true/false array (the long side's names)."""
    p = PARAMS
    c, rsi = d["c"], d["rsi"]
    rsi_before = np.r_[np.nan, rsi[:-1]]
    always = np.ones(d["n"], bool)
    return {
        "above_ema_trend": c > d["ema_trend"], "below_ema_trend": c < d["ema_trend"],
        "fast_above_slow": d["ema_fast"] > d["ema_slow"], "fast_below_slow": d["ema_fast"] < d["ema_slow"],
        "adx_strong": d["adx"] > p["adx_entry"],
        "plus_di_leads": d["pdi"] > d["mdi"], "minus_di_leads": d["mdi"] > d["pdi"],
        "above_vwap": c > d["vwap"] if use_vwap else always, "below_vwap": c < d["vwap"] if use_vwap else always,
        "rsi_crosses_up": (rsi_before <= p["rsi_long"]) & (rsi > p["rsi_long"]),
        "rsi_crosses_down": (rsi_before >= p["rsi_short"]) & (rsi < p["rsi_short"]),
        "atr_enough": d["atr"] / c * 100.0 > p["atr_min_pct"] if use_atr else always,
        "weekday": d["weekday"] < 5,
        "past_first_hour": d["since_open"] >= p["first_min"] if skip_first_hour else always,
    }


def rules(d: dict, cross_exit: bool = True, **switches: bool) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Entry signal and exit reasons per bar, in the shape backtest_vembit_ema.simulate takes.

    ``cross_exit=False`` closes a trade on any close on the wrong side of EMA21 instead of only on
    the bar that crosses it (a long opened below EMA21 otherwise has no EMA exit until it has been above).
    """
    p = PARAMS
    k = conditions(d, **switches)
    c, slow, rsi = d["c"], d["ema_slow"], d["rsi"]
    below, above = c < slow, c > slow
    if cross_exit:
        c_before, slow_before = np.r_[np.nan, c[:-1]], np.r_[np.nan, slow[:-1]]
        below, above = below & (c_before >= slow_before), above & (c_before <= slow_before)
    allowed = k["atr_enough"] & k["weekday"] & k["past_first_hour"] & k["adx_strong"]
    long = allowed & k["above_ema_trend"] & k["fast_above_slow"] & k["plus_di_leads"] & k["above_vwap"] & k["rsi_crosses_up"]
    short = allowed & k["below_ema_trend"] & k["fast_below_slow"] & k["minus_di_leads"] & k["below_vwap"] & k["rsi_crosses_down"]
    weak = d["adx"] < p["adx_exit"]
    names = ["ema21", "rsi", "adx", "opposite"]
    leave_long = np.select([below, rsi > p["rsi_long_exit"], weak, short], names, "")
    leave_short = np.select([above, rsi < p["rsi_short_exit"], weak, long], names, "")
    return long.astype(int) - short.astype(int), leave_long, leave_short


def load_bars(args: argparse.Namespace) -> pd.DataFrame:
    if args.bars_csv:
        return pd.read_csv(args.bars_csv, index_col=0, parse_dates=True)
    bars = backtest.load_mt5_bars(args.symbol, args.timeframe, volume=True)
    if len(bars):
        args.output_dir.mkdir(parents=True, exist_ok=True)
        bars.to_csv(args.output_dir / f"bars_vol_{args.symbol}_{args.timeframe}.csv", index_label="time")
    return bars


def period(years: float):
    """How the trades are grouped over time: by year, quarter or month, whichever gives a readable table."""
    if years >= 2:
        return "รายปี", lambda x: x.entry_time[:4]
    if years >= 0.75:
        return "รายไตรมาส", lambda x: f"{x.entry_time[:4]}-Q{(int(x.entry_time[5:7]) + 2) // 3}"
    return "รายเดือน", lambda x: x.entry_time[:7]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The Vembit trend-pullback scalp rules on gold bars from MT5")
    parser.add_argument("--symbol", default="XAUUSD")
    parser.add_argument("--timeframe", choices=list(engine.BAR_MINUTES), default="M1")
    parser.add_argument("--sl", type=float, default=0.15, help="stop loss in percent of the entry price")
    parser.add_argument("--tp", type=float, default=0.25, help="take profit in percent of the entry price (0 = none)")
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
    if "tick_volume" not in bars or len(bars) <= WARMUP + 1:
        print(f"{args.symbol}: the bars need a tick_volume column and more than {WARMUP} rows")
        return 1
    bar_min = engine.BAR_MINUTES[args.timeframe]
    d = prepare(bars, bar_min)
    first, last = bars.index[WARMUP], bars.index[-1]
    years = (last - first).days / 365.25
    days = len(set(bars.index[WARMUP:].date))
    mid_price = float(np.median(d["c"][WARMUP:]))
    variant = {"side": args.side, "weekend_flat": args.weekend_flat, "no_entry_min": args.no_entry_min, "flat_min": args.flat_min}
    print(f"{args.symbol} {args.timeframe}: {d['n']} bars, tested {first:%Y-%m-%d} to {last:%Y-%m-%d} ({years:.2f} ปี, {days} วัน)"
          f" | ราคา {d['c'][WARMUP]:.0f} -> {d['c'][-1]:.0f}")
    print(f"SL {args.sl:g}% / TP {args.tp:g}% ของราคาเข้า | 1R ที่ราคากลาง {mid_price:.0f} = {mid_price * args.sl / 100:.2f}$"
          f" | ต้นทุน {args.cost:.2f}$ ต่อออนซ์ต่อรอบ = {args.cost / (mid_price * args.sl / 100):.3f}R | fill: {args.fill}"
          f" | ฝั่ง: {args.side}")

    def run(cost: float = args.cost, fill: str = args.fill, tp: float = args.tp, **switches: bool) -> tuple[list[backtest.Trade], dict]:
        return engine.simulate(d, args.sl, tp, cost, fill, args.symbol, warmup=WARMUP, side=args.side,
                               weekend_flat=args.weekend_flat, no_entry_min=args.no_entry_min,
                               flat_min=args.flat_min, rules=rules(d, **switches))

    # how often each part of the entry rules is true, and how many signals are left when all must hold
    k = {name: x[WARMUP:] for name, x in conditions(d).items()}
    share = {name: float(x.mean() * 100.0) for name, x in k.items()}
    sig = rules(d)[0][WARMUP:]
    share["long_signals_per_day"], share["short_signals_per_day"] = float((sig > 0).sum() / days), float((sig < 0).sum() / days)
    print(f"สัดส่วนแท่งที่แต่ละเงื่อนไขเป็นจริง: ปิด>EMA200 {share['above_ema_trend']:.0f}% · EMA9>EMA21 {share['fast_above_slow']:.0f}%"
          f" · ADX>{PARAMS['adx_entry']:g} {share['adx_strong']:.0f}% · ปิด>VWAP {share['above_vwap']:.0f}%"
          f" · ATR/ปิด>{PARAMS['atr_min_pct']:g}% {share['atr_enough']:.0f}% · พ้นชั่วโมงแรก {share['past_first_hour']:.0f}%"
          f" | สัญญาณต่อวัน: long {share['long_signals_per_day']:.1f} · short {share['short_signals_per_day']:.1f}")

    trades, info = run()
    if not trades:
        print("no trades")
        return 1
    report = {"all": engine.summarise(trades),
              "long": engine.summarise([x for x in trades if x.side == "long"]),
              "short": engine.summarise([x for x in trades if x.side == "short"]),
              "gross_all": engine.summarise(run(cost=0.0)[0])}
    # how far the average could be off with this many trades: its standard error
    report["all"]["avg_r_se"] = float(np.std([x.r_multiple for x in trades], ddof=1) / np.sqrt(len(trades)))
    head, line = engine.HEAD, engine.line
    print(f"\nผลหลังหักต้นทุน {args.cost:.2f}$ ({len(trades) / days:.1f} เทรด/วัน, ถือเฉลี่ย {report['all']['avg_bars_held'] * bar_min:.0f} นาที)\n{head}")
    print(line("ทั้งหมด", report["all"]))
    print(line("ฝั่งซื้อ (long)", report["long"]))
    print(line("ฝั่งขาย (short)", report["short"]))
    print(line("ไม่หักต้นทุน", report["gross_all"]))
    print(f"ค่าเฉลี่ยต่อเทรด {report['all']['avg_r']:+.3f}R บวกลบ {2 * report['all']['avg_r_se']:.3f}R (สองเท่าของค่าคลาดเคลื่อนมาตรฐาน จาก {len(trades)} เทรด)")
    w = report["all"]["worst_trade"]
    print(f"ไม้ที่ขาดทุนหนักสุด: {w['side']} เข้า {w['entry_time'][:16]} ที่ {w['entry']:.2f} ออก {w['exit_time'][:16]} ที่ {w['exit_price']:.2f}"
          f" ({w['exit_reason']}) = {report['all']['worst_r']:.2f}R / {report['all']['worst_pct']:.2f}% ของราคา")

    report["by_exit"] = engine.grouped(trades, lambda x: x.exit_reason)
    print(f"\nแยกตามวิธีออก (stop = SL, target = TP, ema21 = ปิดตัดข้าม EMA21, rsi = RSI สุดขั้ว, adx = ADX ต่ำกว่า {PARAMS['adx_exit']:g},"
          f" opposite = สัญญาณฝั่งตรงข้าม, weekend = ปิดก่อนตลาดปิดสัปดาห์)\n{head}")
    for name, m in report["by_exit"].items():
        print(line(name, m))

    label, key = period(years)
    report["by_period"] = engine.grouped(trades, key)
    print(f"\nแยก{label}\n{head}")
    for name, m in report["by_period"].items():
        print(line(name, m))

    half = len(trades) // 2
    report["halves"] = {"first": engine.summarise(trades[:half]), "second": engine.summarise(trades[half:])}
    print(f"\nครึ่งแรก / ครึ่งหลังของเทรด\n{head}")
    print(line("ครึ่งแรก", report["halves"]["first"]))
    print(line("ครึ่งหลัง", report["halves"]["second"]))

    report["by_cost"] = {f"{x:.2f}": engine.summarise(run(cost=x)[0]) for x in engine.COSTS}
    print("\nความไวต่อต้นทุน (AVG R ต่อเทรด): " + " · ".join(f"{x}$: {m['avg_r']:+.3f}" for x, m in report["by_cost"].items()))
    report["by_fill"] = {x: engine.summarise(run(fill=x)[0]) for x in ("next_open", "close")}
    print("รูปแบบการเข้าออเดอร์ (AVG R ต่อเทรด): " + " · ".join(f"{x}: {m['avg_r']:+.3f} ({m['trades']} เทรด)" for x, m in report["by_fill"].items()))
    a = report["all"]
    print(f"วินเรทที่ต้องได้เพื่อเท่าทุน (จากขนาดกำไร/ขาดทุนเฉลี่ยจริง): {a['breakeven_win_pct']:.1f}% | ได้จริง {a['win_rate_pct']:.1f}%"
          f" | แท่งที่แตะทั้ง SL และ TP (นับเป็น SL): {info['both_touched']}"
          + (f" | สัญญาณที่กฎสุดสัปดาห์ไม่ให้เข้า: {info['blocked_entries']}" if args.weekend_flat else ""))

    report["variants"] = {name: engine.summarise(run(**switches)[0]) for name, (_, switches) in VARIANTS.items()}
    report["variants"]["no_target"] = engine.summarise(run(tp=0.0)[0])
    report["variants_gross"] = {name: engine.summarise(run(cost=0.0, **switches)[0]) for name, (_, switches) in VARIANTS.items()}
    report["variants_gross"]["no_target"] = engine.summarise(run(cost=0.0, tp=0.0)[0])
    labels = {name: text for name, (text, _) in VARIANTS.items()} | {"no_target": "ไม่ตั้ง TP"}
    print(f"\nถ้าอ่านกฎต่างไปทีละจุด (หลังหักต้นทุน {args.cost:.2f}$; คอลัมน์ขวาสุดคือ AVG R ก่อนหักต้นทุน)\n{head}{'GROSS':>8}")
    print(line("ตามกฎ", report["all"]) + f"{report['gross_all']['avg_r']:>8.3f}")
    for name, m in report["variants"].items():
        print(line(labels[name], m) + (f"{report['variants_gross'][name]['avg_r']:>8.3f}" if m.get("trades") else ""))

    now = datetime.now(ZoneInfo(config.MARKET_TZ))
    args.output_dir.mkdir(parents=True, exist_ok=True)
    suffix = ("" if args.side == "both" else f"_{args.side}") + ("_weekend" if args.weekend_flat else "")
    out = args.output_dir / f"backtest_vembit_scalp_{args.timeframe}{suffix}_{now.date().isoformat()}.json"
    out.write_text(json.dumps({"generated_at": now.isoformat(timespec="seconds"), "symbol": args.symbol,
                               "timeframe": args.timeframe, "bars": d["n"], "warmup": WARMUP, "first_bar": str(first),
                               "last_bar": str(last), "years": years, "days": days, "sessions": d["sessions"],
                               "sl_pct": args.sl, "tp_pct": args.tp, "cost": args.cost, "fill": args.fill, **variant,
                               **info, "params": PARAMS, "condition_share_pct": share, **report},
                              indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    with out.with_suffix(".csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(asdict(trades[0])))
        writer.writeheader()
        writer.writerows(asdict(x) for x in trades)
    print(f"\nSaved: {out} (+ .csv)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
