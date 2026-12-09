"""Deterministic paper-only books built from point-in-time event scores.

This module cannot reach a venue, keys, orders, or live mode. Callers provide frozen scores,
separate spot/perpetual marks, funding rates, and a copy of the unchanged strategy targets.
"""

from __future__ import annotations

import json
import time
from datetime import date

from .ledger import MODEL_SLIPPAGE, PERP_FEE, SPOT_FEE

ASSETS = ("BTC", "ETH", "SOL")
NOVELTY_MIN = 0.65
CERTAINTY_MIN = 0.70
CONFIDENCE_MIN = 0.65
SOURCE_QUALITY_MIN = 0.70
BOOKS = ("news", "risk_gate", "mix_reference")


def _loads(value, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def qualifying_scores(store, after_ts: float, cutoff_ts: float):
    """Return confirmed scores that were both fetched and scored by the decision cutoff."""
    rows = store.db.execute(
        "SELECT s.id, s.asset, s.direction, e.source FROM news_scores s "
        "JOIN news_events e ON e.id=s.event_id WHERE s.status='valid' AND s.asset IN ('BTC','ETH','SOL') "
        "AND e.fetched_at>? AND e.fetched_at<=? AND s.scored_at<=? "
        "AND s.novelty>=? AND s.certainty>=? AND s.confidence>=? AND s.source_quality>=? "
        "AND s.horizon IN ('next_day','multi_day') ORDER BY s.id",
        (after_ts, cutoff_ts, cutoff_ts, NOVELTY_MIN, CERTAINTY_MIN, CONFIDENCE_MIN, SOURCE_QUALITY_MIN),
    ).fetchall()
    grouped = {}
    for row in rows:
        key = (row["asset"], row["direction"])
        item = grouped.setdefault(key, {"sources": set(), "ids": []})
        item["sources"].add(row["source"])
        item["ids"].append(row["id"])
    confirmed = {key: value for key, value in grouped.items() if len(value["sources"]) >= 2}
    positive = {asset for (asset, direction) in confirmed if direction == "positive"}
    adverse = {asset for (asset, direction) in confirmed if direction == "negative"}
    ids = sorted({score_id for item in confirmed.values() for score_id in item["ids"]})
    return positive, adverse, ids


def risk_gated_targets(trend_targets, carry_targets, current_positions, adverse_assets):
    """Gate only new positive risk while preserving independent reductions and carry pairs."""
    trend, carry = {}, {}
    for coin in ASSETS:
        wanted_trend = float(trend_targets.get(coin, 0.0))
        wanted_carry = carry_targets.get(coin) or {}
        wanted_perp = float(wanted_carry.get("perp", 0.0))
        wanted_spot = float(wanted_carry.get("spot", 0.0))
        current_trend = float(current_positions.get(f"{coin}:trend_perp", 0.0))
        current_perp = float(current_positions.get(f"{coin}:carry_perp", 0.0))
        current_spot = float(current_positions.get(f"{coin}:carry_spot", 0.0))
        if coin in adverse_assets:
            if wanted_trend > max(current_trend, 0.0):
                wanted_trend = max(current_trend, 0.0)
            if wanted_spot > max(current_spot, 0.0):
                wanted_perp, wanted_spot = current_perp, current_spot
        trend[coin] = wanted_trend
        carry[coin] = {"perp": wanted_perp, "spot": wanted_spot}
    return trend, carry


def _state(store, book, day, capital):
    row = store.db.execute("SELECT * FROM news_book_state WHERE book=?", (book,)).fetchone()
    if row:
        return {"cash": row["cash"], "positions": _loads(row["positions"], {}),
                "peak": row["peak_equity"], "starting_capital": row["starting_capital"],
                "start_day": row["start_day"]}
    state = {"cash": float(capital), "positions": {}, "peak": float(capital),
             "starting_capital": float(capital), "start_day": str(day)}
    store.db.execute(
        "INSERT INTO news_book_state(book, start_day, starting_capital, cash, positions, peak_equity, updated_at) "
        "VALUES (?,?,?,?,?,?,?)", (book, str(day), capital, capital, "{}", capital, time.time()),
    )
    return state


def _component_targets(trend_targets, carry_targets):
    out = {}
    for coin in ASSETS:
        carry = carry_targets.get(coin) or {}
        out[f"{coin}:trend_perp"] = float(trend_targets.get(coin, 0.0))
        out[f"{coin}:carry_perp"] = float(carry.get("perp", 0.0))
        out[f"{coin}:carry_spot"] = float(carry.get("spot", 0.0))
    return out


def _coin_market(key):
    coin, component = key.split(":", 1)
    return coin, "spot" if component.endswith("spot") else "perp"


def _price(prices, key):
    coin, market = _coin_market(key)
    return float(prices[coin][market])


def _equity(state, prices):
    return state["cash"] + sum(quantity * _price(prices, key) for key, quantity in state["positions"].items())


def _apply_funding(state, prices, funding_rates):
    amount = 0.0
    for key, quantity in state["positions"].items():
        coin, market = _coin_market(key)
        if market == "perp":
            amount -= float(quantity) * float(prices[coin]["perp"]) * float(funding_rates.get(coin, 0.0))
    state["cash"] += amount
    return amount


def _ending_cash(state, targets, prices):
    cash = float(state["cash"])
    for key in set(state["positions"]) | set(targets):
        old = float(state["positions"].get(key, 0.0))
        target = float(targets.get(key, 0.0))
        delta = target - old
        coin, market = _coin_market(key)
        price = float(prices[coin][market])
        cost_rate = (SPOT_FEE if market == "spot" else PERP_FEE) + MODEL_SLIPPAGE.get(coin, 15e-4)
        cash -= delta * price + abs(delta) * price * cost_rate
    return cash


def _affordable_long_targets(state, desired, prices):
    """Scale a long-only target until modeled execution leaves no borrowed cash."""
    if _ending_cash(state, desired, prices) >= 0:
        return desired
    zero = {key: 0.0 for key in desired}
    if _ending_cash(state, zero, prices) < -1e-9:
        raise ValueError("long-only paper book cannot liquidate without borrowing")
    low, high = 0.0, 1.0
    for _ in range(64):
        mid = (low + high) / 2
        candidate = {key: value * mid for key, value in desired.items()}
        if _ending_cash(state, candidate, prices) >= 0:
            low = mid
        else:
            high = mid
    return {key: value * low for key, value in desired.items()}


def _trade(store, run_id, day, book, state, targets, prices, reasons, funding):
    before = dict(state["positions"])
    trades, fees, slippage = [], 0.0, 0.0
    for key in sorted(set(before) | set(targets)):
        coin, market = _coin_market(key)
        price = float(prices[coin][market])
        old, target = float(before.get(key, 0.0)), float(targets.get(key, 0.0))
        delta = target - old
        if abs(delta) < 1e-12:
            continue
        notional = abs(delta) * price
        fee = notional * (SPOT_FEE if market == "spot" else PERP_FEE)
        slip = notional * MODEL_SLIPPAGE.get(coin, 15e-4)
        state["cash"] -= delta * price + fee + slip
        state["positions"][key] = target
        fees += fee
        slippage += slip
        trades.append({"asset": coin, "component": key.split(":", 1)[1], "market": market,
                       "from": old, "to": target, "price": price, "fee": fee, "slippage": slip})
    state["positions"] = {key: value for key, value in state["positions"].items() if abs(value) >= 1e-12}
    if book == "news" and state["cash"] < -1e-8:
        raise ValueError("long-only paper book attempted to borrow cash")
    if book == "news" and state["cash"] < 0:
        state["cash"] = 0.0
    equity = _equity(state, prices)
    state["peak"] = max(state["peak"], equity)
    drawdown = 1 - equity / state["peak"] if state["peak"] else 0.0
    store.db.execute(
        "UPDATE news_book_state SET cash=?, positions=?, peak_equity=?, updated_at=? WHERE book=?",
        (state["cash"], json.dumps(state["positions"], sort_keys=True), state["peak"], time.time(), book),
    )
    store.db.execute(
        "INSERT INTO news_book_decisions(run_id, day, book, targets, before_positions, after_positions, trades, "
        "funding, fees, slippage, equity, reasons) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, str(day), book, json.dumps(targets, sort_keys=True), json.dumps(before, sort_keys=True),
         json.dumps(state["positions"], sort_keys=True), json.dumps(trades, sort_keys=True), funding, fees, slippage,
         equity, json.dumps(reasons, sort_keys=True)),
    )
    store.db.execute(
        "INSERT INTO news_book_equity(day, book, equity, drawdown, funding, fees, slippage) VALUES (?,?,?,?,?,?,?)",
        (str(day), book, equity, drawdown, funding, fees, slippage),
    )
    return {"equity": equity, "drawdown": drawdown, "funding": funding, "fees": fees,
            "slippage": slippage, "trades": len(trades)}


def _validate_inputs(prices, trend_targets, carry_targets, funding_rates):
    if set(prices) != set(ASSETS):
        raise ValueError("prices must name BTC, ETH and SOL")
    for asset in ASSETS:
        if set(prices[asset]) != {"perp", "spot"} or any(float(value) <= 0 for value in prices[asset].values()):
            raise ValueError("each asset needs positive spot and perpetual marks")
        float(trend_targets.get(asset, 0.0))
        carry = carry_targets.get(asset) or {}
        float(carry.get("perp", 0.0))
        float(carry.get("spot", 0.0))
        float(funding_rates.get(asset, 0.0))


def run_day(store, day: date, decision_ts: float, prices, trend_targets, carry_targets, funding_rates=None,
            capital=2_000.0):
    """Atomically claim and finish one paper day, or return the already-complete run."""
    funding_rates = dict(funding_rates or {})
    _validate_inputs(prices, trend_targets, carry_targets, funding_rates)
    with store.tx():
        existing = store.db.execute("SELECT * FROM news_book_runs WHERE day=?", (str(day),)).fetchone()
        if existing and existing["status"] == "complete":
            return {"day": str(day), "status": "already complete", "run_id": existing["id"]}
        if existing:
            store.db.execute("DELETE FROM news_book_decisions WHERE run_id=?", (existing["id"],))
            store.db.execute("DELETE FROM news_book_equity WHERE day=?", (str(day),))
            store.db.execute("DELETE FROM news_book_runs WHERE id=?", (existing["id"],))
        previous = store.db.execute(
            "SELECT MAX(decision_ts) FROM news_book_runs WHERE status='complete'"
        ).fetchone()[0]
        previous_cutoff = float(previous if previous is not None else decision_ts - 86_400)
        positive, adverse, score_ids = qualifying_scores(store, previous_cutoff, decision_ts)
        cur = store.db.execute(
            "INSERT INTO news_book_runs(day, decision_ts, previous_cutoff, prices, trend_targets, carry_targets, "
            "funding_rates, positive_assets, adverse_assets, score_ids, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(day), decision_ts, previous_cutoff, json.dumps(prices, sort_keys=True),
             json.dumps(trend_targets, sort_keys=True), json.dumps(carry_targets, sort_keys=True),
             json.dumps(funding_rates, sort_keys=True), json.dumps(sorted(positive)), json.dumps(sorted(adverse)),
             json.dumps(score_ids), "running", time.time()),
        )
        run_id = cur.lastrowid

        news_state = _state(store, "news", day, capital)
        news_funding = _apply_funding(news_state, prices, funding_rates)
        news_equity = _equity(news_state, prices)
        weight = 1 / len(positive) if positive else 0.0
        desired = {f"{asset}:news_perp": news_equity * weight / float(prices[asset]["perp"])
                   if asset in positive else 0.0 for asset in ASSETS}
        news_targets = _affordable_long_targets(news_state, desired, prices)
        results = {"news": _trade(store, run_id, day, "news", news_state, news_targets, prices,
                                  {"positive_assets": sorted(positive), "score_ids": score_ids}, news_funding)}

        reference_state = _state(store, "mix_reference", day, capital)
        reference_funding = _apply_funding(reference_state, prices, funding_rates)
        reference_targets = _component_targets(trend_targets, carry_targets)
        results["mix_reference"] = _trade(
            store, run_id, day, "mix_reference", reference_state, reference_targets, prices,
            {"source": "unchanged trend and carry targets"}, reference_funding,
        )

        risk_state = _state(store, "risk_gate", day, capital)
        risk_funding = _apply_funding(risk_state, prices, funding_rates)
        gated_trend, gated_carry = risk_gated_targets(
            trend_targets, carry_targets, risk_state["positions"], adverse,
        )
        results["risk_gate"] = _trade(
            store, run_id, day, "risk_gate", risk_state, _component_targets(gated_trend, gated_carry), prices,
            {"adverse_assets": sorted(adverse), "score_ids": score_ids}, risk_funding,
        )
        store.db.execute(
            "UPDATE news_book_runs SET status='complete', finished_at=? WHERE id=?", (time.time(), run_id),
        )
        return {"day": str(day), "status": "complete", "run_id": run_id,
                "positive_assets": sorted(positive), "adverse_assets": sorted(adverse),
                "scores": score_ids, "books": results}


__all__ = ["BOOKS", "qualifying_scores", "risk_gated_targets", "run_day"]
