"""The ICT book on the practice exchange (ticket 04), against a fake of Hyperliquid's testnet.

The decisions come from the same fake mainnet candles as tests/test_ict_book.py (BTC around 1,010); the orders go to a
FakeTestnet (tests/test_selftest.py) whose BTC book is set to 1,009.9 / 1,010.1, so the practice fills differ from
the real-market model by a few cents, as the real exchanges do. Nothing here reaches a network: the SDK builds and
signs the real actions and the fake answers them.
"""

import io
import json
from argparse import Namespace
from dataclasses import replace

import pytest

from godspeed_crypto_bot import (
    bot,
    cli,
    config,
    configure,
    eligibility,
    golive,
    ict_book,
    keys,
    notify,
    page,
    report,
)
from godspeed_crypto_bot.venue.hyperliquid import HyperliquidMarketData, MainnetRefused, PracticeVenue
from tests.test_ict_book import FILL, TARGET, Rig, at, start_and_find
from tests.test_selftest import AGENT, AGENT_KEY, BOOKS, MASTER, FakeTestnet


class LiveRig(Rig):
    """The ICT book set to live on testnet with its gate open: a key, an account, the person's confirmation file."""

    def __init__(self, root, monkeypatch, confirm=True, **kw):
        super().__init__(root, **kw)
        monkeypatch.setitem(BOOKS, "BTC", (1009.9, 1010.1))
        cfg = self.cfg
        cfg.master_address = MASTER
        cfg.credentials_dir = str(root / "creds")
        cfg.credstore_dir = str(root / "credstore")
        cfg.ict.mode, cfg.ict.network = "live", "testnet"
        (root / "creds").mkdir()
        (root / "creds" / keys.ict_view(cfg).credential_name).write_text(AGENT_KEY)
        eligibility.record(cfg, restricted=False)
        if confirm:
            cfg.ict_confirm_file.write_text(keys.ict_confirmation_text(cfg, AGENT))
        self.fake = FakeTestnet("unifiedAccount")
        self.fake.now_ms = lambda: self.clock.now_ms
        self.venue = self.practice_venue()

    def practice_venue(self):
        v = PracticeVenue(HyperliquidMarketData("testnet", info=self.fake), MASTER, AGENT_KEY)
        v.exchange.post = self.fake.exchange_post
        return v

    def book(self):
        return ict_book.IctBook(self.cfg, self.store, self.market, notify.Notifier(self.cfg, self.store), self.clock,
                                practice=self.venue, sleep=lambda s: None)

    def alerts(self):
        return self.calls.texts()

    def orders(self, purpose=None):
        q = "SELECT * FROM ict_orders" + (" WHERE purpose=?" if purpose else "") + " ORDER BY id"
        return [dict(r) for r in self.store.db.execute(q, (purpose,) if purpose else ())]

    def sent(self, kind):
        """The order wires that reached the exchange: "ioc" (not reduce-only), "exit" (reduce-only IOC), "stop"."""
        out = []
        for o in self.fake.sent:
            if "trigger" in o["t"]:
                out.append(("stop", o))
            else:
                out.append(("exit" if o["r"] else "ioc", o))
        return [o for k, o in out if k == kind]


@pytest.fixture
def live(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "live", monkeypatch, minutes={**FILL, **TARGET})
    yield r
    r.store.close()


def paper_twin(tmp_path, **kw):
    r = Rig(tmp_path / "paper", minutes={**FILL, **TARGET}, **kw)
    r.run(4, 44)
    r.run(4, 46)
    r.run(4, 51)
    r.run(5, 11)
    return r


def a_trade_to_its_target(r):
    r.run(4, 44)
    r.run(4, 46)
    r.run(4, 51)
    r.run(5, 11)
    return r.rows()[0]


# ---------------------------------------------------------------------------------------------
# The whole trade: entry, safety stop, exit, stop cancelled


def test_an_entry_gets_a_reduce_only_safety_stop_and_the_exit_cancels_it(live):
    live.run(4, 44)
    live.run(4, 46)
    live.run(4, 51)
    [t] = live.rows()
    assert t["status"] == "open" and t["stop_state"] == "resting"
    [entry] = live.sent("ioc")
    assert entry["b"] is True and entry["r"] is False and entry["t"] == {"limit": {"tif": "Ioc"}}
    assert float(entry["s"]) == t["size"]  # sized by risk on the real-market prices
    assert float(entry["p"]) == pytest.approx(1012.5, abs=0.1)  # at its own book, the perp slippage limit
    [stop] = live.sent("stop")
    assert stop["r"] is True and stop["b"] is False and stop["t"]["trigger"]["tpsl"] == "sl"
    assert stop["t"]["trigger"]["isMarket"] is True and float(stop["s"]) == t["practice_open"]
    dist = abs(t["entry"] - t["stop"])
    assert float(stop["t"]["trigger"]["triggerPx"]) == pytest.approx(t["practice_entry_px"] - 2 * dist, abs=0.1)
    assert t["practice_entry_px"] == 1010.1 and t["stop_px"] == float(stop["t"]["trigger"]["triggerPx"])
    assert len(live.fake.resting) == 1 and live.fake.resting[0]["reduce_only"] and live.fake.pos["BTC"][0] > 0
    live.run(5, 11)
    [t] = live.rows()
    assert t["status"] == "won" and t["stop_state"] == "cancelled" and t["practice_open"] == 0
    [exit_] = live.sent("exit")
    assert exit_["r"] is True and exit_["b"] is False and float(exit_["s"]) == t["size"]
    assert live.fake.resting == [] and live.fake.pos == {}  # nothing is left on the practice account
    assert [o["purpose"] for o in live.orders()] == ["entry", "stop", "exit"]


def test_the_real_market_result_is_the_same_as_on_paper_and_the_practice_result_sits_beside_it(tmp_path, monkeypatch):
    paper = paper_twin(tmp_path)
    r = LiveRig(tmp_path / "live", monkeypatch, minutes={**FILL, **TARGET})
    t = a_trade_to_its_target(r)
    keep = ("status", "entry_ts", "entry_px", "size", "exit_ts", "exit_px", "pnl_usdc", "r_result", "entry_fee",
            "exit_fee")
    assert {k: t[k] for k in keep} == {k: paper.rows()[0][k] for k in keep}  # the practice exchange changes none of it
    assert json.loads(t["venue_entry"])["decided_on"] == "mainnet"
    # what the exchange recorded, from its own fills: prices, fees, and the funding it charged or paid
    assert t["practice_synced"] == 1 and t["practice_entry_px"] == 1010.1 and t["practice_exit_px"] == 1009.9
    assert t["practice_entry_fee"] == pytest.approx(t["practice_entry_size"] * 1010.1 * 0.00045)
    assert t["practice_exit_fee"] == pytest.approx(t["practice_exit_size"] * 1009.9 * 0.00045)
    assert t["practice_funding"] == 0
    assert t["practice_pnl_usdc"] == pytest.approx(
        (1009.9 - 1010.1) * t["practice_entry_size"] - t["practice_entry_fee"] - t["practice_exit_fee"])
    assert t["practice_pnl_usdc"] != pytest.approx(t["pnl_usdc"])  # the two results differ, and both are kept
    r.store.close()
    paper.store.close()


def test_funding_the_exchange_charged_is_part_of_the_practice_result(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "live", monkeypatch, minutes={**FILL, **TARGET})
    r.run(4, 44)
    r.run(4, 46)
    r.run(4, 51)
    r.fake.funding.append({"time": at(5, 0), "hash": "0x1", "delta": {
        "type": "funding", "coin": "BTC", "usdc": "-0.25", "szi": "1.6", "fundingRate": "0.0001"}})
    r.fake.funding.append({"time": at(5, 0), "hash": "0x2", "delta": {
        "type": "funding", "coin": "ETH", "usdc": "-9", "szi": "1", "fundingRate": "0.0001"}})
    r.run(5, 11)
    t = r.rows()[0]
    assert t["practice_funding"] == pytest.approx(-0.25)  # this trade's coin only
    assert t["practice_pnl_usdc"] == pytest.approx(
        (1009.9 - 1010.1) * t["practice_entry_size"] - t["practice_entry_fee"] - t["practice_exit_fee"] - 0.25)
    r.store.close()


def test_a_trade_filled_and_stopped_in_one_minute_enters_and_exits_on_the_practice_exchange(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "live", monkeypatch, minutes={at(4, 50): (1006, 1006, 990, 1000)})
    start_and_find(r)
    r.run(4, 51)
    [t] = r.rows()
    assert t["status"] == "lost" and t["entry_ts"] == t["exit_ts"]
    assert len(r.sent("ioc")) == 1 and len(r.sent("exit")) == 1 and len(r.sent("stop")) == 1
    assert r.fake.resting == [] and r.fake.pos == {} and t["stop_state"] == "cancelled"
    r.store.close()


def test_the_entry_is_at_least_the_minimum_order_and_follows_the_practice_exchange_size_rules(tmp_path, monkeypatch):
    from tests import test_selftest

    monkeypatch.setitem(test_selftest.META["universe"][0], "szDecimals", 3)  # the practice exchange rounds to 0.001
    r = LiveRig(tmp_path / "live", monkeypatch, minutes=FILL)
    r.cfg.ict.capital_usdc = 5.0  # a risk of 0.05 USDC on a 6 point stop is far under the minimum order
    r.cfg.ict_confirm_file.write_text(keys.ict_confirmation_text(r.cfg, AGENT))  # the person confirms this money
    start_and_find(r)
    r.run(4, 51)
    [t] = r.rows()
    [entry] = r.sent("ioc")
    size = float(entry["s"])
    assert size * 1010.0 >= r.cfg.limits.min_order_usdc and size * 1010.0 < r.cfg.limits.min_order_usdc + 2
    assert round(size, 3) == size and t["practice_entry_size"] == size and t["size"] < size  # the real-market size is the risk's
    r.store.close()


# ---------------------------------------------------------------------------------------------
# A rejected or unfilled entry


def test_a_rejected_entry_is_recorded_with_the_exchanges_reason_and_retried_at_most_twice(live):
    unfilled = "Order could not immediately match against any resting orders. asset=3"
    live.fake.order_hook = lambda o, name: {"error": unfilled} if not o["r"] else None
    start_and_find(live)
    live.run(4, 51)
    [t] = live.rows()
    assert len(live.sent("ioc")) == 3  # one order and two retries, all in that minute
    assert t["status"] == "not_entered" and unfilled in t["reason"] and t["entry_ts"] is None
    assert [o["status"] for o in live.orders()] == ["unfilled"] * 3 and all(unfilled in o["error"] for o in live.orders())
    assert live.fake.pos == {} and live.sent("stop") == [] and t["stop_state"] is None
    live.run(4, 52)
    live.run(4, 53)
    assert len(live.sent("ioc")) == 3 and live.rows()[0]["status"] == "not_entered"  # never tried again
    assert live.book().money() == 1000.0  # no trade, no result


def test_an_entry_refused_for_a_reason_that_cannot_change_is_not_retried(live):
    live.fake.order_hook = lambda o, name: {"error": "Insufficient margin to place order. asset=3"} if not o["r"] else None
    start_and_find(live)
    live.run(4, 51)
    [t] = live.rows()
    assert len(live.sent("ioc")) == 1 and t["status"] == "not_entered" and "Insufficient margin" in t["reason"]


def test_a_retry_in_the_same_minute_can_fill(live):
    answers = iter([{"error": "Order could not immediately match against any resting orders. asset=3"}, None])
    live.fake.order_hook = lambda o, name: next(answers) if not o["r"] and "limit" in o["t"] else None
    start_and_find(live)
    live.run(4, 51)
    [t] = live.rows()
    assert t["status"] == "open" and len(live.sent("ioc")) == 2 and t["stop_state"] == "resting"


# ---------------------------------------------------------------------------------------------
# The exit: reduce-only, retried every run, one alert after 15 minutes


def test_an_exit_that_keeps_failing_is_retried_every_run_and_alerts_once_after_15_minutes(live):
    nothing = "Order could not immediately match against any resting orders. asset=3"
    live.fake.order_hook = lambda o, name: {"error": nothing} if o["r"] and "limit" in o["t"] else None
    start_and_find(live)
    live.run(4, 51)
    live.run(5, 11)  # the target is reached: the exit is refused
    assert live.rows()[0]["status"] == "open" and len(live.sent("exit")) == 3
    live.run(5, 12)
    live.run(5, 13)
    assert len(live.sent("exit")) == 9 and live.rows()[0]["status"] == "open"  # tried again in every run
    assert live.alerts() == []
    live.run(5, 26)  # 15 minutes after the first failure
    assert len(live.alerts()) == 1 and "cannot close a trade on the practice exchange" in live.alerts()[0]
    assert nothing in live.alerts()[0]
    live.run(5, 27)
    live.run(5, 40)
    assert len(live.alerts()) == 1  # once
    assert all(o["r"] for o in live.fake.sent if "limit" in o["t"] and o["b"] is False)  # every exit reduce-only
    live.fake.order_hook = None  # the exchange recovers
    live.run(5, 41)
    [t] = live.rows()
    assert t["status"] == "won" and t["exit_ts"] == at(5, 10)  # the real-market result is the target's minute
    assert live.fake.pos == {} and live.fake.resting == [] and t["stop_state"] == "cancelled"
    assert live.store.db.execute("SELECT COUNT(*) FROM ict_state WHERE name LIKE 'trouble:%'").fetchone()[0] == 0


def test_a_failed_exit_try_is_repeated_in_the_same_minute_and_every_exit_is_reduce_only(live):
    calls = []

    def half(o, name):
        if o["r"] and "limit" in o["t"] and not calls:
            calls.append(1)
            return {"error": "Order could not immediately match against any resting orders. asset=3"}
        return None

    live.fake.order_hook = half
    start_and_find(live)
    live.run(4, 51)
    live.run(5, 11)
    [t] = live.rows()
    assert t["status"] == "won"  # the second try of the same minute closed it
    assert live.fake.pos == {}
    for o in live.sent("exit"):
        assert o["r"] is True and o["b"] is False  # reduce-only, on the closing side only


def test_an_exit_after_the_exchanges_own_safety_stop_fired_finds_the_position_gone(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "live", monkeypatch, minutes={**FILL, **TARGET})
    start_and_find(r)
    r.run(4, 51)
    r.fake.fire_stop()  # the bot was not running; the exchange closed the trade at the stop
    r.run(5, 11)
    [t] = r.rows()
    assert t["status"] == "won" and r.sent("exit") == []  # it did not send an order that could open a position
    assert "safety stop closed it" in t["practice_note"] and t["practice_open"] == 0
    assert t["practice_synced"] == 1 and t["practice_exit_px"] == pytest.approx(t["stop_px"])  # the stop's own fill
    assert t["practice_pnl_usdc"] < 0  # the practice exchange lost; the real-market result is the target's
    assert t["pnl_usdc"] > 0
    r.store.close()


# ---------------------------------------------------------------------------------------------
# The safety stop itself


def test_a_safety_stop_that_could_not_be_placed_is_placed_in_the_next_run_and_alerts_after_15_minutes(live):
    live.fake.order_hook = lambda o, name: {"error": "Invalid TP/SL price. asset=3"} if "trigger" in o["t"] else None
    start_and_find(live)
    live.run(4, 51)
    [t] = live.rows()
    assert t["status"] == "open" and t["stop_state"] == "failed" and live.fake.resting == []
    live.run(4, 52)
    assert len(live.sent("stop")) == 2 and live.alerts() == []  # tried again at once, not yet an alert
    live.run(5, 6)
    assert len(live.alerts()) == 1 and "without its safety stop" in live.alerts()[0]
    live.fake.order_hook = None
    live.run(5, 7)
    assert live.rows()[0]["stop_state"] == "resting" and len(live.fake.resting) == 1


def test_a_stop_still_resting_after_its_trade_closed_is_cancelled_in_a_later_run_and_alerts_if_it_cannot(live):
    live.fake.cancel_error = "Internal error"
    start_and_find(live)
    live.run(4, 51)
    live.run(5, 11)
    [t] = live.rows()
    assert t["status"] == "won" and t["stop_state"] == "resting" and len(live.fake.resting) == 1
    live.run(5, 12)
    assert live.rows()[0]["stop_state"] == "resting" and live.alerts() == []
    live.run(5, 30)
    assert len(live.alerts()) == 1 and "left a safety stop resting" in live.alerts()[0]
    live.fake.cancel_error = None
    live.run(5, 31)
    assert live.rows()[0]["stop_state"] == "cancelled" and live.fake.resting == []


def test_an_order_sent_before_a_crash_is_found_and_not_sent_twice(live, monkeypatch):
    real = ict_book.IctBook._place_safety_stop
    boom = {"once": True}

    def crash(self, t):
        if boom.pop("once", False):
            raise RuntimeError("the process died after the exchange filled the entry")
        return real(self, t)

    monkeypatch.setattr(ict_book.IctBook, "_place_safety_stop", crash)
    start_and_find(live)
    with pytest.raises(RuntimeError):
        live.run(4, 51)
    assert live.rows()[0]["status"] == "waiting" and live.orders() == []  # nothing of it was kept
    assert len(live.fake.pos) == 1  # but the exchange has the position
    live.run(4, 52)
    [t] = live.rows()
    assert t["status"] == "open" and len(live.sent("ioc")) == 1  # the same client order id: adopted, not sent again
    assert t["practice_entry_size"] == t["size"] and live.fake.pos["BTC"][0] == pytest.approx(t["size"])
    assert t["stop_state"] == "resting"


def test_flatten_closes_the_practice_trade_reduce_only_and_cancels_its_stop(live):
    start_and_find(live)
    live.run(4, 51)
    assert live.rows()[0]["status"] == "open"
    closed = ict_book.flatten(live.cfg, live.store, "test", market=live.market, clock=live.clock,
                              notifier=notify.Notifier(live.cfg, live.store), practice=live.venue, sleep=lambda s: None)
    [t] = live.rows()
    assert closed == 1 and t["status"] == "flattened" and live.fake.pos == {} and live.fake.resting == []
    assert live.sent("exit") and all(o["r"] for o in live.sent("exit"))
    assert ict_book.still_open(live.cfg, live.store) == 0


# ---------------------------------------------------------------------------------------------
# Mainnet is impossible: config, gate, venue


def test_mainnet_is_refused_at_the_config_level(tmp_path):
    with pytest.raises(ValueError, match="Real money for the ICT test is not offered in this version."):
        config.Ict(enabled=True, mode="live", network="mainnet").validate()
    p = tmp_path / "c.toml"
    p.write_text('[ict]\nmode = "live"\nnetwork = "mainnet"\n')
    with pytest.raises(ValueError, match="Real money for the ICT test"):
        config.load(p)
    config.Ict(mode="live", network="testnet").validate()  # the practice exchange is allowed
    config.Ict(mode="paper", network="mainnet").validate()  # paper has no orders, whatever the network


def test_mainnet_is_refused_at_the_gate_level_even_if_the_config_was_bent(live):
    live.cfg.ict.network = "mainnet"  # as if validation had been skipped
    problems = keys.ict_live_problems(live.cfg)
    assert any("never trades real money" in p for p in problems)
    with pytest.raises(keys.LiveNotAllowed):
        ict_book.practice_venue(live.cfg)
    with pytest.raises(keys.LiveNotAllowed):
        live.book().run()
    assert live.fake.sent == [] and live.fake.actions == []  # not one order, not one signature


def test_mainnet_is_refused_at_the_venue_level(live):
    with pytest.raises(MainnetRefused):  # it cannot be built on mainnet's market data
        PracticeVenue(replace_network(HyperliquidMarketData("testnet", info=live.fake), "mainnet"), MASTER, AGENT_KEY)
    inst = live.venue.market.instruments()[("BTC", "perp")]
    live.fake.sent.clear()
    live.venue.exchange.base_url = "https://api.hyperliquid.xyz"  # a venue bent to mainnet afterwards signs nothing
    for call in (lambda: live.venue.place_ioc(inst, True, 0.001, 1010.0, "0x" + "11" * 16),
                 lambda: live.venue.place_stop(inst, False, 0.001, 900.0, "0x" + "22" * 16),
                 lambda: live.venue.cancel(inst, "0x" + "22" * 16)):
        with pytest.raises(MainnetRefused):
            call()
    assert live.fake.sent == [] and live.fake.actions == []


def replace_network(market, network):
    market.network = network
    market.base_url = config.API_URLS[network]
    return market


def test_the_book_never_signs_in_paper_mode(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "live", monkeypatch, minutes={**FILL, **TARGET})
    r.cfg.ict.mode = "paper"
    a_trade_to_its_target(r)
    assert r.fake.sent == [] and r.fake.actions == [] and r.rows()[0]["status"] == "won"
    assert r.rows()[0]["practice_entry_px"] is None
    r.store.close()


# ---------------------------------------------------------------------------------------------
# The scoped gate


def test_the_gate_is_open_with_the_key_the_account_and_the_typed_confirmation(live):
    assert keys.ict_live_problems(live.cfg) == []


@pytest.mark.parametrize("what", ["no key", "no account", "no confirmation", "another account", "other money",
                                  "another key", "paper mode", "not answered the country question"])
def test_the_gate_stays_shut_without_any_one_of_its_parts(tmp_path, monkeypatch, what):
    r = LiveRig(tmp_path / "live", monkeypatch)
    cfg = r.cfg
    if what == "no key":
        (tmp_path / "live" / "creds" / keys.ict_view(cfg).credential_name).unlink()
    elif what == "no account":
        cfg.master_address = ""
    elif what == "no confirmation":
        cfg.ict_confirm_file.unlink()
    elif what == "another account":
        cfg.master_address = "0x" + "12" * 20
    elif what == "other money":
        cfg.ict.capital_usdc = 999.0
    elif what == "another key":
        (tmp_path / "live" / "creds" / keys.ict_view(cfg).credential_name).write_text("0x" + "33" * 32)
    elif what == "paper mode":
        cfg.ict.mode = "paper"
    else:
        eligibility.path(cfg).unlink()
    assert keys.ict_live_problems(cfg), what
    if what != "paper mode":
        with pytest.raises(keys.LiveNotAllowed):
            r.book().run()
        assert r.fake.sent == [] and r.fake.actions == []
    r.store.close()


def test_the_bot_never_writes_the_confirmation_file(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "live", monkeypatch, confirm=False)
    with pytest.raises(keys.LiveNotAllowed):
        r.book().run()
    assert not r.cfg.ict_confirm_file.exists() and not r.cfg.confirm_file.exists()
    r.store.close()


def test_the_daily_book_live_on_the_same_network_refuses_the_ict_book(live, monkeypatch):
    live.cfg.mode, live.cfg.network = "live", "testnet"
    problems = keys.ict_live_problems(live.cfg)
    assert any("daily book is live on testnet" in p and "same account" in p for p in problems)
    with pytest.raises(keys.LiveNotAllowed):
        live.book().run()
    assert live.fake.sent == []
    live.cfg.network = "mainnet"  # the daily book on real money elsewhere does not touch the practice account
    assert keys.ict_live_problems(live.cfg) == []


def test_the_daily_book_live_on_testnet_in_its_own_file_refuses_the_ict_book_too(live, tmp_path, monkeypatch):
    other = tmp_path / "config.testnet.toml"
    other.write_text(f'mode = "live"\nnetwork = "testnet"\nmaster_address = "{MASTER}"\n')
    monkeypatch.setattr(page, "TESTNET_CONFIG", other)
    assert any("config.testnet.toml" in p and "same account" in p for p in keys.ict_live_problems(live.cfg))
    other.write_text('mode = "paper"\nnetwork = "testnet"\n')  # paper there is no conflict
    assert keys.ict_live_problems(live.cfg) == []
    other.write_text("this is not toml = = =")  # what cannot be read cannot be shown to be safe
    assert any("cannot be read" in p for p in keys.ict_live_problems(live.cfg))


# ---------------------------------------------------------------------------------------------
# go-live for the ICT book


class Tty(io.StringIO):
    def isatty(self):
        return True


class GoLiveRun:
    def __init__(self):
        self.calls = []
        self.exit = [0, 0]

    def __call__(self, argv, timeout=0):
        self.calls.append(argv)
        return (self.exit.pop(0) if self.exit else 0), "", ""


@pytest.fixture
def golive_setup(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "live", monkeypatch, confirm=False)
    r.cfg.ict.capital_usdc = 750.0
    path = tmp_path / "config.toml"
    path.write_text('mode = "paper"\n[ict]\nmode = "live"\nnetwork = "testnet"\n')
    keys.address_path(r.cfg, "testnet").parent.mkdir(parents=True, exist_ok=True)
    keys.address_path(r.cfg, "testnet").write_text(AGENT + "\n")
    yield r, path
    r.store.close()


def type_it(r, path, line, run, tty=True):
    return golive.go_live_ict(r.cfg, path, stdin=Tty() if tty else io.StringIO(), stdout=Tty() if tty else io.StringIO(),
                              ask=lambda prompt: line, run=run, say=lambda *a: None)


def test_the_ict_sentence_names_the_test_the_network_the_account_the_wallet_and_the_money(golive_setup):
    r, _ = golive_setup
    assert keys.ict_confirmation_text(r.cfg, AGENT) == (
        f"I approve practice trading by Crypto Bot's ICT test on testnet for the account {MASTER.lower()} with the "
        f"API wallet {AGENT.lower()}, using at most 750 USDC of practice money.\n")
    assert r.cfg.ict_confirm_file.name == "ICT-LIVE-CONFIRMED.testnet"
    assert r.cfg.ict_confirm_file != r.cfg.confirm_file and r.cfg.confirm_file.name == "LIVE-CONFIRMED.mainnet"


def test_only_the_exact_typed_sentence_writes_the_ict_confirmation(golive_setup):
    r, path = golive_setup
    run = GoLiveRun()
    sentence = keys.ict_confirmation_text(r.cfg, AGENT).strip()
    assert type_it(r, path, sentence, run) == sentence
    assert r.cfg.ict_confirm_file.read_text() == sentence + "\n"
    assert not r.cfg.confirm_file.exists() and path.read_text() == 'mode = "paper"\n[ict]\nmode = "live"\nnetwork = "testnet"\n'
    assert len(run.calls) == 2 and all(c[1:3] == ["--config", str(path)] and "--mode" not in c for c in run.calls)
    assert [c[3:] for c in run.calls] == [["preflight", "--ict", "--before-confirmation"], ["preflight", "--ict"]]
    assert keys.ict_live_problems(r.cfg) == []  # and the gate is now open


def test_a_different_sentence_a_pipe_and_a_failed_final_check_write_nothing(golive_setup):
    r, path = golive_setup
    sentence = keys.ict_confirmation_text(r.cfg, AGENT).strip()
    for line, tty in ((sentence[:-1], True), (sentence + " ", True), (sentence, False)):
        with pytest.raises(golive.NotDone):
            type_it(r, path, line, GoLiveRun(), tty=tty)
        assert not r.cfg.ict_confirm_file.exists()
    run = GoLiveRun()
    run.exit = [0, 1]  # the final check fails: the confirmation is taken back
    with pytest.raises(golive.NotDone, match="taken back"):
        type_it(r, path, sentence, run)
    assert not r.cfg.ict_confirm_file.exists()
    run = GoLiveRun()
    run.exit = [1]
    with pytest.raises(golive.NotDone, match="not clean"):
        type_it(r, path, sentence, run)
    assert not r.cfg.ict_confirm_file.exists()


def test_ict_go_live_is_refused_while_the_daily_book_is_live_there_or_the_ict_book_is_not_live(golive_setup):
    r, path = golive_setup
    sentence = keys.ict_confirmation_text(r.cfg, AGENT).strip()
    r.cfg.mode, r.cfg.network = "live", "testnet"
    with pytest.raises(golive.NotDone, match="daily book is live on testnet"):
        type_it(r, path, sentence, GoLiveRun())
    r.cfg.mode, r.cfg.network = "paper", "mainnet"
    r.cfg.ict.mode = "paper"
    with pytest.raises(golive.NotDone, match="not set to trade on the practice exchange"):
        type_it(r, path, sentence, GoLiveRun())
    assert not r.cfg.ict_confirm_file.exists()


def test_an_ict_confirmation_does_not_open_the_daily_gate_and_the_daily_one_does_not_open_the_ict_gate(golive_setup):
    r, _ = golive_setup
    r.cfg.ict_confirm_file.write_text(keys.ict_confirmation_text(r.cfg, AGENT))
    daily = replace(r.cfg, mode="live", network="testnet", capital_cap_usdc=750.0)
    daily.cap_named = True
    assert any("confirmation file" in p for p in keys.live_problems(daily))  # the daily gate still wants its own
    r.cfg.ict_confirm_file.unlink()
    daily.confirm_file.write_text(keys.confirmation_text(daily, AGENT))
    assert any("confirmation file" in p for p in keys.ict_live_problems(r.cfg))


def test_go_live_offers_the_ict_book_when_it_is_live_and_not_confirmed(golive_setup):
    r, _ = golive_setup
    assert "go-live --ict" in golive.ict_offer(r.cfg)
    r.cfg.ict_confirm_file.write_text(keys.ict_confirmation_text(r.cfg, AGENT))
    assert golive.ict_offer(r.cfg) is None
    r.cfg.ict.mode = "paper"
    assert golive.ict_offer(r.cfg) is None


# ---------------------------------------------------------------------------------------------
# preflight, and the commands


class StubVenue:
    signs = False
    market = None

    def preflight(self):
        return []


def conf_file(tmp_path, r, extra=""):
    p = tmp_path / "config.toml"
    p.write_text("\n".join([
        'mode = "paper"', f'master_address = "{MASTER}"', f'state_dir = "{r.cfg.state_path.as_posix()}"',
        f'confirm_dir = "{r.cfg.confirm_dir.replace(chr(92), "/")}"', f'credentials_dir = "{r.cfg.credentials_dir.replace(chr(92), "/")}"',
        f'relay_dir = "{r.cfg.relay_dir.replace(chr(92), "/")}"', "[ict]", "enabled = true", 'mode = "live"',
        'network = "testnet"', extra, ""]))
    return p


def test_preflight_lists_what_stands_between_the_ict_book_and_trading(tmp_path, monkeypatch, capsys):
    r = LiveRig(tmp_path / "live", monkeypatch, confirm=False)
    r.store.close()
    monkeypatch.setattr(bot, "build_venue", lambda cfg, store, market=None, before_confirmation=False: StubVenue())
    code = cli.main(["--config", str(conf_file(tmp_path, r)), "preflight"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["ready"] is True  # the daily book is paper and fine; the ICT book is listed apart
    assert out["ict"]["ready"] is False and any("confirmation file" in p for p in out["ict"]["problems"])
    r.cfg.ict_confirm_file.write_text(keys.ict_confirmation_text(r.cfg, AGENT))
    cli.main(["--config", str(conf_file(tmp_path, r)), "preflight"])
    assert json.loads(capsys.readouterr().out)["ict"] == {"mode": "live", "network": "testnet", "ready": True, "problems": []}


def test_preflight_for_the_ict_book_alone_asks_the_practice_exchange(tmp_path, monkeypatch, capsys):
    r = LiveRig(tmp_path / "live", monkeypatch)
    r.store.close()
    monkeypatch.setattr(ict_book, "practice_venue", lambda cfg, before_confirmation=False: r.venue)
    code = cli.main(["--config", str(conf_file(tmp_path, r)), "preflight", "--ict"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out == {"ict": {"mode": "live", "network": "testnet"}, "ready": True, "problems": []}
    r.fake.agents = []  # the key is not approved for the account on the practice exchange
    code = cli.main(["--config", str(conf_file(tmp_path, r)), "preflight", "--ict"])
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and any("not approved" in p for p in out["problems"])


def test_ict_run_says_why_when_the_gate_is_shut_and_signs_nothing(tmp_path, monkeypatch, capsys):
    r = LiveRig(tmp_path / "live", monkeypatch, confirm=False)
    r.store.close()
    monkeypatch.setattr(ict_book, "mainnet_market", lambda coins=ict_book.COINS: r.market)
    code = cli.main(["--config", str(conf_file(tmp_path, r)), "ict", "run"])
    assert code == cli.EXIT_CONFIG and "confirmation file" in capsys.readouterr().err
    assert r.fake.sent == [] and not r.cfg.ict_confirm_file.exists()
    assert any("may not" in t for t in r.alerts())  # the owner is told once


def test_ict_enable_can_set_live_on_testnet_and_offers_its_go_live(tmp_path, capsys):
    p = tmp_path / "config.toml"
    p.write_text(f'mode = "paper"\nmaster_address = "{MASTER}"\nconfirm_dir = "{tmp_path.as_posix()}"\n')

    class Ctl:
        calls = []

        def __call__(self, argv, **kw):
            self.calls.append(argv)
            return 0, "", ""

    code = cli._ict_switch(Namespace(action="enable", ict_mode="live", ict_network="testnet", ict_capital=500.0,
                                     ict_master=None), p, run=Ctl())
    out = capsys.readouterr().out
    assert code == 0 and "practice exchange" in out and "go-live --ict" in out
    assert config.load(p).ict.mode == "live" and config.load(p).ict.network == "testnet"
    with pytest.raises(ValueError, match="Real money for the ICT test"):
        cli._ict_switch(Namespace(action="enable", ict_mode="live", ict_network="mainnet", ict_capital=None,
                                  ict_master=None), p, run=Ctl())
    configure.set_value(p, "master_address", "0x" + "ee" * 20, table="ict")
    assert keys.ict_master(config.load(p)) == "0x" + "ee" * 20  # the ICT setting wins over the main account


# ---------------------------------------------------------------------------------------------
# Both results are shown, the real-market one first


def test_status_page_and_report_show_both_results_with_the_real_market_one_first(live):
    t = a_trade_to_its_target(live)
    block = ict_book.status_block(live.cfg, live.store)
    assert block["mode"] == "live" and block["totals"]["net_usdc"] == pytest.approx(t["pnl_usdc"])
    assert block["practice"]["net_usdc"] == pytest.approx(t["practice_pnl_usdc"]) and block["practice"]["trades"] == 1
    assert block["practice"]["fees_usdc"] == pytest.approx(t["practice_entry_fee"] + t["practice_exit_fee"])
    assert "drift from the real market" in block["practice_note"]
    html = page.ict_section(ict_book.view(live.store.db, "live", "testnet"), live.cfg)
    assert "practice exchange" in html and "Net result since the start" in html
    assert html.index("Net result since the start") < html.index("On the practice exchange")
    assert "drift from the real market" in html and "<th>Practice exchange</th>" in html
    from datetime import date

    path, text = report.weekly(live.cfg, live.store, today=date(2026, 1, 15), out_dir=live.cfg.state_path / "r")
    assert "On the practice exchange" in text and text.index("Last 7 days: 1 closed trades") < text.index("On the practice exchange")
    assert "drift from the real market" in text
    data = json.loads(path.with_suffix(".json").read_text())
    assert data["ict"]["practice"]["all"]["trades"] == 1


def test_a_paper_book_shows_nothing_about_a_practice_exchange(tmp_path):
    r = Rig(tmp_path / "paper", minutes={**FILL, **TARGET})
    r.run(4, 44)
    r.run(4, 46)
    r.run(4, 51)
    r.run(5, 11)
    assert "practice" not in ict_book.status_block(r.cfg, r.store)
    assert "On the practice exchange" not in page.ict_section(ict_book.view(r.store.db, "paper", "testnet"), r.cfg)
    r.store.close()


def test_the_old_records_of_a_book_from_before_the_practice_exchange_get_the_new_columns(tmp_path):
    import sqlite3

    from godspeed_crypto_bot import records

    db = tmp_path / "old.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE ict_trades (id INTEGER PRIMARY KEY, mode TEXT, network TEXT)")
    con.commit()
    con.close()
    s = records.Store(db, "paper", "testnet")
    cols = {r[1] for r in s.db.execute("PRAGMA table_info(ict_trades)")}
    assert {"practice_pnl_usdc", "stop_state", "practice_synced"} <= cols
    s.close()


def test_a_dropped_entry_in_a_candle_that_also_reaches_the_stop_does_not_crash_the_run(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "live", monkeypatch, minutes={at(4, 50): (1006, 1006, 990, 1000)})
    r.fake.order_hook = lambda o, name: {"error": "Insufficient margin to place order. asset=3"} if not o["r"] else None
    start_and_find(r)
    r.run(4, 51)
    [t] = r.rows()
    assert t["status"] == "not_entered" and r.sent("exit") == []
    r.run(4, 52)  # and the next run is fine
    r.store.close()


def test_a_stop_left_resting_is_still_cancelled_while_the_book_is_halted(live):
    live.fake.cancel_error = "Internal error"
    start_and_find(live)
    live.run(4, 51)
    live.run(5, 11)
    assert live.rows()[0]["stop_state"] == "resting"
    live.cfg.state_path.mkdir(parents=True, exist_ok=True)
    live.cfg.halt_path.write_text("halt")  # what flatten and halt write
    live.fake.cancel_error = None
    assert live.run(5, 12)["status"] == "halted"
    assert live.rows()[0]["stop_state"] == "cancelled" and live.fake.resting == []


def test_the_weeks_practice_line_counts_the_entries_the_exchange_did_not_fill(tmp_path, monkeypatch):
    from datetime import date

    r = LiveRig(tmp_path / "live", monkeypatch, minutes=FILL)
    r.fake.order_hook = lambda o, name: {"error": "Insufficient margin to place order. asset=3"} if not o["r"] else None
    start_and_find(r)
    r.run(4, 51)
    path, _ = report.weekly(r.cfg, r.store, today=date(2026, 1, 15), out_dir=r.cfg.state_path / "r")
    assert json.loads(path.with_suffix(".json").read_text())["ict"]["practice"]["week"]["not_entered"] == 1
    r.store.close()


# ---------------------------------------------------------------------------------------------
# A book that started under the 15-minute build and meets the 5-minute one (ticket 05)


def _as_the_old_build_left_it(r):
    """No 5-minute archive, and no candle length written in the state (the 15-minute build wrote none)."""
    from pathlib import Path

    for f in (Path(r.cfg.state_dir) / "candles").glob("*-5m.csv"):
        f.unlink()
    r.store.db.execute("DELETE FROM ict_state WHERE name IN ('candles', 'rule_since')")


def test_the_first_run_of_the_5_minute_build_trades_nothing_decided_before_it(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "up", monkeypatch, minutes={**FILL, **TARGET})
    r.run(3, 0)  # the book started at 03:00 under the old build
    _as_the_old_build_left_it(r)
    r.run(6, 0)  # the setup (shift closed 04:45), its entry (04:50) and its target (05:10) are all in the past
    r.run(6, 1)
    assert r.rows() == [] and r.fake.sent == [] and r.orders() == []
    assert r.book().get("rule_since") == at(6, 0) + 30_000 and r.book().get("candles") == "5m"
    r.store.close()


def test_a_setup_that_closes_after_the_build_changed_is_traded_as_usual(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "up2", monkeypatch, minutes={**FILL, **TARGET})
    r.run(3, 0)
    _as_the_old_build_left_it(r)
    r.run(4, 30)  # the new build's first run, before the shift candle closes (04:45)
    r.run(4, 46)
    r.run(4, 51)
    [t] = r.rows()
    assert t["status"] == "open" and r.sent("ioc") and r.sent("stop")
    r.store.close()


def test_a_closed_15_minute_trade_cannot_be_overlapped_by_a_back_filled_5_minute_one(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "ov", monkeypatch, minutes={**FILL, **TARGET})
    r.run(3, 0)
    b = r.book()
    # a trade the 15-minute rule took in BTC, open 04:35 to 05:30, closed before the upgrade
    r.store.db.execute(
        "INSERT INTO ict_trades(mode, network, coin, side, variant, sweep_ts, shift_ts, level, entry, stop, target, "
        "entry_until_ts, session_end_ts, ny_day, status, walked_to, size, risk_usdc, entry_ts, entry_px, entry_fee, "
        "exit_ts, exit_px, exit_fee, pnl_usdc, created_at, updated_at) VALUES (?,?,'BTC','long','ict',?,?,1000,1004,"
        "998,1016,?,?,'2026-01-14','won',?,1.6,10,?,1004,0.7,?,1016,0.7,18,0,0)",
        (*b.key, at(4, 0), at(4, 15), at(4, 30) + 3_600_000, at(16, 0), at(5, 31), at(4, 35), at(5, 30)))
    _as_the_old_build_left_it(r)
    r.run(6, 0)
    assert [t["status"] for t in r.rows()] == ["won"] and r.fake.sent == []
    r.store.close()


def test_the_day_limits_see_a_trade_as_it_stood_at_the_candle_not_as_it_is_now(tmp_path):
    r = Rig(tmp_path / "limits", minutes=FILL)
    r.run(4, 44)
    from tests.test_ict_book import add_row

    # BTC: open 04:35 to 05:30 (closed now). At 04:50 it was still open, so a second BTC entry is refused.
    add_row(r, shift_ts=2, status="won", entry_ts=at(4, 35), exit_ts=at(5, 30), entry_px=1004.0, size=1.0,
            pnl_usdc=18.0, risk_usdc=10.0)
    seen = r.book()._todays_trades(at(4, 50))
    assert [(t.coin, t.open) for t in seen] == [("BTC", True)]
    seen = r.book()._todays_trades(at(5, 40))
    assert [(t.coin, t.open, t.pnl) for t in seen] == [("BTC", False, 18.0)]
    r.store.close()


def test_a_waiting_15_minute_setup_places_no_order_on_the_practice_exchange(tmp_path, monkeypatch):
    late_fill = {at(4, 56): (1006, 1006, 1004, 1005)}
    r = LiveRig(tmp_path / "leg", monkeypatch, minutes=late_fill)
    start_and_find(r)
    r.store.db.execute("UPDATE ict_trades SET entry_until_ts=shift_ts+?, walked_to=shift_ts+? WHERE status='waiting'",
                       (900_000 + 3_600_000, 900_000))
    r.run(4, 57)
    r.run(6, 0)
    [t] = r.rows()
    assert t["status"] == "expired" and r.fake.sent == [] and r.orders() == []
    r.store.close()
