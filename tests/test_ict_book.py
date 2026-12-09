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
from godspeed_crypto_bot.ict import INTERVAL_MS
from godspeed_crypto_bot.names import NAME
from godspeed_crypto_bot.venue.base import IntradayCandle, MarketData
from tests.conftest import INSTRUMENTS, Calls
from tests.test_ict import LONG, WED, build, mirrored, ny_ms

ROOT = Path(__file__).resolve().parent.parent
MINUTE = 60_000


def at(hh, mm):
    return ny_ms(WED, hh, mm)


class Clock:
    now_ms = 0

    def __call__(self):
        return self.now_ms / 1000


class IctMarket(MarketData):
    """BTC candles: the given 15-minute bars, and 1-minute candles flat at ``flat`` except where scripted. It serves
    candles up to the clock's now, the running one included, as the exchange does."""

    network = "mainnet"

    def __init__(self, clock, bars, flat=1010.0, minutes=None):
        self.clock, self.bars, self.flat, self.minutes = clock, bars, flat, minutes or {}
        self.calls, self.fail = [], False

    def instruments(self):
        return dict(INSTRUMENTS)

    def intraday_candles(self, inst, interval, start_ms, end_ms):
        self.calls.append((inst.coin, interval, start_ms, end_ms))
        if self.fail:
            raise ConnectionError("the exchange is not answering")
        if inst.coin != "BTC":
            return []
        last = min(end_ms, self.clock.now_ms)
        if interval == "15m":
            return [IntradayCandle(b.t, b.t + INTERVAL_MS - 1, b.open, b.high, b.low, b.close)
                    for b in self.bars if start_ms <= b.t <= last]
        out, t = [], -(-start_ms // MINUTE) * MINUTE
        while t <= last:
            o, h, lo, c = self.minutes.get(t, (self.flat,) * 4)
            out.append(IntradayCandle(t, t + MINUTE - 1, o, h, lo, c))
            t += MINUTE
        return out

    def l2_book(self, inst):
        m = self.flat
        return ([(m * (1 - 0.0001 * k), 1e9) for k in range(1, 6)], [(m * (1 + 0.0001 * k), 1e9) for k in range(1, 6)])

    def mids(self):
        return {"BTC": self.flat, "ETH": 2500.0}

    def daily_candles(self, inst, start, end):
        return []

    def funding_history(self, coin, start_ms, end_ms):
        return []

    def perp_marks(self):
        return {"BTC": self.flat}


class Rig:
    """One ICT book with its own folders, records, market and clock."""

    def __init__(self, root, overrides=None, n=44, flat=1010.0, minutes=None, short=False):
        root.mkdir(parents=True, exist_ok=True)
        self.cfg = config.Config(state_dir=str(root / "state"), relay_dir=str(root / "relay"),
                                 confirm_dir=str(root)).validate()
        self.cfg.ict.enabled = True
        self.store = records.Store(self.cfg.db_path, self.cfg.mode, self.cfg.network)
        self.clock = Clock()
        bars, _ = build(WED, mirrored(overrides or LONG) if short else (overrides or LONG), n=n)
        self.market = IctMarket(self.clock, bars, flat, minutes)
        self.calls = Calls(self.cfg)
        self.last = None

    def book(self):
        return ict_book.IctBook(self.cfg, self.store, self.market, notify.Notifier(self.cfg, self.store), self.clock)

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
    with pytest.raises(ValueError, match="paper only in this version"):  # the practice exchange comes with a later ticket
        config.Ict(mode="live", network="testnet").validate()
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
    assert not (tmp_path / "state" / "ICT-HALT").exists()  # switching it on again is the owner's word
    assert "[limits]" in p.read_text() and p.read_text().index("[ict]") > p.read_text().index("[limits]")
    assert "play money on paper" in capsys.readouterr().out
    ctl = Systemctl()
    assert cli._ict_switch(Namespace(action="disable", ict_mode=None, ict_network=None, ict_capital=None), p,
                           run=ctl) == 0
    assert ctl.calls == [["systemctl", "disable", "--now", f"{NAME}-ict.timer"]]
    assert config.load(p).ict.enabled is False and config.load(p).ict.capital_usdc == 250
    assert "records" in capsys.readouterr().out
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
    assert 'systemctl is-active --quiet "$NAME-ict.timer" 2>/dev/null && ict_was_running=yes' in text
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
