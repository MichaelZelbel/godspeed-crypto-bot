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
    assert w.exposure[:8] == pytest.approx([0.2, 0.4, 0.4, 0.4, 0.4, 0.2, 0.0, 0.0], rel=1e-3)
    # day 0 and day 1 each buy a fifth (200 USDC of money), day 5 and 6 sell them: four trades of 200/(1+rate)
    put = 200.0 / (1 + rate)
    assert w.traded == pytest.approx(4 * put) and w.fees + w.slippage == pytest.approx(4 * put * rate)
    assert w.equity[-1] == pytest.approx(1000.0 - 4 * put * rate)  # flat prices: only costs move the money


def test_every_tranche_stays_within_its_money_on_a_moving_walk():
    rng = np.random.default_rng(3)
    n = 800
    days = [date(2021, 1, 1) + timedelta(days=k) for k in range(n)]
    close = {c: list(100 * np.cumprod(1 + rng.normal(0.001, 0.05, n))) for c in tg.COINS}
    gates = [g.on for g in tg.gate_series(tg.index_series(close))]
    assert sum(gates) > 20
    funding = {c: {d: (0.0004, 24) for d in days} for c in tg.COINS}
    for hold in (False, True):
        w = tg.walk(days, close, gates, funding, 400, 2000.0, tg.BOT_COSTS, hold=hold)
        assert len(w.tranches) == len(w.equity) == n - 400
        for k, tranches in enumerate(w.tranches):
            px = w.closes[k]
            for cash, qty in tranches:
                notional = sum(qty[c] * px[c] for c in tg.COINS)
                assert cash >= -1e-9 and qty["BTC"] >= 0 and qty["ETH"] >= 0
                assert notional <= cash + notional + 1e-9  # never more than the tranche's own money
            total = sum(c + sum(q[x] * px[x] for x in tg.COINS) for c, q in tranches)
            assert total == pytest.approx(w.equity[k])
            assert 0.0 <= w.exposure[k] <= 1.0 + 1e-12  # not clamped: this is notional over equity
            tg_pos = w.targets(k)
            assert sum(v[1] for v in tg_pos.values()) == pytest.approx(w.exposure[k] * w.equity[k])
        assert max(w.exposure) > 0.5 and all(e > 0 for e in w.equity)


def test_holding_on_the_15_bps_line_follows_the_index_with_moving_prices():
    rng = np.random.default_rng(11)
    n = 40
    days = [date(2024, 1, 1) + timedelta(days=k) for k in range(n)]
    close = {c: list(50 * np.cumprod(1 + rng.normal(0, 0.05, n))) for c in tg.COINS}
    index = tg.index_series(close)
    w = tg.walk(days, close, [True] * n, {}, 3, 1000.0, tg.PAPER_COSTS, hold=True)
    assert w.equity[-1] == pytest.approx(1000.0 / (1 + tg.PAPER_COST) * index[-1] / index[3])
    assert w.equity[0] == pytest.approx(1000.0 / (1 + tg.PAPER_COST))
    s = tg.stats(w)
    assert s.result == pytest.approx(w.equity[-1] / 1000.0 - 1)  # measured from the starting money
    assert s.worst_fall <= w.equity[0] / 1000.0 - 1 + 1e-12


def moving(n=10):
    rng = np.random.default_rng(5)
    days = [date(2024, 3, 1) + timedelta(days=k) for k in range(n)]
    return days, {c: list(100 * np.cumprod(1 + rng.normal(0, 0.06, n))) for c in tg.COINS}


def test_the_rule_with_moving_prices_and_a_switching_gate_matches_hand_arithmetic():
    days, close = moving(10)
    costs = tg.CostModel("flat", 0.001, {"BTC": 0.0, "ETH": 0.0}, False)
    r = 0.001
    index = tg.index_series(close)
    # decisions: tranche 0 buys day 0 and, the gate being on again on day 5, stays long and trades nothing;
    # tranche 1 buys day 1 and is sold on day 6; tranche 2 stays in cash (gate off day 2, off day 7)
    gate = [True, True, False, False, False, True, False, False, True, False]
    w = tg.walk(days, close, gate, {}, 0, 1000.0, costs)
    put = 200.0 / (1 + r)
    t0 = lambda k: put * index[k] / index[0]  # noqa: E731 - tranche 0 held from day 0
    t1 = lambda k: put * index[k] / index[1]  # noqa: E731
    # hand equity: cash 200 per tranche; buying put costs put*r, so the tranche is fully spent
    left = 200.0 - put - put * r  # exactly 0 by construction
    assert left == pytest.approx(0.0, abs=1e-9)
    expected = [t0(0) + 800.0, t0(1) + t1(1) + 600.0, t0(2) + t1(2) + 600.0, t0(3) + t1(3) + 600.0,
                t0(4) + t1(4) + 600.0, t0(5) + t1(5) + 600.0]  # day 5: tranche 0 stays long, no trade
    sold1 = t1(6) * (1 - r)  # day 6: tranche 1 sold at that close, paying its cost
    expected.append(t0(6) + sold1 + 600.0)
    assert w.equity[:7] == pytest.approx(expected)
    # day 5 traded nothing: before day 6 only the two buys of `put`
    w5 = tg.walk(days[:6], {c: close[c][:6] for c in tg.COINS}, gate[:6], {}, 0, 1000.0, costs)
    assert w5.traded == pytest.approx(2 * put)
    # day 8: tranche 3 (8 % 5) buys; day 7: tranche 2 sees gate off and stays in cash; tranche 2 never traded
    assert w.tranches[7][2][0] == pytest.approx(200.0) and w.tranches[7][2][1] == {"BTC": 0.0, "ETH": 0.0}
    assert w.tranches[8][3][1]["BTC"] > 0


def test_funding_on_day_k_is_charged_on_the_position_held_after_day_k_minus_1():
    days = [date(2024, 1, 1) + timedelta(days=k) for k in range(10)]
    flat = {"BTC": [100.0] * 10, "ETH": [10.0] * 10}
    # tranche 0 buys at the close of day 0 and is sold at the close of day 5 (its next decision, gate off)
    gate = [True] + [False] * 9
    funding = {"BTC": {days[k]: (0.001, 24) for k in range(0, 10)}, "ETH": {}}
    w = tg.walk(days, flat, gate, funding, 0, 1000.0, NO_COST)
    w_btc = tg.weights({"BTC": 100.0, "ETH": 10.0})["BTC"]
    # funding is paid out of the tranche's own money, so the position shrinks by what was paid (no leverage):
    # day k pays rate * the BTC share of the position left after day k-1's decision
    position, pays = 200.0, []
    for k in range(1, 10):
        pay = 0.001 * w_btc * position if k <= 5 else 0.0  # held through days 1..5; sold at the close of day 5
        pays.append(pay)
        position -= pay if k <= 5 else 0.0
    assert w.funding == pytest.approx(-sum(pays)) and w.funding_days == 5
    changes = [w.equity[k] - w.equity[k - 1] for k in range(1, 10)]
    assert changes == pytest.approx([-p for p in pays])
    assert all(p > 0 for p in pays[:5]) and pays[5:] == [0.0] * 4  # nothing on day 0 (bought at its close) or after the sale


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
    assert len(rep["summary_lines"]) == 2 and all(f"- {line}" in text for line in rep["summary_lines"])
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
    assert unseen["funding_note"].endswith("funding complete, no day missing") and unseen["funding_missing_days"] == 0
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


KNOWN = {"unseen": (0.1371, -0.22), "paper": (2.562, -0.7191)}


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


def test_a_missing_funding_day_inside_a_period_is_counted_and_said(tmp_path):
    doc = make_doc()
    lo, hi = ms(date(2024, 5, 10)), ms(date(2024, 5, 12))  # two whole days of BTC funding records missing
    doc["funding"]["BTC"] = [e for e in doc["funding"]["BTC"] if not lo < e[0] <= hi]
    (_md, js, text), _info = run(make_cfg(tmp_path), doc)
    unseen = json.loads(js.read_text(encoding="utf-8"))["periods"]["unseen"]
    assert unseen["funding_missing_days"] == 2 and "2 coin-days inside the period have no funding record" in text


def test_a_start_run_neither_overwrites_the_default_report_nor_claims_a_gate_verdict(tmp_path, doc):
    cfg = make_cfg(tmp_path)
    (md1, js1, text1), _ = run(cfg, doc)
    default_json = js1.read_text(encoding="utf-8")
    (md2, js2, text2), _ = run(cfg, doc, start=date(2024, 1, 1))
    (md3, js3, text3), _ = run(cfg, doc, money=500.0)
    (md4, js4, text4), _ = run(cfg, doc, end=date(2024, 12, 31))
    assert len({md1, md2, md3, md4}) == 4 and "2000usdc" in md1.name and "500usdc" in md3.name
    assert "2024-01-01" in md2.name and "2024-12-31" in md4.name
    assert js1.read_text(encoding="utf-8") == default_json and md1.read_text(encoding="utf-8") == text1  # untouched
    assert "The history gate passed" in text1 or "The history gate did not pass" in text1
    for text, js in ((text2, js2), (text4, js4)):
        assert "The history gate" not in text and "This run is not the history gate" in text
        gate = json.loads(js.read_text(encoding="utf-8"))["history_gate"]
        assert gate["passed"] is None and gate["judged"] is False
    assert json.loads(js1.read_text(encoding="utf-8"))["history_gate"]["judged"] is True
    assert json.loads(js3.read_text(encoding="utf-8"))["history_gate"]["judged"] is True  # other money: same window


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
