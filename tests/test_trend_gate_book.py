"""The trend gate's practice book: a known 12-day sequence with the gate switching on and off gives exact rows, trades,
costs and equity; a re-run and a missed-day catch-up give identical records; the book with fills at the close equals
``trend_gate.walk`` day for day; hold matches a hand calculation; the module cannot reach an exchange, a key or live
mode; and the command is wired."""

import ast
import json
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from godspeed_crypto_bot import records
from godspeed_crypto_bot import trend_gate as tg
from godspeed_crypto_bot import trend_gate_book as book

COINS = tg.COINS
HIST = 412  # days of history before the 12-day sequence is over: 28 + 364 values exist from day 392
FIRST = date(2024, 1, 1)
RATE = tg.PERP_FEE + tg.MODEL_SLIPPAGE["BTC"]
assert tg.MODEL_SLIPPAGE["BTC"] == tg.MODEL_SLIPPAGE["ETH"]


def make_closes():
    """Accelerating growth (every r28 a new high: gate on), then a crash and a spike: the gate switches off and on."""
    import math

    btc, eth = [], []
    for k in range(HIST):
        g = math.exp(0.00004 * k * k)
        if k >= 400:  # the 12 days of the test: day 400 is the first of them
            step = k - 400
            g *= {0: 1.0, 1: 1.02, 2: 1.03, 3: 0.6, 4: 0.5, 5: 0.5, 6: 0.55, 7: 0.6, 8: 2.2, 9: 3.5, 10: 5.0, 11: 6.0}[step]
        btc.append(100.0 * g)
        eth.append(10.0 * g * (1 + 0.05 * math.sin(k)))
    return {"BTC": btc, "ETH": eth}


CLOSES = make_closes()
ALL_DAYS = [FIRST + timedelta(days=k) for k in range(HIST)]
START = 400  # index of the book's first day


def history(upto):
    """The history through index ``upto`` (inclusive): what the book may see on the day after it."""
    return ALL_DAYS[: upto + 1], {c: CLOSES[c][: upto + 1] for c in COINS}


def today_after(upto):
    return ALL_DAYS[upto] + timedelta(days=1)


def funding_for(days_idx):
    return {c: {ALL_DAYS[k]: (0.0001 * (1 + (k % 3)), 3) for k in days_idx} for c in COINS}


FUND = funding_for(range(HIST))


def store(tmp_path, name="s.db"):
    return records.Store(tmp_path / name, "paper", "mainnet")


def rows(st):
    return [dict(r) for r in st.db.execute("SELECT * FROM trend_gate_days ORDER BY day")]


def close_px(k):
    return {c: CLOSES[c][k] for c in COINS}


# ---- the known sequence

def reference(first, last):
    """An independent, plain calculation of the rule from index ``first`` to ``last``, fills at the close."""
    days, closes = history(HIST - 1)
    gates = tg.gate_series(tg.index_series(closes))
    cash = [400.0] * 5
    qty = [{c: 0.0 for c in COINS} for _ in range(5)]
    out = []
    for k in range(first, last + 1):
        px = close_px(k)
        fund = 0.0
        if k > first:
            for c in COINS:
                for j in range(5):
                    pay = FUND[c][ALL_DAYS[k]][0] * qty[j][c] * px[c]
                    cash[j] -= pay
                    fund -= pay
        fees = 0.0
        trades = []
        for j in range(5):  # funding out of the tranche's money pushed it below zero: it sells down a little
            if cash[j] < 0:
                held = sum(qty[j][c] * px[c] for c in COINS)
                keep = 1 - (-cash[j] / (1 - RATE)) / held
                for c in COINS:
                    notional = qty[j][c] * (1 - keep) * px[c]
                    cash[j] += notional - notional * RATE
                    fees += notional * RATE
                    qty[j][c] *= keep
                    trades.append((j, c))
        j = (k - first) % 5
        if gates[k].on:
            if not any(qty[j][c] > 0 for c in COINS):
                put = cash[j] / (1 + RATE)
                total = sum(SUPPLY_PX(px)[c] for c in COINS)
                for c in COINS:
                    target = put * (SUPPLY_PX(px)[c] / total) / px[c]
                    notional = target * px[c]
                    cash[j] -= notional + notional * RATE
                    fees += notional * RATE
                    qty[j][c] = target
                    trades.append((j, c))
        else:
            for c in COINS:
                if qty[j][c]:
                    notional = qty[j][c] * px[c]
                    cash[j] += notional - notional * RATE
                    fees += notional * RATE
                    trades.append((j, c))
                    qty[j][c] = 0.0
        equity = sum(cash) + sum(qty[i][c] * px[c] for i in range(5) for c in COINS)
        out.append({"gate": gates[k].on, "equity": equity, "fees": fees, "funding": fund, "trades": trades})
    return out


def SUPPLY_PX(px):
    return {c: tg.SUPPLY[c] * px[c] for c in COINS}


def run_daily(st, mids_as_close=True):
    for k in range(START, START + 12):
        days, closes = history(k)
        mids = close_px(k) if mids_as_close else None
        book.run(st, days, closes, FUND, mids, today_after(k))


def test_known_12_day_sequence_gate_switches_and_rows_match_an_independent_calculation(tmp_path):
    st = store(tmp_path)
    run_daily(st)
    got = rows(st)
    assert [r["day"] for r in got] == [str(ALL_DAYS[k]) for k in range(START, START + 12)]
    ref = reference(START, START + 11)
    gates = [bool(r["gate"]) for r in got]
    assert gates == [x["gate"] for x in ref]
    assert True in gates and False in gates
    assert any(gates[i] and not gates[i + 1] for i in range(11)) and any(not gates[i] and gates[i + 1] for i in range(11))
    for r, x in zip(got, ref, strict=True):
        assert r["equity"] == pytest.approx(x["equity"], rel=1e-12)
        assert r["fees"] + r["slippage"] == pytest.approx(x["fees"], rel=1e-9, abs=1e-12)
        assert r["funding"] == pytest.approx(x["funding"], rel=1e-9, abs=1e-12)
        assert len(json.loads(r["trades"])) == len(x["trades"])
        assert r["r28"] is not None and r["rank"] is not None and r["history_values"] > 365
    assert got[0]["gate"] and got[0]["equity"] == pytest.approx(2000.0 - 400.0 * RATE / (1 + RATE), rel=1e-12)
    trade_rows = st.db.execute("SELECT COUNT(*) FROM trend_gate_trades").fetchone()[0]
    assert trade_rows == sum(len(x["trades"]) for x in ref)
    # exposure is between 0 and 1: never borrowed, never short
    assert all(-1e-12 <= r["exposure"] <= 1 + 1e-12 for r in got)


def test_book_with_fills_at_the_close_equals_walk_day_for_day(tmp_path):
    st = store(tmp_path)
    run_daily(st, mids_as_close=False)
    days, closes = ALL_DAYS, CLOSES
    on = [g.on for g in tg.gate_series(tg.index_series(closes))]
    w = tg.walk(days, closes, on, FUND, START, 2000.0, tg.BOT_COSTS)
    got = rows(st)
    last = START + 11
    assert [r["equity"] for r in got] == pytest.approx(w.equity[: last - START + 1], rel=1e-12)
    assert [r["exposure"] for r in got] == pytest.approx(w.exposure[: last - START + 1], abs=1e-12)
    assert [r["replay_equity"] for r in got] == pytest.approx([r["equity"] for r in got], rel=1e-12)
    h = tg.walk(days, closes, on, FUND, START, 2000.0, tg.BOT_COSTS, hold=True)
    assert [r["hold_equity"] for r in got] == pytest.approx(h.equity[:12], rel=1e-12)
    assert all(r["catch_up"] == 1 for r in got)  # no price read at run time: every fill was at a stored close


def test_rerun_changes_nothing_and_a_missed_day_catch_up_gives_identical_records(tmp_path):
    a = store(tmp_path, "a.db")
    run_daily(a)
    before = rows(a)
    days, closes = history(START + 11)
    assert book.run(a, days, closes, FUND, close_px(START + 11), today_after(START + 11)) == []
    assert rows(a) == before
    assert a.db.execute("SELECT COUNT(*) FROM trend_gate_trades").fetchone()[0] == sum(
        len(json.loads(r["trades"])) for r in before)
    # a second book that missed days 2..9 and is run once on day 11
    b = store(tmp_path, "b.db")
    for k in (START, START + 1):
        d, c = history(k)
        book.run(b, d, c, FUND, close_px(k), today_after(k))
    d, c = history(START + 11)
    assert len(book.run(b, d, c, FUND, close_px(START + 11), today_after(START + 11))) == 10
    caught = rows(b)

    def same(rs):
        return [{k: v for k, v in r.items() if k not in ("created_at", "catch_up")} for r in rs]

    assert same(caught) == same(before)
    assert [r["catch_up"] for r in caught] == [0, 0] + [1] * 9 + [0]  # only the newest day had a price at run time
    t = "SELECT day, tranche, coin, quantity_from, quantity_to, price, fee, slippage FROM trend_gate_trades ORDER BY id"
    assert [tuple(r) for r in b.db.execute(t)] == [tuple(r) for r in a.db.execute(t)]


def test_fills_use_the_run_time_price_and_store_the_close(tmp_path):
    st = store(tmp_path)
    mid = {c: CLOSES[c][START] * 1.01 for c in COINS}
    d, c = history(START)
    book.run(st, d, c, FUND, mid, today_after(START))
    r = rows(st)[0]
    assert json.loads(r["closes"]) == pytest.approx(close_px(START)) and json.loads(r["fills"]) == pytest.approx(mid)
    assert r["catch_up"] == 0
    for t in st.db.execute("SELECT * FROM trend_gate_trades"):
        assert t["price"] == pytest.approx(mid[t["coin"]])
    # filled above the close, marked at the close: the book starts a little under the replay line
    assert r["equity"] < r["replay_equity"]


def test_a_decision_never_reads_a_later_close_and_an_open_day_is_refused(tmp_path):
    st = store(tmp_path)
    k = START + 3
    d, c = history(k)
    book.run(st, d, c, FUND, None, today_after(k))
    gate_then = rows(st)[0]["gate"]
    # a different future beyond the decision day changes nothing about its row
    other = {x: CLOSES[x][: k + 1] for x in COINS}
    st2 = store(tmp_path, "x.db")
    book.run(st2, d, other, FUND, None, today_after(k))
    assert rows(st2)[0]["gate"] == gate_then
    with pytest.raises(book.BookError):
        book.run(store(tmp_path, "y.db"), d, c, FUND, None, d[-1])  # that day is not closed yet


def test_hold_matches_a_hand_calculation(tmp_path):
    st = store(tmp_path)
    run_daily(st, mids_as_close=False)
    got = rows(st)
    invested = 2000.0 / (1 + RATE)  # money = invested + its cost
    index = tg.index_series(CLOSES)
    nofund = store(tmp_path, "nf.db")
    for k in range(START, START + 12):
        d, c = history(k)
        book.run(nofund, d, c, {}, None, today_after(k))
    for r, k in zip(rows(nofund), range(START, START + 12), strict=True):
        assert r["hold_equity"] == pytest.approx(invested * index[k] / index[START], rel=1e-12)
    assert got[0]["hold_equity"] == pytest.approx(invested, rel=1e-12)
    assert got[0]["hold_exposure"] == pytest.approx(invested / invested)


def test_status_reports_the_book_hold_replay_and_the_gap(tmp_path):
    st = store(tmp_path)
    assert book.status(st)["started"] is False
    run_daily(st)
    s = book.status(st)
    got = rows(st)[-1]
    assert s["last_day"] == got["day"] and s["days_run"] == 12 and s["days_toward_verdict"] == 12
    assert s["days_needed_for_verdict"] == 90 and s["starting_money"] == 2000.0
    assert s["book"]["equity"] == got["equity"] and s["hold"]["equity"] == got["hold_equity"]
    assert s["replay"]["equity"] == got["replay_equity"]
    assert s["gap_to_replay_pp"] == pytest.approx((got["equity"] - got["replay_equity"]) / 2000.0 * 100)
    assert set(s["book"]) >= {"equity", "exposure", "gate", "rank", "r28", "targets"}
    json.dumps(s)


# ---- nothing in it can trade

FORBIDDEN = {"venue", "execution", "keys", "safety", "golive", "bot", "cli", "selftest", "ict_book", "godspeed",
             "notify", "config", "uninstall", "chat_door", "outbox"}


def test_module_imports_nothing_that_can_sign_reach_an_order_endpoint_read_a_key_or_select_live_mode():
    path = Path(book.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names_ = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    names_ += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not any(part in FORBIDDEN for name in names_ for part in name.split("."))
    code = (
        "import sys, godspeed_crypto_bot.trend_gate_book as b\n"
        "mods = [m for m in sys.modules if m.startswith('godspeed_crypto_bot.')]\n"
        "bad = [m for m in mods if m.split('.')[1] in %r]\n"
        "net = [m for m in sys.modules if m.split('.')[0] in ('hyperliquid', 'eth_account', 'requests', 'websocket')]\n"
        "print(sorted(bad + net))" % (sorted(FORBIDDEN),)
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=Path(__file__).resolve().parents[1])
    assert out.stdout.strip() == "[]", out.stdout


def test_command_is_wired_and_status_needs_no_network(tmp_path, capsys):
    from godspeed_crypto_bot import cli

    code = cli.main(["--state-dir", str(tmp_path), "trend-gate", "status"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["started"] is False
