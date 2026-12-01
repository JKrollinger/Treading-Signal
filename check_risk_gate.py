#!/usr/bin/env python
"""Checks the risk gate (premarket_scanner/risk_gate.py) on made-up accounts.

    python check_risk_gate.py

MT5 is replaced by a stand-in whose numbers are easy to work out by hand (gold, 100 ounces a lot:
a 0.5 lot position with its stop 2.00 away loses 100), the data folder and the EA's folder by a
temporary one, the journal by a list of closed trades written here, and Telegram by a list. So the
check never reads the real account, never writes the real stop switch and never sends a message.

What it covers: the three checks of a request (the pause after a run of losses, the number of open
positions, the day's loss if this stop and the open ones were all hit), the readings the dashboard
shows for them, and that the older parts still act as before (the daily and drawdown stops, the
terminal and EA checks, spread, margin).

Exit code 1 when anything differs.
"""
from __future__ import annotations

import csv
import math
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from premarket_scanner import config, ea_bridge, mt5_source, risk_gate, telegram_notify, trade_journal

problems: list[str] = []
checked = 0
sent: list[str] = []


def expect(label: str, got, want) -> None:
    global checked
    checked += 1
    if isinstance(want, float) and isinstance(got, (int, float)):
        ok = math.isclose(float(got), want, rel_tol=1e-9, abs_tol=1e-6)
    else:
        ok = got == want
    if not ok:
        problems.append(f"{label}: got {got!r}, expected {want!r}")


def refused(label: str, text: str | None, *parts: str) -> None:
    """The request was refused, and the refusal says these things."""
    global checked
    checked += 1
    if text is None:
        problems.append(f"{label}: the request was let through")
    elif missing := [p for p in parts if p not in text]:
        problems.append(f"{label}: the refusal lacks {missing}: {text}")


class Obj:
    def __init__(self, **fields):
        self.__dict__.update(fields)


class Terminal:
    """Just enough of the MetaTrader5 module for the gate. Gold: 1 lot = 100 ounces, leverage 100."""
    ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1

    def __init__(self):
        self.balance = self.equity = 10_000.0
        self.margin_free = 9_000.0
        self.positions: list[Obj] = []
        self.connected = self.algo = True
        self.spread_points, self.ask = 20, 2000.0

    def terminal_info(self):
        return Obj(connected=self.connected, trade_allowed=self.algo, commondata_path="")

    def account_info(self):
        return Obj(login=1, balance=self.balance, equity=self.equity, margin_free=self.margin_free, currency="USD")

    def symbol_info(self, symbol):
        return Obj(spread=self.spread_points, point=0.01, trade_tick_size=0.01, trade_tick_value=1.0)

    def symbol_info_tick(self, symbol):
        return Obj(ask=self.ask, bid=self.ask - 0.2, time=0)

    def order_calc_margin(self, kind, symbol, lots, price):
        return lots * 100 * price / 100

    def order_calc_profit(self, kind, symbol, volume, opened, closed):
        return (1 if kind == self.ORDER_TYPE_BUY else -1) * (closed - opened) * 100 * volume

    def positions_get(self):
        return list(self.positions)


def position(side: str = "buy", lots: float = 0.5, opened: float = 2000.0, sl: float = 0.0, profit: float = 0.0) -> Obj:
    return Obj(type=0 if side == "buy" else 1, symbol="XAUUSD", volume=lots, price_open=opened, sl=sl, profit=profit, ticket=1)


def journal(*trades: tuple) -> dict:
    """Closed trades as (minutes ago it closed, result in money[, origin])."""
    now = datetime.now(timezone.utc)
    rows = {}
    for k, (ago, net, *origin) in enumerate(trades):
        closed = now - timedelta(minutes=ago)
        rows[str(k)] = {"id": str(k), "symbol": "XAUUSD", "net": float(net), "origin": origin[0] if origin else "manual",
                        "entry_time": (closed - timedelta(minutes=3)).isoformat(timespec="seconds"),
                        "exit_time": closed.isoformat(timespec="seconds")}
    return {"login": 1, "deposits": 10_000.0, "trades": rows, "account": {"currency": "USD"}}


class World:
    """One made-up account, with every door to the real one closed."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.mt5 = Terminal()
        self.doc = journal()
        config.DATA_DIR = folder / "data"
        config.EA_FILES_DIR = str(folder / "ea")
        config.RISK_GATE_ENABLED, config.RISK_BUDGET_CHECK = True, True
        config.RISK_DAILY_LOSS_PCT, config.RISK_MAX_DRAWDOWN_PCT, config.RISK_MAX_SPREAD_PCT = 2.0, 8.0, 10.0
        config.RISK_MAX_OPEN, config.RISK_LOSS_STREAK, config.RISK_COOLDOWN_MIN, config.EA_REQUEST_MAX_AGE_MIN = 3, 3, 60, 15
        mt5_source.connect = lambda: True
        mt5_source._mt5 = lambda: self.mt5
        ea_bridge.heartbeat_age_seconds = lambda folder=None: self.heartbeat
        trade_journal.load = lambda login: self.doc
        telegram_notify.send_message = lambda text, **kw: sent.append(text) or True
        self.heartbeat = 1.0
        self.reset()

    def reset(self, *trades: tuple) -> "World":
        for path in (self.folder / "data").glob("*"):
            path.unlink()
        for path in (self.folder / "ea").glob("*"):
            path.unlink()
        self.mt5 = Terminal()
        self.doc = journal(*trades)
        self.heartbeat = 1.0
        sent.clear()
        config.RISK_BUDGET_CHECK = True
        config.RISK_DAILY_LOSS_PCT, config.RISK_MAX_OPEN, config.RISK_LOSS_STREAK, config.RISK_COOLDOWN_MIN = 2.0, 3, 3, 60
        return self

    def queue(self, minutes_ago: float = 1.0, lots: float = 0.5, sl: float = 1998.0, done: bool = False) -> None:
        """A request in the EA's folder, answered (``done``) or still waiting."""
        made = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        orders = ea_bridge.orders_file()
        orders.parent.mkdir(parents=True, exist_ok=True)
        new = not orders.exists()
        ident = f"req{int(minutes_ago * 100)}{int(lots * 100)}"
        with orders.open("a", newline="", encoding="ascii") as fh:
            w = csv.DictWriter(fh, fieldnames=ea_bridge.ORDER_FIELDS, lineterminator="\n")
            if new:
                w.writeheader()
            w.writerow({"id": ident, "created_utc": made.strftime("%Y.%m.%d %H:%M:%S"), "symbol": "XAUUSD", "side": "BUY",
                        "lots": f"{lots:g}", "sl": f"{sl:.5f}", "tp": "0", "entry_ref": "2000.00000", "comment": "trendjoin"})
        if done:
            with ea_bridge.results_file().open("a", encoding="ascii") as fh:
                fh.write(f"{ident},2026.01.01 00:00:00,DRYRUN,0,0,{lots:g},ok\n")

    def ask(self, lots: float = 0.5, stop_distance: float = 2.0, risk_money: float | None = 100.0) -> str | None:
        return risk_gate.pretrade("XAUUSD", lots, stop_distance, risk_money=risk_money)


def check_budget(w: World) -> None:
    w.reset()
    expect("a clean account lets a request through", w.ask(), None)
    # one open position that loses 100 at its stop, and a request that risks 100: 200 is the limit (2% of 10,000), not over it
    w.reset().mt5.positions = [position(sl=1998.0)]
    expect("on the limit is let through", w.ask(), None)
    w.reset().mt5.positions = [position(sl=1998.0), position(sl=1998.0)]
    refused("over the limit with two open positions", w.ask(), "3.00%", "เกินเพดาน 2%", "ไม้ที่เปิดอยู่เสี่ยงอีก 200.00", "ไม้นี้เสี่ยง 100.00", "งบที่เหลือของวัน 0.00 USD")
    # 150 already lost today (a trade closed a minute ago): the balance is 9,850 and the day began at 10,000
    w.reset((1, -150))
    w.mt5.balance = w.mt5.equity = 9_850.0
    refused("over the limit after a loss today", w.ask(), "2.50%", "วันนี้เสียไปแล้ว 150.00", "งบที่เหลือของวัน 50.00 USD")
    expect("the same day, a request that fits what is left", w.ask(risk_money=50.0), None)
    # a position without a stop: its floating loss counts (the equity is down 120), what more it may lose does not
    w.reset().mt5.positions = [position(sl=0.0, profit=-120.0)]
    w.mt5.equity = 9_880.0
    refused("a floating loss counts", w.ask(), "2.20%", "วันนี้เสียไปแล้ว 120.00", "มี 1 ไม้ไม่มี S/L")
    expect("... and leaves room for a smaller request", w.ask(risk_money=80.0), None)
    # a stop that locks in 50 of a position now 80 in profit: 30 can still be given back
    w.reset().mt5.positions = [position(sl=2001.0, profit=80.0)]
    w.mt5.equity = 10_080.0
    refused("a locked-in profit still has its open part at risk", w.ask(risk_money=180.0), "2.10%", "ไม้ที่เปิดอยู่เสี่ยงอีก 30.00")
    expect("... 170 more fits exactly", w.ask(risk_money=170.0), None)
    # a short position: stop above the entry
    w.reset().mt5.positions = [position(side="sell", sl=2003.0)]
    refused("a short position's stop", w.ask(risk_money=60.0), "ไม้ที่เปิดอยู่เสี่ยงอีก 150.00")
    # without the sizing's figure the broker's calculation is used: 1 lot over 2.50 loses 250
    w.reset()
    refused("the loss at the stop worked out from lots and distance", w.ask(lots=1.0, stop_distance=2.5, risk_money=None), "2.50%", "ไม้นี้เสี่ยง 250.00")
    expect("... half a lot fits", w.ask(lots=0.5, stop_distance=2.5, risk_money=None), None)
    # a request the EA has not answered yet is a position about to open; an old or answered one is not
    w.reset().mt5.positions = [position(sl=1998.0)]
    w.queue(minutes_ago=1)
    refused("a waiting request counts", w.ask(), "3.00%", "ไม้ที่เปิดอยู่เสี่ยงอีก 200.00")
    w.reset().mt5.positions = [position(sl=1998.0)]
    w.queue(minutes_ago=20)
    w.queue(minutes_ago=2, done=True)
    expect("an expired request and an answered one do not", w.ask(), None)
    # switched off
    w.reset().mt5.positions = [position(sl=1998.0), position(sl=1998.0)]
    config.RISK_BUDGET_CHECK = False
    expect("RISK_BUDGET_CHECK=false", w.ask(), None)
    w.reset().mt5.positions = [position(sl=1998.0), position(sl=1998.0)]
    config.RISK_DAILY_LOSS_PCT = 0.0
    expect("no daily limit, no budget", w.ask(), None)


def check_open_positions(w: World) -> None:
    small = dict(sl=1999.98)                                 # each loses 1 at its stop: the budget is not the reason
    w.reset().mt5.positions = [position(**small) for _ in range(3)]
    refused("three positions open", w.ask(), "มีไม้เปิดอยู่ 3 ไม้", "ถึงเพดาน 3 ไม้")
    w.reset().mt5.positions = [position(**small) for _ in range(2)]
    expect("two positions open", w.ask(), None)
    w.queue(minutes_ago=1, lots=0.01, sl=1999.98)
    refused("two open and one waiting for the EA", w.ask(), "มีไม้เปิดอยู่ 2 ไม้", "รอ EA อีก 1", "ถึงเพดาน 3 ไม้")
    w.reset().mt5.positions = [position(sl=0.0) for _ in range(4)]
    refused("positions without a stop count too", w.ask(), "มีไม้เปิดอยู่ 4 ไม้")
    w.reset().mt5.positions = [position(**small) for _ in range(5)]
    config.RISK_MAX_OPEN = 0
    expect("RISK_MAX_OPEN=0", w.ask(), None)


def check_losing_run(w: World) -> None:
    w.reset((40, -30), (25, -20), (10, -10))
    until = (datetime.now(timezone.utc) + timedelta(minutes=50)).astimezone(risk_gate.BKK)
    refused("three losses in a row, the last ten minutes ago", w.ask(), "แพ้ติดกัน 3 ไม้", "อีก 50 นาที", f"{until:%H:%M}")
    w.reset((120, -30), (90, -20), (61, -10))
    expect("the pause is over an hour after the last loss", w.ask(), None)
    w.reset((50, -30), (40, -20), (30, 15), (20, -10), (10, -10))
    expect("a win in between starts the count again", w.ask(), None)
    w.reset((40, -30), (30, -20), (20, 0.0), (10, -10))
    expect("a trade that ends at zero is not a loss", w.ask(), None)
    w.reset((40, -30), (30, -20), (10, -1, "ea_test"))
    expect("an EA system test is not counted as a loss", w.ask(), None)
    w.reset((40, -30), (30, -20), (20, -10), (5, 3, "ea_test"))
    refused("... nor as the win that ends a run", w.ask(), "แพ้ติดกัน 3 ไม้", "อีก 40 นาที")
    w.reset((40, -30), (25, -20), (15, -10), (10, -10))
    refused("a longer run", w.ask(), "แพ้ติดกัน 4 ไม้")
    w.reset((40, -30), (25, -20), (10, -10))
    config.RISK_LOSS_STREAK = 0
    expect("RISK_LOSS_STREAK=0", w.ask(), None)
    w.reset((40, -30), (25, -20), (10, -10))
    config.RISK_COOLDOWN_MIN = 0
    expect("RISK_COOLDOWN_MIN=0", w.ask(), None)
    # which reason comes first when several hold
    w.reset((40, -30), (25, -20), (10, -10)).mt5.positions = [position(sl=1998.0) for _ in range(3)]
    refused("the pause is named before the position count", w.ask(), "แพ้ติดกัน")
    w.reset().mt5.positions = [position(sl=1998.0) for _ in range(3)]
    refused("the position count before the budget", w.ask(), "ถึงเพดาน 3 ไม้")


def check_readings(w: World) -> None:
    w.reset((40, -30), (25, -20), (10, -10))
    rows = [{"profit": -20.0, "sl": 1998.0, "sl_pl": -100.0}, {"profit": 80.0, "sl": 2001.0, "sl_pl": 50.0},
            {"profit": -5.0, "sl": None, "sl_pl": None}]
    closed = trade_journal.closed_totals(w.doc)["today"]
    r = risk_gate.tick(1, 10_000.0 + closed, 9_995.0, closed, doc=w.doc, positions=rows)
    lost = (10_000.0 + closed - closed) - 9_995.0            # the day began at 10,000; the equity is 9,995
    expect("open positions", (r["open_n"], r["open_no_sl"], r["open_limit"]), (3, 1, 3))
    expect("what they still put at risk: 80 to the first stop, 30 above the second", r["open_risk"], 110.0)
    expect("the day's loss if those stops were hit", r["planned_loss_pct"], (lost + 110.0) / 10_000.0 * 100)
    expect("what is left for a new request", r["budget_left"], 200.0 - lost - 110.0)
    expect("the run of losses", (r["loss_streak"], r["streak_limit"], r["cooldown_min"], r["cooldown_until"] is not None), (3, 3, 60, True))
    expect("the pause is announced", (len(sent), "แพ้ติดกัน 3 ไม้" in sent[0], "-60.00 USD" in sent[0]), (1, True, True))
    risk_gate.tick(1, 10_000.0 + closed, 9_995.0, closed, doc=w.doc, positions=rows)
    expect("... once for a run", len(sent), 1)
    w.doc = journal((40, -30), (25, -20), (10, -10), (1, -5))
    risk_gate.tick(1, 9_935.0, 9_935.0, trade_journal.closed_totals(w.doc)["today"], doc=w.doc, positions=[])
    expect("... and again when the run grows", (len(sent), "แพ้ติดกัน 4 ไม้" in sent[-1]), (2, True))
    w.reset((300, -30), (200, -20), (100, -10))
    r = risk_gate.tick(1, 9_940.0, 9_940.0, trade_journal.closed_totals(w.doc)["today"], doc=w.doc, positions=[])
    expect("an old run is shown but pauses nothing and is not announced", (r["loss_streak"], r["cooldown_until"], len(sent)), (3, None, 0))
    expect("exposure of nothing", risk_gate.exposure([]), {"n": 0, "risk": 0.0, "no_sl": 0, "unknown": 0})
    expect("a stop whose result MT5 could not work out is set aside", risk_gate.exposure([{"profit": 1.0, "sl": 1990.0, "sl_pl": None}]),
           {"n": 1, "risk": 0.0, "no_sl": 0, "unknown": 1})
    r = risk_gate.tick(1, 10_000.0, 10_000.0, 0.0, doc=journal())
    expect("without positions the older reading is unchanged", ("open_n" in r, r["daily_loss_pct"], r["loss_streak"]), (False, 0.0, 0))


def check_older_parts(w: World) -> None:
    w.reset()
    w.mt5.equity = 9_790.0                                   # 2.1% under the day's start
    refused("the daily stop still switches trading off", w.ask(), "ระบบหยุดส่งคำสั่งใหม่อยู่", "ขาดทุนวันนี้ 2.10%")
    expect("... and says so once", (len(sent), ea_bridge.halt_state().get("by")), (1, "risk:daily_loss"))
    w.reset()
    config.RISK_DAILY_LOSS_PCT = 0.0
    risk_gate.tick(1, 10_000.0, 10_000.0, 0.0, doc=w.doc)    # the high-water mark is 10,000
    w.mt5.balance = w.mt5.equity = 9_100.0                   # 9% under it
    refused("the drawdown stop", w.ask(), "พอร์ตถอยจากจุดสูงสุด 9.00%")
    w.reset()
    w.mt5.spread_points = 30                                 # 0.30 against a stop 2.00 away = 15%
    refused("a wide spread", w.ask(), "สเปรดกว้างผิดปกติ")
    w.reset()
    w.mt5.margin_free = 500.0                                # 0.5 lot needs 1,000
    refused("too little margin", w.ask(), "มาร์จิ้นไม่พอ")
    w.reset()
    w.heartbeat = 120.0
    refused("an EA that stopped answering", w.ask(), "EA ไม่ตอบสนอง")
    w.reset()
    w.mt5.algo = False
    refused("Algo Trading off", w.ask(), "Algo Trading")
    w.reset()
    config.RISK_GATE_ENABLED = False
    w.mt5.positions = [position(sl=1998.0) for _ in range(5)]
    expect("RISK_GATE_ENABLED=false lets everything through", w.ask(), None)
    config.RISK_GATE_ENABLED = True


def main() -> int:
    real = (config.DATA_DIR, config.EA_FILES_DIR)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "data").mkdir()
        (folder / "ea").mkdir()
        world = World(folder)
        assert config.DATA_DIR != real[0] and risk_gate.state_file().parent == folder / "data"
        counts = []
        for part in (check_budget, check_open_positions, check_losing_run, check_readings, check_older_parts):
            before = checked
            part(world)
            counts.append(f"{part.__name__[6:].replace('_', ' ')} {checked - before}")
    print("risk gate: " + ", ".join(counts))
    if problems:
        print(f"\n{len(problems)} PROBLEM(S)")
        for p in problems:
            print(" -", p)
        return 1
    print(f"\nOK: {checked} checks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
