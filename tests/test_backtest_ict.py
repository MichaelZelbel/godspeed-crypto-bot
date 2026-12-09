"""`backtest ict`: recorded candleSnapshot and fundingHistory responses give a known report for all three variants;
paging stops where the history ends; the candle archive is used and extended without refetching what it holds; the
hold-out is exactly the last 14 days; fewer than 30 trades says so; a failure midway leaves no report; every cost is
checked on a hand-built trade."""

import gzip
import json
from datetime import date, timedelta
from pathlib import Path

import pytest
import requests

from godspeed_crypto_bot import backtest, backtest_ict, cli, config, ict
from godspeed_crypto_bot.candles import CandleArchive
from godspeed_crypto_bot.ledger import PERP_FEE
from godspeed_crypto_bot.venue.hyperliquid import CANDLE_LIMIT, HyperliquidMarketData

from .test_ict import LONG, WED, build, five_minute, ny_ms

RECORDED = Path(__file__).parent / "fixtures" / "hyperliquid_15m_recorded.json.gz"
CANDLES = "15m"  # the cases below are the 15-minute rule, kept for `backtest ict --candles 15m`; 5 minutes is further down
STEP = ict.CANDLE_MS[CANDLES]


@pytest.fixture(scope="module")
def recorded():
    with gzip.open(RECORDED, "rt", encoding="utf-8") as fh:
        return json.load(fh)


class FakeInfo:
    """Hyperliquid's info endpoint answering from rows in its own formats: candleSnapshot returns at most 5,000
    candles (the latest of the range), fundingHistory 500 rows a page."""

    def __init__(self, candles, funding, fail_after=None, sizes=3, interval="15m"):
        self.candles, self.funding, self.fail_after, self.sizes = candles, funding, fail_after, sizes
        self.interval = interval
        self.calls = []

    def _count(self, what):
        self.calls.append(what)
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            raise requests.ConnectionError("connection reset")

    def meta(self):
        return {"universe": [{"name": c, "szDecimals": self.sizes, "maxLeverage": 20} for c in self.candles]}

    def spot_meta(self):
        return {"tokens": [{"name": "USDC", "index": 0, "tokenId": "0x00", "szDecimals": 8}], "universe": []}

    def candles_snapshot(self, name, interval, start, end):
        self._count(("candles", name, start, end))
        assert interval == self.interval
        rows = [r for r in self.candles[name] if start <= r["t"] <= end]
        return rows[-CANDLE_LIMIT:]

    def funding_history(self, coin, start, end):
        self._count(("funding", coin, start, end))
        return [r for r in self.funding.get(coin, []) if start <= r["time"] <= end][:500]


def raw(t, o, h, lo, c):
    return {"t": t, "T": t + STEP - 1, "o": str(o), "h": str(h), "l": str(lo), "c": str(c), "v": "1", "n": 1}


def market_from(candles, funding=None, **kw):
    info = FakeInfo(candles, funding or {}, **kw)
    return HyperliquidMarketData("mainnet", None, ("BTC", "ETH"), info=info), info


def recorded_market(recorded, **kw):
    return market_from(recorded["candles"], recorded["funding"], **kw)


def cfg_in(tmp_path):
    return config.Config(state_dir=str(tmp_path / "state"), mode="paper").validate()


def run(tmp_path, market, now_ms, **kw):
    kw.setdefault("candles", CANDLES)
    return backtest_ict.run(cfg_in(tmp_path), market=market, now_ms=now_ms, sleep=lambda s: None, **kw)


# ---- recorded responses give a known report


def test_recorded_responses_give_a_known_report_for_all_three_variants(tmp_path, recorded):
    market, _info = recorded_market(recorded)
    md, js, text = run(tmp_path, market, recorded["now_ms"])
    doc = json.loads(js.read_text(encoding="utf-8"))
    assert md.read_text(encoding="utf-8") == text
    assert text.splitlines()[0] == backtest_ict.FIRST_LINE == doc["first_line"] == "A test against the past, not a forecast."
    assert md.parent == tmp_path / "state" / "backtests" and md.name == f"ict-15m-{doc['period']['start']}-to-{doc['period']['end']}.md"
    assert list(doc["variants"]) == ["ict", "ict-no-fvg", "ict-no-sweep"]

    # the period: from the first day with a whole day before it, to the last complete New York day
    bars = {c: [ict.Bar(r["t"], float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"])) for r in rows]
            for c, rows in recorded["candles"].items()}
    last_day = ict.ny_date(recorded["now_ms"]) - timedelta(days=1)
    first_day = ict.ny_date(max(b[0].t for b in bars.values())) + timedelta(days=1)
    while any(ict.previous_day_levels(bars[c], first_day, STEP) is None for c in bars):
        first_day += timedelta(days=1)
    p = doc["period"]
    assert (p["start"], p["end"]) == (first_day.isoformat(), last_day.isoformat())
    assert p["days"] == (last_day - first_day).days + 1
    assert "the first day with a complete day of data before it" in p["why"] and "5,000" in p["why"]

    # the hold-out is exactly the last 14 days, the main period everything before it
    assert p["hold_out_days"] == 14 and p["hold_out_start"] == (last_day - timedelta(days=13)).isoformat()
    assert p["main_end"] == (last_day - timedelta(days=14)).isoformat()
    assert p["main_days"] + p["hold_out_days"] == p["days"]
    # the recording was made after the rules were fixed, but its days before 2026-12-09 were seen: no "never looked at"
    assert p["hold_out_never_looked_at"] == (last_day - timedelta(days=13) > backtest_ict.RULES_FIXED_ON)
    assert p["rules_fixed_on"] == "2026-12-09"
    assert ("never looked at" in text) == p["hold_out_never_looked_at"]
    assert "kept apart from the main numbers" in text or p["hold_out_never_looked_at"]

    hold_ms = ict._ny_ms(last_day - timedelta(days=13), 0)
    for name, v in doc["variants"].items():
        trades = v["trades"]
        assert v["main"]["trades"] == sum(1 for t in trades if t["entry_ts"] < hold_ms)
        assert v["hold_out"]["trades"] == sum(1 for t in trades if t["entry_ts"] >= hold_ms)
        assert v["main"]["trades"] + v["hold_out"]["trades"] == len(trades)
        assert v["main"]["net_usdc"] + v["hold_out"]["net_usdc"] == pytest.approx(sum(t["pnl"] for t in trades))
        # the setups are exactly what ict.find_setups finds, and every trade came from one of them
        lo, hi = ict._ny_ms(first_day, 0), ict._ny_ms(last_day + timedelta(days=1), 0)
        skipped = set(p["days_not_tested"])
        found = sum(1 for c in bars for s in ict.find_setups(c, bars[c], hi, name, interval_ms=STEP)
                    if lo <= s.shift_ts + STEP <= hi and ict.ny_date(s.shift_ts).isoformat() not in skipped)
        assert v["main"]["setups"] + v["hold_out"]["setups"] == found
        for t in trades:
            sgn = 1 if t["side"] == "long" else -1
            fees = t["size"] * (t["entry_px"] + t["exit_px"]) * PERP_FEE
            assert t["fees"] == pytest.approx(fees)
            assert t["pnl"] == pytest.approx(sgn * (t["exit_px"] - t["entry_px"]) * t["size"] - fees - t["funding"])
            assert t["r_after_costs"] == pytest.approx(t["pnl"] / t["risk_usdc"])
        for part in ("main", "hold_out"):
            assert v[part]["too_few_trades"] == (v[part]["trades"] < 30)
    assert text.count("too few trades to tell anything yet") == sum(
        v[part]["too_few_trades"] for v in doc["variants"].values() for part in ("main", "hold_out"))
    # the known numbers of this recording
    got = {n: (v["main"]["trades"], v["hold_out"]["trades"], round(v["main"]["net_usdc"], 2),
               round(v["hold_out"]["net_usdc"], 2)) for n, v in doc["variants"].items()}
    assert got == KNOWN, got


KNOWN = {  # (main trades, hold-out trades, main net USDC, hold-out net USDC) of this recording
    "ict": (0, 2, 0.0, -23.42),
    "ict-no-fvg": (2, 5, -22.17, 30.26),
    "ict-no-sweep": (18, 12, -147.41, -44.73),
}


# ---- costs, checked on a hand-built trade


def hand_built(overrides, n=96):
    bars, _ = build(WED, overrides, n=n)
    eth, _ = build(WED, {i: (1005, 1006, 1004, 1005) for i in range(n)}, n=n)
    to_rows = lambda bs: [raw(b.t, b.open, b.high, b.low, b.close) for b in bs]  # noqa: E731
    return {"BTC": to_rows(bars), "ETH": to_rows(eth)}


WIN = {**LONG, 19: (1008, 1010, 1004, 1006), 20: (1006, 1017, 1005, 1016)}


def test_a_winning_trade_pays_slippage_and_fees_on_both_ends_and_funding_for_the_hours_open(tmp_path):
    candles = hand_built(WIN)
    at_five = ny_ms(WED, 5)  # the exit candle opens at 05:00 New York
    funding = {"BTC": [{"coin": "BTC", "time": at_five - 3_600_000 + 12, "fundingRate": "0.0009", "premium": "0"},
                       {"coin": "BTC", "time": at_five + 12, "fundingRate": "0.0001", "premium": "0"},
                       {"coin": "BTC", "time": at_five + 3_600_000 + 12, "fundingRate": "0.0009", "premium": "0"}],
               "ETH": []}
    market, _info = market_from(candles, funding)
    now = ny_ms(WED + timedelta(days=1), 1)
    _md, js, text = run(tmp_path, market, now, money=1000)
    doc = json.loads(js.read_text(encoding="utf-8"))
    assert doc["period"]["start"] == doc["period"]["end"] == WED.isoformat()
    assert doc["period"]["main_days"] <= 0 and "no main period" in text
    trades = doc["variants"]["ict"]["trades"]
    assert len(trades) == 1
    t = trades[0]
    entry, stop = 1004.5, 999 * 0.9995
    target = entry + 2 * (entry - stop)
    insts = market.instruments()
    size = insts[("BTC", "perp")].round_size(ict.size_for_risk(1000, entry, stop))
    slip = 2e-4
    entry_px, exit_px = entry * (1 + slip), target * (1 - slip)
    fees = size * (entry_px + exit_px) * 4.5e-4
    funding_paid = size * 1006 * 0.0001  # one settlement while open, at the exit candle's open of 1006; a long pays
    assert t["status"] == "won" and t["size"] == size
    assert t["entry_px"] == pytest.approx(entry_px) and t["exit_px"] == pytest.approx(exit_px)
    assert t["fees"] == pytest.approx(fees) and t["funding"] == pytest.approx(funding_paid)
    expected = (exit_px - entry_px) * size - fees - funding_paid
    assert t["pnl"] == pytest.approx(expected)
    assert t["r_before_costs"] == 2.0
    risk = size * (entry - stop)
    assert t["r_after_costs"] == pytest.approx(expected / risk) and t["r_after_costs"] < 2.0
    hold = doc["variants"]["ict"]["hold_out"]  # a one-day period is all hold-out
    assert hold["trades"] == 1 and hold["wins"] == 1 and hold["win_rate"] == 1.0
    assert hold["net_usdc"] == pytest.approx(expected) and hold["fees_usdc"] == pytest.approx(fees)
    assert hold["average_r_after_costs"] == pytest.approx(expected / risk)
    assert doc["variants"]["ict"]["main"]["trades"] == 0
    assert "too few trades to tell anything yet" in text


def test_the_day_limits_and_the_money_decide_the_size(tmp_path):
    market, _ = market_from(hand_built(WIN))
    _md, js, _text = run(tmp_path, market, ny_ms(WED + timedelta(days=1), 1), money=500)
    t = json.loads(js.read_text(encoding="utf-8"))["variants"]["ict"]["trades"][0]
    assert t["size"] == market.instruments()[("BTC", "perp")].round_size(ict.size_for_risk(500, 1004.5, 999 * 0.9995))
    assert t["risk_usdc"] == pytest.approx(5.0, rel=0.01)  # 1% of 500


# ---- paging, the archive, failures


def flat_history(first_t, count):
    return [raw(first_t + i * STEP, 100, 101, 99, 100) for i in range(count)]


def test_paging_stops_where_the_history_ends_and_the_archive_keeps_what_was_fetched(tmp_path):
    n = CANDLE_LIMIT + 1200  # more than one request returns
    first = ny_ms(WED - timedelta(days=80))
    candles = {c: flat_history(first, n) for c in ("BTC", "ETH")}
    market, info = market_from(candles)
    now = first + n * STEP + STEP
    _md, js, _t = run(tmp_path, market, now)
    doc = json.loads(js.read_text(encoding="utf-8"))
    asked = [c for c in info.calls if c[0] == "candles" and c[1] == "BTC"]
    assert len(asked) == 2  # the latest 5,000, then the 1,200 before them, where the history ends
    archive = CandleArchive(tmp_path / "state")
    assert len(archive.read("BTC", interval=CANDLES)) == n and archive.read("BTC", interval=CANDLES)[0].t == first
    assert doc["candles_fetched"] == {"BTC": n, "ETH": n}
    assert doc["period"]["start"] == (ict.ny_date(first) + timedelta(days=1)).isoformat()


def test_the_archive_is_used_and_extended_on_a_second_run_without_refetching(tmp_path, recorded):
    now = recorded["now_ms"]
    earlier = now - 2 * 86_400_000
    market, _ = recorded_market(recorded)
    run(tmp_path, market, earlier)
    archive = CandleArchive(tmp_path / "state")
    held_first, held_last = archive.read("BTC", interval=CANDLES)[0].t, archive.last_open("BTC", CANDLES)
    assert held_last >= earlier - 2 * STEP and len(archive.read("BTC", interval=CANDLES)) < len(recorded["candles"]["BTC"])

    market2, info2 = recorded_market(recorded)
    _md, js, _t = run(tmp_path, market2, now)
    for _k, _coin, a, b in (c for c in info2.calls if c[0] == "candles"):
        assert a > held_last or b < held_first  # nothing the archive holds is asked for again
    assert archive.last_open("BTC", CANDLES) == recorded["candles"]["BTC"][-1]["t"]
    assert len(archive.read("BTC", interval=CANDLES)) == len(recorded["candles"]["BTC"])

    # the same report as one made from nothing
    fresh_market, _ = recorded_market(recorded)
    _md, fresh_js, _t = run(tmp_path / "fresh", fresh_market, now)
    a = json.loads(js.read_text(encoding="utf-8"))
    b = json.loads(fresh_js.read_text(encoding="utf-8"))
    assert a["variants"] == b["variants"] and a["period"] == b["period"]


def test_a_third_run_with_nothing_new_fetches_no_candles_it_holds(tmp_path, recorded):
    market, _ = recorded_market(recorded)
    run(tmp_path, market, recorded["now_ms"])
    again, info = recorded_market(recorded)
    run(tmp_path, again, recorded["now_ms"])
    held_first = CandleArchive(tmp_path / "state").read("BTC", interval=CANDLES)[0].t
    assert all(c[3] < held_first for c in info.calls if c[0] == "candles")


@pytest.mark.parametrize("fail_after", [0, 1, 2, 3, 4, 5])
def test_the_exchange_failing_midway_leaves_no_report(tmp_path, recorded, fail_after, monkeypatch):
    monkeypatch.setattr("godspeed_crypto_bot.venue.hyperliquid.time.sleep", lambda s: None)
    market, _ = recorded_market(recorded, fail_after=fail_after)
    with pytest.raises(backtest.BacktestError, match="no report was written"):
        run(tmp_path, market, recorded["now_ms"])
    folder = tmp_path / "state" / "backtests"
    assert not folder.exists() or not [p for p in folder.iterdir()]


def test_the_asked_days_are_checked(tmp_path, recorded):
    market, _ = recorded_market(recorded)
    last_day = ict.ny_date(recorded["now_ms"]) - timedelta(days=1)
    with pytest.raises(backtest.BacktestError, match="at the latest"):
        run(tmp_path, market, recorded["now_ms"], end=last_day + timedelta(days=1))
    with pytest.raises(backtest.BacktestError, match="after the end"):
        run(tmp_path, market, recorded["now_ms"], start=last_day, end=last_day - timedelta(days=1))
    with pytest.raises(backtest.BacktestError, match="positive"):
        run(tmp_path, market, recorded["now_ms"], money=0)


def test_a_start_and_an_end_cut_the_period_and_the_hold_out_follows_the_end(tmp_path, recorded):
    market, _ = recorded_market(recorded)
    last_day = ict.ny_date(recorded["now_ms"]) - timedelta(days=1)
    start, end = last_day - timedelta(days=24), last_day - timedelta(days=3)
    _md, js, _t = run(tmp_path, market, recorded["now_ms"], start=start, end=end)
    p = json.loads(js.read_text(encoding="utf-8"))["period"]
    assert (p["start"], p["end"], p["days"]) == (start.isoformat(), end.isoformat(), 22)
    assert p["hold_out_start"] == (end - timedelta(days=13)).isoformat() and "as asked" in p["why"]


# ---- the numbers of one stretch


def trade(pnl, status="won", r=1.0):
    return {"status": status, "pnl": pnl, "r_before_costs": r, "r_after_costs": r - 0.1, "fees": 1.0, "slippage": 0.5,
            "funding": 0.25}


def test_summarize_counts_streaks_falls_and_the_thirty_trade_line():
    s = backtest_ict.summarize(9, [trade(10), trade(-5, "lost"), trade(-5, "lost"), trade(-5, "lost"), trade(20),
                                   trade(-1, "session_end")], 100.0)
    assert (s["setups"], s["trades"], s["wins"], s["losses"], s["session_end_exits"]) == (9, 6, 2, 3, 1)
    assert s["worst_losing_streak"] == 3 and s["net_usdc"] == 14 and s["win_rate"] == pytest.approx(2 / 6)
    assert s["deepest_fall_usdc"] == 15 and s["deepest_fall_share"] == pytest.approx(15 / 110)
    assert s["fees_usdc"] == 6 and s["slippage_usdc"] == 3 and s["funding_usdc"] == 1.5
    assert s["too_few_trades"] is True
    assert backtest_ict.summarize(40, [trade(1)] * 30, 100.0)["too_few_trades"] is False
    empty = backtest_ict.summarize(0, [], 100.0)
    assert empty["trades"] == 0 and empty["win_rate"] is None and empty["average_r_after_costs"] is None


# ---- the command


def test_the_command_runs_backtest_ict_and_other_arguments_are_unchanged(tmp_path, recorded, monkeypatch, capsys):
    market, _ = recorded_market(recorded)
    monkeypatch.setattr("godspeed_crypto_bot.ict_book.mainnet_market", lambda coins=("BTC", "ETH"): market)
    monkeypatch.setattr(backtest_ict.time, "time", lambda: recorded["now_ms"] / 1000)
    state = str(tmp_path / "state")
    assert cli.main(["--state-dir", state, "--mode", "paper", "backtest", "ict", "--candles", "15m", "--money", "500"]) == 0
    out = capsys.readouterr()
    assert out.out.startswith("A test against the past, not a forecast.") and "written:" in out.err
    doc = json.loads(next((tmp_path / "state" / "backtests").glob("ict-*.json")).read_text(encoding="utf-8"))
    assert doc["money"] == 500.0
    assert cli.main(["--state-dir", state, "--mode", "paper", "backtest", "ict", "--candles", "15m", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["money"] == 1000.0
    # another strategy does not take --money
    assert cli.main(["--state-dir", state, "--mode", "paper", "backtest", "trend", "--money", "5"]) == 1
    assert "only for the ict test" in capsys.readouterr().err


def test_the_never_looked_at_wording_is_used_only_for_days_after_the_rules_were_fixed(tmp_path, monkeypatch):
    market, _ = market_from(hand_built(WIN))
    now = ny_ms(WED + timedelta(days=1), 1)
    _md, js, text = run(tmp_path / "a", market, now)
    p = json.loads(js.read_text(encoding="utf-8"))["period"]
    assert p["hold_out_never_looked_at"] is False and "never looked at" not in text
    assert "kept apart from the main numbers" in text
    monkeypatch.setattr(backtest_ict, "RULES_FIXED_ON", WED - timedelta(days=1))
    _md, js, text = run(tmp_path / "b", market, now)
    p = json.loads(js.read_text(encoding="utf-8"))["period"]
    assert p["hold_out_never_looked_at"] is True and "never looked at while the rules were written" in text


def test_money_must_be_a_finite_positive_number(tmp_path):
    market, _ = market_from(hand_built(WIN))
    for bad in (float("inf"), float("nan"), -1, 0):
        with pytest.raises(backtest.BacktestError, match="positive"):
            run(tmp_path, market, ny_ms(WED + timedelta(days=1), 1), money=bad)


# ---- a hole in the candles


def full_day_rows(overrides, drop=()):
    return {c: [r for r in rs if r["t"] not in drop] for c, rs in hand_built(overrides).items()}


def test_a_trade_walked_across_a_hole_in_the_candles_is_left_out_and_counted(tmp_path):
    now = ny_ms(WED + timedelta(days=1), 1)
    midnight = ny_ms(WED)
    # whole: the target is reached on candle 20 and the trade is taken
    whole, _ = market_from(full_day_rows(WIN))
    _md, js, _t = run(tmp_path / "whole", whole, now)
    ok = json.loads(js.read_text(encoding="utf-8"))["variants"]["ict"]
    assert [t["status"] for t in ok["trades"]] == ["won"] and ok["data_missing"] == 0
    # candle 20, the one that reached the target, is missing: without a check the walk would carry on to 16:00
    holed, _ = market_from(full_day_rows(WIN, drop={midnight + 20 * STEP}))
    _md, js, text = run(tmp_path / "holed", holed, now)
    doc = json.loads(js.read_text(encoding="utf-8"))
    assert doc["period"]["days_not_tested"] == []  # 95 of 96 candles: the day itself is still tested
    v = doc["variants"]["ict"]
    assert v["trades"] == [] and v["data_missing"] == 1
    assert "Trades left out because candles were missing between their entry and their exit: ict 1" in text


def test_days_with_too_few_candles_are_listed_as_not_tested_and_get_no_setups(tmp_path):
    rows = hand_built(WIN, 50)  # a day of 50 candles: the hole is the rest of the day
    market, _ = market_from(rows)
    _md, js, text = run(tmp_path, market, ny_ms(WED + timedelta(days=1), 1))
    doc = json.loads(js.read_text(encoding="utf-8"))
    assert doc["period"]["days_not_tested"] == [WED.isoformat()]
    assert f"Not tested: 1 day with fewer than 90 of 96 candles in BTC or ETH ({WED.isoformat()})" in doc["period"]["why"]
    assert doc["period"]["why"] in text
    assert all(v["trades"] == [] and v["main"]["setups"] + v["hold_out"]["setups"] == 0
               for v in doc["variants"].values())


def test_inner_holes_the_exchange_still_holds_are_fetched_into_the_archive(tmp_path):
    rows = full_day_rows(WIN)
    gone = ny_ms(WED) + 20 * STEP
    archive = CandleArchive(tmp_path / "state")
    archive.append("BTC", [ict.Bar(r["t"], 1, 1, 1, 1) for r in rows["BTC"] if r["t"] != gone], CANDLES)
    archive.append("ETH", [ict.Bar(r["t"], 1, 1, 1, 1) for r in rows["ETH"]], CANDLES)
    market, info = market_from(rows)  # the exchange holds everything
    run(tmp_path, market, ny_ms(WED + timedelta(days=1), 1), start=WED)
    assert [r.t for r in archive.read("BTC", interval=CANDLES)] == [r["t"] for r in rows["BTC"]]
    assert ("candles", "BTC", gone, gone) in info.calls


# ---- a short trade, and each daily limit


def test_a_winning_short_trade_pays_slippage_fees_and_funding_the_other_way_round(tmp_path):
    from .test_ict import mirrored

    candles = hand_built(mirrored(WIN))
    at_five = ny_ms(WED, 5)
    funding = {"BTC": [{"coin": "BTC", "time": at_five + 12, "fundingRate": "0.0001", "premium": "0"}], "ETH": []}
    market, _ = market_from(candles, funding)
    _md, js, _t = run(tmp_path, market, ny_ms(WED + timedelta(days=1), 1), money=1000)
    trades = json.loads(js.read_text(encoding="utf-8"))["variants"]["ict"]["trades"]
    assert len(trades) == 1
    t = trades[0]
    entry, stop = 2010 - 1004.5, (2010 - 999) * 1.0005
    target = entry - 2 * (stop - entry)
    size = market.instruments()[("BTC", "perp")].round_size(ict.size_for_risk(1000, entry, stop))
    slip = 2e-4
    entry_px, exit_px = entry * (1 - slip), target * (1 + slip)  # sells the entry, buys back the exit
    fees = size * (entry_px + exit_px) * 4.5e-4
    funding_paid = -size * (2010 - 1006) * 0.0001  # a short receives when the rate is positive; mark = candle open
    assert t["side"] == "short" and t["status"] == "won" and t["size"] == size and t["r_before_costs"] == 2.0
    assert t["entry_px"] == pytest.approx(entry_px) and t["exit_px"] == pytest.approx(exit_px)
    assert t["fees"] == pytest.approx(fees) and t["funding"] == pytest.approx(funding_paid) and t["funding"] < 0
    expected = (entry_px - exit_px) * size - fees - funding_paid
    assert t["pnl"] == pytest.approx(expected)
    assert t["r_after_costs"] == pytest.approx(expected / (size * (stop - entry)))


class Inst:
    @staticmethod
    def round_size(x):
        return round(x, 3)


def scripted(monkeypatch, plan):
    """Run simulate_variant over flat candles with these setups: plan is [(coin, entry_hour, exit_hour, status)], each a
    long from 100 with its stop at 99 and its target at 102."""
    midnight = ny_ms(WED)
    bars = {c: [ict.Bar(midnight + i * STEP, 100, 101, 99.5, 100) for i in range(96)] for c in ("BTC", "ETH")}
    outcomes, setups = {}, []
    for coin, a, b, status in plan:
        shift = midnight + (a * 4 - 2) * STEP
        s = ict.Setup(coin, "long", "ict", None, shift, None, 100.0, 99.0, 102.0, shift + 5 * STEP, ny_ms(WED, 16), None)
        exit_px = 102.0 if status == "won" else 99.0
        outcomes[(coin, shift)] = ict.TradeOutcome(status, midnight + a * 4 * STEP, 100.0, midnight + b * 4 * STEP,
                                                   exit_px, 2.0 if status == "won" else -1.0)
        setups.append(s)
    monkeypatch.setattr(ict, "find_setups", lambda coin, bs, now, variant="ict", interval_ms=None: [s for s in setups if s.coin == coin])
    monkeypatch.setattr(ict, "walk_trade", lambda s, cs: outcomes[(s.coin, s.shift_ts)])
    insts = {"BTC": Inst, "ETH": Inst}
    rates = {"BTC": [], "ETH": []}
    return backtest_ict.simulate_variant("ict", bars, rates, insts, 1000.0, midnight, midnight + 96 * STEP,
                                           candles=CANDLES)


def test_each_daily_limit_refuses_a_trade_and_it_is_counted(monkeypatch):
    # a trade in the coin is already open
    _f, taken, refusals, _m = scripted(monkeypatch, [("BTC", 8, 12, "won"), ("BTC", 10, 11, "won")])
    assert len(taken) == 1 and dict(refusals) == {"a trade in this coin is already open": 1}
    # two trades in the coin already that day
    _f, taken, refusals, _m = scripted(monkeypatch, [("BTC", 6, 7, "won"), ("BTC", 8, 9, "won"), ("BTC", 10, 11, "won")])
    assert len(taken) == 2 and dict(refusals) == {"this coin already had its trades for the day": 1}
    # the day's loss reached 2% of the money, so another coin's trade is refused too
    _f, taken, refusals, _m = scripted(monkeypatch, [("BTC", 6, 7, "lost"), ("ETH", 8, 9, "lost"), ("ETH", 10, 11, "won")])
    assert len(taken) == 2 and dict(refusals) == {"the day's loss limit is reached": 1}
    assert sum(t["pnl"] for t in taken) <= -20


# ---- the 5-minute rule (the default) and the 15-minute comparison

RECORDED_5M = Path(__file__).parent / "fixtures" / "hyperliquid_5m_recorded.json.gz"
STEP5 = ict.CANDLE_MS["5m"]


@pytest.fixture(scope="module")
def recorded5():
    with gzip.open(RECORDED_5M, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def run5(tmp_path, market, now_ms, **kw):
    return backtest_ict.run(cfg_in(tmp_path), market=market, now_ms=now_ms, sleep=lambda s: None, **kw)


def test_recorded_5_minute_responses_give_a_known_report_on_the_default_candles(tmp_path, recorded5):
    info = FakeInfo(recorded5["candles"], recorded5["funding"], interval="5m")
    market = HyperliquidMarketData("mainnet", None, ("BTC", "ETH"), info=info)
    md, js, text = run5(tmp_path, market, recorded5["now_ms"])  # no candles argument: the book's 5 minutes
    doc = json.loads(js.read_text(encoding="utf-8"))
    assert doc["candles"] == "5m"
    lines = text.splitlines()
    assert lines[0] == backtest_ict.FIRST_LINE
    assert any(line.startswith("Candles: 5-minute candles. This is the rule the ICT book trades.") for line in lines[:12])
    p = doc["period"]
    assert p["hold_out_days"] == 14 and p["main_days"] + p["hold_out_days"] == p["days"]
    assert "5,000 candles of 5 minutes, about 17 days" in p["why"]
    # about 17 days of 5-minute candles: the main period is short, and the report says why in a plain sentence
    assert p["short_history"] is True
    assert "The main period is short" in text and "only about 17 days of 5-minute candles" in text
    # the setups are exactly what the rule finds on these candles
    bars = {c: [ict.Bar(r["t"], float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"])) for r in rows]
            for c, rows in recorded5["candles"].items()}
    lo = ict._ny_ms(date.fromisoformat(p["start"]), 0)
    hi = ict._ny_ms(date.fromisoformat(p["end"]) + timedelta(days=1), 0)
    skipped = set(p["days_not_tested"])
    for name, v in doc["variants"].items():
        found = sum(1 for c in bars for s in ict.find_setups(c, bars[c], hi, name, interval_ms=STEP5)
                    if lo <= s.shift_ts + STEP5 <= hi and ict.ny_date(s.shift_ts).isoformat() not in skipped)
        assert v["main"]["setups"] + v["hold_out"]["setups"] == found
        assert v["main"]["trades"] + v["hold_out"]["trades"] == len(v["trades"])
        for t in v["trades"]:
            assert t["fees"] == pytest.approx(t["size"] * (t["entry_px"] + t["exit_px"]) * PERP_FEE)
    got = {n: (v["main"]["setups"], v["hold_out"]["setups"], v["main"]["trades"], v["hold_out"]["trades"],
               round(v["main"]["net_usdc"], 2), round(v["hold_out"]["net_usdc"], 2)) for n, v in doc["variants"].items()}
    assert got == KNOWN_5M, got


KNOWN_5M = {
    "ict": (0, 12, 0, 7, 0.0, -83.13),
    "ict-no-fvg": (0, 39, 0, 11, 0.0, -67.85),
    "ict-no-sweep": (14, 107, 5, 27, -60.6, -90.68),
}  # (main setups, hold-out setups, main trades, hold-out trades, main net USDC, hold-out net USDC)


def test_the_15_minute_comparison_names_its_candles_and_says_the_book_does_not_trade_it(tmp_path, recorded):
    market, _ = recorded_market(recorded)
    _md, js, text = run(tmp_path, market, recorded["now_ms"])  # CANDLES = "15m" for these cases
    doc = json.loads(js.read_text(encoding="utf-8"))
    assert doc["candles"] == "15m" and doc["period"]["short_history"] is False
    assert "Candles: 15-minute candles. This is the earlier 15-minute rule" in text
    assert "the book does not trade it" in text and "The main period is short" not in text
    assert "5,000 candles of 15 minutes, about 52 days" in doc["period"]["why"]


def test_the_two_candle_lengths_keep_separate_archives(tmp_path, recorded, recorded5):
    run(tmp_path, recorded_market(recorded)[0], recorded["now_ms"])
    state = tmp_path / "state"
    assert CandleArchive(state).read("BTC", interval="5m") == []  # the 15-minute run left the 5-minute file alone
    assert CandleArchive(state).read("BTC", interval="15m")
    info = FakeInfo(recorded5["candles"], recorded5["funding"], interval="5m")
    run5(tmp_path, HyperliquidMarketData("mainnet", None, ("BTC", "ETH"), info=info), recorded5["now_ms"])
    assert CandleArchive(state).read("BTC", interval="5m") and CandleArchive(state).read("BTC", interval="15m")


def test_the_command_defaults_to_5_minutes_and_takes_candles_15m(tmp_path, recorded5, recorded, monkeypatch, capsys):
    info5 = FakeInfo(recorded5["candles"], recorded5["funding"], interval="5m")
    market5 = HyperliquidMarketData("mainnet", None, ("BTC", "ETH"), info=info5)
    monkeypatch.setattr("godspeed_crypto_bot.ict_book.mainnet_market", lambda coins=("BTC", "ETH"): market5)
    monkeypatch.setattr(backtest_ict.time, "time", lambda: recorded5["now_ms"] / 1000)
    state = str(tmp_path / "state")
    assert cli.main(["--state-dir", state, "--mode", "paper", "backtest", "ict", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["candles"] == "5m"
    market15, _ = recorded_market(recorded)
    monkeypatch.setattr("godspeed_crypto_bot.ict_book.mainnet_market", lambda coins=("BTC", "ETH"): market15)
    monkeypatch.setattr(backtest_ict.time, "time", lambda: recorded["now_ms"] / 1000)
    assert cli.main(["--state-dir", str(tmp_path / "s15"), "--mode", "paper", "backtest", "ict", "--candles", "15m",
                     "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["candles"] == "15m"
    assert cli.main(["--state-dir", state, "--mode", "paper", "backtest", "trend", "--candles", "15m"]) == 1
    assert cli.main(["--state-dir", state, "--mode", "paper", "backtest", "trend", "--candles", "5m"]) == 1  # given at all
    with pytest.raises(SystemExit):
        cli.main(["--state-dir", state, "--mode", "paper", "backtest", "ict", "--candles", "1m"])


def hand_built_5m(overrides, n=288):
    bars, _ = build(WED, five_minute(overrides), n=n, step=STEP5)
    eth, _ = build(WED, {}, n=n, step=STEP5)
    to_rows = lambda bs: [raw5(b.t, b.open, b.high, b.low, b.close) for b in bs]  # noqa: E731
    return {"BTC": to_rows(bars), "ETH": to_rows(eth)}


def raw5(t, o, h, lo, c):
    return {"t": t, "T": t + STEP5 - 1, "o": str(o), "h": str(h), "l": str(lo), "c": str(c), "v": "1", "n": 1}


def test_a_hole_inside_a_5_minute_trade_is_found_whatever_its_place_in_the_walk(tmp_path):
    now = ny_ms(WED + timedelta(days=1), 1)
    midnight = ny_ms(WED)
    rows = hand_built_5m(WIN)

    def go(name, drop):
        kept = {c: [r for r in rs if r["t"] not in drop] for c, rs in rows.items()}
        market = HyperliquidMarketData("mainnet", None, ("BTC", "ETH"), info=FakeInfo(kept, {}, interval="5m"))
        _md, js, _t = run5(tmp_path / name, market, now)
        return json.loads(js.read_text(encoding="utf-8"))["variants"]["ict"]

    whole = go("whole", set())
    assert [t["status"] for t in whole["trades"]] == ["won"] and whole["data_missing"] == 0
    # the trade runs from the candle after the shift (57) to the one that reached the target (60): the missing 58 is
    # one candle in, which a walk that steps 15 minutes (3 candles) from the first would jump over
    for gone in (58, 59):
        holed = go(f"hole{gone}", {midnight + gone * STEP5})
        assert holed["trades"] == [] and holed["data_missing"] == 1, gone


def test_the_report_names_the_candle_length_in_its_file_so_the_two_runs_keep_both(tmp_path, recorded, recorded5):
    m5 = HyperliquidMarketData("mainnet", None, ("BTC", "ETH"),
                               info=FakeInfo(recorded5["candles"], recorded5["funding"], interval="5m"))
    start = date(2026, 12, 1)
    md5, _js, _t = run5(tmp_path, m5, recorded5["now_ms"], start=start)
    m15, _ = recorded_market(recorded)
    md15, _js, _t = run(tmp_path, m15, recorded["now_ms"], start=start)
    assert md5.name.startswith("ict-5m-2026-12-01-to-") and md15.name.startswith("ict-15m-2026-12-01-to-")
    assert md5.exists() and md15.exists() and md5 != md15


def test_the_short_history_sentence_is_only_for_history_that_really_limits_the_period(tmp_path, recorded5):
    count = iter(range(10))

    def report(**kw):
        m5 = HyperliquidMarketData("mainnet", None, ("BTC", "ETH"),
                                   info=FakeInfo(recorded5["candles"], recorded5["funding"], interval="5m"))
        return json.loads(run5(tmp_path / f"r{next(count)}", m5, recorded5["now_ms"], **kw)[1].read_text(encoding="utf-8"))

    assert report()["period"]["short_history"] is True
    last_day = ict.ny_date(recorded5["now_ms"]) - timedelta(days=1)
    assert report(end=last_day - timedelta(days=2))["period"]["short_history"] is False  # cut by --end
    assert report(start=last_day - timedelta(days=5))["period"]["short_history"] is False  # cut by --start
