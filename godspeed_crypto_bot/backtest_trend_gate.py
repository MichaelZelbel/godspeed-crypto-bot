"""`godspeed-crypto-bot backtest trend-gate`: the trend gate (trend_gate.py) tested once against Hyperliquid's past.

Public market data only (daily candles and hourly funding through venue/hyperliquid.py and the backtest's PriceCache),
never a key, any mode. It tests exactly the rule in trend_gate.py: there is no option that changes the look-back, the
holding period, the tercile, the 365-value minimum or the coins, and no search over settings.

The report keeps two periods apart, "the study's own years" (the first day the gate can be on, to 2023-08-28) and
"years the study never saw" (2023-09-01 to the last closed day), each against holding the same market all the time
with the same costs, once with the bot's fee, slippage and funding and once with the study's 15 bps cost. Each period
is walked on its own: money starts in cash on its first day, holding buys on that day. The rank always uses the whole
history before the day. A report is written only when the whole test ran; a failure midway leaves none.
"""

from __future__ import annotations

import json
import math
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import trend_gate as tg
from .backtest import BacktestError, PriceCache
from .ledger import MODEL_SLIPPAGE, PERP_FEE

FIRST_LINE = "A test against the past, not a forecast."
DEFAULT_MONEY = 2000.0
PAPER_END = date(2023, 8, 28)
UNSEEN_START = date(2023, 9, 1)
PERIODS = (("the study's own years", "paper"), ("years the study never saw", "unseen"))


class GentleMarket:
    """The market the history build reads through: the same Hyperliquid data, fetched without a burst.

    The build runs from the server's address that the ICT test reads mainnet from every minute, so it pauses between
    pages, waits out an HTTP 429 with a growing delay, and keeps every full page of funding it has fetched in a file, so
    a build that was throttled midway goes on from there the next time instead of asking for a coin's whole span again.
    Only the history build uses it; the ICT test and the guard keep their own paths. Everything it returns is the data
    the plain market returns."""

    PAUSE = 1.5
    RATE_ATTEMPTS = 8
    PAGE = 500

    def __init__(self, market, folder, sleep=time.sleep, pause=None):
        self._market, self._folder, self._sleep = market, Path(folder), sleep
        self._pause = self.PAUSE if pause is None else pause

    def __getattr__(self, name):
        return getattr(self._market, name)

    def _call(self, fn, *args):
        delay = 5.0
        for k in range(self.RATE_ATTEMPTS):
            try:
                return fn(*args)
            except Exception as exc:  # noqa: BLE001 - only "too many requests" is waited out
                if getattr(exc, "status_code", None) != 429 or k == self.RATE_ATTEMPTS - 1:
                    raise
                self._sleep(delay)
                delay = min(delay * 2, 120.0)
        raise AssertionError("unreachable")

    def daily_candles(self, inst, start, end):
        self._sleep(self._pause)
        return self._call(self._market.daily_candles, inst, start, end)

    def funding_history(self, coin, start_ms, end_ms):
        path = self._folder / f"funding-pages-{coin}.json"
        doc = {}
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        if doc.get("start") != start_ms or not isinstance(doc.get("rows"), list):
            doc = {"start": start_ms, "cursor": start_ms, "rows": []}
        out = [(int(t), float(r)) for t, r in doc["rows"]]
        cursor = int(doc["cursor"])
        while cursor < end_ms:
            self._sleep(self._pause)
            rows = self._call(self._market._retry, self._market.info.funding_history, coin, cursor, end_ms)
            if not rows:
                break
            page = [(int(r["time"]), float(r["fundingRate"])) for r in rows]
            out.extend(page)
            last = page[-1][0]
            if len(rows) < self.PAGE or last + 1 <= cursor:
                break
            cursor = last + 1  # a full page: kept, so a later build goes on from here
            self._folder.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps({"start": start_ms, "cursor": cursor, "rows": [list(x) for x in out]}),
                           encoding="utf-8")
            os.replace(tmp, path)
        path.unlink(missing_ok=True)  # the whole span is in hand: the price cache keeps it from here
        seen, unique = set(), []
        for t, r in sorted(out):
            if t not in seen:
                seen.add(t)
                unique.append((t, r))
        return unique


def _pct(x, digits=1):
    return "n/a" if x is None or not math.isfinite(x) else f"{x * 100:+,.{digits}f}%"


def _share(x):
    return f"{x * 100:.0f}%"


def _usdc(x):
    return f"{x:,.2f} USDC"


def _num(x):
    return "n/a" if x is None else f"{x:.2f}"


def load_closes(cache, market, last_day):
    """(days, closes, first_traded): every closed day Hyperliquid has a daily candle for in both coins, from the first
    such day through ``last_day``, no gaps; and the first day both coins actually traded there. Hyperliquid's candles
    begin on 2020-08-19, years before its perpetuals did: those first days have prices but no trades, and they are used
    (the study's own years need them) and said so in the report."""
    insts = market.instruments()
    candles, traded = {}, {}
    for coin in tg.COINS:
        inst = insts.get((coin, "perp"))
        if inst is None:
            raise BacktestError(f"{coin} is not a perpetual on Hyperliquid now, so it cannot be tested.")
        rows = {d: c for d, c in cache.candles(inst).items() if d <= last_day}
        candles[coin] = {d: c[3] for d, c in rows.items()}
        traded[coin] = min((d for d, c in rows.items() if c[4] > 0), default=None)
        if not candles[coin]:
            raise BacktestError(f"Hyperliquid has no traded daily prices for {coin} yet.")
    first = max(min(candles[c]) for c in tg.COINS)
    last = min(max(candles[c]) for c in tg.COINS)
    days = [first + timedelta(days=k) for k in range((last - first).days + 1)]
    missing = [d for d in days if any(d not in candles[c] for c in tg.COINS)]
    if missing:
        raise BacktestError(f"Hyperliquid's daily prices for BTC and ETH have a gap on {missing[0]} "
                            f"({len(missing)} days missing); no report was written.")
    closes = {c: [candles[c][d] for d in days] for c in tg.COINS}
    firsts = [traded[c] for c in tg.COINS]
    return days, closes, (max(firsts) if all(firsts) else None)


def _slice_funding(funding, first, last):
    return {c: {d: v for d, v in funding[c].items() if first <= d <= last} for c in tg.COINS}


def _stat_doc(s):
    return {"result": s.result, "per_year": s.per_year, "sharpe": s.sharpe, "worst_fall": s.worst_fall,
            "share_of_days_invested": s.invested, "days_with_a_position": s.days_invested, "fees": s.fees,
            "slippage": s.slippage, "funding_net": s.funding, "days_with_funding": s.funding_days,
            "start_equity": s.start_equity, "end_equity": s.end_equity}


def analyse(days, closes, funding, money, start=None, end=None):
    """Everything the report says, from the closes and the funding: pure arithmetic, no I/O."""
    index = tg.index_series(closes)
    gates = tg.gate_series(index)
    on = [g.on for g in gates]
    first_possible = next((k for k, g in enumerate(gates) if g.values >= tg.MIN_VALUES), None)
    if first_possible is None:
        raise BacktestError(f"There are fewer than {tg.MIN_VALUES + tg.LOOKBACK} days of prices for BTC and ETH, so "
                            "the gate could never be on and there is nothing to test.")
    first_day, last_day = days[first_possible], days[-1]
    end = min(end, last_day) if end else last_day
    out = []
    for label, key in PERIODS:
        lo, hi = (first_day, min(PAPER_END, end)) if key == "paper" else (UNSEEN_START, end)
        if start and start > lo:
            lo = start
        if key == "unseen" and lo < UNSEEN_START:
            lo = UNSEEN_START
        if key == "paper" and lo < first_day:
            lo = first_day
        if lo >= hi or lo not in days or hi not in days:
            out.append({"key": key, "label": label, "empty": True, "start": lo, "end": hi})
            continue
        a, b = days.index(lo), days.index(hi)
        cut = {c: closes[c][: b + 1] for c in tg.COINS}
        res = {}
        for cname, costs in (("bot", tg.BOT_COSTS), ("paper_cost", tg.PAPER_COSTS)):
            fnd = _slice_funding(funding, lo, hi)
            for who, hold in (("rule", False), ("hold", True)):
                w = tg.walk(days[: b + 1], cut, on[: b + 1], fnd, a, money, costs, hold=hold)
                res[(cname, who)] = (w, tg.stats(w))
        have = sorted(d for c in tg.COINS for d, v in funding[c].items() if lo <= d <= hi and v[1])
        # per coin, the days after the start that have no funding record: those before the coin's records begin are
        # "before the history", those after its first record in the period are gaps (charged nothing, and counted)
        before, gaps = 0, 0
        for c in tg.COINS:
            mine = sorted(d for d, v in funding[c].items() if v[1])
            first_rec = next((d for d in mine if d >= lo), None)
            for k in range(1, (hi - lo).days + 1):
                d = lo + timedelta(days=k)
                if not (funding[c].get(d) or (0, 0))[1]:
                    if first_rec is None or d < first_rec:
                        before += 1
                    else:
                        gaps += 1
        out.append({"key": key, "label": label, "empty": False, "start": lo, "end": hi, "res": res,
                    "funding_from": have[0] if have else None, "funding_gaps": gaps, "funding_before": before,
                    "funding_days": len({d for d in have}), "days": (hi - lo).days})
    return {"first_traded": None, "periods": out, "first_possible": first_day, "last": last_day, "gates": gates}


def _verdict(periods, last):
    unseen = next(p for p in periods if p["key"] == "unseen")
    if unseen["empty"]:
        return None, ("This run is not the history gate: there are no days from 2023-09-01 in it.")
    if unseen["start"] != UNSEEN_START or unseen["end"] != last:
        return None, (f"This run is not the history gate: the gate is judged only on the whole stretch from "
                      f"{UNSEEN_START} to the last closed day ({last}), and this run's second period is "
                      f"{unseen['start']} to {unseen['end']}.")
    r, h = unseen["res"][("bot", "rule")][1], unseen["res"][("bot", "hold")][1]
    better_sharpe = r.sharpe is not None and h.sharpe is not None and r.sharpe > h.sharpe
    better_fall = r.worst_fall > h.worst_fall
    ok = better_sharpe and better_fall
    if ok:
        line = ("The history gate passed: on the years the study never saw, after the bot's costs and funding, the "
                f"rule beat holding on both the Sharpe ratio ({_num(r.sharpe)} against {_num(h.sharpe)}) and the "
                f"worst fall ({_pct(r.worst_fall)} against {_pct(h.worst_fall)}).")
    else:
        failed = [name for name, good in (("the Sharpe ratio", better_sharpe), ("the worst fall", better_fall))
                  if not good]
        line = ("The history gate did not pass: on the years the study never saw, after the bot's costs and funding, "
                f"the rule did not beat holding on {' and '.join(failed)} (Sharpe {_num(r.sharpe)} against "
                f"{_num(h.sharpe)}, worst fall {_pct(r.worst_fall)} against {_pct(h.worst_fall)}).")
    return ok, line


def _summary_line(p, cname="bot"):
    r, h = p["res"][(cname, "rule")][1], p["res"][(cname, "hold")][1]
    return (f"{p['label'].capitalize()}, {p['start']} to {p['end']}: the rule {_pct(r.per_year)} a year, return for the "
            f"risk taken {_num(r.sharpe)}, worst fall {_pct(r.worst_fall)}, invested {_share(r.invested)} of the time; holding "
            f"{_pct(h.per_year)} a year, return for the risk taken {_num(h.sharpe)}, worst fall {_pct(h.worst_fall)}.")


def _funding_note(p):
    if p["funding_from"] is None:
        return "funding history missing for this whole period (Hyperliquid's starts in 2023), so no funding is counted"
    note = ("funding counted on every day a position was held" if not p["funding_before"] else
            f"funding is counted from {p['funding_from']}, when Hyperliquid's funding history begins; the days "
            "before it have none, so no funding is counted for them")
    if p["funding_gaps"]:
        note += (f"; {p['funding_gaps']} coin-days inside the period have no funding record and are charged nothing")
    elif not p["funding_before"]:
        note += ": funding complete, no day missing"
    return note


def build_report(a, money, today):
    periods = a["periods"]
    ok, gate_line = _verdict(periods, a["last"])
    lines = [FIRST_LINE, "", "# Trend gate against Hyperliquid's past prices", "",
             "The rule, fixed before any result: hold the crypto market (BTC and ETH, weighted by their value) only "
             "when its 28-day return is in the top third of all 28-day returns seen so far, hold each purchase 5 days "
             "in five equal tranches, otherwise stay in cash. Never short, never borrowed money. Nothing about it was "
             "tuned after looking at a result.", "",
             f"Tested on Hyperliquid's daily prices from {a['first_possible']}, the first day the gate can be on "
             f"(it needs {tg.MIN_VALUES} past 28-day returns), to {a['last']}. Starting money {_usdc(money)} in each "
             "period.", "", "## " + "Summary", ""]
    for p in periods:
        lines.append(f"- {_summary_line(p)}" if not p["empty"] else f"- {p['label'].capitalize()}: no days to test.")
    lines += ["", gate_line, ""]
    docs = []
    for p in periods:
        if p["empty"]:
            continue
        lines += [f"## {p['label'].capitalize()}: {p['start']} to {p['end']} ({p['days']} days)", ""]
        for cname, title in (("bot", "With the bot's costs and Hyperliquid funding"),
                             ("paper_cost", "With the study's 15 bps cost on every traded amount, no funding")):
            r, h = p["res"][(cname, "rule")][1], p["res"][(cname, "hold")][1]
            lines += [f"### {title}", "",
                      f"- Return: rule {_pct(r.result)} ({_pct(r.per_year)} a year), holding {_pct(h.result)} "
                      f"({_pct(h.per_year)} a year).",
                      f"- Sharpe ratio: rule {_num(r.sharpe)}, holding {_num(h.sharpe)}.",
                      f"- Worst fall from a high point: rule {_pct(r.worst_fall)}, holding {_pct(h.worst_fall)}.",
                      f"- Share of days invested: rule {_share(r.invested)}, holding {_share(h.invested)}.",
                      f"- Fees and slippage: rule {_usdc(r.fees + r.slippage)}, holding {_usdc(h.fees + h.slippage)}."]
            if cname == "bot":
                lines.append(f"- Funding (net, positive is received): rule {_usdc(r.funding)}, holding "
                             f"{_usdc(h.funding)}; {_funding_note(p)}.")
            lines.append("")
        docs.append(p)
    lines += ["## How it was tested", "",
              f"- Market weights: circulating supply times Hyperliquid's daily close, BTC {tg.SUPPLY['BTC']:,.0f} and "
              f"ETH {tg.SUPPLY['ETH']:,.0f} coins, read on {tg.SUPPLY_READ_ON} from {tg.SUPPLY_SOURCE} and held "
              "fixed for the whole history.",
              "- The decision is made after each daily close and filled at that same close. Positions are marked at "
              "each close; the Sharpe ratio uses daily returns times the square root of 365, no interest on cash.",
              f"- The bot's costs: a fee of {PERP_FEE * 100:g}% on perpetuals and slippage of "
              f"{MODEL_SLIPPAGE['BTC'] * 100:g}% on BTC and ETH, on every amount traded; the funding Hyperliquid "
              "charged or paid on long positions. A tranche that stays invested trades nothing, so a purchase held on "
              "needs no trade; only the change in what is held is traded.",
              "- Share of days invested is the average share of the money in the market over the days, so 100% means "
              "always fully invested.",
              (f"- Hyperliquid's daily candles begin on 2020-08-19 but BTC and ETH first traded there on "
                 f"{a['first_traded']}: the earlier days have Hyperliquid's back-filled prices and no trades, so a "
                 "position then is a what-if, and no funding exists for it." if a.get("first_traded") else
                 "- The daily prices are Hyperliquid's own."),
              "- Each period starts in cash on its first day; holding buys the market on that day. Prices and funding "
              "are Hyperliquid's own, only closed days.",
              "- This is the past, not a forecast: it tested exactly this rule once, with no search over settings."]
    text = "\n".join(lines) + "\n"
    doc = {"first_line": FIRST_LINE, "generated": today.isoformat(), "money": money,
           "rule": {"lookback_days": tg.LOOKBACK, "hold_days": tg.HOLD_DAYS, "tercile": tg.TERCILE,
                    "minimum_values": tg.MIN_VALUES, "coins": list(tg.COINS), "supply": tg.SUPPLY,
                    "supply_read_on": tg.SUPPLY_READ_ON, "supply_source": tg.SUPPLY_SOURCE},
           "first_traded_day": a["first_traded"].isoformat() if a.get("first_traded") else None,
           "first_possible_day": a["first_possible"].isoformat(), "last_day": a["last"].isoformat(),
           "history_gate": {"passed": ok, "judged": ok is not None, "line": gate_line},
           "summary_lines": [_summary_line(p) if not p["empty"] else f"{p['label'].capitalize()}: no days to test."
                             for p in periods], "periods": {}}
    for p in periods:
        if p["empty"]:
            doc["periods"][p["key"]] = {"label": p["label"], "empty": True}
            continue
        entry = {"label": p["label"], "start": p["start"].isoformat(), "end": p["end"].isoformat(),
                 "days": p["days"], "funding_from": p["funding_from"].isoformat() if p["funding_from"] else None,
                 "funding_note": _funding_note(p), "funding_missing_days": p["funding_gaps"],
                 "funding_days_before_history": p["funding_before"]}
        for cname in ("bot", "paper_cost"):
            entry[cname] = {"rule": _stat_doc(p["res"][(cname, "rule")][1]),
                            "hold": _stat_doc(p["res"][(cname, "hold")][1])}
        wr, wh = p["res"][("bot", "rule")][0], p["res"][("bot", "hold")][0]
        entry["daily"] = [[d.isoformat(), e, h, x] for d, e, h, x in zip(wr.days, wr.equity, wh.equity, wr.exposure,
                                                                     strict=True)]
        doc["periods"][p["key"]] = entry
    return text, doc


def run(cfg, start=None, end=None, money=DEFAULT_MONEY, market=None, today=None, out_dir=None, sleep=time.sleep,
        name=None):
    """Test the trend gate and write its report. Returns (markdown path, json path, markdown text)."""
    if not (isinstance(money, (int, float)) and math.isfinite(money) and money > 0):
        raise BacktestError("The money must be a positive number of USDC.")
    today = today or datetime.now(timezone.utc).date()
    last_day = today - timedelta(days=1)
    if end and end > last_day:
        raise BacktestError(f"The last day to test can be {last_day} at the latest (the last closed day), not {end}.")
    if start and end and start > end:
        raise BacktestError(f"The start ({start}) is after the end ({end}).")
    if market is None:
        from .venue.hyperliquid import HyperliquidMarketData

        market = HyperliquidMarketData("mainnet", None, tg.COINS)
    folder = Path(out_dir or cfg.state_path / "backtests")
    cache = PriceCache(folder / "cache", market, last_day, sleep=sleep)
    try:
        days, closes, first_traded = load_closes(cache, market, last_day)
        index = tg.index_series(closes)
        firsts = [k for k, g in enumerate(tg.gate_series(index)) if g.values >= tg.MIN_VALUES]
        if not firsts:
            raise BacktestError(f"There are fewer than {tg.MIN_VALUES + tg.LOOKBACK} days of prices for BTC and ETH, "
                                "so the gate could never be on and there is nothing to test.")
        funding = {c: cache.funding(c, days[firsts[0]], min(end, last_day) if end else last_day) for c in tg.COINS}
    except BacktestError:
        raise
    except Exception as exc:  # noqa: BLE001 - whatever the exchange did, no report is written
        raise BacktestError(f"Hyperliquid did not give the past prices ({type(exc).__name__}); no report was written. "
                            "Try again in a few minutes.") from None
    a = analyse(days, closes, funding, float(money), start, end)
    a['first_traded'] = first_traded
    text, doc = build_report(a, float(money), today)
    shown = [p for p in a["periods"] if not p["empty"]]
    if not shown:
        raise BacktestError("There are no days to test in the period asked for; no report was written.")
    base = folder / (name or f"trend-gate-{shown[0]['start']}-to-{shown[-1]['end']}-{float(money):g}usdc")
    done = []
    for path, body in ((base.with_suffix(".json"), json.dumps(doc, indent=1)), (base.with_suffix(".md"), text)):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(body, encoding="utf-8")
        done.append((tmp, path))
    for tmp, path in done:
        os.replace(tmp, path)
    return base.with_suffix(".md"), base.with_suffix(".json"), text


__all__ = ["FIRST_LINE", "GentleMarket", "analyse", "build_report", "load_closes", "run"]
