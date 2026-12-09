"""The ICT setup as pure arithmetic: 5-minute candles in, setups and their outcomes out.

Nothing in this module knows about an exchange, a key, the network, the disk or a clock (the current time is an
argument). It imports nothing from ``venue/``. Candles are any objects with ``t`` (open time, milliseconds since
the epoch, UTC), ``open``, ``high``, ``low`` and ``close``; ``Bar`` is the plain one. A candle is closed when
``t + its length <= now_ts``; only closed candles are ever used. The candle length is ONE argument (``interval_ms``):
5 minutes is the rule the book trades, and 15 minutes is kept only so the past test can compare. Every rule below is
counted in candles, so only the minutes behind a count change with the length; the sessions, the entry window and the
session end are clock times and do not. Every time is read in New York time
(``zoneinfo`` America/New_York), never in the machine's time zone, so daylight saving is followed and the result
does not depend on where the code runs.

The rules, in plain words, for a long setup (a short setup is the exact mirror image)
-------------------------------------------------------------------------------------

* Days: New York calendar days. Setups only on Monday to Friday, by the New York date of the shift candle.
* Previous day's levels: the highest high and lowest low of the candles of the previous New York calendar day.
  If that day has fewer than 15/16 of its candles (270 of 288 on 5 minutes, 90 of 96 on 15), there are no setups
  that day.
* Sessions, decided by the structure-shift candle's CLOSE time: London [02:00, 05:00), New York [07:00, 10:00).
* Sweep: a closed candle whose low is below the previous day's low (short: whose high is above the previous
  day's high). The sweep candle is on the same New York day as the shift candle (at or after 00:00 New York)
  and before it.
* Swing high: a candle whose high is strictly above the highs of the two candles before and the two after it.
  It exists for decisions only once the second later candle has closed: a swing high at candle j is usable for a
  sweep at candle s only if j + 2 <= s. Look back at most 32 candles before s. (Short: a swing low, low strictly
  below the lows of two candles before and after.)
* Structure shift: within the 8 candles after the sweep candle, the first candle whose close is above the most
  recent confirmed swing high (short: close below the most recent confirmed swing low). No swing high or no such
  candle: no setup.
* Fair value gap: any three consecutive candles (i, i+1, i+2) with s <= i and i+2 <= the shift candle where candle
  i's high is below candle i+2's low; the latest such triple is used (short: candle i's low above candle i+2's
  high). None: no setup.
* Entry: the middle of that gap. Entry window: from the close of the shift candle until 60 minutes after it.
* Stop: the lowest low from the sweep candle to the shift candle, minus 0.05% of it (short: the highest high plus
  0.05%). A stop distance below 0.25% or above 3% of the entry: no setup, and the reason is recorded.
* Target: entry plus two times the distance to the stop (short: entry minus).
* Session end: 16:00 New York time on the setup's day.
* One setup per sweep: after a setup for a coin and side, the next one for that coin and side needs a sweep
  candle after the previous setup's shift candle.

Variants, the same code path, chosen by an argument:

* ``"ict"``: the rules above.
* ``"ict-no-fvg"``: entry at the shift candle's close; the same stop and target rules.
* ``"ict-no-sweep"``: a close above the most recent confirmed swing high (confirmed before the shift candle) with
  a fair value gap among the 8 candles before the shift candle and the shift candle, inside a session, with no
  sweep needed; the stop is the lowest low of the 8 candles before the shift candle, minus 0.05%.

Timestamps in ``Setup`` (``sweep_ts``, ``shift_ts``) are candle OPEN times; the shift candle closes one candle
length (``Setup.interval_ms``) later. ``find_setups`` decides candle by candle in time order, so the same candles cut at an earlier ``now_ts``
never show a setup that needs later candles, and every setup it shows stays in the result when more candles
arrive.

``walk_trade`` follows one setup over later candles of any interval. Inside one candle the order of events is
unknown, so it assumes the worst: a candle that reaches both stop and target counts as the stop, a candle that
fills the entry and also reaches the stop is a loss, and the target is only credited on a candle after the one
that filled the entry.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

CANDLE_MS = {"5m": 5 * 60 * 1000, "15m": 15 * 60 * 1000}
BOOK_CANDLES = "5m"  # what the book trades; "15m" is only for the past test's comparison
BOOK_INTERVAL_MS = CANDLE_MS[BOOK_CANDLES]
DAY_MS = 24 * 3_600_000
SWING_LOOKBACK = 32
SHIFT_WINDOW = 8
ENTRY_WINDOW_MS = 60 * 60 * 1000
STOP_BUFFER = 0.0005
MIN_STOP_DISTANCE = 0.0025
MAX_STOP_DISTANCE = 0.03
TARGET_R = 2.0
VARIANTS = ("ict", "ict-no-fvg", "ict-no-sweep")
SESSIONS = ((2 * 60, 5 * 60), (7 * 60, 10 * 60))  # minutes since New York midnight, start inclusive

STATUSES = (
    "waiting", "open", "cancelled_stop_first", "cancelled_target_first", "expired", "won", "lost", "session_end",
)


@dataclass(frozen=True)
class Bar:
    t: int  # open time, milliseconds since the epoch (UTC)
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class Setup:
    coin: str
    side: str  # "long" or "short"
    variant: str
    sweep_ts: int | None  # open time of the sweep candle (None for "ict-no-sweep")
    shift_ts: int  # open time of the structure-shift candle
    level: float | None  # the previous day's level swept (None for "ict-no-sweep")
    entry: float
    stop: float
    target: float
    entry_until_ts: int  # a candle opening at or after this can no longer fill the entry
    session_end_ts: int  # 16:00 New York on the setup's day
    fvg: tuple[float, float] | None  # (low, high) of the gap, None for "ict-no-fvg"
    interval_ms: int = BOOK_INTERVAL_MS  # the candle length it was found on (the shift candle closes this later)


@dataclass(frozen=True)
class Rejection:
    """A place where the rules looked for a setup and found none, with the reason."""

    coin: str
    side: str
    variant: str
    sweep_ts: int | None
    shift_ts: int | None
    reason: str  # no_swing_high, no_shift, weekend, outside_session, no_fvg, stop_too_tight, stop_too_wide


@dataclass(frozen=True)
class TradeOutcome:
    status: str  # one of STATUSES
    entry_ts: int | None = None
    entry_price: float | None = None
    exit_ts: int | None = None
    exit_price: float | None = None
    r: float | None = None  # result in R, before costs


# ---------------------------------------------------------------------------------------------
# Time


def _ny(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=NY)


def ny_date(ms: int) -> date:
    return _ny(ms).date()


def _ny_ms(day: date, hour: int) -> int:
    return int(datetime.combine(day, time(hour), tzinfo=NY).timestamp() * 1000)


def session_end_ts(day: date) -> int:
    """16:00 New York time on the given New York day, in milliseconds."""
    return _ny_ms(day, 16)


def in_session(close_ms: int) -> bool:
    local = _ny(close_ms)
    minutes = local.hour * 60 + local.minute
    return any(start <= minutes < end for start, end in SESSIONS)


# ---------------------------------------------------------------------------------------------
# Previous day's levels


def _day_summary(bars: Iterable) -> dict:
    out: dict = {}
    seen: set = set()
    for b in bars:
        if b.t in seen:
            continue
        seen.add(b.t)
        d = ny_date(b.t)
        cur = out.get(d)
        if cur is None:
            out[d] = [1, b.high, b.low]
        else:
            cur[0] += 1
            cur[1] = max(cur[1], b.high)
            cur[2] = min(cur[2], b.low)
    return out


def candles_per_day(interval_ms: int) -> int:
    return DAY_MS // interval_ms


def min_day_candles(interval_ms: int) -> int:
    """A day needs 15/16 of its candles (90 of 96 on 15 minutes, 270 of 288 on 5)."""
    return candles_per_day(interval_ms) * 15 // 16


def _levels(summary: dict, ny_day: date, interval_ms: int):
    cur = summary.get(ny_day - timedelta(days=1))
    if cur is None or cur[0] < min_day_candles(interval_ms):
        return None
    return cur[1], cur[2]


def previous_day_levels(candles, ny_day: date, interval_ms: int = BOOK_INTERVAL_MS):
    """(high, low) of the New York calendar day before ``ny_day``, from its candles, or None when that day has
    fewer than 15/16 of its candles (270 of 288 on 5 minutes)."""
    return _levels(_day_summary(candles), ny_day, interval_ms)


# ---------------------------------------------------------------------------------------------
# Finding setups


def _prepare(candles, now_ts: int, interval_ms: int) -> list:
    by_t = {}
    for b in candles:
        if b.t + interval_ms <= now_ts:
            by_t[b.t] = b
    return [by_t[t] for t in sorted(by_t)]


def _swing_level(v: list, upto: int, interval_ms: int):
    """The most recent confirmed swing high (in the working direction) whose second later candle is at or before
    index ``upto``, looking back at most 32 candles. v rows are (t, open, high, low, close)."""
    lowest = max(2, upto - SWING_LOOKBACK)
    for j in range(upto - 2, lowest - 1, -1):
        if v[upto][0] - v[j][0] > SWING_LOOKBACK * interval_ms:
            break
        if v[j + 2][0] - v[j - 2][0] != 4 * interval_ms:
            continue
        h = v[j][2]
        if h > v[j - 2][2] and h > v[j - 1][2] and h > v[j + 1][2] and h > v[j + 2][2]:
            return h
    return None


def _scan(coin, bars, side, variant, interval_ms):
    """One side of one variant. Works in a mirrored price space for shorts (every price negated), so the one
    set of comparisons below is the long rule and the mirror image for free; prices handed out are real."""
    sign = 1.0 if side == "long" else -1.0
    # v rows: (t, open, high, low, close) in working space; a short negates and swaps high and low
    if side == "long":
        v = [(b.t, b.open, b.high, b.low, b.close) for b in bars]
    else:
        v = [(b.t, -b.open, -b.low, -b.high, -b.close) for b in bars]
    n = len(v)
    days = [ny_date(row[0]) for row in v]
    summary = _day_summary(bars)
    setups: list[Setup] = []
    rejections: list[Rejection] = []

    def reject(s, k, reason):
        rejections.append(Rejection(coin, side, variant, v[s][0] if s is not None else None,
                                    v[k][0] if k is not None else None, reason))

    def evaluate(s, k):
        """Build the setup for sweep index s (None without a sweep) and shift index k, or record why not."""
        first = s if s is not None else k - SHIFT_WINDOW
        day = days[k]
        if day.weekday() >= 5:
            return reject(s, k, "weekend")
        if not in_session(v[k][0] + interval_ms):
            return reject(s, k, "outside_session")
        fvg = None
        if variant == "ict-no-fvg":
            entry_w = v[k][4]
        else:
            entry_w = None
            for i in range(k - 2, first - 1, -1):
                if v[i][2] < v[i + 2][3]:
                    entry_w = (v[i][2] + v[i + 2][3]) / 2
                    lo_w, hi_w = v[i][2], v[i + 2][3]
                    fvg = (lo_w, hi_w) if side == "long" else (-hi_w, -lo_w)
                    break
            if entry_w is None:
                return reject(s, k, "no_fvg")
        entry = sign * entry_w
        last = k if s is not None else k - 1
        extreme_w = min(v[i][3] for i in range(first, last + 1))
        extreme = sign * extreme_w
        stop = extreme * (1 - STOP_BUFFER) if side == "long" else extreme * (1 + STOP_BUFFER)
        distance = abs(entry - stop) / entry
        if distance < MIN_STOP_DISTANCE:
            return reject(s, k, "stop_too_tight")
        if distance > MAX_STOP_DISTANCE:
            return reject(s, k, "stop_too_wide")
        target = entry + TARGET_R * (entry - stop)
        level = None
        if s is not None:
            hi, lo = _levels(summary, days[s], interval_ms)
            level = lo if side == "long" else hi
        setups.append(Setup(
            coin=coin, side=side, variant=variant, sweep_ts=v[s][0] if s is not None else None,
            shift_ts=v[k][0], level=level, entry=entry, stop=stop, target=target,
            entry_until_ts=v[k][0] + interval_ms + ENTRY_WINDOW_MS, session_end_ts=session_end_ts(day), fvg=fvg,
            interval_ms=interval_ms,
        ))
        return setups[-1]

    if variant == "ict-no-sweep":
        for k in range(SHIFT_WINDOW, n):
            if v[k][0] - v[k - SHIFT_WINDOW][0] != SHIFT_WINDOW * interval_ms:
                continue
            level_w = _swing_level(v, k - 1, interval_ms)
            if level_w is None or not (v[k][4] > level_w >= v[k - 1][4]):
                continue
            if _levels(summary, days[k], interval_ms) is None:
                continue
            evaluate(None, k)
        return setups, rejections

    last_shift = -1
    done: set = set()  # sweep indexes whose shift (or lack of one) has been decided
    swings: dict = {}
    for k in range(1, n):
        for s in range(max(0, k - SHIFT_WINDOW), k):
            if s <= last_shift or s in done or v[k][0] - v[s][0] != (k - s) * interval_ms or days[s] != days[k]:
                continue
            levels = _levels(summary, days[s], interval_ms)
            if levels is None:
                continue
            prev_level_w = sign * (levels[1] if side == "long" else levels[0])
            if not v[s][3] < prev_level_w:  # not a sweep
                continue
            if s not in swings:
                swings[s] = _swing_level(v, s, interval_ms)
            swing_w = swings[s]
            if swing_w is None:
                done.add(s)
                reject(s, None, "no_swing_high")
                continue
            if v[k][4] > swing_w:
                done.add(s)
                evaluate(s, k)  # a shift candle is judged once, against the earliest pending sweep
                last_shift = k
                break
            elif k == s + SHIFT_WINDOW:
                done.add(s)
                reject(s, None, "no_shift")
    return setups, rejections


def find_setups_with_rejections(coin, candles, now_ts: int, variant: str = "ict",
                                interval_ms: int = BOOK_INTERVAL_MS):
    """Like ``find_setups`` but also returns the recorded reasons (``Rejection``) why a look found no setup."""
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}; use one of {VARIANTS}")
    if interval_ms not in CANDLE_MS.values():
        raise ValueError(f"unknown candle length {interval_ms!r}; use one of {sorted(CANDLE_MS.values())}")
    bars = _prepare(candles, now_ts, interval_ms)
    setups: list[Setup] = []
    rejections: list[Rejection] = []
    for side in ("long", "short"):
        s, r = _scan(coin, bars, side, variant, interval_ms)
        setups += s
        rejections += r
    setups.sort(key=lambda x: (x.shift_ts, x.side))
    rejections.sort(key=lambda x: (x.shift_ts or x.sweep_ts or 0, x.side))
    return setups, rejections


def find_setups(coin, candles, now_ts: int, variant: str = "ict", interval_ms: int = BOOK_INTERVAL_MS) -> list[Setup]:
    """Every setup whose structure shift closed at or before ``now_ts``, using only candles closed by then."""
    return find_setups_with_rejections(coin, candles, now_ts, variant, interval_ms)[0]


# ---------------------------------------------------------------------------------------------
# Walking one trade


def walk_trade(setup: Setup, candles) -> TradeOutcome:
    """The path of one setup over later candles (any interval, not only the one it was found on); candles before the shift candle closed are skipped."""
    long = setup.side == "long"
    sign = 1.0 if long else -1.0
    risk = abs(setup.entry - setup.stop)
    start = setup.shift_ts + setup.interval_ms

    def r_of(price):
        return sign * (price - setup.entry) / risk

    def hit_low(c, level):  # price travelled down to level (long: toward the entry/stop)
        return c.low <= level

    def hit_high(c, level):
        return c.high >= level

    # "toward the trade's profit" and "toward its loss" are mirrored for a short
    def reaches_entry(c):
        return hit_low(c, setup.entry) if long else hit_high(c, setup.entry)

    def reaches_stop(c):
        return hit_low(c, setup.stop) if long else hit_high(c, setup.stop)

    def reaches_target(c):
        return hit_high(c, setup.target) if long else hit_low(c, setup.target)

    entry_ts = None
    for c in sorted((c for c in candles if c.t >= start), key=lambda c: c.t):
        if entry_ts is None:
            if c.t >= setup.entry_until_ts or c.t >= setup.session_end_ts:
                return TradeOutcome("expired", exit_ts=min(setup.entry_until_ts, setup.session_end_ts))
            if sign * (c.open - setup.stop) <= 0:
                return TradeOutcome("cancelled_stop_first", exit_ts=c.t)
            if sign * (c.open - setup.target) >= 0:
                return TradeOutcome("cancelled_target_first", exit_ts=c.t)
            if reaches_entry(c):
                entry_ts = c.t
                if reaches_stop(c):
                    return TradeOutcome("lost", entry_ts, setup.entry, c.t, setup.stop, -1.0)
                continue
            if reaches_target(c):
                return TradeOutcome("cancelled_target_first", exit_ts=c.t)
            continue
        if c.t >= setup.session_end_ts:
            return TradeOutcome("session_end", entry_ts, setup.entry, c.t, c.open, r_of(c.open))
        if reaches_stop(c):
            exit_price = min(c.open, setup.stop) if long else max(c.open, setup.stop)
            return TradeOutcome("lost", entry_ts, setup.entry, c.t, exit_price, r_of(exit_price))
        if reaches_target(c):
            return TradeOutcome("won", entry_ts, setup.entry, c.t, setup.target, TARGET_R)
    if entry_ts is None:
        return TradeOutcome("waiting")
    return TradeOutcome("open", entry_ts, setup.entry)


# ---------------------------------------------------------------------------------------------
# Sizing and daily limits


def size_for_risk(money: float, entry: float, stop: float, risk_share: float = 0.01, max_gross: float = 3.0) -> float:
    """Coin units that lose ``risk_share`` of the money if the stop is hit, never more than ``max_gross`` times the
    money in position value."""
    distance = abs(entry - stop)
    if money <= 0 or entry <= 0 or distance <= 0:
        return 0.0
    return min(money * risk_share / distance, money * max_gross / entry)


@dataclass(frozen=True)
class DayTrade:
    """A trade taken on the New York day being checked: ``open`` while it is on, ``pnl`` in money once closed."""

    coin: str
    open: bool = False
    pnl: float = 0.0


@dataclass(frozen=True)
class DayLimits:
    max_open_per_coin: int = 1
    max_trades_per_coin_per_day: int = 2
    max_day_loss: float = 0.02  # share of the money

    def refusal(self, coin: str, todays_trades: Iterable[DayTrade], money: float) -> str | None:
        """The reason a new trade in ``coin`` is not allowed now, or None when it is. ``todays_trades`` holds
        every trade (closed and open, any coin) of the current New York day."""
        trades = list(todays_trades)
        mine = [t for t in trades if t.coin == coin]
        if sum(1 for t in mine if t.open) >= self.max_open_per_coin:
            return "a trade in this coin is already open"
        if len(mine) >= self.max_trades_per_coin_per_day:
            return "this coin already had its trades for the day"
        if sum(t.pnl for t in trades if not t.open) <= -self.max_day_loss * money:
            return "the day's loss limit is reached"
        return None

    def allows(self, coin: str, todays_trades: Iterable[DayTrade], money: float) -> bool:
        return self.refusal(coin, todays_trades, money) is None
