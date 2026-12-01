#!/usr/bin/env python
"""Checks rule_sweep.py five ways.

    python check_rule_sweep.py

1. Reading a sweep file: the lines, the combinations and their order, names that move together,
   the where line, a setting swept as a line of its own, --set, the text of each combination, and
   the mistakes a file can hold.
2. A market made by hand, small enough to work every trade out on paper: which trades fall in
   the first part and which in the second (one opened on the last bar of the first part and closed
   after it, one opened on the first bar of the second), the sums, the ranking and its tie, the
   neighbours, the rank correlation and the verdict.
3. The rank correlation, the flags and the verdicts on made-up numbers whose answer is known.
4. On gold bars (the saved ones, or made-up bars when there are none): every combination must be
   the lab's own run of that combination's rule file, trade for trade, from a lab that shares
   nothing with the sweep; the two parts must be the lab's own 70 / 30 table; and the numbers of
   each part, the neighbours and the ranking are worked out again here in plain Python.
5. The command: what it writes (JSON a strict reader accepts, one CSV row per combination, the
   first pick as a rule file the lab reads back to the same numbers) and what it refuses.

Nothing here reads MT5. Exit code 1 when anything differs.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import math
import random
import re
import statistics
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

import pandas as pd

import rule_lab
import rule_lang
import rule_sweep

ROOT = Path(__file__).parent
problems: list[str] = []
checked = 0


def expect(label: str, got, want, tol: float = 1e-9) -> None:
    global checked
    checked += 1
    if isinstance(want, float) and isinstance(got, (int, float)) and not isinstance(got, bool):
        ok = math.isclose(float(got), want, rel_tol=tol, abs_tol=tol)
    elif isinstance(want, (list, tuple)) and isinstance(got, (list, tuple)) and len(got) == len(want) \
            and all(isinstance(w, float) for w in want):
        ok = all(isinstance(g, (int, float)) and math.isclose(float(g), w, rel_tol=tol, abs_tol=tol) for g, w in zip(got, want))
    else:
        ok = got == want
    if not ok:
        problems.append(f"{label}: got {got!r}, expected {want!r}")


def refused(label: str, part: str, make) -> None:
    """``make`` must raise a RuleError whose message holds ``part``."""
    try:
        make()
        expect(label, "no error", part)
    except rule_lang.RuleError as exc:
        expect(label, part in str(exc), True)
        if part not in str(exc):
            problems[-1] += f" (message: {exc})"


def lab_args(**over) -> argparse.Namespace:
    base = dict(tz="UTC", warmup=None, cost=0.30, fee_pct=0.0, fill="next_open", side=None, weekend_flat=False,
                no_entry_min=60.0, flat_min=15.0, symbol="XAUUSD", timeframe="M15", levels_from="fill")
    return argparse.Namespace(**{**base, **over})


# 1. Reading a sweep file ---------------------------------------------------------------
FILE = """# a comment with {braces} that is not a rule
name: demo
long: ema({fast}) crosses_above ema({Slow}) and rsi(14) > {up}     # {fast} here is a note
short: ema({fast}) crosses_below ema({slow}) and rsi(14) < {down}
stop loss: {sl}
sweep slow: 34, 21
sweep fast: 9, 21, 5
sweep up, down: 55/45, 50/50
sweep sl: 2
sweep Take Profit %: 0, 1.5
where: fast < slow
"""


def check_reading() -> None:
    g = rule_sweep.read_grid(FILE, "demo", "demo.txt")
    expect("lines in the order written, each line's own names", [a.names for a in g.axes],
           [("slow",), ("fast",), ("up", "down"), ("sl",), ("take_profit",)])
    expect("numbers of one name are put in order, pairs stay as written", [a.steps for a in g.axes],
           [[("21",), ("34",)], [("5",), ("9",), ("21",)], [("55", "45"), ("50", "50")], [("2",)], [("0",), ("1.5",)]])
    expect("names written as {name}, whatever their case, comments left out", g.inline, {"fast", "slow", "up", "down", "sl"})
    expect("every value with every value", g.size(), 2 * 3 * 2 * 1 * 2)
    combos = g.combos()
    # fast < slow leaves out fast=21 with slow=21: one of the six (slow, fast) pairs, times the four other choices
    expect("where leaves out what it says", (len(combos), any(g.values(c)["fast"] == "21" and g.values(c)["slow"] == "21" for c in combos)), (20, False))
    expect("the first line moves slowest", [g.label(c) for c in combos[:3]],
           ["slow=21 fast=5 up=55 down=45 sl=2 take_profit=0", "slow=21 fast=5 up=55 down=45 sl=2 take_profit=1.5",
            "slow=21 fast=5 up=50 down=50 sl=2 take_profit=0"])
    text = g.text(combos[1]).splitlines()
    expect("a combination's rule file: names filled in, comments untouched", text[:5], [
        "# a comment with {braces} that is not a rule", "name: demo",
        "long: ema(5) crosses_above ema(21) and rsi(14) > 55     # {fast} here is a note",
        "short: ema(5) crosses_below ema(21) and rsi(14) < 45", "stop loss: 2"])
    expect("... sweep lines blanked, the swept setting added as a line", text[5:], ["", "", "", "", "", "", "take_profit: 1.5"])
    s = rule_lab.parse_strategy(g.text(combos[1]), g.name, g.source)
    expect("... and the lab reads it", (s.long, s.sl_pct, s.tp_pct), ("ema(5) crosses_above ema(21) and rsi(14) > 55", 2.0, 1.5))
    made = rule_sweep.strategies(g)
    expect("every combination becomes a strategy", (len(made), {x[1].tp_pct for x in made}, {x[1].long.split(" > ")[1] for x in made}), (20, {0.0, 1.5}, {"55", "50"}))

    # --set: replaces a line with the same names, adds a new one, and sweeps a file that has no sweep lines
    g2 = rule_sweep.read_grid(FILE, "demo", "demo.txt", ["fast=13,9", "max bars=10,20", "up,down=60/40"])
    expect("--set replaces and adds", [(a.names, a.steps) for a in g2.axes][1:3] + [(g2.axes[-1].names, g2.axes[-1].steps)],
           [(("fast",), [("9",), ("13",)]), (("up", "down"), [("60", "40")]), (("max_bars",), [("10",), ("20",)])])
    plain = "long: close > ema(50)\nstop loss: 1\n"
    g3 = rule_sweep.read_grid(plain, "plain", sets=["Stop Loss=0.5,1", "side=both,long"])
    expect("--set on a file without sweep lines", ([g3.label(c) for c in g3.combos()], g3.text(g3.combos()[3]).splitlines()[-2:]),
           (["stop_loss=0.5 side=both", "stop_loss=0.5 side=long", "stop_loss=1 side=both", "stop_loss=1 side=long"], ["stop_loss: 1", "side: long"]))
    last = rule_lab.parse_strategy(g3.text(g3.combos()[3]), "plain")
    expect("... a setting written twice keeps the swept value", (last.sl_pct, last.side), (1.0, "long"))
    expect("words have no nearby value, numbers do", [list(rule_sweep.neighbours(g3, (0, 0)))], [[(-1, 0), (1, 0)]])
    expect("where with a number and two clauses", len(rule_sweep.read_grid(FILE.replace("where: fast < slow", "where: fast < slow and fast >= 9"), "d").combos()), 12)

    for label, part, text, sets in (
            ("no sweep line at all", "ไม่มีอะไรให้สวีป", plain, []),
            ("a {name} without a sweep line", "{slow}", FILE.replace("sweep slow: 34, 21\n", ""), []),
            ("a sweep name that nothing uses", "ไม่ได้ถูกใช้", FILE + "sweep speed: 1, 2\n", []),
            ("a rule as a setting", "ไม่ได้ถูกใช้", plain, ["long=a,b"]),
            ("the same name on two lines", "มากกว่าหนึ่งบรรทัด", FILE + "sweep fast: 1, 2\n", []),
            ("a value twice", "ซ้ำ", FILE.replace("sweep fast: 9, 21, 5", "sweep fast: 9, 5, 9.0"), []),
            ("a pair with one value", "ต้องมี 2 ค่า", FILE.replace("55/45, 50/50", "55/45, 50"), []),
            ("no values", "ไม่มีค่าให้ลอง", FILE.replace("sweep sl: 2", "sweep sl:"), []),
            ("a value that is not one word", "อ่านไม่ได้", FILE.replace("sweep sl: 2", "sweep sl: 2 or 3"), []),
            ("sweep without a name", "ต้องมีชื่อ", FILE + "sweep : 1, 2\n", []),
            ("where with a name that is not swept", "where ใช้ชื่อ", FILE.replace("fast < slow", "fast < period"), []),
            ("where that cannot be read", "อ่านไม่ได้", FILE.replace("fast < slow", "fast less than slow"), []),
            ("where on words", "ไม่ใช่ตัวเลข", plain, ["side=both,long", "sl=1,2", ]),
            ("--set without =", "ชื่อ=ค่า", FILE, ["fast 5 9"]),
            ("--set on half of a pair", "ครบชุดเดิม", FILE, ["up=50,60"])):
        if label == "where on words":
            text = plain + "where: side < sl\n"
        refused(f"refused: {label}", part, lambda t=text, x=sets: rule_sweep.read_grid(t, "bad", "bad.txt", x))
    # the sweep files that come with the project: each reads, and every combination is a strategy the lab accepts
    shipped = {p.stem: len(rule_sweep.strategies(rule_sweep.read_grid(p.read_text(encoding="utf-8-sig"), p.stem, p.name)))
               for p in sorted((ROOT / "rules" / "sweeps").glob("*.txt"))}
    expect("the sweep files in rules/sweeps", shipped, {"band_revert": 24, "ema_cross": 45, "macd_rsi": 48, "pjwins": 36})
    refused("refused: where that leaves nothing", "ไม่มีชุดค่าเหลือ",
            lambda: rule_sweep.strategies(rule_sweep.read_grid(FILE.replace("fast < slow", "fast > 100"), "none", "none.txt")))
    refused("refused: a combination the lab cannot read, named", "ชุด slow=21 fast=0",
            lambda: rule_sweep.strategies(rule_sweep.read_grid(FILE, "zero", "zero.txt", ["fast=0,5"])))


# 2. A market made by hand -------------------------------------------------------------
# 30 closes; every bar opens at the close before it. With 2 warm-up bars 28 are tested, so the first part
# is bars 2..20 and the second starts on bar 21 (2 + int(0.7 * 28)).
CLOSES = [100, 100, 100, 100, 101, 102, 103, 100, 100, 100, 100, 100, 101, 100.8, 100.6, 100, 100, 100, 100, 101,
          102, 103, 104, 100, 101, 100, 99, 100, 100, 100]
TOY = """name: toy
long: close crosses_above {lvl}
opposite: off
stop loss: 50
sweep lvl: 101.5, 100.5
sweep max bars: 2, 3
"""


def toy_lab() -> rule_lab.Lab:
    rows, before = [], CLOSES[0]
    for c in CLOSES:
        rows.append((before, max(before, c) + 0.1, min(before, c) - 0.1, c))
        before = c
    bars = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=pd.date_range("2026-01-05 00:00", periods=len(rows), freq="15min"))
    return rule_lab.Lab(bars, 15, lab_args(warmup=2, cost=0.0, symbol="TOY"))


def check_by_hand() -> None:
    lab, grid = toy_lab(), rule_sweep.read_grid(TOY, "toy", "toy.txt")
    out = rule_sweep.run(lab, grid, top=2, min_first=1, min_last=1, keep_trades=True)
    a, b, c, d = out.rows
    expect("the four combinations", [r.label for r in out.rows], ["lvl=100.5 max_bars=2", "lvl=100.5 max_bars=3", "lvl=101.5 max_bars=2", "lvl=101.5 max_bars=3"])
    expect("the second part starts on bar 21", (out.warmup, out.window["cut"][:16]), (2, "2026-01-05T05:15"))
    # close crosses above 100.5 on bars 4, 12, 19 and 24: bought at the next open (101 each time) and, with
    # "max bars: 2", sold at the open two bars later: 103, 100.6, 103 and 99
    pct = lambda gain, price: gain / price * 100                    # noqa: E731
    expect("A: entries", [(t.entry_time[11:16], t.entry, t.exit_time[11:16], t.exit_price) for t in a.trades],
           [("01:15", 101.0, "01:45", 103.0), ("03:15", 101.0, "03:45", 100.6), ("05:00", 101.0, "05:30", 103.0), ("06:15", 101.0, "06:45", 99.0)])
    # the third is opened on bar 20, the last bar of the first part, and closed on bar 22: it belongs to the first part
    expect("A: three trades in the first part, one in the second", (a.first["trades"], a.last["trades"], a.all["trades"]), (3, 1, 4))
    expect("A: sums", [a.first["total_pct"], a.last["total_pct"], a.first["win_rate_pct"]], [pct(3.6, 101), pct(-2, 101), 200 / 3])
    # with "max bars: 3" the sale is one bar later: 100, 100, 104 and 100
    expect("B: sums", [b.first["total_pct"], b.last["total_pct"], float(b.first["trades"]), float(b.last["trades"])], [pct(1, 101), pct(-1, 101), 3.0, 1.0])
    # above 101.5 the close crosses on bars 5 and 20. The second is bought on bar 21, the first bar of the second part
    expect("C: one trade in each part", [(t.entry_time[11:16], t.entry, t.exit_price) for t in c.trades], [("01:30", 102.0, 100.0), ("05:15", 102.0, 104.0)])
    expect("C: sums", [c.first["total_pct"], c.last["total_pct"], float(c.first["trades"]), float(c.last["trades"])], [pct(-2, 102), pct(2, 102), 1.0, 1.0])
    expect("D: sums", [d.first["total_pct"], d.last["total_pct"]], [pct(-2, 102), pct(-2, 102)])
    expect("ranked by the first part, a tie in the order of the file", [r.label for r in out.ranked], [a.label, b.label, c.label, d.label])
    expect("ranks", [r.rank for r in out.rows], [1, 2, 3, 4])
    expect("neighbours: one step along each line", [r.near_n for r in out.rows], [2, 2, 2, 2])
    expect("neighbours: their average first part", [r.near_sum for r in out.rows],
           [(pct(-2, 102) + pct(1, 101)) / 2, (pct(-2, 102) + pct(3.6, 101)) / 2, (pct(3.6, 101) + pct(-2, 102)) / 2, (pct(1, 101) + pct(-2, 102)) / 2])
    expect("flags: only C is positive after the split, on one trade", [r.flag for r in out.rows], ["failed", "failed", "held", "failed"])
    s = out.summary
    expect("summary: counts", (s["ranked"], s["positive_first"], s["positive_last"], s["picks"], s["picks_positive_last"], s["best"], s["best_last_trades"], s["best_near_n"]),
           (4, 2, 1, 2, 0, "lvl=100.5 max_bars=2", 1, 2))
    lasts = [pct(-2, 101), pct(-1, 101), pct(2, 102), pct(-2, 102)]
    expect("summary: the second part of all four and of the two picks", [s["mean_last"], s["median_last"], s["picks_mean_last"], s["best_first"], s["best_last"]],
           [sum(lasts) / 4, (pct(-2, 102) + pct(-1, 101)) / 2, (pct(-2, 101) + pct(-1, 101)) / 2, pct(3.6, 101), pct(-2, 101)])
    # ranks of the first part 4, 3, 1.5, 1.5 against 1, 3, 4, 2: -3 / sqrt(4.5 * 5)
    expect("summary: rank correlation", s["rank_correlation"], -3 / math.sqrt(22.5))
    expect("summary: the best stands alone among its neighbours, and fails", (s["best_stands_alone"], s["verdict"]), (True, "failed"))
    expect("buy and hold over each part", [out.hold["first"], out.hold["last"]], [3.0, (100 / 103 - 1) * 100])
    strict = rule_sweep.run(lab, grid, top=2, min_first=2, min_last=2)
    expect("a combination with too few trades in the first part is not ranked", ([r.rank for r in strict.rows], [r.flag for r in strict.rows], strict.summary["verdict"]),
           ([1, 2, None, None], ["few"] * 4, "few_last"))
    text = "\n".join(rule_sweep.table(out) + rule_sweep.reading(out))
    for part in ("lvl=100.5 max_bars=2", "ไม่รอด", "overfit", "ยอดที่โดดขึ้นมา", "บวกในช่วงแรก 2 ชุด บวกในช่วงหลัง 1 ชุด", "สหสัมพันธ์อันดับ -0.63"):
        expect(f"the report says: {part}", part in text, True)
    expect("the report: no market line when the second part fell", "ราคาขึ้นเอง" in text, False)
    expect("the report: the two parts did not turn around here", (s["parts_disagree"], "คนละทางแทบทุกชุด" in text), (False, False))


# 3. Made-up numbers -------------------------------------------------------------------
def row(first: float, last: float, last_trades: int = 40, avg: float | None = None, se: float | None = None, near: float | None = None,
        first_trades: int = 100) -> rule_sweep.Row:
    part = lambda total, n, a=None, s=None: ({"trades": n, "total_pct": total, "avg_pct": total / n if a is None else a,         # noqa: E731
                                              **({"avg_pct_se": s} if s is not None else {})} if n else {"trades": 0})
    r = rule_sweep.Row((0,), f"first={first:g}", {}, part(first, first_trades), part(last, last_trades, avg, se), {})
    r.near_n, r.near_sum = (2, near) if near is not None else (0, None)
    return r


def check_numbers() -> None:
    rc = rule_sweep.rank_correlation
    expect("average ranks with a tie", rule_sweep.average_ranks([10, 20, 10, 30]), [1.5, 3.0, 1.5, 4.0])
    # no ties: 1 - 6 * (sum of squared rank differences) / (n * (n^2 - 1)) = 1 - 6 * 4 / 120
    expect("rank correlation: two swaps among five", rc([1, 2, 3, 4, 5], [2, 1, 4, 3, 5]), 0.8)
    expect("rank correlation: the same order, whatever the sizes", rc([1, 2, 3, 40], [5, 6, 700, 8000]), 1.0)
    expect("rank correlation: the opposite order", rc([1, 2, 3, 4], [9, 7, 5, 3]), -1.0)
    expect("rank correlation: nothing to rank", (rc([1, 2], [2, 1]), rc([1, 1, 1], [1, 2, 3]), rc([1, 2, 3], [4, 4, 4])), (None, None, None))

    expect("flag: too few trades to say", rule_sweep.flag(row(10, 5, last_trades=9)), "few")
    expect("flag: exactly enough trades, negative", rule_sweep.flag(row(10, -0.1, last_trades=10)), "failed")
    expect("flag: zero is not held", rule_sweep.flag(row(10, 0.0)), "failed")
    expect("flag: positive, the band crosses zero", rule_sweep.flag(row(10, 4, avg=0.1, se=0.05)), "held")
    expect("flag: positive, the band clear of zero", rule_sweep.flag(row(10, 4, avg=0.1, se=0.049)), "clear")
    expect("flag: positive on trades without a spread", rule_sweep.flag(row(10, 4, avg=0.1)), "held")

    verdict = lambda rows, top=2: rule_sweep.judge(rows, top)["verdict"]          # noqa: E731
    expect("verdict: nothing ranked", rule_sweep.judge([], 2), {"ranked": 0, "verdict": "none_ranked"})
    expect("verdict: even the best lost in the first part", verdict([row(-1, 5), row(-2, 5)]), "no_profit_first")
    expect("verdict: too few trades after the split", verdict([row(10, 5, last_trades=9), row(8, 5)]), "few_last")
    expect("verdict: the best lost after the split", verdict([row(10, -3), row(8, 5), row(6, 5)]), "failed")
    # the two picks made 1 each afterwards, all four made 3 on average: picking did not help
    expect("verdict: the picks did no better than the rest", verdict([row(10, 1, avg=0.1, se=0.01), row(8, 1), row(6, 5), row(4, 5)]), "picking_no_help")
    expect("verdict: the picks did better, the band crosses zero", verdict([row(10, 6, avg=0.3, se=0.2), row(8, 4), row(6, 1), row(4, 1)]), "held_unclear")
    expect("verdict: the picks did better, the band clear", verdict([row(10, 6, avg=0.3, se=0.1), row(8, 4), row(6, 1), row(4, 1)]), "held")
    expect("verdict: picks exactly as good as the rest did not help either", verdict([row(10, 2, avg=0.1, se=0.01), row(8, 4), row(6, 3), row(4, 3)]), "picking_no_help")
    # the two picks made 4.5 on average afterwards; all five made 6.84 on average (their middle one made 4.2).
    # The comparison is with the average of all, so this is no help either
    expect("verdict: the picks against the average of all, not the middle one",
           verdict([row(10, 5, avg=0.1, se=0.01), row(8, 4), row(6, 1), row(5, 4.2), row(4, 20)]), "picking_no_help")
    expect("verdict: when every setting is a pick there is no rest to compare with", verdict([row(10, 1, avg=0.1, se=0.01), row(8, 5)]), "held")
    alone = rule_sweep.judge([row(10, 6, near=4.9), row(8, 4)], 2)
    among = rule_sweep.judge([row(10, 6, near=5.0), row(8, 4)], 2)
    expect("the best alone among its neighbours: under half of it", (alone["best_stands_alone"], among["best_stands_alone"]), (True, False))
    zeros = rule_sweep.judge([row(10, 6), row(0.0, 0.0), row(-1, 0.0)], 2)
    expect("a part that adds up to nothing is not counted as positive", (zeros["positive_first"], zeros["positive_last"], zeros["picks_positive_last"]), (1, 1, 1))
    # three of four settings positive in one part and one of four in the other: the two parts tell opposite stories
    turned = lambda firsts, lasts: rule_sweep.judge(sorted((row(f, l) for f, l in zip(firsts, lasts)), key=lambda r: -r.first["total_pct"]), 2)["parts_disagree"]      # noqa: E731
    expect("the parts disagree: lost before, won after", turned([-1, -2, -3, 4], [5, 6, 7, -8]), True)
    expect("the parts disagree: won before, lost after", turned([1, 2, 3, -4], [-5, -6, -7, 8]), True)
    expect("... not when half the settings were positive in one of them", turned([-1, -2, 3, 4], [5, 6, 7, -8]), False)
    expect("... and not when both parts agree", turned([1, 2, 3, -4], [5, 6, 7, -8]), False)
    # the sentences of the report for made-up outcomes
    def said(firsts: list[float], lasts: list[float], market: float) -> str:
        rows = sorted((row(f, l) for f, l in zip(firsts, lasts)), key=lambda r: -r.first["total_pct"])
        out = rule_sweep.Outcome(None, rows, rows, 0, {}, {"first": 1.0, "last": market, "first_log": 1.0, "last_log": market},
                                 rule_sweep.judge(rows, 2), 2, 30, 10)
        return "\n".join(rule_sweep.reading(out))

    text = said([-1, -2, -3, 4], [5, 6, 7, 8], 12.5)
    expect("the report says when the two parts point opposite ways", ("คนละทางแทบทุกชุด" in text, "ราคาขึ้นเอง +12.5%" in text), (True, True))
    text = said([1, 2, 3, -4], [5, 6, 7, -8], -3.0)
    expect("... and says neither when they agree and the market fell", ("คนละทางแทบทุกชุด" in text, "ราคาขึ้นเอง" in text, "บวกในช่วงแรก 3 ชุด บวกในช่วงหลัง 3 ชุด" in text), (False, False, True))
    expect("the report: nothing to rank", "\n".join(rule_sweep.reading(rule_sweep.Outcome(None, [], [], 0, {}, {}, rule_sweep.judge([], 2), 2, 30, 10))),
           "อ่านผล: ไม่มีชุดค่าไหนมีเทรดในช่วงแรกถึง 30 เทรด จึงไม่มีอะไรให้จัดอันดับ")
    summary = rule_sweep.judge([row(10, 6), row(8, -4), row(-6, 1), row(-7, 2)], 2)
    expect("counts and averages", (summary["positive_first"], summary["positive_last"], summary["picks_positive_last"], summary["mean_last"],
                                   summary["median_last"], summary["picks_mean_last"]), (2, 3, 1, 1.25, 1.5, 1.0))


# 4. Against the lab, on gold bars -----------------------------------------------------
REAL = """name: real
long: ema({fast}) crosses_above ema({slow}) and rsi(14) > {up}
short: ema({fast}) crosses_below ema({slow}) and rsi(14) < {down}
opposite: on
stop loss: 1
sweep fast: 9, 21
sweep slow: 21, 100
sweep up, down: 50/50, 55/45
sweep take profit: 0, 0.6
where: fast < slow
"""


def gold_bars(n: int = 16000) -> tuple[pd.DataFrame, str]:
    path = ROOT / "output" / "bars_vol_XAUUSD_M15.csv"
    if path.exists():
        return pd.read_csv(path, index_col=0, parse_dates=True).tail(n), "saved gold M15 bars"
    rnd, price, rows = random.Random(11), 2000.0, []
    for _ in range(n):
        o = price
        price += rnd.gauss(0, 1.5)
        rows.append((o, max(o, price) + abs(rnd.gauss(0, 0.5)), min(o, price) - abs(rnd.gauss(0, 0.5)), price))
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=pd.date_range("2026-01-05", periods=n, freq="15min")), "made-up bars"


def plain_part(trades: list) -> dict:
    """The numbers of one part from its trades, with nothing of the lab's."""
    n = len(trades)
    if not n:
        return {"trades": 0}
    pcts = [t.pct_return for t in trades]
    out = {"trades": n, "total_pct": math.fsum(pcts), "avg_pct": math.fsum(pcts) / n,
           "win_rate_pct": 100.0 * sum(1 for t in trades if t.r_multiple > 0) / n}
    if n > 1:
        out["avg_pct_se"] = statistics.stdev(pcts) / math.sqrt(n)
    return out


def check_against_lab() -> str:
    bars, source = gold_bars()
    grid = rule_sweep.read_grid(REAL, "real", "real.txt")
    lab = rule_lab.Lab(bars, 15, lab_args())
    out = rule_sweep.run(lab, grid, top=5, min_first=20, keep_trades=True)
    expect("twelve combinations", len(out.rows), 12)
    n = len(bars)
    cut_time = bars.index[out.warmup + int(0.7 * (n - out.warmup))]
    trades_seen = 0
    with tempfile.TemporaryDirectory() as tmp:
        for r in out.rows:
            path = Path(tmp) / "one.txt"
            path.write_text(grid.text(r.combo), encoding="utf-8")
            fresh = rule_lab.Lab(bars.copy(), 15, lab_args(warmup=out.warmup))              # its own indicator cache
            res = fresh.run(rule_lab.read_strategy(path))
            expect(f"{r.label}: the lab's own trades", [asdict(t) for t in r.trades] == [asdict(t) for t in res.trades] and len(res.trades) > 0, True)
            split = res.report["split"]
            expect(f"{r.label}: the lab's own 70 / 30 table", [float(r.first["trades"]), r.first["total_pct"], float(r.last["trades"]), r.last["total_pct"]],
                   [float(split["first"]["trades"]), float(split["first"]["total_pct"]), float(split["last"]["trades"]), float(split["last"]["total_pct"])])
            first = [t for t in r.trades if pd.Timestamp(t.entry_time) < cut_time]
            last = [t for t in r.trades if pd.Timestamp(t.entry_time) >= cut_time]
            for name, mine, theirs in (("first", plain_part(first), r.first), ("last", plain_part(last), r.last)):
                expect(f"{r.label}: {name} part worked out again", [float(theirs.get(k, -1)) for k in mine], [float(v) for v in mine.values()])
            expect(f"{r.label}: the parts add up", (len(first) + len(last), r.first["trades"] + r.last["trades"]), (len(r.trades), r.all["trades"]))
            trades_seen += len(r.trades)
    # neighbours and ranking, from the values alone
    position = lambda r: tuple(axis.steps.index(tuple(r.values[k] for k in axis.names)) for axis in grid.axes)            # noqa: E731
    total = lambda m: m["total_pct"] if m["trades"] else 0.0                                                             # noqa: E731
    for r in out.rows:
        near = [total(o.first) for o in out.rows
                if sum(x != y for x, y in zip(position(r), position(o))) == 1 and sum(abs(x - y) for x, y in zip(position(r), position(o))) == 1]
        expect(f"{r.label}: neighbours", (r.near_n, round(r.near_sum, 9) if near else None), (len(near), round(statistics.fmean(near), 9) if near else None))
    order = sorted((r for r in out.rows if r.first["trades"] >= 20), key=lambda r: -total(r.first))
    expect("ranked by the first part", [r.label for r in out.ranked], [r.label for r in order])
    expect("ranks run from one", [r.rank for r in out.ranked], list(range(1, len(order) + 1)))
    firsts, lasts = [total(r.first) for r in out.ranked], [total(r.last) for r in out.ranked]
    expect("summary on real numbers", (out.summary["positive_first"], out.summary["positive_last"], round(out.summary["mean_last"], 9)),
           (sum(x > 0 for x in firsts), sum(x > 0 for x in lasts), round(statistics.fmean(lasts), 9)))
    # ema(100) needs 500 bars before it counts, ema(21) only the usual 300: every combination waits for the longest
    needs = {lab.warmup(s, rules) for _, s, rules in rule_sweep.strategies(grid)}
    expect("one warm-up for every combination, the longest any of them needs", (out.warmup, sorted(needs)), (500, [300, 500]))
    close, cut = bars["close"].to_numpy(), out.warmup + int(0.7 * (n - out.warmup))
    expect("buy and hold: from the first tested bar to the split, and from the split to the end", [out.hold["first"], out.hold["last"]],
           [float(close[cut] / close[out.warmup] - 1) * 100, float(close[-1] / close[cut] - 1) * 100])
    again = rule_sweep.run(lab, grid, top=5, min_first=20)
    expect("a second run on the same lab gives the same rows", [(r.label, r.first, r.last, r.rank) for r in again.rows], [(r.label, r.first, r.last, r.rank) for r in out.rows])
    return f"{source}, {trades_seen} trades in 12 combinations"


# 5. The command -------------------------------------------------------------------------
def command(argv: list[str]) -> tuple[int, str]:
    seen = io.StringIO()
    with contextlib.redirect_stdout(seen):
        code = rule_sweep.main(argv)
    return code, seen.getvalue()


def check_command() -> None:
    bars, _ = gold_bars(9000)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        bars.to_csv(tmp / "bars.csv", index_label="time")
        (tmp / "real.txt").write_text(REAL, encoding="utf-8")
        base = [str(tmp / "real.txt"), "--bars-csv", str(tmp / "bars.csv"), "--tz", "UTC", "--output-dir", str(tmp / "out")]
        code, text = command(base + ["--min-first", "10", "--top", "3"])
        expect("the command ends well", code, 0)
        made = sorted(p.name for p in (tmp / "out").iterdir())
        expect("three files: every combination, the summary, the first pick as a rule file", [re.sub(r"\d{4}-\d{2}-\d{2}", "DATE", m) for m in made],
               ["rule_sweep_real_M15_DATE.csv", "rule_sweep_real_M15_DATE.json", "rule_sweep_real_M15_DATE_top1.txt"])
        path = next((tmp / "out").glob("rule_sweep_real_M15_*.json"))

        def no_constants(name):
            raise ValueError(name)

        doc = json.loads(path.read_text(encoding="utf-8"), parse_constant=no_constants)          # NaN or Infinity would raise
        expect("JSON: the sweep as asked", (doc["sweep"]["combinations"], doc["sweep"]["left_out_by_where"], doc["sweep"]["where"], doc["top"], doc["min_first"]),
               (12, 4, ["fast < slow"], 3, 10))
        ranked = [r for r in doc["rows"] if r["rank"] is not None]
        expect("JSON: ranked rows first, best first", ([r["rank"] for r in ranked] == list(range(1, len(ranked) + 1)),
                                                      all(a["first"]["total_pct"] >= b["first"]["total_pct"] for a, b in zip(ranked, ranked[1:])),
                                                      all(r["first"]["trades"] >= 10 for r in ranked), all(r["rank"] is None for r in doc["rows"][len(ranked):])), (True,) * 4)
        with path.with_suffix(".csv").open(encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        expect("CSV: one row per combination, the same numbers", (len(rows), [float(r["first_sum_pct"]) for r in rows[:len(ranked)]]),
               (12, [r["first"]["total_pct"] for r in ranked]))
        expect("CSV: the settings as columns", [rows[0][k] for k in ("fast", "slow", "up", "down", "take_profit")], [ranked[0]["settings"][k] for k in ("fast", "slow", "up", "down", "take_profit")])
        expect("the report names the first pick and how many were shown", (ranked[0]["label"] in text, text.count(" | ") >= 3, "3 อันดับแรกจาก" in text), (True, True, True))
        # the first pick as a rule file: the lab, told the same warm-up, gives its numbers back
        top1 = path.with_name(path.stem + "_top1.txt")
        with contextlib.redirect_stdout(io.StringIO()):
            code = rule_lab.main([str(top1), "--bars-csv", str(tmp / "bars.csv"), "--tz", "UTC", "--warmup", str(doc["warmup"]), "--output-dir", str(tmp / "lab")])
        back = json.loads(next((tmp / "lab").glob("rule_lab_*.json")).read_text(encoding="utf-8"))
        expect("the first pick's rule file in the lab", (code, back["split"]["first"]["trades"], round(back["split"]["first"]["total_pct"], 9), back["split"]["last"]["trades"]),
               (0, ranked[0]["first"]["trades"], round(ranked[0]["first"]["total_pct"], 9), ranked[0]["last"]["trades"]))

        code, text = command(base + ["--max-combos", "11"])
        expect("more combinations than allowed", (code, "16 ชุดค่า เกิน 11" in text), (2, True))
        code, text = command(base + ["--set", "fast=0,9"])
        expect("a combination the lab cannot read", (code, "ชุด fast=0" in text), (2, True))
        code, text = command([str(tmp / "missing.txt")])
        expect("a file that is not there", (code, "ไม่พบไฟล์กฎ" in text), (2, True))
        code, text = command(base + ["--side", "long", "--min-first", "10"])
        long_doc = json.loads(next((tmp / "out").glob("rule_sweep_real_M15_long_*.json")).read_text(encoding="utf-8"))
        both = {r["label"]: r["all"]["trades"] for r in doc["rows"]}
        expect("--side long: its own file, fewer trades in every combination", (code, long_doc["side"], all(r["all"]["trades"] < both[r["label"]] for r in long_doc["rows"])), (0, "long", True))


def main() -> int:
    counts, note = [], ""
    for part in (check_reading, check_by_hand, check_numbers, check_against_lab, check_command):
        before = checked
        note = part() or note
        counts.append(f"{part.__name__[6:]} {checked - before}")
    print(f"rule sweep: {', '.join(counts)} ({note})")
    if problems:
        print(f"\n{len(problems)} PROBLEM(S)")
        for p in problems:
            print(" -", p)
        return 1
    print(f"\nOK: {checked} checks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
