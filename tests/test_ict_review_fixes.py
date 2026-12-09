"""The independent review of the practice-exchange work (PR 28): lost replies, bare-word statuses, a crash in the
middle of an exit, switching the book while it holds practice trades, and the self-test's safety-stop step."""

import json
from argparse import Namespace

import pytest
import requests

from godspeed_crypto_bot import cli, config, ict_book, selftest, uninstall
from godspeed_crypto_bot.venue.hyperliquid import parse_stop_response
from tests.test_ict_book import FILL, TARGET, start_and_find
from tests.test_ict_live import LiveRig, conf_file
from tests.test_selftest import MASTER, FakeTestnet, make_testnet_venue, tcfg, tstore  # noqa: F401


@pytest.fixture
def live(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "live", monkeypatch, minutes={**FILL, **TARGET})
    yield r
    r.store.close()


# ---- a stop the exchange answers with a bare word, or whose answer is lost


@pytest.mark.parametrize("word", ["waitingForTrigger", "waitingForFill"])
def test_a_bare_word_status_is_a_resting_stop(word):
    res = parse_stop_response({"status": "ok", "response": {"type": "order", "data": {"statuses": [word]}}}, 1.0)
    assert res.status == "resting" and res.error is None


@pytest.mark.parametrize("word", ["waitingForTrigger", "waitingForFill"])
def test_a_stop_answered_with_a_bare_word_is_kept_once_and_cancelled_when_the_trade_closes(live, word):
    real = live.fake._order

    def order(o, now):
        out = real(o, now)
        return word if "trigger" in o["t"] and isinstance(out, dict) and "resting" in out else out

    live.fake._order = order
    start_and_find(live)
    live.run(4, 51)
    assert live.rows()[0]["stop_state"] == "resting" and len(live.fake.resting) == 1
    for minute in (52, 53, 54):
        live.run(4, minute)
    assert len(live.fake.resting) == 1 and len(live.sent("stop")) == 1  # never a second stop
    live.run(5, 11)
    t = live.rows()[0]
    assert t["status"] == "won" and not live.fake.pos and live.fake.resting == []
    assert t["stop_state"] == "cancelled"


def test_a_stop_whose_answer_was_lost_is_found_and_cancelled_and_there_is_never_more_than_one(live):
    real = live.fake._order
    first = {"done": False}

    def order(o, now):
        out = real(o, now)
        if "trigger" in o["t"] and not first["done"]:
            first["done"] = True
            raise requests.ConnectionError("read timed out")  # it rests, but the bot never hears
        return out

    real_q = live.fake.query_order_by_cloid
    live.fake._order = order
    hidden = {"on": True}

    def q(user, cloid):
        if hidden["on"] and any(r["cloid"] == cloid.to_raw() for r in live.fake.resting):
            return {"status": "unknownOid"}  # the lookup right after does not see it yet
        return real_q(user, cloid)

    live.fake.query_order_by_cloid = q
    start_and_find(live)
    live.run(4, 51)
    assert live.rows()[0]["stop_state"] == "failed" and len(live.fake.resting) == 1
    hidden["on"] = False
    for minute in (52, 53):
        live.run(4, minute)
        assert len(live.fake.resting) <= 1
    assert live.rows()[0]["stop_state"] == "resting" and len(live.fake.resting) == 1
    live.run(5, 11)
    assert live.rows()[0]["status"] == "won" and live.fake.resting == [] and not live.fake.pos


def test_a_stop_that_cannot_be_cancelled_is_not_called_cancelled_and_every_attempt_is_cancelled_later(live):
    start_and_find(live)
    live.run(4, 51)
    live.fake.cancel_error = "Internal error"
    live.run(5, 11)
    assert live.rows()[0]["status"] == "won" and live.rows()[0]["stop_state"] == "resting"
    live.fake.cancel_error = None
    live.run(5, 12)
    assert live.rows()[0]["stop_state"] == "cancelled" and live.fake.resting == []


def test_a_cancel_the_exchange_calls_done_but_the_stop_still_listed_is_not_trusted(live):
    start_and_find(live)
    live.run(4, 51)
    real = live.fake.exchange_post
    live.fake.cancels_ignored = True

    def post(path, payload=None, *a, **kw):
        if isinstance(payload, dict) and payload.get("action", {}).get("type") == "cancelByCloid":
            return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"]}}}
        return real(path, payload, *a, **kw)

    live.venue.exchange.post = post  # says success and does nothing
    live.run(5, 11)
    assert live.rows()[0]["stop_state"] == "resting" and len(live.fake.resting) == 1


# ---- an exit that dies half way


def test_an_exit_that_dies_after_a_partial_fill_is_finished_without_closing_twice(live):
    state = {"calls": 0, "boom": False}
    real = live.fake._order

    def order(o, now):
        if o["r"] and "limit" in o["t"] and state["calls"] == 0:
            state["calls"] += 1
            half = round(float(o["s"]) / 2, 5)
            out = real(dict(o, s=str(half)), now)
            rec = live.fake.by_cloid[o.get("c")]
            rec["orig"], rec["left"], rec["status"] = float(o["s"]), float(o["s"]) - half, "canceled"
            state["boom"] = True
            return {"filled": {"totalSz": str(half), "avgPx": out["filled"]["avgPx"], "oid": out["filled"]["oid"]}}
        return real(o, now)

    live.fake._order = order
    real_mids = live.fake.all_mids

    def mids():
        if state["boom"]:
            state["boom"] = False
            raise RuntimeError("the network died between the partial fill and the retry")
        return real_mids()

    live.fake.all_mids = mids
    start_and_find(live)
    live.run(4, 51)
    size = live.rows()[0]["practice_open"]
    with pytest.raises(RuntimeError):
        live.run(5, 11)
    assert 0 < live.fake.pos["BTC"][0] < size  # the exchange holds the other half
    live.run(5, 12)
    t = live.rows()[0]
    assert t["status"] == "won" and not live.fake.pos and live.fake.resting == []
    assert t["practice_open"] == 0 and t["practice_exit_size"] == pytest.approx(size)  # the half counted once
    exits = [o for o in live.orders("exit") if o["filled"]]
    assert sum(o["filled"] for o in exits) == pytest.approx(size)


def test_the_exchange_position_only_caps_an_exit_and_never_sizes_it(live):
    start_and_find(live)
    live.run(4, 51)
    size = live.rows()[0]["practice_open"]
    pos = live.fake.pos["BTC"]
    pos[0] += 0.5  # someone else's position on the same account
    live.run(5, 11)
    assert live.rows()[0]["status"] == "won"
    assert live.fake.pos["BTC"][0] == pytest.approx(0.5) and size > 0  # only the trade's own size was closed


def test_an_exit_when_the_exchange_is_flat_already_closes_the_trade_with_a_note(live):
    start_and_find(live)
    live.run(4, 51)
    live.fake.pos.clear()  # its safety stop closed it
    live.fake.resting.clear()
    live.run(5, 11)
    t = live.rows()[0]
    assert t["status"] == "won" and t["practice_open"] == 0 and "held no such position" in t["practice_note"]
    assert live.sent("exit") == []


# ---- ict close, ict disable, ict enable, go-live: nothing is switched while the practice exchange holds trades


def _cli_ready(tmp_path, monkeypatch, r):
    r.store.close()
    monkeypatch.setattr(ict_book, "practice_venue", lambda cfg, before_confirmation=False: r.venue)
    monkeypatch.setattr(ict_book, "mainnet_market", lambda coins=ict_book.COINS: r.market)
    return conf_file(tmp_path, r)


def _open_trade(tmp_path, monkeypatch):
    r = LiveRig(tmp_path / "live", monkeypatch, minutes={**FILL, **TARGET})
    start_and_find(r)
    r.run(4, 51)
    assert r.rows()[0]["status"] == "open"
    return r


def test_ict_close_fails_loudly_when_the_practice_exchange_does_not_close(tmp_path, monkeypatch, capsys):
    r = _open_trade(tmp_path, monkeypatch)
    r.fake.order_hook = lambda o, name: {"error": "no match"} if o["r"] and "limit" in o["t"] else None
    path = _cli_ready(tmp_path, monkeypatch, r)
    code = cli.main(["--config", str(path), "ict", "close"])
    assert code == 1 and "still has 1 open practice trade" in capsys.readouterr().err
    r.fake.order_hook = None
    assert cli.main(["--config", str(path), "ict", "close"]) == 0
    assert json.loads(capsys.readouterr().out)["still_open"] == 0
    assert not r.fake.pos and r.fake.resting == []


def test_ict_disable_switches_nothing_off_while_the_close_fails(tmp_path, capsys):
    p = tmp_path / "config.toml"
    p.write_text('mode = "paper"\n[ict]\nenabled = true\n')
    calls = []

    def run(argv, **_kw):
        calls.append(argv)
        return 1, "", "The ICT test still has 1 open practice trade(s)"

    assert cli._ict_switch(Namespace(action="disable", ict_mode=None, ict_network=None, ict_capital=None), p,
                           run=run) == 1
    assert calls == [[uninstall.WRAPPER, "ict", "close"]]  # the timer is never stopped
    assert config.load(p).ict.enabled is True and "was not switched off" in capsys.readouterr().err


def test_ict_open_counts_open_trades_and_stops_still_resting(tmp_path, monkeypatch, capsys):
    r = _open_trade(tmp_path, monkeypatch)
    assert ict_book.unfinished(r.cfg, r.store, any_live=True) == 1
    r.fake.cancel_error = "Internal error"
    r.run(5, 11)  # closed, but its stop could not be cancelled
    assert r.rows()[0]["status"] == "won" and ict_book.unfinished(r.cfg, r.store, any_live=True) == 1
    path = _cli_ready(tmp_path, monkeypatch, r)
    assert cli.main(["--config", str(path), "ict", "open"]) == 0
    assert json.loads(capsys.readouterr().out) == {"open": 1}


def _switch(tmp_path, count, **kw):
    p = tmp_path / "config.toml"
    p.write_text(f'mode = "paper"\nmaster_address = "{MASTER}"\nconfirm_dir = "{tmp_path.as_posix()}"\n'
                 '[ict]\nenabled = true\nmode = "live"\nnetwork = "testnet"\n')
    calls = []

    def run(argv, **_kw):
        calls.append(argv)
        return (0, json.dumps({"open": count}), "") if argv[-1] == "open" else (0, "", "")

    args = {"ict_mode": None, "ict_network": None, "ict_capital": None, "ict_master": None, **kw}
    return cli._ict_switch(Namespace(action="enable", **args), p, run=run), p, calls


def test_ict_enable_will_not_change_the_mode_or_the_account_while_practice_trades_are_open(tmp_path, capsys):
    code, p, calls = _switch(tmp_path, 2, ict_mode="paper")
    assert code == 1 and "has 2 open practice trade" in capsys.readouterr().err
    assert config.load(p).ict.mode == "live" and calls == [[uninstall.WRAPPER, "ict", "open"]]
    code, p, _ = _switch(tmp_path, 1, ict_master="0x" + "ab" * 20)
    assert code == 1 and config.load(p).ict.master_address in (None, "")
    capsys.readouterr()


def test_ict_enable_changes_it_when_nothing_is_open_and_changes_nothing_it_cannot_check(tmp_path, capsys):
    code, p, _ = _switch(tmp_path, 0, ict_mode="paper")
    assert code == 0 and config.load(p).ict.mode == "paper"
    capsys.readouterr()
    p2 = tmp_path / "b" / "config.toml"
    p2.parent.mkdir()
    p2.write_text('mode = "paper"\n[ict]\nenabled = true\nmode = "live"\nnetwork = "testnet"\n')
    code = cli._ict_switch(Namespace(action="enable", ict_mode="paper", ict_network=None, ict_capital=None,
                                     ict_master=None), p2, run=lambda argv, **kw: (1, "", "no"))
    assert code == 1 and "could not be checked" in capsys.readouterr().err and config.load(p2).ict.mode == "live"
    # nothing about the account or mode changes: the check is not asked for
    calls = []
    cli._ict_switch(Namespace(action="enable", ict_mode=None, ict_network=None, ict_capital=300.0, ict_master=None),
                    p2, run=lambda argv, **kw: calls.append(argv) or (0, "", ""))
    assert [c for c in calls if c[-1] == "open"] == []


# ---- the self-test's safety-stop step (8) on its failure paths


def _step8(fake, tcfg, tstore):  # noqa: F811
    out = selftest.run(tcfg, make_testnet_venue(fake), tstore, sleep=lambda s: None)
    return next(s for s in out["steps"] if s["step"] == 8)


def test_step_8_cancels_a_stop_whose_answer_was_lost_and_says_it_failed(tcfg, tstore):  # noqa: F811
    class Lossy(FakeTestnet):
        def _order(self, o, now):
            res = super()._order(o, now)
            if "trigger" in o["t"]:
                raise requests.ConnectionError("read timed out")
            return res

        def query_order_by_cloid(self, user, cloid):
            return {"status": "unknownOid"} if any(r["cloid"] == cloid.to_raw() for r in self.resting) else \
                super().query_order_by_cloid(user, cloid)

    fake = Lossy()
    st = _step8(fake, tcfg, tstore)
    assert st["ok"] is False and st["cancelled"] and fake.resting == [] and not fake.pos


def test_step_8_closes_the_position_even_when_the_open_orders_cannot_be_read(tcfg, tstore):  # noqa: F811
    class Flaky(FakeTestnet):
        def __init__(self):
            super().__init__()
            self.listed = 0

        def frontend_open_orders(self, user):
            self.listed += 1
            if self.listed >= 2:
                raise RuntimeError("info endpoint down")
            return super().frontend_open_orders(user)

    fake = Flaky()
    st = _step8(fake, tcfg, tstore)
    assert st["ok"] is False and st["errors"] and not fake.pos and fake.resting == []


def test_step_8_closes_the_position_when_placing_the_stop_raises(tcfg, tstore):  # noqa: F811
    class Boom(FakeTestnet):
        def _order(self, o, now):
            if "trigger" in o["t"]:
                raise RuntimeError("signing failed")
            return super()._order(o, now)

    fake = Boom()
    st = _step8(fake, tcfg, tstore)
    assert st["ok"] is False and st["errors"] and not fake.pos and fake.resting == []


def test_step_8_closes_the_position_when_the_cancel_fails_and_reports_it(tcfg, tstore):  # noqa: F811
    fake = FakeTestnet()
    fake.cancel_error = "Internal error"
    st = _step8(fake, tcfg, tstore)
    assert st["ok"] is False and st["cancelled"] is False and not fake.pos
