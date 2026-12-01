#!/usr/bin/env python
"""Checks the analysis card (premarket_scanner/market_card.py).

    python check_market_card.py

1. Its indicators against the rule lab's (rule_lang.py), which were themselves checked against
   plain loops and against Vembit's backtests: the same bars must give the same numbers.
2. The reading of made-up markets whose answer is plain: a steady rise, a steady fall, a market
   going nowhere; which levels become resistance and support and what the two scenarios say; a
   bar still forming; a quote that is hours old; a feed that does not move; too few bars.
3. The Telegram text of those cards.
4. The way to the screen: the dashboard's own steps (MT5's broker-clock bars to UTC, the bar still
   forming, the quote, the day bars, the cache, a closed terminal) on a stand-in for the terminal,
   the card as JSON a browser can read, and the Telegram command and menu button.

Nothing here reads MT5 or sends a message. Exit code 1 when anything differs.
"""
from __future__ import annotations

import json
import logging
import math
import random
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

import rule_lang
from premarket_scanner import config, market_card

ROOT = Path(__file__).parent
problems: list[str] = []
checked = 0


def expect(label: str, got, want, tol: float = 1e-9) -> None:
    global checked
    checked += 1
    if isinstance(want, float) and isinstance(got, (int, float, np.floating)):
        ok = math.isclose(float(got), want, rel_tol=tol, abs_tol=tol)
    else:
        ok = got == want
    if not ok:
        problems.append(f"{label}: got {got!r}, expected {want!r}")


def bars_from(closes: list[float], spread: float = 0.5, start: datetime = datetime(2026, 3, 2, 0, 0), minutes: int = 15) -> pd.DataFrame:
    """Bars around given closes: each opens at the close before it and reaches ``spread`` beyond both."""
    rows, before = [], closes[0]
    for c in closes:
        rows.append((before, max(before, c) + spread, min(before, c) - spread, c))
        before = c
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"],
                        index=pd.date_range(start, periods=len(closes), freq=f"{minutes}min"))


RISE = bars_from([2000.0 + k for k in range(600)], spread=0.3)


def after(bars: pd.DataFrame, minutes: float = 1.0, bar: int = 15) -> datetime:
    """A moment ``minutes`` after the last bar of ``bars`` closed."""
    return bars.index[-1].to_pydatetime().replace(tzinfo=timezone.utc) + timedelta(minutes=bar + minutes)


def check_indicators() -> str:
    path = ROOT / "output" / "bars_vol_XAUUSD_M15.csv"
    if path.exists():
        bars, source = pd.read_csv(path, index_col=0, parse_dates=True).tail(3000), "saved gold M15 bars"
    else:
        rnd, price, closes = random.Random(5), 2000.0, []
        for _ in range(1500):
            price += rnd.uniform(-3, 3)
            closes.append(price)
        bars, source = bars_from(closes, spread=1.0), "made-up bars"
    ind = market_card.indicators(bars)
    frame = rule_lang.Frame(bars, "UTC")
    lab = {"ema20": "ema(20)", "ema50": "ema(50)", "ema200": "ema(200)", "rsi": "rsi(14)", "atr": "atr(14)", "macd": "macd(12,26,9)",
           "macd_signal": "macd_signal(12,26,9)", "macd_hist": "macd_hist(12,26,9)", "bb_upper": "bb_upper(20,2)",
           "bb_mid": "bb_mid(20,2)", "bb_lower": "bb_lower(20,2)", "adx": "adx(14)", "plus_di": "plus_di(14)", "minus_di": "minus_di(14)"}
    for key, text in lab.items():
        theirs = frame.series(rule_lang.parse(f"{text} > 0").conditions[0].left)
        same = np.allclose(ind[key][300:], theirs[300:], rtol=1e-12, atol=1e-9, equal_nan=True)
        expect(f"{key} is the rule lab's {text}", bool(same), True)
    return source


def check_readings() -> None:
    # 600 bars climbing 1.00 a bar, each reaching 0.30 beyond its open and close: a bar spans 1.60. The
    # averages trail the price by half their length (EMA 20 by 9.5, EMA 50 by 24.5, EMA 200 by 99.5), RSI
    # is 100, and MACD has stopped pulling away from its signal line, so that one indicator sits out
    rise = RISE
    card = market_card.build(rise, symbol="TEST", timeframe="M15", now=after(rise))
    expect("a steady rise: readable", card["ok"], True)
    expect("a steady rise: trend, bias, votes", (card["trend"], card["bias"], card["bull"], card["bear"], card["votes_total"]), ("up_strong", "bull", 4, 0, 5))
    expect("a steady rise: the indicator that sits out", [v["name"] for v in card["votes"] if v["vote"] == 0], ["MACD เทียบเส้นสัญญาณ"])
    expect("a steady rise: the price is the last close", card["price"], 2599.0)
    expect("a steady rise: ATR is the span of a bar", card["atr"], 1.6, tol=1e-6)
    def ema_by_loop(n: int) -> float:
        value, a = 2000.0, 2.0 / (n + 1)
        for k in range(1, 600):
            value = a * (2000.0 + k) + (1 - a) * value
        return value

    expect("a steady rise: the averages", (card["ema20"], card["ema50"], card["ema200"]), (ema_by_loop(20), ema_by_loop(50), ema_by_loop(200)))
    # 9.5 and 24.5 behind the price; EMA 200 would end 99.5 behind, and after 600 bars is still a quarter point short of that
    expect("... trail the price by half their length", (round(card["ema20"], 3), round(card["ema50"], 3), 99.0 < 2599.0 - card["ema200"] < 99.5), (2589.5, 2574.5, True))
    expect("a steady rise: volatility as usual", card["volatility"], "normal")
    # above 2,599: the 20-bar high 2,599.30 is nearer than a quarter of an ATR (0.40) and is passed over
    expect("a steady rise: resistance", [(r["name"], r["value"]) for r in card["resistance"]], [("เลขกลม 2,600.00", 2600.0), ("เลขกลม 2,650.00", 2650.0)])
    # below: the 20-bar low (bar 580 opened at 2,579 and reached 0.30 under it), then EMA 50
    expect("a steady rise: support", [(s["name"], round(s["value"], 4)) for s in card["support"]], [("ต่ำสุด 20 แท่ง", 2578.7), ("EMA 50", 2574.5)])
    up, down = card["up"], card["down"]
    expect("the way up: break the first resistance, next the second, off below the first support",
           (up["trigger"]["value"], up["target"]["value"], up["cancel"]["value"]), (2600.0, 2650.0, 2578.7))
    expect("the way up: 50 to go for 21.3 of room", (up["reach"], round(up["room"], 6), round(up["ratio"], 6)), (50.0, 21.3, round(50 / 21.3, 6)))
    expect("the way down mirrors it", (down["trigger"]["value"], round(down["target"]["value"], 4), down["cancel"]["value"]), (2578.7, 2574.5, 2600.0))
    expect("distances are measured from the price", (card["resistance"][0]["away"], round(card["support"][0]["away_atr"], 6)), (1.0, 12.6875))

    fall = bars_from([2600.0 - k for k in range(600)], spread=0.3)
    card = market_card.build(fall, symbol="TEST", timeframe="M15", now=after(fall))
    expect("a steady fall", (card["trend"], card["bias"], card["bull"], card["bear"]), ("down_strong", "bear", 0, 4))

    # going nowhere: closes alternate around 2,000, so the averages sit on the price and nothing leads
    flat = bars_from([2000.0 + (0.4 if k % 2 else -0.4) for k in range(600)])
    card = market_card.build(flat, symbol="TEST", timeframe="M15", now=after(flat))
    expect("a market going nowhere", (card["trend"], card["bias"], card["bull"], card["bear"]), ("side", "neutral", 0, 0))
    expect("... has no directional movement to speak of", round(card["adx"], 6), 0.0)

    # 300 bars down 1.00 each, then 7 up 3.00 each: momentum has turned (RSI, MACD), the averages have not
    # (EMA 20 still under EMA 50) and the price is back at EMA 50. Two up, one down, one out: not enough for a side
    turn = bars_from([3000.0 - k for k in range(300)] + [2701.0 + 3 * (k + 1) for k in range(7)], spread=0.3)
    card = market_card.build(turn, symbol="TEST", timeframe="M15", now=after(turn))
    expect("a turn that is not confirmed", ([v["vote"] for v in card["votes"]], card["bull"], card["bear"], card["bias"]), ([0, -1, 1, 1], 2, 1, "neutral"))

    # daily bars add the two latest days' extremes; one a hair from another level is merged with it
    daily = pd.DataFrame({"open": [2500.0, 2560.0], "high": [2612.0, 2606.5], "low": [2490.0, 2575.0], "close": [2560.0, 2599.0]},
                         index=pd.to_datetime(["2026-03-06", "2026-03-09"]))
    card = market_card.build(rise, daily, symbol="TEST", timeframe="M15", now=after(rise))
    expect("levels from the day bars", [(r["name"], r["value"]) for r in card["resistance"]],
           [("เลขกลม 2,600.00", 2600.0), ("สูงสุดวันล่าสุด (09/03)", 2606.5)])
    expect("... and below", [(s["name"], round(s["value"], 4)) for s in card["support"]], [("ต่ำสุด 20 แท่ง", 2578.7), ("ต่ำสุดวันล่าสุด (09/03)", 2575.0)])
    near = daily.copy()
    near.loc[pd.Timestamp("2026-03-09"), "high"] = 2600.2            # 0.2 from the round number: less than 0.15 ATR (0.24)
    card = market_card.build(rise, near, symbol="TEST", timeframe="M15", now=after(rise))
    expect("two levels at one place count once", (card["resistance"][0]["name"], card["resistance"][1]["value"]),
           ("เลขกลม 2,600.00 / สูงสุดวันล่าสุด (09/03)", 2612.0))
    # a live quote moves the reference: at 2,600.9 the round 2,600 is behind, not ahead
    card = market_card.build(rise, daily, symbol="TEST", timeframe="M15", now=after(rise), price=2600.9, last_tick=after(rise, 0.5))
    expect("levels follow the quote", (card["price"], card["resistance"][0]["value"], card["support"][0]["value"]), (2600.9, 2606.5, 2600.0))


def check_guards() -> None:
    rise = RISE
    # the last bar opened 5 minutes ago: it is still forming and must not be read
    mid_bar = rise.index[-1].to_pydatetime().replace(tzinfo=timezone.utc) + timedelta(minutes=5)
    card = market_card.build(rise, symbol="TEST", timeframe="M15", now=mid_bar)
    expect("a forming bar is left out", (card["bars"], card["close"], card["market_open"]), (599, 2598.0, True))
    expect("... the same bars, a minute after it closed", market_card.build(rise, symbol="TEST", timeframe="M15", now=after(rise))["bars"], 600)
    # no quote: fresh while a new bar could still be forming, stale after that
    card = market_card.build(rise, symbol="TEST", timeframe="M15", now=after(rise, config.STALE_QUOTE_MIN + 14))
    expect("without a quote: fresh for a bar and the stale limit", card["market_open"], True)
    card = market_card.build(rise, symbol="TEST", timeframe="M15", now=after(rise, config.STALE_QUOTE_MIN + 16))
    expect("... stale after it", (card["market_open"], card["ok"]), (False, True))
    # with a quote, the newer of the quote and the last bar decides, and the limit is the stale limit alone
    now = after(rise, 40)
    card = market_card.build(rise, symbol="TEST", timeframe="M15", now=now, last_tick=now - timedelta(minutes=config.STALE_QUOTE_MIN + 1))
    expect("a quote older than the limit", (card["market_open"], round(card["age_min"])), (False, config.STALE_QUOTE_MIN + 1))
    now = after(rise, 5)
    card = market_card.build(rise, symbol="TEST", timeframe="M15", now=now, last_tick=now - timedelta(seconds=20))
    expect("a quote from seconds ago", (card["market_open"], round(card["age_min"], 3)), (True, round(20 / 60, 3)))
    weekend = market_card.build(rise, symbol="TEST", timeframe="M15", now=after(rise, 34 * 60))
    expect("a weekend later", (weekend["market_open"], round(weekend["age_min"])), (False, 34 * 60))
    # a feed that does not move: the last 30 bars have no range at all
    stuck = rise.copy()
    stuck.iloc[-30:, :] = 2599.0
    card = market_card.build(stuck, symbol="TEST", timeframe="M15", now=after(stuck))
    expect("bars that do not move are not read", (card["ok"], "ไม่ขยับ" in card["reason"], "trend" in card), (False, True, False))
    half = rise.copy()
    half.iloc[-10:, :] = 2599.0                                     # a third of the last 30: a quiet spell, still read
    expect("a short quiet spell is read", market_card.build(half, symbol="TEST", timeframe="M15", now=after(half))["ok"], True)
    few = bars_from([2000.0 + k for k in range(40)])
    card = market_card.build(few, symbol="TEST", timeframe="M15", now=after(few))
    expect("too few bars", (card["ok"], "ไม่พอ" in card["reason"]), (False, True))
    some = bars_from([2000.0 + k for k in range(300)])
    card = market_card.build(some, symbol="TEST", timeframe="M15", now=after(some))
    expect("under 400 bars EMA 200 is left out of the count", (card["ok"], card["ema200"], card["votes_total"], card["bias"]), (True, None, 4, "bull"))
    expect("no bars at all", market_card.build(rise.iloc[:0], symbol="TEST", timeframe="M15")["ok"], False)
    # hourly bars stamped in another zone are brought to UTC before the forming-bar test
    zoned = bars_from([2000.0 + k for k in range(600)], minutes=60).tz_localize("Asia/Bangkok")
    later = zoned.index[-1].tz_convert("UTC").to_pydatetime() + timedelta(minutes=61)
    expect("bars with a time zone", market_card.build(zoned, symbol="TEST", timeframe="H1", now=later)["bars"], 600)
    expect("round numbers by price size", [market_card._round_step(p) for p in (3650.0, 59000.0, 1.09, 43.7)], [50.0, 500.0, 0.05, 0.5], tol=1e-12)


def check_text() -> None:
    rise = RISE
    card = market_card.build(rise, symbol="XAUUSD", timeframe="M15", now=after(rise), name="ทองคำ")
    card["context"] = {"rule": {"code": "downtrend", "label": "แนวโน้มใหญ่ไม่ใช่ขาขึ้น", "reason": "ราคาปิดเมื่อวานอยู่ใต้ SMA200", "at": "2026-03-09T10:00:00+07:00"},
                       "held": None, "news": {"title": "CPI m/m", "time": "2026-03-11T12:30:00+00:00", "in_min": 600.0}}
    text = market_card.format_th(card)
    for part in ("การ์ดวิเคราะห์ ทองคำ (XAUUSD) · M15", "ราคา 2,599.00", "แนวโน้ม: ขาขึ้นแรง (ADX 100)", "ATR 1.60 = 0.06% ของราคา", "ตัวชี้วัดชี้ขึ้น 4 จาก 5",
                 "⬆️ ทางขึ้น: ถ้าแท่ง M15 ปิดเหนือ 2,600.00 (เลขกลม 2,600.00, ห่าง 1.00 = 0.6 ATR) ระดับถัดไป 2,650.00",
                 "ยกเลิกเมื่อกลับลงใต้ 2,578.70", "⬇️ ทางลง: ถ้าแท่ง M15 ปิดใต้ 2,578.70", "ยกเลิกเมื่อกลับขึ้นเหนือ 2,600.00",
                 "กฎของบอทที่ทดสอบแล้ว (Trend-join): แนวโน้มใหญ่ไม่ใช่ขาขึ้น · ราคาปิดเมื่อวานอยู่ใต้ SMA200",
                 "ข่าวแรงสหรัฐถัดไป: CPI m/m 11/03 19:30 น. ไทย (อีก 10 ชม.)", "ไม่ใช่สัญญาณเทรด"):
        expect(f"the message says: {part[:40]}", part in text, True)
    closed = market_card.build(rise, symbol="XAUUSD", timeframe="M15", now=after(rise, 34 * 60), name="ทองคำ")
    text = market_card.format_th(closed)
    expect("a closed market is said first", ("⏸ ตลาดปิดหรือราคาไม่อัปเดตมา 34 ชม." in text, "ไว้ดูเมื่อตลาดเปิด" in text), (True, True))
    stuck = rise.copy()
    stuck.iloc[-30:, :] = 2599.0
    text = market_card.format_th(market_card.build(stuck, symbol="XAUUSD", timeframe="M15", now=after(stuck), name="ทองคำ"))
    expect("unreadable data gives a reason and no scenario", ("ยังอ่านไม่ได้" in text, "ทางขึ้น" in text), (True, False))
    flat = bars_from([2000.0 + (0.4 if k % 2 else -0.4) for k in range(600)])
    text = market_card.format_th(market_card.build(flat, symbol="XAUUSD", timeframe="M15", now=after(flat)))
    expect("no clear side is said as such", "จึงยังไม่ชัด" in text, True)


def check_handover() -> None:
    from premarket_scanner import dashboard, mt5_source, special, telegram_commands

    rise = RISE
    expect("how many must agree: 3 of 5", market_card.build(rise, symbol="TEST", timeframe="M15", now=after(rise))["votes_needed"], 3)
    some = bars_from([2000.0 + k for k in range(300)])
    expect("... and 3 of 4 without EMA 200", market_card.build(some, symbol="TEST", timeframe="M15", now=after(some))["votes_needed"], 3)

    # JSON: numpy numbers become plain ones, and what is not a finite number becomes null
    odd = {"a": float("nan"), "b": np.float64(1.5), "c": np.int64(3), "d": [np.inf, {"e": np.bool_(True)}], "f": "x", "g": None, "h": (1, 2.5), "i": True}
    got = market_card.plain(odd)
    expect("JSON form: values", got, {"a": None, "b": 1.5, "c": 3, "d": [None, {"e": True}], "f": "x", "g": None, "h": [1, 2.5], "i": True})
    expect("JSON form: types", [type(x).__name__ for x in (got["b"], got["c"], got["d"][1]["e"], got["i"], got["h"][0])], ["float", "int", "bool", "bool", "int"])
    stuck = rise.copy()
    stuck.iloc[-30:, :] = 2599.0
    for label, bars, minutes in (("an open market", rise, 1), ("a closed market", rise, 34 * 60), ("a stuck feed", stuck, 1), ("few bars", some.iloc[:40], 1), ("no EMA 200", some, 1)):
        card = market_card.build(bars, symbol="TEST", timeframe="M15", now=after(bars, minutes))
        text = json.dumps(market_card.plain(card), allow_nan=False, ensure_ascii=False)
        expect(f"JSON form: {label} goes through unchanged", json.loads(text), card)

    # The dashboard's steps. MT5 stamps a bar with the broker's wall clock read as UTC; the last bar here is
    # five minutes old and still forming, the quote is 20 seconds old and above the round number
    forming = bars_from([2599.0, 2607.0], spread=0.3, start=rise.index[-1].to_pydatetime()).iloc[1:]
    live = pd.concat([rise, forming])
    daily = pd.DataFrame({"open": [2500.0, 2560.0], "high": [2612.0, 2606.5], "low": [2490.0, 2575.0], "close": [2560.0, 2599.0]},
                         index=pd.to_datetime(["2026-03-06", "2026-03-09"]))
    now = after(rise, 5)
    tick_at = now - timedelta(seconds=20)

    def broker(moment: datetime) -> int:
        return int(mt5_source.utc_to_server(moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment).timestamp())

    kind = [("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("tick_volume", "i8")]
    rates = np.array([(broker(t.to_pydatetime()), r.open, r.high, r.low, r.close, 1) for t, r in zip(live.index, live.itertuples())], dtype=kind)
    days = np.array([(int(t.timestamp()), r.open, r.high, r.low, r.close, 1) for t, r in zip(daily.index, daily.itertuples())], dtype=kind)

    class Terminal:
        TIMEFRAME_M15, TIMEFRAME_H1, TIMEFRAME_D1 = "M15", "H1", "D1"
        asked = 0

        def copy_rates_from_pos(self, symbol, timeframe, start, count):
            self.asked += 1
            return (days if timeframe == "D1" else rates)[-count:] if symbol == "XAUUSD" else None

        def symbol_select(self, symbol, on):
            return True

        def symbol_info(self, symbol):
            return SimpleNamespace(digits=2) if symbol == "XAUUSD" else None

        def symbol_info_tick(self, symbol):
            return SimpleNamespace(time=broker(tick_at), bid=2600.9, ask=2601.2) if symbol == "XAUUSD" else None

    terminal = Terminal()
    hub = dashboard.Hub.__new__(dashboard.Hub)              # the terminal's state, without the journal and the settings
    hub.lock, hub.state, hub.card_cache, hub.daily_cache = threading.RLock(), {"connected": True}, {}, {}
    kept = (mt5_source._mt5, market_card.build, market_card.context, market_card.load)
    mt5_source._mt5 = lambda: terminal
    market_card.build = lambda *a, **k: kept[1](*a, now=now, **k)       # the dashboard reads the clock; here it is ``now``
    market_card.context = lambda symbol, now=None: {"rule": None, "held": None, "news": None, "for": symbol}
    try:
        via = hub.card("XAUUSD", "M15")
        expect("dashboard: finished bars only, in UTC", (via["ok"], via["bars"], via["close"], via["last_bar_close"]), (True, 600, 2599.0, "2026-03-08T06:00:00+00:00"))
        expect("dashboard: the quote and its age", (via["price"], via["market_open"], round(via["age_min"], 3), via["digits"]), (2600.9, True, round(20 / 60, 3), 2))
        expect("dashboard: levels with the day bars", (via["resistance"][0]["name"], via["resistance"][0]["value"], via["support"][0]["value"]),
               ("สูงสุดวันล่าสุด (09/03)", 2606.5, 2600.0))
        expect("dashboard: the bot's own reading is attached", via["context"], {"rule": None, "held": None, "news": None, "for": "XAUUSD"})
        direct = kept[1](live, daily, symbol="XAUUSD", timeframe="M15", now=now, last_tick=tick_at, price=2600.9, digits=2,
                         name=special.display_name("XAUUSD", True))
        expect("dashboard: the same card as from the bars themselves", {k: v for k, v in via.items() if k != "context"}, market_card.plain(direct))
        expect("dashboard: a browser can read it", json.loads(json.dumps(via, allow_nan=False, ensure_ascii=False)), via)
        asked = terminal.asked
        expect("dashboard: asked again within the cache time, the terminal is left alone", (hub.card("XAUUSD", "M15") is via, terminal.asked), (True, asked))
        hub.card_cache[("XAUUSD", "M15")] = (time.monotonic() - dashboard.CARD_CACHE_S - 1, via)
        expect("... and read again after it", (hub.card("XAUUSD", "M15") is via, terminal.asked), (False, asked + 1))
        nothing = hub.card("NOPE", "M15")
        expect("dashboard: a symbol without bars", (nothing["ok"], nothing["reason"], ("NOPE", "M15") in hub.card_cache), (False, "ไม่มีแท่งราคาของสัญลักษณ์นี้", False))
        hub.state["connected"] = False
        closed = hub.card("XAUUSD", "H1")
        expect("dashboard: MT5 closed", (closed["ok"], "MT5 ปิดอยู่" in closed["reason"], ("XAUUSD", "H1") in hub.card_cache), (False, True, False))

        # Telegram: the button, the command's timeframe, and a failure that must not stop the command loop
        expect("Telegram: the menu button", telegram_commands.MENU.get("🧭 วิเคราะห์ทอง"), "card")
        rows = [[b["text"] for b in row] for row in telegram_commands.menu_keyboard()["keyboard"]]
        expect("Telegram: every button is on the keyboard, two to a row", (sorted(sum(rows, [])) == sorted(telegram_commands.MENU), max(map(len, rows))), (True, 2))
        seen: list[tuple] = []
        market_card.load = lambda symbol, timeframe: seen.append((symbol, timeframe)) or direct
        expect("Telegram: /card h4 asks for H4", (telegram_commands.card_text("h4") == market_card.format_th(direct), seen), (True, [(config.SPECIAL_WATCHLIST[0], "H4")]))
        expect("Telegram: /card alone is M15", (telegram_commands.card_text(), seen[-1][1]), (market_card.format_th(direct), "M15"))
        expect("Telegram: a timeframe the card is not made for", (telegram_commands.card_text("w1").startswith("ไม่รู้จักกรอบเวลา W1"), len(seen)), (True, 2))

        def broken(symbol, timeframe):
            raise RuntimeError("terminal went away")

        market_card.load = broken
        logging.disable(logging.CRITICAL)
        try:
            text = telegram_commands.card_text("H1")
        finally:
            logging.disable(logging.NOTSET)
        expect("Telegram: a failure is answered, not raised", ("ไม่สำเร็จ" in text, "terminal went away" in text), (True, True))
    finally:
        mt5_source._mt5, market_card.build, market_card.context, market_card.load = kept

    # The card asks for the news calendar every time it is made. One download serves an hour, and a
    # download that failed is not tried again for five minutes
    from premarket_scanner import filters

    week = [{"date": "2026-03-11T12:30:00+00:00", "impact": "High", "country": "USD", "title": "CPI m/m"},
            {"date": "2026-03-10T09:00:00+00:00", "impact": "High", "country": "EUR", "title": "ZEW"},
            {"date": "2026-03-12T12:30:00+00:00", "impact": "Low", "country": "USD", "title": "Minor"},
            {"date": "2026-03-13T12:30:00+00:00", "impact": "High", "country": "USD", "title": "PPI m/m"}]
    calls: list[str] = []
    answer = {"fail": True}

    def download(url, **kw):
        calls.append(url)
        if answer["fail"]:
            raise OSError("no network")
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: week)

    held = (filters.requests.get, filters._cal_cache, filters._cal_failed_at, config.NEWS_CALENDAR_ENABLED, market_card.log.disabled, filters.log.disabled)
    filters.requests.get, filters._cal_cache, filters._cal_failed_at, config.NEWS_CALENDAR_ENABLED = download, None, 0.0, True
    market_card.log.disabled = filters.log.disabled = True
    try:
        at = datetime(2026, 3, 10, 2, 0, tzinfo=timezone.utc)                 # outside the gold session, a Tuesday
        first, second = market_card.context("XAUUSD", at), market_card.context("XAUUSD", at)
        expect("news: no calendar, no news line, and the site is asked once", (first["news"], second["news"], len(calls)), (None, None, 1))
        filters._cal_failed_at = time.time() - filters.CALENDAR_RETRY_S - 1
        answer["fail"] = False
        got = market_card.context("XAUUSD", at)["news"]
        expect("news: asked again after the wait; the next high-impact US release", (len(calls), got["title"], got["time"], got["in_min"]),
               (2, "CPI m/m", "2026-03-11T12:30:00+00:00", 34.5 * 60))
        later = market_card.context("XAUUSD", datetime(2026, 3, 11, 13, 0, tzinfo=timezone.utc))["news"]
        expect("news: one download serves the next card too, and a release that has passed is not shown", (len(calls), later["title"]), (2, "PPI m/m"))
        expect("news: nothing ahead this week", market_card.context("XAUUSD", datetime(2026, 3, 13, 13, 0, tzinfo=timezone.utc))["news"], None)
        answer["fail"] = True
        filters._cal_cache = (time.time() - filters.CALENDAR_TTL - 1, filters._cal_cache[1])       # an hour on, the site is down
        stale = [market_card.context("XAUUSD", at)["news"]["title"] for _ in range(3)]
        expect("news: the site down later on: the last list is kept, one try", (stale, len(calls)), (["CPI m/m"] * 3, 3))
    finally:
        filters.requests.get, filters._cal_cache, filters._cal_failed_at, config.NEWS_CALENDAR_ENABLED, market_card.log.disabled, filters.log.disabled = held


def main() -> int:
    counts = []
    source = ""
    for part in (check_indicators, check_readings, check_guards, check_text, check_handover):
        before = checked
        result = part()
        source = result or source
        counts.append(f"{part.__name__[6:]} {checked - before}")
    print(f"analysis card: {', '.join(counts)} (indicators compared on {source})")
    if problems:
        print(f"\n{len(problems)} PROBLEM(S)")
        for p in problems:
            print(" -", p)
        return 1
    print(f"\nOK: {checked} checks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
