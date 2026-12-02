"""Telegram buttons and commands (owner only), via long polling.

* "✅ ยืนยันเข้าเทรด" on a signal -> order request written for the EA (see ea_bridge); a button works for its own
                              signal only, only CONFIRM_MAX_AGE_MIN minutes after it, and only while the
                              price is within CONFIRM_MAX_DRIFT_R of the signal's entry
* "🧪 ทดสอบ EA"            -> a fixed minimum-lot BUY XAUUSD that tests the bot -> EA pipeline (not a signal;
                              a real demo position once the EA's InpDryRun is false); the reply lists
                              the signals actually open, with their side, so the two are not confused
* /status                   -> account section      /orders -> requests, results, EA heartbeat
* EA results (results.csv) are reported as they appear.

Only the owner (TELEGRAM_CHAT_ID) can trigger anything; presses from other users are
answered with a refusal. The getUpdates offset is persisted so a restart never replays
old button presses, and updates older than 10 minutes are ignored.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone

from . import config, ea_bridge, trade_fmt
from . import telegram_notify as tg

log = logging.getLogger(__name__)

STALE_UPDATE_SECONDS = 600
RESULTS_POLL_SECONDS = 10
FAST_POLL_TIMEOUT = 3            # seconds per poll/result check right after a button press
FAST_POLL_WINDOW_SECONDS = 90


def offset_file():
    return config.DATA_DIR / "telegram_offset.json"


def _load_offset() -> int | None:
    try:
        return int(json.loads(offset_file().read_text(encoding="utf-8"))["offset"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_offset(offset: int) -> None:
    offset_file().parent.mkdir(parents=True, exist_ok=True)
    offset_file().write_text(json.dumps({"offset": offset}), encoding="utf-8")


def signal_keyboard(symbol: str, day: str) -> dict:
    return {"inline_keyboard": [[
        {"text": f"✅ ยืนยันเข้าเทรด (ภายใน {config.CONFIRM_MAX_AGE_MIN} นาที)", "callback_data": f"trade:{symbol}:{day}"},
        {"text": "❌ ข้าม", "callback_data": f"skip:{symbol}:{day}"},
    ]]}


# The EA test always uses this symbol, whatever the watchlist or the open signals are
TEST_SYMBOL = "XAUUSD"


def test_keyboard(symbol: str = TEST_SYMBOL) -> dict:
    return {"inline_keyboard": [[{"text": f"🧪 ทดสอบระบบ EA (BUY {TEST_SYMBOL} 0.01 ล็อต)",
                                  "callback_data": f"test:{TEST_SYMBOL}"}]]}


# Persistent menu under the message box (owner's private chat only)
MENU = {
    "📊 พอร์ต MT5": "status",
    "🔔 รายงานล่าสุด": "report",
    "📋 รายการ EA": "orders",
    "🧪 ทดสอบ EA": "test",
    "🧭 วิเคราะห์ทอง": "card",
    "🧾 เทรดกระดาษ": "paper",
    "❓ ช่วยเหลือ": "help",
}


def menu_keyboard() -> dict:
    labels = list(MENU)
    return {
        "keyboard": [[{"text": a}, {"text": b}] for a, b in zip(labels[0::2], labels[1::2])] + ([[{"text": labels[-1]}]] if len(labels) % 2 else []),
        "resize_keyboard": True,
        "is_persistent": True,
        "input_field_placeholder": "เลือกจากเมนูด้านล่าง หรือพิมพ์คำสั่ง",
    }


def send_menu() -> bool:
    text = "เมนูพร้อมใช้งานแล้ว กดปุ่มด้านล่างได้เลย (พิมพ์ /menu เพื่อเรียกเมนูกลับมา)"
    return tg.send_message(text, admin_only=True, reply_markup=menu_keyboard())


# Actions ------------------------------------------------------------------------------
def _age_text(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes // 60} ชม. {minutes % 60} นาที" if minutes >= 60 else f"{minutes} นาที"


def confirm_trade(symbol: str, day: str | None = None, now: datetime | None = None) -> str:
    """The confirm button: an order request for the signal being followed, on that signal's side.

    ``day`` is the date the button was made for: a button belongs to one signal (one signal per symbol per day),
    so the button of an older alert is refused. So is a signal more than CONFIRM_MAX_AGE_MIN minutes old, and
    one whose price has moved more than CONFIRM_MAX_DRIFT_R of its first risk from the entry (the ask for a buy,
    the bid for a sell): the lot is sized from the entry, so a fill far from it risks more, or less, than planned.
    """
    from . import special, special_watch

    if halted := ea_bridge.halt_message_th():
        return halted
    rec = special_watch.load_state().get(symbol)
    name = special.display_name(symbol, True)
    if not rec or rec.get("status") not in special_watch.TRACKING:
        return f"ไม่มีสัญญาณที่ยังเปิดอยู่สำหรับ {name} ({symbol}) จึงไม่ได้ส่งรายการ"
    tag = f"#{rec['no']}" if rec.get("no") else ""
    which = f"สัญญาณ {tag} ของ {name} ({symbol})" if tag else f"สัญญาณของ {name} ({symbol})"
    if day and rec.get("date") != day:
        return (f"⛔ ไม่ได้ส่งรายการ: ปุ่มนี้เป็นของสัญญาณ {name} ({symbol}) วันที่ {day} ซึ่งจบไปแล้ว "
                f"สัญญาณที่เปิดอยู่ตอนนี้คือ {tag or 'สัญญาณใหม่'} ใช้ปุ่มในข้อความของสัญญาณนั้นแทน")
    limit = config.CONFIRM_MAX_AGE_MIN * 60
    age = special_watch.signal_age_s(rec, now)
    if age is None:
        return f"⛔ ไม่ได้ส่งรายการ: ไม่รู้เวลาที่{which}เกิด จึงไม่ส่ง"
    if age > limit:
        return (f"⛔ ไม่ได้ส่งรายการ: {which} เกิดมา {_age_text(age)}แล้ว เกินเวลาที่กดยืนยันได้ "
                f"({config.CONFIRM_MAX_AGE_MIN} นาที) ราคาอาจห่างจากจุดเข้าไปแล้ว บอทยังติดตามสัญญาณนี้ให้ตามปกติ")
    side = special_watch.side_of(rec)                 # the request takes the side of the signal, never a fixed one
    sell = side == "sell"
    entry, stop = float(rec["entry"]), float(rec["stop"])
    distance = stop - entry if sell else entry - stop
    if distance <= 0:
        # the trailing stop has crossed the entry: a size worked out from that distance would be far too large
        return (f"⛔ ไม่ได้ส่งรายการ: สัญญาณของ {name} ({symbol}) เลื่อน S/L ผ่านราคาเข้าไปแล้ว "
                "การเข้าตอนนี้ไม่ตรงกับแผนของสัญญาณ จึงไม่คำนวณขนาดไม้ให้")
    from . import mt5_source

    mt5 = mt5_source._mt5() if mt5_source.connect() else None
    tick = mt5.symbol_info_tick(symbol) if mt5 is not None and mt5.symbol_select(symbol, True) else None
    price = float((tick.bid if sell else tick.ask) or 0.0) if tick is not None else 0.0        # what a fill would get
    if price <= 0:
        return f"⛔ ไม่ได้ส่งรายการ: อ่านราคาตอนนี้ของ {name} ({symbol}) จาก MT5 ไม่ได้ จึงตรวจระยะจากจุดเข้าไม่ได้"
    first = float(rec.get("risk") or abs(entry - float(rec.get("initial_stop") or stop)))     # the signal's first risk, not the trailed stop's
    allowed, drift = config.CONFIRM_MAX_DRIFT_R * first, abs(price - entry)
    if drift > allowed:
        return (f"⛔ ไม่ได้ส่งรายการ: {which} ราคาตอนนี้ {special_watch._px(price)} ห่างจากจุดเข้า {special_watch._px(entry)} "
                f"ไป {drift:,.2f} เกินที่ยอมให้ {allowed:,.2f} ({config.CONFIRM_MAX_DRIFT_R:g}R) ล็อตคำนวณจากจุดเข้า "
                "เข้าตอนนี้ความเสี่ยงจะไม่ตรงกับที่ตั้งไว้ บอทยังติดตามสัญญาณนี้ให้ตามปกติ")
    sizing = ea_bridge.compute_lots(symbol, entry, stop)
    if sizing is None:
        return f"คำนวณขนาดไม้ของ {symbol} ไม่ได้ (MT5 ไม่พร้อม หรือโบรกเกอร์ไม่มีสัญลักษณ์นี้)"
    risk = float(rec["risk"])
    from . import risk_gate
    if refusal := risk_gate.pretrade(symbol, sizing["lots"], distance, risk_money=sizing.get("risk_money"), side=side):
        return refusal
    tp = (entry - config.EA_TP_R * risk if sell else entry + config.EA_TP_R * risk) if config.EA_TP_R > 0 else 0.0
    row = ea_bridge.write_order_request(symbol, "SELL" if sell else "BUY", sizing["lots"], stop, tp,
                                        entry, comment=f"trendjoin {rec['date']}")
    return ea_bridge.fmt_request_th(row, sizing, name)


def test_request(symbol: str | None = None) -> str:
    """System test of the bot -> EA path: always BUY TEST_SYMBOL at the minimum lot."""
    from . import special

    if halted := ea_bridge.halt_message_th():
        return halted
    if symbol and symbol.upper() != TEST_SYMBOL:
        log.info("test request for %s ignored: the EA test always uses %s", symbol, TEST_SYMBOL)
    symbol = TEST_SYMBOL
    name = special.display_name(symbol, True)
    rows = {}
    try:
        from . import mt5_source
        rows = mt5_source.fetch_rows([symbol])
    except Exception as exc:  # noqa: BLE001
        log.warning("test request: %s", exc)
    r = rows.get(symbol)
    if not r or not r.get("price") or not r.get("atr"):
        return f"ดึงราคา/ATR ของ {symbol} จาก MT5 ไม่ได้"
    entry, atr = float(r["price"]), float(r["atr"])
    sl, tp = entry - atr, entry + atr
    sizing = ea_bridge.compute_lots(symbol, entry, sl) or {}
    row = ea_bridge.write_order_request(symbol, "BUY", sizing.get("volume_min") or 0.01, sl, tp, entry, comment="test")
    lines = [
        f"🧪 ทดสอบระบบส่งคำสั่งให้ EA เท่านั้น: BUY {TEST_SYMBOL} เสมอ (ไม่ใช่สัญญาณเทรด)",
        f"ทุกครั้งที่กดจะส่ง BUY {name} ({TEST_SYMBOL}) ล็อตต่ำสุด S/L และ T/P ห่าง 1 ATR "
        "ไม่เกี่ยวกับสัญญาณใด ทั้ง Scanner C และเดย์เทรดทดสอบ",
        "ถ้า EA ปิดโหมด DryRun อยู่ รายการนี้จะเปิดไม้จริงบนพอร์ต",
        "",
    ]
    signals = open_signals_th()
    lines += (["สัญญาณที่เปิดอยู่ตอนนี้:"] + signals) if signals else ["สัญญาณที่เปิดอยู่ตอนนี้: ไม่มี"]
    lines += ["", ea_bridge.fmt_request_th(row, None, name)]
    return "\n".join(lines)


def open_signals_th() -> list[str]:
    """Every signal the bot is following right now, with its side (one line each)."""
    from . import daytrade, special, special_watch

    out = []
    try:
        state = special_watch.load_state()
    except Exception:  # noqa: BLE001
        state = {}
    for key, rec in sorted(state.items(), key=lambda kv: str(kv[1].get("triggered_at") or "") if isinstance(kv[1], dict) else ""):
        if isinstance(rec, dict) and rec.get("status") in special_watch.TRACKING:
            side = special_watch.side_of(rec)
            sym = rec.get("symbol") or key.split("#", 1)[0]      # older signals still followed sit under SYMBOL#no
            name = special.display_name(sym, True)
            tag = f"#{rec['no']} " if rec.get("no") else ""
            out.append(f"• Scanner C: {tag}{name} ({sym}) {trade_fmt.badge(side)} {trade_fmt.ENTRY} "
                       f"เข้า {special_watch._px(rec['entry'])}")
    try:
        paper = daytrade._load(None)
    except Exception:  # noqa: BLE001
        paper = {}
    for sym, rec in paper.items():
        if isinstance(rec, dict) and rec.get("status") == "open":
            side = "buy" if rec["side"] > 0 else "sell"
            out.append(f"• เดย์เทรดทดสอบ (กระดาษ): {sym} {trade_fmt.badge(side)} {trade_fmt.ENTRY} "
                       f"เข้า {daytrade._px(rec['entry'])}")
    return out


def status_text() -> str:
    return "\n".join(tg.section_d(True))


def paper_text() -> str:
    """The paper runs of the rule files, from the saved record. Nothing is sent to MT5 from there or from here."""
    from . import paper

    try:
        return paper.status_text()
    except Exception as exc:  # noqa: BLE001 - a look at the record must not take the command loop down
        log.exception("paper status failed")
        return f"อ่านบันทึกเทรดกระดาษไม่สำเร็จ: {exc}"


def card_text(timeframe: str | None = None) -> str:
    """The analysis card of the first watched symbol (gold), read from MT5. It reads; it sends no order."""
    from . import market_card

    tf = (timeframe or "M15").upper()
    if tf not in market_card.TIMEFRAMES:
        return f"ไม่รู้จักกรอบเวลา {tf} ใช้ได้: {', '.join(market_card.TIMEFRAMES)} เช่น /card H1"
    symbol = next((s for s in config.SPECIAL_WATCHLIST if ":" not in s and "=" not in s), TEST_SYMBOL)
    try:
        return market_card.format_th(market_card.load(symbol, tf))
    except Exception as exc:  # noqa: BLE001 - a reading aid must not take the command loop down
        log.exception("analysis card failed")
        return f"ทำการ์ดวิเคราะห์ของ {symbol} ไม่สำเร็จ: {exc}"


def orders_text() -> str:
    pend = ea_bridge.pending_requests()
    res = ea_bridge.list_results()[-5:]
    reqs = ea_bridge.request_map()
    lines = [f"สถานะ EA: {ea_bridge.ea_status_th()}", f"โฟลเดอร์ไฟล์: {ea_bridge.files_dir()}"]
    lines.append(f"รายการรอ EA: {len(pend)}")
    for r in pend[-5:]:
        lines.append(f"  • {r['id']} {r['symbol']} {trade_fmt.badge(r['side'])} {r['lots']} ล็อต "
                     f"{trade_fmt.stop_arrow(r['side'])} S/L {r['sl']} {trade_fmt.tp_arrow(r['side'])} T/P {r['tp']} "
                     f"({r['created_utc']} UTC)")
    lines.append(f"ผลล่าสุดจาก EA: {len(res)} รายการ")
    for r in res:
        lines.append("  • " + ea_bridge.fmt_result_th(r, reqs.get(r["id"]), compact=True))
    return "\n".join(lines)


HELP_TH = "\n".join([
    "เมนูด้านล่าง (หรือพิมพ์คำสั่ง):",
    "📊 พอร์ต MT5 (/status)  ยอดเงิน ไม้ที่เปิด กำไรขาดทุน",
    "🔔 รายงานล่าสุด (/report)  รายงานสแกน A/B/C และพอร์ต ณ ตอนนี้",
    "📋 รายการ EA (/orders)  รายการที่ส่งให้ EA และผลล่าสุด",
    "🧭 วิเคราะห์ทอง (/card หรือ /card H1)  การ์ดอ่านกราฟ: แนวโน้ม ตัวชี้วัด และระดับราคาสองทาง ไม่ใช่สัญญาณเทรด",
    "🧾 เทรดกระดาษ (/paper)  ผลของไฟล์กฎที่บอทเดินกับราคาจริงโดยไม่ส่งคำสั่ง",
    f"🧪 ทดสอบ EA (/test)  ทดสอบระบบส่งคำสั่งเท่านั้น: ส่ง BUY {TEST_SYMBOL} 0.01 ล็อตเสมอ ไม่เกี่ยวกับสัญญาณใด "
    "(ถ้า EA ปิดโหมด DryRun จะเปิดไม้จริง)",
    "/menu  เรียกเมนูกลับมา",
    f"ปุ่มบนข้อความสัญญาณ: ยืนยันเข้าเทรด = เขียนรายการสั่งซื้อหรือขายให้ EA (กดได้ภายใน {config.CONFIRM_MAX_AGE_MIN} นาทีหลังสัญญาณ และราคายังห่างจากจุดเข้าไม่เกิน {config.CONFIRM_MAX_DRIFT_R:g}R) | ข้าม = ไม่ทำอะไร",
])


# Update handling ----------------------------------------------------------------------
def _owner_id() -> str:
    return tg.credentials()[1]


def handle_update(upd: dict, send: bool = True) -> list[str]:
    """Process one Telegram update; returns the texts produced (also sent when ``send``)."""
    token = tg.credentials()[0]
    out: list[str] = []

    cq = upd.get("callback_query")
    if cq:
        data = str(cq.get("data") or "")
        from_id = str((cq.get("from") or {}).get("id"))
        msg = cq.get("message") or {}
        if from_id != _owner_id():
            if send:
                _answer(token, cq["id"], "ปุ่มนี้ใช้ได้เฉพาะเจ้าของบอท")
            return out
        action, _, rest = data.partition(":")
        symbol = rest.split(":")[0].upper() if rest else ""
        day = rest.rsplit(":", 1)[1] if ":" in rest else None       # the date of the signal the button was made for
        if action == "trade":
            text = confirm_trade(symbol, day)
            _answer(token, cq["id"], "รับคำยืนยันแล้ว") if send else None
        elif action == "skip":
            text = f"ข้ามสัญญาณ {symbol} ตามคำสั่ง (บอทยังติดตามสัญญาณให้ตามปกติ)"
            _answer(token, cq["id"], "ข้ามแล้ว") if send else None
        elif action == "test":
            text = test_request()
            _answer(token, cq["id"], "ส่งรายการทดสอบแล้ว") if send else None
        else:
            return out
        out.append(text)
        if send:
            _remove_buttons(token, msg)
            tg.send_message(text, admin_only=True)
        return out

    m = upd.get("message")
    if m and str((m.get("from") or {}).get("id")) == _owner_id():
        text = str(m.get("text") or "").strip()
        action = MENU.get(text)
        if action is None and text.startswith("/"):
            action = {"/status": "status", "/orders": "orders", "/test": "test", "/help": "help", "/card": "card", "/paper": "paper",
                      "/start": "menu", "/menu": "menu", "/report": "report"}.get(text.split("@")[0].split()[0].lower())
        reply = None
        markup = None
        if action == "status":
            reply = status_text()
        elif action == "orders":
            reply = orders_text()
        elif action == "test":
            reply = test_request()                         # always BUY TEST_SYMBOL, never a signal
        elif action == "report":
            from datetime import datetime as _dt
            from zoneinfo import ZoneInfo as _Z
            reply = tg.build_report_for(_dt.now(_Z(config.MARKET_TZ)).date(), include_portfolio=True)
        elif action == "paper":
            reply = paper_text()
        elif action == "card":
            words = text.split()
            reply = card_text(words[1] if text.startswith("/") and len(words) > 1 else None)
        elif action == "help":
            reply = HELP_TH
        elif action == "menu":
            reply, markup = "เมนูพร้อมใช้งานแล้ว กดปุ่มด้านล่างได้เลย", menu_keyboard()
        if reply:
            out.append(reply)
            if send:
                tg.send_message(reply, admin_only=True, reply_markup=markup)
    return out


def _answer(token: str, cq_id: str, text: str) -> None:
    try:
        tg.api_call("answerCallbackQuery", token, callback_query_id=cq_id, text=text)
    except Exception as exc:  # noqa: BLE001
        log.debug("answerCallbackQuery failed: %s", tg.redact(exc))


def _remove_buttons(token: str, msg: dict) -> None:
    try:
        if msg.get("message_id") and msg.get("chat"):
            tg.api_call("editMessageReplyMarkup", token, chat_id=msg["chat"]["id"],
                        message_id=msg["message_id"], reply_markup={"inline_keyboard": []})
    except Exception as exc:  # noqa: BLE001
        log.debug("editMessageReplyMarkup failed: %s", tg.redact(exc))


def report_ea_results(send: bool = True) -> list[str]:
    fresh = ea_bridge.read_new_results()
    reqs = ea_bridge.request_map() if fresh else {}
    texts = [ea_bridge.fmt_result_th(r, reqs.get(r["id"])) for r in fresh]
    if send:
        for r, t in zip(fresh, texts):
            tg.send_message(t, admin_only=True)
            # groups see outcomes of confirmed signals only; a 🧪 system test is not a trade
            if config.EA_RESULTS_TO_GROUP and (reqs.get(r["id"]) or {}).get("comment") != "test":
                tg.send_message(t, extras_only=True)
    return texts


# Polling loop --------------------------------------------------------------------------
def _loop() -> None:
    offset = _load_offset()
    last_results = 0.0
    fast_until = 0.0  # poll quickly for a while after an update so EA results arrive fast
    while True:
        token, chat_id = tg.credentials()
        if not token or not chat_id:
            time.sleep(30)
            continue
        try:
            fast = time.time() < fast_until
            params = {"timeout": FAST_POLL_TIMEOUT if fast else 25, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                params["offset"] = offset
            updates = tg.api_call("getUpdates", token, **params) or []
            for upd in updates:
                offset = int(upd["update_id"]) + 1
                _save_offset(offset)
                # A button press carries no timestamp of its own (only the date of the message it
                # sits on), so presses are never treated as stale: the persisted offset already
                # prevents replays after a restart. Only old /commands are skipped.
                msg_date = (upd.get("message") or {}).get("date")
                if msg_date and time.time() - float(msg_date) > STALE_UPDATE_SECONDS:
                    log.info("ignoring old message (update %s)", upd["update_id"])
                    continue
                log.info("telegram update %s: %s", upd["update_id"],
                         "button " + str((upd.get("callback_query") or {}).get("data")) if "callback_query" in upd
                         else "message " + str((upd.get("message") or {}).get("text"))[:40])
                fast_until = time.time() + FAST_POLL_WINDOW_SECONDS
                try:
                    handle_update(upd, send=True)
                except Exception:  # noqa: BLE001
                    log.exception("telegram update handling failed")
        except Exception as exc:  # noqa: BLE001
            log.warning("telegram polling error: %s", tg.redact(exc))
            time.sleep(10)
        interval = FAST_POLL_TIMEOUT if time.time() < fast_until else RESULTS_POLL_SECONDS
        if time.time() - last_results >= interval:
            last_results = time.time()
            try:
                report_ea_results(send=True)
            except Exception:  # noqa: BLE001
                log.exception("EA result check failed")


def start_in_background() -> threading.Thread | None:
    if not tg.is_configured():
        log.warning("Telegram not configured; command polling not started")
        return None
    t = threading.Thread(target=_loop, name="telegram-commands", daemon=True)
    t.start()
    log.info("Telegram command/button polling started (owner only)")
    return t
