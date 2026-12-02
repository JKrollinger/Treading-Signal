#!/usr/bin/env python
"""Checks the owner's level notes (premarket_scanner/level_notice.py).

    python check_level_notice.py
    LEVEL_CHECK_SCALE=0.3 python check_level_notice.py      fewer random markets

1. replay: the evening of 2026-12-01. Gold went below yesterday's low 3,608.48 at 3,605.61 on the sell
   side with ADX 35.4, but 0.5% above the day's low 3,587.26, so no signal. One note, to the owner only
   (the groups get every kind of alert in this check, sell side included), with the price a signal
   needs (3,596.23). Hovering on the level is not told again; back above it by a quarter ATR and down
   through it again is.
2. texts: the other side, a side that is switched off, a weak trend, no ADX, no side, a signal being
   followed, today's signal already out, a setup held by the filter after its ⏸ note, the filter line
   under "not at the low", the buy side, English.
3. silence: a new signal at the cross, the first ⏸ of the day at the cross, a stale quote, no quote,
   the price exactly on a level, LEVEL_NOTICE=false, a check that does not send.
4. days: the trading day turns at 17:00 New York; a new day starts afresh; a level that moves more than
   0.1 ATR from the one the owner was told about is a new level, one that moves less is not.
5. random markets against a model written here: the notes must be exactly those the model expects,
   every one to the owner only.

Nothing here reads MT5, Telegram, the network or the real data folder. Exit code 1 when anything differs.
"""
from __future__ import annotations

import os
import sys

# Fixed settings before the bot's config is imported (a value in .env does not replace one already set).
os.environ.update({"LEVEL_NOTICE": "true", "LEVEL_NOTICE_REARM_ATR": "0.25", "MAX_OPEN_SIGNALS": "1", "TREND_SIDES": "both", "HOD_TOLERANCE_PCT": "0.25",
                   "ADX_MIN": "20", "STOP_ATR_MULT": "1.0", "PARTIAL_R": "1.0", "TRAIL_ATR_MULT": "2.0", "TRAIL_NOTIFY_ATR": "0.5",
                   "MAX_HOLD_DAYS": "10", "ALERT_STYLE": "compact", "STALE_QUOTE_MIN": "30", "SPECIAL_DATA_SOURCE": "mt5",
                   "EA_BRIDGE_ENABLED": "false", "ATR_PERIOD": "14", "GROUP_ALERTS": "new,exit,trail,weakened,held",
                   "GROUP_SELL_ALERTS": "true"})

import json  # noqa: E402
import random  # noqa: E402
import tempfile  # noqa: E402
import traceback  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402
from pathlib import Path  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from premarket_scanner import config, filters, level_notice, mt5_source, special, special_watch  # noqa: E402
from premarket_scanner import telegram_notify as tg  # noqa: E402

ET = ZoneInfo("America/New_York")
BKK = ZoneInfo("Asia/Bangkok")
SYM = "XAUUSD"
FOOT = "แจ้งเฉพาะคุณ ไม่ส่งเข้ากลุ่ม"
FOOT_EN = "To the owner only, not the groups"
SCALE = float(os.environ.get("LEVEL_CHECK_SCALE", "1"))
problems: list[str] = []
checked = 0


def expect(label: str, got, want) -> None:
    global checked
    checked += 1
    if got != want and len(problems) < 60:
        problems.append(f"{label}: got {got!r}, expected {want!r}")


class World:
    """The watch with its own data folder, fed quotes by hand; Telegram is a list."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        self.state_path = folder / "state.json"
        self.rows: dict = {}
        self.hold: str | None = None
        self.sent: list[tuple[str, str]] = []

    def wire(self) -> None:
        config.DATA_DIR, config.OUTPUT_DIR = self.folder / "data", self.folder / "output"
        tg.extra_chat_ids = lambda: ["a group"]
        tg.send_message = lambda text, admin_only=False, extras_only=False, reply_markup=None: self.sent.append(
            (text, "owner" if admin_only else "groups" if extras_only else "everyone")) or True
        mt5_source.fetch_rows = lambda symbols: {s: dict(self.rows[s]) for s in symbols if s in self.rows}
        special._fill_from_tradingview = lambda items: []
        special._fill_from_yahoo = lambda items, today: None
        filters.check_new_signal = lambda symbol, now: self.hold

    def check(self, now: datetime, row: dict | None, hold: str | None = None, thai: bool = True, send: bool = True):
        self.wire()
        self.rows, self.hold, self.sent = ({SYM: row} if row else {}), hold, []
        items = special.fetch_special([SYM], thai=thai)
        msgs = special_watch.run_watch(now=now, send=send, items=items, state_path=self.state_path, thai=thai)
        return items[0], msgs

    def notes(self) -> list[str]:
        return [t for t, _ in self.sent if t.startswith("👀 ")]

    def state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except OSError:
            return {}

    def levels(self) -> dict:
        return level_notice.load(self.folder / "level_notices.json")


class Day:
    """Yesterday's levels fixed, today's range following the price."""

    def __init__(self, y_low: float, y_high: float, y_close: float, sma: float, atr: float | None, adx: float | None,
                 day_low: float, day_high: float) -> None:
        self.y_low, self.y_high, self.y_close, self.sma, self.atr, self.adx = y_low, y_high, y_close, sma, atr, adx
        self.lo, self.hi = day_low, day_high

    def row(self, price: float, t: datetime, stale: bool = False) -> dict:
        self.lo, self.hi = min(self.lo, price), max(self.hi, price)
        return {"price": price, "day_high": self.hi, "day_low": self.lo, "change_pct": None,
                "yesterday_high": self.y_high, "yesterday_low": self.y_low, "yesterday_close": self.y_close,
                "sma200": self.sma, "atr": self.atr, "adx": self.adx, "currency": "USD", "digits": 2,
                "quote_time": t - timedelta(minutes=45 if stale else 0)}


def bkk(day: int, hh: int, mm: int) -> datetime:
    return datetime(2026, 12, day, hh, mm, tzinfo=BKK).astimezone(ET)


def at(hh: int, mm: int = 0, day: int = 3) -> datetime:
    """New York time on Tuesday 2026-03-03 (before the clocks change)."""
    return datetime(2026, 3, day, hh, mm, tzinfo=ET)


def sell_day(tmp: Path, name: str, **over) -> tuple[World, Day]:
    """A sell-side day: yesterday's low 4,000, high 4,100, close 4,050 under the 200-day average 4,500, ATR 32 (re-arm 8)."""
    lv = dict(y_low=4000.0, y_high=4100.0, y_close=4050.0, sma=4500.0, atr=32.0, adx=30.0, day_low=4005.0, day_high=4060.0)
    lv.update(over)
    return World(tmp / name), Day(**lv)


# 1. The evening of 2026-12-01 -------------------------------------------------------------------
def part_replay(tmp: Path) -> None:
    w = World(tmp / "replay")
    d = Day(y_low=3608.48, y_high=3704.59, y_close=3625.55, sma=4366.47345, atr=110.74928571428563, adx=35.38999465306865,
            day_low=3587.26, day_high=3677.37)
    t = bkk(1, 22, 50)
    _, msgs = w.check(t, d.row(3611.20, t))
    expect("replay 22:50 above yesterday's low: nothing", (msgs, w.sent), ([], []))
    t = bkk(1, 22, 55)
    it, msgs = w.check(t, d.row(3605.61, t))
    want = "\n".join(["👀 XAUUSD หลุด Low เมื่อวาน 3,608.48 · ตอนนี้ 3,605.61",
                      "ยังไม่ใช่สัญญาณขาย: ราคาเด้งขึ้นมาจาก Low ของวัน 3,587.26 เกิน 0.25%",
                      "ต้องลงถึง 3,596.23 หรือต่ำกว่าจึงจะเป็นสัญญาณ", FOOT])
    expect("replay 22:55: the side the rules read", (it.side, it.signal, it.below_yesterday_low, it.at_low_of_day), ("sell", False, True, False))
    expect("replay 22:55: the note", msgs, [want])
    expect("replay 22:55: to the owner only, although the groups get every alert and the sell side", w.sent, [(want, "owner")])
    lv = w.levels()
    expect("replay 22:55: the trading day", lv.get(SYM, {}).get("day"), "2026-12-01")
    expect("replay 22:55: the low is told", {k: lv.get(SYM, {}).get("low", {}).get(k) for k in ("armed", "level", "price")},
           {"armed": False, "level": 3608.48, "price": 3605.61})
    for hh, mm, p in ((23, 0, 3605.26), (23, 5, 3609.00), (23, 10, 3604.00), (23, 15, 3636.16), (23, 20, 3600.00)):
        t = bkk(1, hh, mm)
        _, msgs = w.check(t, d.row(p, t))
        expect(f"replay {hh}:{mm:02d} at {p}: not told again", (msgs, w.sent), ([], []))
    t = bkk(1, 23, 25)
    _, msgs = w.check(t, d.row(3636.18, t))                # back above by 27.70, a quarter ATR is 27.687
    expect("replay 23:25 back above by a quarter ATR: nothing yet", (msgs, w.sent), ([], []))
    expect("replay 23:25: armed again", w.levels()[SYM]["low"]["armed"], True)
    t = bkk(1, 23, 30)
    _, msgs = w.check(t, d.row(3606.00, t))
    expect("replay 23:30: down through it again is told again", [m.splitlines()[0] for m in msgs],
           ["👀 XAUUSD หลุด Low เมื่อวาน 3,608.48 · ตอนนี้ 3,606.00"])
    expect("replay 23:30: owner only", [who for _, who in w.sent], ["owner"])
    t = bkk(1, 23, 35)                                     # at the day's low: the signal itself, no note
    _, msgs = w.check(t, d.row(3595.00, t))
    expect("replay 23:35 at the day's low: a sell signal and no note", (w.state().get(SYM, {}).get("side"), w.notes()), ("sell", []))
    # the same evening in English
    w2 = World(tmp / "replay_en")
    d2 = Day(y_low=3608.48, y_high=3704.59, y_close=3625.55, sma=4366.47345, atr=110.74928571428563, adx=35.38999465306865,
             day_low=3587.26, day_high=3677.37)
    t = bkk(1, 22, 55)
    _, msgs = w2.check(t, d2.row(3605.61, t), thai=False)
    expect("replay in English", msgs, ["\n".join(["👀 XAUUSD below yesterday's low 3,608.48 · now 3,605.61",
                                                  "Not a sell signal: the price is more than 0.25% off the day's low 3,587.26",
                                                  "it needs 3,596.23 or lower to be a signal", FOOT_EN])])


# 2. What the note says ---------------------------------------------------------------------------
def note_lines(w: World, label: str) -> list[str]:
    notes = w.notes()
    expect(f"{label}: one note", len(notes), 1)
    expect(f"{label}: to the owner only", [who for t, who in w.sent if t.startswith("👀 ")], ["owner"] * len(notes))
    return notes[0].splitlines() if notes else []


def part_texts(tmp: Path) -> None:
    head_low = "👀 XAUUSD หลุด Low เมื่อวาน 4,000.00 · ตอนนี้ {}"
    head_high = "👀 XAUUSD ทะลุ High เมื่อวาน 4,100.00 · ตอนนี้ {}"

    w, d = sell_day(tmp, "other_side")
    w.check(at(10), d.row(4100.5, at(10)))
    expect("the other side", note_lines(w, "the other side"),
           [head_high.format("4,100.50"), "ยังไม่ใช่สัญญาณซื้อ: วันนี้ระบบอ่านเฉพาะฝั่งขาย เพราะราคาปิดเมื่อวาน 4,050.00 อยู่ใต้ SMA200 4,500.00", FOOT])
    w, d = sell_day(tmp, "other_side_en")
    w.check(at(10), d.row(4100.5, at(10)), thai=False)
    expect("the other side in English", note_lines(w, "the other side in English"),
           ["👀 XAUUSD above yesterday's high 4,100.00 · now 4,100.50",
            "Not a buy signal: today the bot reads the sell side only: yesterday's close 4,050.00 is below the 200-day average 4,500.00", FOOT_EN])
    w, d = sell_day(tmp, "buy_day_low", y_close=4050.0, sma=3800.0)
    w.check(at(10), d.row(3999.0, at(10)))
    expect("a buy day below yesterday's low", note_lines(w, "a buy day below yesterday's low"),
           [head_low.format("3,999.00"), "ยังไม่ใช่สัญญาณขาย: วันนี้ระบบอ่านเฉพาะฝั่งซื้อ เพราะราคาปิดเมื่อวาน 4,050.00 อยู่เหนือ SMA200 3,800.00", FOOT])

    for sides, price, head, why in (("long", 3999.0, head_low.format("3,999.00"), "ยังไม่ใช่สัญญาณขาย: ระบบเปิดเฉพาะฝั่งซื้อ (TREND_SIDES=long)"),
                                    ("short", 4101.0, head_high.format("4,101.00"), "ยังไม่ใช่สัญญาณซื้อ: ระบบเปิดเฉพาะฝั่งขาย (TREND_SIDES=short)")):
        w, d = sell_day(tmp, f"only_{sides}", **({"sma": 3800.0} if sides == "short" else {}))
        config.TREND_SIDES = sides
        try:
            w.check(at(10), d.row(price, at(10)))
        finally:
            config.TREND_SIDES = "both"
        expect(f"TREND_SIDES={sides}", note_lines(w, f"TREND_SIDES={sides}"), [head, why, FOOT])

    w, d = sell_day(tmp, "weak", adx=15.0)
    w.check(at(10), d.row(3995.0, at(10)))
    expect("a weak trend", note_lines(w, "a weak trend"),
           [head_low.format("3,995.00"), "ยังไม่ใช่สัญญาณขาย: ADX รายวัน 15.0 ต่ำกว่า 20 แนวโน้มยังไม่แรงพอ การหลุดในตลาดแกว่งตัวมักหลอก จึงไม่เข้า", FOOT])
    w, d = sell_day(tmp, "weak_en", adx=15.0)
    w.check(at(10), d.row(3995.0, at(10)), thai=False)
    expect("a weak trend in English", note_lines(w, "a weak trend in English")[1], "Not a sell signal: daily ADX 15.0 is below 20")
    w, d = sell_day(tmp, "no_adx", adx=None)
    w.check(at(10), d.row(3995.0, at(10)))
    expect("no ADX", note_lines(w, "no ADX")[1:2], ["ยังไม่ใช่สัญญาณขาย: แหล่งข้อมูลนี้ไม่มีค่า ADX จึงยืนยันความแรงของแนวโน้มไม่ได้ (ต้องการ ADX ≥ 20)"])
    w, d = sell_day(tmp, "no_side", sma=4050.0)
    w.check(at(10), d.row(3995.0, at(10)))
    expect("no side", note_lines(w, "no side")[1:2], ["ยังไม่ใช่สัญญาณขาย: ราคาปิดเมื่อวาน 4,050.00 เท่ากับ SMA200 4,050.00 พอดี จึงยังไม่เลือกฝั่ง"])

    # a signal being followed: signal at 3,999, back above by 9 (re-armed), down through it again
    w, d = sell_day(tmp, "tracking")
    w.check(at(10), d.row(3999.0, at(10)))
    expect("tracking: the signal", (w.state().get(SYM, {}).get("status"), w.notes()), ("active", []))
    w.check(at(10, 5), d.row(4009.0, at(10, 5)))
    expect("tracking: back above by 9, no note", w.notes(), [])
    w.check(at(10, 10), d.row(3998.0, at(10, 10)))
    expect("tracking", note_lines(w, "tracking"),
           [head_low.format("3,998.00"), "ยังไม่ใช่สัญญาณขาย: กำลังติดตามสัญญาณ #1 ที่เปิดอยู่ จึงไม่ออกสัญญาณใหม่", FOOT])
    w.check(at(10, 15), d.row(4100.5, at(10, 15)))      # through yesterday's high while following the sell (its stop goes too)
    expect("tracking, the other side: the side comes first", note_lines(w, "tracking, the other side")[1:2],
           ["ยังไม่ใช่สัญญาณซื้อ: วันนี้ระบบอ่านเฉพาะฝั่งขาย เพราะราคาปิดเมื่อวาน 4,050.00 อยู่ใต้ SMA200 4,500.00"])
    w, d = sell_day(tmp, "tracking_en")
    for i, p in enumerate((3999.0, 4009.0, 3998.0)):
        w.check(at(10, 5 * i), d.row(p, at(10, 5 * i)), thai=False)
    expect("tracking in English", note_lines(w, "tracking in English")[1], "Not a sell signal: a signal on this symbol is still being followed")

    # today's signal already out: signal at 3,999, stopped at 4,031, down through yesterday's low again at the day's low
    w, d = sell_day(tmp, "already")
    w.check(at(10), d.row(3999.0, at(10)))
    w.check(at(10, 5), d.row(4031.0, at(10, 5)))
    expect("already: stopped", w.state().get(SYM, {}).get("status"), "stopped")
    w.check(at(10, 10), d.row(3999.5, at(10, 10)))
    expect("today's signal already out", note_lines(w, "today's signal already out"),
           [head_low.format("3,999.50"), "ยังไม่ใช่สัญญาณขาย: วันนี้ออกสัญญาณของสัญลักษณ์นี้ไปแล้ว (วันละ 1 สัญญาณ)", FOOT])

    # held by the filter: the first ⏸ is the message; after a re-arm the next cross gets a note with the filter's reason
    w, d = sell_day(tmp, "held")
    _, msgs = w.check(at(10), d.row(3999.0, at(10)), hold="ตัวกรองทดสอบ")
    expect("held: the ⏸ note and no level note", (len(msgs), msgs[0][:1] if msgs else None, w.notes()), (1, "⏸", []))
    w.check(at(10, 5), d.row(4010.0, at(10, 5)), hold="ตัวกรองทดสอบ")
    _, msgs = w.check(at(10, 10), d.row(3998.0, at(10, 10)), hold="ตัวกรองทดสอบ")
    expect("held after its ⏸", note_lines(w, "held after its ⏸"),
           [head_low.format("3,998.00"), "ยังไม่ใช่สัญญาณขาย: ครบทุกเงื่อนไข แต่ตัวกรองให้รอ: ตัวกรองทดสอบ", FOOT])
    expect("held after its ⏸: no second ⏸", [m[:1] for m in msgs], ["👀"])

    # not at the low while the filter would hold it too
    w, d = sell_day(tmp, "filter_line", day_low=3980.0)
    w.check(at(10), d.row(3995.0, at(10)), hold="อยู่ในช่วงข่าวทดสอบ")
    expect("not at the low, filter line", note_lines(w, "not at the low, filter line"),
           [head_low.format("3,995.00"), "ยังไม่ใช่สัญญาณขาย: ราคาเด้งขึ้นมาจาก Low ของวัน 3,980.00 เกิน 0.25%",
            "ต้องลงถึง 3,989.95 หรือต่ำกว่าจึงจะเป็นสัญญาณ", "และตอนนี้ยังติดตัวกรอง: อยู่ในช่วงข่าวทดสอบ", FOOT])
    w, d = sell_day(tmp, "filter_line_en", day_low=3980.0)
    w.check(at(10), d.row(3995.0, at(10)), hold="news", thai=False)
    expect("not at the low, filter line in English", note_lines(w, "not at the low, filter line in English")[1:4],
           ["Not a sell signal: the price is more than 0.25% off the day's low 3,980.00", "it needs 3,989.95 or lower to be a signal",
            "and the filter would hold it now: news"])

    # the buy side, upside down
    w, d = sell_day(tmp, "buy_side", sma=3800.0, day_high=4120.0)
    w.check(at(10), d.row(4101.0, at(10)))
    expect("the buy side", note_lines(w, "the buy side"),
           [head_high.format("4,101.00"), "ยังไม่ใช่สัญญาณซื้อ: ราคาถอยลงมาจาก High ของวัน 4,120.00 เกิน 0.25%",
            "ต้องขึ้นถึง 4,109.70 หรือสูงกว่าจึงจะเป็นสัญญาณ", FOOT])


# 3. When there is no note ------------------------------------------------------------------------
def part_silence(tmp: Path) -> None:
    w, d = sell_day(tmp, "signal_at_cross")
    w.check(at(10), d.row(4003.0, at(10)))
    _, msgs = w.check(at(10, 5), d.row(3999.0, at(10, 5)))
    expect("a new signal at the cross: the signal, no note", (len(msgs), w.state().get(SYM, {}).get("side"), w.notes()), (1, "sell", []))
    low = w.levels().get(SYM, {}).get("low", {})
    expect("a new signal at the cross: the level counts as told", (low.get("armed"), low.get("told_by")), (False, "signal"))
    w.check(at(10, 10), d.row(3997.0, at(10, 10)))
    expect("after the signal, lower: no note", w.notes(), [])

    # from here the day's low is 3,950: a price under yesterday's low is not at the day's low, so no signal
    w, d = sell_day(tmp, "stale", day_low=3950.0)
    _, msgs = w.check(at(10), d.row(3995.0, at(10), stale=True))
    expect("a stale quote: nothing, and nothing kept", (msgs, w.levels().get(SYM)), ([], None))
    w.check(at(10, 5), d.row(3995.0, at(10, 5)))
    expect("then a fresh one: told", len(w.notes()), 1)

    w, d = sell_day(tmp, "no_quote")
    _, msgs = w.check(at(10), None)
    expect("no quote: nothing", (msgs, w.levels().get(SYM)), ([], None))

    w, d = sell_day(tmp, "on_level", day_low=3950.0)
    for i, p in enumerate((4000.0, 4100.0)):
        _, msgs = w.check(at(10, 5 * i), d.row(p, at(10, 5 * i)))
        expect(f"exactly on the level {p}: no note", msgs, [])
    w.check(at(10, 10), d.row(4000.0 - 1 / 64, at(10, 10)))
    expect("a sixty-fourth below the level: told", len(w.notes()), 1)
    w.check(at(10, 15), d.row(4000.0 + 8.0 - 1 / 64, at(10, 15)))
    w.check(at(10, 20), d.row(3999.0, at(10, 20)))
    expect("back above by a sixty-fourth less than a quarter ATR: not armed", w.notes(), [])
    w.check(at(10, 25), d.row(4008.0, at(10, 25)))
    w.check(at(10, 30), d.row(3999.0, at(10, 30)))
    expect("back above by exactly a quarter ATR: armed", len(w.notes()), 1)
    w.check(at(10, 35), d.row(4100.0 + 1 / 64, at(10, 35)))
    expect("a sixty-fourth above yesterday's high: told", [n.splitlines()[0] for n in w.notes()], ["👀 XAUUSD ทะลุ High เมื่อวาน 4,100.00 · ตอนนี้ 4,100.02"])

    w, d = sell_day(tmp, "switched_off", day_low=3950.0)
    config.LEVEL_NOTICE = False
    try:
        _, msgs = w.check(at(10), d.row(3995.0, at(10)))
    finally:
        config.LEVEL_NOTICE = True
    expect("LEVEL_NOTICE=false: no note and no file", (msgs, (w.folder / "level_notices.json").exists()), ([], False))

    w, d = sell_day(tmp, "no_send", day_low=3950.0)
    _, msgs = w.check(at(10), d.row(3995.0, at(10)), send=False)
    expect("a check that does not send: the note is returned, nothing sent", (len(msgs), w.sent), (1, []))
    _, msgs = w.check(at(10, 5), d.row(3995.0, at(10, 5)))
    expect("and is not told again by the next check", (msgs, w.sent), ([], []))


# 4. Days and levels ------------------------------------------------------------------------------
def part_days(tmp: Path) -> None:
    for when, want in ((datetime(2026, 12, 1, 16, 59, tzinfo=ET), "2026-12-01"), (datetime(2026, 12, 1, 17, 0, tzinfo=ET), "2026-12-02"),
                       (datetime(2026, 12, 2, 4, 59, tzinfo=BKK), "2026-12-01"), (datetime(2026, 12, 2, 5, 0, tzinfo=BKK), "2026-12-02"),
                       (datetime(2026, 7, 1, 16, 59, tzinfo=ET), "2026-07-01"), (datetime(2026, 7, 1, 17, 0, tzinfo=ET), "2026-07-02"),
                       (datetime(2026, 7, 2, 3, 59, tzinfo=BKK), "2026-07-01"), (datetime(2026, 7, 2, 4, 0, tzinfo=BKK), "2026-07-02")):
        expect(f"trading day of {when.isoformat()}", level_notice.trading_day(when), want)

    w, d = sell_day(tmp, "new_day", day_low=3950.0)
    w.check(at(16), d.row(3995.0, at(16)))
    expect("new day: told", len(w.notes()), 1)
    w.check(at(16, 55), d.row(3994.0, at(16, 55)))
    expect("16:55 New York, same trading day: not again", w.notes(), [])
    w.check(at(17, 5), d.row(3994.0, at(17, 5)))
    expect("17:05 New York, a new trading day: told again", len(w.notes()), 1)
    expect("17:05: the new day is kept", w.levels()[SYM]["day"], "2026-03-04")

    w, d = sell_day(tmp, "moved", day_low=3950.0)
    w.check(at(10), d.row(3995.0, at(10)))
    expect("moved: told", len(w.notes()), 1)
    for i, lvl in enumerate((4000.15, 4003.15)):              # another source: within 0.1 ATR (3.2) of the level told
        d.y_low = lvl
        w.check(at(10, 5 + 5 * i), d.row(3995.0, at(10, 5 + 5 * i)))
        expect(f"the level read as {lvl}: not again", w.notes(), [])
    d.y_low = 4003.25                                         # 3.25 from the level told: a new level
    w.check(at(10, 15), d.row(3995.0, at(10, 15)))
    expect("a level 3.25 away from the one told is new: told", [n.splitlines()[0] for n in w.notes()],
           ["👀 XAUUSD หลุด Low เมื่อวาน 4,003.25 · ตอนนี้ 3,995.00"])

    w, d = sell_day(tmp, "moved_exact", atr=40.0, day_low=3950.0)   # 0.1 ATR = 4.00 exactly
    w.check(at(10), d.row(3995.0, at(10)))
    d.y_low = 4004.0
    w.check(at(10, 5), d.row(3995.0, at(10, 5)))
    expect("a level exactly 0.1 ATR from the one told is the same level", w.notes(), [])
    d.y_low = 4004.015625
    w.check(at(10, 10), d.row(3995.0, at(10, 10)))
    expect("a sixty-fourth more is a new level", len(w.notes()), 1)

    w, d = sell_day(tmp, "no_atr", atr=None, day_low=3950.0)  # no ATR: a quarter of 1% of the level (10.00 on 4,000)
    w.check(at(10), d.row(3995.0, at(10)))
    w.check(at(10, 5), d.row(4009.984375, at(10, 5)))
    w.check(at(10, 10), d.row(3995.0, at(10, 10)))
    expect("no ATR: back above by 9.98 is not enough", len(w.notes()), 0)
    w.check(at(10, 15), d.row(4010.0, at(10, 15)))
    w.check(at(10, 20), d.row(3995.0, at(10, 20)))
    expect("no ATR: back above by 10 is", len(w.notes()), 1)


# 5. Random markets against a model ---------------------------------------------------------------
class Model:
    """What the notes should be, written again here from the rules in level_notice's docstring."""

    def __init__(self) -> None:
        self.day = None
        self.st: dict[str, dict] = {}
        self.told = self.rearmed = 0

    def step(self, now: datetime, price: float, y_low: float | None, y_high: float | None, atr: float | None, told: bool) -> list[tuple]:
        day = (now.astimezone(ET) + timedelta(hours=7)).date()
        if day != self.day:
            self.day, self.st = day, {}
        out = []
        for kind, level in (("low", y_low), ("high", y_high)):
            if level is None:
                continue
            unit = atr if atr and atr > 0 else abs(level) * 0.01
            s = self.st.get(kind)
            if s is None or abs(s["level"] - level) > 0.1 * unit:
                s = {"armed": True, "level": level}
            through = price < level if kind == "low" else price > level
            if s["armed"]:
                s["level"] = level
                if through:
                    s["armed"] = False
                    if told:
                        self.told += 1
                    else:
                        out.append((kind, level, price))
            elif (price - level if kind == "low" else level - price) >= 0.25 * unit:
                s["armed"] = True
                self.rearmed += 1
            self.st[kind] = s
        return out


def q(v: float) -> float:
    return round(v * 64) / 64


def part_random(tmp: Path) -> dict:
    rng = random.Random(20261201)
    counts = {"checks": 0, "notes": 0, "told": 0, "silent_through": 0, "rearmed": 0, "days": 0}
    bad: list[str] = []
    for n in range(max(10, int(160 * SCALE))):
        w = World(tmp / f"r{n}")
        model = Model()
        sides = rng.choice(["both", "both", "long", "short"])
        t = datetime(2026, 3, 2, 18, 0, tzinfo=ET) + timedelta(minutes=5 * rng.randrange(0, 100))
        atr = rng.choice([24.0, 32.0, 40.0, None])
        gap = 0.25 * atr if atr else None
        price = q(4096 + rng.uniform(-40, 40))
        y_low, y_high = q(price - rng.uniform(0, 30)), q(price + rng.uniform(0, 30))
        y_close = q(price + rng.uniform(-10, 10))
        sma = q(price + rng.choice([1, -1, 1, -1, 0]) * rng.uniform(30, 300)) if rng.random() < 0.95 else y_close
        adx = rng.choice([30.0, 35.0, 15.0, None])
        lo = hi = price
        day = level_notice.trading_day(t)
        drift = rng.choice([1, -1, 0]) * 0.1 * (atr or 30)
        for _ in range(90):
            t += timedelta(minutes=rng.choice([5, 5, 5, 10, 15, 30, 60, 240]))
            while t.weekday() == 5:
                t += timedelta(hours=6)
            if level_notice.trading_day(t) != day:              # the daily bar turns at 17:00 New York
                y_high, y_low, y_close, day, lo, hi = hi, lo, price, level_notice.trading_day(t), None, None
                counts["days"] += 1
                if rng.random() < 0.3:
                    drift = rng.choice([1, -1, 0]) * 0.1 * (atr or 30)
                if rng.random() < 0.1:
                    adx = rng.choice([30.0, 15.0, None])
            if rng.random() < 0.03:                             # another source: the level read a little or a lot differently
                y_low = q(y_low + rng.choice([-1, 1]) * rng.choice([0.5, 2.0, 5.0, 12.0]))
            r = rng.random()
            ul, uh = atr or abs(y_low) * 0.01, atr or abs(y_high) * 0.01
            if r < 0.10:
                price = rng.choice([y_low, y_high])
            elif r < 0.20:
                price = rng.choice([y_low, y_high]) + rng.choice([-1, 1]) / 64
            elif r < 0.30:
                price = rng.choice([y_low + 0.25 * ul, y_low + 0.25 * ul - 1 / 64, y_high - 0.25 * uh, y_high - 0.25 * uh + 1 / 64])
            else:
                price = q(price + drift + rng.gauss(0, 0.15 * (atr or 30)))
            price = max(200.0, price)
            lo = price if lo is None else min(lo, price)
            hi = price if hi is None else max(hi, price)
            stale, missing = rng.random() < 0.04, rng.random() < 0.03
            hold = "ตัวกรองทดสอบ" if rng.random() < 0.08 else None
            row = None if missing else {"price": price, "day_high": hi, "day_low": lo, "change_pct": None, "yesterday_high": y_high,
                                        "yesterday_low": y_low, "yesterday_close": y_close, "sma200": sma, "atr": atr, "adx": adx,
                                        "currency": "USD", "digits": 2, "quote_time": t - timedelta(minutes=45 if stale else 0)}
            config.TREND_SIDES = sides
            try:
                _, msgs = w.check(t, row, hold)
            finally:
                config.TREND_SIDES = "both"
            counts["checks"] += 1
            stamp = t.isoformat(timespec="seconds")
            st = w.state()
            told = st.get(SYM, {}).get("triggered_at") == stamp or st.get(f"hold:{SYM}", {}).get("at") == stamp
            want = [] if (missing or stale) else model.step(t, price, y_low, y_high, atr, told)
            heads =[f"👀 XAUUSD {'หลุด Low' if k == 'low' else 'ทะลุ High'} เมื่อวาน {level_notice.px(lv)} · ตอนนี้ {level_notice.px(p)}" for k, lv, p in want]
            got = [m for m in msgs if m.startswith("👀 ")]
            where = f"market {n} ({sides}) at {t:%m-%d %H:%M} price {price}"
            if [g.splitlines()[0] for g in got] != heads:
                bad.append(f"{where}: notes {[g.splitlines()[0] for g in got]} / expected {heads}")
            if [t_ for t_, _ in w.sent if t_.startswith("👀 ")] != got:
                bad.append(f"{where}: the notes sent are not the notes returned")
            if any(who != "owner" for t_, who in w.sent if t_.startswith("👀 ")):
                bad.append(f"{where}: a note went beyond the owner: {w.sent}")
            for g, (k, _, _) in zip(got, want):
                lines = g.splitlines()
                if not lines[1].startswith("ยังไม่ใช่สัญญาณขาย: " if k == "low" else "ยังไม่ใช่สัญญาณซื้อ: ") or lines[-1] != FOOT:
                    bad.append(f"{where}: {lines!r}")
            if msgs[:len(msgs) - len(got)] and any(m.startswith("👀 ") for m in msgs[:len(msgs) - len(got)]):
                bad.append(f"{where}: a note before an alert")
            counts["notes"] += len(got)
            if not (missing or stale) and (price < y_low or price > y_high) and not want:
                counts["silent_through"] += 1
        counts["told"] += model.told
        counts["rearmed"] += model.rearmed
    global checked
    checked += 1
    if bad:
        problems.append(f"random markets: {len(bad)} differ, e.g. {bad[0]}")
    for k in ("notes", "told", "silent_through", "rearmed", "days"):
        checked += 1
        if counts[k] < (5 if SCALE < 1 else 20):
            problems.append(f"random markets: too few cases of {k} ({counts[k]}) for the check to mean much")
    return counts


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        summary = {}
        for name, part in (("replay", part_replay), ("texts", part_texts), ("silence", part_silence), ("days", part_days), ("random", part_random)):
            before = checked
            try:
                summary[name] = part(tmp / name)
            except Exception:  # noqa: BLE001 - a part that breaks is a finding, the others still run
                problems.append(f"{name}: stopped with {traceback.format_exc(limit=3)}")
            print(f"{name}: {checked - before} checks" + (f" {summary[name]}" if isinstance(summary.get(name), dict) else ""))
    print(f"\n{checked} checks, {len(problems)} problem(s)")
    for p in problems:
        print(" -", p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
