"""The trend gate as arithmetic and its test against the past: fixed series give known values, no decision reads a later
day, fewer than 365 values keep the gate off, exposure stays in [0, 1], recorded-format responses give a known report
split at 2023-09-01, and a failure midway leaves no report."""

import json
import math
import re
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

from godspeed_crypto_bot import backtest, cli, config
from godspeed_crypto_bot import backtest_trend_gate as btg
from godspeed_crypto_bot import trend_gate as tg

from .test_backtest import fake_market

TODAY = date(2025, 5, 1)  # the recorded responses end with the close of 30 April 2025
DAY_MS = 86_400_000


def ms(d):
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000)


# ---- the index, the weights, r28, the rank, the gate


def test_index_and_weights_for_fixed_closes():
    closes = {"BTC": 100.0, "ETH": 10.0}
    btc, eth = tg.SUPPLY["BTC"] * 100.0, tg.SUPPLY["ETH"] * 10.0
    assert tg.index_value(closes) == pytest.approx(btc + eth)
    w = tg.weights(closes)
    assert w["BTC"] == pytest.approx(btc / (btc + eth)) and sum(w.values()) == pytest.approx(1.0)
    assert tg.SUPPLY_SOURCE in open(tg.__file__, encoding="utf-8").read() and tg.SUPPLY_READ_ON == "2026-12-22"
    assert (tg.LOOKBACK, tg.HOLD_DAYS, tg.TERCILE, tg.MIN_VALUES, tg.COINS) == (28, 5, 2 / 3, 365, ("BTC", "ETH"))


def test_r28_and_rank_for_a_fixed_index():
    # 28 flat days, then a few moves: r28 of day k is index[k] - 1 while the 28 days before it are all 1.0
    index = [1.0] * 28 + [1.5, 1.2, 1.8, 1.1]
    g = tg.gate_series(index)
    assert [x.r28 for x in g[:28]] == [None] * 28 and all(x.values == 0 and not x.on for x in g[:28])
    assert [x.r28 for x in g[28:]] == pytest.approx([0.5, 0.2, 0.8, 0.1])
    assert [x.values for x in g[28:]] == [1, 2, 3, 4]
    assert [x.rank for x in g[28:]] == pytest.approx([1.0, 0.5, 1.0, 0.25])  # share of values so far at most this one
    assert not any(x.on for x in g)  # fewer than 365 values


def test_fewer_than_365_values_keep_the_gate_off_and_the_365th_can_turn_it_on():
    index = [math.exp(0.0005 * k * k) for k in range(28 + 400)]  # accelerating: every r28 is a new high, rank 1
    g = tg.gate_series(index)
    assert all(x.rank == 1.0 for x in g[28:])
    assert not any(x.on for x in g[: 28 + 364])  # up to 364 values: off whatever the rank
    assert all(x.on for x in g[28 + 364 :]) and g[28 + 364].values == 365


def test_appending_future_days_never_changes_an_earlier_decision():
    rng = np.random.default_rng(7)
    index = list(np.cumprod(1 + rng.normal(0.001, 0.04, 900)))
    full = tg.gate_series(index)
    for n in (400, 500, 899):
        assert tg.gate_series(index[:n]) == full[:n]
    changed = index[:600] + [x * 3 for x in index[600:]]  # a different future
    assert tg.gate_series(changed)[:600] == full[:600]


def test_exposure_is_five_tranches_and_stays_between_zero_and_one():
    on = [True, True, False, False, False, False, False, False]
    assert tg.exposure_series(on) == pytest.approx([0.2, 0.4, 0.4, 0.4, 0.4, 0.2, 0.0, 0.0])
    rng = np.random.default_rng(1)
    ex = tg.exposure_series(list(rng.random(2000) < 0.5))
    assert all(0 <= e <= 1 for e in ex) and tg.exposure_series([True] * 20)[-1] == 1.0


def test_target_positions_for_an_equity_and_exposure():
    closes = {"BTC": 100.0, "ETH": 10.0}
    t = tg.target_positions(1000.0, 0.4, closes)
    w = tg.weights(closes)
    assert t["BTC"][0] == pytest.approx(400 * w["BTC"]) and t["BTC"][1] == pytest.approx(400 * w["BTC"] / 100)
    assert sum(v[0] for v in t.values()) == pytest.approx(400.0)
    for bad in (-0.01, 1.01):
        with pytest.raises(tg.TrendGateError):
            tg.target_positions(1000.0, bad, closes)


# ---- costs and equity in the walk

FLAT = {"BTC": [100.0] * 12, "ETH": [10.0] * 12}
DAYS = [date(2024, 1, 1) + timedelta(days=k) for k in range(12)]
NO_COST = tg.CostModel("none", 0.0, {"BTC": 0.0, "ETH": 0.0}, True)


def test_holding_flat_prices_costs_exactly_the_entry_cost():
    w = tg.walk(DAYS, FLAT, [True] * 12, {}, 0, 1000.0, tg.BOT_COSTS, hold=True)
    rate = tg.PERP_FEE + tg.MODEL_SLIPPAGE["BTC"]
    assert w.equity[0] == pytest.approx(1000.0 / (1 + rate))  # money = invested + its cost, all in
    assert w.equity[-1] == pytest.approx(w.equity[0]) and w.fees + w.slippage == pytest.approx(1000.0 / (1 + rate) * rate)
    assert w.fees == pytest.approx(1000.0 / (1 + rate) * tg.PERP_FEE)
    assert max(w.exposure) <= 1.0


def test_funding_is_charged_on_long_positions_and_missing_funding_costs_nothing():
    funding = {"BTC": {DAYS[3]: (0.001, 24)}, "ETH": {}}
    w = tg.walk(DAYS, FLAT, [True] * 12, funding, 0, 1000.0, NO_COST, hold=True)
    btc_value = 1000.0 * tg.weights({"BTC": 100.0, "ETH": 10.0})["BTC"]
    assert w.funding == pytest.approx(-0.001 * btc_value) and w.funding_days == 1
    assert w.equity[2] == pytest.approx(1000.0) and w.equity[3] == pytest.approx(1000.0 - 0.001 * btc_value)
    cash = tg.walk(DAYS, FLAT, [False] * 12, funding, 0, 1000.0, NO_COST)  # no position: nothing to pay
    assert cash.funding == 0.0 and cash.equity[-1] == pytest.approx(1000.0)
    paper = tg.walk(DAYS, FLAT, [True] * 12, funding, 0, 1000.0, tg.PAPER_COSTS, hold=True)
    assert paper.funding == 0.0  # the paper's line has no funding


def test_the_rule_walks_five_tranches_with_known_costs():
    on = [True, True] + [False] * 10
    w = tg.walk(DAYS, FLAT, on, {}, 0, 1000.0, tg.BOT_COSTS)
    rate = tg.PERP_FEE + tg.MODEL_SLIPPAGE["BTC"]
    assert w.exposure[:8] == pytest.approx([0.0] * 0 + [0.2, 0.4, 0.4, 0.4, 0.4, 0.2, 0.0, 0.0], rel=1e-3)
    # day 0 and day 1 each buy a fifth (200 USDC of money), day 5 and 6 sell them: four trades of 200/(1+rate)
    put = 200.0 / (1 + rate)
    assert w.traded == pytest.approx(4 * put) and w.fees + w.slippage == pytest.approx(4 * put * rate)
    assert w.equity[-1] == pytest.approx(1000.0 - 4 * put * rate)  # flat prices: only costs move the money


def test_exposure_never_leaves_zero_to_one_on_a_wild_walk():
    rng = np.random.default_rng(3)
    n = 800
    days = [date(2021, 1, 1) + timedelta(days=k) for k in range(n)]
    close = {c: list(100 * np.cumprod(1 + rng.normal(0.001, 0.05, n))) for c in tg.COINS}
    gates = [g.on for g in tg.gate_series(tg.index_series(close))]
    funding = {c: {d: (0.0004, 24) for d in days} for c in tg.COINS}
    for hold in (False, True):
        w = tg.walk(days, close, gates, funding, 400, 2000.0, tg.BOT_COSTS, hold=hold)
        assert all(0.0 <= e <= 1.0 for e in w.exposure) and all(e > 0 for e in w.equity)


def test_stats_for_a_fixed_equity_curve():
    w = tg.Walk([date(2024, 1, 1) + timedelta(days=k) for k in range(5)], [100.0, 110.0, 99.0, 99.0, 121.0],
                [1.0] * 5)
    s = tg.stats(w)
    rets = [0.1, -0.1, 0.0, 121 / 99 - 1]
    mean = sum(rets) / 4
    sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / 3)
    assert s.result == pytest.approx(0.21) and s.worst_fall == pytest.approx(-0.1)
    assert s.sharpe == pytest.approx(mean / sd * math.sqrt(365)) and s.per_year == pytest.approx(1.21 ** (365 / 4) - 1)
    assert s.invested == 1.0 and s.days == 4


# ---- recorded-format responses give a known report, split at 2023-09-01


def make_doc(first=date(2020, 8, 19), last=date(2025, 4, 30), funding_from=date(2023, 3, 1)):
    """candleSnapshot and fundingHistory responses in Hyperliquid's own format for a fixed random walk."""
    rng = np.random.default_rng(20260101)
    n = (last - first).days + 1
    days = [first + timedelta(days=k) for k in range(n)]
    doc = {"candles": {}, "funding": {}}
    for coin, start in (("BTC", 12000.0), ("ETH", 400.0)):
        px = start * np.cumprod(1 + rng.normal(0.0012, 0.035, n))
        rows = []
        for k, d in enumerate(days):
            o = float(px[k - 1] if k else start)
            c = float(px[k])
            rows.append({"t": ms(d), "T": ms(d) + DAY_MS - 1, "s": coin, "i": "1d", "o": f"{o:.2f}", "c": f"{c:.2f}",
                         "h": f"{max(o, c):.2f}", "l": f"{min(o, c):.2f}", "v": "1.0", "n": 0 if d < date(2023, 2, 26) else 100})
        doc["candles"][coin] = rows
        events = []
        t = ms(funding_from)
        while t < ms(last) + DAY_MS:
            events.append((t, 1.0e-5, 0.0))
            t += 3_600_000
        doc["funding"][coin] = events
    return doc


@pytest.fixture(scope="module")
def doc():
    return make_doc()


def make_cfg(tmp_path):
    return config.Config(state_dir=str(tmp_path / "state"), mode="paper").validate()


def run(cfg, doc, **kw):
    market, info = fake_market(doc, tg.COINS, **{k: kw.pop(k) for k in ("fail_after", "too_many_once") if k in kw})
    return btg.run(cfg, market=market, today=TODAY, sleep=lambda s: None, **kw), info


def test_recorded_responses_give_a_known_report_split_at_2023_09_01(tmp_path, doc):
    cfg = make_cfg(tmp_path)
    (md, js, text), _info = run(cfg, doc)
    rep = json.loads(js.read_text(encoding="utf-8"))
    assert md.read_text(encoding="utf-8") == text and md.parent == tmp_path / "state" / "backtests"
    assert text.splitlines()[0] == btg.FIRST_LINE == rep["first_line"] == "A test against the past, not a forecast."
    paper, unseen = rep["periods"]["paper"], rep["periods"]["unseen"]
    assert paper["label"] == "the paper's own years" and unseen["label"] == "years the paper never saw"
    assert (paper["start"], paper["end"]) == (rep["first_possible_day"], "2023-08-28")
    assert (unseen["start"], unseen["end"]) == ("2023-09-01", "2025-04-30")
    assert rep["first_possible_day"] == "2021-09-15" and rep["first_traded_day"] == "2023-02-26"
    # no day of one period is in the other; the equity curves start with the money
    assert paper["daily"][-1][0] == "2023-08-28" and unseen["daily"][0][0] == "2023-09-01"
    assert unseen["daily"][0][2] < 2000.0 and paper["daily"][0][2] < 2000.0  # holding paid its entry cost on day one
    for p in (paper, unseen):
        for who in ("rule", "hold"):
            for k in ("result", "per_year", "sharpe", "worst_fall", "share_of_days_invested", "fees", "funding_net"):
                assert k in p["bot"][who] and k in p["paper_cost"][who]
        assert p["paper_cost"]["rule"]["funding_net"] == 0.0 and p["paper_cost"]["hold"]["fees"] > 0
    # the funding records start at midnight on 2023-03-01 (settled for 2023-02-28): the paper's years say so, the unseen years count it throughout
    assert paper["funding_from"] == "2023-02-28" and "begins" in paper["funding_note"]
    assert unseen["funding_note"] == "funding counted on every day a position was held"
    assert unseen["bot"]["hold"]["funding_net"] < 0
    # every figure is the plain recomputation from the daily curve
    eq = [e for _d, e, _h, _x in unseen["daily"]]
    assert unseen["bot"]["rule"]["result"] == pytest.approx(eq[-1] / eq[0] - 1)
    peak, worst = eq[0], 0.0
    for e in eq:
        peak = max(peak, e)
        worst = min(worst, e / peak - 1)
    assert unseen["bot"]["rule"]["worst_fall"] == pytest.approx(worst)
    # the verdict line says exactly what the numbers say
    r, h = unseen["bot"]["rule"], unseen["bot"]["hold"]
    passed = r["sharpe"] > h["sharpe"] and r["worst_fall"] > h["worst_fall"]
    assert rep["history_gate"]["passed"] is passed
    assert text.count("The history gate ") == 1 and f"The history gate {'passed' if passed else 'did not pass'}" in text
    # the known report: these figures are what the recorded responses give, and they must not drift
    assert (round(unseen["bot"]["rule"]["result"], 4), round(unseen["bot"]["hold"]["result"], 4)) == KNOWN["unseen"]
    assert (round(paper["bot"]["rule"]["sharpe"], 3), round(paper["bot"]["hold"]["worst_fall"], 4)) == KNOWN["paper"]
    for line in ("## Summary", "The paper's own years, 2021-09-15 to 2023-08-28", "Years the paper never saw, 2023-09-01 to "
                 "2025-04-30", "With the paper's 15 bps cost", "Share of days invested", "no search over settings"):
        assert line in text


KNOWN = {"unseen": (0.1371, -0.2195), "paper": (2.563, -0.7191)}


def test_the_report_presents_the_past_never_a_forecast(tmp_path, doc):
    (_md, _js, text), _info = run(make_cfg(tmp_path), doc)
    body = "\n".join(text.splitlines()[1:])
    assert not re.search(r"\b(will|would make|expect|promise|guarantee|predict)\w*", body, re.I), body
    assert body.count("forecast") == 1 and "not a forecast" in body
    assert "—" not in text


def test_without_any_funding_the_report_says_the_history_is_missing(tmp_path):
    doc = make_doc(funding_from=date(2030, 1, 1))
    (_md, js, text), _info = run(make_cfg(tmp_path), doc)
    rep = json.loads(js.read_text(encoding="utf-8"))
    assert rep["periods"]["unseen"]["funding_note"].startswith("funding history missing")
    assert "funding history missing for this whole period" in text and rep["periods"]["unseen"]["bot"]["rule"][
        "funding_net"] == 0.0


def test_the_test_can_be_asked_for_other_money_and_a_later_start(tmp_path, doc):
    (_md, js, _t), _info = run(make_cfg(tmp_path), doc, money=500.0, start=date(2024, 1, 1), end=date(2024, 12, 31))
    rep = json.loads(js.read_text(encoding="utf-8"))
    assert rep["money"] == 500.0 and rep["periods"]["paper"]["empty"] is True  # nothing before 2024
    assert (rep["periods"]["unseen"]["start"], rep["periods"]["unseen"]["end"]) == ("2024-01-01", "2024-12-31")
    assert rep["periods"]["unseen"]["daily"][0][1] == 500.0
    with pytest.raises(backtest.BacktestError):
        run(make_cfg(tmp_path), doc, money=-1.0)
    with pytest.raises(backtest.BacktestError):
        run(make_cfg(tmp_path), doc, end=date(2025, 5, 1))


def test_an_api_failure_midway_leaves_no_partial_report(tmp_path, doc):
    cfg = make_cfg(tmp_path)
    for fail_after in (1, 3, 8, 25):
        with pytest.raises(backtest.BacktestError) as exc:
            run(cfg, doc, fail_after=fail_after)
        assert "no report was written" in str(exc.value)
    folder = tmp_path / "state" / "backtests"
    assert not list(folder.glob("trend-gate-*")) and not list(folder.glob(".*.tmp"))


def test_a_short_history_says_there_is_nothing_to_test(tmp_path):
    doc = make_doc(first=date(2024, 6, 1))
    with pytest.raises(backtest.BacktestError, match="fewer than 393 days"):
        run(make_cfg(tmp_path), doc)


# ---- the command line


def test_the_command_runs_with_default_money_and_other_backtests_are_unchanged(tmp_path, doc, monkeypatch, capsys):
    seen = {}

    def fake_run(cfg, start, end, money, name=None):
        seen.update(start=start, end=end, money=money)
        p = tmp_path / "r.md"
        p.write_text("A test against the past, not a forecast.\n", encoding="utf-8")
        return p, p.with_suffix(".json"), "A test against the past, not a forecast.\n"

    monkeypatch.setattr(btg, "run", fake_run)
    state = str(tmp_path / "state")
    assert cli.main(["--state-dir", state, "--mode", "paper", "backtest", "trend-gate"]) == 0
    assert seen == {"start": None, "end": None, "money": 2000.0}
    assert cli.main(["--state-dir", state, "--mode", "paper", "backtest", "trend-gate", "--money", "500", "--start",
                     "2024-01-01", "--end", "2024-06-30"]) == 0
    assert seen == {"start": date(2024, 1, 1), "end": date(2024, 6, 30), "money": 500.0}
    capsys.readouterr()
    assert cli.main(["--state-dir", state, "--mode", "paper", "backtest", "trend", "--money", "5"]) == 1
    assert "only for the ict test" in capsys.readouterr().err
    assert cli.main(["--state-dir", state, "--mode", "paper", "backtest", "trend-gate", "--candles", "15m"]) == 1
