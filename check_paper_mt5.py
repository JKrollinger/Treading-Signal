#!/usr/bin/env python
"""Checks paper mode against the real MT5 terminal. Run it by hand while MT5 is open:

    python check_paper_mt5.py                    all three parts
    python check_paper_mt5.py record             one part (terminal, history, record)

check_paper.py proves the logic on a stand-in terminal; this one asks whether the real terminal behaves
the way that stand-in does. It asks the terminal for bars, symbol info and the last tick only, writes
into a temp folder only, and never starts MT5.

1. terminal: the broker's clock as paper mode works it out against the terminal's own last tick, the
   newest bar being the one that is forming, a range request starting at the bar asked for and giving
   the same closed bars as the newest-bars call.
2. history: paper.tick itself on the real terminal, in a temp folder. The three runs begin now, their
   start is then moved back by hand (960 M15 bars, 700 H1 bars) and a clock is moved forward in steps.
   On the way the record may only grow; at the end it must be the rule lab's own run, trade for trade,
   on bars fetched another way (the newest-bars call here, the range call in paper mode). Everything
   paper mode asks of the terminal is listed.
3. record: the bot's own record (data/paper_rules.json) against bars fetched here: the anchor and the
   start are real bars, the count of closed bars, the last close, the signal that is waiting.

A check of this check: TAMPER=close or TAMPER=drop hands paper mode slightly wrong bars in part 2
(it must fail); TAMPER=forming spoils only the bar that is still forming (it must pass).

Needs a market that is ticking (not the weekend). Exit code 1 when anything differs, 2 without MT5.
"""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

import check_paper  # the lab reference (lab_trades); importing it runs nothing
import rule_lab
import rule_lang
from premarket_scanner import config, mt5_source, paper

ROOT = Path(__file__).parent
UTC = timezone.utc
REAL_DATA = Path(config.DATA_DIR)
SYMBOL = "XAUUSD"
OHLC = ("open", "high", "low", "close")
BACK = {"M5": 1500, "M15": 960, "M30": 900, "H1": 700, "H4": 400}      # bars a run is moved back in part 2
TAMPER = os.environ.get("TAMPER", "")
problems: list[str] = []
notes: list[str] = []
checked = 0


def expect(label: str, ok: bool, detail="") -> None:
    global checked
    checked += 1
    if not ok:
        problems.append(f"{label}" + (f": {detail!r}" if detail != "" else ""))


def close(a, b, tol: float = 1e-9) -> bool:
    if a is None or b is None:
        return a is b
    if isinstance(a, (bool, str)) or isinstance(b, (bool, str)):
        return a == b
    return math.isclose(float(a), float(b), rel_tol=tol, abs_tol=tol)


def same_trades(got: list[dict], want: list[dict]) -> str:
    if len(got) != len(want):
        return f"{len(got)} trades, the lab has {len(want)}"
    for k, (g, w) in enumerate(zip(got, want)):
        if set(g) != set(w):
            return f"trade {k + 1}: fields differ"
        for f in w:
            if not close(g[f], w[f]):
                return f"trade {k + 1} {f}: {g[f]!r}, the lab has {w[f]!r}"
    return ""


def wait_clear(lo: int = 25, hi: int = 270) -> None:
    """Stay away from a five-minute boundary, so both sides see the same newest bar."""
    while not lo < time.time() % 300 < hi:
        time.sleep(1)


def frame(rows: np.ndarray) -> pd.DataFrame:
    return pd.DataFrame({k: rows[k].astype(float) for k in OHLC}, index=pd.to_datetime(rows["time"].astype("int64"), unit="s"))


class Spy:
    """The real terminal, with a list of what was asked of it."""

    def __init__(self, real) -> None:
        self.real, self.names = real, set()

    def __getattr__(self, name: str):
        if not name.startswith("TIMEFRAME_"):
            self.names.add(name)
        if name == "copy_rates_range" and TAMPER:
            def wrong(*a):
                rows = self.real.copy_rates_range(*a)
                if rows is not None and len(rows) > 400:
                    rows = rows.copy()
                    if TAMPER == "close":
                        rows["close"][-200] += 4.0
                    elif TAMPER == "drop":
                        rows = np.delete(rows, len(rows) - 200)
                    elif TAMPER == "forming":
                        rows["close"][-1] += 500.0
                        rows["high"][-1] += 900.0
                        rows["low"][-1] -= 900.0
                return rows
            return wrong
        return getattr(self.real, name)


# 1. The terminal ------------------------------------------------------------------------------
def part_terminal(mt5) -> None:
    for tf in ("M5", "M15", "H1"):
        wait_clear()
        step, code = paper.TIMEFRAMES[tf] * 60, getattr(mt5, f"TIMEFRAME_{tf}")
        server_now = paper._server_now(datetime.now(UTC))
        tick = mt5.symbol_info_tick(SYMBOL)
        rows = mt5.copy_rates_from_pos(SYMBOL, code, 0, 400)
        expect(f"{tf}: 400 bars come back", rows is not None and len(rows) == 400, None if rows is None else len(rows))
        if rows is None or len(rows) < 50 or tick is None:
            continue
        expect(f"{tf}: the fields paper mode reads", {"time", *OHLC} <= set(rows.dtype.names), rows.dtype.names)
        t = rows["time"].astype("int64")
        expect(f"{tf}: stamps rise and sit on the grid", bool(np.all(np.diff(t) >= step)) and bool(np.all(t % step == 0)))
        skew = int(tick.time) - server_now
        expect(f"{tf}: the broker's clock is the one paper mode works out (is the market open?)", abs(skew) <= 30, skew)
        expect(f"{tf}: the newest bar is the one forming now", int(t[-1]) == server_now // step * step, (int(t[-1]), server_now // step * step))
        expect(f"{tf}: all but the newest count as closed", paper.closed_count(rows, step, server_now) == len(rows) - 1)
        a, far = int(t[5]), datetime.fromtimestamp(server_now + 2 * 86400, UTC)
        r1 = mt5.copy_rates_range(SYMBOL, code, datetime.fromtimestamp(a - 1, UTC), far)
        r0 = mt5.copy_rates_range(SYMBOL, code, datetime.fromtimestamp(a, UTC), far)
        ok = r1 is not None and len(r1) and int(r1["time"][0]) == a and int(r1["time"][-1]) == int(t[-1])
        expect(f"{tf}: a range from one second before a bar starts at that bar and ends at the forming bar", bool(ok),
               None if r1 is None else (len(r1), int(r1["time"][0]) - a, int(r1["time"][-1]) - int(t[-1])))
        if ok:
            m = len(rows) - 6                                   # the closed bars both calls gave
            expect(f"{tf}: the range call and the newest-bars call give the same closed bars",
                   len(r1) == len(rows) - 5 and all(np.array_equal(r1[k][:m], rows[k][5:5 + m]) for k in ("time", *OHLC)), len(r1))
        how = "counts the moment asked for" if r0 is not None and len(r0) and int(r0["time"][0]) == a else "leaves out the moment asked for"
        notes.append(f"terminal {tf}: clock differs from the last tick by {skew:+d} s; a range request {how}")


# 2. The module on real history ----------------------------------------------------------------
def part_history(mt5) -> None:
    spy, real_mt5 = Spy(mt5), mt5_source._mt5
    with tempfile.TemporaryDirectory() as tmp:
        config.DATA_DIR = Path(tmp) / "data"
        notify, config.PAPER_NOTIFY = config.PAPER_NOTIFY, False
        mt5_source._mt5 = lambda: spy
        try:
            assert paper.state_file().parent != REAL_DATA and paper.events_file().parent != REAL_DATA
            wait_clear()
            now = datetime.now(UTC)
            paper.tick(now=now, send=False)
            state = paper.load()
            expect("history: every run in PAPER_RULES begins on the real terminal", len(state["runs"]) == len(config.PAPER_RULES) and not state["errors"],
                   state["errors"])
            for key, run in state["runs"].items():
                tf, step = run["timeframe"], paper.TIMEFRAMES[run["timeframe"]] * 60
                expect(f"{key}: begins at the bar forming now", run["start"] == paper._server_now(now) // step * step, run["start_utc"])
                want = BACK[tf] + run["need"] + paper.MARGIN + 10
                big = mt5.copy_rates_from_pos(SYMBOL, getattr(mt5, f"TIMEFRAME_{tf}"), 0, want)
                expect(f"{key}: the terminal has {want} bars", big is not None and len(big) == want, None if big is None else len(big))
                t = big["time"].astype("int64")
                j = len(big) - 1 - BACK[tf]                      # the bar the run is made to count from
                run.update(start=int(t[j]), start_utc=paper._iso(int(t[j])), anchor=int(t[j - run["need"] - paper.MARGIN - 1]))
            paper.save(state)

            seen = {k: [] for k in state["runs"]}
            grew = {k: 0 for k in state["runs"]}
            passes = {k: 0 for k in state["runs"]}
            ladder = [timedelta(days=d) for d in (40, 33, 26, 20, 15, 11, 9, 7, 5.5, 4, 3, 2, 1)]
            ladder += [timedelta(hours=6), timedelta(hours=1), timedelta(minutes=7), timedelta(0), timedelta(0)]
            st = state
            for d in ladder:
                if not d:
                    wait_clear()
                at = now - d if d else datetime.now(UTC)
                horizon = paper._server_now(at) + 2 * 86400     # a pass asks for bars up to two days after its clock
                paper.tick(now=at, send=False)
                st = paper.load()
                expect(f"history at -{d}: nothing unreadable", st["errors"] == [], st["errors"])
                for key, run in st["runs"].items():
                    if horizon <= run["anchor"]:                 # the pretend clock is still before this run's bars
                        continue
                    passes[key] += 1
                    expect(f"{key} at -{d}: no problem", run["problem"] is None, run["problem"])
                    expect(f"{key} at -{d}: nothing revised or re-anchored", run["revised"] == 0 and run["reanchored"] == 0)
                    expect(f"{key} at -{d}: the record only grows", run["trades"][:len(seen[key])] == seen[key])
                    grew[key] += len(run["trades"]) > len(seen[key])
                    seen[key] = run["trades"]

            for key, run in st["runs"].items():
                tf, step = run["timeframe"], paper.TIMEFRAMES[run["timeframe"]] * 60
                big = mt5.copy_rates_from_pos(SYMBOL, getattr(mt5, f"TIMEFRAME_{tf}"), 0, BACK[tf] + run["need"] + paper.MARGIN + 80)
                tick = mt5.symbol_info_tick(SYMBOL)
                t = big["time"].astype("int64")
                n = len(big) - 1 if int(tick.time) < int(t[-1]) + step else len(big)       # closed by the terminal's own last tick
                last = int(t[n - 1])
                ref = check_paper.lab_trades(big, run["start"], run["anchor"], last + 1, tf, ROOT / run["file"], run["cost"])
                diff = same_trades(run["trades"], ref)
                expect(f"{key}: the record is the rule lab's run on these bars, trade for trade", diff == "", diff)
                expect(f"{key}: trades to compare", len(ref) >= 3, len(ref))
                counted = int(np.sum(t[:n] >= run["start"]))
                expect(f"{key}: closed bars counted", run["bars"] == counted, (run["bars"], counted))
                expect(f"{key}: last close", close(run["price"], float(big["close"][n - 1])), (run["price"], float(big["close"][n - 1])))
                expect(f"{key}: last bar's end", run["last_bar"] == check_paper.utc_of(last + step), run["last_bar"])
                expect(f"{key}: trade count in the summary", run["stats"].get("trades", 0) == len(ref), run["stats"].get("trades"))
                if ref:
                    expect(f"{key}: sum of results in the summary", close(run["stats"]["total_pct"], sum(x["pct"] for x in ref), 1e-9))
                pos = run["open"]
                if pos:
                    sign = 1 if pos["side"] == "long" else -1
                    e = paper._server_now(datetime.fromisoformat(pos["entry_time"]))
                    je = int(np.searchsorted(t, e))
                    expect(f"{key}: the open trade was filled at the open of its bar", int(t[je]) == e and close(pos["entry"], float(big["open"][je])),
                           (pos["entry"], float(big["open"][je])))
                    lo, hi = float(big["low"][je:n].min()), float(big["high"][je:n].max())
                    expect(f"{key}: the open trade's stop was not touched", lo > pos["stop"] if sign > 0 else hi < pos["stop"], (lo, hi, pos["stop"]))
                    if pos["target"] is not None:
                        expect(f"{key}: the open trade's target was not touched", hi < pos["target"] if sign > 0 else lo > pos["target"], (lo, hi, pos["target"]))
                    worth = (sign * (float(big["close"][n - 1]) - pos["entry"]) - run["cost"]) / pos["entry"] * 100.0
                    expect(f"{key}: the open trade valued at the last close", close(pos["now_pct"], worth), (pos["now_pct"], worth))
                    expect(f"{key}: bars the open trade has been held", pos["bars"] == n - je, (pos["bars"], n - je))
                notes.append(f"history {key}: counted from {run['start_utc']}, {run['bars']} closed bars, {len(ref)} trades equal to the lab's, "
                             f"record grew on {grew[key]} of {passes[key]} passes, open trade: {'yes' if pos else 'no'}, signal waiting: {run['pending']}")

            events = [json.loads(x) for x in paper.events_file().read_text(encoding="utf-8").splitlines() if x.strip()]
            expect("history: one 'started' event per run", sum(e["kind"] == "started" for e in events) == len(st["runs"]))
            expect("history: no 'revised', 're-anchored' or 'ended' event", not any(e["kind"] in ("revised", "reanchored", "ended") for e in events))
            for key, run in st["runs"].items():
                got = sum(e["kind"] == "closed" and e["run"] == key for e in events)
                expect(f"{key}: one 'closed' event per trade", got == len(run["trades"]), (got, len(run["trades"])))
        finally:
            mt5_source._mt5 = real_mt5
            config.DATA_DIR, config.PAPER_NOTIFY = REAL_DATA, notify
    allowed = {"symbol_select", "copy_rates_from_pos", "copy_rates_range", "symbol_info",            # paper mode itself
               "terminal_info", "initialize", "account_info", "last_error", "shutdown"}             # mt5_source.connect
    expect("what paper mode asked of the real terminal", spy.names <= allowed, sorted(spy.names - allowed))
    notes.append(f"asked of the real terminal during the replay: {', '.join(sorted(spy.names))}")


# 3. The bot's own record ----------------------------------------------------------------------
def part_record(mt5) -> None:
    try:
        state = json.loads((REAL_DATA / "paper_rules.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if not state.get("runs"):
        notes.append("record: the bot has no paper run yet (its next pass begins them); nothing to compare")
        return
    expect("record: connected, nothing unreadable", state.get("connected") is True and state.get("errors") == [], state.get("errors"))
    for key, run in state["runs"].items():
        tf, step, path = run["timeframe"], paper.TIMEFRAMES[run["timeframe"]] * 60, ROOT / run["file"]
        s = rule_lab.read_strategy(path)
        rules = s.check()
        need = rule_lab.warmup_bars(s, rules)
        expect(f"{key}: warm-up bars", run["need"] == need, (run["need"], need))
        created, updated = datetime.fromisoformat(run["created"]), datetime.fromisoformat(run["updated"])
        upd = paper._server_now(updated)
        since = (upd - run["anchor"]) // step + 50               # more rows than the bars since the anchor
        big = mt5.copy_rates_from_pos(SYMBOL, getattr(mt5, f"TIMEFRAME_{tf}"), 0, int(since))
        t = big["time"].astype("int64")
        ia = int(np.searchsorted(t, run["anchor"]))
        expect(f"{key}: the anchor is a real bar", ia < len(t) and int(t[ia]) == run["anchor"])
        before = int(np.sum((t >= run["anchor"]) & (t < run["start"])))
        expect(f"{key}: bars kept before the start", before >= need + paper.MARGIN + 1, before)
        expect(f"{key}: counts from the bar the clock was in when the run began, or from a later one the terminal already had",
               paper._server_now(created) // step * step <= run["start"] < paper._server_now(created) + step, run["start_utc"])
        expect(f"{key}: the start as real time", run["start_utc"] == check_paper.utc_of(run["start"]), run["start_utc"])
        counted = t[(t >= run["start"]) & (t + step <= upd)]
        expect(f"{key}: closed bars counted", run["bars"] == len(counted), (run["bars"], len(counted)))
        expect(f"{key}: no problem, nothing re-anchored", run["problem"] is None and run["reanchored"] == 0, run["problem"])
        sig = None
        if len(counted):
            j = int(np.searchsorted(t, counted[-1]))
            expect(f"{key}: last close", close(run["price"], float(big["close"][j])), (run["price"], float(big["close"][j])))
            expect(f"{key}: last bar's end", run["last_bar"] == check_paper.utc_of(int(counted[-1]) + step), run["last_bar"])
            plan = rule_lab.build_plan(rule_lang.Frame(frame(big[ia:j + 1]), config.MT5_SERVER_TZ), s, rules)
            sig = int(plan.sig[-1])
            if run["open"] is None:
                expect(f"{key}: the signal waiting is the lab's signal on the last closed bar", run["pending"] == sig, (run["pending"], sig))
            if len(counted) <= 1:
                expect(f"{key}: no trade can exist after one bar", run["trades"] == [] and run["open"] is None)
            elif len(counted) >= 3:
                ref = check_paper.lab_trades(big, run["start"], run["anchor"], int(counted[-1]) + 1, tf, path, run["cost"])
                diff = same_trades(run["trades"], ref)
                expect(f"{key}: the record is the rule lab's run on these bars, trade for trade", diff == "", diff)
        else:
            expect(f"{key}: nothing yet", run["trades"] == [] and run["open"] is None and run["pending"] == 0 and run["price"] is None)
        notes.append(f"record {key}: start {run['start_utc']}, updated {run['updated']}, {run['bars']} closed bar(s), price {run['price']}, "
                     f"signal waiting {run['pending']} (lab {sig}), trades {len(run['trades'])}, open {'yes' if run['open'] else 'no'}, "
                     f"revised {run['revised']}")


def main() -> int:
    if not mt5_source._terminal_running() or not mt5_source.connect():
        print("MT5 is not open: open the terminal first (this check never starts it)")
        return 2
    mt5 = mt5_source._mt5()
    parts = {"terminal": part_terminal, "history": part_history, "record": part_record}
    counts = []
    for name in sys.argv[1:] or list(parts):
        before = checked
        parts[name](mt5)
        counts.append(f"{name} {checked - before}")
    assert Path(config.DATA_DIR) == REAL_DATA
    print(f"paper mode on the real terminal: {', '.join(counts)}" + (f" (TAMPER={TAMPER})" if TAMPER else ""))
    for n in notes:
        print(" *", n)
    if problems:
        print(f"\n{len(problems)} PROBLEM(S)")
        for p in problems:
            print(" -", p[:900])
        return 1
    print(f"\nOK: {checked} checks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
