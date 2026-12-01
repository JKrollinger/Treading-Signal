"""Analysis card: what the chart of one symbol and timeframe reads right now, as a few numbers
and two "if ... then ..." scenarios. It reads; it is not a signal and it never gives an order.

The layout follows the card Vembit's chat assistant shows: trend, volatility, how many indicators
agree, and a way up and a way down, each with the level that cancels it. Three things are added,
all because of what that card showed on a Saturday (flat gold bars from a closed market, read as
"strong uptrend" with an ATR of 0.18):

* the card says how old its last price is, and reads nothing from bars that do not move;
* only finished bars are read, never the one still forming;
* it says what the bot's own tested rule says of the same market, so that a scenario is not taken
  for a signal. Buying a break of a recent high is the kind of rule the rule lab found no edge in
  on gold; the levels are places to look at, nothing more.

``build`` works on bars it is given (UTC opening times), ``load`` fetches them from MT5 and
``format_th`` turns a card into the Telegram text. The indicator formulas are those of
rule_lang.py (check_market_card.py compares the two).
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import config

log = logging.getLogger(__name__)

BKK = ZoneInfo("Asia/Bangkok")
BAR_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}
TIMEFRAMES = ("M5", "M15", "H1", "H4")      # what the card is offered for
BARS = 1000                                 # enough for EMA 200 to forget where it started
MIN_BARS = 60
EMA200_MIN_BARS = 400
SWING = 20                                  # bars in "the recent high / low"
FLAT_LOOK, FLAT_SHARE = 30, 0.5             # this share of the last bars with high == low: a feed that is not moving
LEVEL_GAP, LEVEL_MERGE = 0.25, 0.15         # in ATRs: how far a level must be from the price, and from the next level
VOTES_NEEDED = 0.6                          # share of the indicators that must agree for a bias
# In ATRs: a gap smaller than this counts for neither side. Without it a price hovering on its averages
# changes "side" with every bar.
PRICE_BAND, EMA_BAND, MACD_BAND = 0.25, 0.05, 0.02
NOTE_TH = "การ์ดนี้นับตัวชี้วัดและระดับราคา ไม่ใช่สัญญาณเทรด ไม่ใช่การทำนาย และไม่ใช่คำแนะนำการลงทุน"
TREND_TH = {"up_strong": "ขาขึ้นแรง", "up": "ขาขึ้น", "side": "ไซด์เวย์", "down": "ขาลง", "down_strong": "ขาลงแรง"}
VOL_TH = {"low": "ต่ำ", "normal": "ปกติ", "high": "สูง"}
BIAS_TH = {"bull": "ฝั่งขึ้น", "bear": "ฝั่งลง", "neutral": "ไม่ชัด"}


# Indicators (the formulas of rule_lang.py) ---------------------------------------------
def _ema(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x).ewm(span=n, adjust=False).mean().to_numpy()


def _rma(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x).ewm(alpha=1.0 / n, adjust=False).mean().to_numpy()


def indicators(bars: pd.DataFrame) -> dict[str, np.ndarray]:
    """One value per bar for everything the card reads."""
    h, l, c = (bars[k].to_numpy(float) for k in ("high", "low", "close"))
    before = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(np.abs(h - before), np.abs(l - before)))
    change = np.r_[0.0, np.diff(c)]
    gain, loss = _rma(np.maximum(change, 0.0), 14), _rma(np.maximum(-change, 0.0), 14)
    up, down = np.r_[0.0, np.diff(h)], np.r_[0.0, -np.diff(l)]
    macd = _ema(c, 12) - _ema(c, 26)
    mid = pd.Series(c).rolling(20).mean().to_numpy()
    sd = pd.Series(c).rolling(20).std(ddof=0).to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        rsi = np.where(gain + loss > 0, 100.0 * gain / (gain + loss), 50.0)
        tr_n = _rma(tr, 14)
        pdi = 100.0 * _rma(np.where((up > down) & (up > 0), up, 0.0), 14) / tr_n
        mdi = 100.0 * _rma(np.where((down > up) & (down > 0), down, 0.0), 14) / tr_n
        moved = pdi + mdi                                   # next to nothing: no direction, not "all one way"
        adx = _rma(np.where(moved > 1e-9, 100.0 * np.abs(pdi - mdi) / np.where(moved > 1e-9, moved, 1.0), 0.0), 14)
    return {"ema20": _ema(c, 20), "ema50": _ema(c, 50), "ema200": _ema(c, 200), "rsi": rsi, "atr": _rma(tr, 14),
            "macd": macd, "macd_signal": _ema(macd, 9), "macd_hist": macd - _ema(macd, 9),
            "bb_upper": mid + 2 * sd, "bb_mid": mid, "bb_lower": mid - 2 * sd, "adx": adx, "plus_di": pdi, "minus_di": mdi}


# The card ------------------------------------------------------------------------------
def _round_step(price: float) -> float:
    """The spacing of "round numbers" for a price of this size: 50 for gold at 3,650."""
    return 5 * 10 ** (math.floor(math.log10(price)) - 2) if price > 0 else 0.0


def _levels(candidates: list[tuple[str, float]], price: float, atr: float, above: bool) -> list[dict]:
    """The two nearest levels on one side of the price. A level closer than ``LEVEL_GAP`` ATRs is
    passed over, levels within ``LEVEL_MERGE`` ATRs of each other count as one, and a side with
    fewer than two is filled up one ATR at a time."""
    sign = 1.0 if above else -1.0
    side = sorted(((name, value) for name, value in candidates if sign * (value - price) >= LEVEL_GAP * atr),
                  key=lambda item: sign * (item[1] - price))
    out: list[dict] = []
    for name, value in side:
        if out and abs(value - out[-1]["value"]) < LEVEL_MERGE * atr:
            out[-1]["name"] += " / " + name
            continue
        if len(out) == 2:
            break
        out.append({"name": name, "value": float(value), "measured": True})
    while len(out) < 2:
        base = out[-1]["value"] if out else price
        out.append({"name": "ห่างออกไป 1 ATR", "value": float(base + sign * atr), "measured": False})
    for level in out:
        level["away"] = abs(level["value"] - price)
        level["away_atr"] = level["away"] / atr
    return out


def build(bars: pd.DataFrame, daily: pd.DataFrame | None = None, *, symbol: str, timeframe: str = "M15",
          now: datetime | None = None, last_tick: datetime | None = None, price: float | None = None,
          digits: int = 2, name: str | None = None) -> dict:
    """The card for bars whose index is the UTC time each bar opened. ``daily`` (the broker's day
    bars, the last one being the current day) adds the two latest days' highs and lows as levels;
    ``last_tick`` and ``price`` are the newest quote, when there is one."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    step = timedelta(minutes=BAR_MINUTES[timeframe])
    card: dict = {"ok": False, "symbol": symbol, "name": name or symbol, "timeframe": timeframe, "digits": int(digits),
                  "made": now.isoformat(timespec="seconds"), "note": NOTE_TH}
    if bars is None or not len(bars):
        return {**card, "reason": "ไม่มีแท่งราคา"}
    opened = pd.DatetimeIndex(bars.index)
    if opened.tz is not None:
        opened = opened.tz_convert("UTC").tz_localize(None)
    bars = bars.set_axis(opened)
    if opened[-1].to_pydatetime().replace(tzinfo=timezone.utc) + step > now:
        bars = bars.iloc[:-1]                              # still forming: its close is not a close yet
    if len(bars) < MIN_BARS:
        return {**card, "reason": f"แท่งราคาที่ปิดแล้วมี {len(bars)} แท่ง ไม่พอสำหรับคำนวณ (ต้องมีอย่างน้อย {MIN_BARS})"}
    closed_at = bars.index[-1].to_pydatetime().replace(tzinfo=timezone.utc) + step
    seen = max(closed_at, last_tick.astimezone(timezone.utc)) if last_tick else closed_at
    age_min = max(0.0, (now - seen).total_seconds() / 60)
    # without a quote the last finished bar is all there is to go by, and in an open market it
    # ended less than one bar ago
    fresh_for = config.STALE_QUOTE_MIN + (0 if last_tick else BAR_MINUTES[timeframe])
    card.update({"bars": len(bars), "last_bar_close": closed_at.isoformat(timespec="seconds"),
                 "price_time": seen.isoformat(timespec="seconds"), "age_min": age_min,
                 "market_open": age_min <= fresh_for})
    h, l, c = (bars[k].to_numpy(float) for k in ("high", "low", "close"))
    flat = float(np.mean(h[-FLAT_LOOK:] == l[-FLAT_LOOK:]))
    if flat >= FLAT_SHARE:
        return {**card, "reason": f"{flat * 100:.0f}% ของ {FLAT_LOOK} แท่งล่าสุดไม่ขยับเลย (ฟีดค้างหรือแท่งช่วงตลาดปิด) จึงไม่อ่านค่าจากข้อมูลนี้"}

    ind = indicators(bars)
    last = {k: float(v[-1]) for k, v in ind.items()}
    close, atr = float(c[-1]), last["atr"]
    if not np.isfinite(atr) or atr <= 0:
        return {**card, "reason": "คำนวณ ATR ไม่ได้ (ราคาไม่ขยับ)"}
    ref = float(price) if price else close
    has200 = len(bars) >= EMA200_MIN_BARS
    typical = float(np.median(ind["atr"][-500:]))
    vol = "low" if atr < 0.75 * typical else "high" if atr > 1.35 * typical else "normal"

    up = close > last["ema50"] and last["ema20"] > last["ema50"] + EMA_BAND * atr
    down = close < last["ema50"] and last["ema20"] < last["ema50"] - EMA_BAND * atr
    lined = (not has200) or (up and last["ema50"] > last["ema200"]) or (down and last["ema50"] < last["ema200"])
    strong = last["adx"] >= 25 and lined
    trend = ("up_strong" if strong else "up") if up else ("down_strong" if strong else "down") if down else "side"

    def vote(label: str, value: float, against: float, text: str, band: float = 0.0) -> dict:
        side = 1 if value > against + band else -1 if value < against - band else 0
        return {"name": label, "vote": side, "text": text}

    px = lambda v: f"{v:,.{digits}f}"                       # noqa: E731
    votes = [
        vote("ราคาปิดเทียบ EMA 50", close, last["ema50"], f"ปิด {px(close)} / EMA50 {px(last['ema50'])}", band=PRICE_BAND * atr),
        vote("EMA 20 เทียบ EMA 50", last["ema20"], last["ema50"], f"EMA20 {px(last['ema20'])} / EMA50 {px(last['ema50'])}", band=EMA_BAND * atr),
        vote("RSI 14", last["rsi"], 50.0, f"RSI {last['rsi']:.0f} (เกิน 55 นับขึ้น ต่ำกว่า 45 นับลง)", band=5.0),
        vote("MACD เทียบเส้นสัญญาณ", last["macd_hist"], 0.0, f"MACD {last['macd']:.2f} / สัญญาณ {last['macd_signal']:.2f}", band=MACD_BAND * atr),
    ]
    if has200:
        votes.append(vote("ราคาปิดเทียบ EMA 200", close, last["ema200"], f"ปิด {px(close)} / EMA200 {px(last['ema200'])}", band=PRICE_BAND * atr))
    bull, bear = sum(v["vote"] > 0 for v in votes), sum(v["vote"] < 0 for v in votes)
    need = math.ceil(VOTES_NEEDED * len(votes))
    bias = "bull" if bull >= need and bull > bear else "bear" if bear >= need and bear > bull else "neutral"

    candidates = [(f"สูงสุด {SWING} แท่ง", float(h[-SWING:].max())), (f"ต่ำสุด {SWING} แท่ง", float(l[-SWING:].min())),
                  ("EMA 50", last["ema50"])]
    if has200:
        candidates.append(("EMA 200", last["ema200"]))
    if daily is not None and len(daily):
        for row, when in zip(reversed(list(daily.tail(2).itertuples())), ("วันล่าสุด", "วันก่อนหน้า")):
            day = f"{pd.Timestamp(row.Index):%d/%m}"
            candidates += [(f"สูงสุด{when} ({day})", float(row.high)), (f"ต่ำสุด{when} ({day})", float(row.low))]
    rounding = _round_step(ref)
    if rounding > 0:
        below = math.floor(ref / rounding) * rounding
        candidates += [(f"เลขกลม {px(v)}", float(v)) for v in (below - rounding, below, below + rounding, below + 2 * rounding)]
    resistance, support = _levels(candidates, ref, atr, True), _levels(candidates, ref, atr, False)

    def scenario(way: list[dict], against: list[dict]) -> dict:
        trigger, target, cancel = way[0], way[1], against[0]
        reach, room = abs(target["value"] - trigger["value"]), abs(trigger["value"] - cancel["value"])
        return {"trigger": trigger, "target": target, "cancel": cancel, "reach": reach, "room": room,
                "ratio": reach / room if room > 0 else None}

    card.update({
        "ok": True, "price": ref, "close": close, "trend": trend, "trend_th": TREND_TH[trend], "adx": last["adx"],
        "volatility": vol, "volatility_th": VOL_TH[vol], "atr": atr, "atr_pct": atr / close * 100, "atr_typical": typical,
        "bias": bias, "bias_th": BIAS_TH[bias], "bull": bull, "bear": bear, "votes": votes, "votes_total": len(votes),
        "votes_needed": need,
        "ema20": last["ema20"], "ema50": last["ema50"], "ema200": last["ema200"] if has200 else None, "rsi": last["rsi"],
        "macd": last["macd"], "macd_signal": last["macd_signal"], "bb_upper": last["bb_upper"], "bb_lower": last["bb_lower"],
        "resistance": resistance, "support": support,
        "up": scenario(resistance, support), "down": scenario(support, resistance),
    })
    return card


def context(symbol: str, now: datetime | None = None) -> dict:
    """What the bot itself says of this symbol: its tested rule's latest decision, whether its time
    and news filter is holding signals back, and the next high-impact US release."""
    from . import decision_log, filters

    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    out: dict = {"rule": None, "held": None, "news": None}
    try:
        row = decision_log._read_latest().get(symbol)
        if row:
            out["rule"] = {"code": row.get("code"), "label": decision_log.LABELS_TH.get(row.get("code"), row.get("code")),
                           "reason": row.get("reason"), "at": row.get("at")}
        out["held"] = filters.check_new_signal(symbol, now)
        ahead = sorted((e for e in filters.weekly_events() if e["currency"] == "USD" and e["time"] > now), key=lambda e: e["time"])
        if ahead:
            out["news"] = {"title": ahead[0]["title"], "time": ahead[0]["time"].isoformat(timespec="seconds"),
                           "in_min": (ahead[0]["time"] - now).total_seconds() / 60}
    except Exception:  # noqa: BLE001 - the card is still worth showing without it
        log.exception("card context failed for %s", symbol)
    return out


def load(symbol: str, timeframe: str = "M15") -> dict:
    """The card from the MT5 terminal on this PC (read-only)."""
    from . import backtest, mt5_source, special

    name = special.display_name(symbol, True)
    if timeframe not in BAR_MINUTES:
        return {"ok": False, "symbol": symbol, "name": name, "timeframe": timeframe, "note": NOTE_TH,
                "reason": f"ไม่รู้จักกรอบเวลา {timeframe} (ใช้ได้: {', '.join(TIMEFRAMES)})"}
    if not mt5_source.connect():
        return {"ok": False, "symbol": symbol, "name": name, "timeframe": timeframe, "note": NOTE_TH,
                "reason": "MT5 ปิดอยู่หรือยังไม่พร้อม การ์ดอ่านแท่งราคาจาก MT5"}
    mt5 = mt5_source._mt5()
    bars = backtest.load_mt5_bars(symbol, timeframe, count=BARS)
    if len(bars):                                           # the broker's clock -> UTC
        idx = pd.DatetimeIndex(bars.index).tz_localize(mt5_source.SERVER_TZ, ambiguous=np.ones(len(bars), bool), nonexistent="shift_forward")
        bars = bars.set_axis(idx.tz_convert("UTC").tz_localize(None))
    daily = backtest.load_mt5_bars(symbol, "D1", count=5)
    tick, info = mt5.symbol_info_tick(symbol), mt5.symbol_info(symbol)
    seen = mt5_source.server_to_utc(int(tick.time)) if tick is not None and tick.time else None
    quote = float(tick.bid) if tick is not None and tick.bid else None
    card = build(bars, daily if len(daily) else None, symbol=symbol, timeframe=timeframe, last_tick=seen, price=quote,
                 digits=int(info.digits) if info is not None else 2, name=name)
    card["context"] = context(symbol)
    return card


def plain(value):
    """A card as JSON takes it: numpy numbers become Python's, and a number that is not finite becomes None
    (``json`` would write NaN, which a browser refuses to read)."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        return float(value) if math.isfinite(value) else None
    return value


def from_rows(rows: list[dict]) -> pd.DataFrame:
    """Bars as the dashboard keeps them ({"t": UTC seconds, "o", "h", "l", "c"}) as the frame ``build`` takes."""
    return pd.DataFrame({"open": [r["o"] for r in rows], "high": [r["h"] for r in rows], "low": [r["l"] for r in rows],
                         "close": [r["c"] for r in rows]}, index=pd.to_datetime([r["t"] for r in rows], unit="s"))


def from_rates(rates) -> pd.DataFrame | None:
    """MT5 day bars (the array ``copy_rates_*`` returns) as a frame indexed by the broker's date."""
    if rates is None or not len(rates):
        return None
    return pd.DataFrame({k: np.asarray(rates[k], float) for k in ("open", "high", "low", "close")},
                        index=pd.to_datetime(np.asarray(rates["time"], "int64"), unit="s"))


# Telegram text ---------------------------------------------------------------------------
def _when(iso: str) -> str:
    return f"{datetime.fromisoformat(iso).astimezone(BKK):%d/%m %H:%M} น."


def _ago(minutes: float) -> str:
    if minutes < 90:
        return f"{minutes:.0f} นาที"
    if minutes < 48 * 60:
        return f"{minutes / 60:.0f} ชม."
    return f"{minutes / 1440:.0f} วัน"


def format_th(card: dict) -> str:
    """The card as a Telegram message."""
    head = f"🧭 การ์ดวิเคราะห์ {card.get('name') or card['symbol']} ({card['symbol']}) · {card['timeframe']}"
    if not card.get("ok"):
        return f"{head}\nยังอ่านไม่ได้: {card.get('reason', 'ไม่ทราบสาเหตุ')}"
    d = card["digits"]
    px = lambda v: f"{v:,.{d}f}"                            # noqa: E731
    mark = {1: "▲", 0: "•", -1: "▼"}
    lines = [head]
    if card["market_open"]:
        lines.append(f"ราคา {px(card['price'])} · แท่งล่าสุดปิด {_when(card['last_bar_close'])} ไทย")
    else:
        lines.append(f"⏸ ตลาดปิดหรือราคาไม่อัปเดตมา {_ago(card['age_min'])} · ราคาล่าสุด {px(card['price'])} ({_when(card['price_time'])} ไทย)"
                     " ระดับด้านล่างคือจุดที่ไว้ดูเมื่อตลาดเปิด")
    lines.append(f"แนวโน้ม: {card['trend_th']} (ADX {card['adx']:.0f}) · ความผันผวน: {card['volatility_th']}"
                 f" (ATR {px(card['atr'])} = {card['atr_pct']:.2f}% ของราคา)")
    agree = card["bull"] if card["bias"] != "bear" else card["bear"]
    side = {"bull": "ชี้ขึ้น", "bear": "ชี้ลง", "neutral": "ชี้ขึ้น"}[card["bias"]]
    tail = "" if card["bias"] != "neutral" else f" ชี้ลง {card['bear']} จึงยังไม่ชัด"
    lines.append(f"ตัวชี้วัด{side} {agree} จาก {card['votes_total']}{tail}: " + "  ".join(f"{mark[v['vote']]} {v['name']}" for v in card["votes"]))

    def way(icon: str, word: str, verb: str, back: str, s: dict) -> str:
        t, g, x = s["trigger"], s["target"], s["cancel"]
        ratio = f" · ระยะไปต่อ {s['ratio']:.1f} เท่าของระยะยกเลิก" if s["ratio"] is not None else ""
        return (f"{icon} {word}: ถ้าแท่ง {card['timeframe']} ปิด{verb} {px(t['value'])} ({t['name']}, ห่าง {px(t['away'])} = {t['away_atr']:.1f} ATR)"
                f" ระดับถัดไป {px(g['value'])} ({g['name']}) · ยกเลิกเมื่อกลับ{back} {px(x['value'])}{ratio}")

    lines.append(way("⬆️", "ทางขึ้น", "เหนือ", "ลงใต้", card["up"]))
    lines.append(way("⬇️", "ทางลง", "ใต้", "ขึ้นเหนือ", card["down"]))
    ctx = card.get("context") or {}
    if ctx.get("rule"):
        rule = ctx["rule"]
        lines.append(f"กฎของบอทที่ทดสอบแล้ว (Trend-join): {rule['label']}" + (f" · {rule['reason']}" if rule.get("reason") else ""))
    if ctx.get("held"):
        lines.append(f"ตัวกรองเวลา/ข่าวของบอท: {ctx['held']}")
    if ctx.get("news"):
        news = ctx["news"]
        lines.append(f"ข่าวแรงสหรัฐถัดไป: {news['title']} {_when(news['time'])} ไทย (อีก {_ago(news['in_min'])})")
    lines.append(card["note"])
    return "\n".join(lines)
