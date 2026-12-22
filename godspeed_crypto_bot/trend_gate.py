"""The trend gate as arithmetic: pure functions, no venue, key or database access.

The rule, fixed before any result (release plan "The rule, fixed before any result"; source: Han, Kang and Ryu,
time-series momentum on the crypto market portfolio, long-only, look-back 28 days, holding 5 days):

- the market is BTC and ETH, value-weighted: a coin's weight is its circulating supply times its daily close, over the
  sum for both coins;
- after each daily close d, r28(d) = index(d) / index(d - 28) - 1, the index being the sum of supply times close;
- the rank of r28(d) is its position among every r28 from the first day of the history through d, never a later day;
- the gate is on when that rank is at least 2/3, and off while fewer than 365 values exist;
- five overlapping tranches of one fifth each, money in each tranche walked by ``walk`` below (the one model: its
  per-day tranche state is the only way to get the positions); every day the oldest tranche is re-decided (long the market at that
  day's weights when the gate is on, cash when it is off) and then held five days. Never short, never borrowed money.

Nothing here can be set to another look-back, holding period, tercile, minimum or pair of coins: they are constants.
"""

from __future__ import annotations

import math
from bisect import bisect_right, insort
from dataclasses import dataclass, field

from .ledger import MODEL_SLIPPAGE, PERP_FEE

COINS = ("BTC", "ETH")
LOOKBACK = 28
HOLD_DAYS = 5
TERCILE = 2 / 3
MIN_VALUES = 365
PAPER_COST = 15e-4  # the paper's 15 basis points per traded notional

# Circulating supply, read once on 2026-12-22 from
# https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&ids=bitcoin,ethereum (field circulating_supply).
# Hyperliquid gives no market value, so the weights use these two constants for every day of the history. Holding
# fixed quantities in proportion to them keeps exactly these weights, so a held tranche needs no rebalancing.
SUPPLY_READ_ON = "2026-12-22"
SUPPLY_SOURCE = "https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&ids=bitcoin,ethereum"
SUPPLY = {"BTC": 20124390.625, "ETH": 122326274.7600512}


class TrendGateError(ValueError):
    """The inputs cannot be used; the message is one plain sentence."""


def index_value(closes):
    """The market's value: sum over coins of supply times close. ``closes``: coin -> price."""
    return sum(SUPPLY[c] * closes[c] for c in COINS)


def weights(closes):
    """Value weights of the two coins at these closes (they sum to 1)."""
    total = index_value(closes)
    return {c: SUPPLY[c] * closes[c] / total for c in COINS}


def index_series(close):
    """The index for every day. ``close``: coin -> list of daily closes, aligned and without gaps."""
    n = len(close[COINS[0]])
    if any(len(close[c]) != n for c in COINS):
        raise TrendGateError("The two coins must have the same days.")
    out = []
    for k in range(n):
        px = {c: close[c][k] for c in COINS}
        if not all(math.isfinite(v) and v > 0 for v in px.values()):
            raise TrendGateError("Every daily close must be a positive number.")
        out.append(index_value(px))
    return out


def r28_series(index):
    """r28 after each day; None until 28 days exist before it."""
    return [None if k < LOOKBACK else index[k] / index[k - LOOKBACK] - 1 for k in range(len(index))]


@dataclass
class GateDay:
    r28: float | None
    rank: float | None  # share of the r28 values through this day that are at most this one
    values: int  # how many r28 values exist through this day
    on: bool


def gate_series(index):
    """r28, expanding rank and gate for each day. Each day's result reads only that day and the days before it."""
    seen, out = [], []
    for r in r28_series(index):
        if r is None:
            out.append(GateDay(None, None, 0, False))
            continue
        insort(seen, r)
        rank = bisect_right(seen, r) / len(seen)
        out.append(GateDay(r, rank, len(seen), len(seen) >= MIN_VALUES and rank >= TERCILE))
    return out


# ---- costs


@dataclass(frozen=True)
class CostModel:
    """What trading and holding cost: a rate per traded notional for each coin, and whether funding is charged."""

    name: str
    fee: float
    slippage: dict
    funding: bool

    def rate(self, coin):
        return self.fee + self.slippage[coin]


BOT_COSTS = CostModel("the bot's costs", PERP_FEE, {c: MODEL_SLIPPAGE[c] for c in COINS}, True)
PAPER_COSTS = CostModel("the paper's 15 bps", PAPER_COST, {c: 0.0 for c in COINS}, False)


# ---- the walk


@dataclass
class Walk:
    """A day-by-day result. ``days[0]`` is the start day (money in, nothing earned yet)."""

    days: list
    equity: list  # the money after each day's decision, the first being the start day's, after its trades
    exposure: list  # share of the money in the market after each day's decision (never clamped)
    money: float = 0.0  # the starting money, before the first day's trades; results are measured from it
    tranches: list = field(default_factory=list)  # per day: ((cash, {coin: quantity}), ...) of the five tranches
    closes: list = field(default_factory=list)  # per day: {coin: close}
    fees: float = 0.0
    slippage: float = 0.0
    funding: float = 0.0  # net: positive is received
    traded: float = 0.0
    funding_days: int = 0  # days of the walk on which a position had funding records

    def targets(self, k):
        """The positions held after day k's decision, at day k's close: coin -> (quantity, notional)."""
        qty = {c: sum(t[1][c] for t in self.tranches[k]) for c in COINS}
        return {c: (qty[c], qty[c] * self.closes[k][c]) for c in COINS}


def _funding_for(funding, coin, day):
    rec = funding.get(coin, {}).get(day)
    return rec if rec and rec[1] else None


def walk(days, close, gate_on, funding, start, money, costs, hold=False):
    """The rule (or, with ``hold``, holding the market) from day index ``start`` to the end of ``days``.

    ``days``: the dates; ``close``: coin -> closes; ``gate_on``: the gate for every day (the days before ``start``
    are only the history the rank used); ``funding``: coin -> {day: (rate sum, settlements)}. All trades are at the
    day's close, the same close that decided them; funding of a day is its rate sum times the position held through
    that day, at that day's close. Money is split in five equal tranches that start in cash; ``hold`` instead buys
    the whole market once on the first day.
    """
    n = len(days)
    if not 0 <= start < n or not (math.isfinite(money) and money > 0):
        raise TrendGateError("There is nothing to walk.")
    cash = [money / HOLD_DAYS] * HOLD_DAYS
    qty = [dict.fromkeys(COINS, 0.0) for _ in range(HOLD_DAYS)]
    out = Walk([days[start]], [money], [0.0], money)
    worst_rate = max(costs.rate(c) for c in COINS)

    def trade(j, target_qty, px):
        for c in COINS:
            notional = abs(target_qty[c] - qty[j][c]) * px[c]
            out.fees += notional * costs.fee
            out.slippage += notional * costs.slippage[c]
            out.traded += notional
            cash[j] -= notional * costs.rate(c)
            cash[j] += (qty[j][c] - target_qty[c]) * px[c]
            qty[j][c] = target_qty[c]

    def decide(j, px, on):
        if on and any(qty[j][c] > 0 for c in COINS):
            return  # a tranche that stays long trades nothing: fixed quantities keep the weights
        value = cash[j] + sum(qty[j][c] * px[c] for c in COINS)
        if on:
            w = weights(px)
            put = value / (1 + worst_rate)  # fees fit inside the tranche: never more than 1 times the money
            trade(j, {c: put * w[c] / px[c] for c in COINS}, px)
        else:
            trade(j, dict.fromkeys(COINS, 0.0), px)

    px0 = {c: close[c][start] for c in COINS}
    if hold:
        for j in range(HOLD_DAYS):
            decide(j, px0, True)
    else:
        decide(0, px0, bool(gate_on[start]))
    out.equity[0] = sum(cash[j] + sum(qty[j][c] * px0[c] for c in COINS) for j in range(HOLD_DAYS))
    out.exposure[0] = _exposed(qty, px0, out.equity[0])
    _snap(out, cash, qty, px0)
    for k in range(start + 1, n):
        px = {c: close[c][k] for c in COINS}
        if costs.funding:
            booked = False
            for c in COINS:
                rec = _funding_for(funding, c, days[k])
                if not rec:
                    continue
                for j in range(HOLD_DAYS):
                    pay = rec[0] * qty[j][c] * px[c]
                    if pay:
                        out.funding -= pay
                        cash[j] -= pay
                        booked = True
            out.funding_days += booked
            for j in range(HOLD_DAYS):  # funding comes out of the tranche's money: never more than 1 times it
                if cash[j] < 0:
                    held = sum(qty[j][c] * px[c] for c in COINS)
                    keep = max(0.0, 1 - (-cash[j] / (1 - worst_rate)) / held) if held > 0 else 0.0
                    trade(j, {c: qty[j][c] * keep for c in COINS}, px)
        if not hold:
            decide((k - start) % HOLD_DAYS, px, bool(gate_on[k]))
        total = sum(cash[j] + sum(qty[j][c] * px[c] for c in COINS) for j in range(HOLD_DAYS))
        out.days.append(days[k])
        out.equity.append(total)
        out.exposure.append(_exposed(qty, px, total))
        _snap(out, cash, qty, px)
    return out


def _snap(out, cash, qty, px):
    out.tranches.append(tuple((cash[j], dict(qty[j])) for j in range(HOLD_DAYS)))
    out.closes.append(dict(px))


def _exposed(qty, px, total):
    notional = sum(qty[j][c] * px[c] for j in range(HOLD_DAYS) for c in COINS)
    return notional / total if total > 0 else 0.0


# ---- the numbers of a period


@dataclass
class Stats:
    result: float
    per_year: float
    sharpe: float | None
    worst_fall: float
    invested: float  # average share of the money in the market, which is also the share of days a fully invested book would be
    days_invested: float  # share of days with any position at all
    fees: float
    slippage: float
    funding: float
    funding_days: int
    days: int
    start_equity: float = 0.0
    end_equity: float = 0.0
    extra: dict = field(default_factory=dict)


def stats(w: Walk) -> Stats:
    eq = w.equity
    steps = len(eq) - 1
    seq = ([w.money] if w.money else []) + eq  # results run from the starting money, before the first day's costs
    rets = [seq[k] / seq[k - 1] - 1 for k in range(1, len(seq))]
    sharpe = None
    if len(rets) > 1:
        mean = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
        sharpe = mean / sd * math.sqrt(365) if sd > 0 else None
    peak, worst = seq[0], 0.0
    for e in seq:
        peak = max(peak, e)
        worst = min(worst, e / peak - 1)
    result = eq[-1] / seq[0] - 1
    per_year = (eq[-1] / seq[0]) ** (365 / steps) - 1 if steps > 0 and eq[-1] > 0 else float("nan")
    ex = w.exposure or [0.0]
    return Stats(result, per_year, sharpe, worst, sum(ex) / len(ex), sum(1 for e in ex if e > 1e-9) / len(ex),
                 w.fees, w.slippage, w.funding, w.funding_days, steps, seq[0], eq[-1])
