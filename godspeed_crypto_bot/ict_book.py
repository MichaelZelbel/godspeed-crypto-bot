"""The ICT book: a second, separate book that trades the ICT setup (ict.py) on paper, once a minute.

``godspeed-crypto-bot ict run`` is the whole book. Each run, for BTC and ETH, always on MAINNET candles and books
whatever network the daily book uses:

1. reads the 5-minute candles that closed since the last run, keeps them in the candle archive (candles.py) and
   asks ``ict.find_setups`` for setups; a setup it has not seen before is written down as ``waiting``;
2. reads the 1-minute candles each unfinished setup has not walked over yet, and walks every setup over them in
   time order, the way ``ict.walk_trade`` does (a candle that reaches both stop and target is the stop):
   waiting -> open when a candle reaches the entry price inside the entry window and ``DayLimits`` allow it;
   waiting -> dropped when the stop or the target comes first, the window ends, or the limits refuse;
   open -> closed at the stop, the target or 16:00 New York;
3. books the day's equity, and halts the book when it has fallen 25% below its starting money.

A setup is handled once: its row has a unique key, and each row remembers the minute it has been walked to, so a
restart or a missed stretch is caught up from the 1-minute candles in order, with no second entry and no skipped
stop. The book keeps its own tables (``ict_trades``, ``ict_state``, ``ict_equity``) and its own money; it never
reads or changes the daily book's positions, shadow ledger, equity or tables.

Orders go through ONE place, ``IctBook.send_order``. The real-market result of a trade is always the same simulated
fill against the mainnet order book, with the paper account's own book walk (``venue.simulated.walk_levels``) and its
taker fee. With ``[ict] mode = "live"`` (the practice exchange, testnet, never real money) the same call also sends the
order to the practice exchange as an IOC at that exchange's own book, and records what the exchange did beside the
real-market result: after an entry fill a reduce-only safety stop at twice the stop distance from the practice fill,
cancelled when the trade is closed; every exit reduce-only. Nothing signs unless ``keys.ict_live_problems`` is empty,
and ``PracticeVenue`` refuses to sign for anything but the practice exchange.

Paper fills, in words: the trade happens at the setup's price (entry, stop, target, or the candle's open at the
session end), moved against the trader by what walking the order book for the order's size costs relative to the
mid price, with the taker fee on top. It is the same on a catch-up as on time, because it does not depend on
where the price is now.
"""

from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from . import ict, keys
from .candles import CandleArchive
from .execution import NON_RETRYABLE, cloid_for
from .ledger import DEFAULT_SLIPPAGE, MODEL_SLIPPAGE
from .notify import Notifier
from .venue.simulated import FEES, walk_levels

log = logging.getLogger(__name__)

COINS = ("BTC", "ETH")
MINUTE_MS = 60_000
GAP_MS = 5 * MINUTE_MS  # a hole this long in the 1-minute candles is a stretch the exchange no longer has
CANDLES = ict.BOOK_CANDLES  # "5m": the book trades 5-minute candles; it is not a setting
CANDLE_MS = ict.BOOK_INTERVAL_MS
LOOKBACK_MS = 4 * 24 * 3_600_000  # 5-minute candles read for the setups: the previous day, today, the swing look-back
FAILURES_BEFORE_ALERT = 15
PRACTICE_TRIES = 3  # one order and at most two retries in the same minute
STUCK_ALERT_S = 15 * 60  # a close or a stop that keeps failing: one alert after this long
STOP_LEFT = ("resting", "failed")  # a trade's stop that may still rest on the exchange
STOP_CLEANUP = ("status NOT IN ('waiting','open') AND (stop_state IN ('resting','failed') OR EXISTS (SELECT 1 FROM "
                "ict_orders o WHERE o.trade_id=ict_trades.id AND o.purpose='stop' AND o.status IN "
                "('sent','resting','error')))")
SAFETY_STOP_FACTOR = 2.0  # the safety stop sits this many stop distances from the practice fill
SYNC_GIVE_UP_MS = 24 * 3_600_000  # the exchange's records of a closed trade are looked for this long
DRIFT_SENTENCE = ("The practice exchange's prices drift from the real market, so its results differ from the "
                  "real-market ones; the real-market result is the one that counts.")
MIN_TRADES_FOR_VERDICT = 30
CLOSED = ("won", "lost", "session_end", "flattened", "halted")  # trades that were entered and are over
DROPPED = ("cancelled_stop_first", "cancelled_target_first", "expired", "refused", "cancelled_halt", "not_entered")
ACTIVE = ("waiting", "open")

STATUS_WORDS = {
    "waiting": "waiting for its entry price", "open": "open", "won": "reached its target", "lost": "hit its stop",
    "session_end": "closed at the end of the session", "flattened": "closed by hand (flatten)",
    "halted": "closed when the test halted", "cancelled_stop_first": "dropped: the stop came before the entry",
    "cancelled_target_first": "dropped: the target came before the entry", "expired": "dropped: the entry window ended",
    "refused": "dropped: a daily limit said no", "cancelled_halt": "dropped: the test was halted",
    "not_entered": "dropped: the practice exchange did not fill the entry",
}


def _from_other_candles(t) -> bool:
    """True for a waiting setup found on another candle length than the book's (the 15-minute rule of the first
    0.3.0 builds): the records hold no candle length, but the entry window runs from the shift candle's close, so
    its length shows in ``entry_until_ts - shift_ts``. Such a setup is never entered; it expires by its own window."""
    return t["entry_until_ts"] - t["shift_ts"] != CANDLE_MS + ict.ENTRY_WINDOW_MS


@dataclass
class Fill:
    """What one order did: the price, the size, the fee in USDC, and the details kept with the trade."""

    px: float
    size: float
    fee: float
    detail: dict


class NotEntered(Exception):
    """The practice exchange did not fill an entry after its tries; the trade is dropped with this reason."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def practice_venue(cfg, before_confirmation=False):
    """The practice exchange's venue, built only when the ICT gate is open. Raises keys.LiveNotAllowed otherwise.
    ``before_confirmation`` is for `preflight` and `go-live` alone: it builds the venue to check it, never to trade."""
    from .venue.hyperliquid import HyperliquidMarketData, PracticeVenue

    problems = keys.ict_live_problems(cfg, before_confirmation=before_confirmation)
    if problems:
        raise keys.LiveNotAllowed(problems)
    view = keys.ict_view(cfg)
    return PracticeVenue(HyperliquidMarketData("testnet", coins=COINS), view.master_address, keys.load_agent_key(view))


def mainnet_market(coins=COINS):
    """The public mainnet market data the book decides from (no key)."""
    from .venue.hyperliquid import HyperliquidMarketData

    return HyperliquidMarketData("mainnet", coins=coins)


def ms_now(clock=time.time) -> int:
    return int(clock() * 1000)


def utc_day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date().isoformat()


@dataclass
class Fetched:
    """What one run read from the exchange BEFORE it took the trading lock: so a slow exchange never holds the
    lock the daily book's guard needs."""

    setups: list  # every setup the 5-minute candles show (the book decides which are new)
    m1: dict  # coin -> closed 1-minute candles from where the coin's unfinished setups were last walked
    gaps: dict  # coin -> 5-minute candles over a stretch the exchange no longer has 1-minute candles for
    books: dict  # coin -> (bids, asks)


class IctBook:
    def __init__(self, cfg, store, market=None, notifier=None, clock=time.time, archive=None,
                 market_factory=None, practice=None, sleep=time.sleep):
        self.cfg, self.store, self.market, self.clock = cfg, store, market, clock
        self.market_factory = market_factory or (lambda: mainnet_market())
        self.sleep = sleep
        self.live = cfg.ict.mode == "live"
        self._practice = practice  # tests give a venue on a fake exchange; otherwise it is built when the gate is open
        self.key = (cfg.ict.mode, cfg.ict.network)
        self.archive = archive or CandleArchive(cfg.state_dir)
        self.notifier = notifier or Notifier(replace(cfg, mode="paper", network=cfg.ict.network), store, clock)
        self.books = {}
        self._insts = None

    # ---- the book's own state

    def get(self, name, default=None):
        row = self.store.db.execute("SELECT value FROM ict_state WHERE mode=? AND network=? AND name=?",
                                    (*self.key, name)).fetchone()
        return json.loads(row["value"]) if row else default

    def put(self, name, value):
        self.store.db.execute(
            "INSERT INTO ict_state(mode, network, name, value, updated_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(mode, network, name) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (*self.key, name, json.dumps(value), time.time()))

    def drop(self, name):
        self.store.db.execute("DELETE FROM ict_state WHERE mode=? AND network=? AND name=?", (*self.key, name))

    def trades(self, where="1=1", params=()):
        return [dict(r) for r in self.store.db.execute(
            f"SELECT * FROM ict_trades WHERE mode=? AND network=? AND ({where}) ORDER BY shift_ts, id",
            (*self.key, *params))]

    def trade(self, trade_id):
        return dict(self.store.db.execute("SELECT * FROM ict_trades WHERE id=?", (trade_id,)).fetchone())

    def update(self, trade_id, **fields):
        cols = ", ".join(f"{k}=?" for k in fields)
        self.store.db.execute(f"UPDATE ict_trades SET {cols}, updated_at=? WHERE id=?",
                              (*fields.values(), time.time(), trade_id))

    def _last_id(self):
        return self.store.db.execute("SELECT COALESCE(MAX(id), 0) AS m FROM ict_trades").fetchone()["m"]

    def start(self, now_ms):
        """The book's starting money and moment, written at its first run (and rewritten, before it has ever
        traded, if the capital setting changed)."""
        st = self.get("start")
        capital = float(self.cfg.ict.capital_usdc)
        had_start = st is not None
        if st is None or (st["money"] != capital and not self.trades()):
            st = {"ts_ms": now_ms, "money": capital, "day": utc_day(now_ms), "since_id": 0}
            self.put("start", st)
        if self.get("candles") != CANDLES:
            # the rule this book decides on changed (the 15-minute build wrote no candle length): no setup whose shift
            # closed before this moment is ever entered, however old the book's start is
            self.put("candles", CANDLES)
            if had_start:
                self.put("rule_since", now_ms)
        return st

    def since_ms(self, now_ms):
        """Setups whose shift candle closed before this moment are never taken: the book's start, or the moment the
        candle length it decides on took effect, whichever is later. Read-only (it is used before the lock is held)."""
        st = self.get("start")
        if st is None:
            return now_ms
        since = st["ts_ms"]
        if self.get("candles") != CANDLES:
            return max(since, now_ms)  # the first run of this rule: start() writes the moment down
        return max(since, self.get("rule_since") or 0)

    def money(self):
        """The book's money: its starting money plus the net result of every trade closed since that start."""
        st = self.get("start") or {"money": float(self.cfg.ict.capital_usdc)}
        row = self.store.db.execute(
            "SELECT COALESCE(SUM(pnl_usdc), 0) AS p FROM ict_trades WHERE mode=? AND network=? AND exit_ts IS NOT NULL "
            "AND entry_ts IS NOT NULL AND id>?", (*self.key, st.get("since_id", 0))).fetchone()
        return st["money"] + row["p"]

    def instrument(self, coin):
        if self._insts is None:
            self._insts = self.market.instruments()
        return self._insts[(coin, "perp")]

    def _restart(self, now_ms):
        """`ict enable` after a halt leaves a note (root cannot open the records): the book then makes a new start,
        written down: the money it has now, or the capital named in the note if it has never traded."""
        path = self.cfg.ict_restart_path
        if not path.exists():
            return
        try:
            capital = (json.loads(path.read_text(encoding="utf-8") or "{}") or {}).get("capital")
        except ValueError:
            capital = None
        self.close_everything("halted", "the ICT test started again", now_ms, prefer_marks=True)
        traded = self.store.db.execute("SELECT 1 FROM ict_trades WHERE mode=? AND network=? AND entry_ts IS NOT NULL "
                                       "LIMIT 1", self.key).fetchone()
        money = float(capital) if capital and not traded else self.money()
        old = self.get("start") or {}
        self.put("start", {"ts_ms": now_ms, "money": money, "day": utc_day(now_ms), "since_id": self._last_id(),
                           "restarted_from": old.get("ts_ms")})
        self.put("failures", 0)
        path.unlink(missing_ok=True)

    # ---- the run

    def run(self):
        """One minute's work. Returns what it did; a run that fails (reading the exchange included) is counted, and
        the 15th failure in a row sends the one alert. The exchange is read BEFORE the trading lock is taken."""
        from . import bot  # not at the top: bot imports the page, which imports this module

        now_ms = ms_now(self.clock)
        if not self.cfg.ict.enabled:
            return {"status": "disabled"}
        if bot.halted(self.cfg):
            self._halted_cleanup()
            return {"status": "halted", "note": "the HALT file is there"}
        stopped = self.cfg.ict_halt_path.exists() and not self.cfg.ict_restart_path.exists()
        if stopped and not self.trades("status IN ('waiting','open')"):
            self._halted_cleanup()
            return {"status": "halted", "note": self.cfg.ict_halt_path.read_text(encoding="utf-8").strip()}
        if self.live:
            problems = keys.ict_live_problems(self.cfg)
            if problems:  # nothing is signed; the command says why and does not count it as a failed run
                self.notifier.alert("ict-live-gate", "the ICT test is set to trade on the practice exchange but may not",
                                    "; ".join(problems)[:300], "Ask your assistant to check the ICT test's setup.")
                raise keys.LiveNotAllowed(problems)
        try:
            self.market = self.market or self.market_factory()
            data = self._fetch(now_ms, books_only=stopped)
        except Exception as exc:
            self._failed(exc)
            raise
        with bot.trading_lock(self.cfg, wait=False) as got:
            if not got:
                return {"status": "skipped", "note": "another job is trading; the next minute catches up"}
            try:
                if stopped:  # the halt stops new entries, never exits: whatever is still open is closed now
                    self.close_everything("halted", "the ICT test is halted", now_ms, prefer_marks=True)
                    out = {"status": "halted", "note": self.cfg.ict_halt_path.read_text(encoding="utf-8").strip()}
                else:
                    out = self._run(now_ms, data)
            except Exception as exc:
                self._failed(exc)
                raise
            if self.get("failures", 0):
                self.put("failures", 0)
            return out

    def _halted_cleanup(self):
        """While halted nothing new is traded, but a safety stop left resting after its trade closed is still
        cancelled (reduce-only orders are never opened here)."""
        if not self.live or not self.trades(STOP_CLEANUP):
            return
        from . import bot

        try:
            with bot.trading_lock(self.cfg, wait=False) as got:
                if got:
                    for t in self.trades(STOP_CLEANUP):
                        self._cancel_stop(t)
        except keys.LiveNotAllowed:
            pass  # the gate is shut: nothing is signed

    def _failed(self, exc):
        n = (self.get("failures", 0) or 0) + 1
        self.put("failures", n)
        if n == 1:
            self.put("failing_since", time.time())
        if n == FAILURES_BEFORE_ALERT:
            self.notifier.alert(
                f"ict-failing:{self.get('failing_since')}", "the ICT test has failed 15 times in a row",
                f"Its once-a-minute run keeps stopping with: {type(exc).__name__}: {str(exc)[:160]}. It trades "
                "nothing while it fails; the other jobs are not affected.",
                "Ask your assistant to look at why the ICT test fails.", window_hours=24 * 30)

    # ---- reading the exchange (no lock held)

    def _fetch(self, now_ms, books_only=False):
        start_ts = self.since_ms(now_ms)
        setups, m1, gaps = [], {}, {}
        books = {coin: self.market.l2_book(self.instrument(coin)) for coin in COINS}
        if books_only:
            return Fetched([], m1, gaps, books)
        known = {(t["coin"], t["side"], t["variant"], t["shift_ts"]) for t in self.trades()}
        for coin in COINS:
            inst = self.instrument(coin)
            last = self.archive.last_open(coin, CANDLES)
            first = last + CANDLE_MS if last is not None else now_ms - LOOKBACK_MS
            fetched = self.market.intraday_candles(inst, CANDLES, first, now_ms)
            self.archive.append(coin, [c for c in fetched if c.t + CANDLE_MS <= now_ms], CANDLES)
            bars = self.archive.read(coin, now_ms - LOOKBACK_MS, now_ms, CANDLES)
            found = ict.find_setups(coin, bars, now_ms, interval_ms=CANDLE_MS)
            setups += found
            walked = [t["walked_to"] for t in self.trades("status IN ('waiting','open') AND coin=?", (coin,))]
            walked += [s.shift_ts + CANDLE_MS for s in found
                       if (s.coin, s.side, s.variant, s.shift_ts) not in known
                       and s.shift_ts + CANDLE_MS >= start_ts]
            if not walked:
                continue
            need = min(walked)
            minutes = [c for c in self.market.intraday_candles(inst, "1m", need, now_ms) if c.t + MINUTE_MS <= now_ms]
            m1[coin] = minutes
            reached = minutes[0].t if minutes else (now_ms // MINUTE_MS) * MINUTE_MS
            if reached - need > GAP_MS:
                # the exchange keeps only its latest 5,000 candles: the stretch before them is walked over the
                # 5-minute candles, the worst case first (see _step)
                lo = -(-need // CANDLE_MS) * CANDLE_MS
                gaps[coin] = [b for b in self.archive.read(coin, lo, reached, CANDLES) if b.t + CANDLE_MS <= reached]
                log.warning("ICT test: no 1-minute candles from %s to %s; walked over 5-minute candles", need, reached)
        return Fetched(setups, m1, gaps, books)

    def _run(self, now_ms, data):
        self.books = data.books
        self._restart(now_ms)
        start = self.start(now_ms)
        if self.live:
            self._practice_housekeeping(now_ms)
        new = sum(self._add_setup(s) for s in data.setups if s.shift_ts + CANDLE_MS >= self.since_ms(now_ms))
        out = {"status": "ok", "new_setups": new}
        out["steps"], halted = self._walk(data)
        if self.live:
            self._sync_practice(now_ms)
        if halted:
            return {**out, "status": "halted"}
        out.update(self._equity(now_ms, start))
        return out

    def _add_setup(self, s):
        cur = self.store.db.execute(
            "INSERT OR IGNORE INTO ict_trades(mode, network, coin, side, variant, sweep_ts, shift_ts, level, entry, "
            "stop, target, entry_until_ts, session_end_ts, fvg_low, fvg_high, ny_day, status, walked_to, created_at, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*self.key, s.coin, s.side, s.variant, s.sweep_ts, s.shift_ts, s.level, s.entry, s.stop, s.target,
             s.entry_until_ts, s.session_end_ts, s.fvg[0] if s.fvg else None, s.fvg[1] if s.fvg else None,
             ict.ny_date(s.shift_ts).isoformat(), "waiting", s.shift_ts + CANDLE_MS, time.time(), time.time()))
        return cur.rowcount

    # ---- walking the setups over candles, both coins in one time order

    def _walk(self, data):
        """Every unfinished setup over the candles it has not seen, oldest first, BTC and ETH together, so what one
        coin's trade earned is in the money the other's next trade is sized on, and the 25% floor is checked after
        every candle. Returns (steps, whether the book halted)."""
        steps = 0
        marks = self.get("marks", {}) or {}
        items = []
        for i, coin in enumerate(COINS):
            items += [(c.t, i, coin, c, CANDLE_MS) for c in data.gaps.get(coin, [])]
            items += [(c.t, i, coin, c, MINUTE_MS) for c in data.m1.get(coin, [])]
        items.sort(key=lambda x: (x[0], x[1]))
        stuck = set()  # a trade whose order could not be sent waits where it is: later candles never jump ahead
        start = self.get("start")  # (made by _run before the walk)
        for t, _i, coin, c, width in items:
            for tr in self.trades("status IN ('waiting','open') AND coin=? AND walked_to<=?", (coin, t)):
                if tr["id"] in stuck:
                    continue
                with self.store.tx():
                    if self._step(tr, c, width):
                        self.update(tr["id"], walked_to=c.t + width)
                        steps += 1
                    else:
                        stuck.add(tr["id"])
            marks[coin] = c.close
            if self._below_floor(marks, start):
                self.put("marks", marks)
                self._halt_for_loss(c.t + width, marks, start)
                return steps, True
        self.put("marks", marks)
        return steps, False

    def _step(self, t, c, width=MINUTE_MS):
        """Walk trade ``t`` over one candle (1 or 5 minutes). False when an order could not be sent (the candle is
        tried again next minute); True when the candle is done. A candle that reaches both the stop and the target
        is the stop, and a candle that opens through the stop exits at its open (as ict.walk_trade does)."""
        sgn = 1.0 if t["side"] == "long" else -1.0
        reaches_stop = (c.low <= t["stop"]) if sgn > 0 else (c.high >= t["stop"])
        reaches_target = (c.high >= t["target"]) if sgn > 0 else (c.low <= t["target"])
        if t["status"] == "waiting":
            if c.t >= t["entry_until_ts"] or c.t >= t["session_end_ts"]:
                self.update(t["id"], status="expired", exit_ts=min(t["entry_until_ts"], t["session_end_ts"]),
                            reason="the entry window ended")
                return True
            if sgn * (c.open - t["stop"]) <= 0:
                self.update(t["id"], status="cancelled_stop_first", exit_ts=c.t, reason="the stop was reached first")
                return True
            if sgn * (c.open - t["target"]) >= 0:
                self.update(t["id"], status="cancelled_target_first", exit_ts=c.t,
                            reason="the target was reached first")
                return True
            if _from_other_candles(t):  # a setup the 15-minute rule left behind: it runs out its window, no order
                return True
            reaches_entry = (c.low <= t["entry"]) if sgn > 0 else (c.high >= t["entry"])
            if reaches_entry:
                if not self._enter(t, c):
                    return False
                if self.trade(t["id"])["status"] != "open":  # the limits said no: there is no position to stop out
                    return True
                if reaches_stop:  # filled and stopped within one candle: the worst case
                    return self._exit(self.trade(t["id"]), c.t, "lost", t["stop"], "stop")
                return True
            if reaches_target:
                self.update(t["id"], status="cancelled_target_first", exit_ts=c.t,
                            reason="the target was reached first")
            return True
        if c.t >= t["session_end_ts"]:
            return self._exit(t, c.t, "session_end", c.open, "the end of the session")
        if reaches_stop:
            through = min(c.open, t["stop"]) if sgn > 0 else max(c.open, t["stop"])
            return self._exit(t, c.t, "lost", through, "stop")
        if reaches_target:
            return self._exit(t, c.t, "won", t["target"], "target")
        return True

    # ---- entry and exit

    def _todays_trades(self, ms):
        """The day's trades as they stood at ``ms`` (the candle being walked), not as they are now: a trade that is
        closed today but was still open at ``ms`` counts as open, and one that closed after ``ms`` has no result yet."""
        day = ict.ny_date(ms)
        out = []
        for t in self.trades("entry_ts IS NOT NULL AND entry_ts>=? AND entry_ts<=?", (ms - 2 * 86_400_000, ms)):
            if ict.ny_date(t["entry_ts"]) != day:
                continue
            closed = t["exit_ts"] is not None and t["exit_ts"] <= ms and t["status"] != "open"
            out.append(ict.DayTrade(t["coin"], not closed, (t["pnl_usdc"] or 0.0) if closed else 0.0))
        return out

    def _enter(self, t, c):
        """Take the trade if the daily limits allow. False only when the order was not sent."""
        money = self.money()
        why = ict.DayLimits().refusal(t["coin"], self._todays_trades(c.t), money)
        inst = self.instrument(t["coin"])
        size = inst.round_size(ict.size_for_risk(money, t["entry"], t["stop"])) if not why else 0.0
        if not why and size <= 0:
            why = "the trade would be too small to place"
        if why:
            self.update(t["id"], status="refused", exit_ts=c.t, reason=why)
            return True
        try:
            fill = self.send_order(t, inst, is_buy=t["side"] == "long", size=size, ref_px=t["entry"],
                                   purpose="entry", ts_ms=c.t)
        except NotEntered as exc:
            self.update(t["id"], status="not_entered", exit_ts=c.t,
                        reason=f"the practice exchange did not fill the entry: {exc.reason}")
            return True
        if fill is None:
            return False
        self.update(t["id"], status="open", size=fill.size, risk_usdc=fill.size * abs(t["entry"] - t["stop"]),
                    entry_ts=c.t, entry_px=fill.px, entry_fee=fill.fee, venue_entry=json.dumps(fill.detail))
        return True

    def _exit(self, t, ts_ms, status, ref_px, why, inst=None):
        inst = inst or self.instrument(t["coin"])
        fill = self.send_order(t, inst, is_buy=t["side"] != "long", size=t["size"], ref_px=ref_px, purpose="exit",
                               ts_ms=ts_ms)
        if fill is None:
            return False
        sgn = 1.0 if t["side"] == "long" else -1.0
        pnl = sgn * (fill.px - t["entry_px"]) * t["size"] - t["entry_fee"] - fill.fee
        self.update(t["id"], status=status, exit_ts=ts_ms, exit_px=fill.px, exit_fee=fill.fee, exit_reason=why,
                    pnl_usdc=pnl, r_result=pnl / t["risk_usdc"] if t["risk_usdc"] else None,
                    venue_exit=json.dumps(fill.detail))
        return True

    def send_order(self, t, inst, is_buy, size, ref_px, purpose, ts_ms):
        """THE place where the book sends an entry or an exit. Returns the ``Fill``, or None when no order could
        be placed (the book then tries again next minute).

        The returned fill is always the real-market one: simulated against the mainnet order book, with the taker
        fee. In live mode (the practice exchange) the same order is also sent there: an entry the exchange does not
        fill after its tries raises ``NotEntered`` (the trade is dropped), an exit it cannot make returns None (the
        trade stays open and the exit is tried again every run, reduce-only), and what it did is recorded with the
        trade beside the real-market result."""
        fill = self._paper_fill(t, inst, is_buy, size, ref_px, purpose, ts_ms)
        if not self.live:
            return fill
        fill.detail["venue"] = "real-market model"
        fill.detail["also_sent_to"] = f"practice exchange ({self.cfg.ict.network})"
        if purpose == "entry":
            self._practice_entry(t, inst, is_buy, size, ts_ms)
        elif not self._practice_exit(t, inst, ts_ms):
            return None
        return fill

    def _book(self, inst):
        if inst.coin not in self.books:  # read before the lock whenever a run needs it; here only for flatten
            self.books[inst.coin] = self.market.l2_book(inst)
        return self.books[inst.coin]

    def _paper_fill(self, t, inst, is_buy, size, ref_px, purpose, ts_ms):
        bids, asks = self._book(inst)
        slip, source = None, "book"
        if bids and asks:
            mid = (bids[0][0] + asks[0][0]) / 2
            walked, avg = walk_levels(asks if is_buy else bids, is_buy, size, float("inf") if is_buy else 0.0)
            if walked > 0 and mid > 0:
                slip = max(0.0, (avg / mid - 1.0) if is_buy else (1.0 - avg / mid))
        if slip is None:  # no book to walk: the model's slippage for the coin
            slip, source = MODEL_SLIPPAGE.get(inst.coin, DEFAULT_SLIPPAGE), "model"
        px = ref_px * (1 + slip if is_buy else 1 - slip)
        fee = size * px * FEES["perp"]
        return Fill(px, size, fee, {"venue": "paper", "purpose": purpose, "reference_px": ref_px, "slippage": slip,
                                    "slippage_from": source, "fee_rate": FEES["perp"], "time_ms": ts_ms,
                                    "decided_on": "mainnet"})

    # ---- the practice exchange (live mode only): orders, the safety stop, what the exchange recorded

    def practice(self):
        """The practice venue. The gate is asked every time: nothing is signed unless it is open."""
        problems = keys.ict_live_problems(self.cfg)
        if problems:
            raise keys.LiveNotAllowed(problems)
        if self._practice is None:
            self._practice = practice_venue(self.cfg)
        return self._practice

    def _attempt_no(self, trade_id, purpose):
        row = self.store.db.execute("SELECT COUNT(*) AS n FROM ict_orders WHERE trade_id=? AND purpose=?",
                                    (trade_id, purpose)).fetchone()
        return row["n"] + 1

    def _cloid(self, t, purpose, n):
        """The same trade, purpose and attempt always give the same client order id, so an order that was sent
        before a crash is found on the exchange and adopted, never sent twice."""
        return cloid_for("ict", *self.key, t["coin"], t["side"], t["variant"], t["shift_ts"], purpose, n)

    def _intent(self, t, purpose, n, cloid, is_buy, size, limit_px, mid):
        """Written down BEFORE an order is sent, so a client order id the exchange may know is never forgotten."""
        self.store.db.execute(
            "INSERT OR REPLACE INTO ict_orders(trade_id, ts, purpose, attempt, cloid, side, size, limit_px, mid, "
            "status) VALUES (?,?,?,?,?,?,?,?,?,'sent')",
            (t["id"], self.clock(), purpose, n, cloid, "buy" if is_buy else "sell", size, limit_px, mid))

    def _settle(self, cloid, res):
        try:
            raw = json.dumps(res.raw)
        except (TypeError, ValueError):
            raw = str(res.raw)
        self.store.db.execute(
            "UPDATE ict_orders SET status=?, filled=?, avg_px=?, oid=?, error=?, raw=? WHERE cloid=?",
            (res.status, res.filled, res.avg_px, res.oid, res.error, raw, cloid))

    def _mark(self, cloid, status):
        self.store.db.execute("UPDATE ict_orders SET status=? WHERE cloid=?", (status, cloid))

    def _ioc(self, t, pinst, is_buy, want, purpose, reduce_only, cap=None):
        """IOC orders at the practice exchange's own book, one and at most two retries in the same minute, for what
        is still missing of ``want``. An order this attempt number already sent (before a crash) is found by its client
        order id and counted once, never sent again. ``cap`` (an exit) says how much the exchange still holds on the
        trade's side: nothing left means the trade is flat there already. Returns (filled, cost, last error, flat)."""
        v = self.practice()
        slip = self.cfg.limits.perp_slippage
        filled = cost = 0.0
        err = None
        flat = False
        for o in self.store.db.execute("SELECT * FROM ict_orders WHERE trade_id=? AND purpose=? AND status='sent' "
                                       "ORDER BY id", (t["id"], purpose)).fetchall():
            res = v.find_order(o["cloid"], o["size"])  # written down but never settled: what it did is taken up once
            if res is None:
                self._mark(o["cloid"], "unfilled")
                continue
            if res.filled and res.avg_px is None:
                res.avg_px = o["limit_px"] or o["mid"]
            self._settle(o["cloid"], res)
            if res.filled:
                filled += res.filled
                cost += res.filled * res.avg_px
        for k in range(PRACTICE_TRIES):
            remaining = pinst.round_size(want - filled)
            if remaining <= 0:
                break
            mid = float(v.market.mids()[pinst.name])
            if not reduce_only and filled > 0 and remaining * mid < self.cfg.limits.min_order_usdc:
                break  # what is left is under the minimum order: what filled stands
            n = self._attempt_no(t["id"], purpose)
            cloid = self._cloid(t, purpose, n)
            res = v.find_order(cloid, remaining)
            if res is None:
                if cap is not None:
                    room = pinst.round_size(cap())
                    if room <= 0:
                        flat = True
                        break
                    remaining = min(remaining, room)
                limit = pinst.round_price(mid * (1 + slip) if is_buy else mid * (1 - slip))
                self._intent(t, purpose, n, cloid, is_buy, remaining, limit, mid)
                res = v.place_ioc(pinst, is_buy, remaining, limit, cloid, reduce_only)
            else:
                limit = res.avg_px or mid
                self._intent(t, purpose, n, cloid, is_buy, remaining, limit, mid)
            if res.filled and res.avg_px is None:
                res.avg_px = limit
            self._settle(cloid, res)
            if res.filled:
                filled += res.filled
                cost += res.filled * res.avg_px
            err = None if res.status == "filled" else (res.error or f"the order was {res.status}")
            if res.status in ("rejected", "error") and any(w in (res.error or "") for w in NON_RETRYABLE):
                break
            if pinst.round_size(want - filled) <= 0:
                break
            if k < PRACTICE_TRIES - 1:
                self.sleep(0.5 * (k + 1))
        return filled, cost, err, flat

    def _trouble(self, t, kind, message, summary, act):
        """Something on the practice exchange keeps failing for this trade: remembered from the first failure, and
        one alert once it has lasted 15 minutes."""
        name = f"trouble:{kind}:{t['id']}"
        cur = self.get(name) or {"since": self.clock()}
        cur["error"] = str(message)[:200]
        self.put(name, cur)
        if self.clock() - cur["since"] >= STUCK_ALERT_S:
            self.notifier.alert(f"ict-{kind}-stuck:{t['id']}", summary,
                                f"The exchange's last answer: {cur['error']}. It keeps trying every minute.", act,
                                window_hours=24 * 30)

    def _practice_entry(self, t, inst, is_buy, size, ts_ms):
        """The entry order on the practice exchange, sized by risk on the real-market prices (``size``), rounded to
        its size rules and at least its minimum order. Raises NotEntered when nothing fills after the tries."""
        v = self.practice()
        pinst = v.market.instruments()[(t["coin"], "perp")]
        mid = float(v.market.mids()[pinst.name])
        qty = pinst.round_size(size)
        if qty * mid < self.cfg.limits.min_order_usdc:
            step = 10 ** -pinst.sz_decimals
            qty = round(math.ceil(self.cfg.limits.min_order_usdc / mid / step - 1e-9) * step, pinst.sz_decimals)
        filled, cost, err, _flat = self._ioc(t, pinst, is_buy, qty, "entry", reduce_only=False)
        if filled <= 0:
            raise NotEntered(err or "the order did not fill")
        self.update(t["id"], practice_open=filled, practice_entry_ts=ms_now(self.clock), practice_entry_size=filled,
                    practice_entry_px=cost / filled, stop_state=None)
        self._place_safety_stop(self.trade(t["id"]))

    def _stop_attempts(self, t):
        """Every stop order sent for this trade that may still rest: placed, answered "error" or never answered."""
        return [dict(r) for r in self.store.db.execute(
            "SELECT * FROM ict_orders WHERE trade_id=? AND purpose='stop' AND status IN ('sent','resting','error') "
            "ORDER BY id", (t["id"],))]

    def _clear_stops(self, t):
        """Cancel, by client order id, every stop of this trade that may rest, then check that none is listed among the
        exchange's open orders. Returns (all gone, the last error, whether a stop that rested had already gone, that
        is, fired)."""
        v = self.practice()
        pinst = v.market.instruments()[(t["coin"], "perp")]
        attempts = self._stop_attempts(t)
        ok, err, fired = True, None, False
        for o in attempts:
            res = v.cancel(pinst, o["cloid"])
            if res.status in ("cancelled", "gone"):
                fired = fired or (res.status == "gone" and o["status"] == "resting")
                self._mark(o["cloid"], res.status)
            else:
                ok, err = False, res.error or res.status
        if ok and attempts:
            ids = {o["cloid"].lower() for o in attempts}
            oids = {o["oid"] for o in attempts if o["oid"] is not None}
            listed = [x for x in v.open_orders() if str(x.get("cloid") or "").lower() in ids or x.get("oid") in oids]
            if listed:
                ok, err = False, "a stop of this trade is still among the open orders"
        return ok, err, fired

    def _place_safety_stop(self, t):
        """The reduce-only safety stop, twice the stop distance from the practice fill: the net if the bot stops
        running. Any earlier stop of the trade is cancelled first, so there is never more than one. A failure is kept
        and tried again every run, with one alert after 15 minutes."""
        v = self.practice()
        pinst = v.market.instruments()[(t["coin"], "perp")]
        long = t["side"] == "long"
        size = pinst.round_size(t["practice_open"] or 0.0)
        trigger = t["practice_entry_px"] + (-1 if long else 1) * SAFETY_STOP_FACTOR * abs(t["entry"] - t["stop"])
        if size <= 0 or trigger <= 0:
            self.update(t["id"], stop_state="failed", practice_note="no safety stop could be placed for this size")
            return False
        trigger = pinst.round_price(trigger)
        n = self._attempt_no(t["id"], "stop")
        cloid = self._cloid(t, "stop", n)
        res = v.find_order(cloid, size)  # sent before a crash: adopted, not sent again
        if res is None:
            ok, err, fired = self._clear_stops(t)
            if fired:
                self.update(t["id"], stop_state="gone", practice_note="the safety stop had already triggered")
                return False
            if not ok:
                self.update(t["id"], stop_state="failed")
                self._trouble(t, "stop", err, "the ICT test has a practice trade without its safety stop",
                              "Ask your assistant to look at the practice account.")
                return False
            self._intent(t, "stop", n, cloid, not long, size, trigger, None)
            res = v.place_stop(pinst, not long, size, trigger, cloid)
        else:
            self._intent(t, "stop", n, cloid, not long, size, trigger, None)
        self._settle(cloid, res)
        if res.status == "resting":
            self.update(t["id"], stop_cloid=cloid, stop_oid=res.oid, stop_px=trigger, stop_state="resting")
            self.drop(f"trouble:stop:{t['id']}")
            return True
        if res.status == "filled":  # the price was already beyond it: the exchange closed the position at once
            self.update(t["id"], stop_cloid=cloid, stop_px=trigger, stop_state="gone",
                        practice_note="the safety stop triggered as soon as it was placed")
            return False
        self.update(t["id"], stop_state="failed")  # an answer that is lost may still rest: it is cancelled next run
        self._trouble(t, "stop", res.error or res.status, "the ICT test has a practice trade without its safety stop",
                      "Ask your assistant to look at the practice account.")
        return False

    def _cancel_stop(self, t):
        """Cancel every safety stop of a trade that is closed and check none is left. True when none is."""
        if t["stop_state"] not in STOP_LEFT and not self._stop_attempts(t):
            return True
        ok, err, fired = self._clear_stops(t)
        if ok:
            self.update(t["id"], stop_state="gone" if fired else "cancelled")
            self.drop(f"trouble:stopcancel:{t['id']}")
            return True
        self._trouble(t, "stopcancel", err,
                      "the ICT test left a safety stop resting on the practice exchange after its trade closed",
                      "Ask your assistant to cancel it on the practice account.")
        return False

    def _practice_exit(self, t, inst, ts_ms):
        """Close the trade on the practice exchange: reduce-only IOC orders for what the TRADE holds (its recorded
        practice size, never what the account holds; the account only caps an order), then cancel the safety stop.
        True when the trade is flat there; False when it is not yet (tried again every run)."""
        t = self.trade(t["id"])
        open_size = t["practice_open"] or 0.0
        v = self.practice()
        long = t["side"] == "long"
        if open_size > 0:
            pinst = v.market.instruments()[(t["coin"], "perp")]
            want = pinst.round_size(open_size)
            now = ms_now(self.clock)

            def held():
                size = v.perp_size(t["coin"])
                return size if long else -size

            filled, cost, err, flat = self._ioc(t, pinst, not long, want, "exit", reduce_only=True, cap=held)
            if filled:
                prev, prev_px = t["practice_exit_size"] or 0.0, t["practice_exit_px"] or 0.0
                total = prev + filled
                self.update(t["id"], practice_exit_size=total, practice_exit_ts=now,
                            practice_exit_px=(prev * prev_px + cost) / total)
            if flat or pinst.round_size(want - filled) <= 0:
                note = {"practice_note": "the practice exchange held no such position any more (its safety stop "
                                         "closed it)"} if flat else {}
                self.update(t["id"], practice_open=0.0, **({"practice_exit_ts": now} if flat else {}), **note)
            else:
                self.update(t["id"], practice_open=max(0.0, open_size - filled))
                self._trouble(t, "exit", err or "the exit did not fill",
                              "the ICT test cannot close a trade on the practice exchange",
                              "Ask your assistant to look at the practice account.")
                return False
            self.drop(f"trouble:exit:{t['id']}")
        self._cancel_stop(self.trade(t["id"]))
        return True

    def _practice_housekeeping(self, now_ms):
        """Every run: a trade that is open without its safety stop gets one; a stop that may still rest after its
        trade closed is cancelled."""
        for t in self.trades("status='open' AND practice_open>0 AND COALESCE(stop_state,'') NOT IN "
                             "('resting','gone')"):
            self._place_safety_stop(t)
        for t in self.trades(STOP_CLEANUP):
            self._cancel_stop(t)

    def _sync_practice(self, now_ms):
        """The exchange's own records of a closed trade (fills with their fees, funding paid or received), matched by
        client order id, as the daily book syncs them. Never stops a run."""
        rows = self.trades("practice_synced=0 AND practice_entry_size>0 AND COALESCE(practice_open,0)=0 "
                           "AND status NOT IN ('waiting','open')")
        if not rows:
            return
        v = self.practice()
        for t in rows:
            try:
                self._sync_one(v, t, now_ms)
            except Exception as exc:  # noqa: BLE001 - the records can wait for the next run
                log.warning("the practice exchange's records of trade %s were not read: %s", t["id"], exc)

    def _sync_one(self, v, t, now_ms):
        orders = self.store.db.execute("SELECT purpose, cloid FROM ict_orders WHERE trade_id=?", (t["id"],)).fetchall()
        entry_c = {o["cloid"].lower() for o in orders if o["purpose"] == "entry"}
        exit_c = {o["cloid"].lower() for o in orders if o["purpose"] in ("exit", "stop")}
        fills = v.fills((t["practice_entry_ts"] or now_ms) - 120_000, now_ms + 60_000)
        ent = [f for f in fills if str(f.get("cloid") or "").lower() in entry_c]
        ext = [f for f in fills if str(f.get("cloid") or "").lower() in exit_c]
        esz, xsz = sum(float(f["sz"]) for f in ent), sum(float(f["sz"]) for f in ext)
        if esz < t["practice_entry_size"] - 1e-9 or xsz < esz - 1e-9:
            if now_ms - (t["practice_exit_ts"] or t["practice_entry_ts"] or now_ms) > SYNC_GIVE_UP_MS:
                note = ((t["practice_note"] or "") + " The exchange's records of this trade's fills were not found.").strip()
                self.update(t["id"], practice_synced=2, practice_note=note)
            return
        epx = sum(float(f["px"]) * float(f["sz"]) for f in ent) / esz
        xpx = sum(float(f["px"]) * float(f["sz"]) for f in ext) / xsz
        efee = sum(float(f.get("fee", 0) or 0) for f in ent)
        xfee = sum(float(f.get("fee", 0) or 0) for f in ext)
        last = max(int(f["time"]) for f in ext)
        funding = sum(p["usdc"] for p in v.funding_payments(min(int(f["time"]) for f in ent), last + 1)
                      if p["coin"] == t["coin"])
        sgn = 1.0 if t["side"] == "long" else -1.0
        pnl = sgn * (xpx - epx) * min(esz, xsz) - efee - xfee + funding
        self.update(t["id"], practice_entry_size=esz, practice_entry_px=epx, practice_entry_fee=efee,
                    practice_exit_size=xsz, practice_exit_px=xpx, practice_exit_fee=xfee, practice_exit_ts=last,
                    practice_funding=funding, practice_pnl_usdc=pnl, practice_synced=1)

    # ---- equity, the 25% fall, flatten

    def _worth(self, marks):
        """(money, equity): the money of closed trades, and with the open ones marked at ``marks``."""
        money = self.money()
        unrealized = 0.0
        for t in self.trades("status='open'"):
            mark = marks.get(t["coin"], t["entry_px"])
            unrealized += (1.0 if t["side"] == "long" else -1.0) * (mark - t["entry_px"]) * t["size"] \
                - (t["entry_fee"] or 0.0)
        return money, money + unrealized

    def _below_floor(self, marks, start):
        floor = (1 - self.cfg.limits.drawdown_halt) * start["money"]
        return self._worth(marks)[1] < floor

    def _equity(self, now_ms, start):
        marks = self.get("marks", {}) or {}
        money, equity = self._worth(marks)
        self.store.db.execute(
            "INSERT INTO ict_equity(mode, network, day, money, equity) VALUES (?,?,?,?,?) "
            "ON CONFLICT(mode, network, day) DO UPDATE SET money=excluded.money, equity=excluded.equity",
            (*self.key, utc_day(now_ms), money, equity))
        out = {"money": round(money, 2), "equity": round(equity, 2)}
        if self._below_floor(marks, start):  # (also the first look after a start made on a book that is already low)
            self._halt_for_loss(now_ms, marks, start)
            out["status"] = "halted"
        return out

    def _halt_for_loss(self, now_ms, marks, start):
        """Tell the owner, stop new entries, then close what is open. If the closing fails, the next run closes
        again while anything is open under the halt."""
        money, equity = self._worth(marks)
        floor = (1 - self.cfg.limits.drawdown_halt) * start["money"]
        reason = (f"{utc_day(now_ms)} the ICT test fell to {equity:.2f} USDC, below {floor:.2f} "
                  f"({self.cfg.limits.drawdown_halt:.0%} under its start of {start['money']:.2f})")
        self.notifier.alert(
            f"ict-drawdown:{start['ts_ms']}", f"the ICT test stopped after a {self.cfg.limits.drawdown_halt:.0%} loss",
            f"Its play money fell to {equity:.2f} USDC from {start['money']:.2f}; its trades are being closed and it "
            "trades nothing more. The daily strategy is not affected.",
            "Decide whether the ICT test should start again; it stays off until you switch it on again.",
            window_hours=24 * 30)
        self.cfg.state_path.mkdir(parents=True, exist_ok=True)
        if not self.cfg.ict_halt_path.exists():
            self.cfg.ict_halt_path.write_text(reason + "\n", encoding="utf-8")
        try:
            self.close_everything("halted", "the ICT test halted after its loss", now_ms, prefer_marks=True)
        except Exception as exc:  # noqa: BLE001 - the next run tries again
            log.warning("ICT test: could not close its trades after the halt (%s: %s); trying again next minute",
                        type(exc).__name__, exc)

    def close_everything(self, status, why, now_ms=None, prefer_marks=False):
        """Close every open trade at its coin's latest price (a mark first when ``prefer_marks``, else the exchange's
        mid) and drop every waiting one. Used by flatten, the 25% halt, a restart and ``ict disable``. Returns how
        many open trades were closed."""
        now_ms = now_ms or ms_now(self.clock)
        marks = self.get("marks", {}) or {}
        closed = 0
        for t in self.trades("status IN ('waiting','open')"):
            with self.store.tx():
                if t["status"] == "waiting":
                    self.update(t["id"], status="cancelled_halt", exit_ts=now_ms, reason=why)
                    continue
                if self._exit(t, now_ms, status, self._latest_price(t, marks, prefer_marks), why):
                    closed += 1
        if self.live:  # a stop that may still rest for a trade that is closed already
            for t in self.trades(STOP_CLEANUP):
                self._cancel_stop(t)
        return closed

    def _latest_price(self, t, marks, prefer_marks):
        coin = t["coin"]
        if prefer_marks and marks.get(coin):
            return marks[coin]
        try:
            return float(self.market.mids()[coin])
        except Exception:  # noqa: BLE001 - the last candle's close is the next best price
            return marks.get(coin) or t["entry_px"]


# ---- what the commands call


def run_once(cfg, store, notifier=None, market=None, clock=time.time, practice=None, sleep=time.sleep):
    """``ict run``. The market is mainnet's public data unless one is given (tests); it is built inside the run, so
    an exchange that cannot be reached counts as a failure like any other."""
    if not cfg.ict.enabled:
        return {"status": "disabled"}
    return IctBook(cfg, store, market, notifier, clock, market_factory=lambda: mainnet_market(),
                   practice=practice, sleep=sleep).run()


def flatten(cfg, store, reason, market=None, clock=time.time, notifier=None, practice=None, sleep=time.sleep):
    """Close the ICT book's open trades and drop its waiting ones (the daily ``flatten`` calls this, and
    ``ict close``, which ``ict disable`` runs first). Returns how many open trades were closed."""
    if not unfinished(cfg, store, waiting=True):
        return 0
    book = IctBook(cfg, store, market or mainnet_market(), notifier, clock, practice=practice, sleep=sleep)
    return book.close_everything("flattened", f"flatten: {reason}")


def still_open(cfg, store):
    """How many of the ICT book's trades are still open (a close on the practice exchange that failed leaves one)."""
    return store.db.execute("SELECT COUNT(*) FROM ict_trades WHERE mode=? AND network=? AND status='open'",
                            (cfg.ict.mode, cfg.ict.network)).fetchone()[0]


def unfinished(cfg, store, waiting=False, any_live=False):
    """How many of the ICT book's trades still need the practice exchange: open ones, and closed ones whose safety stop
    may still rest there (and, with ``waiting``, trades waiting for their entry). ``any_live`` looks at every
    practice-exchange trade ever recorded, whatever the book's present settings."""
    where = f"(status='open' OR ({STOP_CLEANUP}))" if not waiting else f"(status IN ('waiting','open') OR ({STOP_CLEANUP}))"
    if any_live:
        return store.db.execute(f"SELECT COUNT(*) FROM ict_trades WHERE mode='live' AND {where}").fetchone()[0]
    return store.db.execute(f"SELECT COUNT(*) FROM ict_trades WHERE mode=? AND network=? AND {where}",
                            (cfg.ict.mode, cfg.ict.network)).fetchone()[0]


# ---- numbers for status, the page and the weekly report (any sqlite connection, read-only is enough)


def stats(rows):
    """Wins, losses, average R, net USDC and fees of closed trades (rows with the ict_trades columns)."""
    closed = [r for r in rows if r["entry_ts"] is not None and r["exit_ts"] is not None and r["pnl_usdc"] is not None]
    wins = [r for r in closed if r["pnl_usdc"] > 0]
    rs = [r["r_result"] for r in closed if r["r_result"] is not None]
    return {"trades": len(closed), "wins": len(wins), "losses": len(closed) - len(wins),
            "average_r": sum(rs) / len(rs) if rs else None,
            "net_usdc": sum(r["pnl_usdc"] for r in closed),
            "fees_usdc": sum((r["entry_fee"] or 0.0) + (r["exit_fee"] or 0.0) for r in closed)}


def practice_stats(rows):
    """What the practice exchange recorded for the trades it took: trades closed there with the exchange's own
    fills, fees and funding counted, the net result after both, and the entries it did not fill."""
    done = [r for r in rows if r.get("practice_pnl_usdc") is not None]
    return {"trades": len(done), "net_usdc": sum(r["practice_pnl_usdc"] for r in done),
            "fees_usdc": sum((r["practice_entry_fee"] or 0.0) + (r["practice_exit_fee"] or 0.0) for r in done),
            "funding_usdc": sum(r["practice_funding"] or 0.0 for r in done),
            "waiting_for_records": sum(1 for r in rows if r["status"] in CLOSED and r.get("practice_entry_size")
                                       and r.get("practice_synced") == 0 and not (r.get("practice_open") or 0)),
            "not_entered": sum(1 for r in rows if r["status"] == "not_entered")}


def verdict(rows):
    """From 30 closed trades, the plain answer to whether the average result after costs is above zero; None before."""
    s = stats(rows)
    if s["trades"] < MIN_TRADES_FOR_VERDICT or s["average_r"] is None:
        return None
    return s["average_r"] > 0


def view(db, mode, network):
    """Everything the page and the report show of the book, from the records alone: None when it has none."""
    try:
        rows = [dict(r) for r in db.execute("SELECT * FROM ict_trades WHERE mode=? AND network=? ORDER BY shift_ts, id",
                                            (mode, network))]
        st = db.execute("SELECT value FROM ict_state WHERE mode=? AND network=? AND name='start'",
                        (mode, network)).fetchone()
        equity = [dict(r) for r in db.execute("SELECT day, money, equity FROM ict_equity WHERE mode=? AND network=? "
                                              "ORDER BY day", (mode, network))]
    except Exception:  # noqa: BLE001 - records from before the ICT test existed have no such tables
        return None
    start = json.loads(st["value"]) if st else None
    if start is None:
        return None
    entered = [r for r in rows if r["entry_ts"] is not None]
    money = start["money"] + sum(r["pnl_usdc"] or 0.0 for r in entered
                                 if r["exit_ts"] is not None and r["id"] > start.get("since_id", 0))
    return {"start": start, "money": money, "rows": rows, "open": [r for r in rows if r["status"] == "open"],
            "waiting": [r for r in rows if r["status"] == "waiting"],
            "closed": [r for r in entered if r["exit_ts"] is not None], "equity": equity,
            "totals": stats(rows), "verdict": verdict(rows), "practice": practice_stats(rows)}


def status_block(cfg, store):
    """The ``ict`` block of ``status``: from the records only."""
    ict_cfg = cfg.ict
    out = {"enabled": ict_cfg.enabled, "mode": ict_cfg.mode, "network": ict_cfg.network,
           "capital_usdc": ict_cfg.capital_usdc, "halted": None}
    if cfg.ict_halt_path.exists():
        out["halted"] = cfg.ict_halt_path.read_text(encoding="utf-8").strip()
    v = view(store.db, ict_cfg.mode, ict_cfg.network)
    if v is None:
        return {**out, "money": ict_cfg.capital_usdc, "open_trades": [], "todays_trades": 0, "totals": stats([]),
                **({"practice": practice_stats([]), "practice_note": DRIFT_SENTENCE} if ict_cfg.mode == "live" else {})}
    today = ict.ny_date(int(time.time() * 1000))
    todays = [r for r in v["rows"] if r["entry_ts"] is not None and ict.ny_date(r["entry_ts"]) == today]
    return {**out, "money": round(v["money"], 2), "starting_money": v["start"]["money"],
            "open_trades": [{"coin": r["coin"], "side": r["side"], "entry": r["entry_px"], "stop": r["stop"],
                             "target": r["target"], "size": r["size"],
                             **({"practice_entry": r["practice_entry_px"], "practice_size": r["practice_open"],
                                 "safety_stop": r["stop_px"], "safety_stop_state": r["stop_state"]}
                                if ict_cfg.mode == "live" else {})} for r in v["open"]],
            "waiting_setups": len(v["waiting"]), "todays_trades": len(todays), "totals": v["totals"],
            **({"practice": v["practice"], "practice_note": DRIFT_SENTENCE} if ict_cfg.mode == "live" else {})}
