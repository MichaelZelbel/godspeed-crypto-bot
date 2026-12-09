"""`godspeed-crypto-bot backtest ict`: the ICT setup (ict.py) and its two comparison variants tested against the past.

Public market data only: 5-minute candles (or 15-minute ones with ``--candles 15m``, the earlier rule kept for comparison) and funding history from Hyperliquid's main exchange, through
``MarketData.intraday_candles`` and ``MarketData.funding_history``. It never signs, needs no key and runs in any mode.

The candles come from the candle archive in the state folder (candles.py, the same files the ICT book fills) plus what
the exchange still has: only the part the archive does not hold is fetched, and what is fetched is added to the archive,
so the history grows with every run. Hyperliquid keeps only its latest 5,000 candles of each interval (about 17 days of
5-minute candles, 52 days of 15-minute ones), so the test starts where the data starts; the report says so.

For each variant (``ict``, ``ict-no-fvg``, ``ict-no-sweep``), over BTC and ETH, ``ict.find_setups`` finds the setups
and ``ict.walk_trade`` follows each over the candles. The trades are then taken in time order the way the ICT book
takes them: each is sized with ``ict.size_for_risk`` on the book's money at that moment (the starting money plus the
net result of the trades already closed), and ``ict.DayLimits`` can refuse it. Costs: the fill is the setup's price
moved against the trader by the ledger's slippage tier for the coin, plus the ledger's taker fee, on entry and on exit;
funding is the exchange's hourly rate on the position's value for every settlement while the trade was open (a trade
is taken to be open from the middle of the candle that filled it to the middle of the candle that closed it; one that
ends at 16:00 New York ends exactly then). A trade still open when the data ends is not counted.

The last 14 New York days of the period are reported apart: the part never looked at while the rules were written.
Money carries over from the main period into it, so it is the same run, split by day. A report is written only when
the whole test ran; a failure midway leaves none. There is no search over settings: the rules are the ones in ict.py.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import ict
from .backtest import BacktestError, _patient
from .candles import CandleArchive
from .ledger import DEFAULT_SLIPPAGE, MODEL_SLIPPAGE, PERP_FEE
from .names import DISPLAY_NAME

FIRST_LINE = "A test against the past, not a forecast."
COINS = ("BTC", "ETH")
HOLD_OUT_DAYS = 14
# The day the rules in ict.py were last changed after looking at results. Only days after it can honestly be called
# "never looked at while the rules were written"; the last 14 days of any earlier period were seen during development.
RULES_FIXED_ON = date(2026, 12, 9)
MIN_TRADES = 30
DEFAULT_MONEY = 1000.0
DAY_MS = 86_400_000
LOOKBACK_DAYS = 3  # candles kept before the first day: the previous day's levels and the swing look-back
DEFAULT_CANDLES = ict.BOOK_CANDLES
KEEPS_DAYS = {"5m": 17, "15m": 52}  # about how many days of candles Hyperliquid keeps (its latest 5,000)

VARIANT_WORDS = {
    "ict": "the full setup: the sweep, the structure shift and the fair value gap",
    "ict-no-fvg": "without the fair value gap: entry at the close of the shift candle",
    "ict-no-sweep": "without the sweep: a structure shift with a fair value gap inside a session",
}


def _ny_midnight(day: date) -> int:
    return ict._ny_ms(day, 0)


def _ms_to_day(ms: int) -> date:
    return ict.ny_date(ms)


def _iso(ms) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="minutes")


def _usdc(x) -> str:
    return f"{x:,.2f} USDC"


def _pct(x) -> str:
    return f"{x * 100:.1f}%"


def candle_word(candles: str) -> str:
    """"5m" -> "5-minute"."""
    return candles.replace("m", "-minute")


def _trades_word(n) -> str:
    return f"{n} trade" if n == 1 else f"{n} trades"


# ---- the candles: the archive, extended with what the exchange has


def load_candles(market, archive: CandleArchive, inst_by_coin, lo_ms: int, now_ms: int, sleep=time.sleep,
                 candles: str = DEFAULT_CANDLES):
    """{coin: [Bar]} for lo_ms..now_ms from the archive, fetching only what it does not hold (before its first
    candle, after its last, and the holes between) and adding that to it. Only closed candles are kept. Returns (bars, fetched counts)."""
    out, fetched = {}, {}
    step = ict.CANDLE_MS[candles]
    for coin in COINS:
        inst = inst_by_coin[coin]
        newest_closed = now_ms - step
        before = archive.read(coin, interval=candles)
        added = 0
        if before:
            if lo_ms < before[0].t:
                rows = _patient(market.intraday_candles, inst, candles, lo_ms, before[0].t - 1, sleep=sleep)
                added += archive.append(coin, [r for r in rows if r.t + step <= now_ms], candles)
            first = before[-1].t + step
        else:
            first = lo_ms
        if first <= newest_closed:
            rows = _patient(market.intraday_candles, inst, candles, first, newest_closed, sleep=sleep)
            added += archive.append(coin, [r for r in rows if r.t + step <= now_ms], candles)
        # holes inside the stored history: ask for them (the exchange still holds those inside its window)
        stored = archive.read(coin, lo_ms, now_ms, candles)
        for a, b in zip(stored, stored[1:], strict=False):
            if b.t - a.t > step:
                rows = _patient(market.intraday_candles, inst, candles, a.t + step, b.t - step,
                                sleep=sleep)
                added += archive.append(coin, [r for r in rows if r.t + step <= now_ms], candles)
        fetched[coin] = added
        out[coin] = archive.read(coin, lo_ms, now_ms, candles)
    return out, fetched


# ---- one variant over the whole period


def _funding_paid(trade, side, size, rates, bars_by_t, step):
    """Funding paid by a trade (negative: received): size times the mark times the rate, for every settlement in the
    time the trade was open."""
    sgn = 1.0 if side == "long" else -1.0
    half = step // 2
    entry_start = trade["entry_ts"] + half
    end = trade["exit_ts"] if trade["status"] == "session_end" else trade["exit_ts"] + half
    paid = 0.0
    for t, rate in rates:
        if entry_start < t <= end:
            bar = bars_by_t.get(t - t % step)
            mark = bar.open if bar is not None else trade["entry_px"]
            paid += sgn * size * mark * rate
    return paid


def _slip(coin):
    return MODEL_SLIPPAGE.get(coin, DEFAULT_SLIPPAGE)


def _continuous(times, first_t, last_t, step):
    """True when every candle (``step`` milliseconds long) from ``first_t`` to ``last_t`` is there."""
    return all(t in times for t in range(first_t, last_t + 1, step))


def simulate_variant(variant, bars, rates, instruments, money, first_ms, end_ms, skip_days=(),
                     candles: str = DEFAULT_CANDLES):
    """Every setup of the variant in [first_ms, end_ms), taken in time order. Returns (setups, trades, refusals,
    data_missing): each trade is a dict (see the JSON report); a setup that never filled, was refused or is still open
    is not a trade. ``refusals`` counts the daily limits' refusals by reason. A trade whose candles from the shift's
    close to its exit have a hole in them is left out and counted in ``data_missing``; so are setups on ``skip_days``
    (days with too few candles) left out."""
    step = ict.CANDLE_MS[candles]
    found = []
    for coin in COINS:
        for s in ict.find_setups(coin, bars[coin], end_ms, variant, interval_ms=step):
            if first_ms <= s.shift_ts + step <= end_ms and ict.ny_date(s.shift_ts) not in skip_days:
                found.append(s)
    found.sort(key=lambda s: (s.shift_ts, s.coin, s.side))
    entered, data_missing = [], 0
    have = {c: {b.t for b in bars[c]} for c in COINS}
    for s in found:
        out = ict.walk_trade(s, bars[s.coin])
        if out.entry_ts is not None and out.exit_ts is not None and out.status in ("won", "lost", "session_end"):
            if not _continuous(have[s.coin], s.shift_ts + step, out.exit_ts, step):
                data_missing += 1
                continue
            entered.append((s, out))
    entered.sort(key=lambda so: (so[1].entry_ts, so[0].coin, so[0].side))
    bars_by_t = {c: {b.t: b for b in bars[c]} for c in COINS}
    taken, refusals = [], Counter()
    for s, out in entered:
        day = ict.ny_date(out.entry_ts)
        todays = [ict.DayTrade(t["coin"], t["exit_ts"] >= out.entry_ts, 0.0 if t["exit_ts"] >= out.entry_ts else t["pnl"])
                  for t in taken if ict.ny_date(t["entry_ts"]) == day]
        book_money = money + sum(t["pnl"] for t in taken if t["exit_ts"] < out.entry_ts)
        why = ict.DayLimits().refusal(s.coin, todays, book_money)
        if why is not None:
            refusals[why] += 1
            continue
        inst = instruments[s.coin]
        size = inst.round_size(ict.size_for_risk(book_money, out.entry_price, s.stop))
        if size <= 0:
            refusals["the trade would be too small to place"] += 1
            continue
        buy = s.side == "long"
        slip = _slip(s.coin)
        entry_px = out.entry_price * (1 + slip if buy else 1 - slip)
        exit_px = out.exit_price * (1 - slip if buy else 1 + slip)
        sgn = 1.0 if buy else -1.0
        fees = size * entry_px * PERP_FEE + size * exit_px * PERP_FEE
        trade = {"coin": s.coin, "side": s.side, "status": out.status, "shift_ts": s.shift_ts,
                 "entry_ts": out.entry_ts, "exit_ts": out.exit_ts, "entry_px": entry_px, "exit_px": exit_px,
                 "size": size, "risk_usdc": size * abs(out.entry_price - s.stop), "r_before_costs": out.r,
                 "fees": fees, "slippage": size * (abs(entry_px - out.entry_price) + abs(exit_px - out.exit_price))}
        trade["funding"] = _funding_paid(trade, s.side, size, rates[s.coin], bars_by_t[s.coin], step)
        gross = sgn * (exit_px - entry_px) * size
        trade["pnl"] = gross - fees - trade["funding"]
        trade["r_after_costs"] = trade["pnl"] / trade["risk_usdc"] if trade["risk_usdc"] else 0.0
        trade["day"] = day.isoformat()
        taken.append(trade)
    taken.sort(key=lambda t: (t["exit_ts"], t["entry_ts"]))
    return found, taken, refusals, data_missing


def summarize(setups_count, trades, money_at_start):
    """The numbers of one variant over one stretch of days (trades are those that entered in it)."""
    wins = sum(1 for t in trades if t["status"] == "won")
    losses = sum(1 for t in trades if t["status"] == "lost")
    session = sum(1 for t in trades if t["status"] == "session_end")
    n = len(trades)
    streak = worst = 0
    peak = equity = money_at_start
    fall = fall_share = 0.0
    for t in trades:
        streak = streak + 1 if t["pnl"] < 0 else 0
        worst = max(worst, streak)
        equity += t["pnl"]
        peak = max(peak, equity)
        if peak - equity > fall:
            fall, fall_share = peak - equity, (peak - equity) / peak if peak else 0.0

    def avg(key):
        return sum(t[key] for t in trades) / n if n else None

    return {
        "setups": setups_count, "trades": n, "wins": wins, "losses": losses, "session_end_exits": session,
        "win_rate": wins / n if n else None, "average_r_before_costs": avg("r_before_costs"),
        "average_r_after_costs": avg("r_after_costs"), "net_usdc": sum(t["pnl"] for t in trades),
        "worst_losing_streak": worst, "deepest_fall_usdc": fall, "deepest_fall_share": fall_share,
        "fees_usdc": sum(t["fees"] for t in trades), "slippage_usdc": sum(t["slippage"] for t in trades),
        "funding_usdc": sum(t["funding"] for t in trades),
        "too_few_trades": n < MIN_TRADES,
    }


# ---- the report


def _numbers(name, s):
    def r(x):
        return "none" if x is None else f"{x:+.2f} R"

    lines = [
        f"- Setups found: {s['setups']}. Trades taken: {s['trades']} "
        f"({s['wins']} reached the target, {s['losses']} hit the stop, {s['session_end_exits']} closed at the end of the "
        "session).",
        f"- Win rate: {'none' if s['win_rate'] is None else _pct(s['win_rate'])} (trades that reached the target).",
        f"- Average result per trade: {r(s['average_r_before_costs'])} before costs, "
        f"{r(s['average_r_after_costs'])} after costs (1 R is what the trade risked).",
        f"- Net result after costs: {_usdc(s['net_usdc'])}.",
        f"- Worst losing streak: {_trades_word(s['worst_losing_streak'])} in a row. Deepest fall from a high point: "
        f"{_usdc(s['deepest_fall_usdc'])} ({_pct(s['deepest_fall_share'])}).",
        f"- Costs inside that result: fees {_usdc(s['fees_usdc'])}, slippage {_usdc(s['slippage_usdc'])}, funding "
        f"{'paid' if s['funding_usdc'] >= 0 else 'received'} {_usdc(abs(s['funding_usdc']))}.",
    ]
    if s["too_few_trades"]:
        lines.append(f"- Only {_trades_word(s['trades'])}, fewer than {MIN_TRADES}: too few trades to tell anything yet.")
    return lines


def hold_label(p):
    """The heading of the last 14 days: "never looked at" only when every one of them came after the rules were fixed."""
    if p["hold_out_never_looked_at"]:
        return f"The last {HOLD_OUT_DAYS} days, never looked at while the rules were written"
    return f"The last {HOLD_OUT_DAYS} days, kept apart from the main numbers"


def hold_sentence(p):
    why = ("the part never looked at while the rules were written" if p["hold_out_never_looked_at"] else
           f"not called unseen, because the rules were fixed on {RULES_FIXED_ON} and days up to then were already "
           "seen while they were written")
    if p["main_days"] <= 0:
        return (f"The period is not longer than {HOLD_OUT_DAYS} days, so all of it is {why}, and there is no main "
                "period.")
    return (f"The last {HOLD_OUT_DAYS} days ({p['hold_out_start']} to {p['end']}) are reported apart, {why}; they are "
            f"not in the main period's numbers. The main period is {p['start']} to {p['main_end']}.")


def build_report(doc):
    p = doc["period"]
    word = candle_word(doc["candles"])
    lines = [FIRST_LINE, "",
             "It shows what the ICT setup would have done on Hyperliquid's past prices, and what comes next can be very "
             "different.", "",
             f"# {DISPLAY_NAME} backtest: the ICT setup and two variants, BTC and ETH", "",
             f"Candles: {word} candles. "
             + ("This is the rule the ICT book trades." if doc["candles"] == DEFAULT_CANDLES else
                f"This is the earlier {word} rule, run only to compare it with the {candle_word(DEFAULT_CANDLES)} one "
                "over the same days; the book does not trade it."), "",
             f"Period: {p['start']} to {p['end']} (New York days), {p['days']} days. {p['why']}", ""]
    if p["short_history"]:
        lines += [f"The main period is short ({p['main_days']} {'day' if p['main_days'] == 1 else 'days'}) because "
                  f"Hyperliquid gives only about {KEEPS_DAYS[doc['candles']]} days of {word} candles; the candle archive "
                  "grows with every run of the ICT book, so later tests reach further back.", ""]
    lines += [hold_sentence(p), ""]
    for name, v in doc["variants"].items():
        lines += [f"## {name}: {VARIANT_WORDS[name]}", "", "Main period", ""]
        lines += _numbers(name, v["main"])
        lines += ["", hold_label(p), ""]
        lines += _numbers(name, v["hold_out"])
        lines.append("")
    a = doc["assumptions"]
    lines += [
        "## How it was tested", "",
        f"- Starting money {_usdc(doc['money'])}; each trade risks 1% of the book's money at that moment, never more "
        "than 3 times the money in position value; at most 1 open trade per coin, 2 trades per coin per day, and no new "
        "trade after the day's loss reaches 2% of the money.",
        f"- Every fill is the setup's own price moved against the trader by {a['slippage']['BTC'] * 100:g}% on BTC and ETH "
        f"(the bot's own slippage tier), plus the taker fee of {a['taker_fee'] * 100:g}%, on entry and on exit.",
        "- Funding is Hyperliquid's own hourly rate on the position's value, for every hour the trade was open.",
        "- Inside one candle the order of events is unknown, so a candle that reaches both the stop and the "
        "target counts as the stop.",
        f"- Prices are Hyperliquid's main exchange's {word} candles, read from the bot's candle archive and extended "
        "with what the exchange still has.",
        "- It tested exactly the rules in ict.py; it did not try other settings to find better-looking ones.",
        "- A trade still open when the data ended is left out.",
    ]
    missing = {n: v["data_missing"] for n, v in doc["variants"].items() if v["data_missing"]}
    if missing:
        lines.append("- Trades left out because candles were missing between their entry and their exit: "
                     + ", ".join(f"{n} {k}" for n, k in missing.items()) + ".")
    if doc["no_funding_data"]:
        lines.append("- No funding records came back for " + ", ".join(doc["no_funding_data"]) + "; counted as no funding.")
    return "\n".join(lines) + "\n"


def _why(first_data_ms, first_day, requested_start, not_tested=(), candles=DEFAULT_CANDLES):
    data_day = _ms_to_day(first_data_ms)
    base = (f"Hyperliquid keeps only the latest 5,000 candles of {candle_word(candles).replace('-', ' ')}s, about "
            f"{KEEPS_DAYS[candles]} days, and the candle archive "
            f"on this machine holds them since {data_day}; the setup also needs a whole day before the one it trades "
            "(the previous day's high and low).")
    if requested_start and requested_start > first_day:
        text = f"It starts on {requested_start}, as asked. " + base
    else:
        text = f"It starts on {first_day}, the first day with a complete day of data before it. " + base
    step = ict.CANDLE_MS[candles]
    if not_tested:
        text += (f" Not tested: {len(not_tested)} {'day' if len(not_tested) == 1 else 'days'} with fewer than "
                 f"{ict.min_day_candles(step)} of {ict.candles_per_day(step)} candles in BTC or ETH ("
                 + ", ".join(d.isoformat() for d in not_tested) + "); no setup was looked for on them.")
    return text


def run(cfg, start=None, end=None, money=DEFAULT_MONEY, market=None, now_ms=None, out_dir=None, name=None,
        sleep=time.sleep, archive=None, candles=DEFAULT_CANDLES):
    """Test the ICT setup and write its report. Returns (markdown path, json path, markdown text). ``start`` and ``end``
    are New York days; the default end is the last complete New York day."""
    if candles not in ict.CANDLE_MS:
        raise BacktestError(f"The candles can be {' or '.join(ict.CANDLE_MS)}, not {candles!r}.")
    step = ict.CANDLE_MS[candles]
    if not (isinstance(money, (int, float)) and math.isfinite(money) and money > 0):
        raise BacktestError("The money must be a positive number of USDC.")
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    last_day = ict.ny_date(now_ms) - timedelta(days=1)
    if end and end > last_day:
        raise BacktestError(f"The last day to test can be {last_day} at the latest (the last complete day), not {end}.")
    if start and end and start > end:
        raise BacktestError(f"The start ({start}) is after the end ({end}).")
    end_day = end or last_day
    if market is None:
        from .ict_book import mainnet_market

        market = mainnet_market()
    archive = archive or CandleArchive(cfg.state_dir)
    folder = Path(out_dir or cfg.state_path / "backtests")
    lo_ms = _ny_midnight(start - timedelta(days=LOOKBACK_DAYS)) if start else 0
    try:
        insts = market.instruments()
        inst_by_coin = {c: insts[(c, "perp")] for c in COINS}
        bars, fetched = load_candles(market, archive, inst_by_coin, lo_ms, now_ms, sleep=sleep, candles=candles)
        if not all(bars[c] for c in COINS):
            raise BacktestError(f"Hyperliquid gave no {candle_word(candles)} candles for BTC or ETH; no report was written.")
        # where the saved history really begins (the archive's first candle, not the one the period needs)
        first_data_ms = max(archive.read(c, interval=candles)[0].t for c in COINS)
        # the first day with a complete day before it, in both coins
        first_day = _ms_to_day(max(bars[c][0].t for c in COINS))
        while any(ict.previous_day_levels(bars[c], first_day, step) is None for c in COINS):
            first_day += timedelta(days=1)
            if first_day > end_day:
                raise BacktestError("There is not a whole day of candles before the period; no report was written.")
        period_start = max(first_day, start) if start else first_day
        if period_start > end_day:
            raise BacktestError(f"There are no days to test between {period_start} and {end_day}; no report was written.")
        rates = {}
        no_funding = []
        funding_from = _ny_midnight(period_start) - DAY_MS
        for c in COINS:
            rates[c] = _patient(market.funding_history, c, funding_from, _ny_midnight(end_day + timedelta(days=1)) + DAY_MS,
                                sleep=sleep) or []
            if not rates[c]:
                no_funding.append(c)
    except BacktestError:
        raise
    except Exception as exc:  # noqa: BLE001 - whatever the exchange did, no report is written
        raise BacktestError(f"Hyperliquid did not give the past prices ({type(exc).__name__}); no report was written. "
                            "Try again in a few minutes.") from None

    days = (end_day - period_start).days + 1
    counts = {c: {} for c in COINS}
    for c in COINS:
        for b in bars[c]:
            d = ict.ny_date(b.t)
            counts[c][d] = counts[c].get(d, 0) + 1
    all_days = [period_start + timedelta(days=i) for i in range(days)]
    not_tested = [d for d in all_days if any(counts[c].get(d, 0) < ict.min_day_candles(step) for c in COINS)]
    hold_start = max(period_start, end_day - timedelta(days=HOLD_OUT_DAYS - 1))
    main_end = hold_start - timedelta(days=1)
    first_ms, end_ms = _ny_midnight(period_start), _ny_midnight(end_day + timedelta(days=1))
    hold_ms = _ny_midnight(hold_start)
    variants = {}
    for variant in ict.VARIANTS:
        setups, trades, refusals, missing = simulate_variant(variant, bars, rates, inst_by_coin, float(money), first_ms,
                                                             end_ms, set(not_tested), candles)
        main_t = [t for t in trades if t["entry_ts"] < hold_ms]
        hold_t = [t for t in trades if t["entry_ts"] >= hold_ms]
        main_pnl = sum(t["pnl"] for t in main_t)
        variants[variant] = {
            "main": summarize(sum(1 for s in setups if s.shift_ts + step < hold_ms), main_t, float(money)),
            "hold_out": summarize(sum(1 for s in setups if s.shift_ts + step >= hold_ms), hold_t,
                                  float(money) + main_pnl),
            "refused_by_limits": sum(refusals.values()), "refusals": dict(refusals), "data_missing": missing,
            "trades": trades,
        }
    doc = {
        "first_line": FIRST_LINE, "candles": candles, "coins": list(COINS), "money": float(money),
        "period": {"start": period_start.isoformat(), "end": end_day.isoformat(), "days": days,
                   "main_end": main_end.isoformat(), "main_days": (main_end - period_start).days + 1,
                   "hold_out_start": hold_start.isoformat(), "hold_out_days": (end_day - hold_start).days + 1,
                   "hold_out_never_looked_at": hold_start > RULES_FIXED_ON, "rules_fixed_on": RULES_FIXED_ON.isoformat(),
                   "days_not_tested": [d.isoformat() for d in not_tested],
                   "why": _why(first_data_ms, first_day, start, not_tested, candles),
                   "short_history": (not (start and start > first_day) and end_day == last_day
                                     and (main_end - period_start).days + 1 < HOLD_OUT_DAYS)},
        "variants": variants,
        "assumptions": {"taker_fee": PERP_FEE, "slippage": {**MODEL_SLIPPAGE, "other": DEFAULT_SLIPPAGE},
                        "risk_share": 0.01, "max_gross": 3.0,
                        "limits": {"max_open_per_coin": 1, "max_trades_per_coin_per_day": 2, "max_day_loss": 0.02}},
        "no_funding_data": no_funding, "candles_fetched": fetched,
        "made": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    text = build_report(doc)
    base = folder / (name or f"ict-{candles}-{period_start}-to-{end_day}")
    done = []
    folder.mkdir(parents=True, exist_ok=True)
    for path, body in ((base.with_suffix(".json"), json.dumps(doc, indent=1)), (base.with_suffix(".md"), text)):
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(body, encoding="utf-8")
        done.append((tmp, path))
    for tmp, path in done:  # both written before either is put in place
        os.replace(tmp, path)
    return base.with_suffix(".md"), base.with_suffix(".json"), text


__all__ = ["FIRST_LINE", "load_candles", "run", "simulate_variant", "summarize", "build_report"]
