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


class IctBook:
    def __init__(self, cfg, store, market, notifier=None, clock=time.time, archive=None):
        self.cfg, self.store, self.market, self.clock = cfg, store, market, clock
        self.key = (cfg.ict.mode, cfg.ict.network)
        self.archive = archive or CandleArchive(cfg.state_dir)
        self.notifier = notifier or Notifier(replace(cfg, mode="paper", network=cfg.ict.network), store, clock)
        self._books = {}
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

    def start(self, now_ms):
        """The book's starting money and moment, written at its first run (and rewritten, before it has ever
        traded, if the capital setting changed)."""
        st = self.get("start")
        capital = float(self.cfg.ict.capital_usdc)
        if st is None or (st["money"] != capital and not self.trades()):
            st = {"ts_ms": now_ms, "money": capital, "day": utc_day(now_ms)}
            self.put("start", st)
        return st

    def money(self):
        """The book's money: its starting money plus the net result of every closed trade."""
        st = self.get("start") or {"money": float(self.cfg.ict.capital_usdc)}
        row = self.store.db.execute(
            "SELECT COALESCE(SUM(pnl_usdc), 0) AS p FROM ict_trades WHERE mode=? AND network=? AND exit_ts IS NOT NULL "
            "AND entry_ts IS NOT NULL", self.key).fetchone()
        return st["money"] + row["p"]

    def instrument(self, coin):
        if self._insts is None:
            self._insts = self.market.instruments()
        return self._insts[(coin, "perp")]

    # ---- the run

    def run(self):
        """One minute's work. Returns what it did; a run that fails is counted, and the 15th failure in a row
        sends the one alert."""
        from . import bot  # not at the top: bot imports the page, which imports this module

        now_ms = ms_now(self.clock)
        if not self.cfg.ict.enabled:
            return {"status": "disabled"}
        if bot.halted(self.cfg):
            return {"status": "halted", "note": "the HALT file is there"}
        if self.cfg.ict_halt_path.exists():
            return {"status": "halted", "note": self.cfg.ict_halt_path.read_text(encoding="utf-8").strip()}
        with bot.trading_lock(self.cfg, wait=False) as got:
            if not got:
                return {"status": "skipped", "note": "another job is trading; the next minute catches up"}
            try:
                out = self._run(now_ms)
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

    def _run(self, now_ms):
        start = self.start(now_ms)
        new = self._find_new_setups(now_ms, start)
        walked = self._walk(now_ms)
        out = {"status": "ok", "new_setups": new, "steps": walked}
        out.update(self._equity(now_ms, start))
        return out

    # ---- 15-minute candles and setups

    def _find_new_setups(self, now_ms, start):
        new = 0
        for coin in COINS:
            inst = self.instrument(coin)
            last = self.archive.last_open(coin)
            first = last + ict.INTERVAL_MS if last is not None else now_ms - LOOKBACK_MS
            fetched = self.market.intraday_candles(inst, "15m", first, now_ms)
            self.archive.append(coin, [c for c in fetched if c.t + ict.INTERVAL_MS <= now_ms])
            bars = self.archive.read(coin, now_ms - LOOKBACK_MS, now_ms)
            for s in ict.find_setups(coin, bars, now_ms):
                if s.shift_ts + ict.INTERVAL_MS < start["ts_ms"]:
                    continue  # it came before the book existed
                new += self._add_setup(s)
        return new

    def _add_setup(self, s):
        cur = self.store.db.execute(
            "INSERT OR IGNORE INTO ict_trades(mode, network, coin, side, variant, sweep_ts, shift_ts, level, entry, "
            "stop, target, entry_until_ts, session_end_ts, fvg_low, fvg_high, ny_day, status, walked_to, created_at, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*self.key, s.coin, s.side, s.variant, s.sweep_ts, s.shift_ts, s.level, s.entry, s.stop, s.target,
             s.entry_until_ts, s.session_end_ts, s.fvg[0] if s.fvg else None, s.fvg[1] if s.fvg else None,
             ict.ny_date(s.shift_ts).isoformat(), "waiting", s.shift_ts + ict.INTERVAL_MS, time.time(), time.time()))
        return cur.rowcount

    # ---- walking the setups over 1-minute candles

    def _walk(self, now_ms):
        steps = 0
        marks = self.get("marks", {}) or {}
        for coin in COINS:
            active = self.trades("status IN ('waiting','open') AND coin=?", (coin,))
            if not active:
                continue
            first = min(t["walked_to"] for t in active)
            minutes = [c for c in self.market.intraday_candles(self.instrument(coin), "1m", first, now_ms)
                       if c.t + MINUTE_MS <= now_ms]
            stuck = set()  # a trade whose order could not be sent waits where it is: later minutes never jump ahead
            for c in minutes:
                for t in self.trades("status IN ('waiting','open') AND coin=? AND walked_to<=?", (coin, c.t)):
                    if t["id"] in stuck:
                        continue
                    with self.store.tx():
                        if self._step(t, c):
                            self.update(t["id"], walked_to=c.t + MINUTE_MS)
                            steps += 1
                        else:
                            stuck.add(t["id"])
                marks[coin] = c.close
        self.put("marks", marks)
        return steps

    def _step(self, t, c):
        """Walk trade ``t`` over one 1-minute candle. False when an order could not be sent (the candle is tried
        again next minute); True when the candle is done."""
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
            return self._exit(t, c.t, "lost", t["stop"], "stop")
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
        if inst.coin not in self._books:
            self._books[inst.coin] = self.market.l2_book(inst)
        return self._books[inst.coin]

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

    def _equity(self, now_ms, start):
        money = self.money()
        marks = self.get("marks", {}) or {}
        unrealized = 0.0
        for t in self.trades("status='open'"):
            mark = marks.get(t["coin"], t["entry_px"])
            unrealized += (1.0 if t["side"] == "long" else -1.0) * (mark - t["entry_px"]) * t["size"] - t["entry_fee"]
        equity = money + unrealized
        self.store.db.execute(
            "INSERT INTO ict_equity(mode, network, day, money, equity) VALUES (?,?,?,?,?) "
            "ON CONFLICT(mode, network, day) DO UPDATE SET money=excluded.money, equity=excluded.equity",
            (*self.key, utc_day(now_ms), money, equity))
        out = {"money": round(money, 2), "equity": round(equity, 2)}
        floor = (1 - self.cfg.limits.drawdown_halt) * start["money"]
        if equity < floor:
            self._halt_for_loss(now_ms, equity, floor, start["money"])
            out["status"] = "halted"
        return out

    def _halt_for_loss(self, now_ms, equity, floor, start_money):
        reason = (f"{utc_day(now_ms)} the ICT test fell to {equity:.2f} USDC, below {floor:.2f} "
                  f"({self.cfg.limits.drawdown_halt:.0%} under its start of {start_money:.2f})")
        self.cfg.state_path.mkdir(parents=True, exist_ok=True)
        if not self.cfg.ict_halt_path.exists():
            self.cfg.ict_halt_path.write_text(reason + "\n", encoding="utf-8")
        self.close_everything("halted", "the ICT test halted after its loss", now_ms)
        self.notifier.alert(
            "ict-drawdown", f"the ICT test stopped after a {self.cfg.limits.drawdown_halt:.0%} loss",
            f"Its play money fell to {equity:.2f} USDC from {start_money:.2f}; its trades are closed and it trades "
            "nothing more. The daily strategy is not affected.",
            "Decide whether the ICT test should start again; it stays off until you switch it on again.",
            window_hours=24 * 30)

    def close_everything(self, status, why, now_ms=None):
        """Close every open trade at its coin's latest price and drop every waiting one. Used by flatten and the
        25% halt. Returns how many trades were closed."""
        now_ms = now_ms or ms_now(self.clock)
        marks = self.get("marks", {}) or {}
        closed = 0
        for t in self.trades("status IN ('waiting','open')"):
            with self.store.tx():
                if t["status"] == "waiting":
                    self.update(t["id"], status="cancelled_halt", exit_ts=now_ms, reason=why)
                    continue
                ref = self._latest_price(t["coin"], marks)
                if self._exit(t, now_ms, status, ref, why):
                    closed += 1
        return closed

    def _latest_price(self, coin, marks):
        try:
            return float(self.market.mids()[coin])
        except Exception:  # noqa: BLE001 - the last candle's close is the next best price
            return marks.get(coin) or self.trades("coin=? AND status='open'", (coin,))[0]["entry_px"]


# ---- what the commands call


def run_once(cfg, store, notifier=None, market=None, clock=time.time):
    """``ict run``. The market is mainnet's public data unless one is given (tests)."""
    if not cfg.ict.enabled:
        return {"status": "disabled"}
    return IctBook(cfg, store, market or mainnet_market(), notifier, clock).run()


def flatten(cfg, store, reason, market=None, clock=time.time, notifier=None):
    """Close the ICT book's open trades (the daily ``flatten`` calls this). Returns how many were closed."""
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
    money = start["money"] + sum(r["pnl_usdc"] or 0.0 for r in entered if r["exit_ts"] is not None)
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
