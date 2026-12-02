"""Scanner C watch mode with the v2-trail exit.

Checks the special watchlist (currency pairs, gold, bitcoin) every few minutes. When a
symbol newly satisfies the Trend-join rules it sends an alert with a trade plan and
then follows that signal, across days, with the exit that won the backtest comparison:

* initial stop = entry - STOP_ATR_MULT x ATR
* half the position taken at +PARTIAL_R R ("partial" alert)
* the rest trails: stop = highest price since entry - TRAIL_ATR_MULT x ATR, raised only,
  with an alert every time it rises by TRAIL_NOTIFY_ATR x ATR
* price at or below the current stop -> "stopped" alert with the combined result
* MAX_HOLD_DAYS trading days after entry -> "expired" alert (close at market)
* price back below yesterday's high while still before the partial -> "weakened", once

A sell signal (TREND_SIDES=short or both) is the same plan upside down: the stop above the
entry, half off 1R below it, the rest trailing above the lowest price since entry and only ever
lowered, "weakened" when the price comes back above yesterday's low. A record carries its
``side``; a record without one is a buy.

One new signal per symbol per US trading day, and none while MAX_OPEN_SIGNALS of that symbol
(1 by default) are still being followed. State lives in data/special_watch_state.json: the
newest record under the symbol, older ones still followed under SYMBOL#no (closed ones leave
the day after they close; every result is in signal_results.jsonl). A copy of the records
touched today in output/special_signals_<date>.json.

With LEVEL_NOTICE on, a cross of yesterday's high or low that is not a signal gets a note to the
owner only (level_notice.py): why it is not a signal and what is still missing.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, decision_log, filters, level_notice, special, trade_fmt
from .special import SpecialItem, fmt_price
from .trade_fmt import EXIT

log = logging.getLogger(__name__)

ET = ZoneInfo(config.MARKET_TZ)
BKK = ZoneInfo("Asia/Bangkok")
DISCLAIMER_TH = "ข้อมูลอัตโนมัติเพื่อประกอบการตัดสินใจ ไม่ใช่คำแนะนำการลงทุน"
TRACKING = ("active", "weakened", "partial")


def side_of(rec: dict) -> str:
    """"buy" or "sell". Records written before there were two sides have no side: they are buys."""
    return "sell" if trade_fmt.is_sell(rec.get("side") or "buy") else "buy"


def _dir(rec: dict) -> float:
    """+1 for a buy, -1 for a sell: profit = direction x (price - entry)."""
    return -1.0 if side_of(rec) == "sell" else 1.0


def best_price(rec: dict) -> float:
    """The most favourable price since entry: the highest for a buy, the lowest for a sell."""
    return float(rec["lowest"] if side_of(rec) == "sell" else rec["highest"])


def signal_age_s(rec: dict, now: datetime | None = None) -> float | None:
    """Seconds since the signal was issued; None when the record has no readable time. A time without a zone is New York's."""
    at = rec.get("triggered_at")
    if not at:
        return None
    try:
        when = datetime.fromisoformat(str(at))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=ET)
    return ((now or datetime.now(timezone.utc)) - when).total_seconds()


def state_file() -> Path:
    return config.DATA_DIR / "special_watch_state.json"


def day_file(day: date) -> Path:
    return config.OUTPUT_DIR / f"special_signals_{day.isoformat()}.json"


def _upgrade_record(rec: dict) -> dict:
    """Bring a record written by the earlier fixed-target watcher up to the v2-trail shape."""
    if "entry" not in rec or (all(k in rec for k in ("initial_stop", "expires_on", "risk", "atr")) and ("highest" in rec or "lowest" in rec)):
        return rec                                   # nothing to follow, or already in today's shape (a sell keeps "lowest")
    entry = float(rec.get("entry") or 0.0)
    stop = float(rec.get("stop") or 0.0)
    risk = max(entry - stop, 1e-9)
    rec.setdefault("initial_stop", stop)
    rec.setdefault("last_notified_stop", stop)
    rec.setdefault("risk", risk)
    rec["atr"] = float(rec.get("atr") or risk / max(config.STOP_ATR_MULT, 1e-9))
    rec.setdefault("partial_r", config.PARTIAL_R)
    rec.setdefault("partial_level", entry + config.PARTIAL_R * risk)
    rec.setdefault("partial_taken", False)
    rec.setdefault("partial_price", None)
    rec.setdefault("partial_at", None)
    rec.setdefault("trail_atr_mult", config.TRAIL_ATR_MULT)
    rec.setdefault("highest", max(entry, float(rec.get("last_price") or entry)))
    rec.setdefault("max_hold_days", config.MAX_HOLD_DAYS)
    start = date.fromisoformat(rec.get("date") or datetime.now(ET).date().isoformat())
    rec.setdefault("expires_on", add_trading_days(start, config.MAX_HOLD_DAYS).isoformat())
    rec.setdefault("result_r", None)
    if rec.get("status") == "target":
        rec["status"] = "stopped"
    return rec


def load_state(path: Path | None = None) -> dict[str, dict]:
    path = path or state_file()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("could not read %s: %s", path, exc)
        return {}
    return {k: _upgrade_record(v) for k, v in data.items() if isinstance(v, dict)}


def save_state(state: dict[str, dict], path: Path | None = None) -> None:
    path = path or state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def visible_records(state: dict[str, dict], day: date) -> dict[str, dict]:
    """Signal records worth showing: still being followed, or finished today."""
    out = {}
    for s, r in state.items():
        if s.startswith("hold:") or "entry" not in r:
            continue
        if r.get("status") in TRACKING or r.get("date") == day.isoformat() or \
                (r.get("closed_at") or "").startswith(day.isoformat()):
            out[s] = r
    return out


def record_keys(state: dict[str, dict], symbol: str) -> list[str]:
    """Keys of the symbol's signal records, oldest first: the newest sits under the symbol, older ones under SYMBOL#no."""
    keys = [k for k, r in state.items() if (k == symbol or k.startswith(symbol + "#")) and isinstance(r, dict) and "entry" in r]
    return sorted(keys, key=lambda k: (str(state[k].get("triggered_at") or ""), k == symbol))


def open_records(state: dict[str, dict], symbol: str) -> list[dict]:
    """The symbol's signals being followed now, oldest first."""
    return [state[k] for k in record_keys(state, symbol) if state[k].get("status") in TRACKING]


def _older_key(symbol: str, rec: dict) -> str:
    return f"{symbol}#{rec.get('no') or rec.get('triggered_at') or 'old'}"


def holds_today(state: dict[str, dict], day: date) -> dict[str, dict]:
    """Symbols whose qualifying setup was held back today by the time/news filter."""
    return {k[5:]: v for k, v in state.items() if k.startswith("hold:") and v.get("date") == day.isoformat()}


def today_records(state: dict[str, dict], day: date) -> dict[str, dict]:   # backwards compatible name
    return visible_records(state, day)


def add_trading_days(d: date, n: int) -> date:
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


# Signal numbers and results log (compact style) ------------------------------------
def _aux_path(state_path: Path | None, name: str) -> Path:
    return (state_path.parent if state_path else config.DATA_DIR) / name


def next_signal_no(state_path: Path | None = None) -> int:
    """Running signal number (#1, #2, ...) kept in data/signal_seq.json."""
    path = _aux_path(state_path, "signal_seq.json")
    last = 0
    try:
        last = int(json.loads(path.read_text(encoding="utf-8")).get("last", 0))
    except (OSError, ValueError, TypeError):
        last = 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"last": last + 1}), encoding="utf-8")
    return last + 1


def record_result(rec: dict, state_path: Path | None = None) -> None:
    """Append a finished signal to data/signal_results.jsonl (feeds the WIN/LOSS tally)."""
    row = {k: rec.get(k) for k in ("no", "symbol", "date", "triggered_at", "entry", "initial_stop", "stop",
                                   "partial_level", "partial_taken", "status", "exit_price", "result_r", "closed_at")}
    row["side"] = side_of(rec)
    path = _aux_path(state_path, "signal_results.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


# Chart file for MT5 (mt5_ea/SignalBotSignals.mq5 draws it) --------------------------
CHART_FILE = "signals.csv"
CHART_FIELDS = ["no", "symbol", "side", "status", "entry_time", "entry", "sl_initial", "sl", "tp1",
                "tp1_hit", "exit_time", "exit_price", "result_r"]
CHART_HISTORY_DAYS = 30


def _epoch(iso: str | None) -> int:
    if not iso:
        return 0
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ET)
    return int(dt.timestamp())


def _num_txt(v) -> str:
    if v is None or v == "":
        return "0"
    return f"{float(v):.6f}".rstrip("0").rstrip(".")


def chart_rows(state: dict[str, dict], now: datetime, results_path: Path | None = None,
               days: int = CHART_HISTORY_DAYS) -> list[dict]:
    """Signals followed now plus those closed in the last ``days`` days, one row each (UTC epoch times)."""
    since = (now - timedelta(days=days)).isoformat()
    recs: dict[tuple, dict] = {}
    path = results_path or _aux_path(None, "signal_results.jsonl")
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("triggered_at") and (row.get("closed_at") or "") >= since:
                recs[(row["symbol"], row["triggered_at"])] = row
    for sym, rec in state.items():
        if sym.startswith("hold:") or "entry" not in rec or not rec.get("triggered_at"):
            continue
        if rec.get("status") in TRACKING or (rec.get("closed_at") or "") >= since:
            recs[(rec["symbol"], rec["triggered_at"])] = rec
    rows = []
    for rec in sorted(recs.values(), key=lambda r: r["triggered_at"]):
        closed = rec.get("status") not in TRACKING
        rows.append({
            "no": rec.get("no") or "",
            "symbol": rec["symbol"],
            "side": side_of(rec).upper(),
            "status": rec.get("status") or "",
            "entry_time": _epoch(rec["triggered_at"]),
            "entry": _num_txt(rec.get("entry")),
            "sl_initial": _num_txt(rec.get("initial_stop")),
            "sl": _num_txt(rec.get("stop") or rec.get("initial_stop")),
            "tp1": _num_txt(rec.get("partial_level")),
            "tp1_hit": 1 if rec.get("partial_taken") else 0,
            "exit_time": _epoch(rec.get("closed_at")) if closed else 0,
            "exit_price": _num_txt(rec.get("exit_price")) if closed else "0",
            "result_r": _num_txt(rec.get("result_r")) if closed else "0",
        })
    return rows


def export_chart_file(state: dict[str, dict], now: datetime, folder: Path | None = None) -> Path | None:
    """Write signals.csv into the MT5 Common Files folder (signalbot\\) for the chart indicator."""
    try:
        if folder is None:
            from . import ea_bridge
            folder = ea_bridge.files_dir()
        if folder is None:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        rows = chart_rows(state, now)
        tmp = folder / (CHART_FILE + ".tmp")
        lines = [",".join(CHART_FIELDS)] + [",".join(str(r[k]) for k in CHART_FIELDS) for r in rows]
        tmp.write_text("\n".join(lines) + "\n", encoding="ascii", errors="replace")
        target = folder / CHART_FILE
        tmp.replace(target)                       # atomic: the indicator never reads half a file
        return target
    except OSError as exc:
        log.warning("chart file not written: %s", exc)
        return None


def outcome(r: float | None) -> str:
    if r is None:
        return "open"
    return "win" if r > 0.05 else ("loss" if r < -0.05 else "flat")


def scoreboard(now: datetime, days: int = 30, state_path: Path | None = None) -> dict:
    """WIN/LOSS count and total R of signals closed in the last ``days`` days."""
    path = _aux_path(state_path, "signal_results.jsonl")
    since = (now - timedelta(days=days)).isoformat()
    out = {"win": 0, "loss": 0, "flat": 0, "total_r": 0.0, "days": days}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if (row.get("closed_at") or "") < since or row.get("result_r") is None:
            continue
        out[outcome(float(row["result_r"]))] += 1
        out["total_r"] += float(row["result_r"])
    return out


def _compact() -> bool:
    return config.ALERT_STYLE != "detailed"


def _px(v) -> str:
    """Exact price for entries/exits: 4,057.71 / 157.117 / 1.12136."""
    if v is None:
        return "n/a"
    v = float(v)
    decimals = 2 if abs(v) >= 1000 else (3 if abs(v) >= 100 else (4 if abs(v) >= 10 else 5))
    return f"{v:,.{decimals}f}"


def _tag(rec: dict) -> str:
    return f"#{rec['no']} {rec['symbol']}" if rec.get("no") else rec["symbol"]


def fmt_score(sb: dict, thai: bool) -> str:
    n = sb["win"] + sb["loss"] + sb["flat"]
    if not n:
        return ""
    flat = (f" เสมอ {sb['flat']}" if thai else f" {sb['flat']} flat") if sb["flat"] else ""
    if thai:
        return f"📊 {sb['days']} วันล่าสุด: {sb['win']} WIN {sb['loss']} LOSS{flat} | รวม {sb['total_r']:+.1f}R"
    return f"📊 last {sb['days']} days: {sb['win']} WIN {sb['loss']} LOSS{flat} | total {sb['total_r']:+.1f}R"


def compact_new(rec: dict, thai: bool) -> str:
    expires = date.fromisoformat(rec["expires_on"]).strftime("%d/%m")
    side = side_of(rec)
    badge, tp, sl = trade_fmt.badge(side), trade_fmt.tp_arrow(side), trade_fmt.stop_arrow(side)
    if thai:
        return "\n".join([
            f"🔔 {_tag(rec)} {badge} | {rec['name']}",
            f"{trade_fmt.ENTRY} เข้า {_px(rec['entry'])}",
            f"{tp} TP1 {_px(rec['partial_level'])} (+{rec['partial_r']:g}R ปิดครึ่ง)",
            f"{sl} SL {_px(rec['initial_stop'])} (-1R)",
            f"ที่เหลือเลื่อน SL ตามราคา | ปิดไม่เกิน {expires}",
            "ข้อมูลอัตโนมัติ ไม่ใช่คำแนะนำการลงทุน",
        ])
    return "\n".join([
        f"🔔 {_tag(rec)} {badge} | {rec['name']}",
        f"{trade_fmt.ENTRY} entry {_px(rec['entry'])}",
        f"{tp} TP1 {_px(rec['partial_level'])} (+{rec['partial_r']:g}R, half off)",
        f"{sl} SL {_px(rec['initial_stop'])} (-1R)",
        f"rest trails the price | close by {rec['expires_on']}",
    ])


def compact_partial(rec: dict, price: float, thai: bool) -> str:
    sl = trade_fmt.stop_arrow(side_of(rec))
    if thai:
        return (f"✅ {_tag(rec)} TP1 +{rec['partial_r']:g}R | ปิดครึ่งที่ {_px(price)} "
                f"ที่เหลือถือต่อ {sl} SL {_px(rec['stop'])}")
    return f"✅ {_tag(rec)} TP1 +{rec['partial_r']:g}R | half closed at {_px(price)}, rest runs, {sl} SL {_px(rec['stop'])}"


def compact_trail(rec: dict, thai: bool) -> str:
    sell = side_of(rec) == "sell"
    locked = _dir(rec) * (rec["stop"] - rec["entry"]) / rec["risk"]
    icon, sl = "🔽" if sell else "🔼", trade_fmt.stop_arrow(side_of(rec))
    if thai:
        return f"{icon} {_tag(rec)} เลื่อน {sl} SL → {_px(rec['stop'])} ({'ล็อกกำไร' if locked > 0 else 'ความเสี่ยงเหลือ'} {locked:+.2f}R)"
    return f"{icon} {_tag(rec)} {sl} SL {'lowered' if sell else 'raised'} to {_px(rec['stop'])} ({locked:+.2f}R)"


def compact_result(rec: dict, exit_price: float, how: str, thai: bool, score: str = "") -> str:
    r = float(rec["result_r"] or 0.0)
    kind = outcome(r)
    icon, word = {"win": ("✅", "WIN"), "loss": ("❌", "LOSS"),
                  "flat": ("➖", "เสมอตัว" if thai else "FLAT")}[kind]
    start = datetime.fromisoformat(rec["triggered_at"])
    end = datetime.fromisoformat(rec["closed_at"]) if rec.get("closed_at") else start
    held_days = max(0, (end - start).days)
    held = (f"{held_days} วัน" if held_days else "ไม่ถึงวัน") if thai else (f"{held_days}d" if held_days else "<1d")
    lines = [f"{icon} {_tag(rec)} {trade_fmt.badge(side_of(rec))} {word} {r:+.2f}R"]
    if thai:
        lines.append(f"{EXIT} ออก {_px(exit_price)} ({how}) | เข้า {_px(rec['entry'])} | ถือ {held}")
    else:
        lines.append(f"{EXIT} exit {_px(exit_price)} ({how}) | entry {_px(rec['entry'])} | held {held}")
    if score:
        lines.append(score)
    return "\n".join(lines)


def compact_weakened(rec: dict, price: float, thai: bool) -> str:
    sell = side_of(rec) == "sell"
    sl = trade_fmt.stop_arrow(side_of(rec))
    if thai:
        return (f"⚠️ {_tag(rec)} ราคา {_px(price)} {'กลับขึ้นเหนือจุดที่หลุด' if sell else 'หลุดจุดทะลุ'} {_px(rec['breakout_level'])} สัญญาณอ่อนลง "
                f"| {sl} SL ยัง {_px(rec['stop'])}")
    return f"⚠️ {_tag(rec)} {_px(price)} back {'above' if sell else 'below'} {_px(rec['breakout_level'])}, weaker | {sl} SL {_px(rec['stop'])}"


# Formatting -----------------------------------------------------------------------
def _when(iso_or_dt, thai: bool, with_date: bool = False) -> str:
    """'17:08 น. ไทย' / '06:08 ET'; with_date adds the day ('22/10 17:08 น. ไทย')."""
    dt = datetime.fromisoformat(iso_or_dt) if isinstance(iso_or_dt, str) else iso_or_dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ET)
    if thai:
        return dt.astimezone(BKK).strftime("%d/%m %H:%M" if with_date else "%H:%M") + " น. ไทย"
    return dt.astimezone(ET).strftime("%m-%d %H:%M" if with_date else "%H:%M") + " ET"


def _record(it: SpecialItem, now: datetime) -> dict:
    p = it.plan
    assert p is not None
    sell = p.side == "sell"
    risk = p.stop - p.entry if sell else p.entry - p.stop
    rec = {
        "symbol": it.symbol,
        "name": it.name,
        "side": "sell" if sell else "buy",
        "currency": it.currency,
        "date": now.date().isoformat(),
        "triggered_at": now.isoformat(timespec="seconds"),
        "entry": p.entry,
        "initial_stop": p.stop,
        "stop": p.stop,                    # current effective stop (rises with the trail)
        "last_notified_stop": p.stop,
        "partial_level": p.target,
        "partial_r": p.partial_r,
        "partial_taken": False,
        "partial_price": None,
        "partial_at": None,
        "trail_atr_mult": p.trail_atr_mult,
        "lowest" if sell else "highest": p.entry,
        "atr": p.atr,
        "risk": risk,
        "risk_pct": p.risk_pct,
        "breakout_level": p.breakout_level,
        "yesterday_close": it.yesterday_close,
        "sma200": it.sma200,
        "max_hold_days": p.max_hold_days,
        "expires_on": add_trading_days(now.date(), p.max_hold_days).isoformat(),
        "status": "active",
        "last_price": it.price,
        "updated_at": now.isoformat(timespec="seconds"),
        "closed_at": None,
        "result_r": None,
    }
    return rec


def combined_r(rec: dict, exit_price: float) -> float:
    """Result in R: half at the partial level (if taken) plus half (or all) at ``exit_price``."""
    risk = rec["risk"]
    rest = _dir(rec) * (exit_price - rec["entry"]) / risk
    if rec.get("partial_taken"):
        return 0.5 * rec["partial_r"] + 0.5 * rest
    return rest


def fmt_new(rec: dict, thai: bool) -> str:
    if _compact():
        return compact_new(rec, thai)
    c = rec.get("currency", "")
    fp = lambda v: fmt_price(v, c)  # noqa: E731
    trail_dist = rec["trail_atr_mult"] * rec["atr"]
    side = side_of(rec)
    sell, badge = side == "sell", trade_fmt.badge(side)
    away = "+" if sell else "-"                    # the stop sits above the entry of a sell
    if thai:
        expires = date.fromisoformat(rec["expires_on"]).strftime("%d/%m")
        why = (f"เหตุผล: หลุดจุดต่ำสุดเมื่อวาน {fp(rec['breakout_level'])} ที่จุดต่ำสุดของวัน แนวโน้มระยะยาวขาลง" if sell else
               f"เหตุผล: ทะลุจุดสูงสุดเมื่อวาน {fp(rec['breakout_level'])} ที่จุดสูงสุดของวัน แนวโน้มระยะยาวขาขึ้น")
        return "\n".join([
            f"🔔 สัญญาณใหม่ {badge}: {rec['name']} ({rec['symbol']}) {_when(rec['triggered_at'], True)}",
            trade_fmt.plan(rec["entry"], rec["initial_stop"], rec["partial_level"], fp, side=side, thai=True,
                           stop_note=f" ({away}{rec['risk_pct']:.2f}%)", tp_note=f" (+{rec['partial_r']:g}R ปิดครึ่ง)"),
            f"ที่เหลือเลื่อนตัดขาดทุนตามราคา (ห่าง {rec['trail_atr_mult']:g} ATR ≈ {fp(trail_dist)}) "
            f"ถือไม่เกิน {rec['max_hold_days']} วันทำการ (ถึง {expires})",
            why,
            DISCLAIMER_TH,
        ])
    return "\n".join([
        f"NEW {badge} Trend-join {'Short' if sell else 'Long'} signal: {rec['name']} ({rec['symbol']})",
        f"Time {_when(rec['triggered_at'], False)}",
        trade_fmt.plan(rec["entry"], rec["initial_stop"], rec["partial_level"], fp, side=side, thai=False,
                       stop_note=f" ({away}{rec['risk_pct']:.2f}%, {config.STOP_ATR_MULT:g} x ATR{config.ATR_PERIOD})",
                       tp_note=f" (+{rec['partial_r']:g}R, half off)"),
        f"Plan: half off at {fp(rec['partial_level'])} (+{rec['partial_r']:g}R), rest trails "
        f"{rec['trail_atr_mult']:g} x ATR (~{fp(trail_dist)}) {'above the lowest' if sell else 'below the highest'} price, max {rec['max_hold_days']} "
        f"trading days (until {rec['expires_on']})",
        (f"Why: below yesterday's low {fp(rec['breakout_level'])}, at the low of day, "
         f"y-close {fp(rec.get('yesterday_close'))} < SMA200 {fp(rec.get('sma200'))}" if sell else
         f"Why: above yesterday's high {fp(rec['breakout_level'])}, at the high of day, "
         f"y-close {fp(rec.get('yesterday_close'))} > SMA200 {fp(rec.get('sma200'))}"),
    ])


def fmt_partial(rec: dict, price: float, thai: bool) -> str:
    if _compact():
        return compact_partial(rec, price, thai)
    c = rec.get("currency", "")
    fp = lambda v: fmt_price(v, c)  # noqa: E731
    sl = trade_fmt.stop_arrow(side_of(rec))
    if thai:
        return (f"✅ {EXIT} ออกครึ่งที่ T/P: {rec['name']} ({rec['symbol']}) {fp(price)} (+{rec['partial_r']:g}R) "
                f"ปิดครึ่งไม้ | {sl} ตัดขาดทุนตอนนี้ {fp(rec['stop'])} (เลื่อนตามราคา)")
    return (f"PARTIAL {EXIT} {rec['name']} ({rec['symbol']}): {fp(price)} reached +{rec['partial_r']:g}R; take half, "
            f"trail the rest, {sl} current stop {fp(rec['stop'])}")


def fmt_trail(rec: dict, thai: bool) -> str:
    if _compact():
        return compact_trail(rec, thai)
    c = rec.get("currency", "")
    fp = lambda v: fmt_price(v, c)  # noqa: E731
    sell = side_of(rec) == "sell"
    sl = trade_fmt.stop_arrow(side_of(rec))
    locked = _dir(rec) * (rec["stop"] - rec["entry"]) / rec["risk"]
    if thai:
        if sell:
            state = "ล็อกกำไร" if rec["stop"] < rec["entry"] else "ยังสูงกว่าราคาเข้า"
            return (f"🔽 {rec['name']} ({rec['symbol']}) {sl} ตัดขาดทุนเลื่อนลงเป็น {fp(rec['stop'])} "
                    f"(ต่ำสุด {fp(best_price(rec))}) {state} {locked:+.2f}R")
        state = "ล็อกกำไร" if rec["stop"] > rec["entry"] else "ยังต่ำกว่าราคาเข้า"
        return (f"🔼 {rec['name']} ({rec['symbol']}) {sl} ตัดขาดทุนเลื่อนขึ้นเป็น {fp(rec['stop'])} "
                f"(สูงสุด {fp(rec['highest'])}) {state} {locked:+.2f}R")
    return (f"TRAIL {rec['name']} ({rec['symbol']}): {sl} stop {'lowered' if sell else 'raised'} to {fp(rec['stop'])} "
            f"({'lowest' if sell else 'highest'} {fp(best_price(rec))}, {locked:+.2f}R locked on the remainder)")


def fmt_stopped(rec: dict, price: float, thai: bool, score: str = "") -> str:
    trailed = _dir(rec) * (rec["stop"] - rec["initial_stop"]) > 0
    if _compact():
        how = ("SL เลื่อนตาม" if trailed else "SL") if thai else ("trailing SL" if trailed else "SL")
        return compact_result(rec, rec["stop"], how, thai, score)
    c = rec.get("currency", "")
    fp = lambda v: fmt_price(v, c)  # noqa: E731
    r = combined_r(rec, rec["stop"])
    t = _when(rec["triggered_at"], thai, with_date=True)
    if thai:
        kind_th = "จุดตัดขาดทุนที่เลื่อนตาม" if trailed else "จุดตัดขาดทุน"
        return (f"⛔ {EXIT} ออกที่ตัดขาดทุน: {rec['name']} ({rec['symbol']}) {fp(price)} ถึง{kind_th} "
                f"{fp(rec['stop'])} ปิดไม้ที่เหลือ | ผลรวม {r:+.2f}R (สัญญาณ {t})")
    return (f"STOP {EXIT} {rec['name']} ({rec['symbol']}): {fp(price)} {'>=' if side_of(rec) == 'sell' else '<='} stop {fp(rec['stop'])}; close the rest, "
            f"combined result {r:+.2f}R (signal {t})")


def fmt_expired(rec: dict, price: float, thai: bool, score: str = "") -> str:
    if _compact():
        how = f"ครบ {rec['max_hold_days']} วันทำการ" if thai else f"{rec['max_hold_days']} trading days"
        return compact_result(rec, price, how, thai, score)
    c = rec.get("currency", "")
    fp = lambda v: fmt_price(v, c)  # noqa: E731
    r = combined_r(rec, price)
    if thai:
        return (f"⏱ {EXIT} ออกครบกำหนด: {rec['name']} ({rec['symbol']}) ครบ {rec['max_hold_days']} วันทำการ "
                f"ปิดไม้ที่เหลือที่ {fp(price)} | ผลรวม {r:+.2f}R")
    return (f"EXPIRED {EXIT} {rec['name']} ({rec['symbol']}): {rec['max_hold_days']} trading days reached; "
            f"close at {fp(price)}, combined result {r:+.2f}R")


def fmt_held(it: SpecialItem, reason: str, thai: bool) -> str:
    c = it.currency
    badge = trade_fmt.badge(it.side or "buy")
    if _compact():
        return (f"⏸ {it.symbol} {badge} ยังไม่นับ: {reason}" if thai
                else f"⏸ {it.symbol} {badge} held: {reason}")
    if thai:
        return (f"⏸ {it.name} ({it.symbol}) เข้าเงื่อนไข {badge} ที่ {fmt_price(it.price, c)} แต่ยังไม่นับ "
                f"เพราะ{reason} (แจ้งวันละครั้ง นับใหม่เมื่อพ้นช่วงนี้)")
    return f"HELD {badge} {it.name} ({it.symbol}) at {fmt_price(it.price, c)}: {reason}"


def fmt_weakened(rec: dict, price: float, thai: bool) -> str:
    if _compact():
        return compact_weakened(rec, price, thai)
    c = rec.get("currency", "")
    fp = lambda v: fmt_price(v, c)  # noqa: E731
    t = _when(rec["triggered_at"], thai, with_date=True)
    sell = side_of(rec) == "sell"
    sl = trade_fmt.stop_arrow(side_of(rec))
    if thai:
        crossed = "กลับขึ้นเหนือจุดต่ำสุดเมื่อวาน" if sell else "หลุดใต้จุดสูงสุดเมื่อวาน"
        return (f"⚠️ {rec['name']} ({rec['symbol']}) {fp(price)} {crossed} {fp(rec['breakout_level'])} "
                f"สัญญาณ {t} อ่อนลง | {sl} ตัดขาดทุนยัง {fp(rec['stop'])}")
    return (f"WEAKENED {rec['name']} ({rec['symbol']}): {fp(price)} back {'above' if sell else 'below'} breakout level "
            f"{fp(rec['breakout_level'])} (signal {t}); {sl} stop still {fp(rec['stop'])}")


# Main loop body ------------------------------------------------------------------
def run_watch(
    now: datetime | None = None,
    send: bool = True,
    items: list[SpecialItem] | None = None,
    state_path: Path | None = None,
    thai: bool | None = None,
) -> list[str]:
    """One check of the watchlist. Returns the alert messages produced, the owner's level notes last (and sends them)."""
    from . import telegram_notify as tg  # local import: telegram_notify imports this module lazily too

    thai = tg.is_thai() if thai is None else thai
    now = now or datetime.now(ET)
    today = now.date()
    state = load_state(state_path)
    if items is None:
        items = special.fetch_special(thai=thai)
    stale_after = timedelta(minutes=config.STALE_QUOTE_MIN)
    messages: list[str] = []
    kinds: list[str] = []                  # alert kind per message: new / exit / trail / weakened / held
    keyboards: dict[int, dict] = {}        # index in ``messages`` -> inline keyboard (owner only)
    sides: list[str] = []                  # the side each message is about: a sell reaches the groups only with GROUP_SELL_ALERTS

    def add(kind: str, text: str, side: str = "buy") -> None:
        messages.append(text)
        kinds.append(kind)
        sides.append(side)
    stamp = now.isoformat(timespec="seconds")
    decisions: list[tuple] = []            # (item, code, reason): why each symbol did or did not signal
    told: set[str] = set()                 # symbols whose new signal or first "⏸" of the day goes out at this check
    for k in [k for k, r in state.items() if "#" in k and not k.startswith("hold:") and isinstance(r, dict)
              and r.get("status") not in TRACKING and str(r.get("closed_at") or "")[:10] < today.isoformat()]:
        del state[k]                       # an older signal closed before today: its result is in signal_results.jsonl

    def follow(rec: dict, price: float) -> None:
        """One check of a signal being followed: the trail, half off, weakened, the stop and the time limit."""
        rec["last_price"], rec["updated_at"] = price, stamp
        d = _dir(rec)                                   # +1 buy, -1 sell
        if d > 0:
            rec["highest"] = max(float(rec["highest"]), price)
            new_trail = rec["highest"] - rec["trail_atr_mult"] * rec["atr"]
            rec["stop"] = max(float(rec["stop"]), new_trail)          # only ever raised
        else:
            rec["lowest"] = min(float(rec["lowest"]), price)
            new_trail = rec["lowest"] + rec["trail_atr_mult"] * rec["atr"]
            rec["stop"] = min(float(rec["stop"]), new_trail)          # only ever lowered

        if d * (price - rec["stop"]) <= 0:
            rec.update(status="stopped", closed_at=stamp, exit_price=rec["stop"], result_r=combined_r(rec, rec["stop"]))
            record_result(rec, state_path)
            add("exit", fmt_stopped(rec, price, thai, fmt_score(scoreboard(now, state_path=state_path), thai)), side_of(rec))
            return
        if today > date.fromisoformat(rec["expires_on"]):
            rec.update(status="expired", closed_at=stamp, exit_price=price, result_r=combined_r(rec, price))
            record_result(rec, state_path)
            add("exit", fmt_expired(rec, price, thai, fmt_score(scoreboard(now, state_path=state_path), thai)), side_of(rec))
            return
        if not rec.get("partial_taken") and d * (price - rec["partial_level"]) >= 0:
            rec.update(partial_taken=True, partial_price=price, partial_at=stamp, status="partial")
            add("exit", fmt_partial(rec, price, thai), side_of(rec))
        elif rec["status"] == "active" and d * (price - rec["breakout_level"]) < 0:
            rec["status"] = "weakened"
            add("weakened", fmt_weakened(rec, price, thai), side_of(rec))
        if d * (rec["stop"] - float(rec.get("last_notified_stop", rec["initial_stop"]))) >= config.TRAIL_NOTIFY_ATR * rec["atr"]:
            rec["last_notified_stop"] = rec["stop"]
            add("trail", fmt_trail(rec, thai), side_of(rec))

    for it in items:
        if it.price is None:
            decisions.append((it, "no_price", "อ่านราคาของสัญลักษณ์นี้ไม่ได้"))
            continue
        if it.quote_time is None or now - it.quote_time > stale_after:
            log.debug("%s: quote is stale (market closed?), skipped", it.symbol)
            decisions.append((it, "stale", f"ราคาล่าสุดเก่าเกิน {config.STALE_QUOTE_MIN} นาที (ตลาดปิด) จึงไม่ออกสัญญาณ"))
            continue
        price = float(it.price)
        newest = state.get(it.symbol)
        open_keys = [k for k in record_keys(state, it.symbol) if state[k].get("status") in TRACKING]

        # follow every open signal of the symbol, oldest first --------------------------
        for k in open_keys:
            follow(state[k], price)

        # a new signal: one per symbol per day, and only while fewer than MAX_OPEN_SIGNALS are followed
        if len(open_keys) >= config.MAX_OPEN_SIGNALS:
            if len(open_keys) == 1:
                reason = f"กำลังติดตามสัญญาณ #{state[open_keys[0]].get('no', '-')} ที่เปิดอยู่ จึงไม่ออกสัญญาณใหม่"
            else:
                tags = ", ".join(f"#{state[k].get('no', '-')}" for k in open_keys)
                reason = (f"กำลังติดตามสัญญาณ {len(open_keys)} ไม้ ({tags}) ครบเพดาน {config.MAX_OPEN_SIGNALS} ไม้ "
                          "จึงไม่ออกสัญญาณใหม่")
            decisions.append((it, "tracking", reason))
            continue
        if newest is not None and newest.get("date") == today.isoformat():
            decisions.append((it, "already_today", "วันนี้ออกสัญญาณของสัญลักษณ์นี้ไปแล้ว (วันละ 1 สัญญาณ)"))
            continue
        if not (it.signal and it.plan):
            decisions.append((it, *decision_log.rule_decision(it)))
            continue
        reason = filters.check_new_signal(it.symbol, now.astimezone(timezone.utc))
        if reason:
            key = f"hold:{it.symbol}"
            if state.get(key, {}).get("date") != today.isoformat():
                state[key] = {"date": today.isoformat(), "reason": reason, "at": stamp, "symbol": it.symbol}
                add("held", fmt_held(it, reason, thai), it.side or "buy")
                told.add(it.symbol)
            log.info("%s: signal held back: %s", it.symbol, reason)
            decisions.append((it, "held", f"ครบทุกเงื่อนไข แต่ตัวกรองให้รอ: {reason}"))
            continue
        rec = _record(it, now)
        rec["no"] = next_signal_no(state_path)
        rec["strategy_version"] = decision_log.strategy_version()
        decisions.append((it, "signal", f"ครบทุกเงื่อนไข ออกสัญญาณ #{rec['no']} ที่ราคา {rec['entry']}"))
        if newest is not None and newest.get("status") in TRACKING:
            state[_older_key(it.symbol, newest)] = newest          # still followed, now under its number
        state[it.symbol] = rec
        add("new", fmt_new(rec, thai), side_of(rec))
        told.add(it.symbol)
        if config.EA_BRIDGE_ENABLED and it.source == "mt5":
            from . import telegram_commands
            keyboards[len(messages) - 1] = telegram_commands.signal_keyboard(it.symbol, rec["date"])
        log.info("%s: NEW %s signal entry=%s stop=%s partial=%s", it.symbol, rec["side"], rec["entry"], rec["stop"], rec["partial_level"])

    notes: list[str] = []                  # level notes: the owner only, never the groups
    if config.LEVEL_NOTICE:
        try:
            notes = level_notice.check(decisions, now, told, _aux_path(state_path, "level_notices.json"), thai)
        except Exception:  # noqa: BLE001 - a note must never stop the watch
            log.exception("level notes failed")

    save_state(state, state_path)
    if state_path is None:
        decision_log.record(decisions, now)
        export_chart_file(state, now)
    if state_path is None:
        try:
            path = day_file(today)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(list(visible_records(state, today).values()), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:
            log.warning("could not write %s: %s", day_file(today), exc)

    if send:
        # owner: every alert (with the confirm buttons); groups: only the kinds in GROUP_ALERTS, plain text
        for i, (m, kind, side) in enumerate(zip(messages, kinds, sides)):
            tg.send_alert(m, kind, reply_markup=keyboards.get(i), groups=side != "sell" or config.GROUP_SELL_ALERTS)
        for note in notes:
            tg.send_message(note, admin_only=True)         # the owner's chat only, whatever GROUP_ALERTS says
    return messages + notes
