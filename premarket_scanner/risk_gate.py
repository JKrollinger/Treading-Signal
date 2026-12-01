"""Risk gate: checks that can only block an order request, never create one.

Two layers, both ending in ``ea_bridge.set_halt`` or a refusal text:

* ``tick``     - account limits, checked continuously by the dashboard and again before every
                 request: loss of the day and drawdown from the equity high-water mark. A breach
                 switches the stop on by itself and tells the owner on Telegram. It also measures,
                 without stopping anything, what the next request will be held against: what the
                 open positions still put at risk, how much of the day's limit that leaves, and a
                 run of losses.
* ``pretrade`` - the state of the moment a request is about to be written: stop switch, limits,
                 terminal and EA health, the pause after a run of losses, the number of open
                 positions, the day's loss if this stop and the open ones were all hit, spread and
                 free margin.

The day is the Bangkok calendar day, like the dashboard's "today". A daily-loss stop fires once
per day: if the owner switches trading back on, it stays on until tomorrow. A drawdown stop needs
that manual switch too, and measuring then restarts from the equity of that moment.

The three checks of the request itself need no switch: the pause after ``RISK_LOSS_STREAK`` losses
in a row ends by itself ``RISK_COOLDOWN_MIN`` minutes after the last of them, and the other two pass
again as soon as a position closes or the day ends. They count every position and closed trade of
the account, the owner's own included (only the EA's system tests are left out), because the money
at risk is the same. They hold back the bot's requests only: nothing here touches an open position
or an order placed by hand in MT5.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, ea_bridge, trade_fmt

log = logging.getLogger(__name__)

BKK = ZoneInfo("Asia/Bangkok")
EA_ONLINE_S = 60
SAVE_EVERY_S = 30               # a rising high-water mark is written at most this often
ROUNDING = 0.005                # half a cent: a planned loss this close to the limit is on it, not over it
_lock = threading.Lock()
_last_save = 0.0


def state_file() -> Path:
    return config.DATA_DIR / "risk_state.json"


def _load() -> dict:
    try:
        data = json.loads(state_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(state: dict) -> None:
    global _last_save
    path = state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    _last_save = time.monotonic()


def _peak_balance(doc: dict | None) -> float:
    """Highest closed balance in the journal: where the high-water mark starts."""
    if not doc:
        return 0.0
    cum = peak = float(doc.get("deposits") or 0.0)
    for t in sorted(doc["trades"].values(), key=lambda t: t["exit_time"]):
        cum += t["net"]
        peak = max(peak, cum)
    return peak


def _utc(text: str) -> datetime:
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def exposure(rows: list[dict]) -> dict:
    """What the open positions still put at risk: for each one with a stop, how far the equity
    falls from where it stands now if that stop is hit (a stop that locks in a profit still gives
    back the part above it). ``rows`` carry ``profit`` (floating, in money), ``sl`` and ``sl_pl``
    (the result at the stop, in money). A position without a stop has no such number: it is
    counted, not summed."""
    risk, bare, unknown = 0.0, 0, 0
    for p in rows:
        if not p.get("sl"):
            bare += 1
        elif p.get("sl_pl") is None:
            unknown += 1
        else:
            risk += max(0.0, float(p.get("profit") or 0.0) - float(p["sl_pl"]))
    return {"n": len(rows), "risk": risk, "no_sl": bare, "unknown": unknown}


def losing_run(doc: dict | None, now: datetime | None = None) -> dict:
    """The run of losses the account's closed trades end in (EA system tests left out), and until
    when it holds new requests back: ``RISK_COOLDOWN_MIN`` minutes after its last trade closed,
    once it is ``RISK_LOSS_STREAK`` long."""
    out = {"n": 0, "net": 0.0, "last_exit": None, "until": None, "active": False}
    if not doc:
        return out
    trades = sorted((t for t in doc["trades"].values() if t.get("origin") != "ea_test"), key=lambda t: t["exit_time"])
    for t in reversed(trades):
        if t["net"] >= 0:
            break
        out["n"] += 1
        out["net"] += t["net"]
    if out["n"]:
        out["last_exit"] = trades[-1]["exit_time"]
        if 0 < config.RISK_LOSS_STREAK <= out["n"] and config.RISK_COOLDOWN_MIN > 0:
            until = _utc(trades[-1]["exit_time"]) + timedelta(minutes=config.RISK_COOLDOWN_MIN)
            out["until"] = until.isoformat(timespec="seconds")
            out["active"] = (now or datetime.now(timezone.utc)) < until
    return out


def tick(login: int, balance: float, equity: float, closed_today: float, doc: dict | None = None,
         folder: Path | None = None, notify: bool = True, positions: list[dict] | None = None) -> dict:
    """Measure the account against its limits; switch the stop on at a breach. Returns the reading.

    ``positions`` (rows as ``exposure`` takes them) adds what the open positions put at risk and
    what is left of the day's limit for a new one.
    """
    if not config.RISK_GATE_ENABLED:
        return {"enabled": False}
    today = datetime.now(BKK).date().isoformat()
    tripped: tuple[str, str] | None = None
    paused: str | None = None
    run = losing_run(doc)
    with _lock:
        state = _load()
        acct = state.setdefault(str(login), {})
        known = float(acct.get("hwm") or 0.0) or _peak_balance(doc)
        hwm = max(known, equity)
        day_start = balance - closed_today
        daily = max(0.0, day_start - equity) / day_start * 100 if day_start > 0 else 0.0
        drawdown = (hwm - equity) / hwm * 100 if hwm > 0 else 0.0
        rose = hwm != acct.get("hwm")
        acct["hwm"] = hwm
        if config.RISK_DAILY_LOSS_PCT > 0 and daily >= config.RISK_DAILY_LOSS_PCT and acct.get("daily_tripped") != today:
            acct["daily_tripped"] = today
            tripped = ("daily_loss", f"ขาดทุนวันนี้ {daily:.2f}% ถึงเพดาน {config.RISK_DAILY_LOSS_PCT:g}%")
        elif config.RISK_MAX_DRAWDOWN_PCT > 0 and drawdown >= config.RISK_MAX_DRAWDOWN_PCT and not acct.get("dd_tripped"):
            acct["dd_tripped"] = True
            tripped = ("drawdown", f"พอร์ตถอยจากจุดสูงสุด {drawdown:.2f}% ถึงเพดาน {config.RISK_MAX_DRAWDOWN_PCT:g}%")
        told = run["active"] and acct.get("streak_told") != run["last_exit"]
        if told:                                        # once for each run, while its pause is still on
            acct["streak_told"] = run["last_exit"]
            until = _utc(run["until"]).astimezone(BKK)
            currency = ((doc or {}).get("account") or {}).get("currency") or ""
            paused = (f"⏸ แพ้ติดกัน {run['n']} ไม้ รวม {run['net']:,.2f} {currency}".rstrip()
                      + f"\nบอทจะไม่ส่งคำสั่งใหม่จนถึง {until:%H:%M} น. ({config.RISK_COOLDOWN_MIN} นาทีหลังไม้ล่าสุดปิด)"
                      "\nไม้ที่เปิดอยู่ไม่ถูกแตะ และไม้ที่เปิดเองใน MT5 บอทห้ามไม่ได้ ช่วงนี้ควรพักก่อน")
        if tripped or told or (rose and time.monotonic() - _last_save > SAVE_EVERY_S):
            _save(state)
        reading = {
            "enabled": True, "daily_loss_pct": daily, "daily_limit_pct": config.RISK_DAILY_LOSS_PCT,
            "drawdown_pct": drawdown, "drawdown_limit_pct": config.RISK_MAX_DRAWDOWN_PCT, "hwm": hwm,
            "day_start": day_start, "daily_tripped": acct.get("daily_tripped") == today, "dd_tripped": bool(acct.get("dd_tripped")),
            "spread_limit_pct": config.RISK_MAX_SPREAD_PCT,
            "loss_streak": run["n"], "streak_limit": config.RISK_LOSS_STREAK, "cooldown_min": config.RISK_COOLDOWN_MIN,
            "cooldown_until": run["until"] if run["active"] else None,
            "open_limit": config.RISK_MAX_OPEN, "budget_check": bool(config.RISK_BUDGET_CHECK and config.RISK_DAILY_LOSS_PCT > 0),
        }
    if positions is not None:
        held = exposure(positions)
        lost = max(0.0, day_start - equity)
        planned = lost + held["risk"]
        reading.update({
            "open_n": held["n"], "open_risk": held["risk"], "open_no_sl": held["no_sl"],
            "planned_loss_pct": planned / day_start * 100 if day_start > 0 else 0.0,
            "budget_left": day_start * config.RISK_DAILY_LOSS_PCT / 100 - planned if config.RISK_DAILY_LOSS_PCT > 0 else None,
        })
    if tripped:
        kind, reason = tripped
        if not ea_bridge.halt_state().get("halted"):
            ea_bridge.set_halt(True, f"risk:{kind}", reason=reason, folder=folder)
            if notify:
                _tell_owner(f"⛔ ด่านตรวจความเสี่ยงหยุดส่งคำสั่งใหม่แล้ว\nสาเหตุ: {reason}\n"
                            "ไม้ที่เปิดอยู่ไม่ถูกปิด · เปิดส่งคำสั่งอีกครั้งได้ที่แดชบอร์ด หน้า บริหารความเสี่ยง")
    if paused and notify:
        _tell_owner(paused)
    return reading


def _tell_owner(text: str) -> None:
    try:
        from . import telegram_notify
        telegram_notify.send_message(text, admin_only=True)
    except Exception:  # noqa: BLE001 - the stop itself is already on
        log.exception("could not report the risk gate's message to Telegram")


def on_resume(login: int | None, equity: float | None) -> None:
    """The owner switched trading back on: a drawdown stop starts measuring again from here."""
    if login is None:
        return
    with _lock:
        state = _load()
        acct = state.get(str(login))
        if acct and acct.get("dd_tripped"):
            acct["dd_tripped"] = False
            if equity:
                acct["hwm"] = float(equity)
            _save(state)


def _waiting() -> list[dict]:
    """Requests the EA has not answered yet and will still act on: positions about to be opened."""
    out = []
    now = datetime.now(timezone.utc)
    try:
        rows = ea_bridge.pending_requests()
    except Exception:  # noqa: BLE001 - the folder may not exist yet
        return out
    for r in rows:
        try:
            made = datetime.strptime(r["created_utc"], "%Y.%m.%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except (KeyError, ValueError):
            continue
        if (now - made).total_seconds() < config.EA_REQUEST_MAX_AGE_MIN * 60:
            out.append(r)
    return out


def _position_rows(mt5, positions: list) -> list[dict]:
    rows = []
    for p in positions:
        at_stop = None
        if p.sl:
            try:
                kind = mt5.ORDER_TYPE_BUY if p.type == 0 else mt5.ORDER_TYPE_SELL
                value = mt5.order_calc_profit(kind, p.symbol, float(p.volume), float(p.price_open), float(p.sl))    # a calculation, not an order
                at_stop = float(value) if value is not None else None
            except Exception:  # noqa: BLE001
                at_stop = None
        rows.append({"profit": float(p.profit), "sl": float(p.sl) or None, "sl_pl": at_stop})
    return rows


def pretrade(symbol: str, lots: float, stop_distance: float, risk_money: float | None = None, side: str = "buy") -> str | None:
    """Why this request must not be written right now (Thai), or None when everything is in order.

    ``risk_money`` is what the request loses at its stop, in the account currency (the sizing knows
    it); without it the broker's calculation for ``lots`` over ``stop_distance`` is used. ``side``
    decides which quote the request would be filled at (a buy at the ask, a sell at the bid) and
    which way the terminal is asked to work out the loss and the margin.
    """
    if halted := ea_bridge.halt_message_th():
        return halted
    if not config.RISK_GATE_ENABLED:
        return None
    from . import mt5_source, trade_journal

    if not mt5_source.connect():
        return "⛔ ไม่ได้ส่งรายการ: MT5 ปิดอยู่หรือยังไม่พร้อม"
    mt5 = mt5_source._mt5()
    term, acc, info = mt5.terminal_info(), mt5.account_info(), mt5.symbol_info(symbol)
    if term is None or acc is None or info is None:
        return "⛔ ไม่ได้ส่งรายการ: อ่านสถานะ MT5 ไม่ได้"
    if not term.connected:
        return "⛔ ไม่ได้ส่งรายการ: MT5 ยังไม่ต่อกับโบรกเกอร์"
    if not term.trade_allowed:
        return "⛔ ไม่ได้ส่งรายการ: ปุ่ม Algo Trading ใน MT5 ปิดอยู่ EA จะส่งคำสั่งไม่ได้"
    age = ea_bridge.heartbeat_age_seconds()
    if age is None or age > EA_ONLINE_S:
        return "⛔ ไม่ได้ส่งรายการ: EA ไม่ตอบสนอง (ลาก SignalBotBridge ลงกราฟใน MT5 ก่อน)"
    try:
        doc = trade_journal.load(int(acc.login))
        closed_today = trade_journal.closed_totals(doc)["today"]
    except (OSError, ValueError, KeyError):
        doc, closed_today = None, 0.0
    reading = tick(int(acc.login), float(acc.balance), float(acc.equity), closed_today, doc=doc)
    if halted := ea_bridge.halt_message_th():
        return halted

    run = losing_run(doc)
    if run["active"]:
        until = _utc(run["until"]).astimezone(BKK)
        left = max(1, math.ceil((until - datetime.now(BKK)).total_seconds() / 60))
        return (f"⛔ ไม่ได้ส่งรายการ: แพ้ติดกัน {run['n']} ไม้ บอทพักรับคำสั่งใหม่ถึง {until:%H:%M} น. (อีก {left} นาที)"
                " สัญญาณยังถูกติดตามตามปกติ")
    positions = list(mt5.positions_get() or [])
    waiting = _waiting()
    if config.RISK_MAX_OPEN > 0 and len(positions) + len(waiting) >= config.RISK_MAX_OPEN:
        queued = f" และรายการที่รอ EA อีก {len(waiting)}" if waiting else ""
        return (f"⛔ ไม่ได้ส่งรายการ: มีไม้เปิดอยู่ {len(positions)} ไม้{queued} ถึงเพดาน {config.RISK_MAX_OPEN} ไม้แล้ว"
                " รอให้มีไม้ปิดก่อน")
    tick_now = mt5.symbol_info_tick(symbol)
    sell = trade_fmt.is_sell(side)
    quote = None if tick_now is None else (tick_now.bid if sell else tick_now.ask)       # the price a fill would get
    day_start = float(reading.get("day_start") or 0.0)
    if config.RISK_BUDGET_CHECK and config.RISK_DAILY_LOSS_PCT > 0 and day_start > 0:
        if risk_money is None and quote and stop_distance > 0:
            per_lot, _ = ea_bridge.loss_per_lot(symbol, float(quote), float(quote) + stop_distance if sell else float(quote) - stop_distance)
            risk_money = per_lot * float(lots) if per_lot else None
        if risk_money is None:
            log.warning("risk gate: the loss at the stop of %s is unknown, so the day's budget was not checked", symbol)
        else:
            held = exposure(_position_rows(mt5, positions))
            queued_risk = 0.0
            for r in waiting:
                try:
                    per_lot, _ = ea_bridge.loss_per_lot(r["symbol"], float(r["entry_ref"]), float(r["sl"]))
                    queued_risk += (per_lot or 0.0) * float(r["lots"])
                except (KeyError, ValueError):
                    continue
            lost = max(0.0, day_start - float(acc.equity))
            limit = day_start * config.RISK_DAILY_LOSS_PCT / 100
            planned = lost + held["risk"] + queued_risk + float(risk_money)
            if planned > limit + ROUNDING:
                cur = acc.currency
                bare = f" · มี {held['no_sl']} ไม้ไม่มี S/L ซึ่งยังไม่ได้นับ" if held["no_sl"] else ""
                return (f"⛔ ไม่ได้ส่งรายการ: ถ้าไม้นี้และไม้ที่เปิดอยู่โดน S/L ทั้งหมด วันนี้จะขาดทุน {planned / day_start * 100:.2f}%"
                        f" เกินเพดาน {config.RISK_DAILY_LOSS_PCT:g}%\n"
                        f"วันนี้เสียไปแล้ว {lost:,.2f} · ไม้ที่เปิดอยู่เสี่ยงอีก {held['risk'] + queued_risk:,.2f} · ไม้นี้เสี่ยง {float(risk_money):,.2f}"
                        f" · งบที่เหลือของวัน {max(0.0, limit - lost - held['risk'] - queued_risk):,.2f} {cur}{bare}")

    spread = float(info.spread or 0) * float(info.point or 0)
    if config.RISK_MAX_SPREAD_PCT > 0 and stop_distance > 0 and spread > stop_distance * config.RISK_MAX_SPREAD_PCT / 100:
        return (f"⛔ ไม่ได้ส่งรายการ: สเปรดกว้างผิดปกติ ({spread:g} = {spread / stop_distance * 100:.1f}% ของระยะ S/L "
                f"เกินเพดาน {config.RISK_MAX_SPREAD_PCT:g}%) ลองกดยืนยันใหม่เมื่อสเปรดกลับมาปกติ")
    if quote:
        margin = mt5.order_calc_margin(mt5.ORDER_TYPE_SELL if sell else mt5.ORDER_TYPE_BUY, symbol, float(lots), float(quote))   # a calculation, not an order
        if margin is not None and margin > float(acc.margin_free):
            return f"⛔ ไม่ได้ส่งรายการ: มาร์จิ้นไม่พอ (ต้องใช้ {margin:,.2f} มีว่าง {acc.margin_free:,.2f} {acc.currency})"
    return None
