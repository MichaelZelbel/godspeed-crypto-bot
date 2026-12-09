"""The ICT book: a second, separate book that trades the ICT setup (ict.py) on paper, once a minute.

``godspeed-crypto-bot ict run`` is the whole book. Each run, for BTC and ETH, always on MAINNET candles and books
whatever network the daily book uses:

1. reads the 15-minute candles that closed since the last run, keeps them in the candle archive (candles.py) and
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

Orders go through ONE place, ``IctBook.send_order``. Paper mode simulates the fill against the mainnet order book
with the paper account's own book walk (``venue.simulated.walk_levels``) and its taker fee. A later version that
trades the practice exchange adds its signed order to that method and nothing else changes.

Paper fills, in words: the trade happens at the setup's price (entry, stop, target, or the candle's open at the
session end), moved against the trader by what walking the order book for the order's size costs relative to the
mid price, with the taker fee on top. It is the same on a catch-up as on time, because it does not depend on
where the price is now.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from . import ict
from .candles import CandleArchive
from .ledger import DEFAULT_SLIPPAGE, MODEL_SLIPPAGE
from .notify import Notifier
from .venue.simulated import FEES, walk_levels

log = logging.getLogger(__name__)

COINS = ("BTC", "ETH")
MINUTE_MS = 60_000
GAP_MS = 5 * MINUTE_MS  # a hole this long in the 1-minute candles is a stretch the exchange no longer has
LOOKBACK_MS = 4 * 24 * 3_600_000  # 15-minute candles read for the setups: the previous day, today, the swing look-back
FAILURES_BEFORE_ALERT = 15
MIN_TRADES_FOR_VERDICT = 30
CLOSED = ("won", "lost", "session_end", "flattened", "halted")  # trades that were entered and are over
DROPPED = ("cancelled_stop_first", "cancelled_target_first", "expired", "refused", "cancelled_halt")
ACTIVE = ("waiting", "open")

STATUS_WORDS = {
    "waiting": "waiting for its entry price", "open": "open", "won": "reached its target", "lost": "hit its stop",
    "session_end": "closed at the end of the session", "flattened": "closed by hand (flatten)",
    "halted": "closed when the test halted", "cancelled_stop_first": "dropped: the stop came before the entry",
    "cancelled_target_first": "dropped: the target came before the entry", "expired": "dropped: the entry window ended",
    "refused": "dropped: a daily limit said no", "cancelled_halt": "dropped: the test was halted",
}


@dataclass
class Fill:
    """What one order did: the price, the size, the fee in USDC, and the details kept with the trade."""

    px: float
    size: float
    fee: float
    detail: dict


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

    setups: list  # every setup the 15-minute candles show (the book decides which are new)
    m1: dict  # coin -> closed 1-minute candles from where the coin's unfinished setups were last walked
    gaps: dict  # coin -> 15-minute candles over a stretch the exchange no longer has 1-minute candles for
    books: dict  # coin -> (bids, asks)


class IctBook:
    def __init__(self, cfg, store, market=None, notifier=None, clock=time.time, archive=None,
                 market_factory=None):
        self.cfg, self.store, self.market, self.clock = cfg, store, market, clock
        self.market_factory = market_factory or (lambda: mainnet_market())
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
        if st is None or (st["money"] != capital and not self.trades()):
            st = {"ts_ms": now_ms, "money": capital, "day": utc_day(now_ms), "since_id": 0}
            self.put("start", st)
        return st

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
            return {"status": "halted", "note": "the HALT file is there"}
        stopped = self.cfg.ict_halt_path.exists() and not self.cfg.ict_restart_path.exists()
        if stopped and not self.trades("status IN ('waiting','open')"):
            return {"status": "halted", "note": self.cfg.ict_halt_path.read_text(encoding="utf-8").strip()}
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
        start = self.get("start")
        start_ts = start["ts_ms"] if start else now_ms
        setups, m1, gaps = [], {}, {}
        books = {coin: self.market.l2_book(self.instrument(coin)) for coin in COINS}
        if books_only:
            return Fetched([], m1, gaps, books)
        known = {(t["coin"], t["side"], t["variant"], t["shift_ts"]) for t in self.trades()}
        for coin in COINS:
            inst = self.instrument(coin)
            last = self.archive.last_open(coin)
            first = last + ict.INTERVAL_MS if last is not None else now_ms - LOOKBACK_MS
            fetched = self.market.intraday_candles(inst, "15m", first, now_ms)
            self.archive.append(coin, [c for c in fetched if c.t + ict.INTERVAL_MS <= now_ms])
            bars = self.archive.read(coin, now_ms - LOOKBACK_MS, now_ms)
            found = ict.find_setups(coin, bars, now_ms)
            setups += found
            walked = [t["walked_to"] for t in self.trades("status IN ('waiting','open') AND coin=?", (coin,))]
            walked += [s.shift_ts + ict.INTERVAL_MS for s in found
                       if (s.coin, s.side, s.variant, s.shift_ts) not in known
                       and s.shift_ts + ict.INTERVAL_MS >= start_ts]
            if not walked:
                continue
            need = min(walked)
            minutes = [c for c in self.market.intraday_candles(inst, "1m", need, now_ms) if c.t + MINUTE_MS <= now_ms]
            m1[coin] = minutes
            reached = minutes[0].t if minutes else (now_ms // MINUTE_MS) * MINUTE_MS
            if reached - need > GAP_MS:
                # the exchange keeps only its latest 5,000 candles: the stretch before them is walked over the
                # 15-minute candles, the worst case first (see _step)
                lo = -(-need // ict.INTERVAL_MS) * ict.INTERVAL_MS
                gaps[coin] = [b for b in self.archive.read(coin, lo, reached) if b.t + ict.INTERVAL_MS <= reached]
                log.warning("ICT test: no 1-minute candles from %s to %s; walked over 15-minute candles", need, reached)
        return Fetched(setups, m1, gaps, books)

    def _run(self, now_ms, data):
        self.books = data.books
        self._restart(now_ms)
        start = self.start(now_ms)
        new = sum(self._add_setup(s) for s in data.setups if s.shift_ts + ict.INTERVAL_MS >= start["ts_ms"])
        out = {"status": "ok", "new_setups": new}
        out["steps"], halted = self._walk(data)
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
             ict.ny_date(s.shift_ts).isoformat(), "waiting", s.shift_ts + ict.INTERVAL_MS, time.time(), time.time()))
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
            items += [(c.t, i, coin, c, ict.INTERVAL_MS) for c in data.gaps.get(coin, [])]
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
        """Walk trade ``t`` over one candle (1 or 15 minutes). False when an order could not be sent (the candle is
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
        day = ict.ny_date(ms)
        return [ict.DayTrade(t["coin"], t["status"] == "open", t["pnl_usdc"] or 0.0)
                for t in self.trades("entry_ts IS NOT NULL AND entry_ts>=?", (ms - 2 * 86_400_000,))
                if ict.ny_date(t["entry_ts"]) == day]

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
        fill = self.send_order(t, inst, is_buy=t["side"] == "long", size=size, ref_px=t["entry"], purpose="entry",
                               ts_ms=c.t)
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

        Paper: the order is simulated against the mainnet order book and costs the taker fee. The practice-exchange
        version (a later ticket) signs and sends the order here when ``cfg.ict.mode`` is live, and returns what the
        exchange filled; nothing else in this module changes."""
        return self._paper_fill(t, inst, is_buy, size, ref_px, purpose, ts_ms)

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


def run_once(cfg, store, notifier=None, market=None, clock=time.time):
    """``ict run``. The market is mainnet's public data unless one is given (tests); it is built inside the run, so
    an exchange that cannot be reached counts as a failure like any other."""
    if not cfg.ict.enabled:
        return {"status": "disabled"}
    return IctBook(cfg, store, market, notifier, clock, market_factory=lambda: mainnet_market()).run()


def flatten(cfg, store, reason, market=None, clock=time.time, notifier=None):
    """Close the ICT book's open trades and drop its waiting ones (the daily ``flatten`` calls this, and
    ``ict close``, which ``ict disable`` runs first). Returns how many open trades were closed."""
    if not store.db.execute("SELECT 1 FROM ict_trades WHERE mode=? AND network=? AND status IN ('waiting','open') "
                            "LIMIT 1", (cfg.ict.mode, cfg.ict.network)).fetchone():
        return 0
    book = IctBook(cfg, store, market or mainnet_market(), notifier, clock)
    return book.close_everything("flattened", f"flatten: {reason}")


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
            "totals": stats(rows), "verdict": verdict(rows)}


def status_block(cfg, store):
    """The ``ict`` block of ``status``: from the records only."""
    ict_cfg = cfg.ict
    out = {"enabled": ict_cfg.enabled, "mode": ict_cfg.mode, "network": ict_cfg.network,
           "capital_usdc": ict_cfg.capital_usdc, "halted": None}
    if cfg.ict_halt_path.exists():
        out["halted"] = cfg.ict_halt_path.read_text(encoding="utf-8").strip()
    v = view(store.db, ict_cfg.mode, ict_cfg.network)
    if v is None:
        return {**out, "money": ict_cfg.capital_usdc, "open_trades": [], "todays_trades": 0, "totals": stats([])}
    today = ict.ny_date(int(time.time() * 1000))
    todays = [r for r in v["rows"] if r["entry_ts"] is not None and ict.ny_date(r["entry_ts"]) == today]
    return {**out, "money": round(v["money"], 2), "starting_money": v["start"]["money"],
            "open_trades": [{"coin": r["coin"], "side": r["side"], "entry": r["entry_px"], "stop": r["stop"],
                             "target": r["target"], "size": r["size"]} for r in v["open"]],
            "waiting_setups": len(v["waiting"]), "todays_trades": len(todays), "totals": v["totals"]}
