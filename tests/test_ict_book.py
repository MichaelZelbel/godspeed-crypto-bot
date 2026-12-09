"""The ICT book on a fake market and a fake clock: a trade from setup to its end, the ways a setup is dropped, a
missed stretch, HALT, flatten, the 25% fall, 15 failures in a row, what status, the page and the weekly report show,
the refusal of real money, and the installer's and uninstall's handling of its two units.

The candles are the textbook long and short of tests/test_ict.py (a Wednesday in winter, New York = UTC-5): the shift
candle closes at 04:45 New York, the long's entry is 1004.5, its stop 998.5005 and its target 1016.499; the fake
book's mid price is the "flat" price, with a deep book 0.01% each side, so a fill costs 1 basis point against the
setup's price plus the taker fee.
"""

import json
import re
import shutil
import subprocess
from argparse import Namespace
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from godspeed_crypto_bot import (
    bot,
    cli,
    config,
    configure,
    ict_book,
    notify,
    page,
    records,
    report,
    uninstall,
)
from godspeed_crypto_bot.ict import BOOK_INTERVAL_MS as INTERVAL_MS
from godspeed_crypto_bot.ict import CANDLE_MS
from godspeed_crypto_bot.names import NAME
from godspeed_crypto_bot.venue.base import IntradayCandle, MarketData
from tests.conftest import INSTRUMENTS, Calls
from tests.test_ict import LONG, WED, build, five_minute, mirrored, ny_ms

ROOT = Path(__file__).resolve().parent.parent
MINUTE = 60_000


def at(hh, mm):
    return ny_ms(WED, hh, mm)


class Clock:
    now_ms = 0

    def __call__(self):
        return self.now_ms / 1000


class IctMarket(MarketData):
    """BTC (and, when given, ETH) candles: the 5-minute bars given, and 1-minute candles flat at ``flat`` except
    where scripted. As Hyperliquid's candleSnapshot does, it serves only the latest ``cap`` candles of an interval
    (5,000) and up to the clock's now, the running candle included. ``held`` says whether the trading lock is held
    (the book must not read the exchange while it is)."""

    network = "mainnet"

    def __init__(self, clock, bars, flat=1010.0, minutes=None, eth_bars=None, eth_minutes=None, cap=5000):
        self.clock, self.flat, self.cap = clock, flat, cap
        self.data = {"BTC": (bars, minutes or {}), "ETH": (eth_bars or [], eth_minutes or {})}
        self.bars, self.minutes = bars, minutes or {}
        self.calls, self.fail, self.locked = [], False, lambda: False
        self.read_while_locked = []

    def instruments(self):
        return dict(INSTRUMENTS)

    def intraday_candles(self, inst, interval, start_ms, end_ms):
        self.calls.append((inst.coin, interval, start_ms, end_ms))
        if self.locked():
            self.read_while_locked.append((inst.coin, interval))
        if self.fail:
            raise ConnectionError("the exchange is not answering")
        bars, minutes = self.data[inst.coin]
        last = min(end_ms, self.clock.now_ms)
        if interval == "5m":
            out = [IntradayCandle(b.t, b.t + INTERVAL_MS - 1, b.open, b.high, b.low, b.close)
                   for b in bars if b.t <= self.clock.now_ms]
        elif not bars:
            return []
        else:
            out, t = [], (self.clock.now_ms // MINUTE) * MINUTE - (self.cap - 1) * MINUTE
            while t <= self.clock.now_ms:
                o, h, lo, c = minutes.get(t, (self.flat,) * 4)
                out.append(IntradayCandle(t, t + MINUTE - 1, o, h, lo, c))
                t += MINUTE
        out = out[-(self.cap if interval == "1m" else 5000):]  # only the latest candles exist, whatever range is asked
        return [c for c in out if start_ms <= c.t <= last]

    def l2_book(self, inst):
        m = self.flat
        return ([(m * (1 - 0.0001 * k), 1e9) for k in range(1, 6)], [(m * (1 + 0.0001 * k), 1e9) for k in range(1, 6)])

    def mids(self):
        return {"BTC": self.flat, "ETH": self.flat}

    def daily_candles(self, inst, start, end):
        return []

    def funding_history(self, coin, start_ms, end_ms):
        return []

    def perp_marks(self):
        return {"BTC": self.flat}


class Rig:
    """One ICT book with its own folders, records, market and clock."""

    def __init__(self, root, overrides=None, n=44, flat=1010.0, minutes=None, short=False, eth_minutes=None, cap=5000):
        root.mkdir(parents=True, exist_ok=True)
        self.cfg = config.Config(state_dir=str(root / "state"), relay_dir=str(root / "relay"),
                                 confirm_dir=str(root)).validate()
        self.cfg.ict.enabled = True
        self.store = records.Store(self.cfg.db_path, self.cfg.mode, self.cfg.network)
        self.clock = Clock()
        scenario = mirrored(overrides or LONG) if short else (overrides or LONG)
        bars, _ = build(WED, five_minute(scenario), n=n * 3, step=INTERVAL_MS)
        self.market = IctMarket(self.clock, bars, flat, minutes, bars if eth_minutes is not None else None,
                                eth_minutes, cap)
        self.factory = lambda: self.market
        self.calls = Calls(self.cfg)
        self.last = None

    def book(self):
        return ict_book.IctBook(self.cfg, self.store, None, notify.Notifier(self.cfg, self.store), self.clock,
                                market_factory=lambda: self.factory())

    def run(self, hh, mm, sec=30):
        self.clock.now_ms = at(hh, mm) + sec * 1000
        self.last = self.book().run()
        return self.last

    def rows(self):
        return [dict(r) for r in self.store.db.execute("SELECT * FROM ict_trades ORDER BY id")]

    def key(self):
        keep = ("status", "entry_ts", "entry_px", "size", "exit_ts", "exit_px", "pnl_usdc", "r_result", "walked_to")
        return [{k: r[k] for k in keep} for r in self.rows()]


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path / "rig")
    yield r
    r.store.close()


def make(tmp_path, name="rig", **kw):
    return Rig(tmp_path / name, **kw)


FILL = {at(4, 50): (1006, 1006, 1004, 1005)}  # reaches the long's entry 1004.5, stays between its stop and target
TARGET = {at(5, 10): (1010, 1017, 1010, 1016)}  # reaches the long's target 1016.499


def start_and_find(r):
    r.run(4, 44)  # the book starts before the shift candle closes
    r.run(4, 46)


# ---------------------------------------------------------------------------------------------
# A trade from setup to its end


def test_a_long_goes_from_setup_to_the_target(tmp_path):
    r = make(tmp_path, minutes={**FILL, **TARGET})
    r.run(4, 44)
    assert r.rows() == []
    r.run(4, 46)
    [t] = r.rows()
    assert (t["status"], t["coin"], t["side"], t["variant"]) == ("waiting", "BTC", "long", "ict")
    assert t["entry"] == 1004.5 and t["stop"] == pytest.approx(998.50050) and t["fvg_low"] == 1004
    r.run(4, 51)
    [t] = r.rows()
    assert t["status"] == "open" and t["entry_ts"] == at(4, 50)
    assert t["entry_px"] == pytest.approx(1004.5 * 1.0001)  # the setup's price, one basis point of book against it
    risk_per_unit = 1004.5 - 998.5005
    assert t["size"] == pytest.approx(1000 * 0.01 / risk_per_unit, abs=1e-4)  # 1% of the money on the stop
    assert t["entry_fee"] == pytest.approx(t["size"] * t["entry_px"] * 4.5e-4)
    r.run(5, 11)
    [t] = r.rows()
    assert t["status"] == "won" and t["exit_ts"] == at(5, 10)
    assert t["exit_px"] == pytest.approx(t["target"] * 0.9999)
    assert 1.6 < t["r_result"] < 2.0 and t["pnl_usdc"] > 0  # two R, less what the fills and fees cost
    assert r.store.db.execute("SELECT money FROM ict_equity").fetchone()["money"] == pytest.approx(1000 + t["pnl_usdc"])
    detail = json.loads(t["venue_entry"])
    assert detail["venue"] == "paper" and detail["decided_on"] == "mainnet"


def test_a_short_goes_from_setup_to_the_stop(tmp_path):
    shorts = {at(4, 50): (1004, 1006, 1004, 1005), at(5, 0): (1010, 1012, 1010, 1011)}
    r = make(tmp_path, short=True, flat=1000.0, minutes=shorts)
    start_and_find(r)
    assert [t["side"] for t in r.rows()] == ["short"]
    r.run(4, 51)
    assert r.rows()[0]["status"] == "open" and r.rows()[0]["entry_px"] == pytest.approx(1005.5 * 0.9999)
    r.run(5, 1)
    [t] = r.rows()
    assert t["status"] == "lost" and t["exit_ts"] == at(5, 0)
    assert t["exit_px"] == pytest.approx(t["stop"] * 1.0001)
    assert t["r_result"] < -1.0 and t["pnl_usdc"] < 0  # a full R lost, and the costs on top


def test_a_setup_is_dropped_when_the_stop_or_the_target_comes_first_or_the_window_ends(tmp_path):
    cases = {
        "stop": ({at(4, 50): (998, 999, 997, 998)}, "cancelled_stop_first"),
        "target": ({at(4, 50): (1017, 1018, 1016, 1017)}, "cancelled_target_first"),
        "window": ({}, "expired"),
    }
    for name, (minutes, status) in cases.items():
        r = make(tmp_path, name, minutes=minutes)
        start_and_find(r)
        r.run(5, 50)
        [t] = r.rows()
        assert t["status"] == status and t["size"] is None and t["entry_px"] is None, name
        assert r.book().money() == 1000.0, name
        r.store.close()


def test_a_trade_still_open_at_the_end_of_the_session_is_closed_then(tmp_path):
    r = make(tmp_path, n=70, minutes=FILL)
    start_and_find(r)
    r.run(4, 51)
    assert r.rows()[0]["status"] == "open"
    r.run(16, 1)
    [t] = r.rows()
    assert t["status"] == "session_end" and t["exit_ts"] == at(16, 0)
    assert t["exit_px"] == pytest.approx(1010 * 0.9999) and t["pnl_usdc"] > 0


def test_filled_and_stopped_in_one_minute_is_a_loss(tmp_path):
    r = make(tmp_path, minutes={at(4, 50): (1006, 1006, 990, 1000)})
    start_and_find(r)
    r.run(4, 51)
    [t] = r.rows()
    assert t["status"] == "lost" and t["entry_ts"] == t["exit_ts"] == at(4, 50)


def test_a_stretch_that_was_missed_is_caught_up_in_order_with_one_entry_and_no_skipped_stop(tmp_path):
    # in: 04:50; the stop is reached at 04:55; the target at 05:00. The stop came first, so it is a loss.
    script = {**FILL, at(4, 55): (1000, 1001, 998, 1000), at(5, 0): (1010, 1017, 1010, 1016)}
    every = make(tmp_path, "every", minutes=script)
    r = make(tmp_path, "missed", minutes=script)
    for rr in (every, r):
        rr.run(4, 44)
        rr.run(4, 46)
    for minute in range(47, 66):
        every.run(4 + minute // 60, minute % 60)
    r.run(5, 6)  # nothing ran for 20 minutes
    for rr in (every, r):
        rr.run(5, 6)
    assert len(r.rows()) == 1 and r.rows()[0]["status"] == "lost" and r.rows()[0]["exit_ts"] == at(4, 55)
    assert r.key() == every.key()  # the same trade, to the cent, as if every minute had run
    before = r.key()
    for hh, mm in ((5, 7), (5, 8)):  # a restart, runs again: nothing is done twice
        r.run(hh, mm)
    assert r.key() == before and len(r.rows()) == 1
    for rr in (every, r):
        rr.store.close()


def test_the_book_fetches_archives_and_decides_on_5_minute_candles(tmp_path):
    r = make(tmp_path, minutes=FILL)
    start_and_find(r)
    assert {c[1] for c in r.market.calls} == {"5m", "1m"}  # setups from 5-minute candles, entry and exit on 1 minute
    assert not any(c[1] == "15m" for c in r.market.calls)
    from godspeed_crypto_bot.candles import CandleArchive

    archive = CandleArchive(r.cfg.state_dir)
    five = archive.read("BTC", interval="5m")
    assert five and all(b.t % CANDLE_MS["5m"] == 0 for b in five)
    assert archive.read("BTC", interval="15m") == [] and archive.read("BTC", interval="1m") == []
    [t] = r.rows()
    assert t["shift_ts"] == at(4, 40) and t["entry_until_ts"] == at(4, 45) + 3_600_000  # 12 five-minute candles


def _as_fifteen_minute_setup(r, status):
    """Make the one row look as the 15-minute rule left it: its shift candle closes 15 minutes after it opened."""
    r.store.db.execute("UPDATE ict_trades SET entry_until_ts=shift_ts+?, walked_to=shift_ts+? WHERE status=?",
                       (CANDLE_MS["15m"] + 3_600_000, CANDLE_MS["15m"], status))


def test_a_waiting_15_minute_setup_in_the_records_expires_by_its_own_window_without_an_order(tmp_path):
    late_fill = {at(4, 56): (1006, 1006, 1004, 1005)}  # the price reaches the entry at 04:56, inside the old window
    r = make(tmp_path, minutes=late_fill)
    start_and_find(r)
    assert r.rows()[0]["status"] == "waiting"
    _as_fifteen_minute_setup(r, "waiting")
    r.run(4, 57)
    r.run(5, 30)
    [t] = r.rows()
    assert t["status"] == "waiting" and t["entry_px"] is None and t["size"] is None  # still inside its window
    r.run(6, 0)
    [t] = r.rows()
    assert t["status"] == "expired" and t["exit_ts"] == t["shift_ts"] + CANDLE_MS["15m"] + 3_600_000
    assert t["entry_px"] is None and t["size"] is None and t["entry_ts"] is None
    assert r.store.db.execute("SELECT COUNT(*) FROM ict_orders").fetchone()[0] == 0
    assert r.book().money() == 1000.0
    r.store.close()


def test_a_waiting_15_minute_setup_is_still_dropped_when_its_stop_is_reached_first(tmp_path):
    r = make(tmp_path, minutes={at(4, 56): (998, 999, 997, 998)})
    start_and_find(r)
    _as_fifteen_minute_setup(r, "waiting")
    r.run(4, 57)
    assert r.rows()[0]["status"] == "cancelled_stop_first"
    r.store.close()


def test_an_open_trade_from_the_15_minute_rule_keeps_its_stop_and_target(tmp_path):
    r = make(tmp_path, minutes={**FILL, **TARGET})
    start_and_find(r)
    r.run(4, 51)
    assert r.rows()[0]["status"] == "open"
    _as_fifteen_minute_setup(r, "open")
    r.run(5, 11)
    [t] = r.rows()
    assert t["status"] == "won" and t["exit_ts"] == at(5, 10)
    assert t["exit_px"] == pytest.approx(t["target"] * 0.9999)
    r.store.close()


def test_the_same_setup_is_never_written_twice(rig):
    start_and_find(rig)
    rig.run(4, 47)
    rig.run(4, 48)
    assert len(rig.rows()) == 1


def test_a_setup_that_closed_before_the_book_existed_is_ignored(rig):
    rig.run(5, 30)  # the book starts after the setup's shift candle closed (04:45)
    assert rig.rows() == []


def test_the_daily_limits_gate_every_entry(tmp_path):
    r = make(tmp_path, minutes=FILL)
    r.run(4, 44)
    add_row(r, status="open", walked_to=10**15, entry_ts=at(4, 0), entry_px=1000.0, entry_fee=0.0, size=1.0, risk_usdc=5.0)
    r.run(4, 46)
    r.run(4, 51)
    t = [x for x in r.rows() if x["shift_ts"] != 1][0]
    assert t["status"] == "refused" and "already open" in t["reason"] and t["size"] is None


# ---------------------------------------------------------------------------------------------
# Halt, flatten, the fall, the failures


def test_halt_stops_the_book_and_it_goes_on_when_the_halt_is_lifted(tmp_path):
    r = make(tmp_path, minutes=FILL)
    r.run(4, 44)
    r.cfg.halt_path.write_text("halted by hand\n")
    calls = len(r.market.calls)
    assert r.run(4, 46)["status"] == "halted" and r.rows() == []
    assert len(r.market.calls) == calls  # it did not even read the market
    r.cfg.halt_path.unlink()
    r.run(4, 47)
    assert len(r.rows()) == 1
    r.store.close()


def test_a_book_that_is_switched_off_does_nothing(tmp_path):
    r = make(tmp_path)
    r.cfg.ict.enabled = False
    assert ict_book.run_once(r.cfg, r.store) == {"status": "disabled"}  # it does not even build a market
    r.store.close()


def test_flatten_closes_its_open_trade_and_drops_its_waiting_ones(tmp_path):
    r = make(tmp_path, minutes=FILL)
    start_and_find(r)
    assert ict_book.flatten(r.cfg, r.store, "by hand", market=r.market, clock=r.clock) == 0  # only waiting: dropped
    assert r.rows()[0]["status"] == "cancelled_halt"
    r2 = make(tmp_path, "open", minutes=FILL)
    start_and_find(r2)
    r2.run(4, 51)
    assert ict_book.flatten(r2.cfg, r2.store, "by hand", market=r2.market, clock=r2.clock) == 1
    [t] = r2.rows()
    assert t["status"] == "flattened" and t["exit_px"] == pytest.approx(1010 * 0.9999)
    assert "flatten: by hand" in t["exit_reason"] and t["pnl_usdc"] is not None
    assert ict_book.flatten(r2.cfg, r2.store, "again", market=r2.market, clock=r2.clock) == 0
    for rr in (r, r2):
        rr.store.close()


def add_row(r, **over):
    row = {"mode": r.cfg.ict.mode, "network": r.cfg.ict.network, "coin": "BTC", "side": "long", "variant": "ict",
           "shift_ts": 1, "entry": 1000.0, "stop": 990.0, "target": 1020.0, "entry_until_ts": 10**15,
           "session_end_ts": 10**15, "ny_day": "2026-01-13", "status": "won", "walked_to": 10**15,
           "created_at": 0.0, "updated_at": 0.0}
    row.update(over)
    r.store.db.execute(f"INSERT INTO ict_trades({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                       list(row.values()))


def add_closed(r, pnl, risk=10.0, n=1, base=0, **over):
    for i in range(n):
        add_row(r, shift_ts=1000 + i + base, entry_ts=1000, entry_px=1000.0, size=1.0, exit_ts=2000,
                exit_px=1000.0, entry_fee=0.0, exit_fee=0.0, pnl_usdc=pnl, risk_usdc=risk, r_result=pnl / risk,
                walked_to=10**15, **over)


def test_a_fall_to_25_percent_below_the_start_halts_the_book_closes_its_trades_and_alerts_once(tmp_path):
    assert config.Config().limits.drawdown_halt == 0.25
    r = make(tmp_path, minutes=FILL)
    start_and_find(r)
    r.run(4, 51)  # a trade is open
    assert r.rows()[0]["status"] == "open"
    add_closed(r, -300.0)  # 1,000 start, 700 now: below 750
    out = r.run(4, 52)
    assert out["status"] == "halted"
    [t] = [x for x in r.rows() if x["shift_ts"] != 1000]
    assert t["status"] == "halted" and t["exit_ts"] is not None  # entered, then closed by the halt
    assert r.cfg.ict_halt_path.exists() and not r.cfg.halt_path.exists()  # its own halt: the daily book is not halted
    [text] = r.calls.texts()
    assert "ICT test" in text and "25%" in text and "daily strategy is not affected" in text
    assert r.run(4, 52)["status"] == "halted" and r.run(5, 0)["status"] == "halted"
    assert len(r.calls.texts()) == 1
    r.store.close()


def test_fifteen_failures_in_a_row_send_one_alert_and_a_success_starts_the_count_again(tmp_path):
    r = make(tmp_path)
    r.market.fail = True
    for i in range(14):
        with pytest.raises(ConnectionError):
            r.run(4, 44 + i // 4, i)
        assert r.calls.texts() == []
    with pytest.raises(ConnectionError):
        r.run(5, 0)
    [text] = r.calls.texts()
    assert "ICT test" in text and "15 times" in text and "ConnectionError" in text
    for i in range(5):
        with pytest.raises(ConnectionError):
            r.run(5, 1 + i)
    assert len(r.calls.texts()) == 1
    r.market.fail = False
    r.run(5, 10)
    assert r.book().get("failures") == 0
    r.store.close()


# ---------------------------------------------------------------------------------------------
# The daily book is untouched, and what status, the page and the report show


def test_the_daily_books_records_are_never_touched(tmp_path):
    r = make(tmp_path, minutes={**FILL, **TARGET})
    start_and_find(r)
    r.run(4, 51)
    r.run(5, 11)
    assert r.rows()[0]["status"] == "won"
    db = r.store.db
    for table in ("runs", "decisions", "orders", "attempts", "funding", "venue_fills", "venue_ledger", "equity",
                  "books", "guard_actions", "alerts", "state", "peg_gaps"):
        assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    assert r.store.get("sim_account") is None
    r.store.close()


@pytest.fixture
def won(tmp_path):
    r = make(tmp_path, minutes={**FILL, **TARGET})
    start_and_find(r)
    r.run(4, 51)
    r.run(5, 11)
    yield r
    r.store.close()


def test_status_has_an_ict_block(won):
    out = bot.status(won.cfg, won.store)["ict"]
    assert out["enabled"] and out["mode"] == "paper" and out["network"] == "testnet" and out["halted"] is None
    assert out["money"] == pytest.approx(1000 + won.rows()[0]["pnl_usdc"], abs=0.01) and out["starting_money"] == 1000
    assert out["open_trades"] == [] and out["totals"]["trades"] == 1 and out["totals"]["wins"] == 1
    assert out["todays_trades"] == 0  # the real clock is not that Wednesday in January 2026
    off = config.Config(state_dir=str(won.cfg.state_dir)).validate()
    assert bot.status(off, won.store)["ict"]["enabled"] is False


def test_the_page_has_an_ict_section(won, tmp_path):
    now = datetime(2026, 1, 14, 12, tzinfo=timezone.utc)
    html = page.render(None, None, now, page.ict_load(won.cfg), won.cfg)
    for words in ("ICT test", "play money, paper", "1 won, 0 lost", "Net result since the start", "Its last 1 closed trades",
                  "reached its target", "asked from 30 closed trades; so far 1"):
        assert words in html, words
    out = page.refresh(won.cfg, None, out_dir=tmp_path / "page", now=now)
    assert "ICT test" in out.read_text(encoding="utf-8")
    won.cfg.ict.enabled = False  # switched off and no records: no section (the daily page is as it was)
    assert "ICT test" not in page.render(None, None, now, None, won.cfg)


def test_the_page_shows_an_open_trade_and_the_daily_strategys_result_over_the_same_days(tmp_path):
    r = make(tmp_path, minutes=FILL)
    start_and_find(r)
    r.run(4, 51)
    v = ict_book.view(r.store.db, "paper", "testnet")
    main = page.Track(r.cfg, "main", account=[("2026-01-14", 2000.0, None), ("2026-01-16", 2100.0, None)])
    html = page.ict_section(v, r.cfg, main)
    assert "Open trades" in html and "Long Bitcoin: bought at" in html and "+5.00%" in html
    assert "went from $2,000.00 to $2,100.00" in html
    r.store.close()


def test_the_weekly_report_has_the_ict_numbers_and_the_plain_question_from_30_trades(won, tmp_path):
    path, text = report.weekly(won.cfg, won.store, today=date(2026, 1, 15), out_dir=tmp_path / "reports")
    assert "## ICT test (play money, a separate book)" in text
    assert "Last 7 days: 1 closed trades, 1 won, 0 lost" in text and "Since the start: 1 closed trades" in text
    assert "Asked from 30 closed trades; so far 1." in text
    assert json.loads(path.with_suffix(".json").read_text())["ict"]["all"]["trades"] == 1
    add_closed(won, 5.0, n=29, status="won")
    text = report.weekly(won.cfg, won.store, today=date(2026, 1, 15), out_dir=tmp_path / "reports")[1]
    assert "above zero? Yes, over 30 closed trades" in text
    add_closed(won, -50.0, n=30, base=500, status="lost")
    text = report.weekly(won.cfg, won.store, today=date(2026, 1, 15), out_dir=tmp_path / "reports")[1]
    assert "above zero? No, over 60 closed trades" in text  # -50 x 30 and +5 x 29 and the first win


def test_a_report_without_ict_records_is_the_report_it_was(tmp_path):
    cfg = config.Config(state_dir=str(tmp_path / "s")).validate()
    store = records.Store(cfg.db_path, cfg.mode, cfg.network)
    text = report.weekly(cfg, store, today=date(2026, 1, 15), out_dir=tmp_path / "r")[1]
    assert "ICT" not in text
    store.close()


# ---------------------------------------------------------------------------------------------
# Settings, and switching it on and off


def test_real_money_for_the_ict_test_is_refused_with_its_sentence(tmp_path):
    with pytest.raises(ValueError) as exc:
        config.Ict(enabled=True, mode="live", network="mainnet").validate()
    assert str(exc.value) == "Real money for the ICT test is not offered in this version."
    p = tmp_path / "c.toml"
    p.write_text('[ict]\nmode = "live"\nnetwork = "mainnet"\n')
    with pytest.raises(ValueError, match="Real money for the ICT test is not offered in this version."):
        config.load(p)
    config.Ict(mode="live", network="testnet").validate()  # the practice exchange is allowed (tests/test_ict_live.py)
    for bad in ({"mode": "nonsense"}, {"network": "moon"}, {"capital_usdc": 0}, {"capital_usdc": True},
                {"enabled": "yes"}):
        with pytest.raises(ValueError):
            config.Ict(**bad).validate()


def test_the_settings_are_optional_and_unknown_ones_are_refused(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("")
    cfg = config.load(p)
    assert (cfg.ict.enabled, cfg.ict.mode, cfg.ict.network, cfg.ict.capital_usdc) == (False, "paper", "testnet", 1000)
    p.write_text("[ict]\nenabled = true\ncapital_usdc = 500\n")
    assert config.load(p).ict.enabled and config.load(p).ict.capital_usdc == 500
    p.write_text("[ict]\nsurprise = 1\n")
    with pytest.raises(ValueError, match="unknown setting ict.surprise"):
        config.load(p)


def test_the_example_configuration_shows_the_ict_table_commented():
    text = (ROOT / "deploy" / "config.example.toml").read_text(encoding="utf-8")
    assert "# [ict]" in text and "# enabled = false" in text and 'mode = "paper"' in text
    import tomllib

    assert "ict" not in tomllib.loads(text)  # commented: nothing is switched on by the example


class Systemctl:
    def __init__(self, code=0):
        self.calls, self.code = [], code

    def __call__(self, argv, **_kw):
        self.calls.append(argv)
        return self.code, "", "no" if self.code else ""


def test_ict_enable_writes_the_settings_and_starts_the_timer_and_disable_stops_it(tmp_path, capsys):
    p = tmp_path / "config.toml"
    p.write_text(f'mode = "paper"\nstate_dir = "{(tmp_path / "state").as_posix()}"\n\n[limits]\nleverage = 3\n')
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "ICT-HALT").write_text("halted\n")
    ctl = Systemctl()
    code = cli._ict_switch(Namespace(action="enable", ict_mode=None, ict_network=None, ict_capital=250.0), p, run=ctl)
    assert code == 0 and ctl.calls == [["systemctl", "enable", "--now", f"{NAME}-ict.timer"]]
    cfg = config.load(p)
    assert cfg.ict.enabled and cfg.ict.capital_usdc == 250 and cfg.ict.mode == "paper"
    assert not (tmp_path / "state" / "ICT-HALT").exists()  # switching it on again is the owner's word...
    assert json.loads((tmp_path / "state" / "ICT-RESTART").read_text()) == {"capital": 250.0}  # ...and a new start
    assert "[limits]" in p.read_text() and p.read_text().index("[ict]") > p.read_text().index("[limits]")
    said = capsys.readouterr().out
    assert "new starting point" in said and "250 USDC if it has never traded, otherwise the money it has now" in said
    ctl = Systemctl()
    assert cli._ict_switch(Namespace(action="disable", ict_mode=None, ict_network=None, ict_capital=None), p,
                           run=ctl) == 0
    assert ctl.calls == [[uninstall.WRAPPER, "ict", "close"], ["systemctl", "disable", "--now", f"{NAME}-ict.timer"]]
    assert config.load(p).ict.enabled is False and config.load(p).ict.capital_usdc == 250
    assert "open trades are closed" in capsys.readouterr().out
    # closing its open trades failed: nothing is switched off, and it says so
    p.write_text(p.read_text().replace("enabled = false", "enabled = true"))
    assert cli._ict_switch(Namespace(action="disable", ict_mode=None, ict_network=None, ict_capital=None), p,
                           run=Systemctl(1)) == 1
    assert config.load(p).ict.enabled is True and "was not switched off" in capsys.readouterr().err
    # a timer that will not start is said, not hidden
    assert cli._ict_switch(Namespace(action="enable", ict_mode=None, ict_network=None, ict_capital=None), p,
                           run=Systemctl(1)) == 1


def test_ict_enable_refuses_real_money_in_one_sentence_and_changes_nothing(tmp_path, capsys):
    p = tmp_path / "config.toml"
    p.write_text('mode = "paper"\n')
    code = cli.main(["--config", str(p), "ict", "enable", "--mode", "live", "--network", "mainnet"])
    assert code == cli.EXIT_CONFIG
    assert "Real money for the ICT test is not offered in this version." in capsys.readouterr().err
    assert p.read_text() == 'mode = "paper"\n'


def test_a_value_is_set_inside_its_own_table_and_comments_stay(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('mode = "paper"\n# [ict]\n\n[limits]\nleverage = 3\n')
    configure.set_value(p, "enabled", True, table="ict")
    configure.set_value(p, "capital_usdc", 300.0, table="ict")
    configure.set_value(p, "enabled", False, table="ict")
    text = p.read_text()
    assert text.count("[ict]") == 2 and "# [ict]" in text  # the comment stays, a real table was added
    assert config.load(p).ict.enabled is False and config.load(p).ict.capital_usdc == 300
    assert config.load(p).limits.leverage == 3


# ---------------------------------------------------------------------------------------------
# The two units, the installer and uninstall


def test_the_two_units_are_made_like_the_others():
    service = (ROOT / "deploy/templates/ict.service").read_text(encoding="utf-8")
    timer = (ROOT / "deploy/templates/ict.timer").read_text(encoding="utf-8")
    guard = (ROOT / "deploy/templates/guard.service").read_text(encoding="utf-8")
    assert "cli ict run" in service and "OnCalendar=*-*-* *:*:" in timer and "Persistent=false" in timer
    assert "Unit=@NAME@-ict.service" in timer
    for line in ("User=@NAME@", "Group=@NAME@", "NoNewPrivileges=true", "PrivateTmp=true", "ProtectHome=true",
                 "ProtectSystem=strict", "ReadWritePaths=@STATE@", "ReadWritePaths=-@PAGE@", "UMask=0077",
                 "ImportCredential=@NAME@.*", "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX"):
        assert line in service and line in guard, line
    for text in (service, timer):
        assert set(re.findall(r"@[A-Z]+@", text)) <= {"@NAME@", "@DISPLAY@", "@CODE@", "@STATE@", "@PAGE@"}


def test_the_installer_installs_and_verifies_both_units_but_never_enables_the_timer():
    text = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert 'for f in "$CODE"/deploy/templates/*.service "$CODE"/deploy/templates/*.timer; do' in text  # every template
    assert "systemd-analyze verify /etc/systemd/system/$NAME-*.service /etc/systemd/system/$NAME-*.timer" in text
    enabling = [ln for ln in text.splitlines() if "enable --now" in ln and not ln.lstrip().startswith("#")]
    assert enabling and not any("ict" in ln for ln in enabling)  # the loop that switches timers on has no ict in it
    assert "systemctl enable" not in "\n".join(ln for ln in text.splitlines() if "ict" in ln)
    # an update stops it with the others while the files change, and starts it again only if it was running
    assert 'systemctl is-enabled --quiet "$NAME-ict.timer" 2>/dev/null && ict_was_running=yes' in text  # enabled, not active
    assert 'if [ "$ict_was_running" = yes ]; then' in text and 'systemctl start "$NAME-ict.timer"' in text
    assert text.count("daily guard deadline report terms relay ict") == 3  # stop timers, wait for services, stop services


@pytest.mark.skipif(shutil.which("bash") is None, reason="no bash here")
def test_the_installer_and_the_wrapper_are_valid_shell():
    for f in ("install.sh", "deploy/templates/wrapper"):
        done = subprocess.run(["bash", "-n", str(ROOT / f)], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr


def test_the_wrapper_runs_ict_enable_and_disable_as_root_and_ict_run_as_the_bot():
    text = (ROOT / "deploy/templates/wrapper").read_text(encoding="utf-8")
    assert "ict:enable|ict:disable)" in text
    root_part = text.split("exec systemd-run")[0]
    assert "ict:enable|ict:disable)" in root_part and "run)" not in root_part  # `ict run` falls through to the bot's user


def test_uninstall_removes_the_two_ict_units(cfg, tmp_path):
    from tests.test_uninstall import _run, _tree

    _tree(tmp_path)
    for ext in ("timer", "service"):
        f = tmp_path / f"etc/systemd/system/{NAME}-ict.{ext}"
        f.write_text("x")
    calls, _said = _run(cfg, tmp_path)
    assert not list((tmp_path / "etc/systemd/system").glob(f"{NAME}-*"))
    assert ["systemctl", "disable", "--now", f"{NAME}-ict.timer"] in calls
    assert ["systemctl", "stop", f"{NAME}-ict.service"] in calls
    assert "ict" in uninstall.UNIT_KINDS


# ---------------------------------------------------------------------------------------------
# The review's findings: the lock, both coins in one order, the 5,000-candle window, the halt, failures


def test_the_exchange_is_read_before_the_trading_lock_and_never_while_it_is_held(tmp_path, monkeypatch):
    r = make(tmp_path, minutes=FILL)
    state = {"held": False}
    real = bot.trading_lock

    from contextlib import contextmanager

    @contextmanager
    def watching(cfg, wait=True, timeout=600):
        with real(cfg, wait=wait, timeout=timeout) as got:
            state["held"] = True
            try:
                yield got
            finally:
                state["held"] = False

    monkeypatch.setattr(bot, "trading_lock", watching)
    r.market.locked = lambda: state["held"]
    start_and_find(r)
    r.run(4, 51)
    assert r.rows()[0]["status"] == "open" and r.market.calls and r.market.read_while_locked == []


def test_a_refused_entry_on_a_minute_that_also_reaches_the_stop_is_just_refused(tmp_path):
    r = make(tmp_path, minutes={at(4, 50): (1006, 1006, 990, 1000)})
    r.run(4, 44)
    add_row(r, status="open", walked_to=10**15, entry_ts=at(4, 0), entry_px=1000.0, entry_fee=0.0, size=1.0,
            risk_usdc=5.0)
    r.run(4, 46)
    r.run(4, 51)
    r.run(4, 52)  # and the next minute works: no row without a size is ever "stopped out"
    t = [x for x in r.rows() if x["shift_ts"] != 1][0]
    assert t["status"] == "refused" and t["size"] is None and t["pnl_usdc"] is None
    assert r.book().get("failures", 0) == 0
    r.store.close()


def two_coin_script():
    btc = {at(4, 47): (1006, 1006, 1004, 1005), at(5, 0): (1000, 1001, 998, 1000)}  # in at 04:47, stopped at 05:00
    eth = {at(4, 50): (1006, 1006, 1004, 1005), at(5, 10): (1010, 1017, 1010, 1016)}  # in at 04:50, target at 05:10
    return btc, eth


def test_a_missed_stretch_with_two_coins_is_walked_in_one_time_order(tmp_path):
    btc, eth = two_coin_script()
    every = make(tmp_path, "every", minutes=btc, eth_minutes=eth)
    missed = make(tmp_path, "missed", minutes=btc, eth_minutes=eth)
    for rr in (every, missed):
        rr.run(4, 44)
        rr.run(4, 46)
    for minute in range(47, 73):
        every.run(4 + minute // 60, minute % 60)
    missed.run(5, 12)  # nothing ran for 26 minutes
    assert {t["coin"]: t["status"] for t in every.rows()} == {"BTC": "lost", "ETH": "won"}
    assert missed.key() == every.key()  # every trade identical to the cent, ETH sized before BTC's loss was booked
    eth_row = [t for t in missed.rows() if t["coin"] == "ETH"][0]
    assert eth_row["size"] == pytest.approx(1000 * 0.01 / (1004.5 - 998.5005), abs=1e-4)  # on 1,000, not on less
    for rr in (every, missed):
        rr.store.close()


def test_the_25_percent_floor_is_checked_after_every_candle_of_a_catch_up(tmp_path):
    btc, _eth = two_coin_script()
    eth = {at(5, 5): (1006, 1006, 1004, 1005)}  # ETH would enter at 05:05, after BTC's stop at 05:00
    r = make(tmp_path, minutes=btc, eth_minutes=eth)
    r.run(4, 44)
    add_closed(r, -245.0)  # 755 of 1,000: BTC's loss at 05:00 takes it under 750
    r.run(4, 46)
    out = r.run(5, 12)  # BTC's stop comes before ETH's entry at 05:00 would be sized and sent
    assert out["status"] == "halted" and r.cfg.ict_halt_path.exists()
    eth_row = [t for t in r.rows() if t["coin"] == "ETH"][0]
    assert eth_row["entry_ts"] is None and eth_row["status"] in ("cancelled_halt", "waiting")
    r.store.close()


def test_a_stretch_the_exchange_no_longer_has_is_walked_over_5_minute_candles_stop_first(tmp_path):
    bars = {**LONG, 22: (1005, 1006, 997, 1000)}  # the 05:30 candle reaches the stop (998.5)
    r = make(tmp_path, overrides=bars, n=70, minutes=FILL, cap=120)  # 1-minute candles: only the latest 120
    start_and_find(r)
    r.run(4, 51)
    assert r.rows()[0]["status"] == "open"
    r.cfg.halt_path.write_text("down for the night\n")
    r.run(5, 0)
    r.cfg.halt_path.unlink()
    r.run(12, 0)  # back at noon: the 1-minute candles start at 10:00
    [t] = r.rows()
    assert t["status"] == "lost" and t["exit_ts"] == at(5, 30)  # not skipped: the stop came first, at 05:30
    assert t["exit_px"] == pytest.approx(t["stop"] * 0.9999) and t["pnl_usdc"] < 0
    r.store.close()


def test_an_exchange_that_cannot_be_reached_is_a_failure_like_any_other(tmp_path, monkeypatch):
    r = make(tmp_path)

    def unreachable():
        raise ConnectionError("no route to the exchange")

    monkeypatch.setattr(ict_book, "mainnet_market", unreachable)
    for i in range(14):  # the production path: the market is built inside the run
        with pytest.raises(ConnectionError):
            r.clock.now_ms = at(4, 44) + i * MINUTE
            ict_book.run_once(r.cfg, r.store, notify.Notifier(r.cfg, r.store), clock=r.clock)
        assert r.calls.texts() == []
    with pytest.raises(ConnectionError):
        ict_book.run_once(r.cfg, r.store, notify.Notifier(r.cfg, r.store), clock=r.clock)
    [text] = r.calls.texts()
    assert "15 times" in text and "no route" in text
    r.store.close()


def test_halt_stops_the_real_run_before_it_even_builds_its_market(tmp_path, monkeypatch):
    r = make(tmp_path)
    r.cfg.halt_path.write_text("halted\n")

    def never():
        raise AssertionError("the market was built while HALT was there")

    monkeypatch.setattr(ict_book, "mainnet_market", never)
    r.clock.now_ms = at(4, 46)
    assert ict_book.run_once(r.cfg, r.store, clock=r.clock)["status"] == "halted"
    r.cfg.halt_path.unlink()
    r.cfg.ict_halt_path.write_text("its own halt\n")  # and the same for its own halt with nothing open
    assert ict_book.run_once(r.cfg, r.store, clock=r.clock)["status"] == "halted"
    r.store.close()


def test_a_halt_that_could_not_close_its_trades_closes_them_on_the_next_run_and_alerts_once(tmp_path, monkeypatch):
    r = make(tmp_path, minutes=FILL)
    start_and_find(r)
    r.run(4, 51)
    add_closed(r, -300.0)
    real = ict_book.IctBook.send_order
    monkeypatch.setattr(ict_book.IctBook, "send_order", lambda self, *a, **k: None)  # the exits cannot be sent
    assert r.run(4, 52)["status"] == "halted"
    assert r.cfg.ict_halt_path.exists() and r.rows()[0]["status"] == "open"  # still open, and it is said
    assert len(r.calls.texts()) == 1
    monkeypatch.setattr(ict_book.IctBook, "send_order", real)
    assert r.run(4, 53)["status"] == "halted"  # the halt stops entries, never exits
    assert r.rows()[0]["status"] == "halted" and r.rows()[0]["exit_px"] is not None
    assert len(r.calls.texts()) == 1
    r.store.close()


def test_ict_enable_after_a_halt_makes_a_new_start_and_the_book_goes_on(tmp_path, capsys):
    r = make(tmp_path, minutes=FILL)
    start_and_find(r)
    r.run(4, 51)
    add_closed(r, -300.0)
    r.run(4, 52)
    assert r.cfg.ict_halt_path.exists()
    money_then = r.book().money()
    p = tmp_path / "config.toml"
    p.write_text('[ict]\nenabled = true\n\n[limits]\nleverage = 3\n')
    configure.set_value(p, "state_dir", r.cfg.state_dir)
    assert cli._ict_switch(Namespace(action="enable", ict_mode=None, ict_network=None, ict_capital=None), p,
                           run=Systemctl()) == 0
    assert "new starting point" in capsys.readouterr().out
    assert not r.cfg.ict_halt_path.exists() and r.cfg.ict_restart_path.exists()
    assert r.run(5, 0)["status"] == "ok"  # it is not halted again at once
    start = r.book().get("start")
    assert start["money"] == pytest.approx(money_then) and start["ts_ms"] == at(5, 0) + 30_000
    assert not r.cfg.ict_restart_path.exists() and not r.cfg.ict_halt_path.exists()
    assert r.book().money() == pytest.approx(money_then)
    assert ict_book.view(r.store.db, "paper", "testnet")["money"] == pytest.approx(money_then)
    r.store.close()


def test_a_flatten_of_the_ict_test_that_fails_never_hides_the_daily_flattens_result(tmp_path, monkeypatch, capsys):
    r = make(tmp_path)
    monkeypatch.setattr(ict_book, "flatten", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("down")))
    out = cli._flatten_ict(r.cfg, r.store, "by hand")
    err = capsys.readouterr().err
    assert out["closed"] == 0 and "ConnectionError" in out["error"]
    assert "daily flatten above is done" in err and "ict close" in err
    r.store.close()
