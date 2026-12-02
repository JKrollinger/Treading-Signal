"""Owner-only notes when the price crosses yesterday's high or low ("level notices").

A Trend-join signal needs more than a cross of yesterday's level: the side the 200-day average picks,
a daily ADX of at least ADX_MIN, and the price at the day's own high or low. So the price can break
yesterday's low with no signal, as gold did on the evening of 2026-12-01 after making the day's low in
the morning. These notes tell the owner when a level is crossed, why that is not a signal and what is
still missing. They go to the owner's chat only, never to the groups in TELEGRAM_EXTRA_CHAT_IDS
whatever GROUP_ALERTS says, and nothing here places, changes or closes an order.

* Both levels: yesterday's low (where a sell would start) and yesterday's high (a buy).
* Once per cross: after a note a level is armed again only when the price has been back on the other
  side of it by LEVEL_NOTICE_REARM_ATR x the daily ATR (0.25% of the level when there is no ATR), so a
  price that hovers on the level is told once. A new trading day (17:00 New York = 05:00 Bangkok in
  winter, with the daily bar) or a level that moves by more than 0.1 ATR starts afresh.
* No note at the check that has just told the owner: a new signal, or the first "⏸" of the day.
  The level still counts as told.

State: level_notices.json beside the watch state (data/ in the bot).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, filters, special

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
MARK = "👀"                                    # not 🔔, which starts a real signal alert
SIDE_OF = {"low": "sell", "high": "buy"}       # the signal a cross of each level would start
QUIET = ("no_price", "stale")                  # no fresh quote: nothing to tell
LEVEL_MOVED_ATR = 0.1                          # a level that moves more than this (in ATR) is a new level
FROM_WATCH = ("tracking", "already_today", "held")   # reasons the watch words itself
REASON_EN = {
    "tracking": "a signal on this symbol is still being followed",
    "already_today": "today's one signal on this symbol is already out",
    "held": "every rule is met, but the time/news filter holds it",
    "no_trend": "there is no 200-day average to pick a side today",
    "uptrend": "yesterday's close is not below the 200-day average",
    "downtrend": "yesterday's close is not above the 200-day average",
    "no_plan": "every rule is met, but there is no ATR to set the stop",
}


def trading_day(now: datetime) -> str:
    """The trading day of ``now``: it starts at 17:00 New York, as the daily bar of gold and FX does."""
    return (now.astimezone(ET) + timedelta(hours=7)).date().isoformat()


def px(v) -> str:
    if v is None:
        return "-"
    v = float(v)
    digits = 2 if abs(v) >= 1000 else 3 if abs(v) >= 100 else 4 if abs(v) >= 10 else 5
    return f"{v:,.{digits}f}"


def load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _unit(it, level: float) -> float:
    """The daily ATR, or 1% of the level when the source has none."""
    return float(it.atr) if it.atr and it.atr > 0 else abs(level) * 0.01


def _filter_now(symbol: str, now: datetime) -> str | None:
    try:
        return filters.check_new_signal(symbol, now.astimezone(timezone.utc))
    except Exception:  # noqa: BLE001 - the note goes out without this line
        log.exception("%s: time/news filter could not be read for the level note", symbol)
        return None


def why_not(it, kind: str, code: str, reason: str, now: datetime, thai: bool = True) -> tuple[str, list[str]]:
    """Why a cross of ``kind`` ("low"/"high") is not a signal, and the lines that say what is still missing.

    The side comes first (a cross on the side the bot does not read today is never a signal), then what
    the watch itself said (a signal being followed, today's signal already out, the filter), then the rules.
    """
    side = SIDE_OF[kind]
    active = it.side or {"long": "buy", "short": "sell"}.get(config.TREND_SIDES)
    tol = config.HOD_TOLERANCE_PCT
    more: list[str] = []
    if side not in special.allowed_sides():
        other = "buy" if side == "sell" else "sell"
        why = (f"ระบบเปิดเฉพาะฝั่ง{'ซื้อ' if other == 'buy' else 'ขาย'} (TREND_SIDES={config.TREND_SIDES})" if thai
               else f"the bot trades the {other} side only (TREND_SIDES={config.TREND_SIDES})")
    elif active is not None and active != side:
        y, sma = px(it.yesterday_close), px(it.sma200)
        if active == "buy":
            why = (f"วันนี้ระบบอ่านเฉพาะฝั่งซื้อ เพราะราคาปิดเมื่อวาน {y} อยู่เหนือ SMA200 {sma}" if thai
                   else f"today the bot reads the buy side only: yesterday's close {y} is above the 200-day average {sma}")
        else:
            why = (f"วันนี้ระบบอ่านเฉพาะฝั่งขาย เพราะราคาปิดเมื่อวาน {y} อยู่ใต้ SMA200 {sma}" if thai
                   else f"today the bot reads the sell side only: yesterday's close {y} is below the 200-day average {sma}")
    elif code in FROM_WATCH:
        why = reason if thai else REASON_EN[code]
    elif code in ("not_at_low", "not_at_high"):
        low = code == "not_at_low"
        extreme = it.day_low if low else it.day_high
        need = extreme * (1.0 + tol / 100.0) if low else extreme * (1.0 - tol / 100.0)
        if thai:
            why = (f"ราคาเด้งขึ้นมาจาก Low ของวัน {px(extreme)} เกิน {tol:g}%" if low
                   else f"ราคาถอยลงมาจาก High ของวัน {px(extreme)} เกิน {tol:g}%")
            more.append(f"ต้องลงถึง {px(need)} หรือต่ำกว่าจึงจะเป็นสัญญาณ" if low
                        else f"ต้องขึ้นถึง {px(need)} หรือสูงกว่าจึงจะเป็นสัญญาณ")
        else:
            why = f"the price is more than {tol:g}% off the day's {'low' if low else 'high'} {px(extreme)}"
            more.append(f"it needs {px(need)} or {'lower' if low else 'higher'} to be a signal")
        held = _filter_now(it.symbol, now)
        if held:
            more.append(f"และตอนนี้ยังติดตัวกรอง: {held}" if thai else f"and the filter would hold it now: {held}")
    elif code == "weak_trend" and not thai:
        why = (f"daily ADX {it.adx:.1f} is below {config.ADX_MIN:g}" if it.adx is not None
               else f"this source has no ADX (needs {config.ADX_MIN:g} or more)")
    else:
        why = reason if thai else REASON_EN.get(code, code)
    return why, more


def fmt_note(it, kind: str, code: str, reason: str, now: datetime, thai: bool = True) -> str:
    level = it.yesterday_low if kind == "low" else it.yesterday_high
    why, more = why_not(it, kind, code, reason, now, thai)
    sell = SIDE_OF[kind] == "sell"
    if thai:
        head = (f"{MARK} {it.symbol} หลุด Low เมื่อวาน {px(level)} · ตอนนี้ {px(it.price)}" if kind == "low"
                else f"{MARK} {it.symbol} ทะลุ High เมื่อวาน {px(level)} · ตอนนี้ {px(it.price)}")
        return "\n".join([head, f"ยังไม่ใช่สัญญาณ{'ขาย' if sell else 'ซื้อ'}: {why}", *more, "แจ้งเฉพาะคุณ ไม่ส่งเข้ากลุ่ม"])
    head = (f"{MARK} {it.symbol} below yesterday's low {px(level)} · now {px(it.price)}" if kind == "low"
            else f"{MARK} {it.symbol} above yesterday's high {px(level)} · now {px(it.price)}")
    return "\n".join([head, f"Not a {'sell' if sell else 'buy'} signal: {why}", *more, "To the owner only, not the groups"])


def check(decisions: list[tuple], now: datetime, told: set[str], path: Path, thai: bool = True) -> list[str]:
    """Bring the levels up to date with one watch check and return the notes for the owner.

    ``decisions`` are the watch check's (item, code, reason); ``told`` the symbols whose new signal or
    first "⏸" of the day the owner has just been sent at this check.
    """
    data = load(path)
    day = trading_day(now)
    stamp = now.isoformat(timespec="seconds")
    notes: list[str] = []
    for it, code, reason in decisions:
        if code in QUIET or it.price is None:
            continue
        price = float(it.price)
        sym = data.get(it.symbol)
        if not isinstance(sym, dict) or sym.get("day") != day:
            sym = {"day": day}
        for kind in ("low", "high"):
            level = it.yesterday_low if kind == "low" else it.yesterday_high
            if level is None:
                continue
            level = float(level)
            unit = _unit(it, level)
            st = sym.get(kind)
            if not isinstance(st, dict) or abs(float(st.get("level", level)) - level) > LEVEL_MOVED_ATR * unit:
                st = {"armed": True}                     # a new day, or a new level
            beyond = price < level if kind == "low" else price > level
            if st.get("armed", True):
                st["level"] = level                      # once told, the level stays the one the owner was told
                if beyond:
                    st.update(armed=False, at=stamp, price=price)
                    if it.symbol in told:
                        st["told_by"] = code
                    else:
                        st.pop("told_by", None)
                        notes.append(fmt_note(it, kind, code, reason, now, thai))
                        log.info("%s: %s crossed yesterday's %s %s, a note goes to the owner", it.symbol, price, kind, level)
            else:
                back = price - level if kind == "low" else level - price
                if back >= config.LEVEL_NOTICE_REARM_ATR * unit:
                    st["armed"] = True
            sym[kind] = st
        data[it.symbol] = sym
    save(path, data)
    return notes
