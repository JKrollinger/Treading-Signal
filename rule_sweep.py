#!/usr/bin/env python
"""Parameter sweep for the rule lab: one rule, several settings, picked on the first 70% of the
bars and then looked at on the 30% that comes after.

    python rule_sweep.py rules/sweeps/ema_cross.txt                          # XAUUSD M15 from MT5
    python rule_sweep.py rules/sweeps/ema_cross.txt --timeframe H1 --bars-csv output/bars_vol_XAUUSD_H1.csv
    python rule_sweep.py rules/ema9_21_rsi.txt --set "stop loss=1,2,3" --set "take profit=0,2,4"

A sweep file is a rule file (rule_lab.py) with {names} where a number is to be tried, and one
"sweep" line per name:

    long: ema({fast}) crosses_above ema({slow}) and rsi(14) > {up}
    short: ema({fast}) crosses_below ema({slow}) and rsi(14) < {down}
    stop loss: {sl}
    sweep fast: 5, 9, 13                 every value with every value of the other lines
    sweep slow: 21, 34, 55
    sweep up, down: 50/50, 55/45         names that move together, one pair per step
    sweep sl: 1, 2, 3
    where: fast < slow                   combinations that make no sense are left out

A name that is not in the text is taken as a setting of the file ("sweep take profit: 0, 2, 4"),
and --set adds or replaces a sweep line from the command line, so any rule file can be swept as it is.

Vembit's optimizer tries up to nine settings on the first 70% of a backtest and shows the best five
on the last 30%. This does the same on our own bars with the lab's engine (the one that returns
Vembit's own trade lists), and adds what a sweep needs before its result can be read:

* every setting is replayed once over all the bars and its trades are divided by the time they
  were opened, so both parts come from one run with the same warm-up;
* the ranking uses the first part only, by SUM %: the sum of every trade's result in percent of
  the price, after costs. Stops differ between settings, so R would not compare;
* the second part is shown for every setting, not only for the picks: how many of all settings
  were positive there, their average, and whether a better rank in the first part went with a
  better result in the second (rank correlation). Picks that do no better than the average
  setting mean that picking did not help;
* next to each pick stands the average first-part result of the settings one step away from it.
  A result that stands alone among poor neighbours is a peak in the noise, not a setting;
* a setting with too few trades in the first part is not ranked.

The more settings are tried, the better the best of them looks by luck alone, and every further
sweep that is judged on the same last 30% wears that part out as a test. Nothing here is a forecast.

Results: output/rule_sweep_<name>_<timeframe>_<date>.json, every setting as a row in the .csv next
to it, and the first pick as a rule file (_top1.txt) that rule_lab.py reads for the full report.
"""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import logging
import math
import operator
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

import rule_lab
import rule_lang
from premarket_scanner import config

MAX_COMBOS = 500                  # more needs --max-combos: the best of very many is mostly luck
TOP = 10                          # picks shown
MIN_FIRST = 30                    # trades a setting needs in the first part to be ranked
MIN_LAST = 10                     # trades in the second part below which a pick is not judged
PEAK = 0.5                        # a pick whose neighbours average under this share of it stands alone
MOSTLY = 0.75                     # this share of the settings positive in one part and negative in the other: the market, not the setting
PLACEHOLDER = re.compile(r"\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}")
VALUE = re.compile(r"^[A-Za-z0-9_.+-]+$")
CLAUSE = re.compile(r"^\s*([A-Za-z0-9_.+-]+)\s*(<=|>=|!=|==|<|>|=)\s*([A-Za-z0-9_.+-]+)\s*$")
OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge, "!=": operator.ne,
       "==": operator.eq, "=": operator.eq}
FLAG_TH = {"few": "เทรดน้อย", "failed": "ไม่รอด", "held": "รอด", "clear": "รอด*"}
VERDICT_TH = {
    "none_ranked": "ไม่มีชุดค่าไหนมีเทรดในช่วงแรกถึง {min_first} เทรด จึงไม่มีอะไรให้จัดอันดับ",
    "no_profit_first": "แม้ชุดที่ดีที่สุดก็ไม่ได้กำไรในช่วงที่ใช้เลือก จึงไม่มีชุดไหนให้เลือกไปทดสอบ",
    "few_last": "ชุดที่ดีที่สุดมีเทรดในช่วงหลังแค่ {best_last_trades} เทรด น้อยเกินกว่าจะบอกได้ว่ารอดหรือไม่",
    "failed": "ชุดที่ดีที่สุดของช่วงแรกขาดทุนในช่วงหลัง: ผลของช่วงแรกมาจากการปรับค่าให้เข้ากับอดีต (overfit)",
    "picking_no_help": ("ชุดที่ดีที่สุดยังบวกในช่วงหลัง แต่ชุดที่เลือกจากช่วงแรกไม่ได้ทำได้ดีกว่าชุดทั่วไป: "
                        "การเลือกค่าไม่ได้ช่วย ผลบวกมาจากตลาดหรือจากตัวกฎ ไม่ใช่จากค่าที่เลือก"),
    "held_unclear": "ชุดที่ดีที่สุดยังบวกในช่วงหลัง แต่ช่วงคลาดเคลื่อนของค่าเฉลี่ยต่อเทรดคร่อมศูนย์ จึงยังแยกจากศูนย์ไม่ได้",
    "held": ("ชุดที่ดีที่สุดยังบวกในช่วงหลังและช่วงคลาดเคลื่อนไม่คร่อมศูนย์ "
             "นี่คือการผ่านหนึ่งครั้งบนตลาดเดียว ยังไม่ใช่หลักฐานว่าจะทำได้ต่อไป"),
}


# The sweep file ----------------------------------------------------------------------
def canon(name: str) -> str:
    """A name as it is compared: "Stop loss %" and "stop_loss" are the same name."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def number(text: str) -> float | None:
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


@dataclass
class Axis:
    """One sweep line: the names that move together, and their values step by step."""
    names: tuple[str, ...]
    steps: list[tuple[str, ...]]

    @property
    def numeric(self) -> bool:
        return all(number(v) is not None for step in self.steps for v in step)


def read_axis(names_text: str, values_text: str, at: str = "") -> Axis:
    names = tuple(canon(x) for x in names_text.split(","))
    if not all(re.match(r"[a-z_]", n) for n in names):
        raise rule_lang.RuleError(f"{at}หลังคำว่า sweep ต้องมีชื่อ เช่น \"sweep fast: 5, 9, 13\"")
    if len(set(names)) != len(names):
        raise rule_lang.RuleError(f"{at}ชื่อซ้ำกันในบรรทัดเดียว ({', '.join(names)})")
    steps, seen = [], set()
    for item in values_text.split(","):
        parts = tuple(p.strip() for p in item.split("/"))
        if not item.strip():
            raise rule_lang.RuleError(f"{at}ไม่มีค่าให้ลอง (เขียนค่าคั่นด้วยจุลภาค เช่น 5, 9, 13)")
        if len(parts) != len(names):
            raise rule_lang.RuleError(f"{at}\"{item.strip()}\" ต้องมี {len(names)} ค่าตามจำนวนชื่อ ({', '.join(names)})"
                                      " ชื่อที่ไปด้วยกันเขียนค่าคั่นด้วย / เช่น 30/70")
        for p in parts:
            if not VALUE.match(p):
                raise rule_lang.RuleError(f"{at}ค่า \"{p}\" อ่านไม่ได้ (ใช้ได้แค่ตัวเลขหรือคำเดียว)")
        key = tuple(number(p) if number(p) is not None else p for p in parts)
        if key in seen:
            raise rule_lang.RuleError(f"{at}ค่า {item.strip()} ซ้ำ")
        seen.add(key)
        steps.append(parts)
    axis = Axis(names, steps)
    if len(names) == 1 and axis.numeric:                    # nearby values next to each other
        axis.steps.sort(key=lambda step: float(step[0]))
    return axis


def read_where(text: str, at: str = "") -> list[tuple[str, str, str]]:
    out = []
    for part in re.split(r"\s+and\s+", text.strip(), flags=re.I):
        m = CLAUSE.match(part)
        if not m:
            raise rule_lang.RuleError(f"{at}เงื่อนไข \"{part.strip()}\" อ่านไม่ได้ เขียนได้แบบ \"fast < slow\" และต่อกันด้วย and")
        left, op, right = m.groups()
        out.append((left if number(left) is not None else canon(left), op, right if number(right) is not None else canon(right)))
    return out


@dataclass
class Grid:
    """A rule file with its sweep lines taken out, and the combinations they ask for."""
    name: str
    source: str
    lines: list[str]
    axes: list[Axis]
    where: list[tuple[str, str, str]] = field(default_factory=list)

    @property
    def inline(self) -> set[str]:
        """The names written as {name} in the rules (the others are settings of the file)."""
        return {canon(m) for line in self.lines for m in PLACEHOLDER.findall(line.split("#", 1)[0])}

    def size(self) -> int:
        return math.prod(len(a.steps) for a in self.axes)

    def values(self, combo: tuple[int, ...]) -> dict[str, str]:
        return {n: v for axis, i in zip(self.axes, combo) for n, v in zip(axis.names, axis.steps[i])}

    def label(self, combo: tuple[int, ...]) -> str:
        return " ".join(f"{n}={v}" for n, v in self.values(combo).items())

    def allowed(self, combo: tuple[int, ...]) -> bool:
        vals = self.values(combo)
        side = lambda x: number(x) if number(x) is not None else float(vals[x])      # noqa: E731
        return all(OPS[op](side(left), side(right)) for left, op, right in self.where)

    def combos(self) -> list[tuple[int, ...]]:
        return [c for c in itertools.product(*(range(len(a.steps)) for a in self.axes)) if self.allowed(c)]

    def text(self, combo: tuple[int, ...]) -> str:
        """The rule file of one combination: every {name} filled in, settings added as lines of their own."""
        vals, inline, out = self.values(combo), self.inline, []
        for raw in self.lines:
            code, sep, note = raw.partition("#")
            out.append(PLACEHOLDER.sub(lambda m: vals[canon(m.group(1))], code) + sep + note)
        out += [f"{n}: {v}" for n, v in vals.items() if n not in inline]
        return "\n".join(out) + "\n"


def read_grid(text: str, name: str, source: str | None = None, sets: list[str] | tuple[str, ...] = ()) -> Grid:
    source = source or name
    lines, axes, where = [], [], []
    for no, raw in enumerate(text.splitlines(), 1):
        label, colon, rest = raw.split("#", 1)[0].partition(":")
        word, at = label.strip().lower(), f"{source} บรรทัด {no}: "
        if colon and re.fullmatch(r"(sweep\s+)?where", word):
            where += read_where(rest, at)
            lines.append("")
        elif colon and re.match(r"sweep\b", word):
            axes.append(read_axis(label.strip()[5:], rest, at))
            lines.append("")
        else:
            lines.append(raw)
    for item in sets:
        names_text, eq, values_text = item.partition("=")
        if not eq:
            raise rule_lang.RuleError(f"--set \"{item}\": ต้องเขียนเป็น ชื่อ=ค่า,ค่า เช่น --set \"stop loss=1,2,3\"")
        new = read_axis(names_text, values_text, f"--set \"{item}\": ")
        clash = [a for a in axes if set(a.names) & set(new.names)]
        if any(a.names != new.names for a in clash):
            raise rule_lang.RuleError(f"--set \"{item}\": {', '.join(new.names)} อยู่ในบรรทัด sweep ที่มีชื่ออื่นไปด้วยกัน ต้องให้ชื่อครบชุดเดิม")
        axes = [new if a.names == new.names else a for a in axes] if clash else axes + [new]

    grid = Grid(name, source, lines, axes, where)
    if not axes:
        raise rule_lang.RuleError(f"{source}: ไม่มีอะไรให้สวีป ใส่บรรทัด \"sweep ชื่อ: ค่า, ค่า\" ในไฟล์ หรือใช้ --set \"ชื่อ=ค่า,ค่า\"")
    names = [n for a in axes for n in a.names]
    twice = [n for n, k in Counter(names).items() if k > 1]
    if twice:
        raise rule_lang.RuleError(f"{source}: sweep {', '.join(twice)} มีมากกว่าหนึ่งบรรทัด")
    inline = grid.inline
    missing = sorted(inline - set(names))
    if missing:
        raise rule_lang.RuleError(f"{source}: " + ", ".join("{" + n + "}" for n in missing) + " อยู่ในกฎแต่ไม่มีบรรทัด sweep บอกค่าที่จะลอง")
    for n in names:
        key = rule_lab.setting_key(n)
        if n not in inline and (key is None or key in ("name", "note") or key in rule_lab.RULE_KEYS):
            raise rule_lang.RuleError(f"{source}: sweep {n} ไม่ได้ถูกใช้ ไม่มี {{{n}}} ในกฎ และไม่ใช่ชื่อค่าตั้งของไฟล์กฎ"
                                      " (เช่น stop loss, take profit, max bars)")
    by_name = {n: a for a in axes for n in a.names}
    for clause in where:
        for side in (clause[0], clause[2]):
            if number(side) is not None:
                continue
            if side not in by_name:
                raise rule_lang.RuleError(f"{source}: where ใช้ชื่อ {side} ซึ่งไม่มีบรรทัด sweep")
            if not by_name[side].numeric:
                raise rule_lang.RuleError(f"{source}: where เทียบได้เฉพาะค่าที่เป็นตัวเลข แต่ {side} มีค่าที่ไม่ใช่ตัวเลข")
    return grid


# One run per combination --------------------------------------------------------------
@dataclass
class Row:
    combo: tuple[int, ...]
    label: str
    values: dict[str, str]
    first: dict                       # the trades opened in the first 70% of the tested bars
    last: dict                        # ... and in the 30% after it
    all: dict
    near_n: int = 0                   # settings one step away
    near_sum: float | None = None     # their average SUM % in the first part
    rank: int | None = None           # by the first part; None = too few trades there to rank
    flag: str = ""
    trades: list | None = None


@dataclass
class Outcome:
    grid: Grid
    rows: list[Row]                   # every combination, in the order of the sweep lines
    ranked: list[Row]                 # those with enough trades in the first part, best first
    warmup: int
    window: dict
    hold: dict                        # buy and hold over each part, percent
    summary: dict
    top: int
    min_first: int
    min_last: int


def total(m: dict) -> float:
    """SUM %: what the trades of one part add up to, in percent of the price (no trades = 0)."""
    return float(m["total_pct"]) if m.get("trades") else 0.0


def strategies(grid: Grid, side: str | None = None) -> list[tuple[tuple[int, ...], rule_lab.Strategy, dict]]:
    """Every combination as a strategy, read and checked before any bar is replayed."""
    out = []
    for combo in grid.combos():
        try:
            s = rule_lab.parse_strategy(grid.text(combo), grid.name, grid.source)
            if side:
                s.side = side
            out.append((combo, s, s.check()))
        except rule_lang.RuleError as exc:
            raise rule_lang.RuleError(f"ชุด {grid.label(combo)}: {exc}") from None
    if not out:
        raise rule_lang.RuleError(f"{grid.source}: ไม่มีชุดค่าเหลือหลังเงื่อนไข where")
    return out


def neighbours(grid: Grid, combo: tuple[int, ...]):
    """The combinations one step away along one sweep line. Lines of words (side: both, long) have no "nearby"."""
    for j, axis in enumerate(grid.axes):
        if axis.numeric:
            for step in (-1, 1):
                yield combo[:j] + (combo[j] + step,) + combo[j + 1:]


def average_ranks(xs: list[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    out, i = [0.0] * len(xs), 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            out[order[k]] = (i + j) / 2 + 1                 # equal values share the middle of their places
        i = j + 1
    return out


def rank_correlation(xs: list[float], ys: list[float]) -> float | None:
    """Spearman's: the correlation of the two rankings, from -1 to +1. None with fewer than three
    pairs or when one side does not vary."""
    if len(xs) < 3:
        return None
    a, b = average_ranks(xs), average_ranks(ys)
    ma, mb = mean(a), mean(b)
    va, vb = sum((x - ma) ** 2 for x in a), sum((y - mb) ** 2 for y in b)
    if va == 0 or vb == 0:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb)


def flag(row: Row, min_last: int = MIN_LAST) -> str:
    """What the second part says of one setting: few (too few trades to say), failed, held, clear."""
    m = row.last
    if m.get("trades", 0) < min_last:
        return "few"
    if total(m) <= 0:
        return "failed"
    return "clear" if m["avg_pct"] - 2 * m.get("avg_pct_se", math.inf) > 0 else "held"


def judge(ranked: list[Row], top: int = TOP, min_last: int = MIN_LAST) -> dict:
    """What the sweep shows, in numbers, and one verdict on the first pick."""
    if not ranked:
        return {"ranked": 0, "verdict": "none_ranked"}
    firsts, lasts = [total(r.first) for r in ranked], [total(r.last) for r in ranked]
    picks, best = ranked[:top], ranked[0]
    out = {
        "ranked": len(ranked), "positive_first": sum(x > 0 for x in firsts), "positive_last": sum(x > 0 for x in lasts),
        "mean_last": mean(lasts), "median_last": median(lasts),
        "picks": len(picks), "picks_positive_last": sum(total(r.last) > 0 for r in picks),
        "picks_mean_last": mean(total(r.last) for r in picks),
        "rank_correlation": rank_correlation(firsts, lasts),
        "best": best.label, "best_first": total(best.first), "best_last": total(best.last),
        "best_last_trades": best.last.get("trades", 0), "best_near_n": best.near_n, "best_near_sum": best.near_sum,
        "best_stands_alone": bool(best.near_n and total(best.first) > 0 and best.near_sum < PEAK * total(best.first)),
    }
    up_first, up_last = out["positive_first"] / len(ranked), out["positive_last"] / len(ranked)
    out["parts_disagree"] = bool((up_first >= MOSTLY and up_last <= 1 - MOSTLY) or (up_first <= 1 - MOSTLY and up_last >= MOSTLY))
    state = flag(best, min_last)
    if total(best.first) <= 0:
        verdict = "no_profit_first"
    elif state == "few":
        verdict = "few_last"
    elif state == "failed":
        verdict = "failed"
    elif len(ranked) > len(picks) and out["picks_mean_last"] <= out["mean_last"]:
        verdict = "picking_no_help"
    else:
        verdict = "held" if state == "clear" else "held_unclear"
    return {**out, "verdict": verdict}


def run(lab: rule_lab.Lab, grid: Grid, made: list | None = None, top: int = TOP, min_first: int = MIN_FIRST,
        min_last: int = MIN_LAST, keep_trades: bool = False, progress=None) -> Outcome:
    a = lab.args
    made = made if made is not None else strategies(grid, a.side)
    warmup = max(lab.warmup(s, rules) for _, s, rules in made)      # one window for every combination
    if warmup >= lab.n - 2:
        raise rule_lang.RuleError(f"{grid.source}: แท่งราคามี {lab.n} แท่ง ไม่พอสำหรับกฎนี้ (ต้องเผื่อ {warmup} แท่งแรกให้ค่าอินดิเคเตอร์นิ่ง)")
    w = lab.window(warmup)
    rows: list[Row] = []
    for k, (combo, s, rules) in enumerate(made, 1):
        plan = rule_lab.build_plan(lab.f, s, rules)
        trades, _ = rule_lab.simulate(lab.d, plan, s, a.cost, a.fill, a.symbol, warmup, a.fee_pct, a.weekend_flat,
                                      a.no_entry_min, a.flat_min, a.levels_from == "signal")
        rows.append(Row(combo, grid.label(combo), grid.values(combo),
                        rule_lab.summarise([x for x in trades if x.entry_time < w["cut"]]),
                        rule_lab.summarise([x for x in trades if x.entry_time >= w["cut"]]),
                        rule_lab.summarise(trades), trades=trades if keep_trades else None))
        if progress:
            progress(k, len(made))
    by_combo = {r.combo: r for r in rows}
    for r in rows:
        near = [total(by_combo[c].first) for c in neighbours(grid, r.combo) if c in by_combo]
        r.near_n, r.near_sum = len(near), (mean(near) if near else None)
        r.flag = flag(r, min_last)
    ranked = sorted((r for r in rows if r.first.get("trades", 0) >= min_first), key=lambda r: (-total(r.first), r.combo))
    for place, r in enumerate(ranked, 1):
        r.rank = place
    c = lab.d["c"]
    cut = warmup + int(rule_lab.SPLIT * (lab.n - warmup))
    hold = {"first": (c[cut] / c[warmup] - 1) * 100, "last": (c[-1] / c[cut] - 1) * 100,
            "first_log": math.log(c[cut] / c[warmup]) * 100, "last_log": math.log(c[-1] / c[cut]) * 100}
    return Outcome(grid, rows, ranked, warmup, w, hold, judge(ranked, top, min_last), top, min_first, min_last)


# Reporting -------------------------------------------------------------------------------
NOTE = ("ช่วงแรก = 70% แรกของแท่งที่ทดสอบ ใช้จัดอันดับ · ช่วงหลัง = 30% ที่เหลือ ไม่ได้ใช้เลือก · "
        "SUM % = ผลรวมทุกเทรดเป็นเปอร์เซ็นต์ของราคา หลังหักต้นทุน (ไม่ทบต้น ไม่ใช้เลเวอเรจ) · "
        "NEAR % = SUM % ช่วงแรกเฉลี่ยของชุดค่าที่ห่างไปหนึ่งขั้น · AVG % และ +-2SE = ค่าเฉลี่ยต่อเทรดของช่วงหลังและช่วงคลาดเคลื่อน · "
        "รอด = ช่วงหลังยังบวก (รอด* = ช่วงคลาดเคลื่อนไม่คร่อมศูนย์) · เทรดน้อย = ช่วงหลังมีเทรดไม่ถึงเกณฑ์")


def table(out: Outcome) -> list[str]:
    picks = out.ranked[:out.top]
    width = max([len(r.label) for r in picks] + [8])
    lines = [f"{'':>3}  {'':<{width}} | ช่วงแรก (ใช้เลือก){'':<14}| ช่วงหลัง (ใช้ทดสอบ)",
             f"{'#':>3}  {'SETTINGS':<{width}} |{'N':>6}{'WIN%':>7}{'SUM %':>9}{'NEAR %':>9} |{'N':>6}{'WIN%':>7}{'SUM %':>9}{'AVG %':>9}{'+-2SE':>8}  ผล"]
    for r in picks:
        f, l = r.first, r.last
        near = f"{r.near_sum:>9.1f}" if r.near_sum is not None else f"{'-':>9}"
        if l.get("trades"):
            band = f"{2 * l['avg_pct_se']:>8.4f}" if "avg_pct_se" in l else f"{'-':>8}"
            second = f"{l['trades']:>6}{l['win_rate_pct']:>7.1f}{total(l):>9.1f}{l['avg_pct']:>9.4f}{band}"
        else:
            second = f"{0:>6}{'-':>7}{'-':>9}{'-':>9}{'-':>8}"
        lines.append(f"{r.rank:>3}  {r.label:<{width}} |{f['trades']:>6}{f['win_rate_pct']:>7.1f}{total(f):>9.1f}{near} |{second}  {FLAG_TH[r.flag]}")
    return lines


def reading(out: Outcome) -> list[str]:
    """The sweep in plain sentences: the verdict on the first pick, then the numbers behind it."""
    s = out.summary
    lines = ["อ่านผล: " + VERDICT_TH[s["verdict"]].format(min_first=out.min_first, **{k: v for k, v in s.items() if k != "verdict"})]
    if not s["ranked"]:
        return lines
    lines.append(f"ชุดที่ดีที่สุดของช่วงแรก ({s['best']}): ช่วงแรก {s['best_first']:+.1f}% -> ช่วงหลัง {s['best_last']:+.1f}% จาก {s['best_last_trades']} เทรด")
    if s["best_near_n"]:
        lines.append(f"ชุดค่าข้างเคียง {s['best_near_n']} ชุดของมันได้เฉลี่ย {s['best_near_sum']:+.1f}% ในช่วงแรก"
                     + (" ต่ำกว่าครึ่งของตัวมันเอง: เป็นยอดที่โดดขึ้นมา ไม่ใช่ช่วงค่าที่ได้ผลใกล้กัน" if s["best_stands_alone"] else ""))
    lines.append(f"ทุกชุดที่จัดอันดับ {s['ranked']} ชุด: บวกในช่วงแรก {s['positive_first']} ชุด บวกในช่วงหลัง {s['positive_last']} ชุด"
                 f" · ช่วงหลังเฉลี่ย {s['mean_last']:+.1f}% ค่ากลาง {s['median_last']:+.1f}%")
    if s["parts_disagree"]:
        lines.append("สองช่วงให้ผลคนละทางแทบทุกชุด: ผลขึ้นกับช่วงเวลาของตลาดมากกว่าค่าที่ตั้ง และอาจกลับทางอีกเมื่อตลาดเปลี่ยน")
    if s["ranked"] > s["picks"]:
        lines.append(f"ชุดที่เลือก {s['picks']} อันดับแรก: บวกในช่วงหลัง {s['picks_positive_last']} ชุด เฉลี่ย {s['picks_mean_last']:+.1f}%"
                     f" (เทียบกับ {s['mean_last']:+.1f}% ของทุกชุด)")
    if s["rank_correlation"] is not None:
        lines.append(f"อันดับในช่วงแรกกับผลในช่วงหลัง: สหสัมพันธ์อันดับ {s['rank_correlation']:+.2f}"
                     " (+1 = ชุดที่ดีในช่วงแรกดีในช่วงหลังด้วยทุกชุด · 0 = ไม่เกี่ยวกัน · ติดลบ = กลับกัน)")
    if out.hold["last"] > 0 and s["best_last"] > 0:
        lines.append(f"ช่วงหลังราคาขึ้นเอง {out.hold['last']:+.1f}% (ไม่ทบต้น {out.hold['last_log']:+.1f}) ผลบวกของฝั่งซื้อจึงต้องเทียบกับตัวเลขนี้ก่อน")
    return lines


def print_report(lab: rule_lab.Lab, out: Outcome) -> None:
    a, g, w = lab.args, out.grid, out.window
    print(f"{a.symbol} {a.timeframe}: {lab.n} แท่ง ทดสอบ {w['first']:%Y-%m-%d} ถึง {w['last']:%Y-%m-%d} ({w['years']:.1f} ปี)"
          f" | ต้นทุน {a.cost:.2f} ต่อรอบ | fill: {a.fill}" + (f" | ฝั่ง: {a.side}" if a.side else ""))
    left_out = g.size() - len(out.rows)
    print(f"สวีป {g.name} ({g.source}): {len(out.rows)} ชุดค่า" + (f" (ตัดออกด้วย where {left_out} ชุด)" if left_out else "")
          + " · " + " | ".join(f"{', '.join(x.names)}: {', '.join('/'.join(step) for step in x.steps)}" for x in g.axes))
    print(f"ช่วงแรก 70% ถึง {w['cut_date']} (ใช้เลือก) · ช่วงหลัง 30% หลังจากนั้น (ใช้ทดสอบ)"
          f" · ถือเฉย ๆ: ช่วงแรก {out.hold['first']:+.1f}% (ไม่ทบต้น {out.hold['first_log']:+.1f}) ช่วงหลัง {out.hold['last']:+.1f}%"
          f" (ไม่ทบต้น {out.hold['last_log']:+.1f})")
    unranked = len(out.rows) - len(out.ranked)
    if out.ranked:
        print(f"\n{min(out.top, len(out.ranked))} อันดับแรกจาก {len(out.ranked)} ชุด เรียงตาม SUM % ของช่วงแรก"
              + (f" (อีก {unranked} ชุดมีเทรดช่วงแรกไม่ถึง {out.min_first} จึงไม่จัดอันดับ)" if unranked else ""))
        print("\n".join(table(out)))
        print(NOTE)
    print()
    print("\n".join(reading(out)))


def brief(m: dict) -> dict:
    keys = ("trades", "win_rate_pct", "total_pct", "avg_pct", "avg_pct_se", "total_r", "avg_r", "avg_r_se",
            "profit_factor", "max_drawdown_r", "longest_losing_streak")
    out = {k: m.get(k) for k in keys} if m.get("trades") else {"trades": 0}
    return {k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in out.items()}


def save(lab: rule_lab.Lab, out: Outcome) -> Path:
    a, g, w = lab.args, out.grid, out.window
    now = datetime.now(ZoneInfo(config.MARKET_TZ))
    a.output_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9]+", "_", g.name).strip("_") or "sweep"
    path = a.output_dir / f"rule_sweep_{slug}_{a.timeframe}{'_' + a.side if a.side else ''}_{now.date().isoformat()}.json"
    order = out.ranked + [r for r in out.rows if r.rank is None]
    doc = {"generated_at": now.isoformat(timespec="seconds"), "symbol": a.symbol, "timeframe": a.timeframe, "bars": lab.n,
           "warmup": out.warmup, "first_bar": str(w["first"]), "last_bar": str(w["last"]), "years": w["years"],
           "split_at": w["cut"], "bars_tz": a.tz, "cost": a.cost, "fee_pct": a.fee_pct, "fill": a.fill,
           "levels_from": a.levels_from, "weekend_flat": a.weekend_flat, "side": a.side,
           "sweep": {"name": g.name, "source": g.source, "combinations": len(out.rows), "left_out_by_where": g.size() - len(out.rows),
                     "lines": [{"names": list(x.names), "steps": ["/".join(step) for step in x.steps]} for x in g.axes],
                     "where": [" ".join(clause) for clause in g.where]},
           "ranked_by": "SUM % of the first part", "top": out.top, "min_first": out.min_first, "min_last": out.min_last,
           "buy_and_hold_pct": out.hold, "summary": out.summary, "reading": reading(out),
           "rows": [{"rank": r.rank, "settings": r.values, "label": r.label, "flag": r.flag, "near_n": r.near_n, "near_sum_pct": r.near_sum,
                     "first": brief(r.first), "last": brief(r.last), "all": brief(r.all)} for r in order]}
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    names = [n for x in g.axes for n in x.names]
    with path.with_suffix(".csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["rank"] + names + ["first_trades", "first_win_pct", "first_sum_pct", "near_n", "near_sum_pct", "last_trades",
                                            "last_win_pct", "last_sum_pct", "last_avg_pct", "last_avg_pct_se", "flag", "all_trades", "all_sum_pct"])
        for r in order:
            f, l = brief(r.first), brief(r.last)
            writer.writerow([r.rank if r.rank is not None else ""] + [r.values[n] for n in names]
                            + [f["trades"], f.get("win_rate_pct", ""), total(r.first), r.near_n, "" if r.near_sum is None else r.near_sum,
                               l["trades"], l.get("win_rate_pct", ""), total(r.last), l.get("avg_pct", ""), l.get("avg_pct_se") or "",
                               r.flag, r.all.get("trades", 0), total(r.all)])
    if out.ranked:
        best = out.ranked[0]
        head = (f"# ชุดอันดับ 1 ของช่วงแรกจากการสวีป {g.source} ({best.label}) บน {a.symbol} {a.timeframe}\n"
                "# อันดับนี้มาจากข้อมูล 70% แรกเท่านั้น ผลของ 30% หลังอยู่ในรายงานสวีป\n")
        path.with_name(path.stem + "_top1.txt").write_text(head + g.text(best.combo).rstrip() + "\n", encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Try a rule with several settings: pick on the first 70% of the bars, test on the last 30%")
    parser.add_argument("rules", type=Path, help="a rule file with {names} and sweep lines, or any rule file together with --set")
    rule_lab.market_options(parser)
    parser.add_argument("--set", dest="sets", action="append", default=[], metavar="NAME=V1,V2",
                        help="add or replace a sweep line, e.g. --set \"stop loss=1,2,3\"")
    parser.add_argument("--top", type=int, default=TOP, help="how many picks to show")
    parser.add_argument("--min-first", type=int, default=MIN_FIRST, help="trades a setting needs in the first part to be ranked")
    parser.add_argument("--min-last", type=int, default=MIN_LAST, help="trades in the second part below which a pick is not judged")
    parser.add_argument("--max-combos", type=int, default=MAX_COMBOS)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    rule_lab.plain_streams()

    try:
        if not args.rules.exists():
            raise rule_lang.RuleError(f"ไม่พบไฟล์กฎ {args.rules}")
        grid = read_grid(args.rules.read_text(encoding="utf-8-sig"), args.rules.stem, args.rules.name, args.sets)
        if grid.size() > args.max_combos:
            raise rule_lang.RuleError(f"{grid.source}: {grid.size()} ชุดค่า เกิน {args.max_combos} ยิ่งลองมาก ชุดที่ดีที่สุดยิ่งดูดีเพราะโชค"
                                      " ลดค่าที่ลองลง หรือเพิ่มเพดานด้วย --max-combos")
        made = strategies(grid, args.side)
    except rule_lang.RuleError as exc:
        print(f"กฎมีปัญหา: {exc}")
        return 2
    bars = rule_lab.load_bars(args)
    if not len(bars):
        print(f"{args.symbol}: ไม่ได้แท่ง {args.timeframe} จาก MT5 (เปิดโปรแกรม MT5 อยู่หรือไม่) หรือใช้ --bars-csv กับไฟล์ที่บันทึกไว้")
        return 1
    lab = rule_lab.Lab(bars, rule_lab.BAR_MINUTES[args.timeframe], args)

    def progress(done: int, of: int) -> None:
        if sys.stderr.isatty():
            sys.stderr.write(f"\r{done}/{of} " if done < of else "\r" + " " * 20 + "\r")
            sys.stderr.flush()

    try:
        out = run(lab, grid, made, args.top, args.min_first, args.min_last, progress=progress)
    except rule_lang.RuleError as exc:
        print(f"กฎมีปัญหา: {exc}")
        return 2
    print_report(lab, out)
    path = save(lab, out)
    print(f"\nSaved: {path} (+ .csv ทุกชุดค่า" + (f", {path.stem}_top1.txt = ชุดอันดับ 1 เป็นไฟล์กฎ ดูรายงานเต็มด้วย rule_lab.py)" if out.ranked else ")"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
