"""The rule language of rule_lab.py.

It is the grammar Vembit's bot builder and AI Desk print in the help note of their rule boxes
(read on 2026-11-28), so a rule written there can be pasted here and replayed on bars of our own:

    ema(9) crosses_above ema(21) and rsi(14) > 50
    close > donchian_high(20) or bullish_engulfing

A rule is a list of conditions joined with "and"; "or" starts a new group, so "a and b or c"
reads "(a and b) or c". A condition compares two values with >, <, >=, <=, crosses_above or
crosses_below, or is a candle pattern on its own. An empty rule is never true.

Values: numbers, close, open, high, low, ema(n), sma(n), rsi(n), macd(f,s,sig), macd_signal(f,s,sig),
macd_hist(f,s,sig), bb_upper(n,k), bb_mid(n,k), bb_lower(n,k), atr(n), stoch_k(k,smooth,d),
stoch_d(k,smooth,d), adx(n), plus_di(n), minus_di(n), vwap(n), donchian_high(n), donchian_low(n),
session_high(start,end), session_low(start,end), prev_day_high, prev_day_low, hour, weekday.
``[k]`` after a value reads it k bars back: close[1].
Patterns: bullish_engulfing, bearish_engulfing, inside_bar_breakout_up, inside_bar_breakout_down.

How the values are worked out. Vembit's help note names them without defining them; each reading
below was settled by running rules in Vembit's own bot builder and comparing its trades with the
lab's on the same candles (check_rule_lab.py repeats that comparison: 20 rule sets, 1,605 trades,
every value of the language in at least one of them):

* ema: pandas' recursive form seeded with the first close; rsi, atr, adx and the DI lines use
  Wilder's smoothing seeded the same way. TradingView seeds both with a simple average instead,
  which no longer shows after the warm-up bars. These are the formulas of backtest_vembit_ema.py
  and backtest_vembit_scalp.py, so the same rules give the same trades there and here.
* bb_*: simple average and the population standard deviation; stoch_k: the raw stochastic
  smoothed by a simple average, stoch_d a simple average of that.
* crosses_above: at or below one bar earlier, above now (TradingView's crossover); crosses_below
  is the mirror image.
* donchian_high(n): the highest high of the n bars before this one.
* vwap(n): typical price (H+L+C)/3 weighted by volume over the last n bars. Vembit offers it for
  crypto only. Broker gold has no traded volume, so MT5's tick count stands in for it.
* hour, weekday (1 = Monday), session_* and prev_day_* go by UTC, read off each bar's opening time.
* session_high(a,b): the high of the bars that open from a:00 up to b:00. It has a value only once
  that window is over, and keeps it until the next window starts. So "close crosses_above
  session_high(0,6)" cannot fire on the first bar after the window: the bar before it had no value.
* prev_day_high: the high of the UTC day before this bar's day (the last one that has bars).
* bullish_engulfing: an up bar after a down bar, closing at or above that bar's open and opening
  at or below its close. inside_bar_breakout_up: the bar before lies strictly inside the one before
  it (lower high, higher low; an equal one does not count) and this bar closes above that outer
  bar's high. The bearish and "down" forms are the mirror images.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

MAX_CONDITIONS = 6                # what Vembit's rule boxes accept; more is only a warning here

# name: (how many arguments, what they are)
VALUES: dict[str, tuple[int, str]] = {
    "close": (0, ""), "open": (0, ""), "high": (0, ""), "low": (0, ""),
    "ema": (1, "n"), "sma": (1, "n"), "rsi": (1, "n"), "atr": (1, "n"),
    "adx": (1, "n"), "plus_di": (1, "n"), "minus_di": (1, "n"),
    "macd": (3, "fast,slow,signal"), "macd_signal": (3, "fast,slow,signal"), "macd_hist": (3, "fast,slow,signal"),
    "bb_upper": (2, "n,k"), "bb_mid": (2, "n,k"), "bb_lower": (2, "n,k"),
    "stoch_k": (3, "k,smooth,d"), "stoch_d": (3, "k,smooth,d"),
    "vwap": (1, "n"), "donchian_high": (1, "n"), "donchian_low": (1, "n"),
    "session_high": (2, "startHour,endHour"), "session_low": (2, "startHour,endHour"),
    "prev_day_high": (0, ""), "prev_day_low": (0, ""), "hour": (0, ""), "weekday": (0, ""),
}
PATTERNS = ("bullish_engulfing", "bearish_engulfing", "inside_bar_breakout_up", "inside_bar_breakout_down")
OPS = {">": ">", "<": "<", ">=": ">=", "<=": "<=", "≥": ">=", "≤": "<=", "=>": ">=", "=<": "<="}
CROSS = {"crosses_above": "crosses_above", "crosses_up": "crosses_above", "crossover": "crosses_above",
         "crosses_below": "crosses_below", "crosses_down": "crosses_below", "crossunder": "crosses_below"}
CROSS_WORD = {"above": "crosses_above", "up": "crosses_above", "over": "crosses_above",
              "below": "crosses_below", "down": "crosses_below", "under": "crosses_below"}
HOURS = ("session_high", "session_low")
FLOAT_ARG = {("bb_upper", 1), ("bb_mid", 1), ("bb_lower", 1)}      # (name, position) that may be a fraction

# what a report says when a rule uses one of these
NOTES = {
    "vwap": "vwap(n): Vembit ให้ใช้กับคริปโตเท่านั้น ที่นี่ถ่วงน้ำหนักด้วยจำนวน tick ของ MT5 แทนปริมาณซื้อขาย",
    "session_high": "session_high / session_low: มีค่าเมื่อช่วงชั่วโมง UTC ที่ระบุจบแล้วเท่านั้น และใช้ค่านั้นจนกว่าช่วงใหม่จะเริ่ม",
    "prev_day_high": "prev_day_high / prev_day_low: นับวันตามเวลา UTC บนทองวันอาทิตย์มีแท่งแค่ชั่วโมงสองชั่วโมง ค่าของวันจันทร์จึงมาจากช่วงสั้นนั้น",
}
NOTE_KEY = {"session_low": "session_high", "prev_day_low": "prev_day_high", "bearish_engulfing": "bullish_engulfing",
            "inside_bar_breakout_down": "inside_bar_breakout_up"}


class RuleError(ValueError):
    """A rule that cannot be read; the message says where and why, in words for the person who wrote it."""


@dataclass(frozen=True)
class Value:
    name: str                      # "number", a key of VALUES or a pattern
    args: tuple[float, ...] = ()
    shift: int = 0
    number: float = 0.0

    def __str__(self) -> str:
        if self.name == "number":
            return f"{self.number:g}"
        text = self.name + (f"({','.join(f'{a:g}' for a in self.args)})" if self.args else "")
        return text + (f"[{self.shift}]" if self.shift else "")


@dataclass(frozen=True)
class Condition:
    left: Value
    op: str = ""                   # "" for a pattern on its own
    right: Value | None = None

    def __str__(self) -> str:
        return f"{self.left} {self.op} {self.right}" if self.op else str(self.left)


@dataclass(frozen=True)
class Rule:
    groups: tuple[tuple[Condition, ...], ...] = ()

    def __str__(self) -> str:
        return " or ".join(" and ".join(str(c) for c in g) for g in self.groups)

    def __bool__(self) -> bool:
        return bool(self.groups)

    @property
    def conditions(self) -> list[Condition]:
        return [c for g in self.groups for c in g]

    @property
    def values(self) -> list[Value]:
        return [v for c in self.conditions for v in (c.left, c.right) if v is not None and v.name != "number"]

    def notes(self) -> list[str]:
        keys = {NOTE_KEY.get(v.name, v.name) for v in self.values}
        return [NOTES[k] for k in NOTES if k in keys]

    def lookback(self) -> int:
        """Bars an indicator of this rule needs before its start-up value no longer matters."""
        need = 2
        for v in self.values:
            a = [int(x) for x in v.args]
            if v.name == "ema":
                need = max(need, 5 * a[0])
            elif v.name in ("rsi", "atr", "plus_di", "minus_di"):
                need = max(need, 10 * a[0])
            elif v.name == "adx":
                need = max(need, 20 * a[0])
            elif v.name.startswith("macd"):
                need = max(need, 5 * (max(a[0], a[1]) + a[2]))
            elif v.name.startswith("stoch"):
                need = max(need, sum(a))
            elif a and v.name not in HOURS:
                need = max(need, a[0])
            need = max(need, v.shift + 2)
        return need


_TOKEN = re.compile(r"\s*(?:(?P<num>\d+(?:\.\d+)?|\.\d+)|(?P<name>[A-Za-z_][A-Za-z_0-9]*)|(?P<op>>=|<=|=>|=<|≥|≤|>|<)|(?P<sym>[()\[\],\-+]))")


def _tokens(text: str) -> list[tuple[str, str, int]]:
    out, pos = [], 0
    while pos < len(text):
        if text[pos:].strip() == "":
            break
        m = _TOKEN.match(text, pos)
        if not m:
            at = pos + len(text[pos:]) - len(text[pos:].lstrip())
            raise RuleError(f"อ่านไม่ออกตรง \"{text[at:at + 12]}\" (ตำแหน่ง {at + 1}) ในกฎ: {text}")
        kind = m.lastgroup
        out.append((kind, m.group(kind), m.start(kind)))
        pos = m.end()
    return out


class _Parser:
    def __init__(self, text: str):
        self.text, self.toks, self.i = text, _tokens(text), 0

    def fail(self, why: str) -> RuleError:
        where = self.toks[self.i][2] + 1 if self.i < len(self.toks) else len(self.text) + 1
        return RuleError(f"{why} (ตำแหน่ง {where}) ในกฎ: {self.text}")

    def peek(self) -> tuple[str, str]:
        return self.toks[self.i][:2] if self.i < len(self.toks) else ("end", "")

    def take(self) -> tuple[str, str]:
        tok = self.peek()
        self.i += 1
        return tok

    def word(self, *words: str) -> bool:
        kind, text = self.peek()
        if kind == "name" and text.lower() in words:
            self.i += 1
            return True
        return False

    def rule(self) -> Rule:
        groups = [self.group()]
        while self.word("or"):
            groups.append(self.group())
        if self.peek()[0] != "end":
            raise self.fail(f"ไม่คาดว่าจะเจอ \"{self.peek()[1]}\" ตรงนี้ (เงื่อนไขต้องเชื่อมด้วย and หรือ or)")
        return Rule(tuple(groups))

    def group(self) -> tuple[Condition, ...]:
        conds = [self.condition()]
        while self.word("and"):
            conds.append(self.condition())
        return tuple(conds)

    def condition(self) -> Condition:
        left = self.value()
        kind, text = self.peek()
        if left.name in PATTERNS:
            if kind == "op" or (kind == "name" and text.lower() in CROSS) or (kind == "name" and text.lower() == "crosses"):
                raise self.fail(f"{left.name} เป็นรูปแบบแท่งเทียน ใช้เดี่ยว ๆ ไม่ต้องเทียบกับค่าอื่น")
            return Condition(left)
        if kind == "op":
            self.i += 1
            op = OPS[text]
        elif kind == "name" and text.lower() in CROSS:
            self.i += 1
            op = CROSS[text.lower()]
        elif kind == "name" and text.lower() == "crosses":
            self.i += 1
            kind2, text2 = self.take()
            if kind2 != "name" or text2.lower() not in CROSS_WORD:
                self.i -= 1
                raise self.fail("หลัง crosses ต้องเป็น above หรือ below")
            op = CROSS_WORD[text2.lower()]
        else:
            raise self.fail(f"หลัง {left} ต้องมีตัวเปรียบเทียบ (>, <, >=, <=, crosses_above, crosses_below)")
        right = self.value()
        if right.name in PATTERNS:
            raise self.fail(f"{right.name} เป็นรูปแบบแท่งเทียน ใช้เดี่ยว ๆ ไม่ต้องเทียบกับค่าอื่น")
        return Condition(left, op, right)

    def number(self) -> float:
        sign = 1.0
        kind, text = self.peek()
        if kind == "sym" and text in "+-":
            self.i += 1
            sign = -1.0 if text == "-" else 1.0
        kind, text = self.take()
        if kind != "num":
            self.i -= 1
            raise self.fail("ตรงนี้ต้องเป็นตัวเลข")
        return sign * float(text)

    def value(self) -> Value:
        kind, text = self.peek()
        if kind == "num" or (kind == "sym" and text in "+-"):
            return Value("number", number=self.number())
        if kind != "name":
            raise self.fail("ตรงนี้ต้องเป็นค่า เช่น close, ema(20) หรือตัวเลข" if kind != "end" else "กฎจบก่อนครบเงื่อนไข")
        self.i += 1
        name = text.lower()
        if name in PATTERNS:
            return Value(name)
        if name not in VALUES:
            raise RuleError(f"ไม่รู้จัก \"{text}\" (ตำแหน่ง {self.toks[self.i - 1][2] + 1}) ในกฎ: {self.text}\n"
                            f"ค่าที่ใช้ได้: {', '.join(VALUES)} และรูปแบบแท่ง {', '.join(PATTERNS)}")
        want, shape = VALUES[name]
        args: list[float] = []
        if self.peek() == ("sym", "("):
            self.i += 1
            if self.peek() != ("sym", ")"):
                args.append(self.number())
                while self.peek() == ("sym", ","):
                    self.i += 1
                    args.append(self.number())
            if self.take() != ("sym", ")"):
                self.i -= 1
                raise self.fail(f"วงเล็บของ {name} ยังไม่ปิด")
        if len(args) != want:
            form = f"{name}({shape})" if want else name
            raise self.fail(f"{name} ต้องเขียนเป็น {form}")
        for k, a in enumerate(args):
            if name in HOURS:
                if a != int(a) or not 0 <= a <= 24:
                    raise self.fail(f"ชั่วโมงของ {name} ต้องเป็นจำนวนเต็ม 0 ถึง 24")
            elif (name, k) in FLOAT_ARG:
                if a <= 0:
                    raise self.fail(f"ตัวคูณของ {name} ต้องมากกว่า 0")
            elif a != int(a) or a < 1:
                raise self.fail(f"จำนวนแท่งของ {name} ต้องเป็นจำนวนเต็มตั้งแต่ 1 ขึ้นไป")
        shift = 0
        if self.peek() == ("sym", "["):
            self.i += 1
            back = self.number()
            if back != int(back) or back < 0:
                raise self.fail("ในวงเล็บเหลี่ยมต้องเป็นจำนวนแท่งย้อนหลัง เช่น close[1]")
            shift = int(back)
            if self.take() != ("sym", "]"):
                self.i -= 1
                raise self.fail("วงเล็บเหลี่ยมยังไม่ปิด")
        return Value(name, tuple(args), shift)


def parse(text: str | None) -> Rule:
    """Read one rule. Empty text (or "no rule" / "none" / "-") gives the rule that is never true."""
    text = (text or "").strip().strip(".;").strip()
    if text.lower() in ("", "-", "none", "no rule", "empty", "off"):
        return Rule()
    return _Parser(text).rule()


# Evaluation -------------------------------------------------------------------------
def _ema(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x).ewm(span=n, adjust=False).mean().to_numpy()


def _rma(x: np.ndarray, n: int) -> np.ndarray:
    """Wilder's smoothing."""
    return pd.Series(x).ewm(alpha=1.0 / n, adjust=False).mean().to_numpy()


def _sma(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x).rolling(n).mean().to_numpy()


def _back(x: np.ndarray, k: int) -> np.ndarray:
    if k <= 0:
        return x
    out = np.full(len(x), np.nan)
    out[k:] = x[:-k]
    return out


class Frame:
    """Bars plus everything a rule can ask of them. ``tz`` is the time zone of the bars' own clock
    (the broker's for MT5 bars); the UTC values come from it."""

    def __init__(self, bars: pd.DataFrame, tz: str = "UTC"):
        self.o, self.h, self.l, self.c = (bars[k].to_numpy(float) for k in ("open", "high", "low", "close"))
        vol = next((k for k in ("tick_volume", "volume", "v") if k in bars), None)
        self.v = bars[vol].to_numpy(float) if vol else None
        self.n = len(self.c)
        self.t = bars.index.to_numpy()
        idx = pd.DatetimeIndex(bars.index)
        if idx.tz is None and tz.upper() != "UTC":
            idx = idx.tz_localize(ZoneInfo(tz), ambiguous=np.ones(len(idx), bool), nonexistent="shift_forward")
        if idx.tz is not None:
            idx = idx.tz_convert("UTC").tz_localize(None)
        self.utc = idx.to_numpy().astype("datetime64[ns]")
        self._cache: dict[tuple, np.ndarray] = {}

    # the building blocks, each worked out once
    def _get(self, key: tuple, make) -> np.ndarray:
        if key not in self._cache:
            self._cache[key] = make()
        return self._cache[key]

    def true_range(self) -> np.ndarray:
        def make():
            before = np.r_[self.c[0], self.c[:-1]]
            return np.maximum(self.h - self.l, np.maximum(np.abs(self.h - before), np.abs(self.l - before)))
        return self._get(("tr",), make)

    def atr(self, n: int) -> np.ndarray:
        return self._get(("atr", n), lambda: _rma(self.true_range(), n))

    def dmi(self, n: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        def make():
            up, down = np.r_[0.0, np.diff(self.h)], np.r_[0.0, -np.diff(self.l)]
            with np.errstate(divide="ignore", invalid="ignore"):
                tr_n = _rma(self.true_range(), n)
                pdi = 100.0 * _rma(np.where((up > down) & (up > 0), up, 0.0), n) / tr_n
                mdi = 100.0 * _rma(np.where((down > up) & (down > 0), down, 0.0), n) / tr_n
                dx = 100.0 * np.abs(pdi - mdi) / (pdi + mdi)
                return np.vstack([pdi, mdi, _rma(np.nan_to_num(dx), n)])
        out = self._get(("dmi", n), make)
        return out[0], out[1], out[2]

    def rsi(self, n: int) -> np.ndarray:
        def make():
            change = np.r_[0.0, np.diff(self.c)]
            gain, loss = _rma(np.maximum(change, 0.0), n), _rma(np.maximum(-change, 0.0), n)
            with np.errstate(divide="ignore", invalid="ignore"):
                return np.where(gain + loss > 0, 100.0 * gain / (gain + loss), 50.0)
        return self._get(("rsi", n), make)

    def macd(self, fast: int, slow: int, signal: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        def make():
            line = _ema(self.c, fast) - _ema(self.c, slow)
            sig = _ema(line, signal)
            return np.vstack([line, sig, line - sig])
        out = self._get(("macd", fast, slow, signal), make)
        return out[0], out[1], out[2]

    def bands(self, n: int, k: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        def make():
            mid = _sma(self.c, n)
            sd = pd.Series(self.c).rolling(n).std(ddof=0).to_numpy()
            return np.vstack([mid + k * sd, mid, mid - k * sd])
        out = self._get(("bb", n, k), make)
        return out[0], out[1], out[2]

    def stoch(self, k: int, smooth: int, d: int) -> tuple[np.ndarray, np.ndarray]:
        def make():
            low = pd.Series(self.l).rolling(k).min().to_numpy()
            high = pd.Series(self.h).rolling(k).max().to_numpy()
            with np.errstate(divide="ignore", invalid="ignore"):
                raw = np.where(high > low, 100.0 * (self.c - low) / (high - low), np.nan)
            line = _sma(raw, smooth)
            return np.vstack([line, _sma(line, d)])
        out = self._get(("stoch", k, smooth, d), make)
        return out[0], out[1]

    def vwap(self, n: int) -> np.ndarray:
        if self.v is None:
            raise RuleError("vwap ต้องใช้คอลัมน์ปริมาณ (tick_volume) ซึ่งไฟล์แท่งราคานี้ไม่มี")

        def make():
            paid = pd.Series((self.h + self.l + self.c) / 3.0 * self.v).rolling(n).sum().to_numpy()
            vol = pd.Series(self.v).rolling(n).sum().to_numpy()
            with np.errstate(divide="ignore", invalid="ignore"):
                return np.where(vol > 0, paid / vol, np.nan)
        return self._get(("vwap", n), make)

    def session(self, start: int, end: int) -> tuple[np.ndarray, np.ndarray]:
        """High and low of the UTC window [start, end), known once the window is over and kept until
        the next one starts. No value inside the window, nor on a day whose window has no bar."""
        def make():
            hours = (end - start) % 24 or 24
            shifted = self.utc - np.timedelta64(start, "h")
            day = shifted.astype("datetime64[D]")
            inside = (shifted - day) < np.timedelta64(hours, "h")
            key = pd.Series(day)
            high = pd.Series(np.where(inside, self.h, np.nan)).groupby(key).cummax().groupby(key).ffill().to_numpy()
            low = pd.Series(np.where(inside, self.l, np.nan)).groupby(key).cummin().groupby(key).ffill().to_numpy()
            return np.vstack([np.where(inside, np.nan, high), np.where(inside, np.nan, low)])
        out = self._get(("session", start, end), make)
        return out[0], out[1]

    def prev_day(self) -> tuple[np.ndarray, np.ndarray]:
        def make():
            day = pd.Series(self.utc.astype("datetime64[D]"))
            high = pd.Series(self.h).groupby(day).max().shift(1)
            low = pd.Series(self.l).groupby(day).min().shift(1)
            return np.vstack([day.map(high).to_numpy(float), day.map(low).to_numpy(float)])
        out = self._get(("prev_day",), make)
        return out[0], out[1]

    def pattern(self, name: str) -> np.ndarray:
        o, h, l, c = self.o, self.h, self.l, self.c
        o1, c1 = _back(o, 1), _back(c, 1)
        if name == "bullish_engulfing":
            return (c > o) & (c1 < o1) & (c >= o1) & (o <= c1)
        if name == "bearish_engulfing":
            return (c < o) & (c1 > o1) & (c <= o1) & (o >= c1)
        h1, l1, h2, l2 = _back(h, 1), _back(l, 1), _back(h, 2), _back(l, 2)
        inside = (h1 < h2) & (l1 > l2)                   # an equal high or low is not inside
        return inside & (c > h2) if name == "inside_bar_breakout_up" else inside & (c < l2)

    def series(self, v: Value) -> np.ndarray:
        """One value of a rule as a number per bar (NaN where it does not exist yet)."""
        a = [int(x) for x in v.args]
        name = v.name
        if name == "number":
            return np.full(self.n, v.number)
        if name in ("close", "open", "high", "low"):
            x = {"close": self.c, "open": self.o, "high": self.h, "low": self.l}[name]
        elif name == "ema":
            x = self._get(("ema", a[0]), lambda: _ema(self.c, a[0]))
        elif name == "sma":
            x = self._get(("sma", a[0]), lambda: _sma(self.c, a[0]))
        elif name == "rsi":
            x = self.rsi(a[0])
        elif name == "atr":
            x = self.atr(a[0])
        elif name in ("plus_di", "minus_di", "adx"):
            x = self.dmi(a[0])[("plus_di", "minus_di", "adx").index(name)]
        elif name in ("macd", "macd_signal", "macd_hist"):
            x = self.macd(*a)[("macd", "macd_signal", "macd_hist").index(name)]
        elif name in ("bb_upper", "bb_mid", "bb_lower"):
            x = self.bands(a[0], float(v.args[1]))[("bb_upper", "bb_mid", "bb_lower").index(name)]
        elif name in ("stoch_k", "stoch_d"):
            x = self.stoch(*a)[("stoch_k", "stoch_d").index(name)]
        elif name == "vwap":
            x = self.vwap(a[0])
        elif name == "donchian_high":
            x = self._get(("dh", a[0]), lambda: _back(pd.Series(self.h).rolling(a[0]).max().to_numpy(), 1))
        elif name == "donchian_low":
            x = self._get(("dl", a[0]), lambda: _back(pd.Series(self.l).rolling(a[0]).min().to_numpy(), 1))
        elif name in HOURS:
            x = self.session(a[0], a[1])[HOURS.index(name)]
        elif name in ("prev_day_high", "prev_day_low"):
            x = self.prev_day()[("prev_day_high", "prev_day_low").index(name)]
        elif name == "hour":
            x = ((self.utc - self.utc.astype("datetime64[D]")) // np.timedelta64(1, "h")).astype(float)
        elif name == "weekday":
            x = (pd.DatetimeIndex(self.utc).dayofweek.to_numpy() + 1).astype(float)
        else:
            raise RuleError(f"ไม่รู้จักค่า {name}")
        return _back(x, v.shift)

    def condition(self, cond: Condition) -> np.ndarray:
        if not cond.op:
            return _back(self.pattern(cond.left.name).astype(float), cond.left.shift) > 0
        a, b = self.series(cond.left), self.series(cond.right)
        with np.errstate(invalid="ignore"):
            if cond.op == ">":
                return a > b
            if cond.op == "<":
                return a < b
            if cond.op == ">=":
                return a >= b
            if cond.op == "<=":
                return a <= b
            a1, b1 = _back(a, 1), _back(b, 1)
            if cond.op == "crosses_above":
                return (a > b) & (a1 <= b1)
            return (a < b) & (a1 >= b1)

    def rule(self, rule: Rule) -> np.ndarray:
        """True on every bar whose close satisfies the rule."""
        out = np.zeros(self.n, bool)
        for group in rule.groups:
            ok = np.ones(self.n, bool)
            for cond in group:
                ok &= self.condition(cond)
            out |= ok
        return out
