"""Paper mode: rule files followed forward on new bars, with no order anywhere.

Each entry of PAPER_RULES (a rule file of rule_lab.py and a timeframe) is a paper run. From the bar
that was forming when the run was first seen, the rule lab's own engine replays the strategy over
the bars that have closed since, and what it returns is the paper record: the closed trades, the
trade still open, and what the next bar's open will do. Backtest, sweep and paper are therefore
one engine with one set of assumptions: entry at the next bar's open, a fixed cost per round trip,
a bar that touches stop and target counts as the stop.

Why a replay and not a second engine that remembers its position. Nothing is lost while MT5 or the
bot is off: the bars of that time are replayed when both are back. And the record can be checked at
any moment against the lab (check_paper.py does). The replay always starts at the same bar, well
before the run began (the anchor), so the indicators come out the same on every pass; if a pass
ever disagrees with what was recorded (the broker changed its history), the record follows the
bars and the run counts the revision.

Only bars that have closed are read, so a trade shows up at most one bar after it happened.

What this module can touch: it reads bars from MT5 and rule files, and writes
data/paper_rules.json and data/paper_events.jsonl. It does not import the EA bridge and has no way
to write an order request.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import config, mt5_source

log = logging.getLogger(__name__)

UTC = timezone.utc
BKK = ZoneInfo("Asia/Bangkok")
TIMEFRAMES = {"M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240}       # what a paper run may use, in minutes
GRACE_S = 20                  # the newest bar counts as closed this long after its end (any older bar is closed)
MARGIN = 50                   # bars kept before the warm-up, so the anchor never sits on its edge
SHORT_HISTORY_PASSES = 3      # passes with history that does not reach the anchor before the anchor is moved
MIN_TRADES = 30               # below this the record is too short to read anything from
RECENT = 10                   # closed trades shown per run
KEPT_ENDED = 20
SIDE_TH = {"long": "ซื้อ", "short": "ขาย"}
REASON_TH = {"stop": "ชน SL", "target": "ถึง TP", "rule": "กฎปิดไม้", "opposite": "สัญญาณฝั่งตรงข้าม", "time": "ครบจำนวนแท่ง",
             "daily_close": "ปิดประจำวัน", "weekend": "ปิดก่อนสุดสัปดาห์"}
NOTE_TH = "เทรดกระดาษคือการเดินกฎกับราคาจริงโดยไม่ส่งคำสั่ง ผลที่ได้ไม่ใช่กำไรขาดทุนจริง และไม่ใช่คำแนะนำการลงทุน"


class PaperError(Exception):
    """A run that cannot go on right now; the message is for the owner, in Thai."""


def state_file() -> Path:
    return config.DATA_DIR / "paper_rules.json"


def events_file() -> Path:
    return config.DATA_DIR / "paper_events.jsonl"


def _lab():
    """rule_lab.py lives next to the scheduler, outside this package."""
    root = str(config.PROJECT_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    import rule_lab

    return rule_lab


# What is on paper ----------------------------------------------------------------------
@dataclass(frozen=True)
class Spec:
    path: Path
    timeframe: str
    symbol: str
    text: str                     # as written in PAPER_RULES


def specs() -> tuple[list[Spec], list[str]]:
    """The runs asked for in PAPER_RULES ("file@timeframe" or "file@timeframe@symbol"), and what could not be read."""
    good, bad = [], []
    default = next((s for s in config.SPECIAL_WATCHLIST if ":" not in s and "=" not in s), "XAUUSD")
    for raw in config.PAPER_RULES:
        parts = [p.strip() for p in raw.split("@")]
        if len(parts) not in (2, 3) or not all(parts):
            bad.append(f"{raw}: ต้องเขียนเป็น ไฟล์กฎ@กรอบเวลา เช่น rules/ema9_21_rsi.txt@M15")
            continue
        tf = parts[1].upper()
        if tf not in TIMEFRAMES:
            bad.append(f"{raw}: กรอบเวลา {tf} ใช้กับโหมดกระดาษไม่ได้ (ใช้ได้: {', '.join(TIMEFRAMES)})")
            continue
        path = Path(parts[0])
        good.append(Spec(path if path.is_absolute() else config.PROJECT_ROOT / path, tf, (parts[2] if len(parts) == 3 else default).upper(), raw))
    return good, bad


def fingerprint(rules: dict, s, timeframe: str, symbol: str) -> str:
    """Changes when anything that decides a trade changes; a new name or note does not count."""
    body = {k: v for k, v in asdict(s).items() if k not in ("name", "note", "long", "short", "exit_long", "exit_short")}
    body.update({k: str(v) for k, v in rules.items()}, timeframe=timeframe, symbol=symbol)
    return hashlib.sha1(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()[:12]


# State ---------------------------------------------------------------------------------
def load(path: Path | None = None) -> dict:
    p = path or state_file()
    try:
        state = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    state.setdefault("runs", {})
    state.setdefault("ended", [])
    state.setdefault("errors", [])
    return state


def save(state: dict, path: Path | None = None) -> None:
    p = path or state_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    os.replace(tmp, p)                                   # the dashboard reads this file from another process


def _event(kind: str, run: dict, now: datetime, **more) -> None:
    """What was learned on which pass: the record itself is replaced on every pass, this is kept."""
    try:
        events_file().parent.mkdir(parents=True, exist_ok=True)
        with events_file().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": now.isoformat(timespec="seconds"), "kind": kind, "run": run["key"], "id": run["fingerprint"], **more},
                                ensure_ascii=False) + "\n")
    except OSError:
        log.exception("paper: could not write %s", events_file())


# Time ----------------------------------------------------------------------------------
def _server_now(now: datetime) -> int:
    """This moment on the broker's clock, as MT5 stamps a bar."""
    return int(mt5_source.utc_to_server(now).timestamp())


def _iso(server_epoch: int | float) -> str:
    return mt5_source.server_to_utc(server_epoch).isoformat(timespec="seconds")


def _iso_text(server_text: str) -> str:
    """The lab writes a bar's time as the broker's wall clock; the record keeps real UTC."""
    return _iso(datetime.fromisoformat(server_text[:19]).replace(tzinfo=UTC).timestamp())


def closed_count(rates, step_s: int, server_now: int) -> int:
    """How many of the rows are bars that have closed. Only the newest can still be forming."""
    if rates is None or not len(rates):
        return 0
    return len(rates) if int(rates["time"][-1]) + step_s + GRACE_S <= server_now else len(rates) - 1


def _when(iso: str | None) -> str:
    return f"{datetime.fromisoformat(iso).astimezone(BKK):%d/%m %H:%M}" if iso else "-"


# One run ---------------------------------------------------------------------------------
def _begin(spec: Spec, s, rules: dict, mt5, now: datetime) -> dict:
    """A new run: flat, counting from the bar that is forming now."""
    lab = _lab()
    need, step_s = lab.warmup_bars(s, rules), TIMEFRAMES[spec.timeframe] * 60
    mt5.symbol_select(spec.symbol, True)
    rates = mt5.copy_rates_from_pos(spec.symbol, getattr(mt5, f"TIMEFRAME_{spec.timeframe}"), 0, need + MARGIN + 2)
    if rates is None or len(rates) < need + 2:
        raise PaperError(f"MT5 มีแท่ง {spec.timeframe} ของ {spec.symbol} ไม่พอสำหรับกฎนี้ (ต้องมีอย่างน้อย {need + 2} แท่ง)")
    server_now = _server_now(now)
    n = closed_count(rates, step_s, server_now)
    # by the clock when the terminal's newest bar is an older one: no tick yet, a closed market, or a terminal that has
    # just been opened and still shows the bars it had when it was closed (counting from there would start in the past)
    start = max(int(rates["time"][n]) if n < len(rates) else int(rates["time"][-1]) + step_s, server_now // step_s * step_s)
    info = mt5.symbol_info(spec.symbol)
    return {"key": f"{s.name}@{spec.timeframe}@{spec.symbol}", "name": s.name, "note": s.note, "file": spec.text.split("@")[0].strip(),
            "timeframe": spec.timeframe, "symbol": spec.symbol, "fingerprint": fingerprint(rules, s, spec.timeframe, spec.symbol),
            "rules": {k: str(v) for k, v in rules.items()}, "settings": {k: v for k, v in asdict(s).items() if k not in lab.RULE_KEYS + ("name", "note")},
            "cost": float(config.PAPER_COST), "digits": int(info.digits) if info is not None else 2,
            "created": now.isoformat(timespec="seconds"), "start": start, "start_utc": _iso(start), "anchor": int(rates["time"][0]),
            "need": need, "trades": [], "open": None, "pending": 0, "bars": 0, "last_bar": None, "price": None, "updated": None,
            "stats": {"trades": 0}, "revised": 0, "reanchored": 0, "short_history": 0, "problem": None}


def _replay(run: dict, s, rules: dict, mt5, now: datetime) -> list[str]:
    """Bring one run up to the last closed bar. Returns the messages about what is new."""
    lab = _lab()
    import rule_lang

    tf, symbol, step_s = run["timeframe"], run["symbol"], TIMEFRAMES[run["timeframe"]] * 60
    server_now = _server_now(now)
    # from one second before the anchor: the anchor bar comes back whether or not the terminal counts the moment asked for
    rates = mt5.copy_rates_range(symbol, getattr(mt5, f"TIMEFRAME_{tf}"), datetime.fromtimestamp(run["anchor"] - 1, UTC),
                                 datetime.fromtimestamp(server_now + 2 * 86400, UTC))
    if rates is None or not len(rates):
        raise PaperError(f"MT5 ไม่ส่งแท่ง {tf} ของ {symbol} มาให้")
    times = np.asarray(rates["time"], "int64")
    if int(times[0]) != run["anchor"]:                    # the history no longer reaches the bar the replay starts at
        run["short_history"] = run.get("short_history", 0) + 1
        before = int(np.searchsorted(times, run["start"]))
        if run["short_history"] < SHORT_HISTORY_PASSES:
            raise PaperError(f"แท่ง {tf} ย้อนหลังใน MT5 ยังมาไม่ครบ จะลองใหม่รอบหน้า")
        if before < run["need"]:
            raise PaperError(f"ประวัติแท่ง {tf} ใน MT5 สั้นกว่าที่กฎต้องใช้ก่อนวันเริ่ม (มี {before} ต้องมี {run['need']} แท่ง)")
        log.warning("paper %s: history starts later than the anchor; the replay now starts at %s", run["key"], _iso(int(times[0])))
        run["anchor"], run["reanchored"] = int(times[0]), run.get("reanchored", 0) + 1
        _event("reanchored", run, now, anchor=_iso(int(times[0])))
    run["short_history"] = 0
    n = closed_count(rates, step_s, server_now)
    first = int(np.searchsorted(times[:n], run["start"]))            # the first bar whose close may give a signal
    run["updated"] = now.isoformat(timespec="seconds")
    if first >= n:                                                    # no bar has closed since the run began
        return []
    if first < run["need"]:
        raise PaperError(f"มีแท่งก่อนวันเริ่มแค่ {first} แท่ง ไม่พอให้ค่าอินดิเคเตอร์นิ่ง (ต้องมี {run['need']})")
    bars = pd.DataFrame({k: np.asarray(rates[k][:n], float) for k in ("open", "high", "low", "close")},
                        index=pd.to_datetime(times[:n], unit="s"))
    plan = lab.build_plan(rule_lang.Frame(bars, config.MT5_SERVER_TZ), s, rules)
    end: dict = {}
    trades, _ = lab.simulate(lab.engine.prepare(bars, TIMEFRAMES[tf]), plan, s, run["cost"], "next_open", symbol, first, end=end)
    fresh = [{"side": t.side, "entry_time": _iso_text(t.entry_time), "entry": t.entry, "stop": t.stop, "target": t.target,
              "exit_time": _iso_text(t.exit_time), "exit": t.exit_price, "reason": t.exit_reason, "r": t.r_multiple,
              "pct": t.pct_return, "bars": t.bars_held} for t in trades]
    close = float(bars["close"].iloc[-1])
    pos = end["position"]
    if pos:
        sign = 1 if pos["side"] == "long" else -1
        result = sign * (close - pos["entry"]) - run["cost"]         # what closing at the last close would give
        pos = {"side": pos["side"], "entry_time": _iso_text(pos["entry_time"]), "entry": pos["entry"], "stop": pos["stop"],
               "target": pos["target"], "bars": pos["bars_held"], "closing": pos["closing"],
               "now_pct": result / pos["entry"] * 100.0, "now_r": result / pos["risk"]}

    messages: list[str] = []
    was = run["trades"]
    if fresh[:len(was)] != was:                                       # what was recorded no longer follows from the bars
        at = next((k for k, (a, b) in enumerate(zip(was, fresh)) if a != b), min(len(was), len(fresh)))
        run["revised"] = run.get("revised", 0) + 1
        log.warning("paper %s: the record changed from trade %d on (the bars of the past are not what they were)", run["key"], at + 1)
        _event("revised", run, now, from_trade=at + 1, recorded=len(was), replayed=len(fresh))
        messages.append(f"🧾 กระดาษ · {_title(run)}\nบันทึกถูกคำนวณใหม่ตั้งแต่ไม้ที่ {at + 1} เพราะแท่งราคาย้อนหลังจากโบรกเกอร์เปลี่ยน")
        new = []
    else:
        new = fresh[len(was):]
    run.update(trades=fresh, bars=n - first, last_bar=_iso(int(times[n - 1]) + step_s), price=close, pending=int(end["pending"]),
               stats=_stats(lab, trades))
    for t in new:
        _event("closed", run, now, trade=t)
        messages.append(fmt_closed(run, t))
    if pos and (run["open"] or {}).get("entry_time") != pos["entry_time"]:
        _event("opened", run, now, position={k: pos[k] for k in ("side", "entry_time", "entry", "stop", "target")})
        messages.append(fmt_opened(run, pos))
    run["open"] = pos
    return messages


def _stats(lab, trades: list) -> dict:
    m = lab.summarise(trades)
    if not m.get("trades"):
        return {"trades": 0}
    keys = ("trades", "win_rate_pct", "total_pct", "avg_pct", "avg_pct_se", "total_r", "avg_r", "avg_r_se", "max_drawdown_r",
            "longest_losing_streak")
    return {k: (None if isinstance(m.get(k), float) and not np.isfinite(m[k]) else m.get(k)) for k in keys}


# One pass over every run ---------------------------------------------------------------
def tick(now: datetime | None = None, send: bool = True, state_path: Path | None = None) -> list[str]:
    """Bring every paper run up to date. Returns the messages (sent to the owner only with PAPER_NOTIFY)."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    lab = _lab()
    import rule_lang

    wanted, errors = specs()
    state = load(state_path)
    connected = mt5_source.connect()
    mt5 = mt5_source._mt5() if connected else None
    messages: list[str] = []
    seen: set[str] = set()
    for spec in wanted:
        try:
            if not spec.path.exists():
                raise rule_lang.RuleError(f"ไม่พบไฟล์กฎ {spec.path.name}")
            s = lab.read_strategy(spec.path)
            rules = s.check()
        except rule_lang.RuleError as exc:
            errors.append(f"{spec.text}: {exc}")
            seen.update(k for k, r in state["runs"].items() if r.get("spec") == spec.text)      # a broken file ends nothing
            continue
        key = f"{s.name}@{spec.timeframe}@{spec.symbol}"
        if key in seen:
            errors.append(f"{spec.text}: มีอีกรายการชื่อ {s.name} บน {spec.symbol} {spec.timeframe} อยู่แล้ว ตั้งชื่อ (name:) ให้ต่างกัน")
            continue
        seen.add(key)
        run = state["runs"].get(key)
        if run is not None and run["fingerprint"] != fingerprint(rules, s, spec.timeframe, spec.symbol):
            _end(state, key, "กฎในไฟล์ถูกแก้ จึงเริ่มนับใหม่", now)
            run = None
        if mt5 is None:
            continue                                                  # bars come from MT5 alone; the run waits
        try:
            if run is None:
                run = state["runs"][key] = _begin(spec, s, rules, mt5, now)
                log.info("paper %s: started, counting from the bar of %s", key, run["start_utc"])
                _event("started", run, now, start=run["start_utc"], rules=run["rules"], settings=run["settings"], cost=run["cost"])
            run["spec"] = spec.text
            messages += _replay(run, s, rules, mt5, now)
            run["problem"] = None
        except PaperError as exc:
            if run is not None:
                run["problem"] = str(exc)
            else:
                errors.append(f"{spec.text}: {exc}")
        except Exception as exc:  # noqa: BLE001 - one run must not stop the others
            log.exception("paper %s failed", key)
            if run is not None:
                run["problem"] = f"คำนวณไม่สำเร็จ: {exc}"
    for key in [k for k in state["runs"] if k not in seen]:
        _end(state, key, "ถอดออกจาก PAPER_RULES", now)
    state["errors"] = errors
    state["connected"] = bool(connected)
    state["checked"] = now.isoformat(timespec="seconds")
    save(state, state_path)
    if send and config.PAPER_NOTIFY and messages:
        from . import telegram_notify as tg

        for m in messages:
            tg.send_message(m, admin_only=True)
    return messages


def _end(state: dict, key: str, why: str, now: datetime) -> None:
    run = state["runs"].pop(key)
    run.update(ended=now.isoformat(timespec="seconds"), ended_why=why)
    state["ended"] = ([run] + state["ended"])[:KEPT_ENDED]
    log.info("paper %s: ended (%s)", key, why)
    _event("ended", run, now, why=why, trades=len(run["trades"]))


# Text ------------------------------------------------------------------------------------
def _title(run: dict) -> str:
    return f"{run['name']} · {run['symbol']} {run['timeframe']}"


def _px(run: dict, v: float | None) -> str:
    return "-" if v is None else f"{v:,.{run.get('digits', 2)}f}"


def fmt_opened(run: dict, pos: dict) -> str:
    target = f"TP {_px(run, pos['target'])}" if pos["target"] is not None else "ไม่ตั้ง TP"
    return (f"🧾 กระดาษ · {_title(run)}\nเปิดไม้{SIDE_TH[pos['side']]} (สมมุติ) ที่ {_px(run, pos['entry'])} เมื่อ {_when(pos['entry_time'])} น.\n"
            f"SL {_px(run, pos['stop'])} · {target} · ไม่มีคำสั่งส่งไป MT5")


def fmt_closed(run: dict, t: dict) -> str:
    m = run["stats"]
    return (f"🧾 กระดาษ · {_title(run)}\nปิดไม้{SIDE_TH[t['side']]} (สมมุติ) ที่ {_px(run, t['exit'])} เมื่อ {_when(t['exit_time'])} น."
            f" ({REASON_TH.get(t['reason'], t['reason'])}) เข้า {_px(run, t['entry'])}\n"
            f"ผล {t['pct']:+.2f}% ของราคา = {t['r']:+.2f}R หลังหักต้นทุน {run['cost']:g}\n"
            f"รวม {m['trades']} ไม้ {m['total_pct']:+.2f}% ({m['total_r']:+.2f}R)")


def run_lines(run: dict) -> list[str]:
    """One run as a few lines of text."""
    out = [f"• {_title(run)} · เริ่ม {_when(run['start_utc'])} น."]
    m = run["stats"]
    if m.get("trades"):
        band = f" ±{2 * m['avg_pct_se']:.3f}" if m.get("avg_pct_se") is not None else ""
        out.append(f"  ปิดแล้ว {m['trades']} ไม้ ชนะ {m['win_rate_pct']:.0f}% · รวม {m['total_pct']:+.2f}% ของราคา ({m['total_r']:+.2f}R)"
                   f" · เฉลี่ยต่อไม้ {m['avg_pct']:+.3f}%{band}")
    else:
        out.append("  ยังไม่มีไม้ที่ปิด")
    pos = run.get("open")
    if pos:
        closing = f" · จะปิดที่ราคาเปิดแท่งถัดไป ({REASON_TH.get(pos['closing'], pos['closing'])})" if pos.get("closing") else ""
        out.append(f"  เปิดอยู่: {SIDE_TH[pos['side']]} {_px(run, pos['entry'])} ({_when(pos['entry_time'])}) SL {_px(run, pos['stop'])}"
                   f" · ถ้าปิดที่แท่งล่าสุด {pos['now_pct']:+.2f}%{closing}")
    if run.get("pending"):
        out.append(f"  แท่งล่าสุดให้สัญญาณ{SIDE_TH['long' if run['pending'] > 0 else 'short']}: จะเปิดที่ราคาเปิดแท่งถัดไป")
    if run.get("last_bar"):
        out.append(f"  อ่านถึงแท่งที่ปิด {_when(run['last_bar'])} น. ({run['bars']} แท่ง) · ต้นทุนสมมุติ {run['cost']:g} ต่อรอบ")
    else:
        out.append("  ยังไม่มีแท่งที่ปิดหลังเริ่ม")
    if run.get("revised"):
        out.append(f"  บันทึกถูกคำนวณใหม่ {run['revised']} ครั้ง (แท่งราคาย้อนหลังของโบรกเกอร์เปลี่ยน)")
    if run.get("problem"):
        out.append(f"  ⚠ {run['problem']}")
    if 0 < m.get("trades", 0) < MIN_TRADES:
        out.append(f"  ยังไม่ถึง {MIN_TRADES} ไม้ ผลยังบอกอะไรไม่ได้")
    return out


def status_text(state: dict | None = None) -> str:
    """Every paper run as a Telegram message. Reads the saved record; MT5 is not needed."""
    state = state if state is not None else load()
    lines = ["🧾 เทรดกระดาษ: เดินกฎกับราคาจริง ไม่ส่งคำสั่ง"]
    if not config.PAPER_ENABLED:
        return "\n".join(lines + ["โหมดกระดาษปิดอยู่ (PAPER_ENABLED=false)"])
    wanted, _ = specs()
    for run in state["runs"].values():
        lines += run_lines(run)
    waiting = [s.text for s in wanted if not any(r.get("spec") == s.text for r in state["runs"].values())]
    not_read = {e.split(":", 1)[0] for e in state.get("errors", [])}
    for text in waiting:
        if text not in not_read:
            lines.append(f"• {text} · รอ MT5 เปิดเพื่อเริ่ม")
    for e in state.get("errors", []):
        lines.append(f"⚠ {e}")
    if not wanted and not state["runs"]:
        lines.append("ยังไม่มีกฎในรายการ (ตั้ง PAPER_RULES ใน .env เช่น rules/ema9_21_rsi.txt@M15)")
    if state["runs"] and state.get("connected") is False:
        lines.append("MT5 ปิดอยู่ เมื่อเปิดแล้วจะเดินแท่งที่ค้างไว้ให้ครบเอง")
    lines.append(NOTE_TH)
    return "\n".join(lines)


def snapshot() -> dict:
    """What the dashboard shows: every run with its numbers, its open trade and its latest closed trades."""
    state = load()
    wanted, _ = specs()
    runs = []
    for run in state["runs"].values():
        keep = {k: run.get(k) for k in ("key", "name", "note", "file", "timeframe", "symbol", "rules", "settings", "cost", "digits", "created",
                                        "start_utc", "bars", "last_bar", "price", "updated", "stats", "open", "pending", "revised",
                                        "reanchored", "problem")}
        keep["recent"] = run["trades"][-RECENT:][::-1]
        keep["too_few"] = run["stats"].get("trades", 0) < MIN_TRADES
        runs.append(keep)
    started = {r.get("spec") for r in state["runs"].values()}
    not_read = {e.split(":", 1)[0] for e in state.get("errors", [])}
    return {"ok": True, "enabled": config.PAPER_ENABLED, "notify": config.PAPER_NOTIFY, "runs": runs,
            "waiting": [s.text for s in wanted if s.text not in started and s.text not in not_read],
            "errors": state.get("errors", []), "connected": state.get("connected"), "checked": state.get("checked"),
            "ended": [{k: r.get(k) for k in ("key", "name", "timeframe", "symbol", "start_utc", "ended", "ended_why", "stats")} for r in state["ended"]],
            "min_trades": MIN_TRADES, "note": NOTE_TH}
