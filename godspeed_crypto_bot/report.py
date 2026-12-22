"""The comparison: the account (live, paper or dry-run) against the backtest's assumptions on the same days.

The shadow ledger is the backtest on those days: fills at the daily open with the backtest's fees and
slippage tiers, funding as the daily rate times the close. The account is what really happened (or, in
paper, what the order book and the actual hourly funding would have given). The report puts the two side
by side and splits the difference into the parts the backtest assumed: fills (slippage against the
decision mid), fees, funding, and orders that never happened (skipped as too small, failed, halted).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import news_book, records, strategy_file, trend_gate_book
from .ledger import MODEL_SLIPPAGE, PERP_FEE, SPOT_FEE
from .names import DISPLAY_NAME

FEE = {"perp": PERP_FEE, "spot": SPOT_FEE}


def _series(store, book):
    return {r["day"]: (r["equity"], json.loads(r["detail"] or "{}")) for r in store.equity_series(book)}


def compare(store, start: date | None = None, end: date | None = None):
    shadow = _series(store, "shadow_total")
    trend = _series(store, "shadow_trend")
    carry = _series(store, "shadow_carry")
    account = _series(store, "account")
    days = sorted(d for d in shadow if d in account)
    if start:
        days = [d for d in days if d >= str(start)]
    if end:
        days = [d for d in days if d <= str(end)]
    out = {"days": len(days), "first_day": days[0] if days else None, "last_day": days[-1] if days else None}
    if len(days) >= 1:
        s0, s1 = shadow[days[0]][0], shadow[days[-1]][0]
        a0, a1 = account[days[0]][0], account[days[-1]][0]
        out["shadow_return"] = s1 / s0 - 1 if s0 else None
        out["account_return"] = a1 / a0 - 1 if a0 else None
        out["difference"] = (out["account_return"] or 0) - (out["shadow_return"] or 0)

        def delta(series, key):
            if days[0] not in series or days[-1] not in series:
                return None
            return series[days[-1]][1].get(key, 0.0) - series[days[0]][1].get(key, 0.0)

        out["shadow"] = {
            book: {k: delta(series, k) for k in ("price_pnl", "funding", "fees", "slippage")}
            for book, series in (("trend", trend), ("carry", carry))
        }
    lo, hi = days[0] if days else "0000", days[-1] if days else "9999"
    rows = store.db.execute(
        "SELECT market, coin, filled, avg_px, decision_mid, fee, slippage_bps, status FROM orders "
        "WHERE mode=? AND network=? AND day>? AND day<=? AND filled>0",
        (store.mode, store.network, lo, hi),
    ).fetchall()
    fills = {}
    for r in rows:
        f = fills.setdefault(r["market"], {"orders": 0, "notional": 0.0, "fees": 0.0, "model_fees": 0.0,
                                           "slippage_cost": 0.0, "model_slippage_cost": 0.0})
        notional = r["filled"] * (r["avg_px"] or r["decision_mid"] or 0)
        f["orders"] += 1
        f["notional"] += notional
        f["fees"] += r["fee"] or 0.0
        f["model_fees"] += notional * FEE[r["market"]]
        f["slippage_cost"] += notional * (r["slippage_bps"] or 0.0) / 1e4
        f["model_slippage_cost"] += notional * MODEL_SLIPPAGE.get(r["coin"], 15e-4)
    for f in fills.values():
        f["slippage_bps"] = f["slippage_cost"] / f["notional"] * 1e4 if f["notional"] else None
        f["model_slippage_bps"] = f["model_slippage_cost"] / f["notional"] * 1e4 if f["notional"] else None
    out["fills"] = fills
    t0 = int(datetime.fromisoformat(lo).replace(tzinfo=timezone.utc).timestamp() * 1000) + 86_400_000 if days else 0
    t1 = int(datetime.fromisoformat(hi).replace(tzinfo=timezone.utc).timestamp() * 1000) + 86_400_000 if days else 0
    fr = store.db.execute(
        "SELECT source, SUM(usdc) AS usdc, COUNT(*) AS n FROM funding WHERE mode=? AND network=? AND time_ms>? "
        "AND time_ms<=? GROUP BY source", (store.mode, store.network, t0, t1)).fetchall()
    out["funding_actual"] = {r["source"]: {"usdc": r["usdc"], "payments": r["n"]} for r in fr}
    sk = store.db.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(notional), 0) AS usd FROM skipped_orders WHERE mode=? AND network=? "
        "AND day>? AND day<=?", (store.mode, store.network, lo, hi)).fetchone()
    out["skipped_orders"] = {"count": sk["n"], "notional": sk["usd"]}
    bad = store.db.execute(
        "SELECT status, COUNT(*) AS n FROM orders WHERE mode=? AND network=? AND day>? AND day<=? AND status IN "
        "('failed', 'failed_leg', 'unwound', 'unfilled', 'stopped_day_cap') GROUP BY status",
        (store.mode, store.network, lo, hi)).fetchall()
    out["not_done"] = {r["status"]: r["n"] for r in bad}
    ga = store.db.execute(
        "SELECT action, COUNT(*) AS n FROM guard_actions WHERE mode=? AND network=? AND ts>=? GROUP BY action",
        (store.mode, store.network, t0 / 1000 - 86400)).fetchall()
    out["guard_actions"] = {r["action"]: r["n"] for r in ga}
    return out


def _pct(x):
    return "n/a" if x is None else f"{x * 100:+.2f}%"


def _usd(x):
    return "n/a" if x is None else f"{x:,.2f}"


def ict_doc(cfg, store, today: date):
    """The ICT test's numbers for the week to ``today`` and since its start; None when it has no records."""
    if not records.ict_started(store.db, cfg.ict.mode, cfg.ict.network):
        return None  # never switched on: the ICT code is not even loaded
    from . import ict_book

    v = ict_book.view(store.db, cfg.ict.mode, cfg.ict.network)
    if v is None:
        return None
    since = int(datetime.combine(today - timedelta(days=7), datetime.min.time(), tzinfo=timezone.utc).timestamp() * 1000)
    week = [r for r in v["closed"] if r["exit_ts"] >= since]
    doc = {"started": v["start"]["day"], "starting_money": v["start"]["money"], "money": v["money"],
           "week": ict_book.stats(week), "all": v["totals"], "verdict": v["verdict"]}
    if cfg.ict.mode == "live":
        week_rows = [r for r in v["rows"] if r["exit_ts"] is not None and r["exit_ts"] >= since
                     and (r["entry_ts"] is not None or r["status"] == "not_entered")]
        doc["practice"] = {"week": ict_book.practice_stats(week_rows), "all": v["practice"],
                           "note": ict_book.DRIFT_SENTENCE}
    return doc


def _ict_lines(doc):
    from . import ict_book

    def line(title, s):
        r = "n/a" if s["average_r"] is None else f"{s['average_r']:+.2f} R"
        return (f"- {title}: {s['trades']} closed trades, {s['wins']} won, {s['losses']} lost, average {r} per trade, "
                f"net {_usd(s['net_usdc'])} USDC after costs ({_usd(s['fees_usdc'])} USDC of fees)")

    lines = ["## ICT test (play money, a separate book)", "",
             f"Started {doc['started']} with {_usd(doc['starting_money'])} USDC; now {_usd(doc['money'])} USDC.",
             line("Last 7 days", doc["week"]), line("Since the start", doc["all"])]
    if doc["verdict"] is None:
        lines.append(f"- Is the average result after costs above zero? Asked from {ict_book.MIN_TRADES_FOR_VERDICT} "
                     f"closed trades; so far {doc['all']['trades']}.")
    else:
        lines.append(f"- Is the average result after costs above zero? {'Yes' if doc['verdict'] else 'No'}, over "
                     f"{doc['all']['trades']} closed trades.")
    if doc.get("practice"):  # after the real-market numbers above, never before them
        def pline(title, p):
            return (f"- {title}: {p['trades']} trades recorded by the exchange, net {_usd(p['net_usdc'])} USDC after "
                    f"{_usd(p['fees_usdc'])} USDC of fees and {_usd(p['funding_usdc'])} USDC of funding, "
                    f"{p['not_entered']} entries it did not fill")

        lines += ["", "On the practice exchange (what its own records say):", pline("Last 7 days", doc["practice"]["week"]),
                  pline("Since the start", doc["practice"]["all"]), doc["practice"]["note"]]
    return lines + [""]


def _ai_news_lines(doc):
    lines = ["## AI news test (play money, separate books)", "",
             f"Progress: {doc['decisions']} of {doc['needed']['decisions']} paper decisions and "
             f"{doc['calendar_days']} of {doc['needed']['calendar_days']} calendar days.", ""]
    for book, title in (("news", "News selection"), ("risk_gate", "News risk gate")):
        perf = doc["books"][book]
        lines += [f"- {title}: verdict {doc['verdicts'][book]}; return after costs {_pct(perf['return'])}; "
                  f"excess over unchanged mix {_pct(perf.get('excess_return'))}; maximum drawdown "
                  f"{_pct(-perf['max_drawdown'] if perf['max_drawdown'] is not None else None)}; first-half excess "
                  f"{_pct(perf.get('excess_first_half_return'))}; second-half excess "
                  f"{_pct(perf.get('excess_second_half_return'))}"]
    if not doc["ready"]:
        lines += ["", "No pass or stop verdict is made before both gates are met. After that, excess return must be "
                  "above zero overall and in both chronological halves."]
    lines += ["", "### News sources", ""]
    lines += [f"- {row['source']}: {'fetched' if row['ok'] else 'failed'} at "
              f"{datetime.fromtimestamp(row['fetched_at'], tz=timezone.utc).isoformat()}; {row['detail'] or ''}"
              for row in doc["source_status"]]
    if doc["events"]:
        lines += ["", "### Latest stored events and frozen scores", ""]
        for event in doc["events"]:
            lines.append(
                f"- {event['source']}: {event['title']} | published {event['published_at']} | fetched "
                f"{event['fetched_at']} | scored {event['scored_at']} | {event['score_status']} "
                f"{event['asset'] or ''} {event['event_type'] or ''} {event['direction'] or ''} "
                f"{event['horizon'] or ''} novelty {event['novelty']} certainty {event['certainty']} confidence "
                f"{event['confidence']} source quality {event['source_quality']} | source id {event['source_id']} | "
                f"URL {event['url']} | content "
                f"{event['content_hash']} | prompt {event['prompt_hash']} | helper {event['helper_hash']} | "
                f"answer {event['raw_hash']} | route {event['model_route']}"
            )
    if doc["paper_decisions"]:
        lines += ["", "### Latest paper decisions and trades", ""]
        for decision in doc["paper_decisions"]:
            lines.append(
                f"- {decision['day']} {decision['book']}: funding {_usd(decision['funding'])}, fees "
                f"{_usd(decision['fees'])}, slippage {_usd(decision['slippage'])}, equity "
                f"{_usd(decision['equity'])}; reasons {decision['reasons']}; targets {decision['targets']}; "
                f"trades {decision['trades']}"
            )
    return lines + [""]


def _trend_gate_lines(doc):
    lines = ["## Trend gate test", "", "Practice with pretend money. The rule comes from a published study of crypto "
             "prices.", ""]
    if not doc.get("started"):
        return lines + [doc.get("note") or "The book has not run yet.", "", doc["verdict_rule"], ""]
    book, hold, mix = doc["book"], doc["hold"], doc.get("mix")
    label = trend_gate_book.mix_span(doc)[0]
    mix_text = (f"the unchanged daily mix {_pct(mix['result'])}" + ("" if label == "same days" else f" ({label})") if mix else
                "the unchanged daily mix has too few recorded days to compare")
    lines += [
        f"- Days run: {doc['days_run']}, from {doc['start_day']} to {doc['last_day']}, "
        f"starting with {_usd(doc['starting_money'])} pretend USDC.",
        f"- Return: {_pct(book['result'])}; worst fall from a high point {_pct(book['worst_fall'])}; "
        f"in the market on average {book['invested'] * 100:.0f}% of the time.",
        f"- Over the same days: holding Bitcoin and Ether {_pct(hold['result'])} (worst fall "
        f"{_pct(hold['worst_fall'])}); {mix_text}.",
        (f"- Verdict after {doc['verdict_days']} days: {doc['verdict']}." if doc["verdict"] != "collecting" else
         f"- Days toward the {doc['days_needed_for_verdict']}-day verdict: {doc['days_toward_verdict']}."),
        f"- Days that ran late: {doc['days_late']}; days caught up afterwards: {doc['days_catch_up']}"
        + (f"; days with some funding missing: {doc['days_funding_short']}" if doc["days_funding_short"] else "") + ".",
        f"- {doc['verdict_reason']}",
        "", "The test against the past:",
    ]
    hist = doc["history"]
    lines += [f"- {x}" for x in hist["lines"]] if hist["available"] else [f"- {hist['note']}"]
    lines += ["", '"Return for the risk taken" is the yearly return divided by how much the daily results swing; higher '
              "is better."]
    return lines + ["", f"The rule: {doc['verdict_rule']}", ""]


def markdown(cfg, doc_week, doc_all, today, ict=None, ai_news=None, trend_gate=None):
    lines = [
        f"# {DISPLAY_NAME}: week to {today}",
        "",
        f"Mode {cfg.mode}, network {cfg.network}, strategy: {strategy_file.words(cfg)}, capital cap {cfg.capital_cap_usdc:,.0f} USDC.",
        "The backtest column is the shadow ledger: the backtest's assumptions (fill at the daily open, its fees",
        "and slippage tiers, daily funding times the close) applied to the same days and the same decisions.",
        "",
    ]
    for title, doc in (("Last 7 days", doc_week), ("Since the start", doc_all)):
        lines += [f"## {title}", ""]
        if not doc["days"]:
            lines += ["No days recorded yet.", ""]
            continue
        lines += [
            f"Days {doc['first_day']} to {doc['last_day']} ({doc['days']} closes).",
            "",
            f"- Account return: {_pct(doc.get('account_return'))}",
            f"- Backtest assumptions on the same days: {_pct(doc.get('shadow_return'))}",
            f"- Difference: {_pct(doc.get('difference'))}",
        ]
        for market, f in sorted(doc["fills"].items()):
            lines.append(
                f"- {market} fills: {f['orders']} orders, {_usd(f['notional'])} USDC traded; slippage against the "
                f"decision mid {f['slippage_bps'] if f['slippage_bps'] is None else round(f['slippage_bps'], 2)} bps "
                f"(backtest assumed {round(f['model_slippage_bps'], 2) if f['model_slippage_bps'] else 'n/a'} bps); "
                f"fees {_usd(f['fees'])} (backtest {_usd(f['model_fees'])})"
            )
        for src, fa in doc["funding_actual"].items():
            lines.append(f"- Funding booked ({src}): {_usd(fa['usdc'])} USDC over {fa['payments']} payments")
        sh = doc.get("shadow", {})
        if sh:
            lines.append(
                "- Backtest funding: trend " + _usd(sh["trend"]["funding"]) + ", carry " + _usd(sh["carry"]["funding"])
                + " USDC; backtest fees and slippage: " + _usd(
                    sum((sh[b]["fees"] or 0) + (sh[b]["slippage"] or 0) for b in ("trend", "carry"))) + " USDC"
            )
        lines.append(f"- Orders skipped as too small: {doc['skipped_orders']['count']} "
                     f"({_usd(doc['skipped_orders']['notional'])} USDC)")
        if doc["not_done"]:
            lines.append(f"- Orders not done: {doc['not_done']}")
        if doc["guard_actions"]:
            lines.append(f"- Guard actions: {doc['guard_actions']}")
        lines.append("")
    if ict:
        lines += _ict_lines(ict)
    if ai_news:
        lines += _ai_news_lines(ai_news)
    if trend_gate:
        lines += _trend_gate_lines(trend_gate)
    return "\n".join(lines)


def weekly(cfg, store, today: date | None = None, out_dir: Path | None = None):
    today = today or datetime.now(timezone.utc).date()
    week = compare(store, today - timedelta(days=7), today)
    whole = compare(store)
    ict = ict_doc(cfg, store, today)
    ai_news = news_book.snapshot(store)
    trend_gate = trend_gate_book.snapshot(store, cfg.state_path)
    text = markdown(cfg, week, whole, today, ict, ai_news, trend_gate)
    out_dir = Path(out_dir or cfg.reports_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"weekly-{cfg.mode}-{cfg.network}-{today}.md"
    path.write_text(text, encoding="utf-8")
    (out_dir / f"weekly-{cfg.mode}-{cfg.network}-{today}.json").write_text(
        json.dumps({"week": week, "all": whole, **({"ict": ict} if ict else {}), "ai_news": ai_news, "trend_gate": trend_gate},
                   indent=1, default=str), encoding="utf-8")
    return path, text
