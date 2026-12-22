"""The trend gate's practice book: the rule of trend_gate.py run day by day on pretend money, beside the bot's other
books and sharing nothing with them (its own tables: trend_gate_state, trend_gate_days, trend_gate_trades).

This module cannot reach a venue, an order endpoint, a key or live mode: it imports only trend_gate (and so the cost
model in ledger) and reads the prices and funding its caller hands it. The command that fetches them is in cli.py.

One model. The book, the replay reference and the hold reference are all ``trend_gate.Tranches``, the same code the
backtest walks with: five tranches of a fifth, the tranche for book day n is n mod 5 counted from the book's start
day, a tranche that stays long trades nothing, funding comes out of the tranche's money, day k's funding is charged
on the positions held after day k-1's decision, costs are ledger.PERP_FEE plus MODEL_SLIPPAGE.

Fill-price choice (the same as the bot's daily paper runs, e.g. the AI news books in news_book.py, which take the
live mainnet price at run time): the decision uses the closed day's close (the rank needs a closed day, and weights
come from that close), and its trades are FILLED at the mainnet mid read at run time plus the modelled slippage. The
row stores both the close and the fill prices. A missed day caught up later cannot be filled at a price of its own
day, so it is filled at its stored close and the row carries catch_up=1. Positions and equity are always marked at the
closes, so the book, the replay and hold differ only by what the fills cost. Replay = the backtest rules
(``trend_gate.walk``'s model) over the book's days with every fill at its close; its gap to the book is what the
plan's forward verdict measures. Hold buys the market on the start day at the same fill prices and costs.

The book starts with 2,000 pretend USDC in cash on the first closed day it processes. Running again changes nothing
for days already booked, and a day is only ever decided from closes of that day and before.
"""

from __future__ import annotations

import json
import time
from datetime import date, timedelta

from . import trend_gate as tg

MONEY = 2000.0
VERDICT_DAYS = 90
GAP_LIMIT_PP = 0.25


class BookError(ValueError):
    """The inputs cannot be used; the message is one plain sentence."""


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


def run(store, days, closes, funding, mids, today, money=MONEY):
    """Book every closed day after the last booked one, in order. Returns the days booked by this call.

    ``days``/``closes``: the whole daily history from its first day through the last closed day, no gaps (coin ->
    closes); ``funding``: coin -> {day: (rate sum, settlements)}; ``mids``: coin -> the price read now, used for the
    newest day only (None: fill at the close); ``today``: the current UTC date, only earlier days are closed.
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
        fill = {c: float(mids[c]) for c in tg.COINS} if (newest and mids) else dict(px)
        if any(not fill[c] > 0 for c in tg.COINS):
            raise BookError("A fill price must be a positive number.")
        catch_up = int(not (newest and mids))  # filled at the stored close, not at a price read at run time
        g = gates[k]
        with store.tx():
            before = (state["rule"].funding, state["rule"].fees, state["rule"].slippage) if state else (0.0, 0.0, 0.0)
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
                recs = {c: funding.get(c, {}).get(days[k]) for c in tg.COINS}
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
                "INSERT INTO trend_gate_days(day, catch_up, closes, fills, index_value, r28, rank, history_values, "
                "gate, exposure, targets, trades, funding, fees, slippage, equity, hold_equity, hold_exposure, "
                "replay_equity, replay_exposure, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (str(days[k]), catch_up, json.dumps(px), json.dumps(fill), index[k], g.r28, g.rank, g.values,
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


def status(store):
    """The book in plain JSON-able form, from the records alone."""
    st = store.db.execute("SELECT * FROM trend_gate_state WHERE id=1").fetchone()
    if st is None:
        return {"started": False, "days_run": 0, "days_toward_verdict": 0, "days_needed_for_verdict": VERDICT_DAYS,
                "note": "The book has not run yet: it starts on the first closed day after the first run."}
    money = st["starting_capital"]
    rows = store.db.execute("SELECT * FROM trend_gate_days ORDER BY day").fetchall()
    last = rows[-1]
    first_day, last_day = date.fromisoformat(st["start_day"]), date.fromisoformat(last["day"])
    gaps, daily = [], []
    prev = (money, money, money)
    for r in rows:
        gaps.append(_gap_pp(r["equity"], r["replay_equity"], money))
        cur = (r["equity"], r["replay_equity"], r["hold_equity"])
        daily.append(abs((cur[0] / prev[0] - cur[1] / prev[1]) * 100))
        prev = cur
    calendar = (last_day - first_day).days + 1

    def line(equity, exposure):
        return {"equity": equity, "result": equity / money - 1, "exposure": exposure}

    worst = {"book": 0.0, "hold": 0.0, "replay": 0.0}
    peak = {"book": money, "hold": money, "replay": money}
    for r in rows:
        for key, col in (("book", "equity"), ("hold", "hold_equity"), ("replay", "replay_equity")):
            peak[key] = max(peak[key], r[col])
            worst[key] = min(worst[key], r[col] / peak[key] - 1)
    return {
        "started": True, "start_day": st["start_day"], "starting_money": money, "last_day": last["day"],
        "days_run": len(rows), "days_toward_verdict": calendar, "days_needed_for_verdict": VERDICT_DAYS,
        "book": {**line(last["equity"], last["exposure"]), "gate": bool(last["gate"]), "rank": last["rank"],
                 "r28": last["r28"], "targets": json.loads(last["targets"]), "worst_fall": worst["book"],
                 "last_fill_was_catch_up": bool(last["catch_up"]), "catch_up_days": sum(r["catch_up"] for r in rows)},
        "hold": {**line(last["hold_equity"], last["hold_exposure"]), "worst_fall": worst["hold"]},
        "replay": {**line(last["replay_equity"], last["replay_exposure"]), "worst_fall": worst["replay"]},
        "gap_to_replay_pp": gaps[-1], "largest_gap_to_replay_pp": max(gaps, key=abs),
        "largest_daily_gap_to_replay_pp": max(daily), "gap_limit_pp": GAP_LIMIT_PP,
    }


__all__ = ["BookError", "MONEY", "run", "status"]
