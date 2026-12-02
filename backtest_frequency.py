#!/usr/bin/env python
"""Gold: what makes the Trend-join signals come more often, and what each change costs.

    python backtest_frequency.py                  # MT5 hourly XAUUSD, the broker's full history (about 10 years)
    python backtest_frequency.py --days 1460      # a shorter window

The live rules give one or two gold signals a month, and some months none. Signals are rare for
several reasons at once: one side a day, a break of yesterday's level at the day's own high or low,
ADX >= 20, the time/news filter, one signal a day, and none while one is followed (up to 10 days).
Each variant below changes one of those (or two, marked +) on top of the live settings, so the
table shows what more signals cost in win rate and average result.

Every row: trades a year, the share of months with a trade, the longest wait, win rate, the
average R after costs (and before), R a year, the deepest drawdown, the average R before 2022 and
from 2022, how many calendar years ended positive, and t (the average over its standard error).
With this many variants one of them looks good by chance, so a change is only worth a demo test
when it holds before and after 2022 and in most years, not because it tops one column.

Entries are taken on hourly closes (the live watch checks every 5 minutes), costs are 0.03% of the
price a round trip. Results: output/backtest_frequency_<date>.json
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, time
from pathlib import Path
from statistics import mean, pstdev
from zoneinfo import ZoneInfo

from backtest_squeeze import base_params
from premarket_scanner import backtest, config

SYMBOL = "XAUUSD"
COST_PCT = 0.03
SPLIT = "2022-01-01"
ONE_R_EXIT = dict(target_r=1.0, trail_atr_mult=None, partial_r=None)
H4 = dict(level_minutes=240, hod_tol_atr=0.1)
VARIANTS: dict[str, dict] = {
    "ที่ใช้อยู่": {},
    # the slot is free sooner, so the next signal is not blocked
    "ปิดทั้งไม้ที่ 1R": ONE_R_EXIT,
    "ปิดทั้งไม้ที่ 1.5R": dict(target_r=1.5, trail_atr_mult=None, partial_r=None),
    "ถือไม่เกิน 3 วัน": dict(max_hold_days=3),
    "ถือไม่เกิน 1 วัน": dict(max_hold_days=1),
    # more entries
    "ถือซ้อนได้ ไม่จำกัด": dict(overlap=True),
    "ถือซ้อนได้ สูงสุด 3 ไม้": dict(overlap=True, max_open=3),     # the risk gate's limit of open positions
    "วันละ 2 ไม้": dict(max_per_day=2),
    "ไม่ต้องอยู่ที่จุดสุดของวัน": dict(hod_tol_pct=100.0),
    "ห่างจุดสุดของวันได้ 0.5%": dict(hod_tol_pct=0.5),
    "ไม่กรอง ADX": dict(adx_min=None),
    "ไม่กรองเวลาและข่าว": dict(session_utc=None, friday_cutoff_utc=None, news_blackout=False),
    # two at once
    "ถือซ้อน + ปิดที่ 1R": dict(overlap=True, **ONE_R_EXIT),
    "ไม่กรอง ADX + ไม่ต้องอยู่ที่จุดสุด": dict(adx_min=None, hod_tol_pct=100.0),
    "ไม่กรอง ADX + ถือซ้อนสูงสุด 3": dict(adx_min=None, overlap=True, max_open=3),
    # a smaller "day": 4-hour bars give the levels, SMA200, ATR and ADX; 10 bars = 40 hours at most
    "กราฟ 4 ชม. แทนรายวัน": H4,
    "กราฟ 4 ชม. + ปิดที่ 1R": dict(**H4, **ONE_R_EXIT),
}


def live_base() -> backtest.Params:
    """The live gold settings: base_params (stop, half off, trail, hold, day-high tolerance, time/news filter) plus side and ADX."""
    side = {"long": "long", "short": "short", "both": "both"}[config.TREND_SIDES]
    return replace(base_params(SYMBOL), cost_pct=COST_PCT, side=side, adx_min=config.ADX_MIN if config.ADX_MIN > 0 else None)


def first_readable(bars, p: backtest.Params) -> datetime:
    """The first day the rules can be read (the 200-bar average needs its history): the window starts there."""
    daily = backtest.daily_levels(bars, p)
    d = daily.index[daily["y_sma"].notna() & daily["y_atr"].notna()][0]
    return d.to_pydatetime() if hasattr(d, "to_pydatetime") else datetime.combine(d, time())


def _part(trades: list[backtest.Trade]) -> dict:
    if not trades:
        return {"trades": 0}
    rs = [t.r_multiple for t in trades]
    return {"trades": len(rs), "win_pct": 100.0 * sum(r > 0 for r in rs) / len(rs), "avg_r": mean(rs), "total_r": sum(rs)}


def max_open(trades: list[backtest.Trade]) -> int:
    events = sorted([(t.entry_time, 1) for t in trades] + [(t.exit_time, -1) for t in trades], key=lambda e: (e[0], e[1]))
    now = top = 0
    for _, step in events:
        now += step
        top = max(top, now)
    return top


def stats(trades: list[backtest.Trade], first: datetime, last: datetime) -> dict:
    m = backtest.compute_metrics(trades)
    if not trades:
        return m
    trades = sorted(trades, key=lambda t: t.entry_time)
    years = max((last - first).days / 365.25, 1e-9)
    rs = [t.r_multiple for t in trades]
    sd = pstdev(rs)
    cost_r = [COST_PCT / 100.0 * t.entry / abs(t.entry - t.stop) for t in trades]
    months_all = (last.year - first.year) * 12 + last.month - first.month + 1
    months = {t.entry_time[:7] for t in trades}
    entries = [datetime.fromisoformat(t.entry_time) for t in trades]
    gaps = [(b - a).days for a, b in zip([first] + entries, entries + [last])]
    by_year: dict[str, float] = defaultdict(float)
    for t in trades:
        by_year[t.entry_time[:4]] += t.r_multiple
    m.update(
        per_year=len(trades) / years,
        months_with_trade_pct=100.0 * len(months) / months_all,
        longest_wait_days=max(gaps),
        avg_cost_r=mean(cost_r),
        avg_gross_r=m["avg_r"] + mean(cost_r),
        r_per_year=m["total_r"] / years,
        ret_dd=(m["total_r"] / years) / abs(m["max_drawdown_r"]) if m["max_drawdown_r"] < 0 else float("inf"),
        window_years=years,
        t_stat=m["avg_r"] / (sd / math.sqrt(len(rs))) if sd > 0 else float("nan"),
        before_2022=_part([t for t in trades if t.entry_time < SPLIT]),
        from_2022=_part([t for t in trades if t.entry_time >= SPLIT]),
        years={y: round(v, 2) for y, v in sorted(by_year.items())},
        years_positive=sum(v > 0 for v in by_year.values()),
        years_with_trades=len(by_year),
        sides={s: _part([t for t in trades if t.side == s]) for s in ("long", "short")},
        max_open=max_open(trades),
        avg_hold_hours=mean(t.bars_held for t in trades),
    )
    return m


def line(name: str, m: dict) -> str:
    if not m.get("trades"):
        return f"{name:<34} no trades"
    b, a = m["before_2022"], m["from_2022"]
    cell = lambda p: f"{p['avg_r']:+.2f}" if p.get("trades") else "  -  "  # noqa: E731
    return (f"{name:<34}{m['trades']:>6}{m['per_year']:>7.1f}{m['months_with_trade_pct']:>6.0f}%{m['longest_wait_days']:>6}"
            f"{m['win_rate_pct']:>6.0f}%{m['avg_r']:>+7.2f}{m['avg_gross_r']:>+7.2f}{m['r_per_year']:>+7.1f}{m['max_drawdown_r']:>7.1f}"
            f"{m['ret_dd']:>7.2f}{cell(b):>8}{cell(a):>7}{m['years_positive']:>4}/{m['years_with_trades']:<3}{m['t_stat']:>5.1f}{m['max_open']:>4}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gold: more frequent Trend-join signals, and what they cost")
    parser.add_argument("--days", type=int, default=3650)
    parser.add_argument("--output-dir", type=Path, default=config.OUTPUT_DIR)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)

    bars = backtest.load_mt5_hourly(SYMBOL, args.days)
    if not len(bars):
        print(f"{SYMBOL}: no hourly bars from MT5 (is the terminal open?)")
        return 1
    first, last = bars.index[0].to_pydatetime(), bars.index[-1].to_pydatetime()
    base = live_base()
    print(f"{SYMBOL} (MT5): {len(bars)} hourly bars, {first:%Y-%m-%d} to {last:%Y-%m-%d}")
    print(f"live settings: side {base.side}, stop {base.stop_atr_mult:g} ATR, half off at {base.partial_r:g}R, trail "
          f"{base.trail_atr_mult:g} ATR, hold {base.max_hold_days} days, ADX >= {base.adx_min}, at the day's high/low "
          f"within {base.hod_tol_pct:g}%, session {base.session_utc} UTC, cost {COST_PCT}% a round trip\n")
    print(f"{'':<34}{'TRADES':>6}{'/YEAR':>7}{'MONTHS':>7}{'WAIT':>6}{'WIN':>7}{'AVG R':>7}{'GROSS':>7}{'R/YR':>7}{'MAXDD':>7}"
          f"{'RET/DD':>7}{'<2022':>8}{'2022+':>7}{'+YRS':>8}{'t':>5}{'OPEN':>4}")
    report: dict = {}
    for name, extra in VARIANTS.items():
        p = replace(base, name=name, **extra)
        start = first_readable(bars, p)                    # after the 200-bar warm-up, so waits and rates are not diluted
        result = backtest.run_symbol(SYMBOL, bars, p, "mt5")
        m = stats(result.trades, start, last)
        print(line(name, m))
        report[name] = {"params": extra, "window_start": start.isoformat(), "metrics": m, "skipped": result.skipped}

    stamp = datetime.now(ZoneInfo(config.MARKET_TZ)).date().isoformat()
    out = args.output_dir / f"backtest_frequency_{stamp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"generated_at": datetime.now(ZoneInfo(config.MARKET_TZ)).isoformat(timespec="seconds"),
                               "symbol": SYMBOL, "bars": len(bars), "first": first.isoformat(), "last": last.isoformat(),
                               "live": {k: v for k, v in base.__dict__.items()}, "cost_pct": COST_PCT, "results": report},
                              indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print(f"\nSaved: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
