"""The trend gate's practice book: the rule of trend_gate.py run day by day on pretend money, beside the bot's other
books and sharing nothing with them (its own tables: trend_gate_state, trend_gate_days, trend_gate_trades).

This module cannot reach a venue, an order endpoint, a key or live mode: it imports only trend_gate (and so the cost
model in ledger) and reads the prices and funding its caller hands it. The command that fetches them is in cli.py.

One model. The book, the replay reference and the hold reference are all ``trend_gate.Tranches``, the same code the
backtest walks with: five tranches of a fifth, the tranche for book day n is n mod 5 counted from the book's start
day, a tranche that stays long trades nothing, funding comes out of the tranche's money, day k's funding is charged
on the positions held after day k-1's decision, costs are ledger.PERP_FEE plus MODEL_SLIPPAGE.

Fill-price rule (fixed before day one). The decision uses the closed day's close (the rank needs a closed day, and
weights come from that close). Its trades are filled at the mainnet mid read at run time plus the modelled slippage,
as the bot's other daily paper runs do, but ONLY if that mid is fresh: read within 30 minutes after the day's close
(00:00 UTC of the next day) AND within 2% of the close, and a finite positive number. Otherwise the fill is at the
close and the row is flagged late=1. A late fill is no mistake, only a run that came too long after the close for a
price that still means "the close"; without the guard, the hour a run happened would decide the verdict. A missed day
caught up later can only be filled at its stored close: those rows are flagged catch_up=1 (separate from late).
Every row stores the close, the fill prices, the mid itself and the UTC time it was read. Positions and equity are
always marked at the closes, so the book, the replay and hold differ only by what their fills cost.

Replay = the backtest rules (``trend_gate.walk``'s model) over the book's days with every fill at its close. Hold buys
the market on the start day at the same fills and costs.

The verdict gap (``verdict_gap_pp`` in status, limit 0.25): the largest absolute difference, over all days of the
period, between the book's return on a single day and the replay's return on that same day, in percentage points. The
cumulative gap (``cumulative_gap_pp``) is information only.

The book starts with 2,000 pretend USDC in cash on the first closed day it processes. Running again changes nothing
for days already booked, and a day is only ever decided from closes of that day and before.
"""

from __future__ import annotations

import json
import math
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import trend_gate as tg

MONEY = 2000.0
VERDICT_DAYS = 90
GAP_LIMIT_PP = 0.25
FRESH_MINUTES = 30
FRESH_BAND = 0.02
SETTLEMENTS = 24
HISTORY_REPORT = "trend-gate-default"  # the name the installer gives the history test's report (default window)
VERDICT_RULE = ("After 90 days it stays only if its worst fall is no deeper than holding's over the same days and, "
                "on every day, its result is within 0.25 percentage points of what the test against the past gives "
                "for that day; otherwise it stops.")


class BookError(ValueError):
    """The inputs cannot be used; the message is one plain sentence."""


def _clean(mids):
    out = {}
    for c in tg.COINS:
        try:
            v = float(mids[c])
        except (KeyError, TypeError, ValueError):
            v = None
        out[c] = v if v is not None and math.isfinite(v) else None
    return out


def _gap_pp(book_equity, replay_equity, money):
    return (book_equity - replay_equity) / money * 100


def _load(store):
    row = store.db.execute("SELECT * FROM trend_gate_state WHERE id=1").fetchone()
    if row is None:
        return None
    return {"start_day": date.fromisoformat(row["start_day"]), "money": row["starting_capital"],
            "last_day": date.fromisoformat(row["last_day"]),
            "rule": tg.Tranches.from_doc(json.loads(row["rule"]), tg.BOT_COSTS),
            "hold": tg.Tranches.from_doc(json.loads(row["hold"]), tg.BOT_COSTS),
            "replay": tg.Tranches.from_doc(json.loads(row["replay"]), tg.BOT_COSTS)}


def fresh_mids(day, close, mids, read_at):
    """(mids to fill at or None, flagged late). Fresh: read 0-30 minutes after the day's close, within 2% of it."""
    if not mids:
        return None, False
    try:
        vals = {c: float(mids[c]) for c in tg.COINS}
        good = all(math.isfinite(v) and v > 0 for v in vals.values())
    except (KeyError, TypeError, ValueError):
        return None, True
    if not good or read_at is None:
        return None, True
    after = (read_at - datetime(day.year, day.month, day.day, tzinfo=timezone.utc) - timedelta(days=1)).total_seconds()
    if not 0 <= after <= FRESH_MINUTES * 60 or any(abs(vals[c] / close[c] - 1) > FRESH_BAND for c in tg.COINS):
        return None, True
    return vals, False


def run(store, days, closes, funding, mids, today, money=MONEY, read_at=None):
    """Book every closed day after the last booked one, in order. Returns the days booked by this call.

    ``days``/``closes``: the whole daily history from its first day through the last closed day, no gaps (coin ->
    closes); ``funding``: coin -> {day: (rate sum, settlements)}; ``mids``: coin -> the price read now, used for the
    newest day only (None: fill at the close) and
    read at ``read_at`` (a UTC datetime); ``today``: the current UTC date, only earlier days are closed.
    """
    n = len(days)
    if n == 0 or any(len(closes[c]) != n for c in tg.COINS):
        raise BookError("The two coins must have the same days.")
    if days[-1] >= today:
        raise BookError(f"{days[-1]} is not a closed day yet.")
    if any(days[k] - days[k - 1] != timedelta(days=1) for k in range(1, n)):
        raise BookError("The daily prices have a gap.")
    index = tg.index_series(closes)
    gates = tg.gate_series(index)  # each entry reads only its own day and the days before it
    state = _load(store)
    if state is None:
        pending = [n - 1]  # the book starts on the newest closed day
    else:
        if state["last_day"] >= days[-1]:
            return []
        pending = [k for k in range(n) if days[k] > state["last_day"]]
        if days[pending[0]] != state["last_day"] + timedelta(days=1):
            raise BookError("The daily prices do not reach back to the last booked day.")
    booked = []
    for k in pending:
        px = {c: closes[c][k] for c in tg.COINS}
        newest = k == n - 1
        offered = mids if newest else None
        usable, late = fresh_mids(days[k], px, offered, read_at)
        fill = usable or dict(px)
        catch_up = int(not newest)  # a day that is not the newest can only be filled at its stored close
        if newest and not mids:
            catch_up = 1  # no price was read at run time at all
        g = gates[k]
        with store.tx():
            before = (state["rule"].funding, state["rule"].fees, state["rule"].slippage) if state else (0.0, 0.0, 0.0)
            recs_now = {c: funding.get(c, {}).get(days[k]) for c in tg.COINS}
            short = int(any(not r or r[1] < SETTLEMENTS for r in recs_now.values()))
            if state is not None:
                state["rule"].trades.clear()  # the day's trades: any funding shrink first, then the decision
            if state is None:
                state = {"start_day": days[k], "money": float(money), "rule": tg.Tranches(money, tg.BOT_COSTS),
                         "hold": tg.Tranches(money, tg.BOT_COSTS), "replay": tg.Tranches(money, tg.BOT_COSTS)}
                number = 0
                for j in range(tg.HOLD_DAYS):
                    state["hold"].decide(j, px, True, fill)
            else:
                number = (days[k] - state["start_day"]).days
                recs = recs_now
                state["rule"].charge_funding(recs, px, fill)
                state["replay"].charge_funding(recs, px)
                state["hold"].charge_funding(recs, px, fill)
            state["rule"].decide(number % tg.HOLD_DAYS, px, g.on, fill)
            state["replay"].decide(number % tg.HOLD_DAYS, px, g.on)
            rule, hold, replay = state["rule"], state["hold"], state["replay"]
            equity = rule.total(px)
            hold_equity, replay_equity = hold.total(px), replay.total(px)
            trades = [dict(t) for t in rule.trades]
            targets = {c: {"quantity": q, "notional": v} for c, (q, v) in rule.positions(px).items()}
            today_funding = rule.funding - before[0]
            fees, slip = rule.fees - before[1], rule.slippage - before[2]
            store.db.execute(
                "INSERT INTO trend_gate_days(day, catch_up, late, mid_read_at, mids, funding_short, closes, fills, index_value, r28, rank, history_values, "
                "gate, exposure, targets, trades, funding, fees, slippage, equity, hold_equity, hold_exposure, "
                "replay_equity, replay_exposure, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (str(days[k]), catch_up, int(late), read_at.astimezone(timezone.utc).isoformat() if offered and read_at else None,
                 json.dumps(_clean(offered)) if offered else None, short, json.dumps(px), json.dumps(fill), index[k], g.r28, g.rank, g.values,
                 int(g.on), rule.exposure(px), json.dumps(targets, sort_keys=True), json.dumps(trades), today_funding,
                 fees, slip, equity, hold_equity, hold.exposure(px), replay_equity, replay.exposure(px), time.time()))
            for t in trades:
                store.db.execute(
                    "INSERT INTO trend_gate_trades(day, tranche, coin, quantity_from, quantity_to, price, fee, "
                    "slippage, catch_up) VALUES (?,?,?,?,?,?,?,?,?)",
                    (str(days[k]), t["tranche"], t["coin"], t["from"], t["to"], t["price"], t["fee"], t["slippage"],
                     catch_up))
            docs = (json.dumps(rule.to_doc()), json.dumps(hold.to_doc()), json.dumps(replay.to_doc()))
            store.db.execute(
                "INSERT INTO trend_gate_state(id, start_day, starting_capital, last_day, rule, hold, replay, "
                "updated_at) VALUES (1,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET last_day=excluded.last_day, "
                "rule=excluded.rule, hold=excluded.hold, replay=excluded.replay, updated_at=excluded.updated_at",
                (str(state["start_day"]), state["money"], str(days[k]), *docs, time.time()))
        state["last_day"] = days[k]
        booked.append(str(days[k]))
    return booked


def _mix_return(db, mode, network, first_day, last_day):
    """The unchanged daily mix's return over the book's days, from the mix's own records (its account's value on each
    closed day): from the first day it has a value on or after the book's first day to the last on or before the
    book's last. None when the mix has fewer than two such days."""
    rows = db.execute("SELECT day, equity FROM equity WHERE mode=? AND network=? AND book='account' AND day>=? "
                      "AND day<=? ORDER BY day", (mode, network, str(first_day), str(last_day))).fetchall()
    if len(rows) < 2 or not rows[0]["equity"]:
        return None
    return {"result": rows[-1]["equity"] / rows[0]["equity"] - 1, "first_day": rows[0]["day"],
            "last_day": rows[-1]["day"], "days": len(rows)}


def _verdict(toward, book_fall, hold_fall, gap):
    """(state, one plain sentence): collecting before 90 days, then stay or stop by the plan's rule."""
    if toward < VERDICT_DAYS:
        return "collecting", f"{toward} of {VERDICT_DAYS} days: no verdict before {VERDICT_DAYS} days."
    shallower = book_fall >= hold_fall
    close = gap <= GAP_LIMIT_PP
    if shallower and close:
        return "stay", "Its worst fall is no deeper than holding's, and every day matched the test against the past."
    reasons = []
    if not shallower:
        reasons.append("its worst fall was deeper than holding's")
    if not close:
        reasons.append(f"one day's result was {gap:.2f} percentage points away from the test against the past "
                       f"(the limit is {GAP_LIMIT_PP:g})")
    return "stop", "It stops: " + " and ".join(reasons) + "."


def status(store):
    """The book in plain JSON-able form, from the records alone."""
    return status_db(store.db, store.mode, store.network)


def status_db(db, mode, network):
    st = db.execute("SELECT * FROM trend_gate_state WHERE id=1").fetchone()
    if st is None:
        return {"started": False, "days_run": 0, "days_toward_verdict": 0, "days_needed_for_verdict": VERDICT_DAYS,
                "verdict": "collecting", "verdict_rule": VERDICT_RULE,
                "note": "The book has not run yet: it starts on the first closed day after the first run."}
    money = st["starting_capital"]
    rows = db.execute("SELECT * FROM trend_gate_days ORDER BY day").fetchall()
    last = rows[-1]
    first_day, last_day = date.fromisoformat(st["start_day"]), date.fromisoformat(last["day"])
    def measure(subset):
        """(the largest single-day gap in percentage points, {book, hold, replay: worst fall}) over ``subset``."""
        gap, prev_book, prev_replay = 0.0, money, money
        worst = {"book": 0.0, "hold": 0.0, "replay": 0.0}
        peak = {"book": money, "hold": money, "replay": money}
        for r in subset:  # a single day's return of the book against the replay's on that same day
            gap = max(gap, abs((r["equity"] / prev_book - r["replay_equity"] / prev_replay) * 100))
            prev_book, prev_replay = r["equity"], r["replay_equity"]
            for key, col in (("book", "equity"), ("hold", "hold_equity"), ("replay", "replay_equity")):
                peak[key] = max(peak[key], r[col])
                worst[key] = min(worst[key], r[col] / peak[key] - 1)
        return gap, worst

    def line(equity, exposure):
        return {"equity": equity, "result": equity / money - 1, "exposure": exposure}

    _all_gap, worst = measure(rows)
    # The verdict is judged on the first VERDICT_DAYS calendar days only and never changes afterwards: the book goes
    # on running and showing its numbers, but a later day cannot move what was decided.
    judged = [r for r in rows if (date.fromisoformat(r["day"]) - first_day).days < VERDICT_DAYS]
    verdict_gap, judged_worst = measure(judged)
    toward = (last_day - first_day).days + 1
    state, reason = _verdict(toward, judged_worst["book"], judged_worst["hold"], verdict_gap)
    return {
        "verdict": state, "verdict_reason": reason, "verdict_rule": VERDICT_RULE, "verdict_days": VERDICT_DAYS,
        "verdict_inputs": {"days": len(judged), "book_worst_fall": judged_worst["book"],
                           "hold_worst_fall": judged_worst["hold"], "verdict_gap_pp": verdict_gap,
                           "verdict_gap_limit_pp": GAP_LIMIT_PP},
        "mix": _mix_return(db, mode, network, first_day, last_day),
        "started": True, "start_day": st["start_day"], "starting_money": money, "last_day": last["day"],
        "days_run": len(rows), "days_toward_verdict": toward,
        "days_needed_for_verdict": VERDICT_DAYS,
        "book": {**line(last["equity"], last["exposure"]), "gate": bool(last["gate"]), "rank": last["rank"],
                 "r28": last["r28"], "invested": sum(r["exposure"] for r in rows) / len(rows),
                 "targets": json.loads(last["targets"]), "worst_fall": worst["book"],
                 "last_fill": {"late": bool(last["late"]), "catch_up": bool(last["catch_up"]),
                               "mids": json.loads(last["mids"]) if last["mids"] else None,
                               "mid_read_at": last["mid_read_at"], "closes": json.loads(last["closes"])}},
        "hold": {**line(last["hold_equity"], last["hold_exposure"]), "worst_fall": worst["hold"]},
        "replay": {**line(last["replay_equity"], last["replay_exposure"]), "worst_fall": worst["replay"]},
        "days_late": sum(r["late"] for r in rows), "days_catch_up": sum(r["catch_up"] for r in rows),
        "days_funding_short": sum(r["funding_short"] for r in rows),
        "verdict_gap_pp": verdict_gap, "verdict_gap_limit_pp": GAP_LIMIT_PP,
        "verdict_gap_is": "the largest absolute difference, over the first 90 days only, between the book's return on one day and "
                          "the replay's return on that same day, in percentage points",
        "cumulative_gap_pp": _gap_pp(last["equity"], last["replay_equity"], money),
        "cumulative_gap_is": "information only: the book's result minus the replay's, since the start",
        "fill_rule": "a fill uses the run-time mainnet mid only if it was read within 30 minutes after the day's close "
                     "and lies within 2% of the close; otherwise it is at the close and the day is late; a caught-up "
                     "day is at its stored close and is catch_up",
    }


def mix_span(doc):
    """(label, same) for the mix's figure: 'same days' only when its records cover exactly the book's days."""
    mix = doc.get("mix")
    if not mix:
        return None, False
    if mix["first_day"] == doc["start_day"] and mix["last_day"] == doc["last_day"]:
        return "same days", True
    return f"{mix['first_day']} to {mix['last_day']}", False


def history(state_path):
    """The two period lines of the server's own default-window test against the past, read from the report the
    installer made. Never invents numbers: a missing or unreadable report gives one plain line saying so."""
    path = Path(state_path) / "backtests" / f"{HISTORY_REPORT}.json"
    missing = {"available": False, "lines": [], "gate_line": None,
               "note": "The test against the past has not been run on this server yet, so there is nothing to show."}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        lines = [str(x) for x in doc["summary_lines"]]
    except (OSError, ValueError, KeyError, TypeError):
        return missing
    if not lines:
        return missing
    return {"available": True, "lines": lines, "gate_line": (doc.get("history_gate") or {}).get("line"), "note": None}


def snapshot_db(db, mode, network, state_path):
    return {**status_db(db, mode, network), "history": history(state_path)}


def snapshot(store, state_path):
    return snapshot_db(store.db, store.mode, store.network, state_path)


__all__ = ["BookError", "MONEY", "history", "mix_span", "run", "snapshot", "snapshot_db", "status", "status_db"]
