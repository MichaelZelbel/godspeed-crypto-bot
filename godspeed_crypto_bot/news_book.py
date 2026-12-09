"""Deterministic paper-only books built from validated, point-in-time event scores.

This module has no venue, key, order or live-mode interface. It receives prices and a copy of the
unchanged mix targets as plain data, then updates three isolated virtual ledgers: news selection,
the risk-gated copy, and the unchanged mix reference used for comparison.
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
HORIZONS = ("next_day", "multi_day")
BOOKS = ("news", "risk_gate", "mix_reference")


def _loads(value, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def qualifying_scores(store, after_ts: float, cutoff_ts: float):
    rows = store.db.execute(
        "SELECT s.id, s.asset, s.direction, e.source FROM news_scores s "
        "JOIN news_events e ON e.id=s.event_id WHERE s.status='valid' AND s.asset IN ('BTC','ETH','SOL') "
        "AND e.fetched_at>? AND e.fetched_at<=? AND s.novelty>=? AND s.certainty>=? AND s.confidence>=? "
        "AND s.source_quality>=? AND s.horizon IN ('next_day','multi_day') ORDER BY s.id",
        (after_ts, cutoff_ts, NOVELTY_MIN, CERTAINTY_MIN, CONFIDENCE_MIN, SOURCE_QUALITY_MIN),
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


def risk_gated_targets(mix_targets, current_positions, adverse_assets):
    out = {}
    for coin in ASSETS:
        wanted = mix_targets.get(coin) or {}
        perp, spot = float(wanted.get("perp", 0.0)), float(wanted.get("spot", 0.0))
        current_perp = float(current_positions.get(f"{coin}:perp", 0.0))
        current_spot = float(current_positions.get(f"{coin}:spot", 0.0))
        if coin in adverse_assets:
            if spot > max(current_spot, 0.0):
                perp, spot = current_perp, current_spot  # a carry pair is kept together
            elif perp > max(current_perp, 0.0):
                perp = current_perp
        out[coin] = {"perp": perp, "spot": spot}
    return out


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


def _flatten(targets):
    return {f"{coin}:{market}": float(targets.get(coin, {}).get(market, 0.0))
            for coin in ASSETS for market in ("perp", "spot")}


def _equity(state, prices):
    return state["cash"] + sum(quantity * prices[key.split(":", 1)[0]]
                               for key, quantity in state["positions"].items())


def _trade(store, run_id, day, book, state, targets, prices, reasons):
    before = dict(state["positions"])
    trades, fees, slippage = [], 0.0, 0.0
    for key in sorted(set(before) | set(targets)):
        coin, market = key.split(":", 1)
        price = float(prices[coin])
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
        trades.append({"asset": coin, "market": market, "from": old, "to": target,
                       "price": price, "fee": fee, "slippage": slip})
    state["positions"] = {key: value for key, value in state["positions"].items() if abs(value) >= 1e-12}
    equity = _equity(state, prices)
    state["peak"] = max(state["peak"], equity)
    drawdown = 1 - equity / state["peak"] if state["peak"] else 0.0
    store.db.execute(
        "UPDATE news_book_state SET cash=?, positions=?, peak_equity=?, updated_at=? WHERE book=?",
        (state["cash"], json.dumps(state["positions"], sort_keys=True), state["peak"], time.time(), book),
    )
    store.db.execute(
        "INSERT INTO news_book_decisions(run_id, day, book, targets, before_positions, after_positions, trades, "
        "fees, slippage, equity, reasons) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, str(day), book, json.dumps(targets, sort_keys=True), json.dumps(before, sort_keys=True),
         json.dumps(state["positions"], sort_keys=True), json.dumps(trades, sort_keys=True), fees, slippage, equity,
         json.dumps(reasons, sort_keys=True)),
    )
    store.db.execute(
        "INSERT INTO news_book_equity(day, book, equity, drawdown, fees, slippage) VALUES (?,?,?,?,?,?)",
        (str(day), book, equity, drawdown, fees, slippage),
    )
    return {"equity": equity, "drawdown": drawdown, "fees": fees, "slippage": slippage, "trades": len(trades)}


def run_day(store, day: date, decision_ts: float, prices, mix_targets, capital=2_000.0):
    existing = store.db.execute("SELECT * FROM news_book_runs WHERE day=?", (str(day),)).fetchone()
    if existing:
        return {"day": str(day), "status": "already complete", "run_id": existing["id"]}
    if set(prices) != set(ASSETS) or any(float(prices[asset]) <= 0 for asset in ASSETS):
        raise ValueError("prices must name positive BTC, ETH and SOL prices")
    previous = store.db.execute("SELECT MAX(decision_ts) FROM news_book_runs").fetchone()[0]
    previous_cutoff = float(previous if previous is not None else decision_ts - 86_400)
    positive, adverse, score_ids = qualifying_scores(store, previous_cutoff, decision_ts)
    cur = store.db.execute(
        "INSERT INTO news_book_runs(day, decision_ts, previous_cutoff, prices, mix_targets, positive_assets, "
        "adverse_assets, score_ids, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (str(day), decision_ts, previous_cutoff, json.dumps(prices, sort_keys=True),
         json.dumps(mix_targets, sort_keys=True), json.dumps(sorted(positive)), json.dumps(sorted(adverse)),
         json.dumps(score_ids), time.time()),
    )
    run_id = cur.lastrowid
    news_state = _state(store, "news", day, capital)
    news_equity = _equity(news_state, prices)
    weight = 1 / len(positive) if positive else 0.0
    news_targets = {f"{asset}:perp": news_equity * weight / float(prices[asset]) if asset in positive else 0.0
                    for asset in ASSETS}
    results = {"news": _trade(store, run_id, day, "news", news_state, news_targets, prices,
                              {"positive_assets": sorted(positive), "score_ids": score_ids})}
    reference_state = _state(store, "mix_reference", day, capital)
    reference_targets = _flatten(mix_targets)
    results["mix_reference"] = _trade(store, run_id, day, "mix_reference", reference_state, reference_targets,
                                      prices, {"source": "unchanged mix targets"})
    risk_state = _state(store, "risk_gate", day, capital)
    gated = risk_gated_targets(mix_targets, risk_state["positions"], adverse)
    results["risk_gate"] = _trade(store, run_id, day, "risk_gate", risk_state, _flatten(gated), prices,
                                  {"adverse_assets": sorted(adverse), "score_ids": score_ids})
    return {"day": str(day), "status": "complete", "run_id": run_id, "positive_assets": sorted(positive),
            "adverse_assets": sorted(adverse), "scores": score_ids, "books": results}


__all__ = ["BOOKS", "qualifying_scores", "risk_gated_targets", "run_day"]
